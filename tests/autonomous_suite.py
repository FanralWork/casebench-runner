"""Held-out graph and numeric tasks with independent checks of generated inputs."""

from argparse import ArgumentParser
from pathlib import Path
from zipfile import ZipFile


ROADS = '''# Building Roads (CSES)

https://cses.fi/problemset/task/1666

Time limit: 1 s
Memory limit: 512 MB

The first line contains n cities and m undirected roads (1 <= n <= 100000,
1 <= m <= 200000). Each of the next m lines gives a pair a b of different cities
in 1..n. Each unordered pair occurs at most once.

Output the minimum number of additional roads needed to connect the graph,
then list the two endpoints of each new road. Print any valid solution.

### Sample Input
```
4 2
1 2
3 4
```
### Sample Output
```
1
2 3
```
'''

ROAD_SOLUTION = '''import sys
data = iter(map(int, sys.stdin.buffer.read().split()))
n, m = next(data), next(data)
parent = list(range(n + 1))
def root(x):
    while x != parent[x]:
        parent[x] = parent[parent[x]]
        x = parent[x]
    return x
for _ in range(m):
    u, v = next(data), next(data)
    parent[root(u)] = root(v)
reps = sorted({root(city) for city in range(1, n + 1)})
print(len(reps) - 1)
for u, v in zip(reps, reps[1:]):
    print(u, v)
'''

CLOCK = '''# Colon (AtCoder ABC168 C)

https://atcoder.jp/contests/abc168/tasks/abc168_c?lang=en

Time limit: 2 s
Memory limit: 1024 MiB

Read four integers A B H M. A and B are the lengths of the hour and minute hands,
respectively, each in 1..1000. H is in 0..11 and M in 0..59. The hands coincide
at midnight and rotate continuously. Print the distance between their tips at
H:M. The maximum allowed absolute or relative error is 1e-9.

### Sample Input 1
```
3 4 9 0
```
### Sample Output 1
```
5.0
```

### Sample Input 2
```
3 4 10 40
```
### Sample Output 2
```
4.56425719433005567605
```
'''

CLOCK_SOLUTION = '''from math import cos, hypot, sin, tau
a, b, h, m = map(int, input().split())
angle = tau * (h / 12 + m / 720 - m / 60)
distance = hypot(a * cos(angle) - b, a * sin(angle))
print(distance)
'''


def create(root: Path) -> None:
    fixtures = {
        "6": {"statement.md": ROADS, "6-correct.py": ROAD_SOLUTION,
              "6-1.py": ROAD_SOLUTION.replace("print(len(reps) - 1)",
                                             "if n >= 5 and len(reps) > 1:\n    reps.pop()\nprint(len(reps) - 1)"),
              "6-2.py": ROAD_SOLUTION.replace("zip(reps, reps[1:])", "zip(reps[1:], reps)")},
        "8": {"statement.md": CLOCK, "8-correct.py": CLOCK_SOLUTION,
              "8-1.py": CLOCK_SOLUTION.replace("m / 720", "(0 if h == 11 else m / 720)"),
              "8-2.py": CLOCK_SOLUTION.replace("print(distance)", "print(distance * (1 + 5e-10))")},
    }
    for tid, files in fixtures.items():
        directory = root / tid
        directory.mkdir(parents=True, exist_ok=False)
        for name, text in files.items():
            (directory / name).write_text(text, encoding="utf-8")


def verify(archives: list[Path]) -> None:
    inputs = {}
    for path in archives:
        with ZipFile(path) as archive:
            assert archive.testzip() is None
            inputs.update((name, archive.read(name)) for name in archive.namelist())
    assert set(inputs) == {"6-1.in", "8-1.in"}, list(inputs)

    n, m, *endpoints = map(int, inputs["6-1.in"].split())
    assert 5 <= n <= 100000 and 1 <= m <= 200000 and len(endpoints) == 2 * m
    parent = list(range(n + 1))

    def root(city):
        while city != parent[city]:
            parent[city] = parent[parent[city]]
            city = parent[city]
        return city

    roads = set()
    for a, b in zip(endpoints[::2], endpoints[1::2]):
        edge = tuple(sorted((a, b)))
        assert 1 <= a <= n and 1 <= b <= n and a != b and edge not in roads
        roads.add(edge)
        parent[root(a)] = root(b)
    assert len({root(city) for city in range(1, n + 1)}) > 1

    from math import cos, hypot, sin, tau

    a, b, hour, minute = map(int, inputs["8-1.in"].split())
    assert 1 <= a <= 1000 and 1 <= b <= 1000 and hour == 11 and 1 <= minute <= 59
    base = tau * (hour / 12 - minute / 60)
    angle = base + tau * minute / 720
    expected = hypot(a * cos(angle) - b, a * sin(angle))
    muted = hypot(a * cos(base) - b, a * sin(base))
    assert abs(expected - muted) > max(1.0, expected) * 1e-9


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("create").add_argument("directory", type=Path)
    commands.add_parser("verify").add_argument("archives", type=Path, nargs="+")
    args = parser.parse_args()
    if args.action == "create":
        create(args.directory)
    else:
        verify(args.archives)
