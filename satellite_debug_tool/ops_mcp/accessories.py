"""客户设备的 PSW 与 iperf 控制。目录 ID 绑定工位，允许终端尚未上电。"""
from __future__ import annotations

from dataclasses import asdict
import hashlib
import json
import shutil
import socket
import time
import uuid
from typing import Any

import psutil

from satellite_debug_tool.core.external_power_monitor import (
    ExternalPowerAction, ExternalPowerConfig, ExternalPowerPhase, PowerSupplyError,
)
from .protocol import TIMEOUT_MS
from satellite_debug_tool.core.iperf_test import IperfDirection, IperfProtocol, IperfTestConfig

READ = {"power_status", "iperf_status"}
_IPERF = {"server", "local_host", "protocol", "direction", "ul_port", "dl_port", "ul_rate", "dl_rate",
          "duration_seconds"}
_ARGS = {
    "power_connect": {"host", "voltage_set_v", "current_set_a"},
    "power_action": {"host", "generation", "supply_serial", "action"},
    "iperf_configure": _IPERF,
    "iperf_start": {"configuration_id"},
    "iperf_stop": {"session_id"},
}
WRITE = set(_ARGS)


def _validate(method: str, params: dict) -> None:
    required = {"endpoint"}
    if method in WRITE:
        required.update(_ARGS[method] | {"device_id"})
    if required != params.keys():
        raise ValueError("invalid_params")
    for key, value in params.items():
        if key in ("generation", "duration_seconds", "ul_port", "dl_port"):
            valid = type(value) is int and 0 <= value <= 36_000_000
        elif key in ("voltage_set_v", "current_set_a"):
            valid = type(value) in (int, float) and 0 < value < 1000
        else:
            valid = isinstance(value, str) and 0 < len(value) <= 128 and value.strip() == value and value.isprintable()
        if not valid:
            raise ValueError("invalid_params")


def _local_hosts() -> list[str]:
    return sorted({e.address for rows in psutil.net_if_addrs().values()
                   for e in rows if e.family == socket.AF_INET and e.address != "127.0.0.1"})


def _config(bundle, endpoint: str, profile: dict) -> IperfTestConfig:
    executable = str(bundle._settings.get("iperf.executable", "") or "").strip() or shutil.which("iperf3") or ""
    seconds = 0 if profile["continuous"] else round(profile["duration_hours"] * 3600)
    return IperfTestConfig(
        executable=executable, device_id=bundle.device_id, device_endpoint=endpoint,
        server=profile["server"], local_host=profile["local_host"],
        protocol=IperfProtocol(profile["protocol"]), direction=IperfDirection(profile["direction"]),
        ul_port=profile["ul_port"], dl_port=profile["dl_port"], ul_rate=profile["ul_rate"],
        dl_rate=profile["dl_rate"], continuous=profile["continuous"], duration_seconds=seconds,
    )


def _configuration_id(config: IperfTestConfig) -> str:
    return hashlib.sha256(json.dumps(asdict(config), sort_keys=True).encode()).hexdigest()


class Handler:
    def __init__(self, window: Any):
        self.window = window

    def shutdown(self) -> bool:
        # 客户工作区统一执行电源、网络测试收尾。
        return True

    def dispatch(self, method: str, params: dict) -> dict:
        _validate(method, params)
        directory = self.window._customer_devices
        device = next((d for d in directory.devices() if d.key == params["endpoint"]), None)
        if device is None:
            raise ValueError("unknown_endpoint")
        bundle = self.window._customer_bundle_factory.bundle(device.endpoint)
        if method in WRITE:
            if not bundle.device_id or params["device_id"] != bundle.device_id:
                raise ValueError("device_id_mismatch")
            if method != "iperf_stop":
                production = self.window._production
                if production and production._power_debug and production._power_debug.session_active:
                    raise ValueError("production_busy")
                if directory.configuration_blocked or device.identity_conflict or device.operation_busy:
                    raise ValueError("device_busy")
                if bundle._power_monitor.action_pending or bundle._iperf_controller.active:
                    raise ValueError("accessory_busy")
                if method.startswith("power_"):
                    if device.recording_active:
                        raise ValueError("recording_active")
                    self.window._mcp_server._guard_change(device.endpoint)
        try:
            if method.startswith("power_"):
                result = self._power(method, params, bundle)
            else:
                result = self._network(method, params, bundle)
        except (PowerSupplyError, OSError) as exc:
            raise ValueError(str(exc)) from exc
        return dict(result, endpoint=device.key, device_id=bundle.device_id)

    @staticmethod
    def _power(method: str, p: dict, bundle) -> dict:
        monitor = bundle._power_monitor
        store = bundle._external_power_store
        snapshot = store.snapshot
        action_id = None
        if method == "power_connect":
            profile = {key: p[key] for key in _ARGS[method]}
            ExternalPowerConfig(**profile).validate()
            if monitor.active and snapshot.phase not in (
                    ExternalPowerPhase.LOCAL_REQUESTED, ExternalPowerPhase.LOCAL_UNCONFIRMED,
                    ExternalPowerPhase.INACTIVE, ExternalPowerPhase.UNCONFIGURED):
                if monitor.host != p["host"] or (snapshot.sample and snapshot.sample.output_enabled):
                    raise ValueError("release_power_first")
                if snapshot.phase != ExternalPowerPhase.ONLINE:
                    raise ValueError("power_unavailable")
            bundle._save_power_profile(profile)
            monitor.configure(**profile)
            monitor.resume_monitoring()
            if bundle._power_window is not None:
                bundle._power_window.set_profile(profile)
        elif method == "power_action":
            if (snapshot.phase != ExternalPowerPhase.ONLINE or snapshot.sample is None
                    or snapshot.identity is None or not monitor.active):
                raise ValueError("power_unavailable")
            if (snapshot.host != p["host"] or snapshot.generation != p["generation"]
                    or snapshot.identity.serial_number != p["supply_serial"]):
                raise ValueError("power_target_mismatch")
            action = ExternalPowerAction(p["action"])
            if action in (ExternalPowerAction.PREPARE, ExternalPowerAction.ENABLE, ExternalPowerAction.RELEASE_LOCAL):
                if snapshot.sample.output_enabled:
                    raise ValueError("output_enabled")
            if action == ExternalPowerAction.ENABLE and snapshot.sample.protection_tripped:
                raise ValueError("power_protection")
            action_id = uuid.uuid4().hex
            monitor.request_action(action, action_id)
        snapshot = store.snapshot
        return dict(profile=dict(bundle._power_profile), supply=asdict(snapshot), action_id=action_id,
                    sample_age_ms=(time.monotonic_ns() - snapshot.sample.monotonic_ns) // 1_000_000
                    if snapshot.sample else None, pending=monitor.action_pending,
                    last_outcome=asdict(monitor.last_outcome) if monitor.last_outcome else None)

    @staticmethod
    def _network(method: str, p: dict, bundle) -> dict:
        controller = bundle._iperf_controller
        store = bundle._iperf_store
        launch_by = time.monotonic() + TIMEOUT_MS / 1000
        hosts = _local_hosts()
        if method == "iperf_stop":
            if not controller.active or p["session_id"] != store.snapshot.session_id:
                raise ValueError("unknown_iperf_session")
            controller.stop()
        if method == "iperf_configure":
            seconds = p["duration_seconds"]
            profile = {key: p[key] for key in _IPERF - {"duration_seconds"}}
            profile.update(continuous=seconds == 0, duration_hours=seconds / 3600 if seconds else 24.0)
            config = _config(bundle, p["endpoint"], profile)
            config.validate()
            if config.local_host not in hosts:
                raise ValueError("unknown_local_host")
            bundle._save_iperf_profile(profile)
            if bundle._iperf is not None:
                bundle._iperf._load_preferences()
        profile = dict(bundle._iperf_profile)
        config_id = None
        required = (_IPERF - {"duration_seconds"}) | {"continuous", "duration_hours"}
        if required <= profile.keys():
            config = _config(bundle, p["endpoint"], profile)
            config_id = _configuration_id(config)
        if method == "iperf_start":
            if config_id != p["configuration_id"]:
                raise ValueError("iperf_configuration_changed")
            if config.local_host not in hosts:
                raise ValueError("unknown_local_host")
            controller.start(config, launch_by=launch_by)
        return dict(profile=profile, configuration_id=config_id, local_hosts=hosts,
                    active=controller.active, test=asdict(store.snapshot))
