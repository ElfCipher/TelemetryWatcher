from __future__ import annotations

import asyncio
import itertools
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

import telemetry.collector as collector_module
from telemetry.collector import Collector, MetricsBroadcaster, MetricsCollector
from telemetry.collectors import CpuCollector, ProcessCollector
from telemetry.collectors import disks as disks_module
from telemetry.storage import MetricsStorage


class FakePsutil:
    def __init__(self) -> None:
        self.cpu = 12.5
        self.per_cpu = [10.0, 15.0, 12.0, 13.0]
        self.memory = SimpleNamespace(
            total=4 * 1024**3, available=2 * 1024**3, percent=50.0
        )
        self.disk = SimpleNamespace(
            total=40 * 1024**2, used=10 * 1024**2, percent=25.0
        )
        self.disk_io = SimpleNamespace(read_bytes=123456, write_bytes=654321)
        self.partitions = [
            SimpleNamespace(device="/dev/sda1", mountpoint="/", fstype="ext4")
        ]
        self.disk_usage_map: Dict[str, Any] = {"/": self.disk}
        self.disk_io_per_disk: Dict[str, Any] = {"sda": self.disk_io}
        self.net = SimpleNamespace(
            bytes_sent=987654,
            bytes_recv=1234567,
            packets_sent=1000,
            packets_recv=1500,
        )
        self.temperatures: Dict[str, List[Any]] = {}
        self.processes: List[Any] = []
        self.fail: set = set()
        self._boot_time = 123456

    def _check(self, name: str) -> None:
        if name in self.fail:
            raise RuntimeError(f"{name} unavailable")

    def cpu_percent(self, interval=None, percpu=False):
        self._check("cpu")
        return list(self.per_cpu) if percpu else self.cpu

    def virtual_memory(self):
        self._check("memory")
        return self.memory

    def disk_partitions(self, all=False):
        self._check("partitions")
        return list(self.partitions)

    def disk_usage(self, path):
        self._check("disk")
        return self.disk_usage_map.get(path, self.disk)

    def disk_io_counters(self, perdisk=False):
        self._check("disk_io")
        return dict(self.disk_io_per_disk) if perdisk else self.disk_io

    def net_io_counters(self):
        self._check("net")
        return self.net

    def sensors_temperatures(self):
        self._check("temperature")
        return self.temperatures

    def process_iter(self, attrs=None):
        self._check("processes")
        for item in self.processes:
            if isinstance(item, BaseException):
                raise item
            yield SimpleNamespace(info=item)

    def boot_time(self):
        return self._boot_time

@pytest.fixture
def fake_psutil(monkeypatch):
    fake = FakePsutil()
    monkeypatch.setattr(collector_module, "psutil", fake)
    return fake


def test_collect_full_point(fake_psutil, tmp_path):
    fake_psutil.processes = [
        {"pid": 1, "name": "one", "cpu_percent": 5.0, "memory_percent": 1.0},
        {"pid": 2, "name": "two", "cpu_percent": 50.0, "memory_percent": 2.0},
        {"pid": 3, "name": "three", "cpu_percent": 20.0, "memory_percent": 9.0},
        {"pid": 4, "name": "four", "cpu_percent": 10.0, "memory_percent": 3.0},
        {"pid": 5, "name": "five", "cpu_percent": 30.0, "memory_percent": 4.0},
        {"pid": 6, "name": "six", "cpu_percent": 40.0, "memory_percent": 5.0},
        {"pid": 7, "name": None, "cpu_percent": 1.0, "memory_percent": 0.5},
    ]
    thermal = tmp_path / "temp"
    thermal.write_text("48200\n", encoding="ascii")

    storage = MetricsStorage()
    collector = MetricsCollector(
        storage, thermal_path=thermal, clock=lambda: 1234.5
    )
    point = collector.collect()

    assert point["timestamp"] == 1234.5
    assert point["cpu"]["percent"] == 12.5
    assert point["cpu"]["per_cpu"] == [10.0, 15.0, 12.0, 13.0]
    assert len(point["cpu"]["load_avg"]) == 3
    assert point["temperature_c"] == 48.2
    assert point["memory"] == {
        "total": 4096.0,
        "available": 2048.0,
        "percent": 50.0,
    }

    assert len(point["disks"]) == 1
    assert point["disks"][0] == {
        "name": "sda",
        "device": "/dev/sda",
        "mountpoint": "/",
        "mountpoints": ["/"],
        "fstype": "ext4",
        "total": 40.0,
        "used": 10.0,
        "percent": 25.0,
        "read_bytes": 123456,
        "write_bytes": 654321,
    }
    assert point["network"] == {
        "bytes_sent": 987654,
        "bytes_recv": 1234567,
        "packets_sent": 1000,
        "packets_recv": 1500,
    }
    assert len(point["top_processes"]) == 5
    assert [process["pid"] for process in point["top_processes"]] == [2, 6, 5, 3, 4]


def test_collect_all_physical_disks(fake_psutil, tmp_path):
    mib = 1024**2
    fake_psutil.partitions = [
        SimpleNamespace(device="/dev/sda1", mountpoint="/", fstype="ext4"),
        SimpleNamespace(device="/dev/sda2", mountpoint="/home", fstype="ext4"),
        SimpleNamespace(device="/dev/sdb1", mountpoint="/mnt/usb", fstype="vfat"),
        SimpleNamespace(device="/dev/loop0", mountpoint="/snap/core/1", fstype="squashfs"),
        SimpleNamespace(device="tmpfs", mountpoint="/run", fstype="tmpfs"),
    ]
    fake_psutil.disk_usage_map = {
        "/": SimpleNamespace(total=100 * mib, used=40 * mib, percent=40.0),
        "/home": SimpleNamespace(total=50 * mib, used=10 * mib, percent=20.0),
        "/mnt/usb": SimpleNamespace(total=200 * mib, used=150 * mib, percent=75.0),
    }
    fake_psutil.disk_io_per_disk = {
        "sda": SimpleNamespace(read_bytes=1000, write_bytes=2000),
        "sdb": SimpleNamespace(read_bytes=3000, write_bytes=4000),
        "sdc": SimpleNamespace(read_bytes=500, write_bytes=600),
        "loop0": SimpleNamespace(read_bytes=999, write_bytes=999),
    }

    collector = MetricsCollector(MetricsStorage())
    point = collector.collect()

    disks = {disk["name"]: disk for disk in point["disks"]}
    assert set(disks) == {"sda", "sdb", "sdc"}
    assert disks["sda"]["mountpoints"] == ["/", "/home"]
    assert disks["sda"]["mountpoint"] == "/"
    assert disks["sda"]["total"] == 150.0
    assert disks["sda"]["used"] == 50.0
    assert disks["sda"]["percent"] == 33.3
    assert disks["sda"]["read_bytes"] == 1000
    assert disks["sdb"]["device"] == "/dev/sdb"
    assert disks["sdb"]["percent"] == 75.0
    assert disks["sdc"]["mountpoint"] == ""
    assert disks["sdc"]["total"] == 0.0


def test_collect_disks_hides_md_raid_members(fake_psutil, tmp_path, monkeypatch):
    mib = 1024**2
    sys_block = tmp_path / "block"
    (sys_block / "md0" / "slaves").mkdir(parents=True)
    (sys_block / "md0" / "slaves" / "sda").write_text("", encoding="ascii")
    (sys_block / "md0" / "slaves" / "sdb").write_text("", encoding="ascii")
    (sys_block / "md0" / "size").write_text("4194304\n", encoding="ascii")
    for member in ("sda", "sdb"):
        (sys_block / member / "holders" / "md0").mkdir(parents=True)
        (sys_block / member / "size").write_text("4194304\n", encoding="ascii")
    (sys_block / "sdc" / "holders").mkdir(parents=True)
    (sys_block / "sdc" / "size").write_text("8388608\n", encoding="ascii")
    monkeypatch.setattr(collector_module, "_SYS_BLOCK", sys_block)

    fake_psutil.partitions = [
        SimpleNamespace(device="/dev/md0p1", mountpoint="/", fstype="ext4"),
        SimpleNamespace(device="/dev/sdc1", mountpoint="/data", fstype="ext4"),
    ]
    fake_psutil.disk_usage_map = {
        "/": SimpleNamespace(total=100 * mib, used=40 * mib, percent=40.0),
        "/data": SimpleNamespace(total=200 * mib, used=50 * mib, percent=25.0),
    }
    fake_psutil.disk_io_per_disk = {
        "md0": SimpleNamespace(read_bytes=100, write_bytes=200),
        "md0p1": SimpleNamespace(read_bytes=10, write_bytes=20),
        "sda": SimpleNamespace(read_bytes=1, write_bytes=2),
        "sdb": SimpleNamespace(read_bytes=3, write_bytes=4),
        "sdc": SimpleNamespace(read_bytes=5, write_bytes=6),
    }

    point = MetricsCollector(MetricsStorage()).collect()
    disks = {disk["name"]: disk for disk in point["disks"]}

    assert set(disks) == {"md0", "sdc"}
    assert disks["md0"]["device"] == "/dev/md0"
    assert disks["md0"]["total"] == 100.0
    assert disks["md0"]["used"] == 40.0
    assert disks["md0"]["read_bytes"] == 100
    assert disks["md0"]["write_bytes"] == 200
    assert disks["sdc"]["total"] == 200.0
    assert disks["sdc"]["read_bytes"] == 5


def test_collect_disks_hides_dm_raid_members(fake_psutil, tmp_path, monkeypatch):
    mib = 1024**2
    sys_block = tmp_path / "block"
    (sys_block / "dm-1" / "dm").mkdir(parents=True)
    (sys_block / "dm-1" / "dm" / "uuid").write_text(
        "DMRAID-123456\n", encoding="ascii"
    )
    for member in ("sda", "sdb"):
        (sys_block / member / "holders" / "dm-1").mkdir(parents=True)
    (sys_block / "dm-0" / "dm").mkdir(parents=True)
    (sys_block / "dm-0" / "dm" / "uuid").write_text("LVM-abcdef\n", encoding="ascii")
    monkeypatch.setattr(collector_module, "_SYS_BLOCK", sys_block)

    fake_psutil.partitions = [
        SimpleNamespace(device="/dev/dm-0", mountpoint="/", fstype="ext4"),
    ]
    fake_psutil.disk_usage_map = {
        "/": SimpleNamespace(total=100 * mib, used=40 * mib, percent=40.0),
    }
    fake_psutil.disk_io_per_disk = {
        "dm-0": SimpleNamespace(read_bytes=10, write_bytes=20),
        "dm-1": SimpleNamespace(read_bytes=100, write_bytes=200),
        "sda": SimpleNamespace(read_bytes=1, write_bytes=2),
        "sdb": SimpleNamespace(read_bytes=3, write_bytes=4),
    }

    point = MetricsCollector(MetricsStorage()).collect()
    disks = {disk["name"]: disk for disk in point["disks"]}

    assert set(disks) == {"dm-0", "dm-1"}
    assert disks["dm-0"]["mountpoint"] == "/"
    assert disks["dm-0"]["total"] == 100.0
    assert disks["dm-1"]["read_bytes"] == 100


def test_collect_disks_hides_disk_with_raid_partitions(
    fake_psutil, tmp_path, monkeypatch
):
    mib = 1024**2
    sys_block = tmp_path / "block"
    (sys_block / "md0" / "slaves").mkdir(parents=True)
    (sys_block / "md0" / "slaves" / "sda1").write_text("", encoding="ascii")
    (sys_block / "sda" / "holders").mkdir(parents=True)
    (sys_block / "sda1" / "holders" / "md0").mkdir(parents=True)
    monkeypatch.setattr(collector_module, "_SYS_BLOCK", sys_block)

    fake_psutil.partitions = [
        SimpleNamespace(device="/dev/md0", mountpoint="/", fstype="ext4"),
    ]
    fake_psutil.disk_usage_map = {
        "/": SimpleNamespace(total=100 * mib, used=40 * mib, percent=40.0),
    }
    fake_psutil.disk_io_per_disk = {
        "md0": SimpleNamespace(read_bytes=100, write_bytes=200),
        "sda": SimpleNamespace(read_bytes=1, write_bytes=2),
    }

    point = MetricsCollector(MetricsStorage()).collect()
    disks = {disk["name"]: disk for disk in point["disks"]}

    assert set(disks) == {"md0"}
    assert disks["md0"]["mountpoint"] == "/"
    assert disks["md0"]["total"] == 100.0


def test_temperature_from_psutil(fake_psutil, tmp_path):
    fake_psutil.temperatures = {
        "cpu_thermal": [SimpleNamespace(current=55.5)],
    }
    collector = MetricsCollector(
        MetricsStorage(), thermal_path=tmp_path / "missing"
    )
    assert collector.collect()["temperature_c"] == 55.5


def test_temperature_none_when_unavailable(fake_psutil, tmp_path):
    collector = MetricsCollector(
        MetricsStorage(), thermal_path=tmp_path / "missing"
    )
    assert collector.collect()["temperature_c"] is None


def test_invalid_sysfs_falls_back_to_psutil(fake_psutil, tmp_path):
    fake_psutil.temperatures = {
        "cpu_thermal": [SimpleNamespace(current=42.0)],
    }
    thermal = tmp_path / "temp"
    thermal.write_text("garbage\n", encoding="ascii")
    collector = MetricsCollector(MetricsStorage(), thermal_path=thermal)
    assert collector.collect()["temperature_c"] == 42.0


def test_collect_graceful_fallbacks(fake_psutil, tmp_path):
    fake_psutil.fail = {
        "cpu",
        "memory",
        "disk_io",
        "partitions",
        "net",
        "temperature",
        "processes",
    }
    collector = MetricsCollector(
        MetricsStorage(), thermal_path=tmp_path / "missing"
    )
    point = collector.collect()
    assert point["cpu"]["percent"] == 0.0
    assert point["cpu"]["per_cpu"] == []
    assert point["memory"] == {"total": 0.0, "available": 0.0, "percent": 0.0}
    assert point["disks"][0]["total"] == 40.0
    assert point["network"]["bytes_sent"] == 0
    assert point["temperature_c"] is None
    assert point["top_processes"] == []


def test_process_exception_is_ignored(fake_psutil):
    fake_psutil.processes = [RuntimeError("access denied")]
    collector = MetricsCollector(MetricsStorage())
    assert collector.collect()["top_processes"] == []


def test_load_average_fallback(fake_psutil, monkeypatch):
    def boom():
        raise OSError("no loadavg")

    monkeypatch.setattr(collector_module.os, "getloadavg", boom)
    collector = MetricsCollector(MetricsStorage())
    assert collector.collect()["cpu"]["load_avg"] == [0.0, 0.0, 0.0]


async def test_set_interval():
    collector = MetricsCollector(MetricsStorage(), interval_sec=2.0)
    assert await collector.set_interval(5) == 5.0
    assert collector.interval_sec == 5.0
    with pytest.raises(ValueError):
        await collector.set_interval(0.01)
    with pytest.raises(ValueError):
        await collector.set_interval(100000)
    with pytest.raises(ValueError):
        await collector.set_interval(float("nan"))


async def test_scheduler_collects_and_stops(make_point):
    storage = MetricsStorage(maxlen=50)
    await storage.open()
    counter = itertools.count()

    def fake_collect():
        return make_point(timestamp=1000.0 + next(counter))

    collector = MetricsCollector(
        storage,
        interval_sec=0.02,
        min_interval_sec=0.01,
        collect_func=fake_collect,
    )
    await collector.start()
    assert collector.is_running
    await asyncio.sleep(0.09)
    await collector.stop()
    assert not collector.is_running

    points = await storage.snapshot()
    assert len(points) >= 2
    assert [point["timestamp"] for point in points] == sorted(
        point["timestamp"] for point in points
    )
    await storage.close()


async def test_scheduler_handles_collect_errors(make_point):
    storage = MetricsStorage(maxlen=10)
    await storage.open()
    calls = itertools.count()

    def flaky_collect():
        index = next(calls)
        if index == 0:
            raise RuntimeError("boom")
        return make_point(timestamp=2000.0 + index)

    collector = MetricsCollector(
        storage,
        interval_sec=0.02,
        min_interval_sec=0.01,
        collect_func=flaky_collect,
    )
    await collector.start()
    await asyncio.sleep(0.08)
    await collector.stop()
    assert len(await storage.snapshot()) >= 1
    await storage.close()


async def test_broadcaster_fanout_and_drop():
    broadcaster = MetricsBroadcaster(queue_size=1)
    async with broadcaster.subscribe() as queue:
        assert broadcaster.subscriber_count == 1
        broadcaster.publish({"timestamp": 1.0})
        broadcaster.publish({"timestamp": 2.0})
        assert (await queue.get())["timestamp"] == 2.0
    assert broadcaster.subscriber_count == 0


async def test_collector_publish_forwards_to_subscribers(make_point):
    collector = MetricsCollector(MetricsStorage())
    point = make_point(timestamp=77.0)
    async with collector.broadcaster.subscribe() as queue:
        collector.publish(point)
        assert (await queue.get())["timestamp"] == 77.0


def test_disk_topology_discovered_once(fake_psutil, monkeypatch):
    calls = {"partitions": 0, "raid": 0, "usage": 0}
    original_partitions = fake_psutil.disk_partitions

    def counting_partitions(*args, **kwargs):
        calls["partitions"] += 1
        return original_partitions(*args, **kwargs)

    original_raid = disks_module._raid_member_names

    def counting_raid(sys_block):
        calls["raid"] += 1
        return original_raid(sys_block)

    original_usage = fake_psutil.disk_usage

    def counting_usage(path):
        calls["usage"] += 1
        return original_usage(path)

    monkeypatch.setattr(fake_psutil, "disk_partitions", counting_partitions)
    monkeypatch.setattr(disks_module, "_raid_member_names", counting_raid)
    monkeypatch.setattr(fake_psutil, "disk_usage", counting_usage)

    original_physical = disks_module._physical_disk_names

    def counting_physical(names):
        calls["physical"] += 1
        return original_physical(names)

    calls["physical"] = 0
    monkeypatch.setattr(disks_module, "_physical_disk_names", counting_physical)

    collector = MetricsCollector(MetricsStorage())
    assert calls == {
        "partitions": 1,
        "raid": 1,
        "usage": 0,
        "physical": 1,
    }

    collector.collect()
    collector.collect()
    assert calls == {
        "partitions": 1,
        "raid": 1,
        "usage": 2,
        "physical": 1,
    }


def test_custom_collectors_are_composed():
    class StaticCollector(Collector):
        def __init__(self, key: str, value: Any) -> None:
            self._key = key
            self._value = value

        def collect(self) -> Dict[str, Any]:
            return {self._key: self._value}

    class BrokenCollector(Collector):
        def collect(self) -> Dict[str, Any]:
            raise RuntimeError("boom")

    collector = MetricsCollector(
        MetricsStorage(),
        clock=lambda: 99.0,
        collectors=[
            StaticCollector("temperature_c", 36.5),
            BrokenCollector(),
            StaticCollector(
                "network",
                {
                    "bytes_sent": 1,
                    "bytes_recv": 2,
                    "packets_sent": 3,
                    "packets_recv": 4,
                },
            ),
        ],
    )
    point = collector.collect()
    assert point["timestamp"] == 99.0
    assert point["temperature_c"] == 36.5
    assert point["network"]["bytes_recv"] == 2
    assert point["cpu"]["percent"] == 0.0


def test_cpu_collector_reads_per_cpu_once(fake_psutil):
    calls = []
    original = fake_psutil.cpu_percent

    def counting_cpu_percent(interval=None, percpu=False):
        calls.append(percpu)
        return original(interval=interval, percpu=percpu)

    fake_psutil.cpu_percent = counting_cpu_percent
    fake_psutil.per_cpu = [10.0, 20.0, 30.0, 40.0]

    point = MetricsCollector(
        MetricsStorage(),
        collectors=[CpuCollector(psutil_module=fake_psutil)],
    ).collect()

    assert calls == [True]
    assert point["cpu"]["percent"] == 25.0
    assert point["cpu"]["per_cpu"] == [10.0, 20.0, 30.0, 40.0]


def test_process_memory_percent_only_for_top_candidates():
    memory_calls = []

    class ProcessStub:
        def __init__(self, pid, name, cpu, memory):
            self.info = {"pid": pid, "name": name, "cpu_percent": cpu}
            self._memory = memory

        def memory_percent(self):
            memory_calls.append(self.info["pid"])
            return self._memory

    processes = [
        ProcessStub(1, "one", 50.0, 1.0),
        ProcessStub(2, "two", 40.0, 5.0),
        ProcessStub(3, "three", 40.0, 20.0),
        ProcessStub(4, "four", 10.0, 99.0),
    ]

    class StubPsutil:
        def process_iter(self, attrs=None):
            assert "memory_percent" not in (attrs or [])
            return iter(processes)

    point = MetricsCollector(
        MetricsStorage(),
        collectors=[ProcessCollector(top_processes=2, psutil_module=StubPsutil())],
    ).collect()

    assert [process["pid"] for process in point["top_processes"]] == [1, 3]
    assert set(memory_calls) == {1, 2, 3}
    assert point["top_processes"][1]["memory_percent"] == 20.0
