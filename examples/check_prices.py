"""Independent checks for the total_cents sample repository only."""
from prices import total_cents

cases = [
    ([], 0),
    ([(120, 0), (20, 2)], 40),
    ([(10, 4), (50, 1), (0, 12)], 90),
]
for items, expected in cases:
    actual = total_cents(items)
    if actual != expected:
        raise AssertionError(f"{items} produced {actual}, expected {expected}")
