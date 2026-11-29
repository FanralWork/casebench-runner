import sys

k1, floors, k2, entrance2, floor2 = map(int, sys.stdin.read().split())
level2 = (entrance2 - 1) * floors + floor2 - 1
if floor2 > floors or level2 >= k2:
    print(-1, -1)
    sys.exit()

low = (k2 - 1) // (level2 + 1) + 1
# При level2 == 0 допустимы сколь угодно широкие площадки. После k1 ответ постоянен.
high = (k2 - 1) // level2 if level2 else max(low, k1)
if low > high:
    print(-1, -1)
    sys.exit()

entrances, levels = set(), set()
while low <= high:
    level1 = (k1 - 1) // low
    entrances.add(level1 // floors + 1)
    levels.add(level1 % floors + 1)
    if not level1 or (len(entrances) > 1 and len(levels) > 1):
        break
    low = (k1 - 1) // level1 + 1

print(next(iter(entrances)) if len(entrances) == 1 else 0,
      next(iter(levels)) if len(levels) == 1 else 0)
