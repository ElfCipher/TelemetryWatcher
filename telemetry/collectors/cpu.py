"""CPU metrics collector."""

from __future__ import annotations

import logging
import os
from typing import Any, Callable, Dict, List, Optional

import psutil

from .base import Collector
from .common import clamp, round_metric

logger = logging.getLogger(__name__)


class CpuCollector(Collector):
    """Collects total/per-core CPU usage and load average."""

    def __init__(
        self,
        psutil_module: Any = None,
        loadavg: Optional[Callable[[], Any]] = None,
    ) -> None:
        self._psutil = psutil_module or psutil
        self._loadavg = loadavg or os.getloadavg

    def prime(self) -> None:
        try:
            self._psutil.cpu_percent(interval=None)
            self._psutil.cpu_percent(interval=None, percpu=True)
        except Exception:
            logger.debug("Could not prime CPU counters", exc_info=True)

    def collect(self) -> Dict[str, Any]:
        percent = 0.0
        per_cpu: List[float] = []
        try:
            raw_per_cpu = list(
                self._psutil.cpu_percent(interval=None, percpu=True)
            )
            per_cpu = [
                clamp(round_metric(value, 1), 0.0, 100.0)
                for value in raw_per_cpu
            ]
            if raw_per_cpu:
                average = sum(float(value) for value in raw_per_cpu) / len(
                    raw_per_cpu
                )
                percent = clamp(round_metric(average, 1), 0.0, 100.0)
        except Exception:
            logger.debug("CPU percent unavailable", exc_info=True)
        try:
            load_avg = [round_metric(value, 2) for value in self._loadavg()]
        except (AttributeError, OSError):
            load_avg = [0.0, 0.0, 0.0]
        return {"cpu": {"percent": percent, "per_cpu": per_cpu, "load_avg": load_avg}}
