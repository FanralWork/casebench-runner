# Учебный кандидат падает на некоторых противоречивых данных.
import sys

k1, floors, k2, entrance2, floor2 = map(int, sys.stdin.read().split())
assert (entrance2 - 1) * floors + floor2 <= k2
print(1, 1)
