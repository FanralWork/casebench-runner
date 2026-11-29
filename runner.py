"""Compile and run standalone contest programs in Docker."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Literal

RunStatus = Literal["ok", "runtime_error", "timeout", "output_limit", "infra_error"]
PrepareStatus = Literal["invalid_source", "compile_error", "infra_error"]
Checker = Callable[[bytes, bytes, bytes], bool | None]
CHECKER_FILES = ("input.txt", "output.txt", "answer.txt")


@dataclass(frozen=True)
class Limits:
    cpu_seconds: float
    memory_mib: int
    wall_seconds: float | None = None
    output_bytes: int = 8 * 1024 * 1024
    python_max_digits: int | None = None

    def __post_init__(self) -> None:
        if not math.isfinite(self.cpu_seconds) or self.cpu_seconds <= 0:
            raise ValueError("cpu_seconds must be positive and finite")
        if self.wall_seconds is not None and (
            not math.isfinite(self.wall_seconds) or self.wall_seconds <= 0
        ):
            raise ValueError("wall_seconds must be positive and finite")
        if self.memory_mib <= 0 or self.output_bytes <= 0:
            raise ValueError("memory_mib and output_bytes must be positive")

    @property
    def wall_timeout(self) -> float:
        return self.wall_seconds or max(5.0, self.cpu_seconds * 3)


@dataclass(frozen=True)
class PreparedProgram:
    _artifact: Path


class PrepareError(Exception):
    def __init__(self, kind: PrepareStatus, stderr: bytes) -> None:
        self.kind = kind
        self.stderr = stderr
        super().__init__(f"{kind}: {stderr.decode(errors='replace').strip()}")


@dataclass(frozen=True)
class RunResult:
    status: RunStatus
    stdout: bytes = b""
    stderr: bytes = b""
    exit_code: int | None = None
    wall_ms: float = 0
    cpu_ms: float | None = None
    timeout_kind: Literal["cpu", "wall"] | None = None
    detail: str | None = None


@dataclass(frozen=True)
class PairResult:
    reference: RunResult
    candidate: RunResult


@dataclass(frozen=True)
class CandidateResult:
    run: RunResult
    matches: bool | None


@dataclass(frozen=True)
class BatchResult:
    reference: RunResult
    candidates: dict[str, CandidateResult]


class Runner:
    def __init__(self, image: str = "python:3.12-bookworm") -> None:
        self.image = image
        self._directory = tempfile.TemporaryDirectory(prefix="contest-runner-")
        self._workspace = Path(self._directory.name).resolve()
        if os.name == "posix":
            self._workspace.chmod(0o755)
        self._compile_failures: dict[str, bytes] = {}
        self._prepare_lock = threading.Lock()

    def __enter__(self) -> Runner:
        return self

    def __exit__(self, *exc: object) -> None:
        self._directory.cleanup()

    def prepare(self, path: str | Path) -> PreparedProgram:
        """Compile a standalone source once per content and language in this cache."""
        path = Path(path)
        extension = path.suffix.lower()
        if extension in {".cc", ".cxx"}:
            extension = ".cpp"
        if extension not in {".py", ".cpp", ".c"}:
            raise PrepareError("invalid_source", f"Unsupported source: {path}".encode())
        try:
            source = path.read_bytes()
        except OSError as error:
            raise PrepareError("invalid_source", str(error).encode()) from error

        key = hashlib.sha256(extension.encode() + source).hexdigest()
        build = self._workspace / key
        artifact = build / ("entry.pyc" if extension == ".py" else "entry")
        with self._prepare_lock:
            if key in self._compile_failures:
                raise PrepareError("compile_error", self._compile_failures[key])
            if not artifact.is_file():
                self._compile(build, source, extension, artifact)
        return PreparedProgram(artifact)

    def _compile(self, build: Path, source: bytes, extension: str, artifact: Path) -> None:
        try:
            process = self._docker(
                ["--user", "65534:65534", "-v", f"{Path(__file__).resolve()}:/runner.py:ro"],
                ["python3", "/runner.py", "--compile", extension],
                memory_mib=1024, timeout=90, stdin=source,
            )
            if process.returncode == 2:
                self._compile_failures[build.name] = process.stderr
                raise PrepareError("compile_error", process.stderr)
            if process.returncode:
                raise PrepareError("infra_error", process.stderr)
            if not process.stdout:
                raise PrepareError("infra_error", b"Compiler produced no artifact")
            build.mkdir(mode=0o755, exist_ok=True)
            temporary = build / "entry.tmp"
            temporary.write_bytes(process.stdout)
            if os.name == "posix":
                temporary.chmod(0o644 if extension == ".py" else 0o755)
            temporary.replace(artifact)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise PrepareError("infra_error", str(error).encode()) from error
        finally:
            if not artifact.is_file():
                shutil.rmtree(build, ignore_errors=True)

    def _docker(
        self,
        options: list[str],
        command: list[str],
        *,
        memory_mib: int,
        timeout: float,
        stdin: bytes = b"",
    ) -> subprocess.CompletedProcess[bytes]:
        name = f"contest-runner-{uuid.uuid4().hex}"
        args = [
            "docker", "run", "--rm", "-i", "--name", name, "--pull", "never",
            "--network", "none", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--pids-limit", "64", "--memory", f"{memory_mib}m", "--memory-swap", f"{memory_mib}m",
            "--read-only", "--tmpfs", "/tmp:rw,exec,nosuid,nodev,mode=1777,size=128m",
            *options, self.image, *command,
        ]
        try:
            return subprocess.run(args, input=stdin, capture_output=True, timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            with suppress(OSError, subprocess.TimeoutExpired):
                subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=10)
            raise

    def _execute(
        self, programs: list[PreparedProgram], stdin: bytes, limits: Limits,
        *, args: tuple[str, ...] = (),
        checker_inputs: tuple[bytes, ...] = (),
    ) -> list[RunResult]:
        try:
            paths = [program._artifact.relative_to(self._workspace).as_posix() for program in programs]
            header = json.dumps({"paths": paths, "limits": asdict(limits), "args": args,
                                 "checker_inputs": [base64.b64encode(x).decode("ascii") for x in checker_inputs]}).encode() + b"\n"
            process = self._docker(
                ["--init", "--user", "65534:65534", "-v", f"{self._workspace}:/programs:ro",
                 "-v", f"{Path(__file__).resolve()}:/runner.py:ro"],
                ["python3", "/runner.py", "--worker"],
                memory_mib=limits.memory_mib + 96,
                timeout=30 + limits.wall_timeout * len(programs),
                stdin=header + stdin,
            )
            if process.returncode:
                detail = process.stderr.decode(errors="replace").strip()
                raise ValueError(detail or f"Docker exited with status {process.returncode}")
            results = []
            for line in process.stdout.splitlines():
                record = json.loads(line)
                record["stdout"] = base64.b64decode(record["stdout"], validate=True)
                record["stderr"] = base64.b64decode(record["stderr"], validate=True)
                results.append(RunResult(**record))
            if len(results) != len(programs):
                raise ValueError("Incomplete result from the Docker worker")
            return results
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
            return [RunResult("infra_error", detail=str(error)) for _ in programs]

    def run_program(
        self, program: PreparedProgram, stdin: bytes, limits: Limits,
        *, args: tuple[str, ...] = (),
    ) -> RunResult:
        """Run one prepared solution or a generator with its command-line arguments."""
        return self._execute([program], stdin, limits, args=args)[0]

    def check_files(
        self, program: PreparedProgram, stdin: bytes, output: bytes, answer: bytes, limits: Limits,
    ) -> bool | None:
        result = self._execute([program], b"", limits, args=CHECKER_FILES,
                               checker_inputs=(stdin, output, answer))[0]
        if result.status == "ok":
            return True
        if (result.status == "runtime_error" and result.exit_code in (1, 2)
                and b"Traceback (most recent call last):" not in result.stderr):
            return False
        return None

    def run_pair(
        self, reference: PreparedProgram, candidate: PreparedProgram, stdin: bytes, limits: Limits,
    ) -> PairResult:
        return PairResult(*self._execute([reference, candidate], stdin, limits))

    def run_many(
        self,
        reference: PreparedProgram,
        candidates: Mapping[str, PreparedProgram],
        stdin: bytes,
        limits: Limits,
        *,
        task_id: str | int | None = None,
        checker: Checker | None = None,
        compare_outputs: bool = True,
    ) -> BatchResult:
        """Run the reference once, then check each supplied candidate on the same input.

        A custom checker receives (stdin, candidate_stdout, reference_stdout).
        Passing an online task ID enables its built-in checker. Otherwise outputs
        are compared by tokens, unless comparison is disabled.
        """
        entries = list(candidates.items())
        reference_run, *runs = self._execute(
            [reference, *(program for _, program in entries)], stdin, limits,
        )
        check = checker if checker is not None else CHECKERS.get(str(task_id), _equal_tokens)
        reference_ok = reference_run.status == "ok"
        if reference_ok and compare_outputs and check(stdin, reference_run.stdout, reference_run.stdout) is not True:
            reference_run = replace(
                reference_run, status="infra_error", detail="The task checker rejected the reference output",
            )
            reference_ok = False
        results = {}
        for (solution_id, _), run in zip(entries, runs):
            matches = None
            if reference_ok and compare_outputs and run.status == "ok":
                matches = check(stdin, run.stdout, reference_run.stdout)
            results[solution_id] = CandidateResult(run, matches)
        return BatchResult(reference_run, results)


def _equal_tokens(_stdin: bytes, output: bytes, reference: bytes) -> bool:
    return output.split() == reference.split()


def _decimal(token: bytes) -> int:
    if not token.removeprefix(b"-").removeprefix(b"+").isdigit():
        raise ValueError("Expected a decimal integer")
    return int(token)


def _tournament(stdin: bytes, output: bytes, _reference: bytes) -> bool:
    try:
        count, *scores = map(_decimal, stdin.split())
        rows = [list(map(_decimal, row.split())) for row in output.strip().splitlines()]
    except ValueError:
        return False
    if not 1 <= count <= 100 or count != len(scores) or count != len(rows):
        return False
    if any(len(row) != count for row in rows):
        return False
    for i, row in enumerate(rows):
        if row[i] or sum(row) != scores[i] or any(value not in (0, 1, 2) for value in row):
            return False
        if any(row[j] + rows[j][i] != 2 for j in range(i)):
            return False
    return True


def _file_manager_lengths(
    output: bytes, names: list[bytes], targets: list[int],
) -> list[int] | None:
    tokens = iter(output.split())
    position = 0
    lengths = []
    for target in targets:
        try:
            length = _decimal(next(tokens))
        except (StopIteration, ValueError):
            return None
        # Arrows alone can always reach the destination in at most N // 2 presses.
        if not 0 <= length <= len(names) // 2:
            return None
        keys = [next(tokens, b"") for _ in range(length)]
        index = 0
        while index < length:
            key = keys[index]
            index += 1
            if key in (b"up", b"down"):
                position = (position + (1 if key == b"down" else -1)) % len(names)
                continue
            if key != b"Alt":
                return None
            start = index
            while index < length and len(keys[index]) == 1 and b"a" <= keys[index] <= b"z":
                index += 1
            if index == start:
                return None
            prefix = b"".join(keys[start:index])
            for offset in range(len(names)):
                match = (position + offset) % len(names)
                if names[match].startswith(prefix):
                    position = match
                    break
        if position != target:
            return None
        lengths.append(length)
    return lengths if next(tokens, None) is None else None


def _file_manager(stdin: bytes, output: bytes, reference: bytes) -> bool:
    data = stdin.split()
    try:
        count = int(data[0])
        names = data[1:count + 1]
        target_count = int(data[count + 1])
        targets = [int(value) - 1 for value in data[count + 2:]]
    except (IndexError, ValueError):
        return False
    if count < 1 or len(targets) != target_count or any(not 0 <= t < count for t in targets):
        return False
    expected = _file_manager_lengths(reference, names, targets)
    return expected is not None and _file_manager_lengths(output, names, targets) == expected


CHECKERS: dict[str, Checker] = {"3": _file_manager, "7": _tournament}
_DEFAULT_RUNNER: Runner | None = None
_DEFAULT_LOCK = threading.Lock()


def _default_runner() -> Runner:
    global _DEFAULT_RUNNER
    with _DEFAULT_LOCK:
        if _DEFAULT_RUNNER is None:
            _DEFAULT_RUNNER = Runner()
        return _DEFAULT_RUNNER


def prepare(path: str | Path) -> PreparedProgram:
    return _default_runner().prepare(path)


def run_pair(
    reference: PreparedProgram, candidate: PreparedProgram, stdin: bytes, limits: Limits,
) -> PairResult:
    return _default_runner().run_pair(reference, candidate, stdin, limits)


def run_many(
    reference: PreparedProgram,
    candidates: Mapping[str, PreparedProgram],
    stdin: bytes,
    limits: Limits,
    *,
    task_id: str | int,
    checker: Checker | None = None,
) -> BatchResult:
    return _default_runner().run_many(reference, candidates, stdin, limits,
                                      task_id=task_id, checker=checker)


def _run_in_container(
    path: Path, input_data: bytes, limits: Limits, args: tuple[str, ...] = (),
    checker_inputs: tuple[bytes, ...] = (),
) -> RunResult:
    import resource

    def set_limits() -> None:
        cpu = math.ceil(limits.cpu_seconds)
        memory = limits.memory_mib * 1024 * 1024
        file_size = limits.output_bytes + 1
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
        resource.setrlimit(resource.RLIMIT_FSIZE, (file_size, file_size))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

    started = time.monotonic()
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    wall_timeout = False
    with (
        tempfile.TemporaryDirectory() as scratch,
        tempfile.TemporaryFile() as stdin,
        tempfile.TemporaryFile() as stdout,
        tempfile.TemporaryFile() as stderr,
    ):
        stdin.write(input_data)
        stdin.seek(0)
        try:
            for name, data in zip(CHECKER_FILES, checker_inputs):
                local_file = Path(scratch) / name
                local_file.write_bytes(data)
                local_file.chmod(0o444)
            if path.suffix == ".pyc":
                command = ["python3", "-I"]
                if limits.python_max_digits is not None:
                    command.extend(("-X", f"int_max_str_digits={limits.python_max_digits}"))
                command.append(str(path))
            else:
                if not os.access(path, os.X_OK):
                    executable = Path(scratch) / "entry"
                    shutil.copyfile(path, executable)
                    executable.chmod(stat.S_IRUSR | stat.S_IXUSR)
                    path = executable
                command = [str(path)]
            process = subprocess.Popen(
                [*command, *args], stdin=stdin, stdout=stdout, stderr=stderr, cwd=scratch,
                start_new_session=True, preexec_fn=set_limits,
            )
        except (OSError, subprocess.SubprocessError) as error:
            return RunResult("infra_error", detail=str(error))
        try:
            process.wait(timeout=limits.wall_timeout)
        except subprocess.TimeoutExpired:
            wall_timeout = True
        finally:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        stdout.seek(0)
        stderr.seek(0)
        out = stdout.read(limits.output_bytes + 1)
        err = stderr.read(limits.output_bytes + 1)

    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu_seconds = (after.ru_utime - before.ru_utime) + (after.ru_stime - before.ru_stime)
    wall_ms = (time.monotonic() - started) * 1000
    timeout_kind = None
    if process.returncode == -signal.SIGXCPU or cpu_seconds > limits.cpu_seconds:
        status, timeout_kind = "timeout", "cpu"
    elif wall_timeout:
        status, timeout_kind = "timeout", "wall"
    elif len(out) > limits.output_bytes or len(err) > limits.output_bytes:
        status = "output_limit"
    else:
        status = "ok" if process.returncode == 0 else "runtime_error"
    return RunResult(status, out[:limits.output_bytes], err[:limits.output_bytes],
                     process.returncode, wall_ms, cpu_seconds * 1000, timeout_kind)


def _worker() -> None:
    header = json.loads(sys.stdin.buffer.readline())
    limits = Limits(**header["limits"])
    args = tuple(header.get("args", ()))
    checker_inputs = tuple(base64.b64decode(x, validate=True) for x in header.get("checker_inputs", ()))
    input_data = sys.stdin.buffer.read()
    for path in header["paths"]:
        result = _run_in_container(Path("/programs") / path, input_data, limits, args, checker_inputs)
        record = asdict(result)
        record["stdout"] = base64.b64encode(result.stdout).decode("ascii")
        record["stderr"] = base64.b64encode(result.stderr).decode("ascii")
        print(json.dumps(record), flush=True)


def _compile_in_container(extension: str) -> int:
    import py_compile

    with tempfile.TemporaryDirectory() as scratch:
        source = Path(scratch) / f"source{extension}"
        artifact = Path(scratch) / "entry"
        with source.open("wb") as destination:
            shutil.copyfileobj(sys.stdin.buffer, destination)
        if extension == ".py":
            try:
                py_compile.compile(str(source), cfile=str(artifact), doraise=True)
            except py_compile.PyCompileError as error:
                print(error, file=sys.stderr)
                return 2
        else:
            # Флаги жюри: g++ -std=c++17 -O2 -pipe -fmax-errors=3. C++20 нужен только как запасной вариант.
            compiler, standards = ("gcc", ("c17",)) if extension == ".c" else ("g++", ("c++17", "c++20"))
            for standard in standards:
                command = [compiler, f"-std={standard}", "-O2", "-pipe", "-fmax-errors=3",
                           str(source), "-o", str(artifact)]
                process = subprocess.run(command, stdout=subprocess.DEVNULL)
                if not process.returncode:
                    break
            if process.returncode:
                return 2 if process.returncode == 1 else 1
        with artifact.open("rb") as compiled:
            shutil.copyfileobj(compiled, sys.stdout.buffer)
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        _worker()
    elif len(sys.argv) == 3 and sys.argv[1] == "--compile" and sys.argv[2] in {".py", ".cpp", ".c"}:
        sys.exit(_compile_in_container(sys.argv[2]))
