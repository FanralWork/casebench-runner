"""Three public problems with original fixture programs and known mutations."""

from argparse import ArgumentParser
from pathlib import Path
from zipfile import ZipFile


SETS = '''# Two Sets (CSES)

https://cses.fi/problemset/task/1092

Time limit: 1 s
Memory limit: 512 MB

Read one integer n, with 1 <= n <= 1000000. Decide whether the integers 1 through n
can be partitioned into two sets whose sums are equal. Print NO when impossible.
Otherwise print YES and give a valid partition. For each set print its size on one
line and its elements on the next. The sets may occur in either order.

### Sample Input 1
```
7
```
### Sample Output 1
```
YES
4
1 2 4 7
3
3 5 6
```

### Sample Input 2
```
6
```
### Sample Output 2
```
NO
```
'''
SETS_SOLUTION = '''n = int(input())
total = n * (n + 1) // 2
if total % 2:
    print('NO')
else:
    left, right = [], []
    remaining = total // 2
    for i in range(n, 0, -1):
        if i <= remaining:
            left.append(i)
            remaining -= i
        else:
            right.append(i)
    print('YES')
    for group in (left, right):
        print(len(group))
        print(*group)
'''

COLLATZ = '''# Weird Algorithm (CSES)

https://cses.fi/problemset/task/1068

Time limit: 1 s
Memory limit: 512 MB

Read one integer n, with 1 <= n <= 1000000. From an even n proceed to n/2, and
from an odd n proceed to 3n+1. Print the sequence from the original n up to and
including the first 1, separated by spaces.

**Input**
```
3
```
**Output**
```
3 10 5 16 8 4 2 1
```
'''
COLLATZ_SOLUTION = '''n = int(input())
sequence = []
while n != 1:
    sequence.append(n)
    n = n // 2 if n % 2 == 0 else 3 * n + 1
print(*sequence, 1)
'''

SHIFT = '''# Shift only (AtCoder ABC081 B)

https://atcoder.jp/contests/abc081/tasks/abc081_b?lang=en

Time limit: 2 sec / Memory limit: 256 MiB

The first line is N (1 <= N <= 200). The next line contains N positive integers,
each at most 1000000000. While all these integers are even, halve all of them
in a single operation. Output the number of operations before any integer is odd.

### Sample Input 1
```
3
8 12 40
```
### Sample Output 1
```
2
```

### Sample Input 2
```
4
5 6 8 10
```
### Sample Output 2
```
0
```
'''
SHIFT_SOLUTION = '''#include <stdio.h>
int main(void) {
    int n, value, best = 30;
    if (scanf("%d", &n) != 1) return 1;
    for (int i = 0; i < n; i++) {
        if (scanf("%d", &value) != 1) return 1;
        int zeros = 0;
        while (value % 2 == 0) {
            value /= 2;
            zeros++;
        }
        if (zeros < best) best = zeros;
    }
    printf("%d\\n", best);
    return 0;
}
'''


def create(root: Path) -> None:
    fixtures = {
        "3": {"statement.md": SETS, "3-correct.py": SETS_SOLUTION,
              "3-1.py": SETS_SOLUTION.replace("if total % 2:", "if n % 4 != 3:"),
              "3-2.py": SETS_SOLUTION.replace("(left, right)", "(right, left)")},
        "7": {"statement.md": COLLATZ, "7-correct.py": COLLATZ_SOLUTION,
              "7-1.py": COLLATZ_SOLUTION.replace("print(*sequence, 1)", "if sequence:\n    print(*sequence, 1)")},
        "9": {"statement.md": SHIFT, "9-correct.c": SHIFT_SOLUTION,
              "9-1.cxx": SHIFT_SOLUTION.replace("best = 30", "best = 8")},
    }
    for pid, files in fixtures.items():
        directory = root / pid
        directory.mkdir(parents=True, exist_ok=False)
        for name, text in files.items():
            (directory / name).write_text(text, encoding="utf-8")


def verify(archive: Path) -> None:
    with ZipFile(archive) as z:
        assert set(z.namelist()) == {"3-1.in", "7-1.in", "9-1.in"}, z.namelist()
        value, = map(int, z.read("3-1.in").split())
        assert 1 <= value <= 10**6 and value % 4 == 0
        assert z.read("7-1.in").split() == [b"1"]
        count, *numbers = map(int, z.read("9-1.in").split())
        assert len(numbers) == count and 1 <= count <= 200
        assert all(1 <= n <= 10**9 and n % 512 == 0 for n in numbers)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("create", "verify"))
    parser.add_argument("path", type=Path)
    args = parser.parse_args()
    (create if args.action == "create" else verify)(args.path)
