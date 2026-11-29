#!/usr/bin/env python3
"""Клиент официального API Qwen.

Команды tools и hack сохраняют генераторы и предложенные входы
для проверки раннером. Команда usage читает журнал запросов.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Dict, List, Optional, Sequence, Tuple

from task_profiles import task_profile

DEFAULT_BASE_URL = "https://hack-contest.hse-hack-club.ru/v1"
DEFAULT_MODEL = "Qwen/Qwen3-Coder-Next"
HERE = Path(__file__).resolve().parent

LANG_BY_SUFFIX = {".py": "python", ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp", ".c": "c", ".java": "java"}
MAX_INPUT_BYTES = 2 * 1024 * 1024  # явный вход больше 2 МБ модель всё равно не напишет



class QwenError(RuntimeError):
    """Общая ошибка обращения к модели."""


class QwenAuthError(QwenError):
    """401/403: неверный ключ, этап закрыт или организатор приостановил API."""


class QwenUnavailable(QwenError):
    """Повторы исчерпаны (лимиты, сервер недоступен)."""


class QwenParseError(QwenError):
    """Ответ модели не удалось разобрать в нужный формат."""

    def __init__(self, message: str, raw: str = ""):
        super().__init__(message)
        self.raw = raw



@dataclass
class TaskTools:
    generator: str   # Python: python gen.py <seed> <mode>, mode in small|random|max|edge
    validator: str   # Python: читает вход из stdin, код возврата 0 = вход допустим
    raw: str = ""    # полный ответ модели
    needs_checker: bool = False


@dataclass(frozen=True)
class TaskReview:
    validator: str
    valid_inputs: tuple[str, ...]
    invalid_inputs: tuple[str, ...]
    output_probes: tuple[tuple[str, str, bool], ...]
    needs_checker: bool


@dataclass
class HackSuggestion:
    bug: str                                          # объяснение ошибки от модели
    inputs: List[str] = field(default_factory=list)   # готовые входы, каждый оканчивается \n
    generators: List[str] = field(default_factory=list)  # программы, печатающие большой вход
    raw: str = ""



def load_key() -> str:
    for var in ("TEAM_API_KEY", "HACK_TOKEN"):
        value = os.environ.get(var, "").strip()
        if value:
            return value
    candidates = []
    if os.environ.get("HACK_TOKEN_FILE"):
        candidates.append(Path(os.environ["HACK_TOKEN_FILE"]))
    candidates += [HERE / ".secrets" / "participant.token", Path.cwd() / ".secrets" / "participant.token"]
    for path in candidates:
        if path.is_file():
            value = path.read_text(encoding="utf-8").strip()
            if value:
                return value
    raise QwenAuthError(
        "Нет ключа команды: задайте TEAM_API_KEY (или HACK_TOKEN) "
        "или положите ключ в .secrets/participant.token"
    )



def lang_of(path: Path) -> str:
    return LANG_BY_SUFFIX.get(path.suffix.lower(), path.suffix.lstrip(".") or "text")


def load_task(task_dir) -> Dict:
    """Читает папку задачи из архива кабинета: N/statement.md, N/N-correct.*, N/N-k.*"""
    d = Path(task_dir)
    tid = d.name
    statement = (d / "statement.md").read_text(encoding="utf-8")
    correct = next(iter(sorted(d.glob(f"{tid}-correct.*"))), None)
    solutions = {}
    for p in d.iterdir():
        m = re.fullmatch(rf"{re.escape(tid)}-(\d+)\.\w+", p.name)
        if m and p.is_file():
            solutions[f"{tid}-{m.group(1)}"] = p
    solutions = dict(sorted(solutions.items(), key=lambda kv: int(kv[0].split("-")[1])))
    return {"id": tid, "dir": d, "statement": statement, "correct": correct, "solutions": solutions}


def parse_limits(statement: str) -> Tuple[Optional[float], Optional[int]]:
    """Лимиты из условия в секундах CPU и МиБ."""
    t = m = None
    stage = re.search(r"Лимиты[^\n:]{0,64}(?:этапа|соревнования):\s*([\d.,]+)\s*секунд\w*\s*CPU,\s*(\d+)\s*МиБ", statement, re.I)
    if stage:
        t, m = float(stage.group(1).replace(",", ".")), int(stage.group(2))
    if t is None:
        mt = re.search(r"(?:Ограничение времени|Time limit(?: per test)?)\s*:\**\s*([\d.,]+)\s*"
                       r"(мс|ms|секунд\w*|сек|seconds?|secs?|s)\b", statement, re.I)
        if mt:
            t = float(mt.group(1).replace(",", "."))
            if mt.group(2).lower() in ("мс", "ms"):
                t /= 1000
    if m is None:
        mm = re.search(r"(?:Ограничение памяти|Memory limit(?: per test)?)\s*:\**\s*(\d+)\s*(?:МиБ|МБ|MiB|MB)\b",
                       statement, re.I)
        if mm:
            m = int(mm.group(1))
    return t, m


def parse_examples(statement: str) -> List[Tuple[str, str]]:
    """Блоки примеров с вводом и выводом из Markdown-условия."""
    heading = r"^[ \t]*(?:\#{1,6}[ \t]+)?(?:\*\*)?[ \t]*"
    fence = r"[ \t]*:?(?:\*\*)?[ \t]*:?[ \t]*\n\s*```[^\n]*\n(.*?)^[ \t]*```[ \t]*"
    pattern = re.compile(
        heading + r"(?:Ввод|Входные данные|(?:Sample )?Input(?: data)?)(?:[ \t]+\d+)?" + fence + r"\s*"
        + heading + r"(?:Вывод|Выходные данные|(?:Sample )?Output(?: data)?)(?:[ \t]+\d+)?" + fence,
        re.I | re.M | re.S,
    )
    return pattern.findall(statement)


def input_contract(statement: str) -> str:
    """Extract declared input sections and constraints, with a fallback for unstructured statements."""
    input_labels = {"input", "input data", "input format", "format of input", "ввод", "входные данные",
                    "формат ввода", "формат входных данных"}
    constraint_labels = {"constraints", "input constraints", "ограничения", "ограничения входных данных"}
    other_labels = {"output", "output format", "output data", "вывод", "выходные данные", "формат вывода",
                    "формат выходных данных", "example", "examples", "sample", "samples", "пример", "примеры"}
    sections = []
    heading = None
    body = []
    fence = None
    for line in statement.splitlines():
        clean = line.strip()
        if clean.startswith(("```", "~~~")):
            marker = clean[:3]
            if fence is None:
                fence = marker
            elif fence == marker:
                fence = None
            body.append(line)
            continue
        label = clean.lstrip("#").strip().strip("*: ").casefold()
        if fence is None and (clean.startswith("#") or label in input_labels | constraint_labels | other_labels):
            sections.append((heading, "\n".join(body).strip()))
            heading, body = label, []
        else:
            body.append(line)
    sections.append((heading, "\n".join(body).strip()))

    relevant = [(label, text) for label, text in sections
                if label in input_labels | constraint_labels and text and not text.startswith(("```", "~~~"))]
    if not any(label in input_labels for label, _ in relevant):
        return statement
    explicit_guarantees = [line.strip() for label, text in sections if label not in other_labels
                           and label not in input_labels | constraint_labels for line in text.splitlines()
                           if re.match(r"\s*(?:гарантируется\b|the input is guaranteed\b|it is guaranteed that the input\b)",
                                       line, re.I)]
    return "\n\n".join([*(f"{label}:\n{text}" for label, text in relevant), *explicit_guarantees])


def input_validation_prompt(statement: str, samples: Sequence[str]) -> str:
    return (
        "Validate only the input language and its explicit guarantees. Do not solve the task or enforce the "
        "property the contestant is asked to decide. Inputs whose correct answer is NO, impossible, or empty "
        "can be valid. Enforce token counts, bounds, and stated structural guarantees. Handle maximum sizes. "
        "Every official stdin sample listed here must exit 0; use its layout to resolve wording ambiguities.\n\n"
        f"Input specification:\n{input_contract(statement)}\n\n"
        f"Official stdin samples (all valid, JSON string array):\n{json.dumps(list(samples), ensure_ascii=False)}"
    )



_FENCE = re.compile(r"^[ \t]*```[ \t]*([\w+-]*)[^\n]*\n(.*?)^[ \t]*```[ \t]*\r?$", re.M | re.S)
_THINK = re.compile(r"<think>.*?</think>", re.S | re.I)
_PY_HINT = re.compile(r"^\s*(import |from \w[\w.]* import |def |print\(|if __name__)", re.M)
_INPUT_LANGS = {"", "input", "in", "text", "txt", "plaintext", "plain", "stdin", "test"}
_PY_LANGS = {"python", "py", "python3"}


def _strip_think(text: str) -> str:
    return _THINK.sub("", text or "").strip()


def code_blocks(text: str) -> List[Tuple[str, str, int]]:
    """[(метка языка, содержимое, позиция)] для всех ```-блоков."""
    return [(m.group(1).lower(), m.group(2), m.start()) for m in _FENCE.finditer(text)]


def _clean_input(s: str) -> str:
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    return s + "\n" if s and not s.endswith("\n") else s


def _compiles(code: str) -> Optional[str]:
    """None, если код компилируется; иначе текст ошибки."""
    try:
        compile(code, "<qwen>", "exec")
        return None
    except SyntaxError as e:  # noqa: PERF203
        return f"SyntaxError: {e.msg} (строка {e.lineno})"


def parse_tools(text: str) -> TaskTools:
    text = _strip_think(text)
    gen = val = None
    # Ищем заголовки за пределами блоков кода.
    spans = [(m.start(), m.end()) for m in _FENCE.finditer(text)]
    heads = [(m.start(), m.group(1).upper()) for m in re.finditer(r"(GENERATOR|VALIDATOR)", text, re.I)
             if not any(a <= m.start() < b for a, b in spans)]
    blocks = [b for b in code_blocks(text) if b[0] in _PY_LANGS or _PY_HINT.search(b[1])]
    for lang, body, pos in blocks:
        before = [h for h in heads if h[0] < pos]
        if not before:
            continue
        kind = before[-1][1]
        if kind == "GENERATOR" and gen is None:
            gen = body
        elif kind == "VALIDATOR" and val is None:
            val = body
    # Без заголовков используем порядок блоков.
    if gen is None or val is None:
        if len(blocks) >= 2:
            gen = gen or blocks[0][1]
            val = val or blocks[1][1]
    if not gen or not val:
        raise QwenParseError("В ответе нет двух блоков кода (генератор и валидатор)", text)
    if gen.strip() == val.strip():
        raise QwenParseError("Qwen вернул один и тот же код генератора и валидатора", text)
    for name, code in (("генератор", gen), ("валидатор", val)):
        err = _compiles(code)
        if err:
            raise QwenParseError(f"{name}: {err}", text)
    mode = re.search(r"(?im)^[#* \t]*COMPARISON\s*:\s*(checker|tokens)\b", text)
    return TaskTools(generator=gen.rstrip() + "\n", validator=val.rstrip() + "\n", raw=text,
                     needs_checker=bool(mode and mode.group(1).lower() == "checker"))


def parse_review(text: str) -> TaskReview:
    blocks = code_blocks(_strip_think(text))
    validator = next((body for lang, body, _ in blocks if lang in _PY_LANGS), None)
    if not validator or _compiles(validator) is not None:
        raise QwenParseError("Ревью Qwen не содержит рабочего валидатора", text)
    metadata = next((body for lang, body, _ in blocks if lang == "json"), "{}")
    try:
        data = json.loads(metadata)
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}

    def cases(key: str) -> tuple[str, ...]:
        values = data.get(key)
        if not isinstance(values, list):
            return ()
        return tuple(_clean_input(value) for value in values[:6] if isinstance(value, str) and len(value) <= 2000)

    probes = []
    outputs = data.get("outputs")
    for row in outputs[:4] if isinstance(outputs, list) else ():
        if not isinstance(row, dict):
            continue
        stdin, stdout, accepted = row.get("input"), row.get("output"), row.get("accepted")
        if (isinstance(stdin, str) and isinstance(stdout, str) and type(accepted) is bool
                and max(len(stdin), len(stdout)) <= 2000):
            probes.append((_clean_input(stdin), _clean_input(stdout), accepted))
    mode = data.get("comparison", data.get("checker"))
    return TaskReview(validator, cases("valid_inputs"), cases("invalid_inputs"), tuple(probes), mode == "checker")


def parse_hack(text: str) -> HackSuggestion:
    text = _strip_think(text)
    bug_m = re.search(r"BUG\s*:\s*(.+)", text)
    bug = bug_m.group(1).strip() if bug_m else ""
    inputs: List[str] = []
    generators: List[str] = []
    blocks = code_blocks(text)
    # Если есть метка ```input, неподписанные блоки — скорее всего ожидаемый вывод.
    labeled = {"input", "in", "stdin", "test"}
    allowed = labeled if any(lang in labeled for lang, _, _ in blocks) else _INPUT_LANGS
    for lang, body, _ in blocks:
        is_py = lang in _PY_LANGS or (lang in _INPUT_LANGS - labeled and _PY_HINT.search(body))
        if is_py:
            if _compiles(body) is None and body.strip():
                generators.append(body.rstrip() + "\n")
            continue
        if lang not in allowed:
            continue  # cpp, output и прочее: это не тест
        inp = _clean_input(body)
        if not inp:
            continue
        if len(inp.encode("utf-8")) > MAX_INPUT_BYTES:
            continue
        if inp not in inputs:
            inputs.append(inp)
    return HackSuggestion(bug=bug, inputs=inputs, generators=generators, raw=text)



SYSTEM = (
    "You are an expert competitive programmer who builds stress-testing harnesses and "
    "finds counter-tests (hacks) for wrong solutions, like on Codeforces. "
    "Follow the requested output format exactly. No explanations outside the format."
)


def _fence(code: str, lang: str) -> str:
    return f"```{lang}\n{code.rstrip()}\n```"


def tools_prompt(statement: str, correct_code: Optional[str] = None, correct_lang: str = "") -> str:
    parts = [
        "Problem statement:",
        "<statement>",
        statement.strip(),
        "</statement>",
    ]
    if correct_code:
        parts += ["Correct reference solution:", _fence(correct_code, correct_lang)]
    parts.append(input_validation_prompt(statement, [stdin for stdin, _ in parse_examples(statement)]))
    parts.append(
        """
Write two Python 3 programs (standard library only).

1) GENERATOR. Usage: `python gen.py <seed> <mode>`, mode is one of: small, random, max, edge.
   It reads nothing from stdin and prints exactly ONE test input to stdout, in the exact input format.
   Use random.Random(seed) so the output is deterministic for a given seed.
   - small: tiny sizes and values (e.g. n <= 5, values <= 10) — good for brute-force style search;
   - random: medium sizes, random values over the full allowed range;
   - max: maximum sizes and values allowed by the constraints (for time limit and overflow tests);
     must finish in under 5 seconds;
   - edge: boundary cases chosen by seed: minimum/maximum values, all equal elements,
     degenerate structures, values near 2^31 and 2^63 if allowed.
   Every generated input MUST satisfy all constraints of the statement.

2) VALIDATOR. Usage: `python validate.py < input.txt`.
   Exit code 0 if the input strictly matches the format and all constraints, otherwise print
   the reason to stderr and exit with code 1. Check token counts, integer ranges, string
   alphabets/lengths, distinctness and other guarantees stated in the problem.
   Tolerate trailing spaces and a missing or extra final newline.
   Do NOT reject an input only because the situation it describes is contradictory or has no
   unique answer, if the statement defines an output for that case (for example "print -1").

Output format: start with `COMPARISON: checker` if several distinct outputs may be correct for
the same input, or if numeric tolerance matters. Otherwise start with `COMPARISON: tokens`.
Then write `### GENERATOR`, one fenced Python block, `### VALIDATOR`, and one fenced Python block.
""".strip()
    )
    return "\n".join(parts)


def hack_prompt(
    statement: str,
    wrong_code: str,
    wrong_lang: str,
    correct_code: Optional[str],
    correct_lang: str,
    n: int,
    time_limit: Optional[float],
    survived: Optional[Sequence[str]],
) -> str:
    tl = f"{time_limit:g} s" if time_limit else "as in the statement"
    parts = [
        "Problem statement (Russian):",
        "<statement>",
        statement.strip(),
        "</statement>",
    ]
    if correct_code:
        parts += ["Correct reference solution:", _fence(correct_code, correct_lang)]
    parts += ["WRONG solution to hack:", _fence(wrong_code, wrong_lang)]
    if survived:
        shown = []
        for s in list(survived)[:5]:
            s = s if len(s) <= 300 else s[:300] + "\n[truncated]"
            shown.append(_fence(s, "input"))
        parts += ["These inputs did NOT break the wrong solution (avoid similar ones):", *shown]
    parts.append(
        f"""
Time limit: {tl} (CPU). A hack counts if the input satisfies ALL constraints of the statement and
the wrong solution gives a wrong answer, crashes, or exceeds the time limit.

Compare the wrong solution with the statement and reference. Give up to {n} counter-tests.
Prefer a single input with a clear failure. Give the test or generator before any explanation.
   - A small test: put the whole input in a block marked ```input
   - A test that must be large (time limit, big numbers, deep recursion): instead give a
     Python 3 program in a ```python block that prints that input to stdout
     (standard library only, deterministic, runs in under 5 seconds).
Close each block with a line containing three backticks. Use no placeholders or solution code.
After the blocks, explain the failure in one line as `BUG: <short explanation>`.
""".strip()
    )
    return "\n".join(parts)



def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _retry_after(headers) -> Optional[float]:
    if not headers:
        return None
    value = headers.get("Retry-After")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


class QwenClient:
    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        cache_dir="./.qwen_cache",
        log_path="./logs/qwen_calls.jsonl",
        timeout: float = 300.0,
        max_retries: int = 6,
        max_parallel: int = 2,
        max_requests: int | None = None,
    ):
        # При обрыве запроса резерв квоты может остаться списанным.
        self.api_key = api_key or load_key()
        self.base_url = (base_url or os.environ.get("QWEN_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.model = model or os.environ.get("QWEN_MODEL") or DEFAULT_MODEL
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.log_path = Path(log_path) if log_path else None
        self.timeout = timeout
        self.max_retries = max_retries
        self._sem = threading.BoundedSemaphore(max(1, max_parallel))
        self._log_lock = threading.Lock()
        self._request_budget = max_requests
        self._request_lock = threading.Lock()
        # Оставшееся время запуска в секундах. Агент задаёт его, чтобы уложиться в лимит проверки.
        self.time_left = None

    def _seconds_left(self) -> Optional[float]:
        return None if self.time_left is None else self.time_left()


    def chat(
        self,
        messages: List[Dict[str, str]],
        *,
        max_tokens: int = 3000,
        temperature: float = 0.2,
        tag: str = "",
        cache_salt: str = "",
        use_cache: bool = True,
        allow_partial: bool = False,
    ) -> str:
        """Один запрос к /chat/completions. Возвращает текст ответа."""
        key = self._cache_key(messages, max_tokens, temperature, cache_salt)
        if use_cache:
            cached = self._cache_get(key)
            if cached is not None:
                self._log({"tag": tag, "ok": True, "cached": True})
                return cached
        body = {
            "model": self.model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        data = self._post_with_retries(body, tag)
        try:
            choice = data["choices"][0]
            text = choice["message"]["content"]
            finish_reason = choice.get("finish_reason")
        except (KeyError, IndexError, TypeError, AttributeError) as e:
            raise QwenError("API Qwen вернул ответ без текстового сообщения") from e
        if finish_reason == "content_filter":
            raise QwenError("Qwen остановил ответ досрочно (content_filter)")
        if finish_reason == "length" and not allow_partial:
            raise QwenParseError("Qwen остановил ответ досрочно (length)")
        if not isinstance(text, str):
            raise QwenError("API Qwen вернул ответ без текстового сообщения")
        text = _strip_think(text)
        if not text:
            raise QwenError("Qwen вернул пустой ответ")
        if finish_reason != "length":
            self._cache_put(key, text, data.get("usage"))
        return text

    def _post(self, body: Dict, timeout: Optional[float] = None) -> Dict:
        request = urllib.request.Request(
            self.base_url + "/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Authorization": "Bearer " + self.api_key,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
        if not isinstance(data, dict):
            raise QwenError("API Qwen вернул неожиданный формат JSON")
        return data

    def _post_with_retries(self, body: Dict, tag: str) -> Dict:
        delay = 5.0
        last_error = ""
        for attempt in range(self.max_retries + 1):
            started = time.time()
            wait = delay
            left = self._seconds_left()
            if left is not None and left < 20:
                raise QwenUnavailable("Не хватает времени запуска на запрос к Qwen")
            timeout = self.timeout if left is None else max(10.0, min(self.timeout, left - 5))
            try:
                with self._sem:
                    with self._request_lock:
                        if self._request_budget is not None:
                            if self._request_budget <= 0:
                                raise QwenUnavailable("Исчерпан бюджет сетевых запросов Qwen")
                            self._request_budget -= 1
                    data = self._post(body, timeout)
                usage = data.get("usage")
                if not isinstance(usage, dict):
                    usage = {}
                choices = data.get("choices")
                choice = choices[0] if isinstance(choices, list) and choices else None
                self._log({
                    "tag": tag, "ok": True, "attempt": attempt,
                    "latency_s": round(time.time() - started, 2),
                    "prompt_tokens": usage.get("prompt_tokens"),
                    "completion_tokens": usage.get("completion_tokens"),
                    "finish_reason": choice.get("finish_reason") if isinstance(choice, dict) else None,
                })
                return data
            except urllib.error.HTTPError as e:
                detail = e.read().decode("utf-8", "replace")[:500]
                self._log({"tag": tag, "ok": False, "attempt": attempt, "status": e.code, "error": detail})
                if e.code in (401, 403):
                    raise QwenAuthError(f"HTTP {e.code}: {detail}") from None
                if e.code == 429 or e.code >= 500:
                    last_error = f"HTTP {e.code}: {detail}"
                    wait = _retry_after(e.headers) or delay
                else:
                    raise QwenError(f"HTTP {e.code}: {detail}") from None
            except (urllib.error.URLError, OSError, ValueError) as e:
                last_error = f"{type(e).__name__}: {e}"
                self._log({"tag": tag, "ok": False, "attempt": attempt, "error": last_error})
            if attempt < self.max_retries:
                pause = min(wait, 120.0)
                left = self._seconds_left()
                if left is not None:
                    if left - pause < 20:
                        break
                    pause = max(0.0, pause)
                time.sleep(pause)
                delay = min(delay * 2, 120.0)
        raise QwenUnavailable(f"Модель недоступна после {self.max_retries + 1} попыток: {last_error}")


    def task_tools(
        self,
        statement: str,
        *,
        task_id: str = "",
        correct_code: Optional[str] = None,
        correct_lang: str = "",
        previous: Optional[TaskTools] = None,
        error: Optional[str] = None,
        attempt: int = 0,
    ) -> TaskTools:
        """Генератор и валидатор для задачи.

        Если валидатор отверг пример из условия или генератор упал, вызовите ещё раз
        с previous=<прошлый результат> и error=<что пошло не так> — модель исправит код.
        """
        messages = [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": tools_prompt(statement, correct_code, correct_lang)},
        ]
        if previous is not None and error:
            messages += [
                {"role": "assistant", "content": previous.raw},
                {"role": "user", "content": (
                    "Your programs have a problem:\n" + error.strip()[:2000] +
                    "\nFix it. Keep the COMPARISON line and the two labeled Python blocks."
                )},
            ]
        text = self.chat(
            messages, max_tokens=4000, temperature=0.2 if attempt == 0 else 0.6,
            tag=f"tools:{task_id}", cache_salt=f"a{attempt}",
        )
        return parse_tools(text)

    def task_review(self, statement: str, *, task_id: str, samples: Sequence[str] = ()) -> TaskReview:
        prompt = (
            "Write an independent validator. Return two fenced blocks. The first block is python, a standalone "
            "stdin validator using the standard library and exiting 0 for valid input and 1 for invalid input. "
            "The second block is json with arrays valid_inputs and invalid_inputs, each with up to six short "
            "stdin strings. Include a well-shaped input that violates a structural guarantee when applicable.\n\n"
            + input_validation_prompt(statement, samples)
        )
        text = self.chat([{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
                         max_tokens=4800, temperature=0.15, tag=f"review:{task_id}", allow_partial=True)
        return parse_review(text)

    def input_validator(self, statement: str, *, task_id: str, samples: Sequence[str], previous: str,
                        feedback: str, confirming: bool, attempt: int) -> str:
        prompt = (
            "Return a single fenced Python 3 program that validates stdin, exits 0 for valid input and 1 otherwise. "
            "Use only the standard library.\n\n" + input_validation_prompt(statement, samples)
        )
        if previous:
            prompt += "\n\nCorrect or replace this validator:\n" + _fence(previous, "python")
        if feedback:
            prompt += "\n\nObserved failure:\n" + feedback[:2400]
        role = "confirm" if confirming else "primary"
        text = self.chat([{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
                         max_tokens=4200, temperature=0.15 if attempt == 0 else 0.35,
                         tag=f"validator:{task_id}:{role}", cache_salt=str(attempt), allow_partial=True)
        for language, source, _ in code_blocks(text):
            if language in _PY_LANGS and source.strip() and _compiles(source) is None:
                return source
        raise QwenParseError("Qwen не вернул рабочий валидатор", text)

    def repair_generator(self, statement: str, *, task_id: str, samples: Sequence[str], previous: str,
                         feedback: str) -> str:
        prompt = (
            "Repair the existing stdin test generator. Return a single fenced Python 3 program using only "
            "the standard library. It receives seed and mode (small, edge, random, or max) as arguments and "
            "prints exactly one valid input. Honour the input constraints in every mode and finish within 5 seconds.\n\n"
            + input_validation_prompt(statement, samples)
            + "\n\nExisting generator:\n" + _fence(previous, "python")
            + "\n\nObserved failure:\n" + feedback[:2400]
        )
        text = self.chat([{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
                         max_tokens=4200, temperature=0.2, tag=f"generator:{task_id}:repair", allow_partial=True)
        for language, source, _ in code_blocks(text):
            if language in _PY_LANGS and source.strip() and _compiles(source) is None:
                return source
        raise QwenParseError("Qwen не вернул рабочий генератор", text)

    def task_checker(self, statement: str, *, task_id: str, correct_code: str, correct_lang: str,
                     feedback: str = "", confirming: bool = False, previous: str = "") -> str:
        prompt = (
            "Write a standalone Python 3 output checker for this non-interactive programming problem.\n"
            "Run it as python checker.py input.txt output.txt answer.txt. Use sys.argv[1:4].\n"
            "Return 0 for every valid candidate answer, 1 for an incorrect or malformed candidate, "
            "and 3 if the supplied input or reference is broken. Respect output tolerances and all constraints. "
            "Parse input and reference separately from candidate output. Missing fields, invalid numeric tokens, "
            "or parse errors in candidate output must exit 1 even if a conversion raises an exception. "
            "Use exit 3 only when input or reference is independently invalid. Respect allowed whitespace. "
            "For constructive or optimization problems validate the candidate's structure and objective; "
            "compare the objective to the reference if needed, never the literal representation. "
            "Leave the input files untouched. Use the standard library and handle maximum sizes. "
            "Return one fenced Python block only.\n\n"
            f"Statement:\n{statement}\n\nReference solution:\n{_fence(correct_code, correct_lang)}"
        )
        if confirming:
            prompt += ("\nImplement a separate judge from the statement. Derive a direct feasibility predicate "
                       "for the submitted answer. Compare only the objective to the reference when needed. "
                       "Watch for different valid answers, rounding, and whitespace allowed by the protocol.")
        if previous:
            prompt += "\n\nCorrect this previous checker:\n" + _fence(previous, "python")
        if feedback:
            prompt += "\n\nThe previous checker failed this self-check: " + feedback
        text = self.chat([{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
                         max_tokens=4200, temperature=0.25 if confirming else 0.1,
                         tag=f"checker:{task_id}" + (":confirm" if confirming else ""), allow_partial=True)
        for lang, source, _ in code_blocks(text):
            if (lang in _PY_LANGS or _PY_HINT.search(source)) and source.strip() and _compiles(source) is None:
                return source.rstrip() + "\n"
        raise QwenParseError("Модель не вернула рабочий исходник чекера", text)

    def hack(
        self,
        statement: str,
        wrong_code: str,
        *,
        wrong_lang: str = "",
        correct_code: Optional[str] = None,
        correct_lang: str = "",
        task_id: str = "",
        solution_id: str = "",
        n: int = 5,
        time_limit: Optional[float] = None,
        survived: Optional[Sequence[str]] = None,
        rejected: Optional[Sequence[str]] = None,
        attempt: int = 0,
    ) -> HackSuggestion:
        """Точечный запрос на взлом одного решения. attempt>0 даёт новый, более разнообразный ответ."""
        if time_limit is None:
            time_limit = parse_limits(statement)[0]
        prompt = hack_prompt(statement, wrong_code, wrong_lang, correct_code, correct_lang,
                             n, time_limit, survived)
        if rejected:
            prompt += "\n\nThe local validators rejected these earlier inputs. Avoid this failure and choose a valid case:\n"
            prompt += "\n".join(repr(test[:300]) for test in rejected[-3:])
        text = self.chat(
            [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
            max_tokens=4500, temperature=0.3 if attempt == 0 else 0.8,
            tag=f"hack:{solution_id or task_id}", cache_salt=f"a{attempt}", allow_partial=True,
        )
        return parse_hack(text)


    def _cache_key(self, messages, max_tokens, temperature, salt) -> str:
        payload = json.dumps([self.model, messages, max_tokens, temperature, salt],
                             ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]

    def _cache_get(self, key: str) -> Optional[str]:
        if not self.cache_dir:
            return None
        path = self.cache_dir / f"{key}.json"
        if not path.is_file():
            return None
        try:
            text = json.loads(path.read_text(encoding="utf-8"))["text"]
            return text if isinstance(text, str) and text.strip() else None
        except (ValueError, KeyError, OSError, TypeError):
            return None

    def _cache_put(self, key: str, text: str, usage) -> None:
        if not self.cache_dir:
            return
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        file = NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.cache_dir, delete=False)
        tmp = Path(file.name)
        try:
            with file:
                json.dump({"text": text, "usage": usage, "time": _now_iso()}, file, ensure_ascii=False)
            tmp.replace(self.cache_dir / f"{key}.json")
        finally:
            tmp.unlink(missing_ok=True)

    def _log(self, record: Dict) -> None:
        if not self.log_path:
            return
        record = {"time": _now_iso(), **record}
        with self._log_lock:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")


def usage_summary(log_path="./logs/qwen_calls.jsonl") -> Dict:
    """Сколько токенов потратил ЭТОТ компьютер за последний час и всего (квота общая на команду)."""
    path = Path(log_path)
    out = {"calls": 0, "cached": 0, "errors": 0,
           "prompt_tokens_total": 0, "completion_tokens_total": 0,
           "prompt_tokens_last_hour": 0, "completion_tokens_last_hour": 0}
    if not path.is_file():
        return out
    hour_ago = time.time() - 3600
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("cached"):
            out["cached"] += 1
            continue
        if not r.get("ok"):
            out["errors"] += 1
            continue
        out["calls"] += 1
        p, c = r.get("prompt_tokens") or 0, r.get("completion_tokens") or 0
        out["prompt_tokens_total"] += p
        out["completion_tokens_total"] += c
        try:
            ts = datetime.fromisoformat(r["time"]).timestamp()
        except (KeyError, ValueError):
            ts = 0
        if ts >= hour_ago:
            out["prompt_tokens_last_hour"] += p
            out["completion_tokens_last_hour"] += c
    return out



def _cmd_ping(client: QwenClient, args) -> int:
    text = client.chat([{"role": "user", "content": "Reply with the single word: pong"}],
                       max_tokens=8, temperature=0.0, tag="ping", use_cache=False)
    print(json.dumps({"ok": True, "model": client.model, "reply": text}, ensure_ascii=False))
    return 0


def _cmd_tools(client: QwenClient, args) -> int:
    task = load_task(args.task_dir)
    correct = task["correct"]
    tools = client.task_tools(
        task["statement"], task_id=task["id"],
        correct_code=correct.read_text(encoding="utf-8") if (args.with_correct and correct) else None,
        correct_lang=lang_of(correct) if correct else "",
        attempt=args.attempt,
    )
    out = Path(args.out) if args.out else Path("work").joinpath(*task_profile(task).tools_key)
    out.mkdir(parents=True, exist_ok=True)
    (out / "gen.py").write_text(tools.generator, encoding="utf-8")
    (out / "validate.py").write_text(tools.validator, encoding="utf-8")
    examples = parse_examples(task["statement"])
    for i, (inp, _) in enumerate(examples, 1):
        (out / f"sample-{i}.in").write_text(inp, encoding="utf-8")
    print(json.dumps({"task": task["id"], "generator": str(out / "gen.py"),
                      "validator": str(out / "validate.py"),
                      "samples": [str(out / f"sample-{i}.in") for i in range(1, len(examples) + 1)]},
                     ensure_ascii=False))
    return 0


def _cmd_hack(client: QwenClient, args) -> int:
    task = load_task(args.task_dir)
    sid = args.solution if "-" in args.solution else f"{task['id']}-{args.solution}"
    if sid not in task["solutions"]:
        print(json.dumps({"error": f"нет решения {sid}", "known": list(task["solutions"])}, ensure_ascii=False))
        return 1
    wrong = task["solutions"][sid]
    correct = task["correct"]
    survived = [Path(p).read_text(encoding="utf-8") for p in (args.survived or [])]
    res = client.hack(
        task["statement"], wrong.read_text(encoding="utf-8"), wrong_lang=lang_of(wrong),
        correct_code=correct.read_text(encoding="utf-8") if (correct and not args.no_correct) else None,
        correct_lang=lang_of(correct) if correct else "",
        task_id=task["id"], solution_id=sid, n=args.n, survived=survived, attempt=args.attempt,
    )
    out = Path(args.out or Path("work") / task["id"] / "qwen")
    out.mkdir(parents=True, exist_ok=True)
    files, gens = [], []
    for i, inp in enumerate(res.inputs, 1):
        p = out / f"{sid}-a{args.attempt}-{i}.in"
        p.write_text(inp, encoding="utf-8")
        files.append(str(p))
    for i, code in enumerate(res.generators, 1):
        p = out / f"{sid}-a{args.attempt}-{i}.gen.py"
        p.write_text(code, encoding="utf-8")
        gens.append(str(p))
    print(json.dumps({"solution": sid, "bug": res.bug, "inputs": files, "generators": gens},
                     ensure_ascii=False))
    return 0


def main(argv=None) -> int:
    # Консоль Windows (cp866/cp1251) падает на символах вроде «≤» из ответа модели.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Qwen-клиент хак-контеста")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("ping", help="проверить ключ и доступ к модели (~20 токенов)")
    p_tools = sub.add_parser("tools", help="генератор и валидатор для задачи")
    p_tools.add_argument("task_dir")
    p_tools.add_argument("--out")
    p_tools.add_argument("--with-correct", action="store_true", help="добавить в запрос эталонное решение")
    p_tools.add_argument("--attempt", type=int, default=0)
    p_hack = sub.add_parser("hack", help="точечный запрос на взлом одного решения")
    p_hack.add_argument("task_dir")
    p_hack.add_argument("solution", help="например 1-3 или просто 3")
    p_hack.add_argument("-n", type=int, default=5)
    p_hack.add_argument("--out")
    p_hack.add_argument("--attempt", type=int, default=0)
    p_hack.add_argument("--no-correct", action="store_true", help="не отправлять эталон (экономит токены)")
    p_hack.add_argument("--survived", nargs="*", help="файлы входов, которые решение пережило")
    sub.add_parser("usage", help="расход токенов по журналу")
    args = parser.parse_args(argv)

    if args.command == "usage":
        print(json.dumps(usage_summary(), ensure_ascii=False, indent=1))
        return 0
    try:
        client = QwenClient()
        return {"ping": _cmd_ping, "tools": _cmd_tools, "hack": _cmd_hack}[args.command](client, args)
    except QwenParseError as e:
        print(json.dumps({"error": "parse", "message": str(e), "raw": e.raw[:3000]}, ensure_ascii=False))
        return 2
    except QwenError as e:
        print(json.dumps({"error": type(e).__name__, "message": str(e)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
