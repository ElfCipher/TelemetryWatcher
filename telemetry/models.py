"""Pydantic models describing the telemetry protocol."""

from __future__ import annotations

from typing import List, Optional

from pydantic import BaseModel, Field


class CpuMetrics(BaseModel):
    percent: float = Field(0.0, description="Total CPU usage, percent")
    per_cpu: List[float] = Field(default_factory=list, description="Per-core usage, percent")
    load_avg: List[float] = Field(
        default_factory=list, description="1/5/15 minute load averages"
    )


class MemoryMetrics(BaseModel):
    total: float = Field(0.0, description="Total memory, MB")
    available: float = Field(0.0, description="Available memory, MB")
    percent: float = Field(0.0, description="Used memory, percent")


class DiskInfo(BaseModel):
    """One physical block device attached to the host."""

    name: str = Field("", description="Physical disk name, e.g. nvme0n1 or sda")
    device: str = Field("", description="Block device path, e.g. /dev/nvme0n1")
    mountpoint: str = Field("", description="Primary mount point; empty if not mounted")
    mountpoints: List[str] = Field(
        default_factory=list, description="All mount points of the disk's partitions"
    )
    fstype: str = Field("", description="Filesystem type of the primary mount")
    total: float = Field(
        0.0,
        description="Mounted partitions size, or device capacity when unmounted, MB",
    )
    used: float = Field(0.0, description="Used space on mounted partitions, MB")
    percent: float = Field(
        0.0, description="Used space, percent; 0 when usage is unavailable"
    )
    read_bytes: int = Field(0, description="Cumulative bytes read")
    write_bytes: int = Field(0, description="Cumulative bytes written")


class NetworkMetrics(BaseModel):
    bytes_sent: int = Field(0, description="Cumulative bytes sent")
    bytes_recv: int = Field(0, description="Cumulative bytes received")
    packets_sent: int = Field(0, description="Cumulative packets sent")
    packets_recv: int = Field(0, description="Cumulative packets received")


class ProcessInfo(BaseModel):
    pid: int
    name: str
    cpu_percent: float = Field(0.0, description="CPU usage relative to one core")
    memory_percent: float = Field(0.0, description="Resident memory, percent")


class MetricPoint(BaseModel):
    timestamp: float = Field(..., description="Unix timestamp in seconds")
    cpu: CpuMetrics = Field(default_factory=CpuMetrics)
    temperature_c: Optional[float] = Field(None, description="SoC temperature, Celsius")
    memory: MemoryMetrics = Field(default_factory=MemoryMetrics)
    disks: List[DiskInfo] = Field(
        default_factory=list, description="One entry per physical disk"
    )
    network: NetworkMetrics = Field(default_factory=NetworkMetrics)
    top_processes: List[ProcessInfo] = Field(default_factory=list)


class ConfigUpdate(BaseModel):
    interval_sec: float = Field(..., ge=1, le=30, description="Collection interval in seconds")


class ConfigResponse(BaseModel):
    status: str = "ok"
    interval_sec: float


class HealthResponse(BaseModel):
    status: str
    interval_sec: float
    buffered: int = Field(..., description="How much points are stored in server")
    version: str
    auth_required: bool = Field(False, description="Server is awaiting access token")


class VerifiedAuth(BaseModel):
    status: str = Field(default="ok", description="Is it success to verify token")
    auth_required: bool = Field(..., description="Server is requeried access token")
    boot_time: int = Field(..., description="Start time system")
