# Repair decimal checkout totals

This existing project has money.py with floating-point rounding defects. Repair
it while preserving the stdin/stdout JSON CLI: `python money.py` reads one object
with `prices` (list of decimal strings) and `discount_percent` (decimal string,
default "0"). Return `{"total":"12.34"}` with exactly two decimal places.
Sum prices exactly, apply the percentage to the sum, then round once using
decimal ROUND_HALF_UP. Empty prices total "0.00". Values must be finite and
nonnegative; discount is within [0,100]. Invalid input produces an error object
and exit 2; valid input exits 0. Preserve input prices and Unicode compatibility.
Use only Python 3.12 standard library. Add relevant regression tests and usage.

Acceptance: exact decimal sums, half-cent rounding, discounts, empty input and
negative/nonfinite/out-of-range rejection through the real executable CLI.
