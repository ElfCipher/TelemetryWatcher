"""Independent telemetry collectors composed by :class:`MetricsCollector`."""

from .base import Collector
from .cpu import CpuCollector
from .disks import DisksCollector
from .memory import MemoryCollector
from .network import NetworkCollector
from .processes import ProcessCollector
from .temperature import DEFAULT_THERMAL_PATH, TemperatureCollector

__all__ = [
    "Collector",
    "CpuCollector",
    "DisksCollector",
    "MemoryCollector",
    "NetworkCollector",
    "ProcessCollector",
    "TemperatureCollector",
    "DEFAULT_THERMAL_PATH",
]
