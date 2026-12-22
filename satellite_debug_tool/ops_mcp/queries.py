"""在设备会话所属线程按 endpoint 读取领域快照。"""
from __future__ import annotations

import logging
import math
import time

import numpy as np

from satellite_debug_tool.core.customer.device_directory import CustomerDeviceDirectory, CustomerDeviceSnapshot
from satellite_debug_tool.core.product.models import ProductSnapshot, ProductValue
from satellite_debug_tool.core.product.service_store import ProductServiceStore

_GROUPS = {
    "attitude": ("roll_deg", "pitch_deg", "yaw_deg"),
    "beam": ("beam_az_deg", "beam_el_deg"),
    "gnss": ("navigation", "gnss_fix", "latitude_deg", "longitude_deg", "altitude_m"),
}
_FIELDS = {*_GROUPS, "temperature", "fan"}


def _reading(item: ProductValue, now: float) -> dict:
    age = item.age_s(now)
    value = item.value
    availability = item.availability.value
    if isinstance(value, float) and not math.isfinite(value):
        value, availability = None, "non_finite"
    return dict(value=value, availability=availability, source=item.source.value,
                quality=item.quality.value, device_timestamp_ms=item.device_timestamp_ms,
                age_ms=None if age is None else round(age * 1000))


def _overview(snapshot: ProductSnapshot, fields: list[str], now: float) -> dict:
    result = {
        "identity": {key: _reading(getattr(snapshot.identity, key), now)
                     for key in ("model", "serial_number", "device_uid", "main_firmware")},
    }
    for name in ("tracking_phase", "locked", "snr_db"):
        result[name] = _reading(getattr(snapshot.operation, name), now)
    for group, names in _GROUPS.items():
        if group in fields:
            result[group] = {key: _reading(getattr(snapshot.operation, key), now) for key in names}
    monitoring = snapshot.device_monitoring
    if "temperature" in fields or "fan" in fields:
        result["monitoring_waiting"] = monitoring.waiting
    if "temperature" in fields:
        result["temperature"] = [
            dict(component=t.key, channel_source=t.source.name, temperature_c=_reading(t.health.temperature_c, now))
            for t in monitoring.temperatures
        ]
    if "fan" in fields:
        result["fan"] = [
            dict(index=f.index, metric=f.metric.name, status=f.status.name, reading=_reading(f.value, now))
            for f in monitoring.fans
        ]
    return result


def _summary(store: ProductServiceStore, snapshot: ProductSnapshot, window_s: int, now: float) -> dict:
    result = dict(window_s=window_s, current_snr_db=_reading(snapshot.operation.snr_db, now))
    if snapshot.source in ("legacy_v2", "pending"):
        return dict(result, status="unsupported" if snapshot.source == "legacy_v2" else "pending")
    result["fast_state"] = store.fast_availability(now).value
    times, values = store.snr_history(window_s=window_s, finite_only=True)
    if not len(values):
        return dict(result, status="empty", count=0)
    minimum = int(np.argmin(values))
    return dict(result, status="available", count=len(values),
                start_device_ms=round(float(times[0]) * 1000), end_device_ms=round(float(times[-1]) * 1000),
                min_device_ms=round(float(times[minimum]) * 1000), min_db=float(values[minimum]),
                max_db=float(values.max()), mean_db=float(values.mean(dtype=np.float64)))


def _device(directory: CustomerDeviceDirectory, device: CustomerDeviceSnapshot,
            fields: list[str], window_s: int | None) -> dict:
    runtime = directory.runtime(device.endpoint)
    core = runtime.core if runtime else None
    row = dict(endpoint=device.key, display_identity=device.display_identity,
               connection_phase=device.connection_phase, identity_pending=device.identity_pending,
               identity_conflict=device.identity_conflict, recording_active=device.recording_active,
               operation_busy=device.operation_busy, business_state=device.business_state,
               generation=core.generation if core else None,
               telemetry_epoch=core.product_store.telemetry_epoch if core else None)
    if core is None or device.connection_phase != "ONLINE" or device.identity_conflict:
        return row
    snapshot = core.product_snapshot()
    row["source"] = snapshot.source
    if window_s is None:
        row["firmware_sources"] = dict(core.device_scope().firmware_facts)
        clock = snapshot.device_time
        if clock is not None:
            report = clock.value
            row["device_time"] = dict(availability=clock.availability.value,
                                      state=report.state.name if report else None,
                                      utc_seconds=report.utc_seconds if report else None,
                                      offset_minutes=report.offset_minutes if report else None)
        row.update(_overview(snapshot, fields, time.monotonic()))
    else:
        row["snr"] = _summary(core.product_store, snapshot, window_s, time.monotonic())
    return row


def _strings(items: object, maximum: int) -> bool:
    return (isinstance(items, list) and len(items) <= maximum
            and all(isinstance(s, str) and 0 < len(s) <= 64 for s in items)
            and len(set(items)) == len(items))


def query(directory: CustomerDeviceDirectory, method: str, params: dict) -> dict:
    if method not in ("get_overview", "get_snr_summary"):
        raise ValueError("unknown_method")
    overview = method == "get_overview"
    allowed = {"endpoints", "fields" if overview else "window_s"}
    if not isinstance(params, dict) or params.keys() - allowed:
        raise ValueError("invalid_params")
    fields = params.get("fields", [])
    if not _strings(fields, len(_FIELDS)) or set(fields) - _FIELDS:
        raise ValueError("invalid_fields")
    window = params.get("window_s")
    if not overview and (type(window) is not int or not 1 <= window <= 300):
        raise ValueError("invalid_window_s")
    targets = params.get("endpoints")
    if targets is not None and (not _strings(targets, 4) or not targets):
        raise ValueError("invalid_endpoints")
    devices = {device.key: device for device in directory.devices()}
    rows = []
    for key in targets or devices:
        if key not in devices:
            rows.append(dict(endpoint=key, error="unknown_endpoint"))
            continue
        try:
            rows.append(_device(directory, devices[key], fields, window))
        except Exception:
            logging.exception("MCP snapshot failed for %s", key)
            rows.append(dict(endpoint=key, error="snapshot_failed"))
    return {"devices": rows}
