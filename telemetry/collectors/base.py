"""Interface for independent telemetry collectors."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict


class Collector(ABC):
    """A single source of telemetry data.

    Each collector is responsible for one logical metric group (CPU, memory,
    disks, processes, ...).  :meth:`collect` returns a mapping whose keys are
    ``MetricPoint`` field names, so :class:`MetricsCollector` can assemble a
    complete point from any combination of collectors.
    """

    @abstractmethod
    def collect(self) -> Dict[str, Any]:
        """Return the current values for this metric group."""

    def prime(self) -> None:
        """Warm up rate-based counters before the first collection."""
