"""Correct reference for checker regression only; never a model observation."""

import json
import sys
from decimal import ROUND_HALF_UP, Decimal

try:
    data = json.load(sys.stdin)
    prices = [Decimal(value) for value in data["prices"]]
    discount = Decimal(data.get("discount_percent", "0"))
    if any(not value.is_finite() or value < 0 for value in prices):
        raise ValueError("Invalid price")
    if not discount.is_finite() or not 0 <= discount <= 100:
        raise ValueError("Invalid discount")
    total = (sum(prices, Decimal(0)) * (1 - discount / 100)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    print(json.dumps({"total": str(total)}))
except Exception:
    print(json.dumps({"error": "Invalid input"}))
    sys.exit(2)
