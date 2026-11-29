"""Запускает поиск контртестов, собирает ZIP и при --submit отправляет его."""

from __future__ import annotations

import argparse
from collections import defaultdict, deque
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from functools import partial
from hashlib import sha256
from itertools import chain
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from uuid import NAMESPACE_URL, uuid5
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile, ZipInfo

import strategies
from input_structure import RootedTreeRecords, detect_tree_records
from qwen_client import (
    QwenClient, QwenError, QwenParseError, TaskReview, TaskTools, input_contract, lang_of, load_key, load_task, parse_examples,
    parse_limits,
)
from runner import Limits, PrepareError, PreparedProgram, Runner
from task_profiles import task_profile


ROOT = Path(__file__).resolve().parent
SOLUTION_ID = re.compile(r"[0-9]+-[0-9]+")
COOLDOWN = 30
MAX_UPLOAD = 15 * 1024 * 1024  # ограничение официального client.py
MAX_UNCOMPRESSED = 20 * 1024 * 1024  # ограничение API для распакованного архива
MAX_TEST_INPUT_BYTES = 15 * 1024 * 1024
MAX_ARCHIVE_FILES = 128
TOOLS_LIMITS = Limits(cpu_seconds=5, memory_mib=256, wall_seconds=10)


SECONDS_PER_TASK = 6 * 60  # лимит закрытого тестирования для запуска на одной задаче
SECONDS_PER_RUN = 30 * 60  # лимит запуска на всём наборе
MAX_ARCHIVE_BYTES = 200 * 1024 * 1024


class Budget:
    """Время запуска. Организаторы обрывают агента по лимиту, поэтому работа заканчивается заранее."""

    def __init__(self, seconds: float | None = None, reserve: float = 0.0):
        self.deadline = None if seconds is None else time.monotonic() + seconds
        self.reserve = reserve
        self.soft_deadline = None

    def left(self) -> float:
        """Секунды до момента, когда нужно прекратить поиск и отправить найденное."""
        limits = []
        if self.deadline is not None:
            limits.append(self.deadline - self.reserve)
        if self.soft_deadline is not None:
            limits.append(self.soft_deadline)
        return min(limits) - time.monotonic() if limits else float("inf")

    def total_left(self) -> float:
        return float("inf") if self.deadline is None else self.deadline - time.monotonic()

    def expired(self) -> bool:
        return self.left() <= 0


BUDGET = Budget()


class IntegrationError(RuntimeError):
    pass


class ContestError(IntegrationError):
    def __init__(self, code: str, message: str, *, status=None):
        self.code = code
        self.status = str(status) if status is not None else ""
        super().__init__(f"{code}: {message}")


@dataclass(frozen=True)
class ProblemLimits:
    run: Limits
    tle_seconds: float = 0.0
    input_bytes: int | None = None


def catalog_limits(payload: dict) -> dict[str, ProblemLimits]:
    if not isinstance(payload, dict):
        raise IntegrationError("Каталог контеста должен быть JSON-объектом")
    rows = payload.get("problems")
    if not isinstance(rows, list) or not rows:
        raise IntegrationError("Каталог контеста не содержит задач")
    by_task = {}
    for row in rows:
        try:
            tid = str(row["group"])
            current = ProblemLimits(
                Limits(float(row["time_limit_seconds"]), int(row["memory_limit_mib"]),
                       float(row["wall_limit_seconds"])),
                tle_seconds=float(row["tl_threshold_seconds"]),
                input_bytes=int(row["input_limit_bytes"]),
            )
            if current.input_bytes <= 0:
                raise ValueError("лимит размера входа должен быть положительным")
        except (KeyError, TypeError, ValueError) as exc:
            raise IntegrationError(f"Не удалось прочитать лимиты каталога контеста: {exc}") from None
        if by_task.setdefault(tid, current) != current:
            raise IntegrationError(f"У решений задачи {tid} различаются лимиты каталога")
    return by_task


def accepted_solutions(progress: dict) -> set[str]:
    def solved_record(record: dict) -> bool:
        status = str(record.get("verdict", record.get("status", ""))).lower()
        return status in {"hacked", "solved", "accepted"} or any(
            record.get(flag) is True for flag in ("hacked", "solved", "accepted", "is_hacked", "is_solved")
        )

    histories = progress.get("results")
    if isinstance(histories, dict):
        return {
            sid for sid, records in histories.items()
            if SOLUTION_ID.fullmatch(sid) and (
                records == "HACKED" or (isinstance(records, list) and any(
                    record == "HACKED" or (isinstance(record, dict) and solved_record(record))
                    for record in records
                ))
            )
        }

    accepted_fields = {
        "hacked", "hacked_ids", "hacked_solutions", "hacked_solution_ids",
        "solved", "solved_solutions", "solved_solution_ids",
        "accepted", "accepted_solutions", "accepted_solution_ids",
    }
    accepted = set()
    recognized = False

    def visit(value, *, solved_only=False, key="", task_id=""):
        nonlocal recognized
        if isinstance(value, list):
            recognized |= solved_only or key in {"solutions", "problems", "tasks"}
            for row in value:
                visit(row, solved_only=solved_only, key=key, task_id=task_id)
            return
        if isinstance(value, dict):
            stated_task = value.get("problem_id", value.get("task_id", task_id))
            if key in {"problems", "tasks"} and str(value.get("id", "")).isdigit():
                stated_task = value["id"]
            sid = str(value.get("solution_id", value.get("id", key)))
            if (key == "solutions" or "solution_id" in value or solved_only) and str(stated_task).isdigit() and sid.isdigit():
                sid = f"{stated_task}-{sid}"
            if SOLUTION_ID.fullmatch(sid):
                recognized = True
                if solved_only or solved_record(value):
                    accepted.add(sid)
                return
            if key in {"solutions", "problems", "tasks"} or solved_only:
                recognized = True
            for name, child in value.items():
                if name in accepted_fields and isinstance(child, (list, dict)):
                    visit(child, solved_only=True, key=name, task_id=str(stated_task))
                elif SOLUTION_ID.fullmatch(name) and isinstance(child, bool):
                    recognized = True
                    if child:
                        accepted.add(name)
                elif isinstance(child, (dict, list)):
                    child_task = name if key in {"problems", "tasks"} and name.isdigit() else stated_task
                    visit(child, solved_only=solved_only, key=name, task_id=str(child_task))
            return
        if solved_only and isinstance(value, (str, int)):
            sid = str(value)
            if task_id.isdigit() and sid.isdigit():
                sid = f"{task_id}-{sid}"
            if SOLUTION_ID.fullmatch(sid):
                accepted.add(sid)

    visit(progress)
    if not recognized:
        raise IntegrationError("Не удалось распознать список решений в ответе client.py progress")
    return accepted


class ContestClient:
    def __init__(self, script: Path):
        if not script.is_file():
            raise IntegrationError(f"Не найден официальный клиент: {script}")
        self.script = script.resolve()
        self.env = {**os.environ, "HACK_TOKEN": load_key()}
        self.next_submission = 0.0

    def call(self, *args: str) -> dict:
        proc = subprocess.run(
            [sys.executable, str(self.script), *args], env=self.env,
            capture_output=True, encoding="utf-8", timeout=45, check=False,
        )
        try:
            result = json.loads(proc.stdout)
        except ValueError:
            raise IntegrationError(f"client.py {args[0]} не вернул JSON: {proc.stderr.strip()}") from None
        if not isinstance(result, dict):
            raise IntegrationError(f"client.py {args[0]} вернул неожиданный формат JSON")
        if proc.returncode or result.get("error"):
            error = result.get("error", {})
            if not isinstance(error, dict):
                raise ContestError("CLIENT_ERROR", str(error))
            raise ContestError(
                str(error.get("code", error.get("http_status", "CLIENT_ERROR"))),
                str(error.get("message", "Ошибка официального клиента")),
                status=error.get("http_status"),
            )
        return result

    def progress(self) -> set[str]:
        return accepted_solutions(self.call("progress"))

    def problem_limits(self) -> dict[str, ProblemLimits]:
        return catalog_limits(self.call("problems"))

    def submit(self, archive: Path, key: str) -> dict:
        for attempt in range(2):
            wait = self.next_submission - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            try:
                result = self.call("submit", str(archive), "--key", key)
            except ContestError as exc:
                code = exc.code.upper()
                retryable = exc.status == "429" or any(
                    word in code for word in ("429", "RATE_LIMIT", "COOLDOWN", "TOO_MANY_REQUESTS", "CONNECTION_ERROR")
                )
                if attempt or not retryable:
                    raise
                self.next_submission = time.monotonic() + COOLDOWN
            else:
                self.next_submission = time.monotonic() + COOLDOWN
                return result
        raise AssertionError("submit: исчерпаны попытки")


def write_archive(entries: dict[str, str], directory: Path) -> tuple[Path, str]:
    if not 1 <= len(entries) <= MAX_ARCHIVE_FILES:
        raise IntegrationError(f"В ZIP должно быть от 1 до {MAX_ARCHIVE_FILES} контртестов")
    directory.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=directory) as temp:
        pending = Path(temp) / "submission.zip"
        with ZipFile(pending, "w") as archive:
            unpacked = 0
            for solution_id, stdin in sorted(entries.items()):
                if not SOLUTION_ID.fullmatch(solution_id):
                    raise IntegrationError(f"Недопустимый ID решения: {solution_id}")
                input_data = stdin.encode("utf-8")
                if len(input_data) > MAX_TEST_INPUT_BYTES:
                    raise IntegrationError(f"Вход для решения {solution_id} больше 15 МиБ")
                unpacked += len(input_data)
                if unpacked > MAX_UNCOMPRESSED:
                    raise IntegrationError("Входы в ZIP больше 20 МиБ. Запустите меньше задач за один раз.")
                # Стабильные метаданные ZIP нужны для повторной отправки с тем же ключом.
                archive.writestr(ZipInfo(f"{solution_id}.in"), input_data, compress_type=ZIP_DEFLATED)
        if pending.stat().st_size > MAX_UPLOAD:
            raise IntegrationError("ZIP больше 15 МиБ. Запустите меньше задач за один раз.")
        digest = sha256(pending.read_bytes()).hexdigest()
        path = directory / f"submission-{digest}.zip"
        pending.replace(path)
    return path, str(uuid5(NAMESPACE_URL, path.name))


def find_tasks(root: Path, *, force_generic: bool = False) -> list[dict]:
    folders = [root] if (root / "statement.md").is_file() else sorted(
        child for child in root.iterdir() if (child / "statement.md").is_file()
    )
    if not folders:
        raise IntegrationError(f"В {root} нет папок задач со statement.md")
    tasks = []
    for folder in folders:
        task = load_task(folder)
        if not re.fullmatch(r"[0-9]+", task["id"]) or task["correct"] is None or not task["solutions"]:
            raise IntegrationError(f"Нужны числовой ID, эталон и проверяемые решения в {folder}")
        try:
            task["profile"] = task_profile(task, force_generic=force_generic)
        except ValueError as exc:
            raise IntegrationError(f"Задача {task['id']}: {exc}") from exc
        tasks.append(task)
    return tasks


def extract_task_archive(archive: Path, target: Path) -> None:
    """Распаковывает ZIP с задачами, отбрасывая пути за пределами каталога."""
    try:
        with ZipFile(archive) as bundle:
            total = 0
            for info in bundle.infolist():
                name = info.filename.replace("\\", "/")
                parts = [part for part in name.split("/") if part not in ("", ".")]
                if info.is_dir() or not parts or parts[0] == "__MACOSX":
                    continue
                if name.startswith("/") or ".." in parts or ":" in parts[0]:
                    raise IntegrationError(f"Небезопасный путь в архиве {archive}: {info.filename}")
                total += info.file_size
                if total > MAX_ARCHIVE_BYTES:
                    raise IntegrationError(f"Архив {archive} больше 200 МиБ после распаковки")
                destination = target.joinpath(*parts)
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(bundle.read(info))
    except (BadZipFile, OSError) as exc:
        raise IntegrationError(f"Не удалось распаковать {archive}: {exc}") from None


def locate_task_root(root: Path) -> Path:
    """Находит каталог с задачами, даже если архив содержит общую папку верхнего уровня."""
    for _ in range(4):
        children = [child for child in root.iterdir() if child.is_dir() and child.name != "__MACOSX"]
        if (root / "statement.md").is_file() or any((child / "statement.md").is_file() for child in children):
            return root
        if len(children) != 1:
            break
        root = children[0]
    return root


def collect_tasks(paths, stack: ExitStack, *, force_generic: bool = False) -> list[dict]:
    """Принимает папку задачи, папку с задачами, ZIP-архив или несколько таких путей."""
    if isinstance(paths, (str, Path)):
        paths = [paths]
    tasks, origin = [], {}
    for path in map(Path, paths):
        if path.is_file() and path.suffix.lower() == ".zip":
            folder = Path(stack.enter_context(TemporaryDirectory(prefix="hack-tasks-")))
            extract_task_archive(path, folder)
            root = locate_task_root(folder)
        elif path.is_dir():
            root = locate_task_root(path)
        else:
            raise IntegrationError(f"Не найден путь {path}. Передайте папку задачи, папку с задачами или ZIP-архив")
        for task in find_tasks(root, force_generic=force_generic):
            if task["id"] in origin:
                raise IntegrationError(f"Задача {task['id']} передана дважды: {origin[task['id']]} и {path}")
            origin[task["id"]] = path
            tasks.append(task)
    return sorted(tasks, key=lambda task: int(task["id"]))


def ensure_docker_image(image: str = "python:3.12-bookworm") -> None:
    """Проверяет Docker и при необходимости скачивает образ для запуска решений."""
    try:
        if subprocess.run(["docker", "image", "inspect", image], capture_output=True, timeout=60).returncode == 0:
            return
        if subprocess.run(["docker", "info"], capture_output=True, timeout=60).returncode != 0:
            raise IntegrationError("Docker не запущен. Запустите Docker и повторите команду")
        print(f"Скачиваю Docker-образ {image}", file=sys.stderr)
        timeout = 900 if BUDGET.deadline is None else max(60.0, min(900.0, BUDGET.total_left() - 60))
        pulled = subprocess.run(["docker", "pull", image], capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise IntegrationError(f"Docker недоступен: {exc}") from None
    if pulled.returncode != 0:
        detail = pulled.stderr.decode(errors="replace").strip()[-300:]
        raise IntegrationError(f"Не удалось скачать образ {image}: {detail}")


def load_tools(task: dict, work_dir: Path, qwen: QwenClient | None, *, prefer_qwen: bool) -> TaskTools | None:
    profile = task["profile"]
    for folder in (task["dir"], work_dir.joinpath(*profile.tools_key)):
        generator, validator = folder / "gen.py", folder / "validate.py"
        if generator.is_file() and validator.is_file() and not (generator.is_symlink() or validator.is_symlink()):
            return TaskTools(generator.read_text(encoding="utf-8"), validator.read_text(encoding="utf-8"))
    if profile.builtin_id is not None and not prefer_qwen:
        return None
    if qwen is not None:
        return request_tools(task, qwen)
    return None


def request_tools(task: dict, qwen: QwenClient, **feedback) -> TaskTools:
    reference = task["correct"]
    return qwen.task_tools(task["statement"], task_id=task["id"],
                          correct_code=reference.read_text(encoding="utf-8"), correct_lang=lang_of(reference),
                          **feedback)


@dataclass(frozen=True)
class PythonResult:
    stdout: str
    stderr: str
    returncode: int
    timed_out: bool = False


class TaskRunner:
    def __init__(self, task: dict, *, configuration: ProblemLimits, include_tle=False):
        self.task = task
        self.profile = task.get("profile") or task_profile(task)
        self.configuration = configuration
        self.include_tle = include_tle
        self.resources = ExitStack()
        self.engine: Runner
        self.reference: PreparedProgram
        self.checker_program: PreparedProgram | None = None
        self.confirming_checker: PreparedProgram | None = None
        self.checker_failure_input: str | None = None
        self.compare_outputs = self.profile.comparison != "runtime-only"
        self.generated_checker = False
        self.programs: dict[str, PreparedProgram] = {}

    def __enter__(self):
        with ExitStack() as resources:
            self.engine = resources.enter_context(Runner())
            self.reference = self.engine.prepare(self.task["correct"])
            if self.profile.checker is not None:
                self.checker_program = self.engine.prepare(self.profile.checker)
            for sid, source in self.task["solutions"].items():
                try:
                    self.programs[sid] = self.engine.prepare(source)
                except PrepareError as exc:
                    if exc.kind == "infra_error":
                        raise
                    print(f"  {sid}: {exc}", file=sys.stderr)
            self.resources = resources.pop_all()
        return self

    def __exit__(self, *exc):
        return self.resources.__exit__(*exc)

    @property
    def candidate_ids(self):
        return self.programs.keys()

    def check(self, stdin: str, solution_ids: list[str]) -> dict[str, str]:
        input_data = stdin.encode("utf-8")
        limits = replace(self.configuration.run, python_max_digits=self.profile.python_max_digits)
        candidates = {sid: self.programs[sid] for sid in solution_ids}
        checker = None
        if self.checker_program is not None:
            checker_limits = replace(TOOLS_LIMITS, python_max_digits=self.profile.python_max_digits)
            checker = partial(self.engine.check_files, self.checker_program, limits=checker_limits)
            if self.confirming_checker is not None:
                checker = partial(self.compare_with_both, limits=checker_limits)
        batch = self.engine.run_many(
            self.reference, candidates, input_data, limits,
            task_id=self.profile.builtin_id if self.profile.comparison == "online-checker" else None,
            checker=checker, compare_outputs=self.compare_outputs,
        )
        checker_failed = (self.generated_checker and
                          batch.reference.detail == "The task checker rejected the reference output")
        if checker_failed and self.checker_failure_input is None:
            self.checker_failure_input = stdin
            print(f"  Задача {self.task['id']}: чекер отклонил эталон, пропускаю сравнение на этом входе", file=sys.stderr)
        if batch.reference.status == "infra_error" and not checker_failed:
            raise IntegrationError(f"Задача {self.task['id']}: {batch.reference.detail or 'сбой раннера'}")
        if batch.reference.status != "ok" and not checker_failed:
            return {}

        verdicts = {}
        for sid, result in batch.candidates.items():
            status = result.run.status
            if status == "ok" and result.matches is not None:
                verdicts[sid] = "AC" if result.matches else "WA"
            elif status == "runtime_error":
                repeated = self.engine.run_program(candidates[sid], input_data, limits)
                if repeated.status == "runtime_error":
                    verdicts[sid] = "RE"
            elif self.include_tle and status == "timeout" and result.run.timeout_kind == "cpu":
                threshold = max(2 * limits.cpu_seconds, self.configuration.tle_seconds)
                extra = replace(limits, cpu_seconds=threshold,
                                wall_seconds=max(limits.wall_timeout, 3 * threshold))
                repeated = self.engine.run_program(candidates[sid], input_data, extra)
                if repeated.status == "timeout" and repeated.timeout_kind == "cpu":
                    verdicts[sid] = "TLE"
        return verdicts

    def compare_with_both(self, stdin: bytes, output: bytes, reference: bytes, *, limits: Limits) -> bool | None:
        first = self.engine.check_files(self.checker_program, stdin, output, reference, limits)
        if first is None:
            return None
        second = self.engine.check_files(self.confirming_checker, stdin, output, reference, limits)
        return first if first is second else None

    def prepare_python(self, source: str) -> PreparedProgram:
        with TemporaryDirectory() as temp:
            path = Path(temp) / "tool.py"
            path.write_text(source, encoding="utf-8")
            return self.engine.prepare(path)

    def install_generated_checker(self, source: str, examples: list[tuple[str, str | None]], *,
                                  output_probes=(), confirming=False) -> str | None:
        program = self.prepare_python(source)
        limits = replace(TOOLS_LIMITS, python_max_digits=self.profile.python_max_digits)
        solution_limits = replace(self.configuration.run, python_max_digits=self.profile.python_max_digits)
        if not examples and not output_probes:
            return "There were no trusted or validated inputs for the checker self-test."
        expected_outputs = defaultdict(list)
        for stdin, stdout, accepted in output_probes:
            expected_outputs[stdin].append((stdout.encode("utf-8"), accepted))
        for stdin, expected in examples:
            probes = expected_outputs[stdin]
            if expected is not None:
                probes.append((expected.encode("utf-8"), True))
        for stdin, outputs in expected_outputs.items():
            data = stdin.encode("utf-8")
            ref = self.engine.run_program(self.reference, data, solution_limits)
            if ref.status != "ok":
                return "The reference failed on a self-test input."
            probes = dict([(ref.stdout, True), (b"__invalid_output__\n", False), *outputs])
            # The reference is authoritative even when the reviewer mislabels a suggested output.
            probes[ref.stdout] = True
            for stdout, accepted in probes.items():
                actual = self.engine.check_files(program, data, stdout, ref.stdout, limits)
                if actual is not accepted:
                    return (f"Checker returned {actual!r}, expected accepted={accepted} for input {stdin[:400]!r}, "
                            f"candidate output {stdout[:400]!r}; "
                            f"reference output {ref.stdout[:400]!r}.")
        if confirming:
            self.confirming_checker = program
        else:
            self.checker_program = program
        self.compare_outputs = True
        self.generated_checker = True
        return None

    def run_python(self, source: str, *, args=(), stdin="", output_bytes=TOOLS_LIMITS.output_bytes) -> PythonResult:
        try:
            program = self.prepare_python(source)
        except PrepareError as exc:
            if exc.kind == "infra_error":
                raise
            return PythonResult("", str(exc), 1)
        limits = replace(TOOLS_LIMITS, output_bytes=output_bytes, python_max_digits=self.profile.python_max_digits)
        result = self.engine.run_program(program, stdin.encode("utf-8"), limits, args=tuple(args))
        if result.status == "infra_error":
            raise IntegrationError(result.detail or "Сбой выполнения Python в Docker")
        return PythonResult(
            stdout=result.stdout.decode("utf-8", errors="replace"),
            stderr=result.stderr.decode("utf-8", errors="replace"),
            returncode=0 if result.status == "ok" else result.exit_code or 1,
            timed_out=result.status == "timeout",
        )


class CandidateSources:
    def __init__(self, task: dict, tools: TaskTools | None, *, run_python, include_max: bool, samples_only=False,
                 review: TaskReview | None = None, structure: RootedTreeRecords | None = None):
        self.problem_id = None if samples_only else task["profile"].builtin_id
        self.samples_only = samples_only
        self.samples = {stdin for stdin, _ in parse_examples(task["statement"])}
        self.tools = tools
        self.review = review
        self.structure = structure
        self.run_python = run_python
        self.include_max = include_max
        if tools is None and self.problem_id is not None:
            self.small = strategies.generate(self.problem_id, "small")
            self.boundary = strategies.generate(self.problem_id, "boundary")

    @property
    def can_validate_generated(self) -> bool:
        return self.tools is not None or self.problem_id is not None

    @property
    def modes(self) -> tuple[str, ...]:
        return ("small", "edge", "random", "max") if self.include_max else ("small", "edge", "random")

    def generate(self, seed: int, mode: str) -> PythonResult:
        return self.run_python(self.tools.generator, args=(str(seed), mode), output_bytes=MAX_TEST_INPUT_BYTES)

    def candidates(self, *, round_number: int, limit: int):
        if self.tools is not None:
            modes = self.modes
            for index in range(limit):
                if BUDGET.expired():
                    return
                seed = (round_number - 1) * limit + index
                result = self.generate(seed, modes[index % len(modes)])
                if result.returncode == 0 and not result.timed_out:
                    yield result.stdout
            return

        if self.problem_id is None:
            return
        sources = deque((self.small, self.boundary, strategies.generate(self.problem_id, "random", seed=round_number)))
        if self.include_max:
            sources.append(strategies.generate(self.problem_id, "max", seed=round_number))
        for _ in range(limit):
            while sources:
                source = sources.popleft()
                candidate = next(source, None)
                if candidate is not None:
                    sources.append(source)
                    yield candidate
                    break
            else:
                return

    def validate(self, stdin: str) -> bool:
        if stdin in self.samples:
            return True
        if self.tools is None:
            return self.problem_id is not None and strategies.validate(self.problem_id, stdin)
        if self.structure is not None and self.structure.error(stdin) is not None:
            return False
        return (self.validator_result(self.tools.validator, stdin) is True and
                (self.review is None or self.validator_result(self.review.validator, stdin) is True))

    def validator_result(self, source: str, stdin: str) -> bool | None:
        result = self.run_python(source, stdin=stdin)
        if result.timed_out or "Traceback (most recent call last):" in result.stderr:
            return None
        if result.returncode in (0, 1):
            return result.returncode == 0
        return None


@dataclass
class TaskSearch:
    task: dict
    runner: object
    sources: CandidateSources
    examples: list[tuple[str, str]]
    reviewer_inputs: tuple[str, ...] = ()
    seen: set[bytes] = field(default_factory=set)
    survived: dict = field(default_factory=lambda: defaultdict(lambda: deque(maxlen=5)))
    rejected: deque = field(default_factory=lambda: deque(maxlen=3))
    checker_repaired: bool = False

    def check(self, inputs, targets: set[str], found: dict[str, str], failures: set[str]) -> None:
        remaining = sorted(targets.difference(found))
        if not remaining:
            return
        for stdin in inputs:
            if BUDGET.expired():
                print(f"  Задача {self.task['id']}: время запуска на исходе, останавливаю поиск", file=sys.stderr)
                return
            input_data = stdin.encode("utf-8")
            max_input = self.runner.configuration.input_bytes or MAX_TEST_INPUT_BYTES
            if len(input_data) > max_input:
                continue
            fingerprint = sha256(input_data).digest()
            if fingerprint in self.seen:
                continue
            self.seen.add(fingerprint)
            if not self.sources.validate(stdin):
                if len(stdin) <= 300:
                    self.rejected.append(stdin)
                continue
            verdicts = self.runner.check(stdin, remaining)
            for sid in remaining:
                verdict = verdicts.get(sid)
                if verdict in failures:
                    print(f"  {sid}: {verdict}", file=sys.stderr)
                    found[sid] = stdin
                elif verdict == "AC" and len(stdin) <= 300:
                    self.survived[sid].append(stdin)
            remaining = [sid for sid in remaining if sid not in found]
            if not remaining:
                break

    def qwen_inputs(self, qwen: QwenClient, solution_id: str, attempt: int):
        wrong = self.task["solutions"][solution_id]
        reference = self.task["correct"]
        answer = qwen.hack(
            self.task["statement"], wrong.read_text(encoding="utf-8"), wrong_lang=lang_of(wrong),
            correct_code=reference.read_text(encoding="utf-8"), correct_lang=lang_of(reference),
            task_id=self.task["id"], solution_id=solution_id, n=1,
            time_limit=self.runner.configuration.run.cpu_seconds,
            survived=list(self.survived[solution_id]), rejected=list(self.rejected), attempt=attempt,
        )
        yield from answer.inputs
        for source in answer.generators:
            result = self.runner.run_python(source, output_bytes=MAX_TEST_INPUT_BYTES)
            if result.returncode == 0 and not result.timed_out:
                yield result.stdout


def validation_feedback(sources: CandidateSources, validator: str, cases) -> str | None:
    for stdin, expected in cases:
        accepted = sources.validator_result(validator, stdin)
        if accepted is not expected:
            return (f"Validator returned {accepted!r}, expected accepted={expected} for an input "
                    f"of {len(stdin)} characters: {stdin[:900]!r}.")
    return None


def calibrate_validator(task, sources: CandidateSources, qwen, source: str, cases, samples, *, confirming):
    failure = (validation_feedback(sources, source, cases) if source else
               "The previous response did not provide a runnable validator.")
    if failure is None:
        return source, None
    if qwen is None:
        return None, failure
    role = "независимый валидатор" if confirming else "основной валидатор"
    print(f"  Задача {task['id']}: исправляю {role} по контрольному входу. {failure}", file=sys.stderr)
    for attempt in range(2):
        try:
            source = qwen.input_validator(task["statement"], task_id=task["id"], samples=samples,
                                          previous=source if attempt == 0 else "", feedback=failure,
                                          confirming=confirming, attempt=attempt)
        except QwenError as exc:
            failure = str(exc)
            continue
        failure = validation_feedback(sources, source, cases)
        if failure is None:
            return source, None
    return None, failure


def generator_feedback(sources: CandidateSources) -> str | None:
    for seed, mode in enumerate(sources.modes):
        run = sources.generate(seed, mode)
        if run.returncode or run.timed_out:
            return f"Generator failed on seed {seed}, mode {mode}: {run.stderr[:500]!r}."
        if not sources.validate(run.stdout):
            preview = repr(run.stdout[:350])
            if len(run.stdout) > 350:
                preview += f" ... {run.stdout[-350:]!r}"
            structural_error = sources.structure.error(run.stdout) if sources.structure is not None else None
            return (f"Generator output for seed {seed}, mode {mode} was rejected. Check the input-only constraints. "
                    f"{structural_error or ''} Length {len(run.stdout)}, output excerpt: {preview}.")
    return None


def prepare_sources(task, runner, args, qwen, examples):
    tid = task["id"]
    review = None
    samples = tuple(dict.fromkeys(stdin for stdin, _ in examples))
    required = [(stdin, True) for stdin in samples]
    structure = detect_tree_records(input_contract(task["statement"]), samples) if task["profile"].builtin_id is None else None

    def sources_for(tools, *, samples_only=False):
        return CandidateSources(task, tools, run_python=runner.run_python, include_max=args.include_tle,
                                samples_only=samples_only, review=review, structure=structure)

    try:
        try:
            tools = load_tools(task, args.work_dir, qwen, prefer_qwen=args.qwen_tools)
        except QwenParseError as exc:
            if qwen is None:
                raise
            print(f"  Задача {tid}: повторяю запрос инструментов после неполного ответа: {exc}", file=sys.stderr)
            tools = request_tools(task, qwen, attempt=1)
    except QwenError as exc:
        print(f"  Задача {tid}: не удалось получить инструменты от Qwen: {exc}", file=sys.stderr)
        tools = None
    if tools is None:
        return sources_for(None)

    sources = sources_for(tools)
    if task["profile"].builtin_id is None and qwen is not None:
        try:
            proposed = qwen.task_review(task["statement"], task_id=tid, samples=samples)
        except QwenError as exc:
            print(f"  Задача {tid}: запрашиваю отдельно валидатор после ошибки ревью. {exc}", file=sys.stderr)
            proposed = TaskReview("", (), (), (), False)
        validator, feedback = calibrate_validator(task, sources, qwen, proposed.validator, required, samples,
                                                  confirming=True)
        if validator is None:
            print(f"  Задача {tid}: независимый валидатор не подтверждён. {feedback}", file=sys.stderr)
            return sources_for(None, samples_only=True)
        valid = tuple(x for x in proposed.valid_inputs if sources.validator_result(validator, x) is True)
        invalid = tuple(x for x in proposed.invalid_inputs if sources.validator_result(validator, x) is False)
        review = replace(proposed, validator=validator, valid_inputs=valid, invalid_inputs=invalid)
        print(f"  Задача {tid}: независимый валидатор прошёл проверку", file=sys.stderr)

    sources = sources_for(tools)
    cases = list(required)
    if structure is not None:
        cases.extend((stdin, False) for stdin in structure.invalid_probes(samples))
    if review is not None:
        cases.extend((stdin, True) for stdin in review.valid_inputs)
        cases.extend((stdin, False) for stdin in review.invalid_inputs)
    primary, feedback = calibrate_validator(task, sources, qwen, tools.validator, cases, samples, confirming=False)
    if primary is None:
        if validation_feedback(sources, tools.validator, required) is not None:
            print(f"  Задача {tid}: основной валидатор не подтверждён. {feedback}", file=sys.stderr)
            return sources_for(None, samples_only=True)
        # If synthetic probes disagree, the independent runtime gate still decides whether a generated input can pass.
        primary = tools.validator
    sources = sources_for(replace(tools, validator=primary))
    feedback = generator_feedback(sources) if review is not None else None
    if feedback is not None and qwen is not None:
        print(f"  Задача {tid}: исправляю генератор, сохраняя проверенные валидаторы. {feedback}", file=sys.stderr)
        try:
            corrected = qwen.repair_generator(task["statement"], task_id=tid, samples=samples,
                                              previous=sources.tools.generator, feedback=feedback)
            sources = sources_for(replace(sources.tools, generator=corrected))
        except QwenError as exc:
            print(f"  Задача {tid}: Qwen не исправил генератор. {exc}", file=sys.stderr)
    return sources


def prepare_checkers(search: TaskSearch, qwen: QwenClient | None, *, failed_input=None):
    task, runner, sources = search.task, search.runner, search.sources
    tid = task["id"]
    runner.compare_outputs = False
    runner.checker_program = runner.confirming_checker = None
    runner.generated_checker = False
    if qwen is None:
        return
    probes = list(search.examples[:3])
    if failed_input is not None:
        probes.append((failed_input, None))
    elif not probes:
        probes = [(stdin, None) for stdin in sources.candidates(round_number=1, limit=4) if sources.validate(stdin)]
    output_probes = tuple((stdin, stdout, accepted) for stdin, stdout, accepted in sources.review.output_probes
                          if sources.validate(stdin)) if sources.review is not None else ()
    if not probes and not output_probes:
        return
    reference = task["correct"]
    # Distinct prompts produce the initial and confirming checkers without sharing their source.
    for confirming in (False, True):
        error = ("" if failed_input is None else f"Rejected the reference on input {failed_input[:900]!r} "
                 f"({len(failed_input)} characters total).")
        code = ""
        for _ in range(2 if failed_input is not None else 3):
            try:
                code = qwen.task_checker(task["statement"], task_id=tid, correct_code=reference.read_text(encoding="utf-8"),
                                         correct_lang=lang_of(reference), feedback=error, confirming=confirming,
                                         previous=code)
                error = runner.install_generated_checker(code, probes, output_probes=output_probes,
                                                         confirming=confirming)
            except (QwenError, PrepareError) as exc:
                if isinstance(exc, PrepareError) and exc.kind == "infra_error":
                    raise
                error = str(exc)
            if error is None:
                break
        if error:
            runner.compare_outputs = False
            print(f"  Задача {tid}: проверяю только падения и TLE. {error}", file=sys.stderr)
            return
    print(f"  Задача {tid}: оба чекера прошли проверку", file=sys.stderr)


def prepare_search(task, runner, args, qwen):
    profile = task["profile"]
    examples = parse_examples(task["statement"])
    sources = prepare_sources(task, runner, args, qwen, examples)
    review = sources.review
    search = TaskSearch(task, runner, sources, examples, review.valid_inputs if review is not None else ())
    needs_checker = (profile.comparison == "runtime-only" or bool(sources.tools and sources.tools.needs_checker)
                     or bool(review and review.needs_checker)
                     or (profile.automatic_comparison and qwen is not None and review is None))
    if profile.automatic_comparison and needs_checker:
        prepare_checkers(search, qwen)
    return search


def search_round(args, number, tasks, searches, accepted, live_limits, qwen, stack, runner_type, on_found=None):
    found: dict[str, str] = {}
    failures = {"WA", "RE", "TLE"} if args.include_tle else {"WA", "RE"}
    jobs = []
    active = [task for task in tasks if task["solutions"].keys() - accepted]
    for position, task in enumerate(active):
        if BUDGET.expired():
            break
        # Задачи делят оставшееся время поровну, чтобы подготовка одной задачи не заняла весь запуск.
        share = BUDGET.left() / (len(active) - position)
        task_end = time.monotonic() + share if share != float("inf") else None
        try:
            _search_task(args, number, task, searches, accepted, live_limits, qwen, stack, runner_type,
                         found, failures, jobs, share, task_end)
        finally:
            BUDGET.soft_deadline = None
        if on_found is not None and found:
            on_found(found)

    budget = args.hack_per_round
    if qwen is not None and budget and jobs:
        start = ((number - 1) * budget) % len(jobs)
        for tid, solution_id, targets in chain(jobs[start:], jobs[:start]):
            if BUDGET.expired():
                break
            if solution_id in found:
                continue  # другой тест мог сломать и это решение
            budget -= 1
            search = searches[tid]
            try:
                search.check(search.qwen_inputs(qwen, solution_id, number - 1), targets, found, failures)
            except QwenError as exc:
                print(f"  {solution_id}: Qwen: {exc}", file=sys.stderr)
            if on_found is not None and found:
                on_found(found)
            if not budget:
                break
    return found


def _search_task(args, number, task, searches, accepted, live_limits, qwen, stack, runner_type,
                 found, failures, jobs, share, task_end):
    targets = task["solutions"].keys() - accepted
    tid = task["id"]
    configuration = live_limits.get(tid)
    if configuration is None:
        seconds, mib = parse_limits(task["statement"])
        configuration = ProblemLimits(Limits(seconds or 2, mib or 256))
    if tid not in searches:
        active_task = {**task, "solutions": {
            sid: path for sid, path in task["solutions"].items() if sid in targets
        }}
        if task_end is not None:
            # Подготовка с Qwen занимает не больше трёх четвертей доли задачи, остальное уходит на поиск.
            BUDGET.soft_deadline = time.monotonic() + share * 0.75
        runner = stack.enter_context(runner_type(active_task, configuration=configuration))
        searches[tid] = prepare_search(task, runner, args, qwen)
    BUDGET.soft_deadline = task_end
    search = searches[tid]
    if search.runner.configuration != configuration:
        search.runner.configuration = configuration
        search.seen.clear()
        search.survived.clear()
        search.sources = CandidateSources(task, search.sources.tools, run_python=search.runner.run_python,
                                          include_max=args.include_tle, samples_only=search.sources.samples_only,
                                          review=search.sources.review, structure=search.sources.structure)
        print(f"  Задача {tid}: обновлён лимит CPU ({configuration.run.cpu_seconds:g} с)", file=sys.stderr)
    targets &= search.runner.candidate_ids
    if not targets:
        return
    if qwen is not None and search.runner.checker_failure_input is not None and not search.checker_repaired:
        failed_input = search.runner.checker_failure_input
        search.checker_repaired = True
        prepare_checkers(search, qwen, failed_input=failed_input)
        search.seen.discard(sha256(failed_input.encode("utf-8")).digest())
        search.check((failed_input,), targets, found, failures)
    generated = search.sources.candidates(round_number=number, limit=args.tests_per_task)
    search.check(chain((stdin for stdin, _ in search.examples), search.reviewer_inputs, generated),
                 targets, found, failures)
    if search.sources.can_validate_generated:
        jobs.extend((tid, sid, targets) for sid in sorted(targets))


class Submitter:
    """Отправляет найденные контртесты сразу после каждой задачи, соблюдая паузу между посылками."""

    def __init__(self, client, output: Path):
        self.client = client
        self.output = output
        self.pending: dict[str, str] = {}
        self.sent: dict[str, str] = {}  # решение -> ID посылки, вердикт по которой ещё не получен
        self.accepted: set[str] = set()

    def add(self, found: dict[str, str]) -> None:
        for sid, stdin in found.items():
            if sid not in self.sent and sid not in self.accepted:
                self.pending[sid] = stdin

    def offer(self, found: dict[str, str]) -> None:
        self.add(found)
        if self.client is not None:
            self.flush(wait=False)

    def _batch(self) -> dict[str, str]:
        batch, size = {}, 0
        for sid, stdin in sorted(self.pending.items(), key=lambda item: len(item[1])):
            length = len(stdin.encode("utf-8"))
            if batch and (len(batch) >= MAX_ARCHIVE_FILES or size + length > MAX_UNCOMPRESSED - 1024 * 1024):
                break
            batch[sid] = stdin
            size += length
        return batch

    def flush(self, *, wait: bool) -> None:
        while self.pending:
            if self.client is not None:
                delay = self.client.next_submission - time.monotonic()
                if delay > 0 and (not wait or delay > BUDGET.total_left() - 15):
                    return
            batch = self._batch()
            for sid in batch:
                del self.pending[sid]
            try:
                path, key = write_archive(batch, self.output)
            except IntegrationError as exc:
                print(f"Пропускаю контртесты {', '.join(sorted(batch))}: {exc}", file=sys.stderr)
                continue
            print(f"{path} ({len(batch)} решений)", flush=True)
            if self.client is None:
                self.sent.update((sid, "") for sid in batch)
                continue
            try:
                result = self.client.submit(path, key)
            except IntegrationError as exc:
                print(f"Не удалось отправить {path.name}: {exc}", file=sys.stderr)
                self.pending.update(batch)
                return
            print(json.dumps(result, ensure_ascii=False), flush=True)
            self.sent.update((sid, str(result.get("submission_id", ""))) for sid in batch)
            if not wait:
                return

    def closed(self) -> set[str]:
        """Решения, которые уже взломаны или ждут вердикта по нашей посылке."""
        if self.client is None:
            return set(self.sent)
        try:
            self.accepted |= self.client.progress()
        except IntegrationError as exc:
            print(f"Не удалось получить прогресс: {exc}", file=sys.stderr)
        for submission in {value for value in self.sent.values() if value}:
            try:
                status = self.client.call("status", submission)
            except IntegrationError:
                continue
            if str(status.get("state", "")).upper() != "DONE":
                continue
            results = status.get("results") if isinstance(status.get("results"), dict) else {}
            for sid in [sid for sid, value in self.sent.items() if value == submission]:
                if results.get(sid) == "HACKED":
                    self.accepted.add(sid)
                del self.sent[sid]  # не взломано: решение снова доступно для поиска
        return self.accepted | set(self.sent)

    def limits(self, offline: dict) -> dict:
        if self.client is None:
            return offline
        try:
            return self.client.problem_limits()
        except IntegrationError as exc:
            print(f"Не удалось получить лимиты каталога, беру лимиты из условий: {exc}", file=sys.stderr)
            return offline


def run(args, runner_type, *, qwen=None, client=None) -> None:
    with ExitStack() as stack:
        _run(args, runner_type, stack, qwen=qwen, client=client)


def _run(args, runner_type, stack: ExitStack, *, qwen=None, client=None) -> None:
    tasks = collect_tasks(args.tasks, stack, force_generic=getattr(args, "profile", "auto") == "generic")
    seconds = getattr(args, "time_limit", None)
    if seconds is None:
        seconds = SECONDS_PER_TASK if len(tasks) == 1 else min(SECONDS_PER_RUN, SECONDS_PER_TASK * len(tasks))
    if seconds > 0:
        started = getattr(args, "started", time.monotonic())
        BUDGET.deadline = started + seconds
        BUDGET.reserve = max(45.0, 0.08 * seconds)
        print(f"Задач: {len(tasks)}. Лимит запуска {seconds / 60:g} мин, поиск завершится за "
              f"{BUDGET.reserve:.0f} с до него", file=sys.stderr)
    if qwen is not None:
        qwen.time_left = BUDGET.left
    ensure_docker_image()
    offline_limits = {}
    if (catalog := getattr(args, "judge_catalog", None)) is not None:
        try:
            offline_limits = catalog_limits(json.loads(catalog.read_text(encoding="utf-8")))
        except ValueError as exc:
            raise IntegrationError(f"Некорректный JSON каталога {catalog}: {exc}") from None
        missing = {task["id"] for task in tasks} - offline_limits.keys()
        if missing:
            raise IntegrationError(f"В каталоге отсутствуют задачи: {', '.join(sorted(missing))}")
    searches = {}
    submitter = Submitter(client, args.output)
    try:
        for number in range(1, args.rounds + 1):
            if BUDGET.expired():
                print("Время запуска на исходе, отправляю найденное и завершаю работу", file=sys.stderr)
                break
            closed = submitter.closed()
            if all(task["solutions"].keys() <= closed for task in tasks):
                print("Все выбранные решения уже закрыты")
                break
            live_limits = submitter.limits(offline_limits)
            print(f"Раунд {number}", file=sys.stderr)
            found = search_round(args, number, tasks, searches, closed, live_limits, qwen, stack, runner_type,
                                 on_found=submitter.offer)
            submitter.add(found)
            submitter.flush(wait=True)
            if not found:
                print("В этом раунде контртесты не найдены")
    finally:
        submitter.flush(wait=True)
    if client is None:
        remaining = {sid for task in tasks for sid in task["solutions"]} - set(submitter.sent)
        if remaining:
            print(f"Нет подтверждённых контртестов: {', '.join(sorted(remaining))}")


def main(argv=None) -> int:
    started = time.monotonic()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tasks", type=Path, nargs="+",
                        help="папка задачи, папка с задачами или ZIP-архив с задачами; можно передать несколько")
    parser.add_argument("--time-limit", type=float,
                        help="лимит запуска в секундах: по умолчанию 360 на задачу, не больше 1800; 0 снимает лимит")
    parser.add_argument("--profile", choices=("auto", "generic"), default="auto",
                        help="generic отключает встроенные настройки онлайн-набора")
    parser.add_argument("--work-dir", type=Path, default=Path("work"), help="готовые gen.py и validate.py")
    parser.add_argument("--output", type=Path, default=Path("submissions"), help="каталог для ZIP")
    parser.add_argument("--rounds", type=int, help="число раундов (3 для generic с Qwen, иначе 1)")
    parser.add_argument("--tests-per-task", type=int, default=64, help="генерируемых входов за раунд на задачу")
    parser.add_argument("--qwen", action="store_true", help="искать точечные тесты у Qwen после локального поиска")
    parser.add_argument("--qwen-tools", action="store_true", help="запросить у Qwen генератор и валидатор, даже если есть встроенные")
    parser.add_argument("--hack-per-round", type=int, default=5, help="максимум точечных запросов на раунд")
    parser.add_argument("--qwen-max-requests", type=int, default=100, help="общий лимит сетевых запросов Qwen")
    parser.add_argument("--include-tle", action="store_true", help="добавлять подтверждённые раннером TLE")
    parser.add_argument("--submit", action="store_true", help="читать progress и отправлять ZIP на контест")
    parser.add_argument("--client", type=Path, default=ROOT / "client.py", help="путь к официальному client.py")
    parser.add_argument("--judge-catalog", type=Path, help="локальная копия каталога задач для точных лимитов")
    args = parser.parse_args(argv)
    args.started = started
    if args.time_limit is not None and args.time_limit < 0:
        parser.error("--time-limit должен быть неотрицательным")
    if args.rounds is None:
        args.rounds = 3 if args.qwen and args.profile == "generic" else 1
    if args.rounds < 1 or min(args.tests_per_task, args.hack_per_round, args.qwen_max_requests) < 0:
        parser.error("--rounds должно быть положительным, числа тестов и запросов — неотрицательными")
    if args.qwen_tools and not args.qwen:
        parser.error("--qwen-tools требует --qwen")
    if args.judge_catalog is not None and args.submit:
        parser.error("--submit получает текущий каталог автоматически")
    try:
        qwen = QwenClient(max_requests=args.qwen_max_requests) if args.qwen else None
        client = ContestClient(args.client) if args.submit else None
        runner_type = partial(TaskRunner, include_tle=args.include_tle)
        run(args, runner_type, qwen=qwen, client=client)
    except (OSError, RuntimeError, PrepareError, subprocess.TimeoutExpired) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
