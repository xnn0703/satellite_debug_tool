"""Background builders for engineering and customer playback caches."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Iterator, Optional

from PySide6.QtCore import QThread, Signal

from satellite_debug_tool.core.product import CustomerPlaybackProjector
from satellite_debug_tool.core.profile import ProfileStore
from satellite_debug_tool.core.product.timestamps import U32UptimeMapper
from satellite_debug_tool.core.session.telemetry_clock import TelemetryClock
from satellite_debug_tool.core.protocol import (
    DataReport,
    EventReport,
    FrameV2Record,
    GnssCnrReport,
    GnssSatReport,
    GnssSignalReport,
    GnssSkyReport,
    ServiceFastState,
    ServiceReceiverSignal,
    ServiceIdentity,
    ServiceSlowState,
    StateReport,
)
from satellite_debug_tool.io.data_importer import DataImporter, SdbFile

from .series_provider import PlaybackSeriesProvider
from .fixture_attitude import (
    FixtureAlignmentSummary,
    HostUptimeAligner,
    aligned_fixture_reports,
)


_GNSS_RECORDS = (GnssSkyReport, GnssCnrReport, GnssSatReport, GnssSignalReport)
_MAX_EVENT_RECORDS = 10_000
_MAX_GNSS_RECORDS = 5_000


class PlaybackLoadCancelled(RuntimeError):
    pass


@dataclass
class PlaybackLoadResult:
    path: Path
    sdb: SdbFile
    provider: PlaybackSeriesProvider
    profile: Optional[dict]
    source_hw_type: Optional[str]
    latest_state: Optional[StateReport]
    events: tuple[EventReport, ...]
    gnss_records: tuple[FrameV2Record, ...]
    latest_identity: Optional[ServiceIdentity]
    source: str
    fixture_alignment: FixtureAlignmentSummary

    def close(self) -> None:
        self.provider.close()


def _check_cancelled(cancelled: Callable[[], bool]) -> None:
    if cancelled():
        raise PlaybackLoadCancelled("playback loading cancelled")


def _source_profile(sdb: SdbFile) -> tuple[Optional[ProfileStore], Optional[str]]:
    if sdb.profile is None:
        return None, None
    store = ProfileStore(cache=None)
    hw_type = store.import_dict(sdb.profile)
    return store, hw_type


def _fixture_events(sdb: SdbFile, cancelled: Callable[[], bool]):
    if sdb.metadata_events:
        for index, event in enumerate(sdb.metadata_events):
            if index % 512 == 0:
                _check_cancelled(cancelled)
            yield event


def _epoch_records(
    sdb: SdbFile, cancelled: Callable[[], bool]
) -> Iterator[tuple[int, object, bool]]:
    """录制保持原始字节；派生回放按同一准入合同分段并映射到连续显示轴。"""
    clock = TelemetryClock(host_time_available=sdb.version >= 3)
    mapper = U32UptimeMapper()
    offset = 0
    high_watermark: Optional[int] = None
    for ordinal, (host_ns, record) in enumerate(sdb.iter_timed_records()):
        if ordinal % 256 == 0:
            _check_cancelled(cancelled)
        admission = clock.admit(record, host_ns / 1_000_000_000.0)
        starts_epoch = admission.starts_epoch
        if starts_epoch:
            mapper = U32UptimeMapper()
            first = clock.timestamp(admission.records[0].record)
            assert first is not None
            offset = (0 if high_watermark is None else high_watermark + 1) - first
        for item in admission.records:
            projected = item.record
            stamp = clock.timestamp(projected)
            if stamp is not None:
                mapped = mapper.add(stamp) + offset
                high_watermark = mapped if high_watermark is None else max(high_watermark, mapped)
                field = "uptime_ms" if hasattr(projected, "uptime_ms") else "timestamp"
                projected = replace(projected, **{field: mapped})
            yield int(round(item.received * 1_000_000_000)), projected, starts_epoch
            starts_epoch = False


def build_engineering_playback(
    path: Path,
    *,
    cancelled: Callable[[], bool] = lambda: False,
) -> PlaybackLoadResult:
    sdb = DataImporter.open_sdb(path)
    provider = PlaybackSeriesProvider()
    aligner = HostUptimeAligner()
    latest_state: Optional[StateReport] = None
    events: deque[EventReport] = deque(maxlen=_MAX_EVENT_RECORDS)
    gnss_records: deque[FrameV2Record] = deque(maxlen=_MAX_GNSS_RECORDS)
    try:
        for host_ns, record, starts_epoch in _epoch_records(sdb, cancelled):
            if starts_epoch:
                provider.begin_epoch()
                aligner.begin_epoch()
            if isinstance(record, DataReport):
                provider.append_report(record)
                aligner.add_anchor(host_ns, record.timestamp)
            elif isinstance(record, StateReport):
                latest_state = record
            elif isinstance(record, EventReport):
                events.append(record)
            elif isinstance(record, _GNSS_RECORDS):
                gnss_records.append(record)
        _, fixture_alignment = aligned_fixture_reports(
            _fixture_events(sdb, cancelled), aligner, sink=provider.append_report,
        )
        provider.finalize()
        _profile_store, source_hw = _source_profile(sdb)
        return PlaybackLoadResult(
            path=Path(path),
            sdb=sdb,
            provider=provider,
            profile=sdb.profile,
            source_hw_type=source_hw,
            latest_state=latest_state,
            events=tuple(events),
            gnss_records=tuple(gnss_records),
            latest_identity=None,
            source="debug_v2",
            fixture_alignment=fixture_alignment,
        )
    except BaseException:
        provider.close()
        raise


def build_customer_playback(
    path: Path,
    *,
    cancelled: Callable[[], bool] = lambda: False,
) -> PlaybackLoadResult:
    sdb = DataImporter.open_sdb(path)
    source_profile, source_hw = _source_profile(sdb)
    product_projector = CustomerPlaybackProjector(
        source_profile=source_profile,
        source_hw_type=source_hw,
        prefer_product_service=True,
    )
    legacy_projector = CustomerPlaybackProjector(
        source_profile=source_profile,
        source_hw_type=source_hw,
        prefer_product_service=False,
    )
    product_provider = PlaybackSeriesProvider()
    legacy_provider = PlaybackSeriesProvider()
    product_aligner = HostUptimeAligner()
    legacy_aligner = HostUptimeAligner()
    latest_identity: Optional[ServiceIdentity] = None
    gnss_records: deque[FrameV2Record] = deque(maxlen=_MAX_GNSS_RECORDS)
    try:
        for host_ns, record, starts_epoch in _epoch_records(sdb, cancelled):
            if starts_epoch:
                product_provider.begin_epoch()
                legacy_provider.begin_epoch()
                product_projector.begin_epoch()
                product_aligner.begin_epoch()
                legacy_aligner.begin_epoch()
            if isinstance(record, (ServiceFastState, ServiceSlowState, ServiceReceiverSignal)):
                reports = product_projector.project(record)
                for report in reports:
                    product_provider.append_report(report)
                if reports and (reports[-1].timestamp & 0xFFFFFFFF) == record.timestamp:
                    product_aligner.add_anchor(host_ns, reports[-1].timestamp)
            elif isinstance(record, DataReport):
                for report in legacy_projector.project(record):
                    legacy_provider.append_report(report)
                    legacy_aligner.add_anchor(host_ns, report.timestamp)
            elif isinstance(record, ServiceIdentity):
                latest_identity = record
            elif isinstance(record, _GNSS_RECORDS):
                gnss_records.append(record)
        if product_provider.summary.report_count:
            provider = product_provider
            aligner = product_aligner
            legacy_provider.close()
            source = "product_service"
        else:
            provider = legacy_provider
            aligner = legacy_aligner
            product_provider.close()
            source = "legacy_v2"
        _, fixture_alignment = aligned_fixture_reports(
            _fixture_events(sdb, cancelled), aligner, sink=provider.append_report,
        )
        provider.finalize()
        return PlaybackLoadResult(
            path=Path(path),
            sdb=sdb,
            provider=provider,
            profile=sdb.profile,
            source_hw_type=source_hw,
            latest_state=None,
            events=(),
            gnss_records=tuple(gnss_records),
            latest_identity=latest_identity,
            source=source,
            fixture_alignment=fixture_alignment,
        )
    except BaseException:
        product_provider.close()
        legacy_provider.close()
        raise


class PlaybackLoadThread(QThread):
    """Own one cancellable SDB build without touching widgets."""

    loaded = Signal(object)
    failed = Signal(str)

    def __init__(self, path: Path, *, customer: bool, parent=None) -> None:
        super().__init__(parent)
        self._path = Path(path)
        self._customer = bool(customer)

    def run(self) -> None:
        builder = build_customer_playback if self._customer else build_engineering_playback
        try:
            result = builder(self._path, cancelled=self.isInterruptionRequested)
        except PlaybackLoadCancelled:
            return
        except Exception as exc:
            self.failed.emit(str(exc))
            return
        if self.isInterruptionRequested():
            result.close()
            return
        self.loaded.emit(result)


__all__ = [
    "PlaybackLoadCancelled",
    "PlaybackLoadResult",
    "PlaybackLoadThread",
    "build_customer_playback",
    "build_engineering_playback",
]
