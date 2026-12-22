"""Top processes metrics collector."""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Tuple

import psutil

from .base import Collector
from .common import round_metric

logger = logging.getLogger(__name__)


class ProcessCollector(Collector):
    """Collects the busiest processes by CPU usage.

    ``memory_percent`` is resolved only for processes that can make it into
    the top list; requesting it for every process makes psutil read memory
    information for the whole process table on each collection.
    """

    def __init__(self, top_processes: int = 5, psutil_module: Any = None) -> None:
        self._top_processes = max(1, int(top_processes))
        self._psutil = psutil_module or psutil

    def prime(self) -> None:
        try:
            for process in self._psutil.process_iter(attrs=["pid", "cpu_percent"]):
                _ = process.info
        except Exception:
            logger.debug("Could not prime process counters", exc_info=True)

    def _memory_percent(self, process: Any) -> float:
        getter = getattr(process, "memory_percent", None)
        if callable(getter):
            try:
                return float(getter())
            except Exception:
                return 0.0
        # Fakes and simple process objects may only provide ``info``.
        info = getattr(process, "info", None)
        if isinstance(info, dict):
            try:
                return float(info.get("memory_percent") or 0.0)
            except (TypeError, ValueError):
                return 0.0
        return 0.0

    def collect(self) -> Dict[str, Any]:
        candidates: List[Tuple[Dict[str, Any], Any]] = []
        try:
            for process in self._psutil.process_iter(
                attrs=["pid", "name", "cpu_percent"]
            ):
                info = process.info
                try:
                    row = {
                        "pid": int(info.get("pid", 0)),
                        "name": str(info.get("name") or "?"),
                        "cpu_percent": round_metric(
                            info.get("cpu_percent") or 0.0, 1
                        ),
                        "memory_percent": 0.0,
                    }
                except (TypeError, ValueError):
                    continue
                candidates.append((row, process))
        except Exception:
            logger.debug("Process list unavailable", exc_info=True)

        if not candidates:
            return {"top_processes": []}

        candidates.sort(key=lambda pair: pair[0]["cpu_percent"], reverse=True)
        limit = min(self._top_processes, len(candidates))
        cutoff = candidates[limit - 1][0]["cpu_percent"]
        # Keep every process tied at the cutoff boundary so the memory-based
        # tie-break produces the same result as sorting the full table.
        selected = [pair for pair in candidates if pair[0]["cpu_percent"] >= cutoff]
        for row, process in selected:
            row["memory_percent"] = round_metric(self._memory_percent(process), 1)

        selected.sort(
            key=lambda pair: (
                pair[0]["cpu_percent"],
                pair[0]["memory_percent"],
            ),
            reverse=True,
        )
        return {
            "top_processes": [row for row, _ in selected[: self._top_processes]]
        }
