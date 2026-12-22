"""Physical disk metrics collector.

The static layout (partitions, mount points, filesystems, RAID membership and
unmounted device capacity) is discovered once during initialization.  Every
:meth:`DisksCollector.collect` call only refreshes the volatile values:
filesystem usage per mount point and block-device I/O counters.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import psutil

from .base import Collector
from .common import MB, round_metric

logger = logging.getLogger(__name__)

SYS_BLOCK = Path("/sys/class/block")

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
_DM_RAID_UUID_PREFIXES = ("DMRAID", "MDRAID", "RAID-")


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


def _is_raid_array(name: str, sys_block: Path) -> bool:
    """Return True when a sysfs block device is a RAID array."""
    if not name:
        return False
    if _MD_DEVICE_RE.match(name):
        return True
    if name.startswith("dm-"):
        # Device-mapper RAID (dm-raid) exposes its role in the UUID.
        try:
            uuid = (sys_block / name / "dm" / "uuid").read_text(
                encoding="ascii"
            ).strip()
        except (OSError, ValueError):
            return False
        return uuid.upper().startswith(_DM_RAID_UUID_PREFIXES)
    return False


def _raid_member_names(sys_block: Path) -> Set[str]:
    """Return block device names that are members of a RAID array.

    Linux exposes RAID topology in sysfs: an array lists its members under
    ``/sys/class/block/md0/slaves`` and every member has a holder symlink
    back to the array (``/sys/class/block/sda/holders/md0``).  Both the
    array and its members report the same capacity and I/O, so member
    devices are hidden from telemetry to avoid duplicate entries.
    """
    members: Set[str] = set()
    try:
        entries = os.listdir(sys_block)
    except OSError:
        return members
    for entry in entries:
        if not _is_raid_array(entry, sys_block):
            continue
        try:
            members.update(os.listdir(sys_block / entry / "slaves"))
        except OSError:
            continue
    for entry in entries:
        if entry in members:
            continue
        try:
            holders = os.listdir(sys_block / entry / "holders")
        except OSError:
            continue
        if any(_is_raid_array(holder, sys_block) for holder in holders):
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


def _block_device_size_mb(name: str, sys_block: Path) -> float:
    """Read a block device's capacity from sysfs (Linux only)."""
    if not name:
        return 0.0
    try:
        raw = (sys_block / name / "size").read_text(encoding="ascii").strip()
        return int(raw) * _BLOCK_SECTOR_BYTES / MB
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


def _disk_partitions(psutil_module: Any) -> Optional[List[Any]]:
    try:
        return psutil_module.disk_partitions(all=False)
    except TypeError:
        try:
            return psutil_module.disk_partitions()
        except Exception:
            logger.debug("Disk partitions unavailable", exc_info=True)
            return None
    except Exception:
        logger.debug("Disk partitions unavailable", exc_info=True)
        return None


def _disk_io(
    psutil_module: Any,
    raid_members: Set[str],
    allowed_names: Optional[Set[str]] = None,
) -> Tuple[Dict[str, Any], Optional[Any]]:
    """Return per-disk I/O counters and an aggregate fallback.

    When ``allowed_names`` is given (the already discovered disk topology),
    only those block devices are considered, avoiding repeated partitioning
    heuristics on every collection.
    """
    hidden = raid_members or set()
    per_disk: Dict[str, Any] = {}
    aggregate = None
    try:
        raw = psutil_module.disk_io_counters(perdisk=True)
    except TypeError:
        # Some platforms/fakes do not accept ``perdisk``.
        raw = None
    except Exception:
        logger.debug("Per-disk I/O counters unavailable", exc_info=True)
        raw = None
    if isinstance(raw, dict):
        if allowed_names is not None:
            per_disk = {
                str(name): counters
                for name, counters in raw.items()
                if name and str(name) in allowed_names
            }
        else:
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
            aggregate = psutil_module.disk_io_counters()
        except Exception:
            logger.debug("Disk I/O counters unavailable", exc_info=True)
            aggregate = None
    return per_disk, aggregate


@dataclass(frozen=True)
class _DiskTopology:
    """Static information about one physical disk."""

    name: str
    device: str
    mountpoint: str
    mountpoints: Tuple[str, ...]
    fstype: str
    static_total: float = 0.0


class DisksCollector(Collector):
    """Collects usage and I/O for every physical disk attached to the host.

    Mounted partitions are grouped by their underlying block device, so a
    single physical disk with several partitions produces one entry with
    summed usage.  Disks that are not mounted (for example a second drive
    with foreign filesystems) are still reported using I/O counters.
    """

    def __init__(
        self,
        psutil_module: Any = None,
        sys_block: Optional[Path] = None,
    ) -> None:
        self._psutil = psutil_module or psutil
        self._sys_block = Path(sys_block) if sys_block is not None else SYS_BLOCK
        self._raid_members: Set[str] = set()
        self._topology: List[_DiskTopology] = []
        self._disk_names: Set[str] = set()
        self.refresh()

    def refresh(self) -> None:
        """Re-scan the static disk topology.

        Collection itself does not call this; invoke it explicitly if disks
        may have been attached or detached at runtime.
        """
        self._raid_members = _raid_member_names(self._sys_block)
        self._topology = self._discover()
        self._disk_names = {spec.name for spec in self._topology}

    def _discover(self) -> List[_DiskTopology]:
        io_counters, _ = _disk_io(self._psutil, self._raid_members)
        known_disks = set(io_counters)
        disks: Dict[str, Dict[str, Any]] = {}
        seen_devices: Set[str] = set()

        partitions = _disk_partitions(self._psutil)
        for partition in list(partitions or []):
            device = str(getattr(partition, "device", "") or "")
            mountpoint = str(getattr(partition, "mountpoint", "") or "")
            fstype = str(getattr(partition, "fstype", "") or "")
            if not device or not mountpoint:
                continue
            if not _is_physical_partition(device, fstype):
                continue
            if _device_name_candidates(device) & self._raid_members:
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
                    "static_total": 0.0,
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

        # Physical disks without mounted partitions are still connected.
        for name in io_counters:
            if name in disks or name in self._raid_members:
                continue
            disks[name] = {
                "name": name,
                "device": f"/dev/{name}",
                "mountpoint": "",
                "mountpoints": [],
                "fstype": "",
                "static_total": _block_device_size_mb(name, self._sys_block),
            }

        # Keep the old root-filesystem fallback when partitions are hidden
        # (containers, restricted platforms, fakes without disk_partitions).
        if not disks:
            mountpoint = os.path.abspath(os.sep)
            disks[mountpoint or os.sep] = {
                "name": mountpoint or os.sep,
                "device": mountpoint or os.sep,
                "mountpoint": mountpoint,
                "mountpoints": [mountpoint],
                "fstype": "",
                "static_total": 0.0,
            }

        topology = [
            _DiskTopology(
                name=entry["name"],
                device=entry["device"],
                mountpoint=entry["mountpoint"],
                mountpoints=tuple(sorted(set(entry["mountpoints"]))),
                fstype=entry["fstype"],
                static_total=float(entry["static_total"]),
            )
            for entry in disks.values()
        ]
        topology.sort(key=lambda item: (not item.mountpoint, item.name))
        return topology

    def collect(self) -> Dict[str, Any]:
        io_counters, aggregate_io = _disk_io(
            self._psutil,
            self._raid_members,
            allowed_names=self._disk_names,
        )
        aggregate_assigned = False
        result: List[Dict[str, Any]] = []

        for spec in self._topology:
            total = spec.static_total
            used = 0.0
            if spec.mountpoints:
                total = 0.0
                for mountpoint in spec.mountpoints:
                    try:
                        usage = self._psutil.disk_usage(mountpoint)
                    except Exception:
                        logger.debug(
                            "Disk usage unavailable for %s",
                            mountpoint,
                            exc_info=True,
                        )
                        continue
                    total += float(usage.total) / MB
                    used += float(usage.used) / MB

            read_bytes = 0
            write_bytes = 0
            counters = io_counters.get(spec.name)
            if counters is not None:
                read_bytes = int(getattr(counters, "read_bytes", 0) or 0)
                write_bytes = int(getattr(counters, "write_bytes", 0) or 0)
            elif (
                aggregate_io is not None
                and not io_counters
                and not aggregate_assigned
            ):
                # Per-disk counters are not supported: report the total once.
                read_bytes = int(getattr(aggregate_io, "read_bytes", 0) or 0)
                write_bytes = int(getattr(aggregate_io, "write_bytes", 0) or 0)
                aggregate_assigned = True

            total = max(0.0, float(total))
            used = max(0.0, float(used))
            if total > 0:
                used = min(used, total)
            result.append(
                {
                    "name": spec.name,
                    "device": spec.device,
                    "mountpoint": spec.mountpoint,
                    "mountpoints": list(spec.mountpoints),
                    "fstype": spec.fstype,
                    "total": round_metric(total, 1),
                    "used": round_metric(used, 1),
                    "percent": round_metric(
                        (used / total * 100.0) if total > 0 else 0.0, 1
                    ),
                    "read_bytes": read_bytes,
                    "write_bytes": write_bytes,
                }
            )
        return {"disks": result}
