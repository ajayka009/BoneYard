"""Display formatting helpers shared by both apps (design "View models and app UI registration").

All Dashboard strings are computed server-side in Python so the browser renders values it is
given and computes nothing safety-relevant. Both apps import these helpers from here (steering
Rule 3: shared code lives in Skeleton_Core).
"""

from __future__ import annotations

from typing import Final, Literal

__all__ = [
    "BINGO_THRESHOLD_PCT",
    "BlockColor",
    "block_color",
    "flight_level_badge",
    "is_bingo",
    "mmss",
]

#: App 2 Bingo_Threshold (D13): a level below it is `BINGO`; exactly 35 is not.
BINGO_THRESHOLD_PCT: Final = 35

BlockColor = Literal["red", "cyan", "emerald"]


def mmss(seconds: float) -> str:
    """Format a non-negative duration as `MM:SS` (19.4).

    Minutes are at least two digits and continue past 59 (`61:05`); fractional seconds are
    truncated to whole seconds.
    """
    if isinstance(seconds, bool) or seconds < 0:
        raise ValueError(f"mmss() needs a non-negative duration, got {seconds!r}")
    s = int(seconds)
    return f"{s // 60:02d}:{s % 60:02d}"


def flight_level_badge(flight_level_ft: int | None) -> str:
    """Flight-level badge text (19.1): `GND` for null, else `FL` plus the integer feet
    (`FL150`, `FL300`, `FL200`)."""
    if flight_level_ft is None:
        return "GND"
    return f"FL{int(flight_level_ft)}"


def is_bingo(level: int, threshold: int = BINGO_THRESHOLD_PCT) -> bool:
    """True when the battery level is strictly below the threshold (19.3)."""
    return level < threshold


def block_color(locked: bool, reserved: bool) -> BlockColor:
    """App 1 block state color (15.6): locked red over reserved cyan over free emerald."""
    if locked:
        return "red"
    if reserved:
        return "cyan"
    return "emerald"
