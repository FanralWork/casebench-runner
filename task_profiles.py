from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re


# These profiles apply to the original statements shipped with the project.
ONLINE_STATEMENTS = {
    "1": "a29657f6dacb5d3a33e0d3cdc45bf3ebd2ea1e4c17375d4288c34a0f0afc50cb",
    "2": "0b6786afc24eba52caaf4cb1970e7133ef9731e1a25ed6a134c376ea7669a72a",
    "3": "fc74c187321bb4ebe91324e5f650bf33ccdbec73249db4f8e274c69e5d916396",
    "4": "4516173f6115730d9943110547894b76ed39b67169a07d46e36704842a328f11",
    "5": "1d4ea6ac4bd0dd10ae12e80413e56e6a79421ff725bb7316502305412915e81c",
    "6": "839bacea006efc303b4ebca9d9c09fa57e57d9182bd83e59a9a0c4894fdb5142",
    "7": "407c28e1120bdf51209fc2ed821aa1c3a0a5f3458999b40de63bb82b40133cfb",
    "8": "5945485e9df3258d5c97aef9327a3e80060e313297b5d578c28e34a42d198296",
    "9": "23b1a75f01a5f5d825094d316bcd6d153cf7d2675167880ecc35a391520c9eb7",
    "10": "92b77944172a90c6df1f66d722d87701148ce5be2aa2547ba0c1c0837d3eb317",
}
DEMO_STATEMENT = "8617525e98ac98bd11f4b5a396c7f19721b98fce72483fe20cebd10402094bc9"
CHECKER_SUFFIXES = {".py", ".cpp", ".cc", ".cxx", ".c"}
SPECIAL_OUTPUT = re.compile(
    r"(?:выведите|напечатайте)\s+(?:люб(?:ой|ую|ое|ые)\b|один\s+из\b)"
    r"|(?:несколько|множество)\s+(?:правильных|верных|допустимых|оптимальных)\s+(?:ответов|решений|вариантов)"
    r"|\b(?:погрешность|погрешностью|погрешности)\b"
    r"|(?:print|output)\s+any\s+(?:valid\s+)?(?:answer|solution|of)\b"
    r"|(?:print|output)\s+(?:one|an)\s+(?:example|valid\s+(?:answer|solution|partition))\b"
    r"|(?:give|construct)\s+(?:one|a)\s+valid\s+(?:answer|solution|partition)\b"
    r"|(?:in any order|in either order|в любом порядке)\b"
    r"|multiple\s+(?:correct|valid|optimal)\s+(?:answers|solutions)\b"
    r"|(?:absolute|relative)\s+(?:error|tolerance)\b",
    re.I,
)


@dataclass(frozen=True)
class TaskProfile:
    builtin_id: int | None
    comparison: str
    checker: Path | None
    python_max_digits: int | None
    tools_key: tuple[str, ...]
    automatic_comparison: bool


def _checker_file(directory: Path, name: str) -> Path:
    if Path(name).name != name or Path(name).suffix.lower() not in CHECKER_SUFFIXES:
        raise ValueError("checker должен указывать на исходник Python, C или C++ в папке задачи")
    path = directory / name
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Чекер не найден в папке задачи: {name}")
    return path


def task_profile(task: dict, *, force_generic: bool = False) -> TaskProfile:
    tid, statement, directory = task["id"], task["statement"], Path(task["dir"])
    fingerprint = sha256(statement.encode("utf-8")).hexdigest()
    known = not force_generic and (
        ONLINE_STATEMENTS.get(tid) == fingerprint or (tid == "1" and fingerprint == DEMO_STATEMENT)
    )
    meta = directory / "judge.json"
    if meta.is_symlink():
        raise ValueError("judge.json должен находиться в папке задачи")
    config = json.loads(meta.read_text(encoding="utf-8")) if meta.is_file() else {}
    if not isinstance(config, dict):
        raise ValueError("judge.json должен содержать JSON-объект")

    mode = config.get("comparison")
    if mode not in (None, "tokens", "runtime-only", "checker"):
        raise ValueError("comparison должен быть tokens, runtime-only или checker")
    checker_name = config.get("checker")
    if "checker" in config and (not isinstance(checker_name, str) or mode in ("tokens", "runtime-only")):
        raise ValueError("checker должен быть именем файла и требует режима checker")
    checker = None
    if checker_name is not None:
        checker = _checker_file(directory, checker_name)
    elif mode in (None, "checker"):
        choices = sorted(p.name for p in directory.glob("checker.*") if p.suffix.lower() in CHECKER_SUFFIXES)
        if len(choices) > 1:
            raise ValueError("Найдено несколько чекеров. Укажите нужный файл в judge.json")
        if choices:
            checker = _checker_file(directory, choices[0])
    if checker is not None:
        mode = "checker"
    elif mode == "checker":
        raise ValueError("Для режима checker нужен исходник чекера")
    automatic_comparison = mode is None and not known
    if mode is None:
        if known and tid in ("3", "7"):
            mode = "online-checker"
        elif not known and SPECIAL_OUTPUT.search(statement):
            mode = "runtime-only"
        else:
            mode = "tokens"

    # Жюри запускает Python с PYTHONINTMAXSTRDIGITS=0, то есть без лимита цифр.
    digits = config.get("python_max_digits", 5001 if known and tid == "9" else 0)
    if digits is not None and (type(digits) is not int or (digits != 0 and digits < 640)):
        raise ValueError("python_max_digits должен быть 0 или целым числом от 640")

    key = (tid,) if known else ("generic", f"{tid}-{fingerprint[:20]}")
    return TaskProfile(int(tid) if known else None, mode, checker, digits, key, automatic_comparison)
