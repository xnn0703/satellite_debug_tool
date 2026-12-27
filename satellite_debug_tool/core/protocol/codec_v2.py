"""
DEBUG 协议 v2 — 帧编解码。

封装函数：
- build_frame(cmd_type, data): 生成完整帧（加帧头、type、cmd、len、CRC、footer）
- build_control_*(...):         H→D 控制帧快捷构造
- decode_*(data):               各 cmd 的 DATA 段解码（不含帧头/CRC/footer）

解码失败时抛出 ``CodecError``。
"""

from __future__ import annotations

import math
import re
import struct
from typing import List, Optional, Tuple

from .crc16 import Crc16
from .frame_v2 import (
    ChannelDefEntry,
    ChannelDefineTable,
    ChannelSample,
    CmdType,
    CommandResponse,
    DEVICE_TYPE,
    DataReport,
    DATA_REPORT_MAX_CHANNELS,
    EVENT_PAYLOAD_MAX,
    EventDefEntry,
    EventDefineTable,
    EventReport,
    FRAME_FOOTER,
    FRAME_HEADER_0,
    FRAME_HEADER_1,
    Heartbeat,
    InsTraceRecord,
    ManualGeoConfig,
    ManualGeoMode,
    MAX_DATA_LENGTH,
    MOUNT_STATUS_VALID_ANGLES,
    MOUNT_STATUS_VALID_CONTRACT,
    MOUNT_STATUS_VALID_EXPECTED_RBV,
    MOUNT_STATUS_VALID_IMU_ROTATION,
    MOUNT_STATUS_VALID_RBV_VERIFIED,
    MOUNT_STATUS_VALID_READBACK_RBV,
    MOUNT_STATUS_VALID_RESTART_REQUIRED,
    MetaInfo,
    MODEM_POWER_CAPABILITY,
    ModemPowerAction,
    ModemPowerPhase,
    ModemPowerResponse,
    MonitorFanMetric,
    MonitorFanStatus,
    MonitorTemperatureId,
    MonitorTemperatureSource,
    PROTOCOL_VERSION,
    RespCode,
    StateDefEntry,
    StateDefineTable,
    StateEnumItem,
    StateReport,
    StateSample,
    SubCmd,
    ParaEntry,
    ParaTableReport,
    ProfileSemanticCapabilityEntry,
    ProfileSemanticChannelEntry,
    ProfileSemanticStateEntry,
    ProfileSemanticsReport,
    GnssSkySatellite,
    GnssSkyReport,
    GnssCnrObservation,
    GnssCnrReport,
    GnssSatRecord,
    GnssSatReport,
    GnssSignalRecord,
    GnssSignalReport,
    ServiceCapabilities,
    ServiceComponentHealth,
    ServiceComponentValue,
    ServiceControlOp,
    ServiceControlResponse,
    ServiceDeviceMonitor,
    ServiceMonitorFan,
    ServiceMonitorTemperature,
    ServiceResultCode,
    ServiceFastState,
    ServiceReceiverSignal,
    ReceiverSignalMetric,
    ReceiverSignalQuality,
    ServiceExternalInsDiagnostics,
    ServiceHardwareIdentity,
    ServiceIdentity,
    ServiceLinkDetail,
    ServiceManualGeoStatus,
    ServiceRfActuation,
    ServiceRxBeamPolarization,
    ServiceTxBeamPolarization,
    ServiceGlobalSweep,
    ServiceWeakScan,
    ServiceBeamPointing,
    BeamWrite,
    ServiceDeviceTime,
    DeviceTimeState,
    ServiceMountStatus,
    ServiceNavigationSourceInfo,
    ServiceRfLockStatus,
    ServiceSlowState,
    OrbitActiveTargetReport,
    OrbitCapabilitiesReport,
    OrbitCatalogEntry,
    OrbitCatalogReport,
    OrbitCurrentReport,
    OrbitCurrentSample,
    OrbitSkyReport,
    OrbitSkySample,
    OrbitOperation,
    OrbitPassPage,
    OrbitPassSummary,
    OrbitPredictionAccepted,
    OrbitPredictionPage,
    OrbitPredictionSample,
    OrbitStatus,
    OrbitStatusReport,
    OrbitUploadMode,
    OrbitUploadProgress,
)


class CodecError(ValueError):
    """v2 解码错误。"""


OTA_DATA_SEQUENCE_MAX = 0xFFFF
_MODEM_POWER_RESPONSE_PREFIX = "MODEM_POWER="
_MODEM_POWER_RESPONSE_PREFIX_BYTES = _MODEM_POWER_RESPONSE_PREFIX.encode("ascii")
_MODEM_POWER_RESPONSE = re.compile(
    _MODEM_POWER_RESPONSE_PREFIX + r"([0-9A-F]{8}),([123]),(LOW|DONE|REJECTED|FAILED),([01?])"
)
_MODEM_POWER_REJECTION_CODES = (
    RespCode.PARAM_ERROR, RespCode.BUSY, RespCode.NOT_SUPPORTED, RespCode.STATE_NOT_ALLOWED,
)


# -----------------------------------------------------------------------------
# Frame encoding (all messages share the same envelope)
# -----------------------------------------------------------------------------

def build_frame(cmd_type: int, data: bytes = b"") -> bytes:
    """
    组装一个完整的 v2 帧。

    Envelope: AA 55 0D <cmd> <len_lo> <len_hi> <data...> <crc_lo> <crc_hi> EE
    """
    if len(data) > MAX_DATA_LENGTH:
        raise CodecError(f"data length {len(data)} exceeds max {MAX_DATA_LENGTH}")

    header = bytes([FRAME_HEADER_0, FRAME_HEADER_1, DEVICE_TYPE, cmd_type & 0xFF])
    length = len(data).to_bytes(2, "little")
    payload = header + length + data
    crc = Crc16.calculate(payload)
    crc_bytes = bytes([crc & 0xFF, (crc >> 8) & 0xFF])
    return payload + crc_bytes + bytes([FRAME_FOOTER])


# -----------------------------------------------------------------------------
# CONTROL (H→D) helpers
# -----------------------------------------------------------------------------

def build_control(sub_cmd: int, payload: bytes = b"") -> bytes:
    """构造 CONTROL(0x03) 帧，data = sub_cmd(1B) + payload。"""
    return build_frame(CmdType.CONTROL, bytes([sub_cmd & 0xFF]) + payload)


def build_debug_enable_v2(enabled: bool) -> bytes:
    return build_control(SubCmd.DEBUG_ENABLE, bytes([1 if enabled else 0]))


def build_request_meta_info() -> bytes:
    return build_control(SubCmd.REQUEST_META_INFO)


def build_request_channel_define() -> bytes:
    return build_control(SubCmd.REQUEST_CHANNEL_DEFINE)


def build_request_state_define() -> bytes:
    return build_control(SubCmd.REQUEST_STATE_DEFINE)


def build_request_event_define() -> bytes:
    return build_control(SubCmd.REQUEST_EVENT_DEFINE)


def build_request_profile_semantics() -> bytes:
    return build_control(SubCmd.REQUEST_PROFILE_SEMANTICS)


def build_modem_power(action: ModemPowerAction, request_id: int) -> bytes:
    """MODEM_POWER: action u8 + 非零请求编号 u32 LE。"""
    if isinstance(action, bool) or not isinstance(action, int) or action not in tuple(ModemPowerAction):
        raise CodecError("MODEM_POWER unknown action")
    if isinstance(request_id, bool) or not isinstance(request_id, int) or not (1 <= request_id <= 0xFFFFFFFF):
        raise CodecError("MODEM_POWER request_id must be a nonzero u32")
    return build_control(SubCmd.MODEM_POWER, struct.pack("<BI", action, request_id))


def build_user_mark(mark_id: int, text: str = "") -> bytes:
    """
    USER_MARK 子命令：u16 mark_id + u8 len + utf8 text (≤255)。
    """
    text_bytes = text.encode("utf-8")
    if len(text_bytes) > 255:
        raise CodecError("USER_MARK text exceeds 255 bytes")
    payload = struct.pack("<HB", mark_id & 0xFFFF, len(text_bytes)) + text_bytes
    return build_control(SubCmd.USER_MARK, payload)


def build_set_sample_rate(hz: int) -> bytes:
    if not (0 <= hz <= 0xFFFF):
        raise CodecError("sample rate out of u16 range")
    return build_control(SubCmd.SET_SAMPLE_RATE, struct.pack("<H", hz))


def build_set_trace_mode(mode: int) -> bytes:
    return build_control(SubCmd.SET_TRACE_MODE, bytes([mode & 0xFF]))


def build_channel_enable_mask(mask: int) -> bytes:
    """
    CHANNEL_ENABLE_MASK：u32 bitmask_lo + u32 bitmask_hi（协议预留 64 通道，当前仅用低 16 位）。
    """
    lo = mask & 0xFFFFFFFF
    hi = (mask >> 32) & 0xFFFFFFFF
    return build_control(SubCmd.CHANNEL_ENABLE_MASK, struct.pack("<II", lo, hi))


def build_reset_stats() -> bytes:
    return build_control(SubCmd.RESET_STATS)


# M9: 参数管理 + OTA 构建函数 ------------------------------------------------

def build_request_para_table() -> bytes:
    return build_control(SubCmd.REQUEST_PARA_TABLE)


def build_para_set(name: str, value: str) -> bytes:
    """PARA_SET: name_len(u8) + name(utf8) + value_len(u8) + value(utf8)。"""
    nb = name.encode("utf-8")
    vb = value.encode("utf-8")
    if len(nb) > 255 or len(vb) > 255:
        raise CodecError("para name/value too long")
    return build_control(SubCmd.PARA_SET, bytes([len(nb)]) + nb + bytes([len(vb)]) + vb)


def build_para_reset() -> bytes:
    return build_control(SubCmd.PARA_RESET)


def build_ota_begin(file_size: int, filename: str) -> bytes:
    """OTA_BEGIN: file_size(u32) + name_len(u8) + filename(utf8)。"""
    fb = filename.encode("utf-8")
    if len(fb) > 255:
        raise CodecError("OTA filename too long")
    return build_control(
        SubCmd.OTA_BEGIN,
        struct.pack("<I", file_size) + bytes([len(fb)]) + fb,
    )


def build_ota_data(seq: int, chunk: bytes) -> bytes:
    """OTA_DATA: seq(u16) + data(1..1021B)；兼容上限独立于通用 DATA 上限。"""
    if isinstance(seq, bool) or not isinstance(seq, int) or not (0 <= seq <= OTA_DATA_SEQUENCE_MAX):
        raise CodecError("OTA sequence must be in u16 range")
    if not chunk or len(chunk) > 1021:
        raise CodecError("OTA chunk must contain 1..1021 bytes")
    return build_control(SubCmd.OTA_DATA, struct.pack("<H", seq) + chunk)


def build_ota_end(crc32: int) -> bytes:
    """OTA_END: crc32(u32)。"""
    return build_control(SubCmd.OTA_END, struct.pack("<I", crc32 & 0xFFFFFFFF))


def build_ota_abort() -> bytes:
    return build_control(SubCmd.OTA_ABORT)


def build_device_reboot() -> bytes:
    return build_control(SubCmd.DEVICE_REBOOT)


# M18: AFD01 product-service controls ----------------------------------------

SERVICE_SCHEMA_VERSION = 1
_SERVICE_CONTROL_HEADER = struct.Struct("<BIB")


def _require_service_schema(schema: int, record_name: str) -> None:
    if schema != SERVICE_SCHEMA_VERSION:
        raise CodecError(
            f"{record_name} unsupported schema {schema}; expected {SERVICE_SCHEMA_VERSION}"
        )


def _build_service_control(request_id: int, operation: int, payload: bytes = b"") -> bytes:
    if not (0 <= request_id <= 0xFFFFFFFF):
        raise CodecError("service request id out of u32 range")
    data = _SERVICE_CONTROL_HEADER.pack(SERVICE_SCHEMA_VERSION, request_id, int(operation) & 0xFF) + payload
    return build_frame(CmdType.SERVICE_CONTROL_REQUEST, data)


def service_control_request_opcode(frame: bytes) -> Optional[int]:
    """Read the opcode from one complete outbound Product control frame."""
    data = frame[6:-3]
    if not _SERVICE_CONTROL_HEADER.size <= len(data) <= MAX_DATA_LENGTH:
        return None
    schema, _, opcode = _SERVICE_CONTROL_HEADER.unpack_from(data)
    if schema == SERVICE_SCHEMA_VERSION and frame == build_frame(CmdType.SERVICE_CONTROL_REQUEST, data):
        return opcode
    return None


def build_service_subscribe(request_id: int, fast_rate_hz: int = 10) -> bytes:
    if not (1 <= fast_rate_hz <= 20):
        raise CodecError("service fast rate must be 1..20 Hz")
    return _build_service_control(
        request_id, ServiceControlOp.SUBSCRIBE, bytes([fast_rate_hz])
    )


def build_service_set_control_mode(request_id: int, mode: int) -> bytes:
    if int(mode) not in (0, 1):
        raise CodecError("service control mode must be 0 (auto) or 1 (manual)")
    return _build_service_control(
        request_id, ServiceControlOp.SET_CONTROL_MODE, bytes([mode & 0xFF])
    )


def build_service_apply_rf(
    request_id: int,
    rx_frequency_mhz: float,
    tx_frequency_mhz: float,
    rx_polarization: int,
    tx_polarization: int,
) -> bytes:
    if not math.isfinite(rx_frequency_mhz) or not math.isfinite(tx_frequency_mhz):
        raise CodecError("service RF frequencies must be finite")
    if int(rx_polarization) not in range(4) or int(tx_polarization) not in range(4):
        raise CodecError("service polarization must be in range 0..3")
    return _build_service_control(
        request_id,
        ServiceControlOp.APPLY_RF,
        struct.pack(
            "<ffBB",
            float(rx_frequency_mhz),
            float(tx_frequency_mhz),
            rx_polarization & 0xFF,
            tx_polarization & 0xFF,
        ),
    )


_MANUAL_GEO_CONFIG = struct.Struct("<fIIIHBBBIHB")


def _validate_manual_geo(config: ManualGeoConfig) -> None:
    """Validate tuning against UFD45's LNB selection and LX-XB-M limits."""

    if not math.isfinite(config.sat_lon_deg) or not -180 <= config.sat_lon_deg <= 180:
        raise CodecError("manual GEO longitude must be within -180..180 degrees")
    if not all(
        isinstance(value, int)
        for value in (
            config.rx_rf_khz, config.rx_lo_mhz, config.rx_polar, config.receiver_mode,
            config.symbol_rate_sps, config.search_khz, config.roll_percent,
            config.tx_rf_khz, config.tx_lo_mhz, config.tx_modem,
        )
    ):
        raise CodecError("manual GEO tuning fields must be integers")
    if config.rx_lo_mhz not in (9750, 10600, 11300) or config.rx_polar not in range(4):
        raise CodecError("manual GEO LO or RX polarization is outside the device capabilities")
    limit = 2200000 if config.receiver_mode == ManualGeoMode.BEACON else 2199999
    if not 950000 <= config.if_khz <= limit:
        raise CodecError("manual GEO intermediate frequency is outside the receiver limits")
    if config.receiver_mode == ManualGeoMode.DVB:
        valid = 100000 <= config.symbol_rate_sps < 500000000 and config.search_khz == config.roll_percent == 0
    elif config.receiver_mode == ManualGeoMode.DETECTOR:
        valid = (
            100000 <= config.symbol_rate_sps <= 40000000
            and 100 <= config.search_khz <= 5000
            and 1 <= config.roll_percent <= 35
            and config.if_khz - config.search_khz >= 950000
            and config.if_khz + config.search_khz < 2200000
        )
    elif config.receiver_mode == ManualGeoMode.BEACON:
        valid = (
            50 <= config.search_khz <= 245
            and config.symbol_rate_sps == config.roll_percent == 0
            and config.if_khz - config.search_khz >= 950000
            and config.if_khz + config.search_khz <= 2200000
        )
    else:
        valid = False
    if not valid:
        raise CodecError("manual GEO tuning parameters are invalid for the selected receiver mode")
    if config.tx_rf_khz == 0:
        if config.tx_lo_mhz != 0 or config.tx_modem != 0:
            raise CodecError("manual GEO omitted TX parameters must be zero")
    elif (
        config.tx_lo_mhz not in (12800, 13050)
        or config.tx_modem not in (0, 1)
        or not 950000 <= config.tx_rf_khz - config.tx_lo_mhz * 1000 < 2200000
    ):
        raise CodecError("manual GEO TX target parameters are outside the converter limits")


def build_service_apply_manual_geo(request_id: int, config: ManualGeoConfig) -> bytes:
    """Build one atomic receive-only target selection for UFD45."""

    if request_id == 0:
        raise CodecError("manual GEO requires a nonzero request ID")
    _validate_manual_geo(config)
    return _build_service_control(
        request_id,
        ServiceControlOp.APPLY_MANUAL_GEO,
        _MANUAL_GEO_CONFIG.pack(
            config.sat_lon_deg,
            config.rx_rf_khz,
            config.rx_lo_mhz,
            config.symbol_rate_sps,
            config.search_khz,
            config.rx_polar,
            config.receiver_mode,
            config.roll_percent,
            config.tx_rf_khz,
            config.tx_lo_mhz,
            config.tx_modem,
        ),
    )


def build_service_set_tx_enable(request_id: int, enabled: bool) -> bytes:
    return _build_service_control(
        request_id, ServiceControlOp.SET_TX_ENABLE, bytes([1 if enabled else 0])
    )


def build_service_set_manual_geo_tx(request_id: int, target_request_id: int, enabled: bool) -> bytes:
    """Build a UFD45 TX command bound to the current manual GEO target."""
    if not 1 <= request_id <= 0xFFFFFFFF or not 1 <= target_request_id <= 0xFFFFFFFF:
        raise CodecError("manual GEO TX requires nonzero u32 request and target IDs")
    return _build_service_control(
        request_id, ServiceControlOp.SET_TX_ENABLE, struct.pack("<IB", target_request_id, int(bool(enabled)))
    )


def build_service_set_manual_beam(request_id: int, role: int, theta_deg: float, phi_deg: float) -> bytes:
    """Encode a native array direction in degrees for RX (0) or TX (1)."""
    if role not in (0, 1) or not (-70.0 <= theta_deg <= 70.0 and -360.0 <= phi_deg <= 360.0):
        raise CodecError("Manual beam role or angle out of range")
    return _build_service_control(
        request_id, ServiceControlOp.SET_MANUAL_BEAM, struct.pack("<Bff", role, theta_deg, phi_deg)
    )


def build_service_set_tx_pa(request_id: int, enabled: bool) -> bytes:
    """独立设置发射阵面 PA。"""
    if type(request_id) is not int or not 1 <= request_id <= 0xFFFFFFFF or type(enabled) is not bool:
        raise CodecError("Invalid TX PA request")
    return _build_service_control(request_id, ServiceControlOp.SET_TX_PA, bytes([int(enabled)]))


def build_service_set_weak_scan(request_id: int, enabled: bool) -> bytes:
    """设置全范围粗扫辅助开关，避免重复报文翻转状态。"""
    if type(request_id) is not int or not 1 <= request_id <= 0xFFFFFFFF or type(enabled) is not bool:
        raise CodecError("Invalid weak scan request")
    return _build_service_control(request_id, ServiceControlOp.SET_WEAK_SCAN, bytes([int(enabled)]))


def build_service_set_array_enabled(request_id: int, role: int, enabled: bool) -> bytes:
    """Encode the on/off request for the RX (0) or TX (1) array."""
    if role not in (0, 1):
        raise CodecError("Array role out of range")
    return _build_service_control(request_id, ServiceControlOp.SET_ARRAY_ENABLED, bytes((role, int(enabled))))


def build_service_set_capture_profile(request_id: int, support_full: bool) -> bytes:
    return _build_service_control(
        request_id,
        ServiceControlOp.SET_CAPTURE_PROFILE,
        bytes([1 if support_full else 0]),
    )


def build_service_set_device_mount(
    request_id: int,
    mount_yaw_deg: float,
    mount_pitch_deg: float,
    mount_roll_deg: float,
) -> bytes:
    """Build one atomic device-to-carrier FRD mount configuration request."""

    values = (float(mount_yaw_deg), float(mount_pitch_deg), float(mount_roll_deg))
    if not all(math.isfinite(value) for value in values):
        raise CodecError("service mount angles must be finite")
    yaw, pitch, roll = values
    if not (-180.0 <= yaw <= 180.0):
        raise CodecError("service mount yaw must be in range -180..180 degrees")
    if not (-90.0 <= pitch <= 90.0):
        raise CodecError("service mount pitch must be in range -90..90 degrees")
    if not (-180.0 <= roll <= 180.0):
        raise CodecError("service mount roll must be in range -180..180 degrees")
    return _build_service_control(
        request_id,
        ServiceControlOp.SET_DEVICE_MOUNT,
        struct.pack("<fff", yaw, pitch, roll),
    )


# XESA01 Orbit/TLE controls --------------------------------------------------

ORBIT_SCHEMA_VERSION = 1
# 保持既有 1024B Orbit DATA 合同：请求头 6B + offset/length 6B + chunk 1012B。
ORBIT_UPLOAD_CHUNK_MAX = 1012
ORBIT_FEATURE_SKY_SNAPSHOT = 1 << 3
ORBIT_FEATURE_CATALOG_SYNC = 1 << 4
ORBIT_CATALOG_SYNC_PAGE_SIZE = 3


def _build_orbit_request(request_id: int, operation: OrbitOperation, payload: bytes = b"") -> bytes:
    if not (1 <= request_id <= 0xFFFFFFFF):
        raise CodecError("orbit request id must be a non-zero u32")
    data = struct.pack("<BBI", ORBIT_SCHEMA_VERSION, int(operation), request_id) + payload
    return build_frame(CmdType.ORBIT_REQUEST, data)


def build_orbit_capabilities(request_id: int) -> bytes:
    return _build_orbit_request(request_id, OrbitOperation.CAPABILITIES)


def build_orbit_scan(request_id: int) -> bytes:
    return _build_orbit_request(request_id, OrbitOperation.SCAN)


def build_orbit_catalog(request_id: int, page: int = 0) -> bytes:
    if not (0 <= page <= 0xFFFF):
        raise CodecError("orbit catalog page out of u16 range")
    return _build_orbit_request(request_id, OrbitOperation.CATALOG, struct.pack("<H", page))


def build_orbit_current(request_id: int, norad_id: int = 0, page: int = 0) -> bytes:
    if not (0 <= norad_id <= 0xFFFFFFFF) or not (0 <= page <= 0xFFFF):
        raise CodecError("orbit current argument out of range")
    return _build_orbit_request(
        request_id, OrbitOperation.CURRENT, struct.pack("<IH", norad_id, page)
    )


def build_orbit_sky_snapshot(
    request_id: int,
    snapshot_id: int = 0,
    page: int = 0,
) -> bytes:
    """Create page zero or request another page from one frozen array-sky snapshot."""
    if not (0 <= snapshot_id <= 0xFFFFFFFF) or not (0 <= page <= 0xFFFF):
        raise CodecError("orbit sky snapshot argument out of range")
    if snapshot_id == 0 and page != 0:
        raise CodecError("a new orbit sky snapshot must start at page zero")
    return _build_orbit_request(
        request_id, OrbitOperation.SKY_SNAPSHOT, struct.pack("<IH", snapshot_id, page)
    )


def build_orbit_predict(
    request_id: int,
    norad_id: int,
    horizon_s: int,
    step_s: int,
    minimum_elevation_deg: float,
) -> bytes:
    if not (0 <= norad_id <= 0xFFFFFFFF):
        raise CodecError("orbit NORAD id out of range")
    if not (0 <= horizon_s <= 0xFFFFFFFF) or not (0 <= step_s <= 0xFFFF):
        raise CodecError("orbit prediction interval out of wire range")
    if not math.isfinite(minimum_elevation_deg):
        raise CodecError("orbit minimum elevation must be finite")
    return _build_orbit_request(
        request_id,
        OrbitOperation.PREDICT_SUBMIT,
        struct.pack("<IIHf", norad_id, horizon_s, step_s, minimum_elevation_deg),
    )


def build_orbit_prediction_page(request_id: int, job_id: int, page: int = 0) -> bytes:
    if not (1 <= job_id <= 0xFFFFFFFF) or not (0 <= page <= 0xFFFF):
        raise CodecError("orbit prediction page argument out of range")
    return _build_orbit_request(
        request_id, OrbitOperation.PREDICT_PAGE, struct.pack("<IH", job_id, page)
    )


def build_orbit_select(request_id: int, norad_id: int) -> bytes:
    if not (0 <= norad_id <= 0xFFFFFFFF):
        raise CodecError("orbit selection NORAD id out of range")
    return _build_orbit_request(request_id, OrbitOperation.SELECT, struct.pack("<I", norad_id))


def build_orbit_catalog_sync(request_id: int, page: int = 0) -> bytes:
    if not 0 <= page <= 0xFFFF:
        raise CodecError("orbit catalog page out of range")
    return _build_orbit_request(request_id, OrbitOperation.CATALOG_SYNC, struct.pack("<H", page))


def build_orbit_active_target(request_id: int) -> bytes:
    return _build_orbit_request(request_id, OrbitOperation.ACTIVE_TARGET)


def build_orbit_delete(request_id: int, generation: int, norad_ids: tuple[int, ...]) -> bytes:
    if (
        not 0 <= generation <= 0xFFFFFFFF
        or not 1 <= len(norad_ids) <= 32
        or len(set(norad_ids)) != len(norad_ids)
        or any(not 1 <= norad <= 339999 for norad in norad_ids)
    ):
        raise CodecError("orbit delete generation or NORAD IDs invalid")
    return _build_orbit_request(
        request_id, OrbitOperation.DELETE,
        struct.pack("<IB", generation, len(norad_ids)) + struct.pack(f"<{len(norad_ids)}I", *norad_ids),
    )


def build_orbit_upload_begin(
    request_id: int, file_size: int, crc32: int, mode: OrbitUploadMode = OrbitUploadMode.REPLACE,
) -> bytes:
    if not (1 <= file_size <= 0xFFFFFFFF) or not (0 <= crc32 <= 0xFFFFFFFF):
        raise CodecError("orbit upload size/crc out of range")
    try:
        mode = OrbitUploadMode(mode)
    except ValueError as exc:
        raise CodecError("orbit upload mode invalid") from exc
    payload = struct.pack("<II", file_size, crc32)
    if mode != OrbitUploadMode.REPLACE:
        payload += bytes([mode])
    return _build_orbit_request(request_id, OrbitOperation.UPLOAD_BEGIN, payload)


def build_orbit_upload_chunk(request_id: int, offset: int, chunk: bytes) -> bytes:
    if not (0 <= offset <= 0xFFFFFFFF):
        raise CodecError("orbit upload offset out of range")
    if not chunk or len(chunk) > ORBIT_UPLOAD_CHUNK_MAX:
        raise CodecError(f"orbit upload chunk must contain 1..{ORBIT_UPLOAD_CHUNK_MAX} bytes")
    payload = struct.pack("<IH", offset, len(chunk)) + bytes(chunk)
    return _build_orbit_request(request_id, OrbitOperation.UPLOAD_CHUNK, payload)


def build_orbit_upload_end(request_id: int) -> bytes:
    return _build_orbit_request(request_id, OrbitOperation.UPLOAD_END)


def build_orbit_upload_abort(request_id: int) -> bytes:
    return _build_orbit_request(request_id, OrbitOperation.UPLOAD_ABORT)


# -----------------------------------------------------------------------------
# Small helpers for variable-length utf8 reads
# -----------------------------------------------------------------------------

def _read_u8_prefixed_utf8(data: bytes, offset: int) -> Tuple[str, int]:
    """读取 `len_u8 + utf8_bytes`，返回 (字符串, 下一个偏移)。"""
    if offset >= len(data):
        raise CodecError(f"unexpected EOF at offset {offset}")
    n = data[offset]
    offset += 1
    if offset + n > len(data):
        raise CodecError(f"utf8 chunk ({n}B) overflows at offset {offset}")
    try:
        text = data[offset:offset + n].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CodecError(f"invalid utf-8 at offset {offset}: {exc}")
    return text, offset + n


# -----------------------------------------------------------------------------
# Decoders — DATA 段解析（已去除帧头/CRC/footer）
# -----------------------------------------------------------------------------

def decode_meta_info(data: bytes) -> MetaInfo:
    """
    META_INFO(0x04):
        protocol_ver u8, fw_ver(len+utf8), hw_type(len+utf8), device_sn(len+utf8).
    """
    if len(data) < 1:
        raise CodecError("META_INFO too short")
    protocol_ver = data[0]
    off = 1
    fw_ver, off = _read_u8_prefixed_utf8(data, off)
    hw_type, off = _read_u8_prefixed_utf8(data, off)
    device_sn, off = _read_u8_prefixed_utf8(data, off)
    # 允许尾部有多余字节（固件 padding 容错）
    return MetaInfo(protocol_ver=protocol_ver, fw_ver=fw_ver, hw_type=hw_type, device_sn=device_sn)


def decode_service_identity(data: bytes) -> ServiceIdentity:
    if len(data) < 10:
        raise CodecError("SERVICE_IDENTITY too short")
    schema, timestamp, valid_mask = struct.unpack_from("<BII", data, 0)
    _require_service_schema(schema, "SERVICE_IDENTITY")
    offset = 9
    model, offset = _read_u8_prefixed_utf8(data, offset)
    serial_number, offset = _read_u8_prefixed_utf8(data, offset)
    main_firmware, offset = _read_u8_prefixed_utf8(data, offset)
    boot_firmware, offset = _read_u8_prefixed_utf8(data, offset)
    if offset + 1 != len(data):
        raise CodecError("SERVICE_IDENTITY invalid length")
    return ServiceIdentity(
        schema,
        timestamp,
        valid_mask,
        model,
        serial_number,
        main_firmware,
        boot_firmware,
        data[offset],
    )


def decode_service_hardware_identity(data: bytes) -> ServiceHardwareIdentity:
    fmt = "<BIIIII6sB"
    if len(data) != struct.calcsize(fmt):
        raise CodecError("SERVICE_HARDWARE_IDENTITY invalid length")
    values = struct.unpack(fmt, data)
    _require_service_schema(values[0], "SERVICE_HARDWARE_IDENTITY")
    return ServiceHardwareIdentity(
        schema=values[0],
        timestamp=values[1],
        valid_mask=values[2],
        uid_words=(values[3], values[4], values[5]),
        mac_address=values[6],
        mac_source=values[7],
    )


def decode_service_navigation_source_info(data: bytes) -> ServiceNavigationSourceInfo:
    fmt = "<BII7B"
    if len(data) != struct.calcsize(fmt):
        raise CodecError("SERVICE_NAV_SOURCE_INFO invalid length")
    values = struct.unpack(fmt, data)
    _require_service_schema(values[0], "SERVICE_NAV_SOURCE_INFO")
    return ServiceNavigationSourceInfo(*values)


def decode_service_external_ins_diagnostics(data: bytes) -> ServiceExternalInsDiagnostics:
    fmt = "<BII9B3I3f4I14f"
    if len(data) != struct.calcsize(fmt):
        raise CodecError("SERVICE_EXTERNAL_INS_DIAGNOSTICS invalid length")
    values = struct.unpack(fmt, data)
    _require_service_schema(values[0], "SERVICE_EXTERNAL_INS_DIAGNOSTICS")
    return ServiceExternalInsDiagnostics(
        schema=values[0],
        timestamp=values[1],
        valid_mask=values[2],
        source=values[3],
        role_mask=values[4],
        online=bool(values[5]),
        state=values[6],
        aligned=bool(values[7]),
        raw_ins_status=values[8],
        raw_position_type=values[9],
        gnss_position_type=values[10],
        num_svs=values[11],
        inspvax_count=values[12],
        rawimuxa_count=values[13],
        bestpvt_count=values[14],
        inspvax_hz=values[15],
        rawimuxa_hz=values[16],
        bestpvt_hz=values[17],
        ascii_crc_errors=values[18],
        binary_crc_errors=values[19],
        binary_format_errors=values[20],
        rx_overflow_bytes=values[21],
        yaw_deg=values[22],
        pitch_deg=values[23],
        roll_deg=values[24],
        yaw_std_deg=values[25],
        pitch_std_deg=values[26],
        roll_std_deg=values[27],
        latitude_std_m=values[28],
        longitude_std_m=values[29],
        height_std_m=values[30],
        velocity_north_std_mps=values[31],
        velocity_east_std_mps=values[32],
        velocity_up_std_mps=values[33],
        solution_age_s=values[34],
        differential_age_s=values[35],
    )


def decode_service_fast_state(data: bytes) -> ServiceFastState:
    fmt = "<BII6B6f"
    if len(data) != struct.calcsize(fmt):
        raise CodecError("SERVICE_FAST_STATE invalid length")
    values = struct.unpack(fmt, data)
    _require_service_schema(values[0], "SERVICE_FAST_STATE")
    return ServiceFastState(
        schema=values[0],
        timestamp=values[1],
        valid_mask=values[2],
        control_mode=values[3],
        tracking_phase=values[4],
        locked=bool(values[5]),
        navigation_state=values[6],
        gnss_fix=values[7],
        tx_enabled=bool(values[8]),
        roll_deg=values[9],
        pitch_deg=values[10],
        yaw_deg=values[11],
        beam_az_deg=values[12],
        beam_el_deg=values[13],
        snr_db=values[14],
    )


def decode_service_receiver_signal(data: bytes) -> ServiceReceiverSignal:
    fmt = "<BIIBBHf"
    if len(data) != struct.calcsize(fmt):
        raise CodecError("SERVICE_RECEIVER_SIGNAL invalid length")
    schema, timestamp, epoch, raw_metric, raw_quality, age_ms, value = struct.unpack(fmt, data)
    _require_service_schema(schema, "SERVICE_RECEIVER_SIGNAL")
    try:
        metric = ReceiverSignalMetric(raw_metric)
        quality = ReceiverSignalQuality(raw_quality)
    except ValueError as exc:
        raise CodecError("SERVICE_RECEIVER_SIGNAL invalid metric or quality") from exc
    if quality == ReceiverSignalQuality.VALID and (
        metric == ReceiverSignalMetric.UNKNOWN or epoch == 0 or age_ms == 0xFFFF or not math.isfinite(value)
    ):
        raise CodecError("SERVICE_RECEIVER_SIGNAL invalid sample")
    return ServiceReceiverSignal(schema, timestamp, epoch, metric, quality, age_ms, value)


def decode_service_rf_actuation(data: bytes) -> ServiceRfActuation:
    """Decode successful array writes and the most recent correlated owner result."""
    if len(data) != 13:
        raise CodecError("SERVICE_RF_ACTUATION invalid length")
    schema, timestamp, valid, enabled, request_id, operation, result_code = struct.unpack("<BIBBIBB", data)
    _require_service_schema(schema, "SERVICE_RF_ACTUATION")
    if valid & ~0x03 or enabled & ~valid:
        raise CodecError("SERVICE_RF_ACTUATION invalid array mask")
    if request_id:
        if operation not in (ServiceControlOp.SET_MANUAL_BEAM, ServiceControlOp.SET_ARRAY_ENABLED):
            raise CodecError("SERVICE_RF_ACTUATION invalid operation")
        if result_code > ServiceResultCode.INTERNAL_ERROR:
            raise CodecError("SERVICE_RF_ACTUATION invalid result")
    elif operation or result_code:
        raise CodecError("SERVICE_RF_ACTUATION result has no request")
    return ServiceRfActuation(timestamp, valid, enabled, request_id, operation, result_code)


def _decode_service_beam_polarization(data: bytes, command: str) -> tuple[int, int, int, bool, int]:
    """校验 UFD45 收发极化报告共用的线格式。"""
    if len(data) != 11:
        raise CodecError(f"{command} invalid length")
    schema, timestamp, sent_ms, valid, native_code = struct.unpack("<BIIBB", data)
    _require_service_schema(schema, command)
    if valid not in (0, 1):
        raise CodecError(f"{command} invalid validity")
    if valid:
        if native_code >= 180 and native_code not in (254, 255):
            raise CodecError(f"{command} invalid native code")
    elif sent_ms or native_code:
        raise CodecError(f"{command} invalid empty sample")
    return schema, timestamp, sent_ms, bool(valid), native_code


def decode_service_rx_beam_polarization(data: bytes) -> ServiceRxBeamPolarization:
    """解码 UFD45 接收阵面实际写出的原生极化码。"""
    return ServiceRxBeamPolarization(*_decode_service_beam_polarization(data, "SERVICE_RX_BEAM_POLARIZATION"))


def decode_service_tx_beam_polarization(data: bytes) -> ServiceTxBeamPolarization:
    """解码 UFD45 发射阵面实际写出的原生极化码。"""
    return ServiceTxBeamPolarization(*_decode_service_beam_polarization(data, "SERVICE_TX_BEAM_POLARIZATION"))


def decode_service_beam_pointing(data: bytes) -> ServiceBeamPointing:
    """0x39 的写出时刻可保持，PA 状态来自有效期内的独立诊断样本。"""
    if len(data) != 43:
        raise CodecError("SERVICE_BEAM_POINTING invalid length")
    schema, timestamp, flags, rs, rt, rp, ts, tt, tp, info, request, done, result = struct.unpack(
        "<BIBIffIffIIIB", data
    )
    _require_service_schema(schema, "SERVICE_BEAM_POINTING")
    disabled = (flags >> 2) & 3
    if flags & 0xC0 or flags & disabled or (flags & 0x30) == 0x20:
        raise CodecError("SERVICE_BEAM_POINTING invalid flags")

    def sample(bit: int, sent: int, theta: float, phi: float) -> Optional[BeamWrite]:
        if flags & bit:
            if -90 <= theta <= 90 and -360 <= phi <= 360:
                return BeamWrite(sent, theta, phi)
            raise CodecError("SERVICE_BEAM_POINTING invalid angle")
        if sent or theta or phi:
            raise CodecError("SERVICE_BEAM_POINTING unexpected sample")
        return None

    pa = bool(flags & 32) if flags & 16 else None
    if (pa is None and info) or (pa is not None and (timestamp - info) % 2**32 > 6500):
        raise CodecError("SERVICE_BEAM_POINTING invalid PA sample")
    if not request and (done or result):
        raise CodecError("SERVICE_BEAM_POINTING missing PA request")
    try:
        code = ServiceResultCode(result)
    except ValueError as exc:
        raise CodecError("SERVICE_BEAM_POINTING invalid PA result") from exc
    return ServiceBeamPointing(schema, timestamp, sample(1, rs, rt, rp), sample(2, ts, tt, tp),
                               disabled, pa, info, request, done, code)


def decode_service_device_time(data: bytes) -> ServiceDeviceTime:
    fmt = "<BIBIh"
    if len(data) != struct.calcsize(fmt):
        raise CodecError("SERVICE_DEVICE_TIME invalid length")
    schema, timestamp, state_code, utc, offset = struct.unpack(fmt, data)
    _require_service_schema(schema, "SERVICE_DEVICE_TIME")
    try:
        state = DeviceTimeState(state_code)
    except ValueError as exc:
        raise CodecError("SERVICE_DEVICE_TIME unknown state") from exc
    if state in (DeviceTimeState.SYNCHRONIZED, DeviceTimeState.HOLDOVER):
        if utc == 0 or not -720 <= offset <= 840:
            raise CodecError("SERVICE_DEVICE_TIME invalid clock")
    elif utc or offset:
        raise CodecError("SERVICE_DEVICE_TIME unexpected clock")
    return ServiceDeviceTime(schema, timestamp, state, utc, offset)


def decode_service_weak_scan(data: bytes) -> ServiceWeakScan:
    """校验最近一次执行结果及当前独立的周期回读。"""
    if len(data) != 17:
        raise CodecError("SERVICE_WEAK_SCAN invalid length")
    schema, timestamp, request_id, result, enabled, floor, default, effective = struct.unpack("<BIIBBHHH", data)
    _require_service_schema(schema, "SERVICE_WEAK_SCAN")
    if (result not in (0, 1, 2) or (request_id == 0) != (result == 0)
            or enabled not in (0, 1) or default == 0 or effective < default
            or (floor and not 50 <= floor <= 10000)
            or (enabled and (floor or effective > 5000))
            or (not enabled and effective != max(default, floor))):
        raise CodecError("SERVICE_WEAK_SCAN invalid state")
    return ServiceWeakScan(schema, timestamp, request_id, result, bool(enabled), floor, default, effective)


def decode_service_global_sweep(data: bytes) -> ServiceGlobalSweep:
    """Decode a device's nominal 360° GLOBAL sweep time."""
    if len(data) != 9:
        raise CodecError("SERVICE_GLOBAL_SWEEP invalid length")
    schema, timestamp, global_sweep_ms = struct.unpack("<BII", data)
    _require_service_schema(schema, "SERVICE_GLOBAL_SWEEP")
    return ServiceGlobalSweep(schema, timestamp, global_sweep_ms)


def decode_service_manual_geo_status(data: bytes) -> ServiceManualGeoStatus:
    """Decode the active UFD45 manual GEO target and receiver evidence."""

    fmt = "<BIIBfIIIHBBBHIHB"
    if len(data) != struct.calcsize(fmt):
        raise CodecError("SERVICE_MANUAL_GEO_STATUS invalid length")
    (
        schema, timestamp, request_id, flags, lon, rf, lo, symbol, search, polar,
        raw_mode, roll, period, tx_rf, tx_lo, tx_modem,
    ) = struct.unpack(fmt, data)
    _require_service_schema(schema, "SERVICE_MANUAL_GEO_STATUS")
    if period != 0 and not 4 <= period <= 60:
        raise CodecError("SERVICE_MANUAL_GEO_STATUS invalid report period")

    config = None
    if request_id > 0:
        try:
            mode = ManualGeoMode(raw_mode)
        except ValueError as exc:
            raise CodecError("SERVICE_MANUAL_GEO_STATUS invalid receiver mode") from exc
        config = ManualGeoConfig(lon, rf, lo, polar, mode, symbol, search, roll, tx_rf, tx_lo, tx_modem)
        _validate_manual_geo(config)
        if flags & 0x10 and not config.has_tx_config:
            raise CodecError("SERVICE_MANUAL_GEO_STATUS TX evidence has no TX target")
    elif any((flags, lon, rf, lo, symbol, search, polar, raw_mode, roll, period, tx_rf, tx_lo, tx_modem)):
        raise CodecError("SERVICE_MANUAL_GEO_STATUS inactive record has target data")

    return ServiceManualGeoStatus(
        schema=schema,
        timestamp=timestamp,
        request_id=request_id,
        config=config,
        report_period_ms=period,
        applied=bool(flags & 0x01),
        beam_sent=bool(flags & 0x02),
        signal_valid=bool(flags & 0x04),
        locked=bool(flags & 0x08),
        tx_applied=bool(flags & 0x10),
        tx_requested=bool(flags & 0x20),
        tx_enabled=bool(flags & 0x40),
        tx_state_valid=bool(flags & 0x80),
    )


def decode_service_slow_state(data: bytes) -> ServiceSlowState:
    fmt = "<BII5f3B"
    if len(data) != struct.calcsize(fmt):
        raise CodecError("SERVICE_SLOW_STATE invalid length")
    values = struct.unpack(fmt, data)
    _require_service_schema(values[0], "SERVICE_SLOW_STATE")
    return ServiceSlowState(
        schema=values[0],
        timestamp=values[1],
        valid_mask=values[2],
        latitude_deg=values[3],
        longitude_deg=values[4],
        altitude_m=values[5],
        rx_frequency_mhz=values[6],
        tx_frequency_mhz=values[7],
        rx_polarization=values[8],
        tx_polarization=values[9],
        tx_enabled=bool(values[10]),
    )


def decode_service_link_detail(data: bytes) -> ServiceLinkDetail:
    fmt = "<BIIBffBfI"
    fixed_size = struct.calcsize(fmt)
    if len(data) < fixed_size + 1:
        raise CodecError("SERVICE_LINK_DETAIL too short")
    values = struct.unpack_from(fmt, data, 0)
    _require_service_schema(values[0], "SERVICE_LINK_DETAIL")
    satellite_name, offset = _read_u8_prefixed_utf8(data, fixed_size)
    if offset != len(data):
        raise CodecError("SERVICE_LINK_DETAIL invalid length")
    return ServiceLinkDetail(
        schema=values[0],
        timestamp=values[1],
        valid_mask=values[2],
        modem_online=bool(values[3]),
        rx_lo_mhz=values[4],
        tx_lo_mhz=values[5],
        satellite_mode=values[6],
        satellite_longitude_deg=values[7],
        satellite_id=values[8],
        satellite_name=satellite_name,
    )


def decode_service_rf_lock_status(data: bytes) -> ServiceRfLockStatus:
    fmt = "<BIIB"
    if len(data) != struct.calcsize(fmt):
        raise CodecError("SERVICE_RF_LOCK_STATUS invalid length")
    schema, timestamp, valid_mask, lock_mask = struct.unpack(fmt, data)
    _require_service_schema(schema, "SERVICE_RF_LOCK_STATUS")
    return ServiceRfLockStatus(schema, timestamp, valid_mask, lock_mask)


def decode_service_component_health(data: bytes) -> ServiceComponentHealth:
    header_fmt = "<BI"
    item_fmt = "<BBffI"
    expected = struct.calcsize(header_fmt) + 3 * struct.calcsize(item_fmt)
    if len(data) != expected:
        raise CodecError("SERVICE_COMPONENT_HEALTH invalid length")
    schema, timestamp = struct.unpack_from(header_fmt, data, 0)
    _require_service_schema(schema, "SERVICE_COMPONENT_HEALTH")
    offset = struct.calcsize(header_fmt)
    components = []
    for _ in range(3):
        valid_mask, online, temperature, voltage, version = struct.unpack_from(
            item_fmt, data, offset
        )
        components.append(
            ServiceComponentValue(
                valid_mask, bool(online), temperature, voltage, version
            )
        )
        offset += struct.calcsize(item_fmt)
    return ServiceComponentHealth(schema, timestamp, *components)


def decode_service_device_monitor(data: bytes) -> ServiceDeviceMonitor:
    name = "SERVICE_DEVICE_MONITOR"
    header = struct.Struct("<BIBB")
    temperature = struct.Struct("<BBBIf")
    fan = struct.Struct("<BBBBII")
    if len(data) < header.size:
        raise CodecError(f"{name} invalid length")
    schema, timestamp, temperature_count, fan_count = header.unpack_from(data)
    _require_service_schema(schema, name)
    if temperature_count > len(MonitorTemperatureId) or fan_count > 2:
        raise CodecError(f"{name} invalid channel count")
    if len(data) != header.size + temperature_count * temperature.size + fan_count * fan.size:
        raise CodecError(f"{name} invalid length")

    offset = header.size
    temperatures = []
    for _ in range(temperature_count):
        raw_channel, raw_source, valid, sample_ms, celsius = temperature.unpack_from(data, offset)
        offset += temperature.size
        try:
            channel = MonitorTemperatureId(raw_channel)
            source = MonitorTemperatureSource(raw_source)
        except ValueError as exc:
            raise CodecError(f"{name} invalid temperature channel or source") from exc
        if channel.legacy != (source is MonitorTemperatureSource.LEGACY):
            raise CodecError(f"{name} invalid legacy temperature channel")
        if valid and (source is not MonitorTemperatureSource.SAMPLED or not math.isfinite(celsius)):
            raise CodecError(f"{name} invalid temperature value")
        _validate_monitor_sample(name, timestamp, valid, sample_ms, celsius)
        temperatures.append(ServiceMonitorTemperature(channel, source, bool(valid), sample_ms, celsius))

    fans = []
    for _ in range(fan_count):
        index, raw_metric, raw_status, valid, sample_ms, value = fan.unpack_from(data, offset)
        offset += fan.size
        try:
            metric = MonitorFanMetric(raw_metric)
            status = MonitorFanStatus(raw_status)
        except ValueError as exc:
            raise CodecError(f"{name} invalid fan metric or status") from exc
        if index not in (1, 2):
            raise CodecError(f"{name} invalid fan channel")
        if metric is MonitorFanMetric.PWM:
            if status not in (
                MonitorFanStatus.PENDING, MonitorFanStatus.READY,
                MonitorFanStatus.DEFAULT_OUTPUT, MonitorFanStatus.OUTPUT_ERROR,
            ) or value > 10_000 or bool(valid) != (status is MonitorFanStatus.READY):
                raise CodecError(f"{name} invalid PWM state")
        elif (
            status in (MonitorFanStatus.DEFAULT_OUTPUT, MonitorFanStatus.OUTPUT_ERROR)
            or (status is MonitorFanStatus.READY and not valid)
            or (valid and status in (MonitorFanStatus.PENDING, MonitorFanStatus.NO_FEEDBACK))
        ):
            raise CodecError(f"{name} invalid FG state")
        _validate_monitor_sample(name, timestamp, valid, sample_ms, value)
        fans.append(ServiceMonitorFan(index, metric, status, bool(valid), sample_ms, value))

    if len({temp.channel for temp in temperatures}) != temperature_count or len({f.index for f in fans}) != fan_count:
        raise CodecError(f"{name} duplicate channel")
    return ServiceDeviceMonitor(schema, timestamp, tuple(temperatures), tuple(fans))


def _validate_monitor_sample(name: str, timestamp: int, valid: int, sample_ms: int, value: float) -> None:
    if valid == 1 and ((timestamp - sample_ms) & 0xFFFFFFFF) < 0x80000000:
        return
    if valid == 0 and sample_ms == 0 and value == 0:
        return
    raise CodecError(f"{name} invalid sample evidence")


def decode_service_capabilities(data: bytes) -> ServiceCapabilities:
    fmt = "<BII4fBBB"
    if len(data) != struct.calcsize(fmt):
        raise CodecError("SERVICE_CAPABILITIES invalid length")
    values = struct.unpack(fmt, data)
    _require_service_schema(values[0], "SERVICE_CAPABILITIES")
    return ServiceCapabilities(*values)


def decode_service_mount_status(data: bytes) -> ServiceMountStatus:
    """Decode the fixed v8 mount-status wire record without deriving RBV locally."""

    fmt = "<BIII9fBBB"
    if len(data) != struct.calcsize(fmt):
        raise CodecError("SERVICE_MOUNT_STATUS invalid length")
    values = struct.unpack(fmt, data)
    _require_service_schema(values[0], "SERVICE_MOUNT_STATUS")
    known_valid_mask = (
        MOUNT_STATUS_VALID_CONTRACT
        | MOUNT_STATUS_VALID_ANGLES
        | MOUNT_STATUS_VALID_EXPECTED_RBV
        | MOUNT_STATUS_VALID_READBACK_RBV
        | MOUNT_STATUS_VALID_IMU_ROTATION
        | MOUNT_STATUS_VALID_RBV_VERIFIED
        | MOUNT_STATUS_VALID_RESTART_REQUIRED
    )
    if values[2] & ~known_valid_mask:
        raise CodecError("SERVICE_MOUNT_STATUS unknown valid-mask bits")
    if not all(math.isfinite(value) for value in values[4:13]):
        raise CodecError("SERVICE_MOUNT_STATUS non-finite angle")
    if values[14] not in (0, 1) or values[15] not in (0, 1):
        raise CodecError("SERVICE_MOUNT_STATUS invalid boolean")
    return ServiceMountStatus(
        schema=values[0],
        timestamp=values[1],
        valid_mask=values[2],
        mount_contract_id=values[3],
        mount_yaw_deg=values[4],
        mount_pitch_deg=values[5],
        mount_roll_deg=values[6],
        expected_rbv_x_deg=values[7],
        expected_rbv_y_deg=values[8],
        expected_rbv_z_deg=values[9],
        readback_rbv_x_deg=values[10],
        readback_rbv_y_deg=values[11],
        readback_rbv_z_deg=values[12],
        imu_mount_rotation=values[13],
        rbv_verified=bool(values[14]),
        restart_required=bool(values[15]),
    )


def decode_service_control_response(data: bytes) -> ServiceControlResponse:
    fmt = "<BIBBIBffBBB"
    if len(data) != struct.calcsize(fmt):
        raise CodecError("SERVICE_CONTROL_RESPONSE invalid length")
    values = struct.unpack(fmt, data)
    _require_service_schema(values[0], "SERVICE_CONTROL_RESPONSE")
    return ServiceControlResponse(
        schema=values[0],
        request_id=values[1],
        operation=values[2],
        result_code=values[3],
        applied_mask=values[4],
        control_mode=values[5],
        rx_frequency_mhz=values[6],
        tx_frequency_mhz=values[7],
        rx_polarization=values[8],
        tx_polarization=values[9],
        tx_enabled=bool(values[10]),
    )


def decode_orbit_report(data: bytes):
    """Decode one versioned XESA01 Orbit/TLE report payload."""
    header_fmt = "<BBBI"
    header_size = struct.calcsize(header_fmt)
    if len(data) < header_size:
        raise CodecError("ORBIT_REPORT too short")
    version, raw_operation, raw_status, request_id = struct.unpack_from(header_fmt, data, 0)
    if version != ORBIT_SCHEMA_VERSION:
        raise CodecError(
            f"ORBIT_REPORT unsupported schema {version}; expected {ORBIT_SCHEMA_VERSION}"
        )
    try:
        operation = OrbitOperation(raw_operation)
        status = OrbitStatus(raw_status)
    except ValueError as exc:
        raise CodecError(f"ORBIT_REPORT invalid enum: {exc}") from exc
    header = (version, operation, status, request_id)
    if status != OrbitStatus.OK:
        if len(data) != header_size:
            raise CodecError("failed ORBIT_REPORT must not contain an operation payload")
        return OrbitStatusReport(*header)

    offset = header_size
    if operation in (
        OrbitOperation.SCAN,
        OrbitOperation.SELECT,
        OrbitOperation.UPLOAD_END,
        OrbitOperation.UPLOAD_ABORT,
        OrbitOperation.DELETE,
    ):
        if len(data) != offset:
            raise CodecError("ORBIT_REPORT unexpected acknowledgement payload")
        return OrbitStatusReport(*header)

    if operation == OrbitOperation.CAPABILITIES:
        fmt = "<IHIIHHf"
        if len(data) != offset + struct.calcsize(fmt):
            raise CodecError("ORBIT_CAPABILITIES invalid length")
        return OrbitCapabilitiesReport(*header, *struct.unpack_from(fmt, data, offset))

    if operation == OrbitOperation.ACTIVE_TARGET:
        fmt = "<IIQQBBfff"
        if len(data) != offset + struct.calcsize(fmt):
            raise CodecError("ORBIT_ACTIVE_TARGET invalid length")
        return OrbitActiveTargetReport(*header, *struct.unpack_from(fmt, data, offset))

    if operation in (OrbitOperation.CATALOG, OrbitOperation.CATALOG_SYNC):
        fixed_fmt = "<IHHBBBBIII"
        fixed_size = struct.calcsize(fixed_fmt)
        if len(data) < offset + fixed_size:
            raise CodecError("ORBIT_CATALOG too short")
        (
            generation,
            total_entries,
            page,
            count,
            scan_pending,
            scan_running,
            last_scan_success,
            invalid_records,
            duplicate_records,
            capacity_rejections,
        ) = struct.unpack_from(fixed_fmt, data, offset)
        offset += fixed_size
        entries = []
        if operation == OrbitOperation.CATALOG_SYNC:
            first = page * ORBIT_CATALOG_SYNC_PAGE_SIZE
            expected_count = min(ORBIT_CATALOG_SYNC_PAGE_SIZE, max(0, total_entries - first))
            if count != expected_count or (page > 0 and count == 0):
                raise CodecError("ORBIT_CATALOG_SYNC invalid page size")
            for _ in range(count):
                entry_size = struct.calcsize("<IQB")
                if offset + entry_size > len(data):
                    raise CodecError("ORBIT_CATALOG_SYNC entry header overflow")
                norad_id, epoch_us, name_len = struct.unpack_from("<IQB", data, offset)
                offset += entry_size
                end = offset + name_len
                if not 1 <= norad_id <= 339999 or epoch_us == 0 or not 1 <= name_len <= 48 or end + 138 > len(data):
                    raise CodecError("ORBIT_CATALOG_SYNC invalid entry")
                try:
                    name = data[offset:end].decode("ascii")
                    line1 = data[end:end + 69].decode("ascii")
                    line2 = data[end + 69:end + 138].decode("ascii")
                except UnicodeDecodeError as exc:
                    raise CodecError("ORBIT_CATALOG_SYNC entry must be ASCII") from exc
                if not line1.startswith("1 ") or not line2.startswith("2 "):
                    raise CodecError("ORBIT_CATALOG_SYNC invalid TLE lines")
                entries.append(OrbitCatalogEntry(norad_id, epoch_us // 1000000, name, "", epoch_us, line1, line2))
                offset = end + 138
        for _ in range(count if operation == OrbitOperation.CATALOG else 0):
            if offset + 10 > len(data):
                raise CodecError("ORBIT_CATALOG entry header overflow")
            norad_id, epoch_unix_s, name_len, source_len = struct.unpack_from("<IIBB", data, offset)
            offset += 10
            if offset + name_len + source_len > len(data):
                raise CodecError("ORBIT_CATALOG entry text overflow")
            try:
                name = data[offset:offset + name_len].decode("utf-8")
                offset += name_len
                source = data[offset:offset + source_len].decode("utf-8")
                offset += source_len
            except UnicodeDecodeError as exc:
                raise CodecError(f"ORBIT_CATALOG invalid utf-8: {exc}") from exc
            entries.append(OrbitCatalogEntry(norad_id, epoch_unix_s, name, source))
        if offset != len(data):
            raise CodecError("ORBIT_CATALOG trailing bytes")
        return OrbitCatalogReport(
            *header,
            generation,
            total_entries,
            page,
            bool(scan_pending),
            bool(scan_running),
            bool(last_scan_success),
            invalid_records,
            duplicate_records,
            capacity_rejections,
            tuple(entries),
        )

    if operation == OrbitOperation.CURRENT:
        fixed_fmt = "<IHHB"
        if len(data) < offset + struct.calcsize(fixed_fmt):
            raise CodecError("ORBIT_CURRENT too short")
        generation, total_entries, page, count = struct.unpack_from(fixed_fmt, data, offset)
        offset += struct.calcsize(fixed_fmt)
        sample_fmt = "<IQ7fB"
        sample_size = struct.calcsize(sample_fmt)
        if len(data) != offset + count * sample_size:
            raise CodecError("ORBIT_CURRENT invalid sample length")
        samples = []
        for _ in range(count):
            values = struct.unpack_from(sample_fmt, data, offset)
            offset += sample_size
            flags = values[9]
            origin = {4: "desktop", 8: "modem"}.get(flags & 0x0C)
            samples.append(OrbitCurrentSample(*values[:9], bool(flags & 1), bool(flags & 2), origin))
        return OrbitCurrentReport(*header, generation, total_entries, page, tuple(samples))

    if operation == OrbitOperation.SKY_SNAPSHOT:
        fixed_fmt = "<IIQHHB6fbBIB"
        fixed_size = struct.calcsize(fixed_fmt)
        if len(data) < offset + fixed_size:
            raise CodecError("ORBIT_SKY_SNAPSHOT too short")
        values = struct.unpack_from(fixed_fmt, data, offset)
        offset += fixed_size
        (
            snapshot_id,
            generation,
            utc_unix_ms,
            total_entries,
            page,
            count,
            hard_offaxis_limit_deg,
            recommended_offaxis_limit_deg,
            mount_yaw_deg,
            mount_pitch_deg,
            mount_roll_deg,
            azimuth_zero_offset_deg,
            azimuth_direction,
            second_angle_type,
            active_target_id,
            profile_flags,
        ) = values
        if snapshot_id == 0 or azimuth_direction not in (-1, 1) or second_angle_type not in (0, 1):
            raise CodecError("ORBIT_SKY_SNAPSHOT invalid profile metadata")
        if profile_flags & ~1:
            raise CodecError("ORBIT_SKY_SNAPSHOT unknown profile flags")
        numeric = values[6:12]
        if not all(math.isfinite(value) for value in numeric):
            raise CodecError("ORBIT_SKY_SNAPSHOT non-finite profile metadata")
        if not (0.0 < recommended_offaxis_limit_deg <= hard_offaxis_limit_deg <= 90.0):
            raise CodecError("ORBIT_SKY_SNAPSHOT invalid off-axis envelope")
        expected_count = min(16, total_entries - page * 16) if page * 16 < total_entries else 0
        if not (1 <= total_entries <= 128) or count != expected_count:
            raise CodecError("ORBIT_SKY_SNAPSHOT invalid page bounds")
        sample_fmt = "<I9fB"
        sample_size = struct.calcsize(sample_fmt)
        if len(data) != offset + count * sample_size:
            raise CodecError("ORBIT_SKY_SNAPSHOT invalid sample length")
        samples = []
        for _ in range(count):
            item = struct.unpack_from(sample_fmt, data, offset)
            offset += sample_size
            if not all(math.isfinite(value) for value in item[1:10]):
                raise CodecError("ORBIT_SKY_SNAPSHOT non-finite sample")
            flags = item[10]
            if (
                item[0] == 0
                or not -90.0 <= item[1] <= 90.0
                or not -180.0 <= item[2] <= 180.0
                or not 0.0 <= item[4] < 360.0
                or not -90.0 <= item[5] <= 90.0
                or item[6] < 0.0
                or not 0.0 <= item[7] < 360.0
                or not 0.0 <= item[8] <= 180.0
                or item[9] < 0.0
                or flags & ~0x1F
                or (flags & 8 and (not flags & 4 or item[8] > hard_offaxis_limit_deg + 1.0e-3))
            ):
                raise CodecError("ORBIT_SKY_SNAPSHOT invalid sample bounds")
            samples.append(
                OrbitSkySample(
                    *item[:10],
                    bool(flags & 1),
                    bool(flags & 2),
                    bool(flags & 4),
                    bool(flags & 8),
                    bool(flags & 16),
                )
            )
        return OrbitSkyReport(
            *header,
            snapshot_id,
            generation,
            utc_unix_ms,
            total_entries,
            page,
            hard_offaxis_limit_deg,
            recommended_offaxis_limit_deg,
            mount_yaw_deg,
            mount_pitch_deg,
            mount_roll_deg,
            azimuth_zero_offset_deg,
            azimuth_direction,
            second_angle_type,
            active_target_id,
            bool(profile_flags & 1),
            tuple(samples),
        )

    if operation == OrbitOperation.PREDICT_SUBMIT:
        fmt = "<IIIQIH4fB"
        if len(data) != offset + struct.calcsize(fmt):
            raise CodecError("ORBIT_PREDICT_SUBMIT invalid length")
        return OrbitPredictionAccepted(*header, *struct.unpack_from(fmt, data, offset))

    if operation == OrbitOperation.PREDICT_PAGE:
        fixed_fmt = "<BIHIHB"
        if len(data) < offset + struct.calcsize(fixed_fmt):
            raise CodecError("ORBIT_PREDICT_PAGE too short")
        mode, job_id, page, generation, total, count = struct.unpack_from(fixed_fmt, data, offset)
        offset += struct.calcsize(fixed_fmt)
        if mode == 0:
            item_fmt = "<Q7fB"
            item_size = struct.calcsize(item_fmt)
            if len(data) != offset + count * item_size:
                raise CodecError("ORBIT_PREDICT_PAGE invalid sample length")
            samples = []
            for _ in range(count):
                values = struct.unpack_from(item_fmt, data, offset)
                offset += item_size
                flags = values[8]
                samples.append(OrbitPredictionSample(*values[:8], bool(flags & 1), bool(flags & 2)))
            return OrbitPredictionPage(
                *header, job_id, page, generation, total, tuple(samples)
            )
        if mode == 1:
            item_fmt = "<IQQQfB"
            item_size = struct.calcsize(item_fmt)
            if len(data) != offset + count * item_size:
                raise CodecError("ORBIT_PREDICT_PAGE invalid pass length")
            passes = []
            for _ in range(count):
                values = struct.unpack_from(item_fmt, data, offset)
                offset += item_size
                flags = values[5]
                passes.append(
                    OrbitPassSummary(
                        *values[:5],
                        bool(flags & 1),
                        bool(flags & 2),
                        bool(flags & 4),
                        bool(flags & 8),
                    )
                )
            return OrbitPassPage(*header, job_id, page, generation, total, tuple(passes))
        raise CodecError(f"ORBIT_PREDICT_PAGE invalid mode {mode}")

    if operation in (OrbitOperation.UPLOAD_BEGIN, OrbitOperation.UPLOAD_CHUNK):
        if len(data) != offset + 4:
            raise CodecError("ORBIT_UPLOAD_PROGRESS invalid length")
        return OrbitUploadProgress(*header, struct.unpack_from("<I", data, offset)[0])

    raise CodecError(f"ORBIT_REPORT unsupported operation {operation}")


def decode_channel_define(data: bytes) -> ChannelDefineTable:
    """
    CHANNEL_DEFINE(0x05):
        table_ver u8, count u8,
        entry[N]: channel_id u8, data_type u8, group_id u8, flags u8,
                  name(len+utf8), unit(len+utf8), display_min f32, display_max f32.
    """
    if len(data) < 2:
        raise CodecError("CHANNEL_DEFINE too short")
    table_ver = data[0]
    count = data[1]
    off = 2
    entries: List[ChannelDefEntry] = []
    for _ in range(count):
        if off + 4 > len(data):
            raise CodecError("CHANNEL_DEFINE entry header overflow")
        channel_id, data_type, group_id, flags = data[off:off + 4]
        off += 4
        name, off = _read_u8_prefixed_utf8(data, off)
        unit, off = _read_u8_prefixed_utf8(data, off)
        if off + 8 > len(data):
            raise CodecError("CHANNEL_DEFINE display range overflow")
        display_min, display_max = struct.unpack_from("<ff", data, off)
        off += 8
        entries.append(ChannelDefEntry(
            channel_id=channel_id, data_type=data_type, group_id=group_id,
            flags=flags, name=name, unit=unit,
            display_min=display_min, display_max=display_max,
        ))
    return ChannelDefineTable(table_ver=table_ver, channels=entries)


def decode_state_define(data: bytes) -> StateDefineTable:
    """
    STATE_DEFINE(0x06):
        table_ver u8, state_count u8,
        entry[N]: state_id u8, state_type u8, flags u8, name(len+utf8),
                  enum_count u8,
                  [if ENUM] enum[M]: value u8, level u8, name(len+utf8).
    """
    if len(data) < 2:
        raise CodecError("STATE_DEFINE too short")
    table_ver = data[0]
    count = data[1]
    off = 2
    states: List[StateDefEntry] = []
    for _ in range(count):
        if off + 3 > len(data):
            raise CodecError("STATE_DEFINE entry header overflow")
        state_id, state_type, flags = data[off:off + 3]
        off += 3
        name, off = _read_u8_prefixed_utf8(data, off)
        if off >= len(data):
            raise CodecError("STATE_DEFINE enum_count missing")
        enum_count = data[off]
        off += 1
        enums: List[StateEnumItem] = []
        for _e in range(enum_count):
            if off + 2 > len(data):
                raise CodecError("STATE_DEFINE enum item header overflow")
            value, level = data[off:off + 2]
            off += 2
            enum_name, off = _read_u8_prefixed_utf8(data, off)
            enums.append(StateEnumItem(value=value, level=level, name=enum_name))
        states.append(StateDefEntry(
            state_id=state_id, state_type=state_type, flags=flags,
            name=name, enums=enums,
        ))
    return StateDefineTable(table_ver=table_ver, states=states)


def decode_event_define(data: bytes) -> EventDefineTable:
    """
    EVENT_DEFINE(0x07):
        table_ver u8, event_count u8,
        entry[N]: event_id u16, level u8, name(len+utf8).
    """
    if len(data) < 2:
        raise CodecError("EVENT_DEFINE too short")
    table_ver = data[0]
    count = data[1]
    off = 2
    events: List[EventDefEntry] = []
    for _ in range(count):
        if off + 3 > len(data):
            raise CodecError("EVENT_DEFINE entry header overflow")
        event_id = int.from_bytes(data[off:off + 2], "little")
        level = data[off + 2]
        off += 3
        name, off = _read_u8_prefixed_utf8(data, off)
        events.append(EventDefEntry(event_id=event_id, level=level, name=name))
    return EventDefineTable(table_ver=table_ver, events=events)


def decode_data_report(data: bytes) -> DataReport:
    """
    DATA_REPORT(0x01):
        timestamp u32, channel_count u8, entry[N]: channel_id u8, value f32.
    """
    if len(data) < 5:
        raise CodecError("DATA_REPORT too short")
    timestamp = int.from_bytes(data[0:4], "little")
    count = data[4]
    if count > DATA_REPORT_MAX_CHANNELS:
        raise CodecError(f"DATA_REPORT channel_count {count} exceeds max {DATA_REPORT_MAX_CHANNELS}")
    expected = 5 + count * 5
    if len(data) < expected:
        raise CodecError(f"DATA_REPORT expects {expected}B got {len(data)}B")
    samples: List[ChannelSample] = []
    off = 5
    for _ in range(count):
        channel_id = data[off]
        value = struct.unpack_from("<f", data, off + 1)[0]
        samples.append(ChannelSample(channel_id=channel_id, value=value))
        off += 5
    return DataReport(timestamp=timestamp, samples=samples)


def decode_state_report(data: bytes) -> StateReport:
    """
    STATE_REPORT(0x08):
        timestamp u32, state_count u8, entry[N]: state_id u8, value u8.
    """
    if len(data) < 5:
        raise CodecError("STATE_REPORT too short")
    timestamp = int.from_bytes(data[0:4], "little")
    count = data[4]
    expected = 5 + count * 2
    if len(data) < expected:
        raise CodecError(f"STATE_REPORT expects {expected}B got {len(data)}B")
    states: List[StateSample] = []
    off = 5
    for _ in range(count):
        states.append(StateSample(state_id=data[off], value=data[off + 1]))
        off += 2
    return StateReport(timestamp=timestamp, states=states)


def decode_event_report(data: bytes) -> EventReport:
    """
    EVENT_REPORT(0x09):
        timestamp u32, event_id u16, payload_len u8, payload bytes.
    """
    if len(data) < 7:
        raise CodecError("EVENT_REPORT too short")
    timestamp = int.from_bytes(data[0:4], "little")
    event_id = int.from_bytes(data[4:6], "little")
    payload_len = data[6]
    if payload_len > EVENT_PAYLOAD_MAX:
        raise CodecError(f"EVENT_REPORT payload_len {payload_len} exceeds max {EVENT_PAYLOAD_MAX}")
    if len(data) < 7 + payload_len:
        raise CodecError(f"EVENT_REPORT expects {7 + payload_len}B got {len(data)}B")
    payload = bytes(data[7:7 + payload_len])
    return EventReport(timestamp=timestamp, event_id=event_id, payload=payload)


def decode_heartbeat(data: bytes) -> Heartbeat:
    """
    HEARTBEAT(0x0A):
        uptime_ms u32, cpu_load u8, free_heap u32, rx_frame_rate u16,
        tx_frame_rate u16, reserved u32.
    """
    expected = 4 + 1 + 4 + 2 + 2 + 4  # 17 bytes
    if len(data) < expected:
        raise CodecError(f"HEARTBEAT expects {expected}B got {len(data)}B")
    uptime, cpu, heap, rx_rate, tx_rate, reserved = struct.unpack("<IBIHHI", data[:expected])
    return Heartbeat(
        uptime_ms=uptime, cpu_load=cpu, free_heap=heap,
        rx_frame_rate=rx_rate, tx_frame_rate=tx_rate, reserved=reserved,
    )


def decode_command_response(data: bytes) -> CommandResponse:
    """COMMAND_RESPONSE(0x02): code u8, msg utf8（剩余所有字节）。"""
    if len(data) < 1:
        raise CodecError("COMMAND_RESPONSE too short")
    code = data[0]
    raw = bytes(data[1:])
    # 既有响应允许 C 字符串终止符；MODEM_POWER 的固定载荷按原样校验。
    if not raw.startswith(_MODEM_POWER_RESPONSE_PREFIX_BYTES):
        raw = raw.rstrip(b"\x00")
    try:
        msg = raw.decode("utf-8")
    except UnicodeDecodeError:
        msg = raw.decode("utf-8", errors="replace")
    return CommandResponse(code=code, msg=msg)


def parse_modem_power_response(response: CommandResponse) -> Optional[ModemPowerResponse]:
    """确认固定格式、动作、阶段、响应码和 GPIO 的组合。"""
    fields = _MODEM_POWER_RESPONSE.fullmatch(response.msg)
    if fields is None or isinstance(response.code, bool) or not isinstance(response.code, int):
        return None
    request_text, action_text, phase_text, gpio_text = fields.groups()
    request_id = int(request_text, 16)
    if request_id == 0:
        return None
    try:
        code = RespCode(response.code)
    except ValueError:
        return None
    action = ModemPowerAction(int(action_text))
    phase = ModemPowerPhase(phase_text)
    gpio = None if gpio_text == "?" else int(gpio_text)
    target_gpio = 0 if action is ModemPowerAction.POWER_OFF else 1

    if phase is ModemPowerPhase.LOW:
        valid = code is RespCode.SUCCESS and action is ModemPowerAction.RESET and gpio == 0
    elif phase is ModemPowerPhase.DONE:
        valid = code is RespCode.SUCCESS and gpio == target_gpio
    elif phase is ModemPowerPhase.REJECTED:
        valid = code in _MODEM_POWER_REJECTION_CODES and gpio is None
    else:
        mismatch = action is ModemPowerAction.RESET or gpio != target_gpio
        valid = code is RespCode.INTERNAL_ERROR and mismatch

    return ModemPowerResponse(request_id, action, phase, gpio, code) if valid else None


def decode_gnss_sky_report(data: bytes) -> GnssSkyReport:
    """解码 0x0D GSV 完整快照。"""
    if len(data) < 10:
        raise CodecError("GNSS_SKY_REPORT too short")
    version = data[0]
    if version != 1:
        raise CodecError(f"GNSS_SKY_REPORT unsupported version {version}")
    timestamp = int.from_bytes(data[1:5], "little")
    try:
        talker = data[5:7].decode("ascii")
    except UnicodeDecodeError as exc:
        raise CodecError("GNSS_SKY_REPORT invalid talker") from exc
    total_visible = data[7]
    count = data[8]
    flags = data[9]
    if count > 36:
        raise CodecError(f"GNSS_SKY_REPORT satellite_count {count} exceeds 36")
    expected = 10 + count * 7
    if len(data) != expected:
        raise CodecError(f"GNSS_SKY_REPORT expects {expected}B got {len(data)}B")
    satellites: List[GnssSkySatellite] = []
    off = 10
    for _ in range(count):
        prn, elevation, azimuth, snr, valid_flags = struct.unpack_from("<HbHBB", data, off)
        satellites.append(GnssSkySatellite(
            prn=prn,
            elevation_deg=elevation,
            azimuth_deg=azimuth,
            snr=snr,
            valid_flags=valid_flags,
        ))
        off += 7
    return GnssSkyReport(
        version=version,
        timestamp=timestamp,
        talker=talker,
        total_visible=total_visible,
        flags=flags,
        satellites=satellites,
    )


def decode_gnss_cnr_report(data: bytes) -> GnssCnrReport:
    """解码 0x0E RANGECMPB C/N₀ 分片。"""
    if len(data) < 13:
        raise CodecError("GNSS_CNR_REPORT too short")
    version, timestamp, report_id, chunk_index, chunk_count, total, count, flags = struct.unpack_from(
        "<BIHBBHBB", data, 0,
    )
    if version != 1:
        raise CodecError(f"GNSS_CNR_REPORT unsupported version {version}")
    if chunk_count == 0 or chunk_count > 2 or chunk_index >= chunk_count:
        raise CodecError("GNSS_CNR_REPORT invalid chunk metadata")
    if total > 256 or count > 128:
        raise CodecError("GNSS_CNR_REPORT observation limit exceeded")
    expected = 13 + count * 7
    if len(data) != expected:
        raise CodecError(f"GNSS_CNR_REPORT expects {expected}B got {len(data)}B")
    observations: List[GnssCnrObservation] = []
    off = 13
    for _ in range(count):
        system, prn, signal_type, cn0, tracking, lock_flags, glo_channel = struct.unpack_from(
            "<BBBBBBB", data, off,
        )
        observations.append(GnssCnrObservation(
            system=system,
            prn=prn,
            signal_type=signal_type,
            cn0_dbhz=cn0,
            tracking_state=tracking,
            lock_flags=lock_flags,
            glo_freq_channel=glo_channel,
        ))
        off += 7
    return GnssCnrReport(
        version=version,
        timestamp=timestamp,
        report_id=report_id,
        chunk_index=chunk_index,
        chunk_count=chunk_count,
        total_observations=total,
        flags=flags,
        observations=observations,
    )


def _decode_gnss_fragment_header(data: bytes, name: str) -> Tuple[int, int, int, int, int, int, int, int, int]:
    """解码 0x0F/0x10 共用的 14 字节分片头。"""
    if len(data) < 14:
        raise CodecError(f"{name} too short")
    version, source, timestamp, report_id, chunk_index, chunk_count, total, count, flags = struct.unpack_from(
        "<BBIHBBHBB", data, 0,
    )
    if version != 1:
        raise CodecError(f"{name} unsupported version {version}")
    if source > 4:
        raise CodecError(f"{name} unsupported source {source}")
    if total > 92:
        raise CodecError(f"{name} record limit exceeded")

    # 固件固定按 64 条切片：0..64 条只能是一片，65..92 条必须是两片；
    # 除最后一片外均恰好 64 条。只检查“上限”会让缺片、空尾片或重叠片
    # 进入 Store，无法再可靠判定报告边界。
    expected_chunk_count = max(1, (total + 63) // 64)
    if chunk_count != expected_chunk_count or chunk_index >= chunk_count:
        raise CodecError(f"{name} non-canonical chunk metadata")
    expected_count = min(64, total - chunk_index * 64)
    if count != expected_count:
        raise CodecError(
            f"{name} non-canonical record_count {count}, expected {expected_count}"
        )
    return version, source, timestamp, report_id, chunk_index, chunk_count, total, count, flags


def decode_gnss_sat_report(data: bytes) -> GnssSatReport:
    """解码 0x0F MG902 NAV-SAT 分片。"""
    header = _decode_gnss_fragment_header(data, "GNSS_SAT_REPORT")
    version, source, timestamp, report_id, chunk_index, chunk_count, total, count, flags = header
    expected = 14 + count * 10
    if len(data) != expected:
        raise CodecError(f"GNSS_SAT_REPORT expects {expected}B got {len(data)}B")
    records: List[GnssSatRecord] = []
    offset = 14
    for _ in range(count):
        system, sv_id, cn0, elevation, azimuth, raw_flags = struct.unpack_from("<BBBbHI", data, offset)
        records.append(GnssSatRecord(system, sv_id, cn0, elevation, azimuth, raw_flags))
        offset += 10
    return GnssSatReport(
        version, source, timestamp, report_id, chunk_index, chunk_count, total, flags, records,
    )


def decode_gnss_signal_report(data: bytes) -> GnssSignalReport:
    """解码 0x10 MG902 NAV-SIG 分片。"""
    header = _decode_gnss_fragment_header(data, "GNSS_SIGNAL_REPORT")
    version, source, timestamp, report_id, chunk_index, chunk_count, total, count, flags = header
    expected = 14 + count * 12
    if len(data) != expected:
        raise CodecError(f"GNSS_SIGNAL_REPORT expects {expected}B got {len(data)}B")
    records: List[GnssSignalRecord] = []
    offset = 14
    for _ in range(count):
        values = struct.unpack_from("<BBBbBBBBhH", data, offset)
        records.append(GnssSignalRecord(*values))
        offset += 12
    return GnssSignalReport(
        version, source, timestamp, report_id, chunk_index, chunk_count, total, flags, records,
    )


def decode_para_table_report(data: bytes) -> ParaTableReport:
    """PARA_TABLE_REPORT(0x0B): table_ver(u8) + count(u8) + N * 参数条目。"""
    if len(data) < 2:
        raise CodecError("PARA_TABLE_REPORT too short")
    table_ver = data[0]
    count = data[1]
    off = 2
    params: List[ParaEntry] = []
    for _ in range(count):
        name, off = _read_u8_prefixed_utf8(data, off)
        if off + 2 > len(data):
            raise CodecError("PARA_TABLE_REPORT entry truncated")
        para_type = data[off]
        flags = data[off + 1]
        off += 2
        value, off = _read_u8_prefixed_utf8(data, off)
        params.append(ParaEntry(name=name, para_type=para_type, flags=flags, value=value))
    return ParaTableReport(table_ver=table_ver, params=params)


def decode_profile_semantics(data: bytes) -> ProfileSemanticsReport:
    """PROFILE_SEMANTICS(0x0C): semantic roles/capabilities extension."""
    if len(data) < 2:
        raise CodecError("PROFILE_SEMANTICS too short")
    table_ver = data[0]
    channel_count = data[1]
    off = 2
    channels: List[ProfileSemanticChannelEntry] = []
    for _ in range(channel_count):
        if off + 2 > len(data):
            raise CodecError("PROFILE_SEMANTICS channel header overflow")
        channel_id = data[off]
        role_count = data[off + 1]
        off += 2
        roles: List[str] = []
        for _r in range(role_count):
            role, off = _read_u8_prefixed_utf8(data, off)
            roles.append(role)
        channels.append(ProfileSemanticChannelEntry(channel_id=channel_id, roles=roles))

    if off >= len(data):
        raise CodecError("PROFILE_SEMANTICS state_count missing")
    state_count = data[off]
    off += 1
    states: List[ProfileSemanticStateEntry] = []
    for _ in range(state_count):
        if off >= len(data):
            raise CodecError("PROFILE_SEMANTICS state_id missing")
        state_id = data[off]
        off += 1
        role, off = _read_u8_prefixed_utf8(data, off)
        if off + 2 > len(data):
            raise CodecError("PROFILE_SEMANTICS state control overflow")
        control_subcmd = data[off]
        control_value_from = data[off + 1]
        off += 2
        states.append(ProfileSemanticStateEntry(
            state_id=state_id,
            role=role,
            control_subcmd=control_subcmd,
            control_value_from=control_value_from,
        ))

    if off >= len(data):
        raise CodecError("PROFILE_SEMANTICS capability_count missing")
    capability_count = data[off]
    off += 1
    capabilities: List[ProfileSemanticCapabilityEntry] = []
    modem_power_reported = False
    for _ in range(capability_count):
        name, off = _read_u8_prefixed_utf8(data, off)
        if off >= len(data):
            raise CodecError("PROFILE_SEMANTICS capability value missing")
        value = data[off]
        if name == MODEM_POWER_CAPABILITY:
            if modem_power_reported or value not in (0, 1):
                raise CodecError("PROFILE_SEMANTICS invalid MODEM_POWER capability")
            modem_power_reported = True
        supported = value != 0
        off += 1
        capabilities.append(ProfileSemanticCapabilityEntry(name=name, supported=supported))
    return ProfileSemanticsReport(
        table_ver=table_ver,
        channels=channels,
        states=states,
        capabilities=capabilities,
    )


__all__ = [
    "CodecError",
    "decode_ins_trace",
    "build_frame", "build_control",
    "build_debug_enable_v2",
    "build_request_meta_info", "build_request_channel_define",
    "build_request_state_define", "build_request_event_define",
    "build_request_profile_semantics", "build_modem_power",
    "build_user_mark", "build_set_sample_rate", "build_set_trace_mode",
    "build_channel_enable_mask", "build_reset_stats",
    "build_request_para_table", "build_para_set", "build_para_reset",
    "build_ota_begin", "build_ota_data", "build_ota_end",
    "build_ota_abort", "build_device_reboot",
    "build_service_subscribe", "build_service_set_control_mode",
    "build_service_apply_rf", "build_service_set_tx_enable",
    "build_service_apply_manual_geo",
    "build_service_set_manual_beam",
    "build_service_set_array_enabled",
    "build_service_set_tx_pa",
    "build_service_set_weak_scan",
    "build_service_set_manual_geo_tx",
    "build_service_set_capture_profile",
    "ORBIT_SCHEMA_VERSION", "ORBIT_UPLOAD_CHUNK_MAX", "ORBIT_FEATURE_SKY_SNAPSHOT",
    "ORBIT_FEATURE_CATALOG_SYNC", "ORBIT_CATALOG_SYNC_PAGE_SIZE",
    "build_orbit_active_target", "build_orbit_catalog_sync", "build_orbit_delete",
    "build_orbit_capabilities", "build_orbit_scan", "build_orbit_catalog",
    "build_orbit_current", "build_orbit_sky_snapshot", "build_orbit_predict", "build_orbit_prediction_page",
    "build_orbit_select", "build_orbit_upload_begin", "build_orbit_upload_chunk",
    "build_orbit_upload_end",
    "build_orbit_upload_abort",
    "decode_meta_info", "decode_channel_define", "decode_state_define",
    "decode_event_define", "decode_data_report", "decode_state_report",
    "decode_event_report", "decode_heartbeat", "decode_command_response",
    "parse_modem_power_response",
    "decode_para_table_report", "decode_profile_semantics",
    "decode_gnss_sky_report", "decode_gnss_cnr_report",
    "decode_gnss_sat_report", "decode_gnss_signal_report",
    "decode_service_identity", "decode_service_hardware_identity",
    "decode_service_fast_state",
    "decode_service_receiver_signal",
    "decode_service_slow_state", "decode_service_link_detail",
    "decode_service_rf_lock_status",
    "decode_service_component_health",
    "decode_service_capabilities", "decode_service_control_response",
    "decode_service_manual_geo_status",
    "decode_service_rf_actuation",
    "decode_service_rx_beam_polarization",
    "decode_service_tx_beam_polarization",
    "decode_service_global_sweep",
    "decode_service_weak_scan",
    "decode_service_beam_pointing",
    "decode_service_device_time",
    "decode_service_device_monitor",
    "decode_orbit_report",
]


def decode_ins_trace(data: bytes) -> InsTraceRecord:
    """解码 schema1/IMU schema2 固定长度工程记录，保留原时间与输入结果事实。"""
    header = struct.Struct("<4BIIQQI")
    if len(data) < header.size:
        raise CodecError("INS_TRACE header truncated")
    schema, kind, source, health, seq, source_seq, timestamp_us, received_us, flags = header.unpack_from(data)
    lengths = {1: 68, 2: 100, 3: 196, 4: 80, 5: 192, 6: 120, 7: 56, 8: 76, 9: 96, 10: 96, 11: 48, 12: 88, 13: 92}
    masks = {1: 1, 2: 15, 3: 15, 4: 3, 5: 15, 6: 255, 7: 63, 8: 3, 9: 15, 10: 63, 11: 0, 12: 7, 13: 15}
    if kind not in lengths or not (schema == 1 or (schema == 2 and kind in (1, 2))):
        raise CodecError("INS_TRACE unsupported schema or kind")
    if schema == 2:
        expected_length = 88 if kind == 1 else 164
    else:
        expected_length = lengths[kind]
    if len(data) != expected_length or flags & ~masks[kind]:
        raise CodecError("INS_TRACE invalid length or flags")
    if kind >= 6 and (source != 0 or health != 0 or (kind not in (9, 10) and source_seq != 0)):
        raise CodecError("INS_TRACE invalid RF diagnostic identity")
    values: dict[str, object] = {}
    if kind == 1:
        mode, time_quality, mount, dt, temperature, *axes = struct.unpack_from("<BBH8f", data, 32)
        if mode not in (0, 1):
            raise CodecError("INS_TRACE invalid IMU sample type")
        values = {"sample_type": mode, "time_quality": time_quality, "mount_rot": mount,
                  "dt_s": dt, "temperature_c": temperature,
                  "gyro_rad_s" if mode == 0 else "delta_ang_rad": tuple(axes[:3]),
                  "accel_m_s2" if mode == 0 else "delta_vel_m_s": tuple(axes[3:])}
        if schema == 2:
            driver_received_us, filter_input_us, input_result, reserved = struct.unpack_from("<QQB3s", data, 68)
            if input_result > 4 or reserved != bytes(3):
                raise CodecError("INS_TRACE invalid IMU input result or reserved bytes")
            values.update(driver_received_timestamp_us=driver_received_us,
                          filter_input_timestamp_us=filter_input_us, input_result=input_result)
    elif kind == 2:
        lat, lon, *items = struct.unpack_from("<dd12f4B", data, 32)
        names = ("alt_m", "height_ellipsoid_m", "pos_h_std_m", "pos_v_std_m", "vel_n_ms", "vel_e_ms",
                 "vel_d_ms", "speed_ms", "vel_h_std_ms", "vel_v_std_ms", "cog_rad", "cog_std_rad",
                 "fix_class", "raw_fix_type", "raw_fix_flags", "num_svs")
        values = {"lat_deg": lat, "lon_deg": lon, **dict(zip(names, items))}
        if schema == 2:
            (gnss_source_seq, driver_received_us, gps_week, time_quality, processing_stage, gps_tow_s,
             velocity_type, velocity_latency_s, pre_filter_state_us, pv_result_flags,
             filter_time_reject_count, timeline_reject, pv_reject, attempted_mask, accepted_mask,
             hp_status, vp_status, hv_status, vv_status, processing_complete_us) = struct.unpack_from(
                "<IQHBBdIfQIIBBBB4BQ", data, 100)
            if processing_stage > 3:
                raise CodecError("INS_TRACE invalid GNSS processing stage")
            if gnss_source_seq != source_seq:
                raise CodecError("INS_TRACE GNSS source_seq mismatch")
            values.update(
                driver_received_timestamp_us=driver_received_us, gps_week=gps_week,
                gps_tow_s=gps_tow_s, time_quality=time_quality, processing_stage=processing_stage,
                velocity_type=velocity_type, velocity_latency_s=velocity_latency_s,
                pre_filter_state_us=pre_filter_state_us, pv_result_flags=pv_result_flags,
                filter_time_reject_count=filter_time_reject_count, timeline_reject=timeline_reject,
                pv_reject=pv_reject, group_attempted_mask=attempted_mask, group_accepted_mask=accepted_mask,
                group_status=(hp_status, vp_status, hv_status, vv_status),
                processing_complete_us=processing_complete_us)
    elif kind == 3:
        floats = struct.unpack_from("<23f", data, 32)
        values = {"q_body_to_nav": tuple(floats[:4]), "att_std_deg": tuple(floats[4:7]),
                  "gyro_bias_dps": tuple(floats[7:10]), "bg_std_dps": tuple(floats[10:13]),
                  "accel_bias_m_s2": tuple(floats[13:16])}
        evidence_names = ("stationary_gyro_mean_dps", "stationary_gyro_std_dps", "stationary_accel_mean_m_s2",
                          "stationary_accel_std_m_s2", "displacement_m", "required_displacement_m", "delta_velocity_m_s")
        values.update(zip(evidence_names, floats[16:]))
        counter_names = ("zaru_update_count", "yaw_update_count", "zaru_settle_ms", "ins_update_mask",
                         "motion_continuous_ms", "motion_excitation_count", "trace_dropped_records")
        values.update(zip(counter_names, struct.unpack_from("<7I", data, 124)))
        state_names = ("internal_ins_state", "stationary_reason", "zaru_gate_reason", "filter_update_status",
                       "tilt_gate_reason", "motion_reason", "motion_flags", "yaw_regime", "gnss_pv_reject",
                       "gnss_yaw_accepted", "gnss_yaw_reject", "stationary")
        values.update(zip(state_names, struct.unpack_from("<12B", data, 152)))
        direction_time, gnss_seq, forward, lateral, down, direction, assisted, valid, reserved = struct.unpack_from("<QI3f4B", data, 164)
        if direction > 3 or assisted > 1 or valid > 1 or reserved != 0:
            raise CodecError("INS_TRACE invalid direction metadata")
        values.update({"direction_timestamp_us": direction_time, "direction_gnss_seq": gnss_seq,
                       "longitudinal_m_s": forward, "lateral_m_s": lateral, "down_m_s": down,
                       "direction": direction, "external_assisted": bool(assisted), "direction_valid": bool(valid)})
        values["yaw_correction_sum_deg"] = struct.unpack_from("<f", data, 192)[0]
    elif kind == 4:
        target, epoch, rf_time_ms, obs_type, ownership, reject, reserved, *items = struct.unpack_from("<3I4B7fI", data, 32)
        if reserved != 0:
            raise CodecError("INS_TRACE invalid RF reserved byte")
        names = ("value_rad", "variance_rad2", "innovation_rad", "applied_rad", "beam_az_deg", "beam_el_deg",
                 "snr_db", "internal_shadow_correction_sequence")
        values = {"target_generation": target, "authority_epoch": epoch, "rf_measurement_timestamp_ms": rf_time_ms, "source_command_seq": source_seq,
                  "type": obs_type, "state_ownership": ownership, "reject": reject, **dict(zip(names, items))}
    elif kind == 5:
        groups = []
        for index, name in enumerate(("horizontal_position", "vertical_position", "horizontal_velocity", "vertical_velocity")):
            time_ms, nis, residual, std, updates, rejects, status, recovery, group_source, reserved = struct.unpack_from("<I3f2I4B", data, 32 + 28 * index)
            if reserved != 0:
                raise CodecError("INS_TRACE invalid update reserved byte")
            groups.append({"name": name, "timestamp_ms": time_ms, "nis": nis, "residual_norm": residual,
                           "effective_std": std, "update_count": updates, "reject_count": rejects,
                           "status": status, "recovery_reason": recovery, "source": group_source})
        values["gnss_groups"] = tuple(groups)
        names = ("raw_gyro_bias_gain_max", "effective_gyro_bias_gain_max", "imu_delta_velocity_m_s", "imu_coverage_ratio",
                 "last_zaru_bias_gain_max", "last_zaru_effective_noise_dps")
        values.update(zip(names, struct.unpack_from("<6f", data, 144)))
        names = ("numeric_fault_count", "covariance_repair_count", "zaru_update_count", "tilt_update_count")
        values.update(zip(names, struct.unpack_from("<4I", data, 168)))
        names = ("last_measurement", "last_update_status", "last_zaru_update_status", "last_numeric_reason")
        values.update(zip(names, struct.unpack_from("<4B", data, 184)))
        values["yaw_correction_seq"] = struct.unpack_from("<I", data, 188)[0]
    elif kind == 6:
        names = ("pose_arrival_ms", "target_timestamp_ms", "target_sequence", "target_id", "pose_authority_epoch",
                 "internal_shadow_timestamp_ms", "relative_yaw_timestamp_ms")
        values.update(zip(names, struct.unpack_from("<7I", data, 32)))
        names = ("heading_deg", "pitch_deg", "roll_deg", "gyro_x_dps", "gyro_y_dps", "gyro_z_dps",
                 "relative_yaw_deg", "internal_shadow_roll_deg", "internal_shadow_pitch_deg",
                 "internal_shadow_rp_std_deg", "target_azimuth_deg", "target_elevation_deg")
        values.update(zip(names, struct.unpack_from("<12f", data, 60)))
        correction, correction_sum, motion, reserved = struct.unpack_from("<IfB3s", data, 108)
        if reserved != bytes(3):
            raise CodecError("INS_TRACE invalid geometry reserved bytes")
        values.update(correction_sequence=correction, correction_sum_deg=correction_sum, motion_state=motion)
    elif kind == 7:
        names = ("owner_timestamp_ms", "raw_snr_db", "normalized_snr_db", "scan_loss_db",
                 "tracking_metric_db", "trace_dropped_records")
        values.update(zip(names, struct.unpack_from("<I4fI", data, 32)))
    elif kind == 8:
        names = ("epoch", "source_pose_timestamp_ms", "source_pose_sequence", "source_target_timestamp_ms",
                 "source_target_sequence", "azimuth_deg", "second_angle_deg", "offaxis_deg",
                 "probe_azimuth_deg", "probe_second_angle_deg", "probe_phase", "reserved")
        values.update(zip(names, struct.unpack_from("<5I5fB3s", data, 32)))
        if values.pop("reserved") != bytes(3):
            raise CodecError("INS_TRACE invalid action reserved bytes")
    elif kind == 9:
        names = ("command_timestamp", "command_source_timestamp", "command_imu_timestamp", "command_rx_ms",
                 "tracking_epoch", "coalesced_count", "rx_send_start_ms", "rx_send_done_ms",
                 "tx_send_start_ms", "tx_send_done_ms", "source", "beam_type", "tracking_probe_phase", "evidence",
                 "command_scan_loss_db", "tracking_probe_az_deg", "rx_angle")
        items = struct.unpack_from("<10I4B5f", data, 32)
        values.update(zip(names, (*items[:16], tuple(items[16:]))))
        if values["evidence"] not in (0, 1):
            raise CodecError("INS_TRACE invalid beam evidence")
    elif kind == 10:
        accepted, settled, attempted, geometry, applied, shadow = (bool(flags & (1 << i)) for i in range(6))
        if ((attempted and (shadow or not accepted)) or (geometry and not attempted)
                or (applied and not (geometry and settled)) or (attempted and settled and not applied)):
            raise CodecError("INS_TRACE inconsistent yaw feedback flags")
        epoch, correction, gain, dropped = struct.unpack_from("<IffI", data, 32)
        values.update(tracking_epoch=epoch, yaw_correction_sequence=source_seq,
                      applied_error_deg=correction, actual_gain=gain, trace_dropped_records=dropped,
                      ins_accepted=accepted, tracking_settled=settled, rebase_attempted=attempted,
                      geometry_valid=geometry, rebase_applied=applied, shadow=shadow)
        # 未执行阶段的零填充没有角度语义，避免将缺失的 Trim 误读为归零。
        if attempted:
            values.update(zip(("roll_deg", "pitch_deg", "yaw_deg"), struct.unpack_from("<3f", data, 48)))
            values["pose_sequence"] = struct.unpack_from("<I", data, 92)[0]
        if geometry:
            names = ("old_az_deg", "old_second_deg", "new_az_deg", "new_second_deg",
                     "old_trim_az_deg", "old_trim_second_deg")
            values.update(zip(names, struct.unpack_from("<6f", data, 60)))
        if applied:
            values.update(zip(("new_trim_az_deg", "new_trim_second_deg"), struct.unpack_from("<2f", data, 84)))
    elif kind == 11:
        bits, snr_db, dropped, model, indicator, reserved = struct.unpack_from("<IfIBBH", data, 32)
        if reserved or model not in (1, 2):
            raise CodecError("INS_TRACE invalid Modem SNR metadata")
        values.update(wire_snr_bits=bits, wire_snr_db=struct.unpack_from("<f", data, 32)[0],
                      dal_snr_db=snr_db, trace_dropped_records=dropped, modem_model=model, indicator=indicator)
    elif kind == 12:
        epoch, dropped, event, result, mask, reserved, *data_f = struct.unpack_from("<II4B11f", data, 32)
        enabled, armed, frozen = (bool(flags & bit) for bit in (1, 2, 4))
        if (reserved or mask > 15 or event not in range(1, 6) or result > 3
                or (result and event != 2) or (event == 2 and enabled != (result == 0))
                or (event in (3, 4) and enabled) or (event != 5 and (mask or armed or frozen))
                or (event == 5 and (not enabled or data_f[4] <= 0))
                or not all(math.isfinite(v) for v in data_f)):
            raise CodecError("INS_TRACE invalid static EL trial metadata")
        values.update(tracking_epoch=epoch, trace_dropped_records=dropped, el_event=event, el_result=result,
                      el_enabled=enabled, new_trim_az_deg=data_f[9], new_trim_second_deg=data_f[10])
        if event != 4:
            values.update(old_trim_az_deg=data_f[7], old_trim_second_deg=data_f[8])
        if event == 5:
            values.update(phase_mask=mask, step_deg=data_f[4], armed_before=armed, frozen=frozen,
                          round_valid=mask == 15 and not frozen)
            for i, name in enumerate(("plus_az_db", "minus_az_db", "plus_second_db", "minus_second_db")):
                if mask & (1 << i):
                    if data_f[i] <= 0:
                        raise CodecError("INS_TRACE invalid static EL phase")
                    values[name] = data_f[i]
            if armed and mask == 15:
                values.update(grad_az_db_per_deg=data_f[5], grad_second_db_per_deg=data_f[6])
    elif kind == 13:
        (epoch, dropped, index, count, first_ms, snr_seq, snr_ms, stage, decision, reserved_a, reserved_b,
         *floats) = struct.unpack_from("<7I4B7f", data, 32)
        yaw, raw, loss, effective_loss, score, peak_yaw, peak_score = floats
        written, aligned, complete, has_peak = (bool(flags & bit) for bit in (1, 2, 4, 8))
        sampled = 2 <= decision <= 5
        scored = decision in (4, 5)
        # 使用新评分模式时重开 GLOBAL，即使结算的是原轮末点也不完成移交。
        if (seq == 0 or timestamp_us % 1000 or timestamp_us // 1000 > 0xffffffff
                or reserved_a or reserved_b or index >= count or stage not in (1, 2)
                or decision not in range(1, 7) or (aligned and stage != 1)
                or (decision == 3 and not aligned) or (scored and not has_peak)
                or (decision == 6 and (stage != 1 or has_peak))
                or complete != (decision != 6 and index + 1 == count)
                or not all(math.isfinite(v) for v in floats)):
            raise CodecError("INS_TRACE invalid scan point metadata")
        if ((not written and first_ms) or (sampled and (not written or snr_seq == 0))
                or (not sampled and (snr_seq or snr_ms or raw or loss))
                or (effective_loss and not (scored and aligned)) or (score and not scored)
                or (not has_peak and (peak_yaw or peak_score))):
            raise CodecError("INS_TRACE inconsistent scan point fields")
        values.update(tracking_epoch=epoch, trace_dropped_records=dropped, point_index=index,
                      point_count=count, scan_stage=stage, decision=decision, yaw_deg=yaw,
                      written=written, aligned=aligned, complete=complete, has_peak=has_peak)
        if written:
            values["first_send_ms"] = first_ms
        if sampled:
            values.update(snr_sequence=snr_seq, snr_timestamp_ms=snr_ms, raw_snr_db=raw, scan_loss_db=loss)
        if scored:
            values["score_db"] = score
            if aligned:
                values["effective_loss_db"] = effective_loss
        if has_peak:
            values.update(peak_yaw_deg=peak_yaw, peak_score_db=peak_score)
    return InsTraceRecord(schema, kind, source, health, seq, source_seq, timestamp_us, received_us, flags, values)
