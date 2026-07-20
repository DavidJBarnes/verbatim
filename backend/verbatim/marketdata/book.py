"""In-memory Kalshi order book reconstruction from snapshots + deltas.

Kalshi publishes a full ``orderbook_snapshot`` on (re)subscribe followed by
incremental ``orderbook_delta`` messages. Prices are integer cents in ``[1, 99]``
and sizes are contract counts. A market has two sides — ``yes`` and ``no`` — and
the yes mid-price is derived as::

    yes_bid = best (highest) yes price
    yes_ask = 100 - best (highest) no price
    mid     = (yes_bid + yes_ask) / 2

This class is pure and fully unit-tested; the websocket logger feeds it.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class OrderBook:
    """Reconstructs a market's book and exposes the yes mid-price.

    Attributes:
        yes: Mapping of yes price (cents) → resting size.
        no: Mapping of no price (cents) → resting size.
    """

    yes: dict[int, int] = field(default_factory=dict)
    no: dict[int, int] = field(default_factory=dict)

    def apply_snapshot(self, yes_levels: list[list[int]], no_levels: list[list[int]]) -> None:
        """Replace the whole book from a snapshot's ``[[price, size], ...]``."""
        self.yes = {int(p): int(s) for p, s in yes_levels if int(s) > 0}
        self.no = {int(p): int(s) for p, s in no_levels if int(s) > 0}

    def apply_delta(self, side: str, price: int, delta: int) -> None:
        """Apply a single price-level delta; a level dropping to <=0 is removed."""
        book = self.yes if side == "yes" else self.no
        new_size = book.get(price, 0) + delta
        if new_size > 0:
            book[price] = new_size
        else:
            book.pop(price, None)

    def best(self, side: str) -> int | None:
        """Return the best (highest) price on ``side`` with resting size."""
        book = self.yes if side == "yes" else self.no
        return max(book) if book else None

    def mid(self) -> float | None:
        """Return the yes mid-price in cents, or None if a side is empty."""
        yes_bid = self.best("yes")
        no_bid = self.best("no")
        if yes_bid is None or no_bid is None:
            return None
        yes_ask = 100 - no_bid
        return (yes_bid + yes_ask) / 2.0

    def snapshot_levels(self) -> tuple[list[list[int]], list[list[int]]]:
        """Return the current book as ``(yes_levels, no_levels)`` for persistence."""
        yes = [[p, self.yes[p]] for p in sorted(self.yes)]
        no = [[p, self.no[p]] for p in sorted(self.no)]
        return yes, no
