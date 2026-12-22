"""Small helpers shared by metric collectors."""

from __future__ import annotations

from typing import Any

MB = 1024.0 * 1024.0


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def round_metric(value: Any, digits: int = 1) -> float:
    return round(float(value), digits)
