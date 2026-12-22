"""Temperature metrics collector."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, Optional

import psutil

from .base import Collector
from .common import round_metric

logger = logging.getLogger(__name__)

DEFAULT_THERMAL_PATH = Path("/sys/class/thermal/thermal_zone0/temp")


class TemperatureCollector(Collector):
    """Reads the host temperature from sysfs or psutil sensors."""

    def __init__(
        self,
        thermal_path: Optional[Path] = None,
        psutil_module: Any = None,
    ) -> None:
        self._thermal_path = Path(thermal_path) if thermal_path else DEFAULT_THERMAL_PATH
        self._psutil = psutil_module or psutil

    def collect(self) -> Dict[str, Any]:
        temperature = self._read_sysfs()
        if temperature is None:
            temperature = self._read_psutil()
        return {"temperature_c": temperature}

    def _read_sysfs(self) -> Optional[float]:
        try:
            raw = self._thermal_path.read_text(encoding="ascii").strip()
            if raw:
                celsius = float(raw) / 1000.0
                if -50.0 <= celsius <= 200.0:
                    return round_metric(celsius, 1)
        except (OSError, ValueError):
            pass
        return None

    def _read_psutil(self) -> Optional[float]:
        try:
            sensors = self._psutil.sensors_temperatures()
        except Exception:
            # AttributeError on platforms without the API, OSError/psutil.Error
            # when the sensor is not accessible.
            sensors = None
        if not sensors:
            return None
        for entries in sensors.values():
            for entry in entries or []:
                current = getattr(entry, "current", None)
                if current is None:
                    continue
                try:
                    celsius = float(current)
                except (TypeError, ValueError):
                    continue
                if -50.0 <= celsius <= 200.0:
                    return round_metric(celsius, 1)
        return None
