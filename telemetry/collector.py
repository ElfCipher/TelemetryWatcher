"""Metric collection from psutil/sysfs and background scheduling."""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import os
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Set

import psutil

from .models import MetricPoint
from .storage import MetricsStorage

logger = logging.getLogger(__name__)

DEFAULT_THERMAL_PATH = Path("/sys/class/thermal/thermal_zone0/temp")
_MB = 1024.0 * 1024.0

# Filesystems and devices that do not represent real attached storage.
_PSEUDO_FS_TYPES = {
    "autofs",
    "binfmt_misc",
    "bpf",
    "cgroup",
    "cgroup2",
    "configfs",
    "debugfs",
    "devpts",
    "devtmpfs",
    "efivarfs",
    "fusectl",
    "hugetlbfs",
    "mqueue",
    "nsfs",
    "overlay",
    "proc",
    "pstore",
    "ramfs",
    "rootfs",
    "securityfs",
    "sysfs",
    "tmpfs",
    "tracefs",
}
_PSEUDO_DEVICE_PREFIXES = ("/dev/loop", "/dev/ram", "/dev/zram", "/dev/fd")
_PSEUDO_DISK_RE = re.compile(r"^(?:loop|ram|zram|fd)\d*$")
_PARTITION_SUFFIX_RE = re.compile(r"p\d+$")
_TRAILING_NUMBER_RE = re.compile(r"\d+$")
_MD_DEVICE_RE = re.compile(r"^md\d+$")
_BLOCK_SECTOR_BYTES = 512  # /sys/.../size is always reported in 512-byte units
_SYS_BLOCK = Path("/sys/class/block")
_DM_RAID_UUID_PREFIXES = ("DMRAID", "MDRAID", "RAID-")


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _round(value: Any, digits: int = 1) -> float:
    return round(float(value), digits)


def _is_pseudo_disk(name: str) -> bool:
    """Return True for loop/ram/zram devices that are not real storage."""
    return bool(_PSEUDO_DISK_RE.match(name or ""))


def _is_physical_partition(device: str, fstype: str) -> bool:
    if not device:
        return False
    if (fstype or "").lower() in _PSEUDO_FS_TYPES:
        return False
    return not device.startswith(_PSEUDO_DEVICE_PREFIXES)


def _physical_disk_names(names: Set[str]) -> Set[str]:
    """Drop partition entries when their parent block device is present."""
    physical: Set[str] = set()
    for name in names:
        base_found = False
        for candidate in (
            _PARTITION_SUFFIX_RE.sub("", name),
            _TRAILING_NUMBER_RE.sub("", name),
        ):
            if candidate and candidate != name and candidate in names:
                base_found = True
                break
        if not base_found:
            physical.add(name)
    return physical


def _base_disk_name(device: str, known_disks: Set[str]) -> str:
    """Map a partition device to its physical disk name.

    ``/dev/nvme0n1p2`` -> ``nvme0n1``, ``/dev/sda1`` -> ``sda``.  The
    ``known_disks`` set comes from ``disk_io_counters(perdisk=True)`` so
    unusual device names are preserved untouched.
    """
    name = os.path.basename(device.rstrip("/"))
    if not name:
        return device
    if name in known_disks:
        return name
    candidates = [
        _PARTITION_SUFFIX_RE.sub("", name),
        _TRAILING_NUMBER_RE.sub("", name),
    ]
    for candidate in candidates:
        if candidate and candidate in known_disks:
            return candidate
    return name


def _device_name_candidates(device: str) -> Set[str]:
    """Return the device basename and possible parent block device names."""
    name = os.path.basename(device.rstrip("/"))
    candidates: Set[str] = {name} if name else set()
    for candidate in (
        _PARTITION_SUFFIX_RE.sub("", name),
        _TRAILING_NUMBER_RE.sub("", name),
    ):
        if candidate:
            candidates.add(candidate)
    return candidates


def _is_raid_array(name: str) -> bool:
    """Return True when a sysfs block device is a RAID array."""
    if not name:
        return False
    if _MD_DEVICE_RE.match(name):
        return True
    if name.startswith("dm-"):
        # Device-mapper RAID (dm-raid) exposes its role in the UUID.
        try:
            uuid = (_SYS_BLOCK / name / "dm" / "uuid").read_text(
                encoding="ascii"
            ).strip()
        except (OSError, ValueError):
            return False
        return uuid.upper().startswith(_DM_RAID_UUID_PREFIXES)
    return False


def _raid_member_names() -> Set[str]:
    """Return block device names that are members of a RAID array.

    Linux exposes RAID topology in sysfs: an array lists its members under
    ``/sys/class/block/md0/slaves`` and every member has a holder symlink
    back to the array (``/sys/class/block/sda/holders/md0``).  Both the
    array and its members report the same capacity and I/O, so member
    devices are hidden from telemetry to avoid duplicate entries.
    """
    members: Set[str] = set()
    try:
        entries = os.listdir(_SYS_BLOCK)
    except OSError:
        return members
    for entry in entries:
        if not _is_raid_array(entry):
            continue
        try:
            members.update(os.listdir(_SYS_BLOCK / entry / "slaves"))
        except OSError:
            continue
    for entry in entries:
        if entry in members:
            continue
        try:
            holders = os.listdir(_SYS_BLOCK / entry / "holders")
        except OSError:
            continue
        if any(_is_raid_array(holder) for holder in holders):
            members.add(entry)
    # A whole disk whose partitions are RAID members (sda1 -> md0) must be
    # hidden as well, otherwise it is reported alongside the array.
    known = set(entries)
    expanded: Set[str] = set()
    for member in members:
        expanded.add(member)
        for candidate in _device_name_candidates(member):
            if candidate in known:
                expanded.add(candidate)
    return expanded


def _block_device_size_mb(name: str) -> float:
    """Read a block device's capacity from sysfs (Linux only)."""
    if not name:
        return 0.0
    try:
        raw = (_SYS_BLOCK / name / "size").read_text(encoding="ascii").strip()
        return int(raw) * _BLOCK_SECTOR_BYTES / _MB
    except (OSError, ValueError):
        return 0.0


def _preferred_mountpoint(current: str, candidate: str) -> str:
    if not current:
        return candidate
    if candidate == os.sep:
        return candidate
    if current == os.sep:
        return current
    return candidate if len(candidate) < len(current) else current


class MetricsBroadcaster:
    """Fan-out of metric points to WebSocket subscribers.

    Slow subscribers are dropped rather than blocking the collector.
    """

    def __init__(self, queue_size: int = 50) -> None:
        self._queue_size = max(1, int(queue_size))
        self._subscribers: Set[asyncio.Queue] = set()

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    @asynccontextmanager
    async def subscribe(self) -> AsyncIterator[asyncio.Queue]:
        queue = self.register()
        try:
            yield queue
        finally:
            self.unregister(queue)

    def register(self) -> asyncio.Queue:
        """Register a subscriber without using an async context manager."""
        queue: asyncio.Queue = asyncio.Queue(maxsize=self._queue_size)
        self._subscribers.add(queue)
        return queue

    def unregister(self, queue: asyncio.Queue) -> None:
        self._subscribers.discard(queue)

    def publish(self, point: Dict[str, Any]) -> None:
        for queue in tuple(self._subscribers):
            try:
                queue.put_nowait(point)
            except asyncio.QueueFull:
                # Keep the freshest data for slow consumers.
                try:
                    queue.get_nowait()
                    queue.put_nowait(point)
                except (asyncio.QueueEmpty, asyncio.QueueFull):
                    pass


class MetricsCollector:
    """Collects a metric point every ``interval_sec`` and stores it."""

    def __init__(
        self,
        storage: MetricsStorage,
        interval_sec: float = 2.0,
        top_processes: int = 5,
        min_interval_sec: float = 0.5,
        max_interval_sec: float = 3600.0,
        broadcaster: Optional[MetricsBroadcaster] = None,
        thermal_path: Optional[Path] = None,
        clock: Optional[Callable[[], float]] = None,
        collect_func: Optional[Callable[[], Any]] = None,
    ) -> None:
        self._storage = storage
        self._min_interval = float(min_interval_sec)
        self._max_interval = float(max_interval_sec)
        self._interval = self.validate_interval(interval_sec)
        self._top_processes = max(1, int(top_processes))
        self.broadcaster = broadcaster or MetricsBroadcaster()
        self._thermal_path = Path(thermal_path) if thermal_path else DEFAULT_THERMAL_PATH
        self._clock = clock or time.time
        self._collect_func = collect_func
        self._task: Optional[asyncio.Task] = None
        self._wake = asyncio.Event()
        self._stop = False
        self._boot_time = psutil.boot_time()

    @property
    def storage(self) -> MetricsStorage:
        return self._storage

    @property
    def interval_sec(self) -> float:
        return self._interval

    def boot_time(self) -> float:
        return self._boot_time

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def validate_interval(self, value: float) -> float:
        try:
            interval = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"interval_sec must be a number, got {value!r}") from exc
        if not math.isfinite(interval):
            raise ValueError("interval_sec must be a finite number")
        if interval < self._min_interval or interval > self._max_interval:
            raise ValueError(
                "interval_sec must be between "
                f"{self._min_interval:g} and {self._max_interval:g} seconds"
            )
        return interval

    async def set_interval(self, value: float) -> float:
        interval = self.validate_interval(value)
        self._interval = interval
        # Wake the scheduler so the new interval takes effect immediately.
        self._wake.set()
        return interval

    def publish(self, point: Dict[str, Any]) -> None:
        """Push a point to WebSocket subscribers (used by the scheduler/tests)."""
        self.broadcaster.publish(point)

    async def start(self) -> None:
        if self.is_running:
            return
        self._stop = False
        if self._collect_func is None:
            self._prime()
        self._task = asyncio.create_task(self._run(), name="telemetry-collector")

    async def stop(self) -> None:
        self._stop = True
        self._wake.set()
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _run(self) -> None:
        while not self._stop:
            try:
                if self._collect_func is not None:
                    point = self._collect_func()
                    if inspect.isawaitable(point):
                        point = await point
                else:
                    point = await asyncio.to_thread(self.collect)
                if isinstance(point, MetricPoint):
                    point = point.model_dump()
                await self._storage.add(point)
                self.broadcaster.publish(point)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Metric collection failed")
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self._interval)
            except (asyncio.TimeoutError, TimeoutError):
                pass
            self._wake.clear()

    def _prime(self) -> None:
        """Prime psutil counters so the first point is not all zeroes."""
        try:
            psutil.cpu_percent(interval=None)
            psutil.cpu_percent(interval=None, percpu=True)
        except Exception:
            logger.debug("Could not prime CPU counters", exc_info=True)
        try:
            for process in psutil.process_iter(attrs=["pid", "cpu_percent"]):
                _ = process.info
        except Exception:
            logger.debug("Could not prime process counters", exc_info=True)

    def collect(self) -> Dict[str, Any]:
        disks = self._collect_disks()
        point = MetricPoint(
            timestamp=float(self._clock()),
            cpu=self._collect_cpu(),
            temperature_c=self._read_temperature(),
            memory=self._collect_memory(),
            disks=disks,
            network=self._collect_network(),
            top_processes=self._collect_processes(),
        )
        return point.model_dump()

    def _collect_cpu(self) -> Dict[str, Any]:
        percent = 0.0
        per_cpu: List[float] = []
        try:
            percent = _clamp(_round(psutil.cpu_percent(interval=None), 1), 0.0, 100.0)
        except Exception:
            logger.debug("CPU percent unavailable", exc_info=True)
        try:
            per_cpu = [
                _clamp(_round(value, 1), 0.0, 100.0)
                for value in psutil.cpu_percent(interval=None, percpu=True)
            ]
        except Exception:
            logger.debug("Per-CPU percent unavailable", exc_info=True)
        try:
            load_avg = [_round(value, 2) for value in os.getloadavg()]
        except (AttributeError, OSError):
            load_avg = [0.0, 0.0, 0.0]
        return {"percent": percent, "per_cpu": per_cpu, "load_avg": load_avg}

    def _collect_memory(self) -> Dict[str, Any]:
        try:
            memory = psutil.virtual_memory()
            return {
                "total": _round(memory.total / _MB, 1),
                "available": _round(memory.available / _MB, 1),
                "percent": _round(memory.percent, 1),
            }
        except Exception:
            logger.debug("Memory metrics unavailable", exc_info=True)
            return {"total": 0.0, "available": 0.0, "percent": 0.0}

    def _disk_io(
        self,
        raid_members: Optional[Set[str]] = None,
    ) -> "tuple[Dict[str, Any], Optional[Any]]":
        """Return per-disk I/O counters and an aggregate fallback."""
        hidden = raid_members or set()
        per_disk: Dict[str, Any] = {}
        aggregate = None
        try:
            raw = psutil.disk_io_counters(perdisk=True)
        except TypeError:
            # Some platforms/fakes do not accept ``perdisk``.
            raw = None
        except Exception:
            logger.debug("Per-disk I/O counters unavailable", exc_info=True)
            raw = None
        if isinstance(raw, dict):
            filtered = {
                str(name): counters
                for name, counters in raw.items()
                if name
                and not _is_pseudo_disk(str(name))
                and str(name) not in hidden
            }
            per_disk = {
                name: filtered[name] for name in _physical_disk_names(set(filtered))
            }
        elif raw is not None and hasattr(raw, "read_bytes"):
            # A fake or platform ignored ``perdisk=True`` and returned totals.
            aggregate = raw
        if not per_disk and aggregate is None:
            try:
                aggregate = psutil.disk_io_counters()
            except Exception:
                logger.debug("Disk I/O counters unavailable", exc_info=True)
                aggregate = None
        return per_disk, aggregate

    def _collect_disks(self) -> List[Dict[str, Any]]:
        """Collect every physical disk attached to the host.

        Mounted partitions are grouped by their underlying block device, so a
        single physical disk with several partitions produces one entry with
        summed usage.  Disks that are not mounted (for example a second drive
        with foreign filesystems) are still reported using I/O counters.
        """
        raid_members = _raid_member_names()
        io_counters, aggregate_io = self._disk_io(raid_members)
        known_disks = set(io_counters)
        disks: Dict[str, Dict[str, Any]] = {}
        seen_devices: Set[str] = set()

        try:
            partitions = psutil.disk_partitions(all=False)
        except TypeError:
            try:
                partitions = psutil.disk_partitions()
            except Exception:
                logger.debug("Disk partitions unavailable", exc_info=True)
                partitions = None
        except Exception:
            logger.debug("Disk partitions unavailable", exc_info=True)
            partitions = None

        for partition in list(partitions or []):
            device = str(getattr(partition, "device", "") or "")
            mountpoint = str(getattr(partition, "mountpoint", "") or "")
            fstype = str(getattr(partition, "fstype", "") or "")
            if not device or not mountpoint:
                continue
            if not _is_physical_partition(device, fstype):
                continue
            if _device_name_candidates(device) & raid_members:
                continue
            if device in seen_devices:
                continue
            seen_devices.add(device)

            name = _base_disk_name(device, known_disks)
            entry = disks.get(name)
            if entry is None:
                if name in known_disks:
                    disk_device = f"/dev/{name}"
                elif device.startswith("/dev/"):
                    disk_device = device
                else:
                    disk_device = name
                entry = {
                    "name": name,
                    "device": disk_device,
                    "mountpoint": mountpoint,
                    "mountpoints": [mountpoint],
                    "fstype": fstype,
                    "total": 0.0,
                    "used": 0.0,
                    "percent": 0.0,
                    "read_bytes": 0,
                    "write_bytes": 0,
                }
                disks[name] = entry

            if mountpoint not in entry["mountpoints"]:
                entry["mountpoints"].append(mountpoint)
            preferred = _preferred_mountpoint(entry["mountpoint"], mountpoint)
            if preferred != entry["mountpoint"]:
                entry["mountpoint"] = preferred
                entry["fstype"] = fstype
            elif not entry["fstype"]:
                entry["fstype"] = fstype

            try:
                usage = psutil.disk_usage(mountpoint)
            except Exception:
                logger.debug(
                    "Disk usage unavailable for %s", mountpoint, exc_info=True
                )
                continue
            entry["total"] += float(usage.total) / _MB
            entry["used"] += float(usage.used) / _MB

        # Physical disks without mounted partitions are still connected.
        for name in io_counters:
            if name in disks or name in raid_members:
                continue
            disks[name] = {
                "name": name,
                "device": f"/dev/{name}",
                "mountpoint": "",
                "mountpoints": [],
                "fstype": "",
                "total": _block_device_size_mb(name),
                "used": 0.0,
                "percent": 0.0,
                "read_bytes": 0,
                "write_bytes": 0,
            }

        # Keep the old root-filesystem fallback when partitions are hidden
        # (containers, restricted platforms, fakes without disk_partitions).
        if not disks:
            mountpoint = os.path.abspath(os.sep)
            entry = {
                "name": mountpoint or os.sep,
                "device": mountpoint or os.sep,
                "mountpoint": mountpoint,
                "mountpoints": [mountpoint],
                "fstype": "",
                "total": 0.0,
                "used": 0.0,
                "percent": 0.0,
                "read_bytes": 0,
                "write_bytes": 0,
            }
            try:
                usage = psutil.disk_usage(mountpoint)
                entry["total"] = float(usage.total) / _MB
                entry["used"] = float(usage.used) / _MB
            except Exception:
                logger.debug("Disk usage unavailable", exc_info=True)
            disks[entry["name"]] = entry

        aggregate_assigned = False
        result: List[Dict[str, Any]] = []
        for entry in disks.values():
            counters = io_counters.get(entry["name"])
            if counters is not None:
                entry["read_bytes"] = int(getattr(counters, "read_bytes", 0) or 0)
                entry["write_bytes"] = int(getattr(counters, "write_bytes", 0) or 0)
            elif aggregate_io is not None and not io_counters and not aggregate_assigned:
                # Per-disk counters are not supported: report the total once.
                entry["read_bytes"] = int(getattr(aggregate_io, "read_bytes", 0) or 0)
                entry["write_bytes"] = int(getattr(aggregate_io, "write_bytes", 0) or 0)
                aggregate_assigned = True

            total = max(0.0, float(entry["total"]))
            used = max(0.0, float(entry["used"]))
            if total > 0:
                used = min(used, total)
            entry["total"] = _round(total, 1)
            entry["used"] = _round(used, 1)
            entry["percent"] = _round(
                (used / total * 100.0) if total > 0 else 0.0, 1
            )
            entry["mountpoints"] = sorted(set(entry["mountpoints"]))
            result.append(entry)

        result.sort(key=lambda item: (not item["mountpoint"], item["name"]))
        return result

    def _collect_network(self) -> Dict[str, Any]:
        try:
            counters = psutil.net_io_counters()
        except Exception:
            logger.debug("Network counters unavailable", exc_info=True)
            counters = None
        if counters is None:
            return {
                "bytes_sent": 0,
                "bytes_recv": 0,
                "packets_sent": 0,
                "packets_recv": 0,
            }
        return {
            "bytes_sent": int(counters.bytes_sent),
            "bytes_recv": int(counters.bytes_recv),
            "packets_sent": int(counters.packets_sent),
            "packets_recv": int(counters.packets_recv),
        }

    def _read_temperature(self) -> Optional[float]:
        try:
            raw = self._thermal_path.read_text(encoding="ascii").strip()
            if raw:
                celsius = float(raw) / 1000.0
                if -50.0 <= celsius <= 200.0:
                    return _round(celsius, 1)
        except (OSError, ValueError):
            pass
        try:
            sensors = psutil.sensors_temperatures()
        except Exception:
            # AttributeError on platforms without the API, OSError/psutil.Error
            # when the sensor is not accessible.
            sensors = None
        if sensors:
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
                        return _round(celsius, 1)
        return None

    def _collect_processes(self) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        try:
            for process in psutil.process_iter(
                attrs=["pid", "name", "cpu_percent", "memory_percent"]
            ):
                info = process.info
                try:
                    rows.append(
                        {
                            "pid": int(info.get("pid", 0)),
                            "name": str(info.get("name") or "?"),
                            "cpu_percent": _round(info.get("cpu_percent") or 0.0, 1),
                            "memory_percent": _round(
                                info.get("memory_percent") or 0.0, 1
                            ),
                        }
                    )
                except (TypeError, ValueError):
                    continue
        except Exception:
            logger.debug("Process list unavailable", exc_info=True)
        rows.sort(
            key=lambda item: (item["cpu_percent"], item["memory_percent"]),
            reverse=True,
        )
        return rows[: self._top_processes]
