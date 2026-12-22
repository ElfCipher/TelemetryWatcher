"""Network metrics collector."""

from __future__ import annotations

import logging
from typing import Any, Dict

import psutil

from .base import Collector

logger = logging.getLogger(__name__)


class NetworkCollector(Collector):
    """Collects cumulative network traffic counters."""

    def __init__(self, psutil_module: Any = None) -> None:
        self._psutil = psutil_module or psutil

    def collect(self) -> Dict[str, Any]:
        try:
            counters = self._psutil.net_io_counters()
        except Exception:
            logger.debug("Network counters unavailable", exc_info=True)
            counters = None
        if counters is None:
            return {
                "network": {
                    "bytes_sent": 0,
                    "bytes_recv": 0,
                    "packets_sent": 0,
                    "packets_recv": 0,
                }
            }
        return {
            "network": {
                "bytes_sent": int(counters.bytes_sent),
                "bytes_recv": int(counters.bytes_recv),
                "packets_sent": int(counters.packets_sent),
                "packets_recv": int(counters.packets_recv),
            }
        }
