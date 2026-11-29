"""Генераторы и валидаторы для задач онлайн-этапа."""
from __future__ import annotations

import argparse
import itertools
import math
import random
import re
import sys
from pathlib import Path
from typing import Iterator

if hasattr(sys, "set_int_max_str_digits"):
    sys.set_int_max_str_digits(0)

PROBLEMS_DIR = Path(__file__).resolve().parent / "problems"
PROBLEM_IDS = tuple(range(1, 11))
STRATEGY_ORDER = ("samples", "small", "boundary", "random", "max")

_INT_RE = re.compile(r"-?[0-9]+")
_SAMPLE_RE = re.compile(
    r"\*\*Ввод\*\*\s*```\s*(.*?)\s*```\s*\*\*Вывод\*\*\s*```\s*(.*?)\s*```",
    re.S,
)


def parse_samples(statement_text: str) -> list[tuple[str, str]]:
    return [
        (inp.strip() + "\n", out.strip() + "\n")
        for inp, out in _SAMPLE_RE.findall(statement_text)
    ]


def _is_int(tok: str) -> bool:
    return bool(_INT_RE.fullmatch(tok))


def _all_ints(toks) -> bool:
    return all(_is_int(t) for t in toks)


def _body_lines(data: str) -> list[str]:
    lines = data.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def _fmt_row(vals) -> str:
    return " ".join(map(str, vals)) + "\n"


# 1. Скорая помощь

def _p1_small(rng):
    for combo in itertools.product(range(1, 4), repeat=5):
        yield _fmt_row(combo)


def _p1_boundary(rng):
    cases = [
        (3, 2, 2, 2, 1),          # противоречивые данные, ответ -1 -1
        (1, 1, 1, 1, 1),
        (11, 1, 1, 1, 1),
        (5, 2, 7, 3, 3),          # N2 > M
        (2, 1, 1, 1, 1),
        (7, 3, 7, 2, 2),
        (1, 1, 10**6, 10**6, 1),
        (10**6, 10**6, 1, 1, 1),
        (10**6, 1, 1, 1, 1),
        (1, 2, 10**6, 1, 2),
        (10**6, 10**6, 10**6, 1, 10**6),
        (10**6, 1, 10**6, 1, 1),
    ]
    for c in cases:
        yield _fmt_row(c)


def _p1_random(rng):
    for _ in range(60):
        if rng.random() < 0.5:
            vals = [rng.randint(1, 10**6) for _ in range(5)]
        else:
            M = rng.randint(1, 100)
            x = rng.randint(1, 100)
            P2 = rng.randint(1, 100)
            N2 = rng.randint(1, M)
            K2 = ((P2 - 1) * M + N2 - 1) * x + rng.randint(1, x)
            K1 = rng.randint(1, 10**6)
            vals = [K1, M, K2, P2, N2]
        yield _fmt_row(vals)


def _p1_max(rng):
    cases = [
        (10**6,) * 5,
        (10**6, 1, 1, 1, 1),
        (1, 2, 10**6, 1, 2),
        (10**6, 10**6, 10**6, 10**6, 1),
        (1, 1, 10**6, 1, 1),
    ]
    for c in cases:
        yield _fmt_row(c)


def _p1_validate(data):
    toks = data.split()
    if len(toks) != 5 or not _all_ints(toks):
        return False
    return all(1 <= int(t) <= 10**6 for t in toks)


# 2. Алгоритм Евклида

def _fib_upto(limit):
    a, b = 1, 1
    while b <= limit:
        yield a, b
        a, b = b, a + b


def _p2_small(rng):
    for a, b in itertools.product(range(1, 13), repeat=2):
        yield f"{a}\n{b}\n"


def _p2_boundary(rng):
    cases = [
        (1, 1), (1, 10**9), (10**9, 1), (10**9, 10**9),
        (10**9, 10**9 - 1), (10**9 - 1, 10**9),
        (2**29, 2**28), (2**28, 2**29),
        (999999999, 10**9), (10**9, 500000000),
    ]
    cases += list(_fib_upto(10**9))[-3:]
    for a, b in cases:
        yield f"{a}\n{b}\n"


def _p2_random(rng):
    for _ in range(60):
        if rng.random() < 0.5:
            a, b = rng.randint(1, 10**9), rng.randint(1, 10**9)
        else:
            g = rng.randint(1, 10**6)
            a = g * rng.randint(1, 1000)
            b = g * rng.randint(1, 1000)
            if a > 10**9 or b > 10**9:
                continue
        yield f"{a}\n{b}\n"


def _p2_max(rng):
    cases = [(433494437, 701408733), (701408733, 433494437),
             (10**9, 10**9 - 1), (999999937, 999999893)]
    for a, b in cases:
        yield f"{a}\n{b}\n"


def _p2_validate(data):
    toks = data.split()
    if len(toks) != 2 or not _all_ints(toks):
        return False
    return all(1 <= int(t) <= 10**9 for t in toks)


# 3. Файловый менеджер

def _b26(i, width):
    s = ""
    while i:
        s = chr(ord("a") + i % 26) + s
        i //= 26
    return s.rjust(width, "a")


def _p3_test(names, targets):
    return (f"{len(names)}\n" + "\n".join(names) + "\n"
            + f"{len(targets)}\n" + _fmt_row(targets))


def _p3_small(rng):
    bases = [["a", "b", "c", "d"], ["a", "aa", "aaa", "aaaa"],
             ["ab", "ba", "aab", "bba"]]
    for base in bases:
        for n in range(1, 5):
            names = base[:n]
            for k in (1, 2):
                for targets in itertools.product(range(1, n + 1), repeat=k):
                    yield _p3_test(names, targets)


def _p3_boundary(rng):
    yield _p3_test(["a" * i for i in range(1, 51)], [50, 1, 25, 50, 2, 2])
    yield _p3_test(["a" * 1999 + "b", "a" * 2000, "a" * 1998 + "bb"], [2, 1, 3, 2])
    prefix = "a" * 1990
    yield _p3_test([prefix + _b26(i, 10) for i in range(20)],
                   [20, 1, 10, 20, 2, 19])
    yield _p3_test(["b", "c", "d", "a"], [4, 1, 4, 3])
    yield _p3_test(["x", "y"], [1, 1, 2, 2, 1, 2, 1, 2, 2, 1])
    yield _p3_test(["a" * i for i in range(1, 1001)],
                   [1000, 1, 500, 999, 2, 750, 3, 900, 4, 800])


def _p3_random(rng):
    for _ in range(40):
        n = rng.randint(1, 30)
        names = set()
        while len(names) < n:
            names.add("".join(rng.choice("abcdefghijklmnopqrstuvwxyz")
                              for _ in range(rng.randint(1, 8))))
        names = sorted(names)
        rng.shuffle(names)
        targets = [rng.randint(1, n) for _ in range(rng.randint(1, 10))]
        yield _p3_test(names, targets)


def _p3_max(rng):
    prefix = "a" * 1990
    yield _p3_test([prefix + _b26(i, 10) for i in range(1000)],
                   [1000, 1, 999, 2, 500, 501, 750, 250, 1000, 1])
    yield _p3_test(["a" * i for i in range(1, 1001)],
                   [1000, 1, 1000, 1, 999, 2, 999, 2, 500, 500])
    names = ["".join(rng.choice("abcdefghijklmnopqrstuvwxyz")
                     for _ in range(2000)) for _ in range(1000)]
    yield _p3_test(names, [rng.randint(1, 1000) for _ in range(10)])


def _p3_validate(data):
    lines = _body_lines(data)
    if len(lines) < 4:
        return False
    if not _is_int(lines[0]):
        return False
    n = int(lines[0])
    if not 1 <= n <= 1000 or len(lines) != n + 3:
        return False
    names = lines[1:n + 1]
    for name in names:
        if not 1 <= len(name) <= 2000 or not all("a" <= c <= "z" for c in name):
            return False
    if len(set(names)) != n:
        return False
    if not _is_int(lines[n + 1]):
        return False
    k = int(lines[n + 1])
    if not 1 <= k <= 10:
        return False
    toks = lines[n + 2].split()
    if len(toks) != k or not _all_ints(toks):
        return False
    return all(1 <= int(t) <= n for t in toks)


# 4. Рюкзак

def _p4_test(n, M, ms, cs):
    return f"{n} {M}\n" + _fmt_row(ms) + _fmt_row(cs)


def _p4_small(rng):
    for n in range(1, 4):
        for M in (1, 2, 3):
            for ms in itertools.product((1, 2), repeat=n):
                for cs in itertools.product((1, 2), repeat=n):
                    yield _p4_test(n, M, ms, cs)


def _p4_boundary(rng):
    cases = [
        (1, 1, [2], [1]),
        (1, 1, [1], [100]),
        (1, 10000, [100], [100]),
        (100, 10000, [100] * 100, [100] * 100),
        (100, 9999, [100] * 100, [100] * 100),
        (100, 1, [1] * 100, [100] * 100),
        (3, 10, [5, 5, 5], [10, 10, 10]),
        (100, 10000, [1] * 100, [1] * 100),
        (5, 15, [3, 4, 5, 6, 7], [4, 5, 6, 7, 8]),
        (2, 100, [100, 100], [100, 100]),
    ]
    for n, M, ms, cs in cases:
        yield _p4_test(n, M, ms, cs)


def _p4_random(rng):
    for _ in range(60):
        n = rng.randint(1, 100)
        M = rng.randint(1, 10000)
        ms = [rng.randint(1, 100) for _ in range(n)]
        cs = [rng.randint(1, 100) for _ in range(n)]
        yield _p4_test(n, M, ms, cs)


def _p4_max(rng):
    yield _p4_test(100, 10000, [rng.choice((99, 100)) for _ in range(100)],
                   [rng.choice((99, 100)) for _ in range(100)])
    yield _p4_test(100, 10000, [100] * 100, [100] * 100)
    yield _p4_test(100, 10000, [1] * 100, [100] * 100)
    yield _p4_test(100, 9999, [99] * 99 + [100], [100] * 100)


def _p4_validate(data):
    toks = data.split()
    if len(toks) < 2 or not _all_ints(toks[:2]):
        return False
    n, M = int(toks[0]), int(toks[1])
    if not (1 <= n <= 100 and 1 <= M <= 10000):
        return False
    if len(toks) != 2 + 2 * n or not _all_ints(toks[2:]):
        return False
    return all(1 <= int(t) <= 100 for t in toks[2:])


# 5. Кассы

def _p5_test(rows):
    return f"{len(rows)}\n" + "".join(_fmt_row(r) for r in rows)


def _p5_small(rng):
    times = [(0, 0), (0, 1), (12, 0), (23, 59)]
    intervals = [a + b for a in times for b in times]
    for iv in intervals:
        yield _p5_test([iv])
    for iv1, iv2 in itertools.product(intervals, repeat=2):
        yield _p5_test([iv1, iv2])


def _p5_boundary(rng):
    cases = [
        [(0, 0, 0, 0)],
        [(23, 59, 0, 0)],
        [(0, 0, 23, 59)],
        [(22, 0, 2, 0), (22, 0, 2, 0)],
        [(9, 30, 14, 0), (14, 0, 21, 0)],
        [(14, 0, 18, 0), (10, 0, 14, 1)],
        [(0, 0, 23, 59), (0, 0, 23, 59)],
        [(0, 0, 0, 0), (23, 59, 23, 59)],
        [(0, 1, 0, 0), (0, 0, 0, 1)],
        [(1, 0, 23, 0), (12, 0, 12, 0), (22, 0, 2, 0)],
    ]
    for rows in cases:
        yield _p5_test(rows)


def _p5_random(rng):
    for _ in range(40):
        n = rng.randint(1, 1000)
        rows = [(rng.randint(0, 23), rng.randint(0, 59),
                 rng.randint(0, 23), rng.randint(0, 59)) for _ in range(n)]
        yield _p5_test(rows)


def _p5_max(rng):
    yield _p5_test([(0, 0, 0, 0)] * 1000)
    yield _p5_test([(22, 0, 2, 0)] * 1000)
    yield _p5_test([(i % 24, 0, (i + 1) % 24, 0) for i in range(1000)])
    yield _p5_test([(rng.randint(0, 23), rng.randint(0, 59),
                     rng.randint(0, 23), rng.randint(0, 59))
                    for _ in range(1000)])


def _p5_validate(data):
    toks = data.split()
    if not toks or not _is_int(toks[0]):
        return False
    n = int(toks[0])
    if not 1 <= n <= 1000 or len(toks) != 1 + 4 * n or not _all_ints(toks[1:]):
        return False
    vals = list(map(int, toks[1:]))
    for i in range(0, len(vals), 4):
        h1, m1, h2, m2 = vals[i:i + 4]
        if not (0 <= h1 <= 23 and 0 <= m1 <= 59 and 0 <= h2 <= 23 and 0 <= m2 <= 59):
            return False
    return True


# 6. Интернет

def _p6_test(M, a):
    return f"{M}\n" + _fmt_row(a)


def _p6_small(rng):
    patterns = [[1] * 31, [i + 1 for i in range(31)],
                [3] + [1] * 30, [2 ** (i % 5) for i in range(31)]]
    for M in range(1, 16):
        for a in patterns:
            yield _p6_test(M, a)


def _p6_boundary(rng):
    cases = [
        (1, [1] * 31),
        (1, [10**9] * 31),
        (10**9, [10**9] + [1] * 30),
        (10**9, [1] * 30 + [10**9]),
        (10**9, [1] * 31),
        (10**9, [10**9] * 31),
        (2**29, [1] * 31),
        (2**29 + 1, [1] * 31),
        (11, [1, 1, 10] + [1] * 28),
        (10**9, [1] + [10**9] * 30),
    ]
    for M, a in cases:
        yield _p6_test(M, a)


def _p6_random(rng):
    for _ in range(60):
        M = rng.randint(1, 10**9) if rng.random() < 0.5 else \
            int(10 ** rng.uniform(0, 9))
        a = [max(1, int(10 ** rng.uniform(0, 9))) for _ in range(31)]
        yield _p6_test(M, a)


def _p6_max(rng):
    yield _p6_test(10**9, [1] * 31)
    yield _p6_test(10**9, [10**9] * 31)
    yield _p6_test(10**9, [10**9 - i for i in range(31)])
    yield _p6_test(10**9, [1] + [10**9] * 30)


def _p6_validate(data):
    toks = data.split()
    if len(toks) != 32 or not _all_ints(toks):
        return False
    vals = list(map(int, toks))
    return 1 <= vals[0] <= 10**9 and all(1 <= v <= 10**9 for v in vals[1:])


# 7. Турнир

def _p7_test(scores):
    return f"{len(scores)}\n" + _fmt_row(scores)


def _p7_scores_from_outcomes(K, outcomes):
    scores = [0] * K
    pairs = list(itertools.combinations(range(K), 2))
    for (i, j), res in zip(pairs, outcomes):
        scores[i] += res
        scores[j] += 2 - res
    return tuple(sorted(scores, reverse=True))


def _p7_random_scores(K, rng, p_draw):
    scores = [0] * K
    for i in range(K):
        for j in range(i + 1, K):
            r = rng.random()
            if r < p_draw:
                scores[i] += 1
                scores[j] += 1
            elif r < p_draw + (1 - p_draw) / 2:
                scores[i] += 2
            else:
                scores[j] += 2
    return sorted(scores, reverse=True)


def _p7_small(rng):
    seen = set()
    for K in range(1, 5):
        for outcomes in itertools.product((0, 1, 2), repeat=K * (K - 1) // 2):
            scores = _p7_scores_from_outcomes(K, outcomes)
            if scores not in seen:
                seen.add(scores)
                yield _p7_test(scores)


def _p7_boundary(rng):
    for K in (1, 2, 3, 10, 100):
        yield _p7_test([K - 1] * K)                      # все ничьи
        yield _p7_test([2 * (K - 1 - i) for i in range(K)])  # транзитивный
    yield _p7_test([2, 0])
    yield _p7_test([1, 1])
    yield _p7_test([198] + [98] * 99)                    # один лидер, остальные ничьи


def _p7_random(rng):
    for _ in range(40):
        K = rng.randint(2, 100)
        p_draw = rng.choice((0.0, 1 / 3, 0.8))
        yield _p7_test(_p7_random_scores(K, rng, p_draw))


def _p7_max(rng):
    yield _p7_test([2 * (99 - i) for i in range(100)])
    yield _p7_test([99] * 100)
    yield _p7_test(_p7_random_scores(100, rng, 1 / 3))
    yield _p7_test(_p7_random_scores(100, rng, 0.05))


def _p7_validate(data):
    toks = data.split()
    if not toks or not _is_int(toks[0]):
        return False
    K = int(toks[0])
    if not 1 <= K <= 100 or len(toks) != 1 + K or not _all_ints(toks[1:]):
        return False
    scores = list(map(int, toks[1:]))
    if any(s < 0 or s > 2 * (K - 1) for s in scores):
        return False
    if any(a < b for a, b in zip(scores, scores[1:])):
        return False
    # Неравенства Ландау для последовательности очков.
    asc = sorted(scores)
    total = 0
    for k in range(1, K + 1):
        total += asc[k - 1]
        if total < k * (k - 1):
            return False
    return total == K * (K - 1)


# 8. Лишние рёбра

def _p8_test(n, edges, s, t):
    return (f"{n} {len(edges)}\n"
            + "".join(f"{a} {b}\n" for a, b in edges)
            + f"{s} {t}\n")


def _p8_connected(n, m, rng):
    edges = [(rng.randint(1, v - 1), v) for v in range(2, n + 1)]
    while len(edges) < m:
        a, b = rng.randint(1, n), rng.randint(1, n)
        if a != b:
            edges.append((a, b))
    rng.shuffle(edges)
    return [(a, b) if rng.random() < 0.5 else (b, a) for a, b in edges]


def _p8_small(rng):
    yield _p8_test(2, [(1, 2)], 1, 2)
    yield _p8_test(2, [(1, 2)] * 5, 1, 2)
    yield _p8_test(3, [(1, 2), (2, 3), (1, 3)], 1, 3)
    yield _p8_test(4, [(1, 2), (2, 3), (3, 4)], 1, 4)
    for n in range(2, 5):
        for m in range(n - 1, n + 3):
            for _ in range(3):
                edges = _p8_connected(n, m, rng)
                s, t = rng.sample(range(1, n + 1), 2)
                yield _p8_test(n, edges, s, t)


def _p8_boundary(rng):
    yield _p8_test(2, [(1, 2)], 1, 2)
    yield _p8_test(2, [(1, 2)] * 10, 2, 1)
    yield _p8_test(4, [(1, 2), (1, 3), (1, 4)], 1, 4)      # звезда, S — центр
    yield _p8_test(4, [(1, 2), (1, 3), (1, 4)], 2, 3)      # S,T — листья
    yield _p8_test(6, [(i, i % 6 + 1) for i in range(1, 7)], 1, 2)  # цикл, S,T рядом
    yield _p8_test(3, [(1, 2)] * 3 + [(2, 3)] * 3, 1, 3)   # кратные рёбра на пути
    yield _p8_test(5, [(1, 2), (2, 3), (3, 4), (4, 5), (1, 5)], 1, 5)


def _p8_random(rng):
    for _ in range(40):
        n = rng.randint(2, 100)
        m = rng.randint(n - 1, min(2 * n, 10**5))
        edges = _p8_connected(n, m, rng)
        s, t = rng.sample(range(1, n + 1), 2)
        yield _p8_test(n, edges, s, t)


def _p8_max(rng):
    n = 10**5
    chain = [(i, i + 1) for i in range(1, n)]
    yield _p8_test(n, chain, 1, n)                        # длинный путь
    yield _p8_test(n, chain + [(1, n)], 1, n // 2)        # цикл
    yield _p8_test(2, [(1, 2)] * 10**5, 1, 2)             # все рёбра кратные
    star = [(1, v) for v in range(2, n + 1)]
    yield _p8_test(n, star, 2, 3)
    half = n // 2
    comb = [(i, i + 1) for i in range(1, half)]
    comb += [(1, v) for v in range(half + 1, n + 1)]
    yield _p8_test(n, comb, half, n)


def _p8_validate(data):
    toks = data.split()
    if len(toks) < 4 or not _all_ints(toks[:2]):
        return False
    n, m = int(toks[0]), int(toks[1])
    if not (2 <= n <= 10**5 and 1 <= m <= 10**5):
        return False
    if len(toks) != 2 + 2 * m + 2 or not _all_ints(toks[2:]):
        return False
    vals = list(map(int, toks[2:]))
    adj = [[] for _ in range(n + 1)]
    for i in range(m):
        a, b = vals[2 * i], vals[2 * i + 1]
        if not (1 <= a <= n and 1 <= b <= n) or a == b:
            return False
        adj[a].append(b)
        adj[b].append(a)
    s, t = vals[2 * m], vals[2 * m + 1]
    if not (1 <= s <= n and 1 <= t <= n) or s == t:
        return False
    seen = [False] * (n + 1)
    seen[s] = True
    stack = [s]
    count = 1
    while stack:
        v = stack.pop()
        for u in adj[v]:
            if not seen[u]:
                seen[u] = True
                count += 1
                stack.append(u)
    return count == n


# 9. Фибоначчи возвращается

_FIBS = None


def _fibs():
    global _FIBS
    if _FIBS is None:
        fs = [1, 1]
        while True:
            nxt = fs[-1] + fs[-2]
            if len(str(nxt)) > 5000:
                break
            fs.append(nxt)
        _FIBS = fs
    return _FIBS


def _p9_test(nums):
    return f"{len(nums)}\n" + "".join(f"{x}\n" for x in nums)


def _p9_small(rng):
    yield _p9_test(range(1, 31))
    yield _p9_test([1, 2, 3, 4, 5, 6, 7, 8])
    for x in (1, 2, 3, 5, 8, 13, 21, 34):
        yield _p9_test([x])
        yield _p9_test([x + 1])


def _p9_boundary(rng):
    fs = _fibs()
    big = [f for f in fs if len(str(f)) >= 4999]
    nums = [0, 1, 2, 4, 10**4999, int("9" * 5000)]
    for f in big:
        nums += [f, f - 1, f + 1]
    nums = [x for x in nums if len(str(x)) <= 5000]
    yield _p9_test(nums[:190])
    yield _p9_test([0])
    yield _p9_test([fs[-1]])
    yield _p9_test([fs[-1] + 1])


def _p9_random(rng):
    fs = _fibs()
    for _ in range(40):
        n = rng.randint(1, 50)
        nums = []
        for _ in range(n):
            kind = rng.random()
            if kind < 0.4:
                nums.append(rng.choice(fs[:200]))
            elif kind < 0.7:
                f = rng.choice(fs[:200])
                nums.append(f + rng.choice((-1, 1)))
            else:
                d = rng.randint(1, 50)
                nums.append(rng.randint(10 ** (d - 1), 10**d - 1))
        yield _p9_test(nums)


def _p9_max(rng):
    fs = _fibs()
    big_fibs = [f for f in fs if len(str(f)) == 5000]
    nums = []
    for i in range(199):
        if i % 2 == 0 and big_fibs:
            nums.append(big_fibs[i % len(big_fibs)])
        else:
            nums.append(rng.randint(10**4999, 10**5000 - 1))
    yield _p9_test(nums)                       # ~995 Кб, 5000-значные числа
    yield _p9_test([i % 10 for i in range(400000)])   # ~800 Кб, много мелких
    yield _p9_test([rng.randint(10**7, 10**8 - 1) for _ in range(100000)])


def _p9_validate(data):
    if len(data.encode("utf-8")) > 1_000_000:
        return False
    lines = _body_lines(data)
    if len(lines) < 2 or not _is_int(lines[0]):
        return False
    n = int(lines[0])
    if not 1 <= n <= 10**6 or len(lines) != n + 1:
        return False
    for ln in lines[1:]:
        if not re.fullmatch(r"-?(?:0|[1-9][0-9]{0,4999})", ln):
            return False
    return True


# 10. Точка и многоугольник

def _p10_test(pts, x, y):
    return (f"{len(pts)} {x} {y}\n"
            + "".join(f"{a} {b}\n" for a, b in pts))


def _p10_star_polygon(n, rng, rmin, rmax):
    step = 2 * math.pi / n
    pts = []
    for i in range(n):
        ang = i * step + rng.uniform(-0.4, 0.4) * step
        r = rng.randint(rmin, rmax)
        pts.append((round(r * math.cos(ang)), round(r * math.sin(ang))))
    return pts


def _p10_small(rng):
    square = [(0, 0), (4, 0), (4, 4), (0, 4)]
    for pt in [(2, 2), (5, 5), (0, 0), (2, 0), (4, 2), (-1, 2)]:
        yield _p10_test(square, *pt)
    tri = [(1, 1), (10, 2), (2, 8)]
    for pt in [(2, 3), (0, 0), (1, 1), (5, 2)]:
        yield _p10_test(tri, *pt)
    yield _p10_test([(0, 0)], 0, 0)
    yield _p10_test([(0, 0)], 1, 1)
    yield _p10_test([(0, 0), (2, 0)], 1, 0)
    yield _p10_test([(0, 0), (2, 0)], 3, 0)


def _p10_boundary(rng):
    big = [(-10000, -10000), (10000, -10000), (10000, 10000), (-10000, 10000)]
    for pt in [(10000, 10000), (0, 0), (10000, 0), (-10000, -10000)]:
        yield _p10_test(big, *pt)
    thin = [(0, 0), (10000, 1), (-10000, 0)]
    for pt in [(5000, 0), (0, 1), (10000, 1)]:
        yield _p10_test(thin, *pt)
    yield _p10_test([(0, 0), (10000, 10000)], 10000, 10000)
    yield _p10_test([(-10000, 0), (0, -10000), (10000, 0), (0, 10000)], 0, 0)


def _p10_random(rng):
    for _ in range(40):
        n = rng.randint(3, 60)
        pts = _p10_star_polygon(n, rng, 10, 100)
        x, y = rng.randint(-150, 150), rng.randint(-150, 150)
        yield _p10_test(pts, x, y)


def _p10_max(rng):
    pts = sorted(set(_p10_star_polygon(90000, rng, 8000, 9900)),
                 key=lambda p: math.atan2(p[1], p[0]))
    yield _p10_test(pts, 0, 0)
    yield _p10_test(pts, 10000, 10000)
    yield _p10_test(pts, *pts[0])


def _p10_validate(data):
    toks = data.split()
    if len(toks) < 3 or not _all_ints(toks[:3]):
        return False
    n, x, y = int(toks[0]), int(toks[1]), int(toks[2])
    if not 1 <= n <= 90000 or abs(x) > 10**4 or abs(y) > 10**4:
        return False
    if len(toks) != 3 + 2 * n or not _all_ints(toks[3:]):
        return False
    return all(abs(int(t)) <= 10**4 for t in toks[3:])


# Реестр задач и самопроверка

_GENERATORS = {
    1: {"small": _p1_small, "boundary": _p1_boundary, "random": _p1_random, "max": _p1_max},
    2: {"small": _p2_small, "boundary": _p2_boundary, "random": _p2_random, "max": _p2_max},
    3: {"small": _p3_small, "boundary": _p3_boundary, "random": _p3_random, "max": _p3_max},
    4: {"small": _p4_small, "boundary": _p4_boundary, "random": _p4_random, "max": _p4_max},
    5: {"small": _p5_small, "boundary": _p5_boundary, "random": _p5_random, "max": _p5_max},
    6: {"small": _p6_small, "boundary": _p6_boundary, "random": _p6_random, "max": _p6_max},
    7: {"small": _p7_small, "boundary": _p7_boundary, "random": _p7_random, "max": _p7_max},
    8: {"small": _p8_small, "boundary": _p8_boundary, "random": _p8_random, "max": _p8_max},
    9: {"small": _p9_small, "boundary": _p9_boundary, "random": _p9_random, "max": _p9_max},
    10: {"small": _p10_small, "boundary": _p10_boundary, "random": _p10_random, "max": _p10_max},
}

_VALIDATORS = {
    1: _p1_validate, 2: _p2_validate, 3: _p3_validate, 4: _p4_validate,
    5: _p5_validate, 6: _p6_validate, 7: _p7_validate, 8: _p8_validate,
    9: _p9_validate, 10: _p10_validate,
}

_NEGATIVES = {
    1: ["0 1 1 1 1\n", "1 1 1 1 1000001\n", "1 2 3 4\n",
        "1 1 1 1 -1\n", "1 1 1 1 1 1\n"],
    2: ["0\n1\n", "1\n1000000001\n", "7\n", "1 2 3\n"],
    3: ["0\n", "1\nA\n1\n1\n", "2\na\na\n1\n1\n",
        "1\n" + "a" * 2001 + "\n1\n1\n", "1\na\n0\n1\n", "1\na\n1\n2\n"],
    4: ["0 5\n1\n1\n", "1 10001\n1\n1\n", "2 5\n1 101\n1 1\n",
        "1 5\n0\n1\n", "1 5\n1\n"],
    5: ["0\n", "1\n24 0 0 0\n", "1\n0 60 0 0\n", "1\n0 0 0\n"],
    6: ["0\n" + " ".join(["1"] * 31) + "\n",
        "10\n" + " ".join(["1"] * 30) + "\n",
        "10\n" + " ".join(["0"] * 31) + "\n",
        "1000000001\n" + " ".join(["1"] * 31) + "\n"],
    7: ["2\n3 0\n", "2\n2 2\n", "2\n1 2\n", "4\n6 6 0 0\n", "3\n3 3 1\n"],
    8: ["4 2\n1 2\n3 4\n1 3\n", "2 1\n1 1\n1 2\n",
        "2 1\n1 2\n1 1\n", "2 0\n1 2\n", "3 2\n1 2\n2 3\n1 4\n"],
    9: ["0\n", "1\n" + "1" * 5001 + "\n",
        "200\n" + ("9" * 5000 + "\n") * 200, "1\nx\n", "2\n1\n"],
    10: ["0 0 0\n", "1 10001 0\n0 0\n", "2 0 0\n0 0\n10000 10001\n",
         "1 0 0\n"],
}


def generate(problem_id: int, strategy: str = "small", *, seed: int = 0,
             limit: int | None = None,
             problems_dir: str | Path | None = None) -> Iterator[str]:
    if problem_id not in _GENERATORS:
        raise ValueError(f"unknown problem id: {problem_id}")
    if strategy == "samples":
        path = Path(problems_dir or PROBLEMS_DIR) / str(problem_id) / "statement.md"
        tests = (inp for inp, _ in parse_samples(path.read_text(encoding="utf-8")))
    elif strategy in _GENERATORS[problem_id]:
        tests = _GENERATORS[problem_id][strategy](random.Random(seed))
    else:
        raise ValueError(f"unknown strategy: {strategy}")
    if limit is not None:
        tests = itertools.islice(tests, limit)
    yield from tests


def validate(problem_id: int, data: str) -> bool:
    if problem_id not in _VALIDATORS:
        raise ValueError(f"unknown problem id: {problem_id}")
    try:
        return bool(_VALIDATORS[problem_id](data))
    except (ValueError, IndexError):
        return False


def self_check(problems_dir: str | Path | None = None, verbose: bool = True) -> bool:
    problems_dir = Path(problems_dir or PROBLEMS_DIR)
    ok = True

    def report(msg):
        nonlocal ok
        ok = False
        if verbose:
            print("FAIL:", msg)

    if not validate(1, "3 2 2 2 1\n"):
        report("задача 1: противоречивый, но допустимый вход 3 2 2 2 1 отклонён")

    for pid in PROBLEM_IDS:
        text = (problems_dir / str(pid) / "statement.md").read_text(encoding="utf-8")
        samples = parse_samples(text)
        if not samples:
            report(f"задача {pid}: примеры не найдены в условии")
        for i, (inp, _) in enumerate(samples, 1):
            if not validate(pid, inp):
                report(f"задача {pid}: валидатор отклонил пример {i} из условия")
        for bad in _NEGATIVES[pid]:
            if validate(pid, bad):
                report(f"задача {pid}: валидатор принял невалидный вход {bad[:60]!r}")
        counts = {}
        for strategy in STRATEGY_ORDER:
            count = 0
            cap = None if strategy in ("samples", "max") else 30
            for test in generate(pid, strategy, seed=0, limit=cap,
                                 problems_dir=problems_dir):
                count += 1
                if not validate(pid, test):
                    report(f"задача {pid}: стратегия {strategy}, тест #{count} "
                           f"не прошёл валидатор: {test[:80]!r}")
                    break
            counts[strategy] = count
        if verbose:
            print(f"задача {pid}: " + ", ".join(f"{s}={n}" for s, n in counts.items()))
    if verbose:
        print("SELF-CHECK:", "OK" if ok else "FAILED")
    return ok


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_check = sub.add_parser("self-check", help="проверить валидаторы и генераторы")
    p_check.add_argument("--problems-dir", default=None)
    p_gen = sub.add_parser("generate", help="напечатать сгенерированные тесты")
    p_gen.add_argument("problem", type=int)
    p_gen.add_argument("strategy", choices=STRATEGY_ORDER)
    p_gen.add_argument("--seed", type=int, default=0)
    p_gen.add_argument("--limit", type=int, default=None)
    p_gen.add_argument("--problems-dir", default=None)
    args = parser.parse_args()
    if args.cmd == "self-check":
        sys.exit(0 if self_check(args.problems_dir) else 1)
    for i, test in enumerate(generate(args.problem, args.strategy, seed=args.seed,
                                      limit=args.limit,
                                      problems_dir=args.problems_dir), 1):
        print(f"=== test {i} ===")
        print(test, end="")


if __name__ == "__main__":
    main()
