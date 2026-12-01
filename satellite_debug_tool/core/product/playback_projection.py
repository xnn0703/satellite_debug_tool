"""Project support recordings onto the fixed customer playback channel set."""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
from typing import Callable, Optional

from satellite_debug_tool.core.profile import (
    CHANNEL_ROLE_ANTENNA_AZ,
    CHANNEL_ROLE_ANTENNA_EL,
    CHANNEL_ROLE_GPS_ALT,
    CHANNEL_ROLE_GPS_LAT,
    CHANNEL_ROLE_GPS_LON,
    CHANNEL_ROLE_PITCH,
    CHANNEL_ROLE_ROLL,
    CHANNEL_ROLE_SNR,
    CHANNEL_ROLE_YAW,
    ProfileStore,
)
from satellite_debug_tool.core.protocol import (
    CHANNEL_FLAG_DEFAULT_VISIBLE,
    ChannelDefEntry,
    ChannelSample,
    DataReport,
    DataType,
    ReceiverSignalMetric,
    ServiceFastState,
    ServiceReceiverSignal,
    ServiceSlowState,
)

from .models import RECEIVER_SIGNAL_FRESHNESS_MS, receiver_signal_sample
from .timestamps import U32UptimeMapper


CUSTOMER_PLAYBACK_HW_TYPE = "customer_playback"


class CustomerPlaybackChannel(IntEnum):
    ROLL = 0
    PITCH = 1
    YAW = 2
    BEAM_AZ = 3
    BEAM_EL = 4
    SNR = 5
    LONGITUDE = 6
    LATITUDE = 7
    ALTITUDE = 8
    DVB_CNR = 9
    BEACON_POWER = 10
    DEMOD_POWER = 11


@dataclass(frozen=True)
class CustomerChannelSpec:
    channel: CustomerPlaybackChannel
    source_name: str
    unit: str
    group_id: int
    display_min: float
    display_max: float
    legacy_role: str


CUSTOMER_CHANNEL_SPECS = (
    CustomerChannelSpec(
        CustomerPlaybackChannel.ROLL,
        "Roll",
        "deg",
        0,
        -180.0,
        180.0,
        CHANNEL_ROLE_ROLL,
    ),
    CustomerChannelSpec(
        CustomerPlaybackChannel.PITCH,
        "Pitch",
        "deg",
        0,
        -90.0,
        90.0,
        CHANNEL_ROLE_PITCH,
    ),
    CustomerChannelSpec(
        CustomerPlaybackChannel.YAW,
        "Yaw",
        "deg",
        0,
        0.0,
        360.0,
        CHANNEL_ROLE_YAW,
    ),
    CustomerChannelSpec(
        CustomerPlaybackChannel.BEAM_AZ,
        "Beam azimuth",
        "deg",
        1,
        0.0,
        360.0,
        CHANNEL_ROLE_ANTENNA_AZ,
    ),
    CustomerChannelSpec(
        CustomerPlaybackChannel.BEAM_EL,
        "Beam elevation",
        "deg",
        1,
        -10.0,
        90.0,
        CHANNEL_ROLE_ANTENNA_EL,
    ),
    CustomerChannelSpec(
        CustomerPlaybackChannel.SNR,
        "SNR",
        "dB",
        2,
        -10.0,
        30.0,
        CHANNEL_ROLE_SNR,
    ),
    CustomerChannelSpec(
        CustomerPlaybackChannel.LONGITUDE,
        "Longitude",
        "deg",
        4,
        -180.0,
        180.0,
        CHANNEL_ROLE_GPS_LON,
    ),
    CustomerChannelSpec(
        CustomerPlaybackChannel.LATITUDE,
        "Latitude",
        "deg",
        4,
        -90.0,
        90.0,
        CHANNEL_ROLE_GPS_LAT,
    ),
    CustomerChannelSpec(
        CustomerPlaybackChannel.ALTITUDE,
        "Altitude",
        "m",
        4,
        -1000.0,
        20000.0,
        CHANNEL_ROLE_GPS_ALT,
    ),
    CustomerChannelSpec(CustomerPlaybackChannel.DVB_CNR, "DVB CNR", "dB", 3, -10.0, 30.0, "rx_dvb_cnr"),
    CustomerChannelSpec(CustomerPlaybackChannel.BEACON_POWER, "Beacon power", "dBm", 4, -120.0, 0.0, "rx_beacon_power"),
    CustomerChannelSpec(CustomerPlaybackChannel.DEMOD_POWER, "Demodulated power", "dBm", 4, -120.0, 0.0, "rx_demod_power"),
)


_SIGNAL_CHANNELS = {
    ReceiverSignalMetric.DVB_CNR: CustomerPlaybackChannel.DVB_CNR,
    ReceiverSignalMetric.BEACON_POWER: CustomerPlaybackChannel.BEACON_POWER,
    ReceiverSignalMetric.DEMOD_POWER: CustomerPlaybackChannel.DEMOD_POWER,
}


def customer_channel_entries(
    translate: Callable[[str], str] = lambda text: text,
    *, receiver_signals: bool = False,
) -> list[ChannelDefEntry]:
    """Build the synthetic profile used only by the customer playback chart."""

    excluded = {CustomerPlaybackChannel.SNR} if receiver_signals else set(_SIGNAL_CHANNELS.values())
    return [
        ChannelDefEntry(
            channel_id=int(spec.channel),
            data_type=int(DataType.FLOAT32),
            group_id=spec.group_id,
            flags=CHANNEL_FLAG_DEFAULT_VISIBLE,
            name=translate(spec.source_name),
            unit=spec.unit,
            display_min=spec.display_min,
            display_max=spec.display_max,
        )
        for spec in CUSTOMER_CHANNEL_SPECS
        if spec.channel not in excluded
    ]


class CustomerPlaybackProjector:
    """Convert product-service or legacy Debug records into stable physical-quantity curves."""

    def __init__(
        self,
        *,
        source_profile: Optional[ProfileStore] = None,
        source_hw_type: Optional[str] = None,
        prefer_product_service: bool = False,
    ) -> None:
        self._prefer_product_service = bool(prefer_product_service)
        self._clock = U32UptimeMapper()
        self._legacy_ids: dict[int, int] = {}
        self._signal_scope: Optional[tuple[int, CustomerPlaybackChannel]] = None
        self._signal_source_ms: Optional[int] = None
        self._signal_report_ms: Optional[int] = None
        self._signal_gap = False
        if source_profile is not None and source_hw_type:
            for spec in CUSTOMER_CHANNEL_SPECS:
                entry = source_profile.find_channel_by_role(
                    source_hw_type, spec.legacy_role
                )
                if entry is not None:
                    self._legacy_ids[entry.channel_id] = int(spec.channel)

    def project(self, record: object) -> tuple[DataReport, ...]:
        """Project a recorded frame and any preceding inferred signal gap."""
        if isinstance(record, ServiceReceiverSignal):
            return self._project_receiver_signal(record)
        if isinstance(record, ServiceFastState):
            report = self._project_fast(record)
        elif isinstance(record, ServiceSlowState):
            report = self._project_slow(record)
        elif isinstance(record, DataReport) and not self._prefer_product_service:
            report = self._project_legacy(record)
        else:
            report = None
        return () if report is None else (report,)

    def begin_epoch(self) -> None:
        """Clear signal admission state at a recorded connection boundary."""
        self._signal_scope = None
        self._signal_source_ms = None
        self._signal_report_ms = None
        self._signal_gap = False

    def _project_receiver_signal(self, record: ServiceReceiverSignal) -> tuple[DataReport, ...]:
        report_ms = self._clock.add(record.timestamp)
        previous_report_ms = self._signal_report_ms
        if previous_report_ms is not None and report_ms <= previous_report_ms:
            return ()
        self._signal_report_ms = report_ms
        channel = _SIGNAL_CHANNELS.get(record.metric)
        scope = None if channel is None else (record.mode_epoch, channel)
        reports: list[DataReport] = []
        samples: list[ChannelSample] = []
        sample = receiver_signal_sample(record, report_ms)
        scope_changed = self._signal_scope != scope
        expiry_ms = report_ms if previous_report_ms is None else previous_report_ms + RECEIVER_SIGNAL_FRESHNESS_MS
        if self._signal_scope is not None and self._signal_source_ms is not None and not self._signal_gap:
            gap = ChannelSample(int(self._signal_scope[1]), float("nan"))
            if report_ms > expiry_ms:
                reports.append(DataReport(expiry_ms, [gap]))
                self._signal_gap = True
            elif scope_changed or sample is None:
                samples.append(gap)
                self._signal_gap = True
        if scope_changed:
            self._signal_source_ms = None
        self._signal_scope = scope
        if channel is not None and sample is not None:
            source_ms, value = sample
            if self._signal_source_ms is None or source_ms > self._signal_source_ms:
                self._signal_source_ms = source_ms
                self._signal_gap = False
                samples.append(ChannelSample(int(channel), value))
        if samples:
            reports.append(DataReport(report_ms, samples))
        return tuple(reports)

    def _report(
        self, timestamp: int, samples: list[ChannelSample]
    ) -> Optional[DataReport]:
        if not samples:
            return None
        return DataReport(self._clock.add(timestamp), samples)

    def _project_fast(self, record: ServiceFastState) -> Optional[DataReport]:
        fields = (
            (6, CustomerPlaybackChannel.ROLL, record.roll_deg),
            (7, CustomerPlaybackChannel.PITCH, record.pitch_deg),
            (8, CustomerPlaybackChannel.YAW, record.yaw_deg),
            (9, CustomerPlaybackChannel.BEAM_AZ, record.beam_az_deg),
            (10, CustomerPlaybackChannel.BEAM_EL, record.beam_el_deg),
            (11, CustomerPlaybackChannel.SNR, record.snr_db),
        )
        samples = [
            ChannelSample(int(channel), float(value))
            for bit, channel, value in fields
            if record.valid_mask & (1 << bit)
        ]
        return self._report(record.timestamp, samples)

    def _project_slow(self, record: ServiceSlowState) -> Optional[DataReport]:
        fields = (
            (0, CustomerPlaybackChannel.LATITUDE, record.latitude_deg),
            (1, CustomerPlaybackChannel.LONGITUDE, record.longitude_deg),
            (2, CustomerPlaybackChannel.ALTITUDE, record.altitude_m),
        )
        samples = [
            ChannelSample(int(channel), float(value))
            for bit, channel, value in fields
            if record.valid_mask & (1 << bit)
        ]
        return self._report(record.timestamp, samples)

    def _project_legacy(self, record: DataReport) -> Optional[DataReport]:
        samples = [
            ChannelSample(self._legacy_ids[sample.channel_id], float(sample.value))
            for sample in record.samples
            if sample.channel_id in self._legacy_ids
        ]
        return self._report(record.timestamp, samples)
