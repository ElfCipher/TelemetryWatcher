"""Metric collection orchestration and background scheduling."""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import (
    Any,
    AsyncIterator,
    Callable,
    Dict,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
)

import psutil

from .collectors import (
    Collector,
    CpuCollector,
    DisksCollector,
    MemoryCollector,
    NetworkCollector,
    ProcessCollector,
    TemperatureCollector,
)
from .collectors.disks import SYS_BLOCK
from .collectors.temperature import DEFAULT_THERMAL_PATH
from .models import MetricPoint
from .storage import MetricsStorage

logger = logging.getLogger(__name__)

__all__ = ["MetricsBroadcaster", "MetricsCollector", "Collector"]

# Kept as a module attribute so tests and callers can patch the sysfs root.
_SYS_BLOCK = SYS_BLOCK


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
    """Collects a metric point every ``interval_sec`` and stores it.

    Collection is delegated to a sequence of :class:`Collector` instances.
    Each sub-collector owns one metric group and returns a fragment of the
    point; ``MetricsCollector`` only handles scheduling, timestamps, storage
    and broadcasting.
    """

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
        collectors: Optional[Sequence[Collector]] = None,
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
        self._collectors: List[Collector] = (
            list(collectors)
            if collectors is not None
            else self._build_default_collectors()
        )
        self._task: Optional[asyncio.Task] = None
        self._wake = asyncio.Event()
        self._stop = False
        self._boot_time = psutil.boot_time()

    def _build_default_collectors(self) -> List[Collector]:
        return [
            CpuCollector(psutil_module=psutil, loadavg=os.getloadavg),
            TemperatureCollector(
                thermal_path=self._thermal_path,
                psutil_module=psutil,
            ),
            MemoryCollector(psutil_module=psutil),
            DisksCollector(psutil_module=psutil, sys_block=_SYS_BLOCK),
            NetworkCollector(psutil_module=psutil),
            ProcessCollector(
                top_processes=self._top_processes,
                psutil_module=psutil,
            ),
        ]

    @property
    def storage(self) -> MetricsStorage:
        return self._storage

    @property
    def collectors(self) -> Tuple[Collector, ...]:
        return tuple(self._collectors)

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
        """Prime rate-based counters so the first point is not all zeroes."""
        for collector in self._collectors:
            try:
                collector.prime()
            except Exception:
                logger.debug(
                    "Could not prime collector %s",
                    type(collector).__name__,
                    exc_info=True,
                )

    def collect(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {"timestamp": float(self._clock())}
        for collector in self._collectors:
            try:
                fragment = collector.collect()
            except Exception:
                logger.debug(
                    "Collector %s failed",
                    type(collector).__name__,
                    exc_info=True,
                )
                continue
            if fragment:
                data.update(fragment)
        return MetricPoint(**data).model_dump()
