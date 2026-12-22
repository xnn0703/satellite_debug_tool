"""State store for stable customer Product Service protocol records."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
import math
import time
from typing import Optional

import numpy as np
from PySide6.QtCore import QObject, Signal

from satellite_debug_tool.core.protocol import (
    MonitorFanMetric,
    MonitorTemperatureId,
    MonitorTemperatureSource,
    SERVICE_CAPABILITY_MANUAL_GEO,
    SERVICE_FEATURE_MANUAL_GEO,
    ServiceCapabilities,
    ServiceComponentHealth,
    ServiceComponentValue,
    ServiceControlResponse,
    ServiceDeviceMonitor,
    ServiceExternalInsDiagnostics,
    ServiceFastState,
    ServiceGlobalSweep,
    ServiceWeakScan,
    ServiceDeviceTime,
    ServiceBeamPointing,
    SERVICE_CAPABILITY_BEAM_POINTING,
    SERVICE_CAPABILITY_TX_PA,
    SERVICE_CAPABILITY_DEVICE_TIME,
    ServiceReceiverSignal,
    ReceiverSignalMetric,
    ReceiverSignalQuality,
    ServiceHardwareIdentity,
    ServiceIdentity,
    ServiceLinkDetail,
    ServiceManualGeoStatus,
    ServiceMountStatus,
    ServiceNavigationSourceInfo,
    ServiceRfLockStatus,
    ServiceRfActuation,
    ServiceRxBeamPolarization,
    ServiceSlowState,
    ServiceTxBeamPolarization,
)

from .models import (
    Availability,
    LEGACY_COMPONENT_KEYS,
    RECEIVER_SIGNAL_FRESHNESS_MS,
    ComponentHealth,
    ControlMode,
    DeviceIdentity,
    DeviceMonitoring,
    ExternalInsDiagnostics,
    ExternalInsState,
    MonitorFan,
    MonitorTemperature,
    NavigationState,
    NavigationSource,
    NavigationSourceInfo,
    OperationalSnapshot,
    ProductSnapshot,
    ProductSource,
    ProductValue,
    RfCapabilities,
    SatelliteMode,
    ValueQuality,
    legacy_device_monitoring,
    receiver_signal_sample,
    tracking_phase_from_wire,
    stamp_snapshot_received,
    stamp_snapshot_source,
)
from .support_policy import customer_product_policy
from .timestamps import U32_HALF_RANGE, U32_MODULUS, U32UptimeUnwrapper


_NAVIGATION_STATES = {
    0: NavigationState.UNAVAILABLE,
    1: NavigationState.INITIALIZING,
    2: NavigationState.ALIGNING,
    3: NavigationState.READY,
    4: NavigationState.DEGRADED,
    5: NavigationState.FAULT,
}
_GNSS_FIX_NAMES = {
    0: "NO_FIX",
    1: "2D",
    2: "3D",
    3: "RTK_FIXED",
    4: "DGNSS",
    5: "RTK_FLOAT",
    6: "STALE",
}
_CONTROL_MODES = {
    0: ControlMode.AUTO,
    1: ControlMode.MANUAL,
}
_SATELLITE_MODES = {
    0: SatelliteMode.UNKNOWN,
    1: SatelliteMode.GEO,
    2: SatelliteMode.LEO_TLE,
}
_NAVIGATION_SOURCES = {
    0: NavigationSource.NONE,
    1: NavigationSource.ICM42688,
    2: NavigationSource.MG902,
    3: NavigationSource.BYNAV,
    4: NavigationSource.TRACE,
    5: NavigationSource.IAM20680,
    6: NavigationSource.MS6222,
    7: NavigationSource.DEBUG_ORACLE,
}
_EXTERNAL_INS_STATES = {
    0: ExternalInsState.NONE,
    1: ExternalInsState.STALE,
    2: ExternalInsState.UNALIGNED,
    3: ExternalInsState.ROLL_PITCH_READY,
    4: ExternalInsState.YAW_ALIGNED,
}

_SNR_HISTORY_SECONDS = 300.0
PRODUCT_FAST_STATE_STALE_SECONDS = 1.0
_SNR_MAX_RATE_HZ = 20
_SNR_HISTORY_CAPACITY = int(_SNR_HISTORY_SECONDS * _SNR_MAX_RATE_HZ) + _SNR_MAX_RATE_HZ
_BEAM_TRAIL_WINDOW_MS = 5000
_BEAM_ANGLE_MASK = (1 << 9) | (1 << 10)
_BEAM_POSE_MASK = (1 << 6) | (1 << 7) | (1 << 8)
_AFD01_MODELS = {"afd01", "afd01a", "afd01b", "afd01b2", "afd01c", "afd01d"}

COMPONENT_TEMPERATURE_HISTORY_SECONDS = 30.0 * 60.0
_COMPONENT_HEALTH_MAX_RATE_HZ = 2
_COMPONENT_TEMPERATURE_HISTORY_CAPACITY = (
    int(COMPONENT_TEMPERATURE_HISTORY_SECONDS * _COMPONENT_HEALTH_MAX_RATE_HZ)
    + _COMPONENT_HEALTH_MAX_RATE_HZ
)
_MONITOR_REPORT_FRESHNESS_S = 3.0
_MONITOR_TEMPERATURE_FRESHNESS_S = 5.0
_MONITOR_FAN_FRESHNESS_S = 3.0


@dataclass(frozen=True)
class ProductTelemetryCursor:
    """One Product telemetry stream position inside an explicit data epoch.

    ``generation`` proves a record arrived after a captured cursor, while the
    device timestamp distinguishes a genuinely later measurement from a UDP
    duplicate or out-of-order record.  ``epoch`` advances only when the session
    owner clears connection-scoped Product state.
    """

    epoch: int
    generation: int
    timestamp_ms: Optional[int]


class ProductServiceStore(QObject):
    """Keep the newest product records and expose one canonical snapshot."""

    updated = Signal()
    identity_replaced = Signal()
    control_response = Signal(object)

    def __init__(
        self,
        parent: Optional[QObject] = None,
        *,
        enforce_stale: bool = True,
    ) -> None:
        super().__init__(parent)
        self._enforce_stale = bool(enforce_stale)
        self._identity: Optional[ServiceIdentity] = None
        self._hardware_identity: Optional[ServiceHardwareIdentity] = None
        self._navigation_source: Optional[ServiceNavigationSourceInfo] = None
        self._external_ins: Optional[ServiceExternalInsDiagnostics] = None
        self._fast: Optional[ServiceFastState] = None
        self._slow: Optional[ServiceSlowState] = None
        self._link_detail: Optional[ServiceLinkDetail] = None
        self._rf_lock_status: Optional[ServiceRfLockStatus] = None
        self._rf_actuation: Optional[ServiceRfActuation] = None
        self._rf_actuation_generation = 0
        self._weak_scan: Optional[ServiceWeakScan] = None
        self._device_time: Optional[ServiceDeviceTime] = None
        self._beam_pointing: Optional[ServiceBeamPointing] = None
        self._beam_pointing_generation = 0
        self._weak_scan_generation = 0
        self._beam_polarizations: dict[str, ServiceRxBeamPolarization | ServiceTxBeamPolarization] = {}
        self._presence_identity_floor = -1
        self._components: Optional[ServiceComponentHealth] = None
        self._device_monitor: Optional[ServiceDeviceMonitor] = None
        self._capabilities: Optional[ServiceCapabilities] = None
        self._presence_waiting_caps = True
        self._manual_geo_status: Optional[ServiceManualGeoStatus] = None
        self._mount_status: Optional[ServiceMountStatus] = None
        self._received: dict[str, float] = {}
        self._telemetry_epoch = 0
        self._fast_telemetry_generation = 0
        self._slow_telemetry_generation = 0
        self._manual_geo_status_generation = 0
        self._mount_status_generation = 0
        self._identity_generation = 0
        self._hardware_identity_generation = 0
        self._navigation_source_generation = 0
        self._snr_history: deque[tuple[int, float]] = deque(
            maxlen=_SNR_HISTORY_CAPACITY
        )
        self._snr_timestamp = U32UptimeUnwrapper()
        self._beam_trail: deque[tuple[int, tuple[float, ...]]] = deque()
        self._beam_timestamp = U32UptimeUnwrapper()
        self._global_sweep: Optional[ServiceGlobalSweep] = None
        self._receiver_signal: Optional[ServiceReceiverSignal] = None
        self._receiver_history: deque[tuple[int, float]] = deque(maxlen=_SNR_HISTORY_CAPACITY)
        self._receiver_clock = U32UptimeUnwrapper()
        self._receiver_report_ms: Optional[int] = None
        self._receiver_sample_ms: Optional[int] = None
        self._component_temperature_history: dict[
            str, deque[tuple[int, float]]
        ] = {
            channel.key: deque(maxlen=_COMPONENT_TEMPERATURE_HISTORY_CAPACITY)
            for channel in MonitorTemperatureId
        }
        self._component_temperature_timestamp = U32UptimeUnwrapper()
        self._device_monitor_timestamp = U32UptimeUnwrapper()
        self._monitor_samples: dict[str | int, tuple[int, float]] = {}

    @property
    def service_available(self) -> bool:
        return (
            self._identity is not None
            or self._hardware_identity is not None
            or self._capabilities is not None
            or self._navigation_source is not None
            or self._external_ins is not None
            or self._fast is not None
            or self._receiver_signal is not None
            or self._manual_geo_status is not None
            or self._slow is not None
            or self._link_detail is not None
            or self._rf_lock_status is not None
            or self._rf_actuation is not None
            or self._components is not None
            or self._mount_status is not None
        )

    @property
    def telemetry_ready(self) -> bool:
        """快速遥测已经到达，可作为订阅生效证据。"""
        return self._fast is not None

    def fast_availability(self, now: float) -> Availability:
        """快状态帧的新鲜度独立于各测量字段的有效位。"""
        if self._fast is None:
            return Availability.PENDING
        if self._is_stale("fast", now, PRODUCT_FAST_STATE_STALE_SECONDS):
            return Availability.STALE
        return Availability.VALID

    @property
    def telemetry_epoch(self) -> int:
        """Return the connection-scoped Product telemetry epoch."""

        return self._telemetry_epoch

    @property
    def fast_telemetry_generation(self) -> int:
        """Monotonic generation of received FAST_STATE telemetry."""
        return self._fast_telemetry_generation

    @property
    def fast_telemetry_cursor(self) -> ProductTelemetryCursor:
        """Return the current FAST_STATE proof position."""

        return ProductTelemetryCursor(
            self._telemetry_epoch,
            self._fast_telemetry_generation,
            None if self._fast is None else int(self._fast.timestamp),
        )

    @property
    def slow_telemetry_generation(self) -> int:
        """Monotonic generation of received SLOW_STATE telemetry."""
        return self._slow_telemetry_generation

    @property
    def slow_telemetry_cursor(self) -> ProductTelemetryCursor:
        """Return the current SLOW_STATE proof position."""

        return ProductTelemetryCursor(
            self._telemetry_epoch,
            self._slow_telemetry_generation,
            None if self._slow is None else int(self._slow.timestamp),
        )

    @property
    def mount_status_generation(self) -> int:
        """Monotonic generation of received mount status records."""

        return self._mount_status_generation

    @property
    def mount_status_cursor(self) -> ProductTelemetryCursor:
        """Return the current mount-status proof position."""

        return ProductTelemetryCursor(
            self._telemetry_epoch,
            self._mount_status_generation,
            (
                None
                if self._mount_status is None
                else int(self._mount_status.timestamp)
            ),
        )

    @property
    def identity_generation(self) -> int:
        """Monotonic generation of product identity records."""

        return self._identity_generation

    @property
    def hardware_identity_generation(self) -> int:
        """Monotonic generation of hardware identity records."""

        return self._hardware_identity_generation

    @property
    def navigation_source_generation(self) -> int:
        """Monotonic generation of navigation-source configuration records."""

        return self._navigation_source_generation

    @property
    def service_protocol(self) -> Optional[int]:
        """Return the device-declared Product Service version when it is valid."""
        identity = self._identity
        if identity is None or not (identity.valid_mask & (1 << 4)):
            return None
        return int(identity.protocol_version)

    @property
    def product_identity(self) -> Optional[str]:
        """Return the device-declared product model when its valid bit is set."""

        identity = self._identity
        if identity is None or not (identity.valid_mask & (1 << 0)):
            return None
        model = identity.model.strip()
        return model or None

    @property
    def is_ufd45_v11(self) -> bool:
        return self.service_protocol == 11 and (self.product_identity or "").casefold() == "ufd45"

    @property
    def has_snr_stream(self) -> bool:
        return bool(self._snr_history)

    @property
    def capabilities_record(self) -> Optional[ServiceCapabilities]:
        caps = self._capabilities
        if caps and (self._presence_waiting_caps or self._identity_generation <= self._presence_identity_floor):
            mask = SERVICE_CAPABILITY_BEAM_POINTING | SERVICE_CAPABILITY_TX_PA
            if caps.valid_mask & mask:
                return replace(caps, valid_mask=caps.valid_mask & ~mask)
        return caps

    @property
    def manual_geo_status_record(self) -> Optional[ServiceManualGeoStatus]:
        """Return the current manual GEO status while its reporting stream is fresh."""

        if self._is_stale("manual_geo_status", time.monotonic(), 3.0):
            return None
        return self._manual_geo_status

    @property
    def manual_geo_telemetry_cursor(self) -> ProductTelemetryCursor:
        """Return the manual GEO readback position in the current connection epoch."""

        record = self._manual_geo_status
        return ProductTelemetryCursor(
            self._telemetry_epoch,
            self._manual_geo_status_generation,
            None if record is None else record.timestamp,
        )

    @property
    def rf_actuation_record(self) -> Optional[ServiceRfActuation]:
        """Array command evidence from the current reporting stream."""
        deadline = self.rf_actuation_expiry_monotonic_s
        if deadline is not None and time.monotonic() >= deadline:
            return None
        return self._rf_actuation

    @property
    def rf_actuation_expiry_monotonic_s(self) -> Optional[float]:
        """Return the local time at which the array command report expires."""
        received = self._received.get("rf_actuation")
        return received + 3.0 if self._enforce_stale and received is not None else None

    @property
    def beam_pointing(self) -> ProductValue[ServiceBeamPointing]:
        if self._beam_pointing is None:
            return ProductValue(availability=Availability.PENDING)
        stale = self._is_stale("beam_pointing", time.monotonic(), PRODUCT_FAST_STATE_STALE_SECONDS)
        value = ProductValue.stale if stale else ProductValue.valid
        return value(self._beam_pointing, self._beam_pointing.timestamp,
                     received_monotonic_s=self._received["beam_pointing"])

    @property
    def beam_pointing_telemetry_cursor(self) -> ProductTelemetryCursor:
        return ProductTelemetryCursor(
            self._telemetry_epoch, self._beam_pointing_generation,
            None if self._beam_pointing is None else self._beam_pointing.timestamp,
        )

    @property
    def weak_scan_record(self) -> Optional[ServiceWeakScan]:
        if self._is_stale("weak_scan", time.monotonic(), 3.0):
            return None
        return self._weak_scan

    @property
    def weak_scan_telemetry_cursor(self) -> ProductTelemetryCursor:
        return ProductTelemetryCursor(
            self._telemetry_epoch, self._weak_scan_generation,
            None if self._weak_scan is None else self._weak_scan.timestamp,
        )

    @property
    def rf_actuation_telemetry_cursor(self) -> ProductTelemetryCursor:
        record = self._rf_actuation
        return ProductTelemetryCursor(
            self._telemetry_epoch,
            self._rf_actuation_generation,
            None if record is None else record.timestamp,
        )

    @property
    def mount_status_record(self) -> Optional[ServiceMountStatus]:
        """Return the current connection's authoritative mount status."""

        return self._mount_status

    @property
    def slow_state_record(self) -> Optional[ServiceSlowState]:
        return self._slow

    def clear(self) -> None:
        self._identity = None
        self._hardware_identity = None
        self._navigation_source = None
        self._capabilities = None
        self._received.clear()
        self.begin_telemetry_epoch()

    def begin_telemetry_epoch(self) -> None:
        """新采集段保留已知静态身份；动态回读、历史和时间锚点共同失效。"""
        self._telemetry_epoch += 1
        self._fast = None
        self._slow = None
        self._external_ins = None
        self._link_detail = None
        self._rf_lock_status = None
        self._clear_beam_reports()
        self._reset_device_monitoring()
        self._manual_geo_status = None
        self._mount_status = None
        for key in (
            "fast", "slow", "external_ins", "link_detail", "rf_lock_status", "manual_geo_status",
            "mount_status",
        ):
            self._received.pop(key, None)
        self._snr_history.clear()
        self._snr_timestamp.reset()
        self._reset_beam_trail()
        self._receiver_signal = None
        self._receiver_history.clear()
        self._receiver_clock.reset()
        self._receiver_report_ms = None
        self._receiver_sample_ms = None
        self._received.pop("receiver_signal", None)
        self.updated.emit()

    def _clear_device_time(self) -> None:
        self._device_time = None
        self._received.pop("device_time", None)

    def _reset_device_monitoring(self) -> None:
        self._clear_device_time()
        self._components = None
        self._device_monitor = None
        self._received.pop("components", None)
        self._received.pop("device_monitor", None)
        self._component_temperature_timestamp.reset()
        self._device_monitor_timestamp.reset()
        self._monitor_samples.clear()
        for history in self._component_temperature_history.values():
            history.clear()

    def clear_history(self) -> None:
        """Clear presentation histories while retaining current device facts."""

        self._snr_history.clear()
        self._beam_trail.clear()
        self._receiver_history.clear()
        for history in self._component_temperature_history.values():
            history.clear()
        self.updated.emit()

    def _reset_beam_trail(self) -> None:
        """Drop beam and timing reports from a previous device or telemetry epoch."""
        self._beam_trail.clear()
        self._beam_timestamp.reset()
        self._global_sweep = None
        self._weak_scan = None
        self._received.pop("weak_scan", None)
        self._received.pop("global_sweep", None)

    def _clear_pointing(self) -> None:
        self._beam_pointing = None
        self._received.pop("beam_pointing", None)

    def _clear_beam_reports(self) -> None:
        self._rf_actuation = None
        self._received.pop("rf_actuation", None)
        self._clear_pointing()
        for key in self._beam_polarizations:
            self._received.pop(key, None)
        self._beam_polarizations.clear()

    def invalidate_presence_reports(self) -> None:
        """Require a new Product identity after the current presence ends."""
        self._presence_identity_floor = self._identity_generation
        self._presence_waiting_caps = True
        self._clear_device_time()
        self._clear_beam_reports()
        self.updated.emit()

    def feed(self, record, *, received_monotonic: Optional[float] = None) -> bool:
        received = (
            time.monotonic()
            if received_monotonic is None
            else float(received_monotonic)
        )
        key = ""
        identity_replaced = False
        if isinstance(record, ServiceIdentity):
            previous = self._identity
            identity_replaced = previous is not None and (
                previous.model != record.model
                or previous.protocol_version != record.protocol_version
                or previous.serial_number != record.serial_number
                or previous.main_firmware != record.main_firmware
            )
            if identity_replaced:
                self._clear_beam_reports()
                self._reset_beam_trail()
                self._reset_device_monitoring()
            elif previous is not None and (previous.valid_mask ^ record.valid_mask) & 0x17:
                self._reset_device_monitoring()
            self._identity = record
            self._identity_generation += 1
            key = "identity"
        elif isinstance(record, ServiceHardwareIdentity):
            previous = self._hardware_identity
            identity_replaced = (
                previous is not None
                and bool(previous.valid_mask & record.valid_mask & 1)
                and previous.uid_words != record.uid_words
            )
            if identity_replaced:
                self._reset_beam_trail()
                self._reset_device_monitoring()
            self._hardware_identity = record
            self._hardware_identity_generation += 1
            key = "hardware_identity"
        elif isinstance(record, ServiceNavigationSourceInfo):
            self._navigation_source = record
            self._navigation_source_generation += 1
            key = "navigation_source"
        elif isinstance(record, ServiceExternalInsDiagnostics):
            self._external_ins = record
            key = "external_ins"
        elif isinstance(record, ServiceFastState):
            product = (self.product_identity or "").casefold()
            if product == "ufd45" and self._fast is not None:
                delta = (record.timestamp - self._fast.timestamp) % U32_MODULUS
                if not 0 < delta < U32_HALF_RANGE:
                    return False
            if product == "ufd45" or product in _AFD01_MODELS:
                self._cache_beam_command(record, received, include_pose=product in _AFD01_MODELS)
            self._fast = record
            key = "fast"
            self._fast_telemetry_generation += 1
            if record.valid_mask & (1 << 11):
                timestamp = self._snr_timestamp.add(record.timestamp)
                if timestamp is not None:
                    self._snr_history.append((timestamp, float(record.snr_db)))
                    cutoff = timestamp - int(_SNR_HISTORY_SECONDS * 1000.0)
                    while self._snr_history and self._snr_history[0][0] < cutoff:
                        self._snr_history.popleft()
        elif isinstance(record, ServiceReceiverSignal):
            if not self._feed_receiver_signal(record):
                return False
            key = "receiver_signal"
        elif isinstance(record, ServiceSlowState):
            self._slow = record
            key = "slow"
            self._slow_telemetry_generation += 1
        elif isinstance(record, ServiceLinkDetail):
            self._link_detail = record
            key = "link_detail"
        elif isinstance(record, ServiceRfLockStatus):
            self._rf_lock_status = record
            key = "rf_lock_status"
        elif isinstance(record, ServiceComponentHealth):
            if self._components is not None:
                advance = (record.timestamp - self._components.timestamp) % U32_MODULUS
                if not 0 < advance < U32_HALF_RANGE:
                    return False
            self._components = record
            key = "components"
            self._cache_component_temperatures(record)
        elif isinstance(record, ServiceDeviceMonitor):
            if not self._feed_device_monitor(record, received):
                return False
            key = "device_monitor"
        elif isinstance(record, ServiceCapabilities):
            if not record.valid_mask & SERVICE_CAPABILITY_DEVICE_TIME:
                self._clear_device_time()
            previous_mask = self._capabilities.valid_mask if self._capabilities else 0
            if (previous_mask ^ record.valid_mask) & (SERVICE_CAPABILITY_BEAM_POINTING | SERVICE_CAPABILITY_TX_PA):
                self._clear_pointing()
            self._capabilities = record
            self._presence_waiting_caps = False
            key = "capabilities"
        elif isinstance(record, ServiceManualGeoStatus):
            previous = self._manual_geo_status
            if previous is not None:
                delta = (record.timestamp - previous.timestamp) & 0xFFFFFFFF
                if not 0 < delta < U32_HALF_RANGE:
                    return False
            self._manual_geo_status = record
            self._manual_geo_status_generation += 1
            key = "manual_geo_status"
        elif isinstance(record, ServiceRfActuation):
            previous = self._rf_actuation
            if previous is not None:
                delta = (record.timestamp - previous.timestamp) % U32_MODULUS
                if not 0 < delta < U32_HALF_RANGE:
                    return False
            self._rf_actuation = record
            self._rf_actuation_generation += 1
            key = "rf_actuation"
        elif isinstance(record, (ServiceRxBeamPolarization, ServiceTxBeamPolarization)):
            if self._identity_generation <= self._presence_identity_floor:
                return False
            key = "rx_beam_polarization" if isinstance(record, ServiceRxBeamPolarization) else "tx_beam_polarization"
            previous = self._beam_polarizations.get(key)
            if previous is not None:
                delta = (record.timestamp - previous.timestamp) % U32_MODULUS
                if not 0 < delta < U32_HALF_RANGE:
                    return False
            self._beam_polarizations[key] = record
        elif isinstance(record, ServiceBeamPointing):
            if self._optional_report_availability(SERVICE_CAPABILITY_BEAM_POINTING) is not Availability.VALID:
                return False
            if self._beam_pointing is not None:
                delta = (record.timestamp - self._beam_pointing.timestamp) % U32_MODULUS
                if not 0 < delta < U32_HALF_RANGE:
                    return False
            self._beam_pointing = record
            self._beam_pointing_generation += 1
            key = "beam_pointing"
        elif isinstance(record, ServiceDeviceTime):
            if self._optional_report_availability(SERVICE_CAPABILITY_DEVICE_TIME) is not Availability.VALID:
                return False
            if self._device_time is not None:
                delta = (record.timestamp - self._device_time.timestamp) % U32_MODULUS
                if not 0 < delta < U32_HALF_RANGE:
                    return False
            self._device_time = record
            key = "device_time"
        elif isinstance(record, ServiceWeakScan):
            if self._weak_scan is not None:
                delta = (record.timestamp - self._weak_scan.timestamp) % U32_MODULUS
                if not 0 < delta < U32_HALF_RANGE:
                    return False
            self._weak_scan = record
            self._weak_scan_generation += 1
            key = "weak_scan"
        elif isinstance(record, ServiceGlobalSweep):
            previous = self._global_sweep
            if previous is not None:
                delta = (record.timestamp - previous.timestamp) % U32_MODULUS
                if not 0 < delta < U32_HALF_RANGE:
                    return False
            self._global_sweep = record
            key = "global_sweep"
        elif isinstance(record, ServiceMountStatus):
            self._mount_status = record
            self._mount_status_generation += 1
            key = "mount_status"
        elif isinstance(record, ServiceControlResponse):
            self.control_response.emit(record)
            return True
        else:
            return False
        self._received[key] = received
        if key == "global_sweep" and self._beam_trail:
            self._trim_beam_trail(self._beam_trail[-1][0], self._beam_window_ms(received))
        if identity_replaced:
            # 新身份的可选报告需与本次能力声明配对。其他产品服务保留自己的身份准入规则。
            self._presence_waiting_caps = True
            self.identity_replaced.emit()
        self.updated.emit()
        return True

    def snapshot(
        self,
        *,
        now_monotonic: Optional[float] = None,
    ) -> ProductSnapshot:
        base = ProductSnapshot()
        now = time.monotonic() if now_monotonic is None else float(now_monotonic)
        identity = self._identity_snapshot(base.identity)
        operation = self._operation_snapshot(base.operation, now)
        converter, tx_array, rx_array = self._component_snapshot(base, now)
        capabilities = self._capability_snapshot(base.rf_capabilities)
        navigation_sources = self._navigation_source_snapshot(base.navigation_sources)
        external_ins = self._external_ins_snapshot(base.external_ins, now)
        source = "product_service" if self.service_available else base.source
        snapshot = ProductSnapshot(
            identity=identity,
            operation=operation,
            converter=converter,
            tx_array=tx_array,
            rx_array=rx_array,
            rf_capabilities=capabilities,
            navigation_sources=navigation_sources,
            external_ins=external_ins,
            source=source,
            device_monitoring=self._device_monitoring((converter, tx_array, rx_array), now),
            device_time=self._device_time_snapshot(now),
        )
        return stamp_snapshot_source(snapshot, ProductSource.PRODUCT_SERVICE)

    def _optional_report_availability(self, mask: int) -> Optional[Availability]:
        policy = customer_product_policy(self.product_identity)
        if policy is None or not (policy.hardware_type.startswith("afd01") or policy.hardware_type == "ufd45"):
            return None
        if (
            self._identity_generation <= self._presence_identity_floor
            or self._presence_waiting_caps or self._capabilities is None or self.service_protocol is None
        ):
            return Availability.PENDING
        if (
            self.service_protocol in policy.supported_service_protocols
            and self._capabilities.valid_mask & mask
        ):
            return Availability.VALID
        return Availability.UNSUPPORTED

    def _device_time_snapshot(self, now: float) -> Optional[ProductValue[ServiceDeviceTime]]:
        capability = self._optional_report_availability(SERVICE_CAPABILITY_DEVICE_TIME)
        if capability is None:
            return None
        if capability is not Availability.VALID:
            return ProductValue(availability=capability)
        if self._device_time is None:
            return ProductValue.pending()
        value = ProductValue.stale if self._is_stale("device_time", now, 3.0) else ProductValue.valid
        return value(self._device_time, self._device_time.timestamp, received_monotonic_s=self._received["device_time"])

    def _beam_window_ms(self, now: float) -> Optional[int]:
        """Return the current device-time window model supported by this product."""
        product = (self.product_identity or "").casefold()
        sweep = self._global_sweep
        if (
            sweep is not None and sweep.global_sweep_ms > 0
            and (product == "ufd45" or product in _AFD01_MODELS)
            and not self._is_stale("global_sweep", now, 3.0)
        ):
            return sweep.global_sweep_ms * 3 // 2
        return _BEAM_TRAIL_WINDOW_MS if product == "ufd45" else None

    def _trim_beam_trail(self, timestamp: int, window_ms: Optional[int]) -> None:
        if window_ms is None:
            self._beam_trail.clear()
        else:
            while self._beam_trail and self._beam_trail[0][0] < timestamp - window_ms:
                self._beam_trail.popleft()

    def _cache_beam_command(self, record: ServiceFastState, received: float, *, include_pose: bool) -> None:
        """Append ordered native beam commands and the AFD01 pose at each point."""
        timestamp = self._beam_timestamp.add(record.timestamp)
        if timestamp is None or (self._beam_trail and timestamp <= self._beam_trail[-1][0]):
            return
        window_ms = self._beam_window_ms(received)
        angles = (record.beam_az_deg, record.beam_el_deg)
        mask = _BEAM_ANGLE_MASK
        if include_pose:
            angles += (record.roll_deg, record.pitch_deg, record.yaw_deg)
            mask |= _BEAM_POSE_MASK
        if (
            window_ms is None or (record.valid_mask & mask) != mask
            or abs(record.beam_el_deg) > 90.0 or not all(map(math.isfinite, angles))
        ):
            self._beam_trail.clear()
            return
        if self._beam_trail and (
            timestamp - self._beam_trail[-1][0] > PRODUCT_FAST_STATE_STALE_SECONDS * 1000.0
            or self._is_stale("fast", received, PRODUCT_FAST_STATE_STALE_SECONDS)
        ):
            self._beam_trail.clear()
        self._trim_beam_trail(timestamp, window_ms)
        point = (timestamp, angles)
        if self._beam_trail and self._beam_trail[-1][1] == angles:
            self._beam_trail[-1] = point
        else:
            self._beam_trail.append(point)

    def beam_trail(self) -> Optional[tuple[tuple[float, ...], ...]]:
        """Return ordered points for the active time window, or None for legacy rendering."""
        now = time.monotonic()
        window_ms = self._beam_window_ms(now)
        if window_ms is None:
            self._beam_trail.clear()
            return None
        if self._is_stale("fast", now, PRODUCT_FAST_STATE_STALE_SECONDS):
            return ()
        if self._beam_trail:
            self._trim_beam_trail(self._beam_trail[-1][0], window_ms)
        return tuple(angles for _, angles in self._beam_trail)

    def _feed_receiver_signal(self, record: ServiceReceiverSignal) -> bool:
        """Accept one ordered report and append only new physical samples."""
        report_ms = self._receiver_clock.add(record.timestamp)
        if report_ms is None or report_ms == self._receiver_report_ms:
            return False
        previous = self._receiver_signal
        previous_report_ms = self._receiver_report_ms
        sample = receiver_signal_sample(record, report_ms)
        scope_changed = previous is None or (previous.mode_epoch, previous.metric) != (record.mode_epoch, record.metric)
        if scope_changed:
            self._receiver_history.clear()
            self._receiver_sample_ms = None
        elif sample is not None and self._receiver_sample_ms is not None and sample[0] < self._receiver_sample_ms:
            return False
        self._receiver_signal = record
        self._receiver_report_ms = report_ms
        if self._receiver_history and math.isfinite(self._receiver_history[-1][1]):
            expiry_ms = report_ms if previous_report_ms is None else previous_report_ms + RECEIVER_SIGNAL_FRESHNESS_MS
            if sample is None or report_ms > expiry_ms:
                self._receiver_history.append((min(expiry_ms, report_ms), math.nan))
        if sample is not None:
            sample_ms, value = sample
            if self._receiver_sample_ms is None or sample_ms > self._receiver_sample_ms:
                latest_ms = None if not self._receiver_history else self._receiver_history[-1][0]
                if latest_ms is None or sample_ms > latest_ms:
                    self._receiver_history.append((sample_ms, value))
                self._receiver_sample_ms = sample_ms
        cutoff = report_ms - int(_SNR_HISTORY_SECONDS * 1000)
        while self._receiver_history and self._receiver_history[0][0] < cutoff:
            self._receiver_history.popleft()
        return True

    def receiver_signal(
        self, *, now_monotonic: Optional[float] = None
    ) -> tuple[ReceiverSignalMetric, ReceiverSignalQuality, ProductValue[float]]:
        """Return the current receiver metric, quality and displayable value."""
        record = self._receiver_signal
        report_ms = self._receiver_report_ms
        if record is None or report_ms is None:
            return ReceiverSignalMetric.UNKNOWN, ReceiverSignalQuality.WAITING, ProductValue.pending()
        now = time.monotonic() if now_monotonic is None else float(now_monotonic)
        if self._is_stale("receiver_signal", now, RECEIVER_SIGNAL_FRESHNESS_MS / 1000.0):
            return record.metric, ReceiverSignalQuality.STALE, ProductValue.stale()
        sample = receiver_signal_sample(record, report_ms)
        if sample is None:
            return record.metric, record.quality, ProductValue.pending()
        sample_ms, reading = sample
        quality = ValueQuality.DERIVED if record.quality == ReceiverSignalQuality.UNLOCKED else ValueQuality.MEASURED
        value = ProductValue.valid(reading, sample_ms, source=ProductSource.PRODUCT_SERVICE, quality=quality)
        return record.metric, record.quality, value

    @property
    def receiver_signal_report_time_s(self) -> Optional[float]:
        """Return device uptime of the latest receiver report, including signal gaps."""
        return None if self._receiver_report_ms is None else self._receiver_report_ms / 1000.0

    def receiver_signal_history(self) -> tuple[np.ndarray, np.ndarray]:
        """Return the current mode's five-minute history in device uptime seconds."""
        times = np.asarray([timestamp / 1000.0 for timestamp, _ in self._receiver_history], dtype=np.float64)
        values = np.asarray([value for _, value in self._receiver_history], dtype=np.float32)
        return times, values

    def snr_history(self, *, window_s: float = 300.0, finite_only: bool = False) -> tuple[np.ndarray, np.ndarray]:
        # 统计窗口以最后一个有限样本为终点，绘图窗口保留原始断点。
        samples = ([s for s in self._snr_history if math.isfinite(s[1])]
                   if finite_only else list(self._snr_history))
        if not samples:
            return np.array([], dtype=np.float64), np.array([], dtype=np.float32)
        end = samples[-1][0]
        cutoff = end - int(max(0.0, window_s) * 1000.0)
        selected = [(timestamp, value) for timestamp, value in samples if timestamp >= cutoff]
        times = np.asarray([timestamp / 1000.0 for timestamp, _ in selected])
        values = np.asarray([value for _, value in selected], dtype=np.float32)
        return times, values

    def component_temperature_history(
        self,
        component: str,
        *,
        window_s: float = COMPONENT_TEMPERATURE_HISTORY_SECONDS,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Return one component's canonical temperature history.

        Invalid temperature fields are represented as ``NaN`` so plots retain
        a visible gap instead of connecting across missing samples or inventing
        a real ``0 °C`` value.
        """

        key = str(component).strip().lower()
        if key not in self._component_temperature_history:
            raise ValueError(f"unknown Product component: {component}")
        history = self._component_temperature_history[key]
        if not history:
            return np.array([], dtype=np.float64), np.array([], dtype=np.float32)
        samples = list(history)
        end = samples[-1][0]
        cutoff = end - int(max(0.0, float(window_s)) * 1000.0)
        selected = [(timestamp, value) for timestamp, value in samples if timestamp >= cutoff]
        times = np.asarray([timestamp / 1000.0 for timestamp, _ in selected])
        values = np.asarray([value for _, value in selected], dtype=np.float32)
        return times, values

    def _cache_component_temperatures(
        self,
        record: ServiceComponentHealth,
    ) -> None:
        timestamp = self._component_temperature_timestamp.add(record.timestamp)
        if timestamp is None:
            return
        cutoff = timestamp - int(COMPONENT_TEMPERATURE_HISTORY_SECONDS * 1000.0)
        for key in LEGACY_COMPONENT_KEYS:
            component = getattr(record, key)
            temperature = float(component.temperature_c)
            value = (
                temperature
                if component.valid_mask & (1 << 1) and math.isfinite(temperature)
                else math.nan
            )
            self._append_temperature(key, timestamp, value, cutoff)

    def _append_temperature(self, key: str, timestamp: int, value: float, cutoff: int) -> None:
        history = self._component_temperature_history[key]
        history.append((timestamp, value))
        while history and history[0][0] < cutoff:
            history.popleft()

    def _feed_device_monitor(self, record: ServiceDeviceMonitor, received: float) -> bool:
        previous = self._device_monitor
        if previous is not None:
            advance = (record.timestamp - previous.timestamp) % U32_MODULUS
            if not 0 < advance < U32_HALF_RANGE:
                return False
        report_ms = self._device_monitor_timestamp.add(record.timestamp)
        if report_ms is None:
            return False
        self._device_monitor = record

        sampled = {
            entry.channel.key for entry in record.temperatures if entry.source is MonitorTemperatureSource.SAMPLED
        }
        metrics = {entry.index: entry.metric for entry in record.fans}
        if previous is not None:
            for entry in previous.temperatures:
                key = entry.channel.key
                if entry.source is MonitorTemperatureSource.SAMPLED and key not in sampled:
                    self._monitor_samples.pop(key, None)
                    self._component_temperature_history[key].clear()
            for entry in previous.fans:
                if metrics.get(entry.index) is not entry.metric:
                    self._monitor_samples.pop(entry.index, None)

        cutoff = report_ms - int(COMPONENT_TEMPERATURE_HISTORY_SECONDS * 1000.0)
        for entry in record.temperatures:
            if entry.source is not MonitorTemperatureSource.SAMPLED:
                continue
            key = entry.channel.key
            history = self._component_temperature_history[key]
            if entry.valid:
                previous_sample = self._monitor_samples.get(key)
                sample_ms, origin = self._observe_monitor_sample(key, entry.sample_ms, report_ms, received)
                if received - origin <= _MONITOR_TEMPERATURE_FRESHNESS_S:
                    new_sample = previous_sample is None or sample_ms > previous_sample[0]
                    if new_sample and (not history or sample_ms >= history[-1][0]):
                        self._append_temperature(key, sample_ms, entry.celsius, cutoff)
                    continue
            if history and math.isfinite(history[-1][1]):
                self._append_temperature(key, report_ms, math.nan, cutoff)
            while history and history[0][0] < cutoff:
                history.popleft()
        for entry in record.fans:
            if entry.valid:
                self._observe_monitor_sample(entry.index, entry.sample_ms, report_ms, received)
        return True

    def _observe_monitor_sample(
        self, key: str | int, raw_sample_ms: int, report_ms: int, received: float,
    ) -> tuple[int, float]:
        age_ms = (report_ms - raw_sample_ms) % U32_MODULUS
        sample_ms = report_ms - age_ms
        origin = received - age_ms / 1000.0
        previous = self._monitor_samples.get(key)
        if previous is not None:
            if sample_ms < previous[0]:
                return sample_ms, -math.inf
            if sample_ms == previous[0]:
                origin = min(origin, previous[1])
        sample = (sample_ms, origin)
        self._monitor_samples[key] = sample
        return sample

    def _monitor_value(
        self, key: str | int, value: Optional[float], sample_ms: int, now: float, limit: float,
    ) -> ProductValue[float]:
        report_stale = self._is_stale("device_monitor", now, _MONITOR_REPORT_FRESHNESS_S)
        sample = self._monitor_samples.get(key)
        if value is None:
            if report_stale or (isinstance(key, str) and sample is not None):
                return ProductValue.stale()
            return ProductValue.pending()
        if sample is None or sample[0] % U32_MODULUS != sample_ms:
            return ProductValue.stale()
        stale = report_stale or (self._enforce_stale and now - sample[1] > limit)
        factory = ProductValue.stale if stale else ProductValue.valid
        return factory(
            value, sample_ms,
            source=ProductSource.PRODUCT_SERVICE,
            quality=ValueQuality.MEASURED,
            received_monotonic_s=self._received.get("device_monitor"),
        )

    def _device_monitoring(self, components: tuple[ComponentHealth, ...], now: float) -> DeviceMonitoring:
        product = self.product_identity or ""
        record = self._device_monitor
        policy = customer_product_policy(product)
        if record is None or policy is None or self.service_protocol not in policy.supported_service_protocols:
            return legacy_device_monitoring(product, components if self._components is not None else ())
        legacy_health = dict(zip(LEGACY_COMPONENT_KEYS, components))
        temperatures = []
        for entry in sorted(record.temperatures, key=lambda temp: temp.channel):
            key = entry.channel.key
            if entry.source is MonitorTemperatureSource.LEGACY:
                health = legacy_health[key]
            elif entry.source is MonitorTemperatureSource.SAMPLED:
                health = ComponentHealth(temperature_c=self._monitor_value(
                    key, entry.celsius if entry.valid else None, entry.sample_ms, now, _MONITOR_TEMPERATURE_FRESHNESS_S,
                ))
            else:
                health = ComponentHealth()
            temperatures.append(MonitorTemperature(key, entry.source, health))
        fans = tuple(
            MonitorFan(fan.index, fan.metric, fan.status, self._monitor_value(
                fan.index,
                (fan.value / 100.0 if fan.metric is MonitorFanMetric.PWM else float(fan.value)) if fan.valid else None,
                fan.sample_ms, now, _MONITOR_FAN_FRESHNESS_S,
            ))
            for fan in sorted(record.fans, key=lambda fan: fan.index)
        )
        return DeviceMonitoring(tuple(temperatures), fans)

    def component_temperature_value(self, component: str) -> ProductValue[float]:
        """Read the current series value using the same freshness rules as the overview."""
        key = component.strip().lower()
        if key not in self._component_temperature_history:
            raise ValueError(f"unknown Product component: {component}")
        now = time.monotonic()
        components = self._component_snapshot(ProductSnapshot(), now)
        if key in LEGACY_COMPONENT_KEYS:
            return components[LEGACY_COMPONENT_KEYS.index(key)].temperature_c
        monitoring = self._device_monitoring(components, now)
        return next(
            (temperature.health.temperature_c for temperature in monitoring.temperatures if temperature.key == key),
            ProductValue.unsupported(),
        )

    def _identity_snapshot(self, fallback: DeviceIdentity) -> DeviceIdentity:
        record = self._identity
        identity = fallback
        if record is not None:
            mask = record.valid_mask
            identity = replace(
                identity,
                model=self._static(mask, 0, record.model, record.timestamp),
                serial_number=self._static(mask, 1, record.serial_number, record.timestamp),
                main_firmware=self._static(mask, 2, record.main_firmware, record.timestamp),
                boot_firmware=self._static(mask, 3, record.boot_firmware, record.timestamp),
                protocol_version=self._static(
                    mask, 4, f"v{record.protocol_version}", record.timestamp
                ),
            )
            identity = stamp_snapshot_received(
                identity,
                self._received.get("identity"),
            )
        hardware = self._hardware_identity
        if hardware is not None:
            mask = hardware.valid_mask
            identity = replace(
                identity,
                device_uid=self._static(mask, 0, hardware.device_uid, hardware.timestamp),
                mac_address=self._static(mask, 1, hardware.mac_text, hardware.timestamp),
                mac_source=self._static(mask, 2, hardware.mac_source, hardware.timestamp),
            )
            identity = stamp_snapshot_received(
                identity,
                self._received.get("hardware_identity"),
            )
        return identity

    def _operation_snapshot(
        self, fallback: OperationalSnapshot, now: float
    ) -> OperationalSnapshot:
        operation = fallback
        fast = self._fast
        if fast is not None:
            stale = self.fast_availability(now) == Availability.STALE
            operation = replace(
                operation,
                control_mode=self._dynamic(
                    fast.valid_mask,
                    0,
                    _CONTROL_MODES.get(fast.control_mode, ControlMode.UNKNOWN),
                    fast.timestamp,
                    stale,
                ),
                tracking_phase=self._dynamic(
                    fast.valid_mask,
                    1,
                    tracking_phase_from_wire(fast.tracking_phase),
                    fast.timestamp,
                    stale,
                ),
                locked=self._dynamic(fast.valid_mask, 2, fast.locked, fast.timestamp, stale),
                navigation=self._dynamic(
                    fast.valid_mask,
                    3,
                    _NAVIGATION_STATES.get(fast.navigation_state, NavigationState.UNKNOWN),
                    fast.timestamp,
                    stale,
                ),
                gnss_fix=self._dynamic(
                    fast.valid_mask,
                    4,
                    _GNSS_FIX_NAMES.get(fast.gnss_fix, "UNKNOWN"),
                    fast.timestamp,
                    stale,
                ),
                tx_enabled=self._dynamic(fast.valid_mask, 5, fast.tx_enabled, fast.timestamp, stale),
                roll_deg=self._dynamic(fast.valid_mask, 6, fast.roll_deg, fast.timestamp, stale),
                pitch_deg=self._dynamic(fast.valid_mask, 7, fast.pitch_deg, fast.timestamp, stale),
                yaw_deg=self._dynamic(fast.valid_mask, 8, fast.yaw_deg, fast.timestamp, stale),
                beam_az_deg=self._dynamic(fast.valid_mask, 9, fast.beam_az_deg, fast.timestamp, stale),
                beam_el_deg=self._dynamic(fast.valid_mask, 10, fast.beam_el_deg, fast.timestamp, stale),
                snr_db=self._dynamic(fast.valid_mask, 11, fast.snr_db, fast.timestamp, stale),
            )
            operation = stamp_snapshot_received(
                operation,
                self._received.get("fast"),
            )
        slow = self._slow
        if slow is not None:
            stale = self._is_stale("slow", now, 3.0)
            slow_tx = self._dynamic(
                slow.valid_mask, 7, slow.tx_enabled, slow.timestamp, stale
            )
            operation = replace(
                operation,
                latitude_deg=self._dynamic(slow.valid_mask, 0, slow.latitude_deg, slow.timestamp, stale),
                longitude_deg=self._dynamic(slow.valid_mask, 1, slow.longitude_deg, slow.timestamp, stale),
                altitude_m=self._dynamic(slow.valid_mask, 2, slow.altitude_m, slow.timestamp, stale),
                rx_frequency_mhz=self._dynamic(
                    slow.valid_mask, 3, slow.rx_frequency_mhz, slow.timestamp, stale
                ),
                tx_frequency_mhz=self._dynamic(
                    slow.valid_mask, 4, slow.tx_frequency_mhz, slow.timestamp, stale
                ),
                rx_polarization=self._dynamic(
                    slow.valid_mask, 5, slow.rx_polarization, slow.timestamp, stale
                ),
                tx_polarization=self._dynamic(
                    slow.valid_mask, 6, slow.tx_polarization, slow.timestamp, stale
                ),
                tx_enabled=(
                    slow_tx
                    if fast is None or not (fast.valid_mask & (1 << 5))
                    else operation.tx_enabled
                ),
            )
            operation = stamp_snapshot_received(
                operation,
                self._received.get("slow"),
            )
        link = self._link_detail
        if link is not None:
            stale = self._is_stale("link_detail", now, 3.0)
            target_source = {1: "desktop", 2: "modem"}.get((link.valid_mask >> 16) & 3)
            target_source_value = ProductValue.unsupported()
            if (self.service_protocol in (9, 10, 11) and (self.product_identity or "").casefold() == "ufd45"
                    and target_source is not None and link.satellite_id > 0):
                target_source_value = self._dynamic(link.valid_mask, 5, target_source, link.timestamp, stale)
            operation = replace(
                operation,
                modem_online=self._dynamic(
                    link.valid_mask, 0, link.modem_online, link.timestamp, stale
                ),
                rx_lo_mhz=self._dynamic(
                    link.valid_mask, 1, link.rx_lo_mhz, link.timestamp, stale
                ),
                tx_lo_mhz=self._dynamic(
                    link.valid_mask, 2, link.tx_lo_mhz, link.timestamp, stale
                ),
                satellite_mode=self._dynamic(
                    link.valid_mask,
                    3,
                    _SATELLITE_MODES.get(link.satellite_mode, SatelliteMode.UNKNOWN),
                    link.timestamp,
                    stale,
                ),
                satellite_longitude_deg=self._dynamic(
                    link.valid_mask,
                    4,
                    link.satellite_longitude_deg,
                    link.timestamp,
                    stale,
                ),
                satellite_id=self._dynamic(
                    link.valid_mask, 5, link.satellite_id, link.timestamp, stale
                ),
                satellite_name=self._dynamic(
                    link.valid_mask, 6, link.satellite_name, link.timestamp, stale
                ),
                satellite_target_source=target_source_value,
            )
            operation = stamp_snapshot_received(
                operation,
                self._received.get("link_detail"),
            )
        rf_lock_status = self._rf_lock_status
        if rf_lock_status is not None:
            stale = self._is_stale("rf_lock_status", now, 1.0)
            operation = replace(
                operation,
                clock_pll_locked=self._dynamic(
                    rf_lock_status.valid_mask,
                    0,
                    bool(rf_lock_status.lock_mask & (1 << 0)),
                    rf_lock_status.timestamp,
                    stale,
                ),
                tx_pll_locked=self._dynamic(
                    rf_lock_status.valid_mask,
                    1,
                    bool(rf_lock_status.lock_mask & (1 << 1)),
                    rf_lock_status.timestamp,
                    stale,
                ),
                rx_pll_locked=self._dynamic(
                    rf_lock_status.valid_mask,
                    2,
                    bool(rf_lock_status.lock_mask & (1 << 2)),
                    rf_lock_status.timestamp,
                    stale,
                ),
            )
            operation = stamp_snapshot_received(
                operation,
                self._received.get("rf_lock_status"),
            )
        if self.is_ufd45_v11:
            operation = replace(
                operation,
                rx_beam_polarization_code=self._beam_polarization_value("rx_beam_polarization", now),
                tx_beam_polarization_code=self._beam_polarization_value("tx_beam_polarization", now),
            )
            capabilities = self._capabilities
            if (capabilities is not None
                    and capabilities.valid_mask & SERVICE_CAPABILITY_MANUAL_GEO
                    and capabilities.feature_flags & SERVICE_FEATURE_MANUAL_GEO):
                pending = {
                    field: ProductValue.pending()
                    for field in ("tx_frequency_mhz", "tx_lo_mhz", "tx_enabled")
                    if getattr(operation, field).value is None
                }
                if rf_lock_status is not None and operation.tx_pll_locked.value is None:
                    pending["tx_pll_locked"] = ProductValue.pending()
                operation = replace(operation, **pending)
        return operation

    def _beam_polarization_value(self, key: str, now: float) -> ProductValue[int]:
        record = self._beam_polarizations.get(key)
        if record is None:
            return ProductValue.unsupported()
        stale = self._is_stale(key, now, PRODUCT_FAST_STATE_STALE_SECONDS)
        received = self._received.get(key)
        if not record.valid:
            return ProductValue.stale(received_monotonic_s=received) if stale else ProductValue.pending()
        value = ProductValue.stale if stale else ProductValue.valid
        return value(record.native_code, record.sent_ms, received_monotonic_s=received)

    def _component_snapshot(
        self, fallback: ProductSnapshot, now: float
    ) -> tuple[ComponentHealth, ComponentHealth, ComponentHealth]:
        record = self._components
        if record is None:
            return fallback.converter, fallback.tx_array, fallback.rx_array
        stale = self._is_stale("components", now, 3.0)
        received = self._received.get("components")
        return tuple(
            stamp_snapshot_received(
                self._one_component(value, record.timestamp, stale),
                received,
            )
            for value in (record.converter, record.tx_array, record.rx_array)
        )

    def _one_component(
        self, value: ServiceComponentValue, timestamp: int, stale: bool
    ) -> ComponentHealth:
        return ComponentHealth(
            online=self._dynamic(value.valid_mask, 0, value.online, timestamp, stale),
            temperature_c=self._dynamic(
                value.valid_mask, 1, value.temperature_c, timestamp, stale
            ),
            voltage_v=self._dynamic(value.valid_mask, 2, value.voltage_v, timestamp, stale),
            version=self._dynamic(
                value.valid_mask, 3, f"0x{value.version:02X}", timestamp, stale
            ),
            fault=ProductValue.unsupported(),
        )

    def _capability_snapshot(self, fallback: RfCapabilities) -> RfCapabilities:
        record = self._capabilities
        if record is None:
            return fallback
        mask = record.valid_mask
        capabilities = RfCapabilities(
            rx_frequency_min_mhz=self._static(mask, 0, record.rx_frequency_min_mhz, record.timestamp),
            rx_frequency_max_mhz=self._static(mask, 1, record.rx_frequency_max_mhz, record.timestamp),
            tx_frequency_min_mhz=self._static(mask, 2, record.tx_frequency_min_mhz, record.timestamp),
            tx_frequency_max_mhz=self._static(mask, 3, record.tx_frequency_max_mhz, record.timestamp),
            polarization_mask=self._static(mask, 4, record.polarization_mask, record.timestamp),
            independent_polarization=self._static(
                mask, 5, bool(record.feature_flags & 0x01), record.timestamp
            ),
            tx_control=self._static(
                mask, 6, bool(record.feature_flags & 0x02), record.timestamp
            ),
            support_full_capture=self._static(
                mask, 7, bool(record.capture_profile_mask & 0x02), record.timestamp
            ),
        )
        return stamp_snapshot_received(
            capabilities,
            self._received.get("capabilities"),
        )

    def _navigation_source_snapshot(
        self, fallback: NavigationSourceInfo
    ) -> NavigationSourceInfo:
        record = self._navigation_source
        if record is None:
            return fallback
        mask = record.valid_mask
        flags = record.capability_flags
        sources = NavigationSourceInfo(
            gnss_source=self._static(
                mask,
                0,
                _NAVIGATION_SOURCES.get(record.gnss_source, NavigationSource.UNKNOWN),
                record.timestamp,
            ),
            imu_source=self._static(
                mask,
                1,
                _NAVIGATION_SOURCES.get(record.imu_source, NavigationSource.UNKNOWN),
                record.timestamp,
            ),
            attitude_source=self._static(
                mask,
                2,
                _NAVIGATION_SOURCES.get(record.attitude_source, NavigationSource.UNKNOWN),
                record.timestamp,
            ),
            external_ins_source=self._static(
                mask,
                3,
                _NAVIGATION_SOURCES.get(
                    record.external_ins_source, NavigationSource.UNKNOWN
                ),
                record.timestamp,
            ),
            external_role_mask=self._static(
                mask, 4, record.external_role_mask, record.timestamp
            ),
            external_ins_supported=self._static(
                mask, 5, bool(flags & (1 << 0)), record.timestamp
            ),
            external_ins_configured=self._static(
                mask, 5, bool(flags & (1 << 1)), record.timestamp
            ),
            external_data_seen=self._static(
                mask, 5, bool(flags & (1 << 2)), record.timestamp
            ),
            external_online=self._static(
                mask, 5, bool(flags & (1 << 3)), record.timestamp
            ),
            imu_mount_rotation=self._static(
                mask, 6, record.imu_mount_rotation, record.timestamp
            ),
        )
        return stamp_snapshot_received(
            sources,
            self._received.get("navigation_source"),
        )

    def _external_ins_snapshot(
        self, fallback: ExternalInsDiagnostics, now: float
    ) -> ExternalInsDiagnostics:
        record = self._external_ins
        if record is None:
            return fallback
        mask = record.valid_mask
        stale = self._is_stale("external_ins", now, 3.0)
        dynamic = self._dynamic
        timestamp = record.timestamp
        diagnostics = ExternalInsDiagnostics(
            source=dynamic(
                mask,
                0,
                _NAVIGATION_SOURCES.get(record.source, NavigationSource.UNKNOWN),
                timestamp,
                stale,
            ),
            role_mask=dynamic(mask, 0, record.role_mask, timestamp, stale),
            online=dynamic(mask, 1, record.online, timestamp, stale),
            state=dynamic(
                mask,
                2,
                _EXTERNAL_INS_STATES.get(record.state, ExternalInsState.UNKNOWN),
                timestamp,
                stale,
            ),
            aligned=dynamic(mask, 2, record.aligned, timestamp, stale),
            raw_ins_status=dynamic(
                mask, 2, record.raw_ins_status, timestamp, stale
            ),
            raw_position_type=dynamic(
                mask, 3, record.raw_position_type, timestamp, stale
            ),
            gnss_position_type=dynamic(
                mask, 3, record.gnss_position_type, timestamp, stale
            ),
            satellite_count=dynamic(mask, 4, record.num_svs, timestamp, stale),
            inspvax_count=dynamic(mask, 5, record.inspvax_count, timestamp, stale),
            rawimuxa_count=dynamic(mask, 5, record.rawimuxa_count, timestamp, stale),
            bestpvt_count=dynamic(mask, 5, record.bestpvt_count, timestamp, stale),
            inspvax_hz=dynamic(mask, 5, record.inspvax_hz, timestamp, stale),
            rawimuxa_hz=dynamic(mask, 5, record.rawimuxa_hz, timestamp, stale),
            bestpvt_hz=dynamic(mask, 5, record.bestpvt_hz, timestamp, stale),
            ascii_crc_errors=dynamic(
                mask, 6, record.ascii_crc_errors, timestamp, stale
            ),
            binary_crc_errors=dynamic(
                mask, 6, record.binary_crc_errors, timestamp, stale
            ),
            binary_format_errors=dynamic(
                mask, 6, record.binary_format_errors, timestamp, stale
            ),
            rx_overflow_bytes=dynamic(
                mask, 6, record.rx_overflow_bytes, timestamp, stale
            ),
            yaw_deg=dynamic(mask, 7, record.yaw_deg, timestamp, stale),
            pitch_deg=dynamic(mask, 7, record.pitch_deg, timestamp, stale),
            roll_deg=dynamic(mask, 7, record.roll_deg, timestamp, stale),
            yaw_std_deg=dynamic(mask, 8, record.yaw_std_deg, timestamp, stale),
            pitch_std_deg=dynamic(
                mask, 8, record.pitch_std_deg, timestamp, stale
            ),
            roll_std_deg=dynamic(mask, 8, record.roll_std_deg, timestamp, stale),
            latitude_std_m=dynamic(
                mask, 9, record.latitude_std_m, timestamp, stale
            ),
            longitude_std_m=dynamic(
                mask, 9, record.longitude_std_m, timestamp, stale
            ),
            height_std_m=dynamic(mask, 9, record.height_std_m, timestamp, stale),
            velocity_north_std_mps=dynamic(
                mask, 10, record.velocity_north_std_mps, timestamp, stale
            ),
            velocity_east_std_mps=dynamic(
                mask, 10, record.velocity_east_std_mps, timestamp, stale
            ),
            velocity_up_std_mps=dynamic(
                mask, 10, record.velocity_up_std_mps, timestamp, stale
            ),
            solution_age_s=dynamic(
                mask, 11, record.solution_age_s, timestamp, stale
            ),
            differential_age_s=dynamic(
                mask, 11, record.differential_age_s, timestamp, stale
            ),
        )
        return stamp_snapshot_received(
            diagnostics,
            self._received.get("external_ins"),
        )

    def _is_stale(self, key: str, now: float, threshold: float) -> bool:
        if not self._enforce_stale:
            return False
        received = self._received.get(key)
        return received is None or now >= received + threshold

    @staticmethod
    def _static(mask: int, bit: int, value, timestamp: int):
        if not (mask & (1 << bit)):
            return ProductValue.unsupported()
        return ProductValue.valid(value, timestamp)

    @staticmethod
    def _dynamic(mask: int, bit: int, value, timestamp: int, stale: bool):
        if not (mask & (1 << bit)):
            return ProductValue.unsupported()
        if stale:
            return ProductValue.stale(value, timestamp)
        return ProductValue.valid(value, timestamp)
