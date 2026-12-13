"""Steps the idle display through its screens (clock, weather, today's message) one after another."""
from __future__ import annotations

from typing import Callable


class Rotator:
    """Works through (name, seconds) slots in order, then starts the next lap. Slot lengths may change between laps
    (a long greeting needs longer to scroll), so the slots come from a function of the lap number."""

    def __init__(self):
        self.i, self.t0, self.laps = 0, None, 0

    def pause(self) -> None:
        """Something else is on screen (an aircraft). The next visit starts again from the first slot."""
        self.i, self.t0 = 0, None

    def current(self, now: float, make_slots: Callable[[int], list]) -> tuple:
        """-> (slot name, seconds into that slot, lap number)."""
        slots = make_slots(self.laps)
        if self.t0 is None:
            self.t0, self.i = now, 0
        if self.i >= len(slots):
            self.i = 0
        for _ in range(len(slots) * 2 + 1):
            if now - self.t0 < slots[self.i][1]:
                break
            self.t0 += slots[self.i][1]
            self.i += 1
            if self.i >= len(slots):
                self.i, self.laps = 0, self.laps + 1
                slots = make_slots(self.laps)
        else:  # far behind (the process was stalled): start this slot afresh
            self.t0 = now
        return slots[self.i][0], now - self.t0, self.laps
