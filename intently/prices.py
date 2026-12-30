"""Load the committed AWS price table.

Prices are never fetched at request time. `scripts/fetch_prices.py` pulls them
from the AWS Price List Bulk API once, and the result is committed under
pricing/. That gives us three things the live API cannot:

  * determinism - the same repo and cap always produce the same number
  * speed       - no network call in the request path
  * offline     - works with no credentials and no internet

The trade-off is staleness, which is why `fetched_at` is surfaced to the user
rather than hidden.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

PRICING_DIR = Path(__file__).resolve().parent.parent / "pricing"


class PriceNotFound(KeyError):
    """A price key the planner asked for is not in the committed table."""


class PriceTable:
    def __init__(self, data: dict) -> None:
        self._data = data
        self._items: dict[str, dict] = data["items"]

    @property
    def region(self) -> str:
        return self._data["region"]

    @property
    def region_name(self) -> str:
        return self._data.get("region_name", self._data["region"])

    @property
    def hours_per_month(self) -> int:
        return int(self._data.get("hours_per_month", 730))

    @property
    def fetched_at(self) -> str:
        return self._data.get("fetched_at", "")

    def __contains__(self, key: str) -> bool:
        return key in self._items

    def keys(self) -> list[str]:
        return sorted(self._items)

    def unit_price(self, key: str) -> float:
        """Price per unit in USD. Raises rather than defaulting to zero.

        A missing price must never silently become $0.00 -- that would let a
        plan pass the budget gate because we failed to price part of it.
        """
        try:
            return float(self._items[key]["usd"])
        except KeyError as exc:
            raise PriceNotFound(
                f"{key!r} is not in {self.region} price table. "
                f"Known keys: {', '.join(self.keys())}"
            ) from exc

    def source_url(self, key: str) -> str:
        return self._items.get(key, {}).get("source_url", "")

    def unit(self, key: str) -> str:
        return self._items.get(key, {}).get("unit", "")

    def monthly(self, key: str, quantity: float = 1.0) -> float:
        """Cost per month of `quantity` units of an hourly-billed resource."""
        return self.unit_price(key) * self.hours_per_month * quantity

    def describe(self, key: str) -> str:
        item = self._items.get(key, {})
        return item.get("aws_description", "") or item.get("note", "")


@lru_cache(maxsize=8)
def load(region: str = "ap-south-1") -> PriceTable:
    path = PRICING_DIR / f"{region}.json"
    if not path.exists():
        available = sorted(p.stem for p in PRICING_DIR.glob("*.json"))
        raise FileNotFoundError(
            f"no committed price table for {region!r}. Available: {available or 'none'}. "
            f"Run: python3 scripts/fetch_prices.py --region {region}"
        )
    return PriceTable(json.loads(path.read_text()))
