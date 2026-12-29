"""What a client plugin's destination answers the engine: a row held back, or how a send went."""

from __future__ import annotations

from dataclasses import dataclass


class DeliveryHeld(Exception):
    """The row can't be sent as it is. The message says why, to whoever reads the deliveries log."""


@dataclass
class Outcome:
    """``status``: "pending" when the destination answers later, "done" or "error"."""

    status: str
    external_id: str | None = None
    error: str | None = None


__all__ = ["DeliveryHeld", "Outcome"]
