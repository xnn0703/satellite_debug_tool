"""客户固定会话的设备动作。只在运维版 GUI 线程调用。"""
from __future__ import annotations

import math
import time
import uuid
from dataclasses import fields, is_dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from satellite_debug_tool.core.customer.device_directory import CustomerDeviceSnapshot
from satellite_debug_tool.core.product.models import Availability, ControlMode, ProductValue
from satellite_debug_tool.core.protocol import (
    MOUNT_STATUS_VALID_RESTART_REQUIRED, ManualGeoConfig, ManualGeoMode, ModemPowerAction,
)
from satellite_debug_tool.core.session import RuntimeOperationGateState
from satellite_debug_tool.ops_mcp.queries import _reading


READ = frozenset({"rf_status", "maintenance_status", "recording_status", "modem_status", "device_operation_status"})
_GEO = tuple(f.name for f in fields(ManualGeoConfig))
_ARGUMENTS = {
    "rf_set_mode": ("control_mode",),
    "rf_configure": ("rx_frequency_mhz", "tx_frequency_mhz", "rx_polarization", "tx_polarization"),
    "rf_set_beam": ("role", "theta_deg", "phi_deg"),
    "rf_set_array": ("role", "enabled"),
    "rf_set_pa": ("enabled",),
    "rf_set_geo": _GEO,
    "maintenance_set_weak_scan": ("enabled",),
    "maintenance_set_mount": ("yaw_deg", "pitch_deg", "roll_deg"),
    "modem_power": ("action",),
    "recording_start": ("path",),
    "recording_stop": (),
}
WRITE = frozenset(_ARGUMENTS)
_CHOICES = {
    "role": ("rx", "tx"),
    "action": ("power_on", "power_off", "reset"),
    "control_mode": ("auto", "manual"),
    "receiver_mode": ("dvb", "detector", "beacon"),
}
_RF_READBACK = (
    "control_mode", "rx_frequency_mhz", "tx_frequency_mhz", "rx_lo_mhz", "tx_lo_mhz",
    "rx_polarization", "tx_polarization", "tx_enabled", "beam_az_deg", "beam_el_deg",
    "clock_pll_locked", "tx_pll_locked", "rx_pll_locked",
)


def _validate(method: str, params: dict) -> None:
    if method not in READ and method not in WRITE:
        raise ValueError("unknown_method")
    keys = {"endpoint"}
    if method in WRITE:
        keys.update(("serial_number", *_ARGUMENTS[method]))
    elif method == "device_operation_status":
        keys.add("operation_id")
    if not isinstance(params, dict) or set(params) != keys:
        raise ValueError("invalid_params")
    for k, v in params.items():
        if k in _CHOICES:
            valid = v in _CHOICES[k]
        elif k in {"endpoint", "serial_number", "operation_id", "path"}:
            valid = isinstance(v, str) and bool(v.strip()) and "\x00" not in v
        elif k == "enabled":
            valid = type(v) is bool
        elif k.endswith(("_deg", "_frequency_mhz")):
            valid = type(v) in (int, float) and -1e9 < v < 1e9
        else:
            valid = type(v) is int and 0 <= v <= 0xffffffff
        if not valid:
            raise ValueError("invalid_params")


def _json(value: Any, now: float) -> Any:
    if isinstance(value, ProductValue):
        return _json(_reading(value, now), now)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, bytes):
        return value.hex()
    if is_dataclass(value):
        return {f.name: _json(getattr(value, f.name), now) for f in fields(value)}
    if isinstance(value, (list, tuple)):
        return [_json(item, now) for item in value]
    if isinstance(value, dict):
        return {k: _json(v, now) for k, v in value.items()}
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _read(method: str, core, bundle) -> dict:
    if method == "recording_status":
        return bundle.live.customer_recording_status()
    snapshot = core.product_snapshot()
    store = core.product_store
    if method == "modem_status":
        modem = bundle.modem_controller
        result = dict(authorized=modem.authorized, available=modem.capture_scope() is not None,
                      status=modem.status, modem_online=snapshot.operation.modem_online)
    elif method == "rf_status":
        result = dict(service=core.customer_service_state(), capabilities=snapshot.rf_capabilities,
                      readback={k: getattr(snapshot.operation, k) for k in _RF_READBACK},
                      arrays=store.rf_actuation_record, pointing=store.beam_pointing,
                      manual_geo=store.manual_geo_status_record)
    else:
        result = dict(service=core.customer_service_state(), identity=snapshot.identity,
                      components={k: getattr(snapshot, k) for k in ("converter", "tx_array", "rx_array")},
                      navigation_sources=snapshot.navigation_sources, weak_scan=store.weak_scan_record,
                      mount=store.mount_status_record)
    return _json(result, time.monotonic())


def _check_rf(service, snapshot, args: tuple) -> None:
    caps = snapshot.rf_capabilities
    mode = snapshot.operation.control_mode
    manual = mode.availability == Availability.VALID and mode.value == ControlMode.MANUAL
    required = (caps.rx_frequency_min_mhz, caps.rx_frequency_max_mhz,
                caps.tx_frequency_min_mhz, caps.tx_frequency_max_mhz,
                caps.polarization_mask, caps.independent_polarization)
    if (not service.rf_control_ready or service.hardware_type == "ufd45"
            or not (manual or service.rf_controls_ready)
            or any(x.availability != Availability.VALID or x.value is None for x in required)
            or not caps.independent_polarization.value):
        raise ValueError("rf_unavailable")
    rx, tx, rx_pol, tx_pol = args
    if (not caps.rx_frequency_min_mhz.value <= rx <= caps.rx_frequency_max_mhz.value
            or not caps.tx_frequency_min_mhz.value <= tx <= caps.tx_frequency_max_mhz.value
            or any(p > 3 or not caps.polarization_mask.value & (1 << p) for p in (rx_pol, tx_pol))):
        raise ValueError("out_of_range")


def _request(method: str, params: dict, core, bundle) -> tuple[Any, Callable[[], bool]]:
    service = core.customer_service_state()
    if not service.customer_service_ready:
        raise ValueError("service_unavailable")
    store = core.product_store
    snapshot = store.snapshot()
    args = tuple(params[k] for k in _ARGUMENTS[method])
    if method == "maintenance_set_mount":
        page = bundle.maintenance()
        status = store.mount_status_record
        actual = page.mount_angles(status)
        if (not service.mount_configuration_ready or actual is None
                or not status.valid_mask & MOUNT_STATUS_VALID_RESTART_REQUIRED):
            raise ValueError("mount_unavailable")
        if all(abs(a - b) <= 0.051 for a, b in zip(args, actual)):
            raise ValueError("already_applied")
        controller = page.mount_controller
        return controller, lambda: controller.request_mount(*args)
    if method == "maintenance_set_weak_scan":
        controller = bundle.maintenance().scan_controller
        return controller, lambda: controller.request_weak_scan(*args)
    controller = bundle.rf().controller
    if method == "rf_set_mode":
        mode = snapshot.operation.control_mode
        target = ControlMode(params["control_mode"])
        if (mode.availability != Availability.VALID or mode.value not in (ControlMode.AUTO, ControlMode.MANUAL)
                or mode.value == target):
            raise ValueError("state_not_allowed")
        return controller, lambda: controller.request_control_mode(target)
    if method == "rf_configure":
        _check_rf(service, snapshot, args)
        return controller, lambda: controller.request_rf(*args)
    if method == "rf_set_pa":
        return controller, lambda: controller.request_tx_pa(*args)
    if method == "rf_set_geo":
        geo = {k: params[k] for k in _GEO}
        geo["receiver_mode"] = ManualGeoMode[geo["receiver_mode"].upper()]
        return controller, lambda: controller.request_manual_geo(ManualGeoConfig(**geo))
    role = _CHOICES["role"].index(params["role"])
    if method == "rf_set_beam":
        return controller, lambda: controller.request_manual_beam(role, *args[1:])
    record = store.rf_actuation_record
    bit = 1 << role
    if (record is None or not record.array_valid_mask & bit
            or bool(record.array_enabled_mask & bit) == params["enabled"]):
        raise ValueError("state_not_allowed")
    return controller, lambda: controller.request_array_enabled(role, params["enabled"])


class Handler:
    def __init__(self, window):
        self._window = window
        self._operations: dict[str, dict] = {}
        self._recordings: dict[str, tuple[str, str, int]] = {}

    def recording_shell_scope(self, device: CustomerDeviceSnapshot) -> tuple:
        """仅允许本实例已确认的全量录制共用 TCP Shell，保持设备事务独占。"""
        endpoint = device.endpoint
        directory = self._window._customer_devices
        lease = directory.attachment(endpoint)
        factory = self._window._customer_bundle_factory
        bundle = factory.existing_bundle(endpoint)
        if (lease is None or bundle is None or device.connection_phase != "ONLINE" or device.identity_pending
                or not device.recording_active or directory.configuration_blocked):
            raise ValueError("device_busy")

        runtime = lease.runtime
        gate = runtime.operation_gate
        operation = gate.current_operation
        if (gate.state is not RuntimeOperationGateState.MUTATING or operation is None
                or operation.purpose != "capture-profile" or operation.capability_token != lease.capability.token
                or not bundle.live.customer_full_capture_active(operation.owner)
                or not runtime.capability_has_active_recorder(lease.capability)
                or not runtime.capture_profile_evidence_ready(lease.capability)
                or factory.facts(endpoint, runtime).operation_busy):
            raise ValueError("device_busy")

        # Product Store 保留跨代静态信息，必须同时核对本次在线期间回报的 SN 与 UID。
        scope = lease.core.device_scope()
        facts = dict(scope.product_identity_facts)
        serial, uid = facts.get("product_serial_number"), facts.get("product_device_uid")
        current = dict(runtime.identity_authorization_scope.identity_facts)
        status = bundle.live.customer_recording_status()
        recording = (serial, status["path"], status["recording_started_ns"])
        if (scope.endpoint != endpoint or scope.product_identity != "afd01c" or not scope.identity_facts_consistent
                or not serial or not uid or current.get("sn") != serial or current.get("uid") != uid
                or self._recordings.get(device.key) != recording
                or operation.identity_scope.presence_epoch != runtime.presence_epoch
                or lease.core.product_store.fast_availability(time.monotonic()) is not Availability.VALID):
            raise ValueError("device_busy")
        return (lease.capability.token, scope.generation, runtime.presence_epoch, scope.telemetry_epoch,
                recording, uid, operation.request_id)

    def dispatch(self, method: str, params: dict) -> dict:
        _validate(method, params)
        key = params["endpoint"]
        if method == "device_operation_status":
            previous = self._operations.get(key)
            if previous is None or previous["operation_id"] != params["operation_id"]:
                raise ValueError("unknown_operation")
            return previous.copy()

        directory = self._window._customer_devices
        device = next((d for d in directory.devices() if d.key == key), None)
        if device is None:
            raise ValueError("unknown_endpoint")
        endpoint = device.endpoint
        lease = directory.attachment(endpoint)
        online = lease is not None and device.connection_phase == "ONLINE" and not device.identity_conflict
        base = dict(endpoint=key, connection_phase=device.connection_phase, operation_busy=device.operation_busy,
                    identity_conflict=device.identity_conflict, identity_pending=device.identity_pending)
        if method in READ:
            if not online and method not in {"recording_status", "modem_status"}:
                return base
            bundle = self._window._customer_bundle_factory.existing_bundle(endpoint)
            if bundle is None and lease is None:
                return base
            bundle = bundle or self._window._customer_bundle_factory.bundle(endpoint)
            base.update(_read(method, bundle.binding.core, bundle))
            return base

        serial = params["serial_number"]
        if directory.configuration_blocked:
            raise ValueError("configuration_blocked")
        # 等待重连或换代期间只关原文件。当前 IP 即使已有新设备，也不授予它旧录制的控制权。
        local_stop = False
        if method == "recording_stop":
            bundle = self._window._customer_bundle_factory.existing_bundle(endpoint)
            if bundle is None:
                raise ValueError("device_identity_unavailable")
            status = bundle.live.customer_recording_status()
            local_stop = not online or status["capture_stage"] == "waiting_device"
            if local_stop and (device.identity_conflict or self._recordings.get(key)
                               != (serial, status["path"], status["recording_started_ns"])):
                raise ValueError("device_identity_unavailable")
        if not local_stop:
            if not online or device.identity_pending or not lease.runtime.capability_identity_ready(lease.capability):
                raise ValueError("device_identity_unavailable")
            scope = lease.core.device_scope()
            if (scope.endpoint != endpoint or not scope.identity_facts_consistent
                    or dict(scope.product_identity_facts).get("product_serial_number") != serial):
                raise ValueError("device_identity_mismatch")
            if method != "recording_stop":
                if device.operation_busy:
                    raise ValueError("device_busy")
                server = self._window._mcp_server
                if self._window._customer.shell_uses_endpoint(endpoint) or (
                        server and server.shell_active() and server.shell.endpoint == endpoint):
                    raise ValueError("shell_busy")
            bundle = self._window._customer_bundle_factory.bundle(endpoint)

        target = dict(endpoint=key, serial_number=serial)
        if method == "recording_stop":
            if not bundle.live.stop_customer_recording():
                raise ValueError("recording_stop_refused")
            self._recordings.pop(key, None)
            return dict(target, **bundle.live.customer_recording_status())
        if method == "recording_start":
            path = Path(params["path"])
            if not path.is_absolute() or path.suffix.lower() != ".sdb" or not path.parent.is_dir():
                raise ValueError("invalid_recording_path")
            if not bundle.live.start_customer_recording(path):
                raise ValueError("recording_start_refused")
            status = bundle.live.customer_recording_status()
            self._recordings[key] = (serial, status["path"], status["recording_started_ns"])
            return dict(target, **status)
        if method == "modem_power":
            controller = bundle.modem_controller
            authority = controller.capture_scope()
            if authority is None or not controller.request(ModemPowerAction[params["action"].upper()], authority):
                raise ValueError("modem_" + controller.status.value)
            return dict(target, action=params["action"], **_read("modem_status", lease.core, bundle))

        controller, request = _request(method, params, lease.core, bundle)
        if controller is None or controller.pending is not None:
            raise ValueError("device_busy")
        result = dict(target, operation_id=uuid.uuid4().hex, method=method, active=True)

        def changed(status, detail):
            result.update(status=status.value, detail=_json(detail, time.monotonic()))
            if "request_id" in detail:
                result["request_id"] = detail["request_id"]
            if status.value not in {"waiting_response", "waiting_readback", "waiting_restart"}:
                result["active"] = False
                controller.status_changed.disconnect(changed)

        controller.status_changed.connect(changed)
        try:
            if not request():
                raise ValueError(result.get("status", "request_refused"))
        finally:
            if result["active"] and controller.pending is None:
                controller.status_changed.disconnect(changed)
        self._operations[key] = result
        return result.copy()

    def shutdown(self) -> bool:
        # 控制器、录制及其收尾均归主窗口的固定设备会话。
        return True
