"""Memory metrics collector."""

from __future__ import annotations

import logging
from typing import Any, Dict

import psutil

from .base import Collector
from .common import MB, round_metric

logger = logging.getLogger(__name__)


class MemoryCollector(Collector):
    """Collects physical memory usage."""

    def __init__(self, psutil_module: Any = None) -> None:
        self._psutil = psutil_module or psutil

    def collect(self) -> Dict[str, Any]:
        try:
            memory = self._psutil.virtual_memory()
            return {
                "memory": {
                    "total": round_metric(memory.total / MB, 1),
                    "available": round_metric(memory.available / MB, 1),
                    "percent": round_metric(memory.percent, 1),
                }
            }
        except Exception:
            logger.debug("Memory metrics unavailable", exc_info=True)
            return {"memory": {"total": 0.0, "available": 0.0, "percent": 0.0}}
