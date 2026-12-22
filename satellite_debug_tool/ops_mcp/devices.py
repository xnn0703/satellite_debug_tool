"""按精确设备地址管理客户配置和连接。所有变更由客户目录提交。"""
from __future__ import annotations

from typing import Callable

from satellite_debug_tool.core.customer.device_directory import (
    CustomerDeviceDirectory, CustomerDeviceLeaseError, Endpoint, normalize_customer_endpoint,
)

METHODS = {"device_configure", "device_connect", "device_disconnect"}


def manage(directory: CustomerDeviceDirectory, method: str, params: dict,
           protect: Callable[[Endpoint], None]) -> dict:
    allowed = {"ip", "port"}
    if method == "device_configure":
        allowed.add("previous_endpoint")
    if not isinstance(params, dict) or params.keys() - allowed or not isinstance(params.get("ip"), str):
        raise ValueError("invalid_params")
    port = params.get("port", 4004)
    if type(port) is not int:
        raise ValueError("invalid_port")
    endpoint = normalize_customer_endpoint((params["ip"], port))
    if directory.configuration_blocked:
        raise ValueError("configuration_blocked")
    configured = directory.endpoints()
    changed = False
    connection_changed = False
    if "previous_endpoint" in params:
        previous = params["previous_endpoint"]
        source = next((item for item in configured if f"{item[0]}:{item[1]}" == previous), None)
        if source is None:
            raise ValueError("unknown_previous_endpoint")
        if source != endpoint:
            if endpoint in configured:
                raise ValueError("endpoint_conflict")
            protect(source)
            changed = directory.edit(source, endpoint).changed
    elif endpoint not in configured:
        if method == "device_disconnect":
            raise ValueError("unknown_endpoint")
        changed = directory.add(endpoint, select=False).changed

    attached = directory.attachment(endpoint) is not None
    if method == "device_connect" and not attached:
        try:
            directory.attach(endpoint)
        except CustomerDeviceLeaseError as exc:
            raise ValueError(f"connect_failed: configuration retained for {endpoint[0]}:{port}") from exc
        connection_changed = True
    elif method == "device_disconnect" and attached:
        protect(endpoint)
        if not directory.detach(endpoint):
            raise ValueError("disconnect_refused")
        connection_changed = True

    device = next(item for item in directory.devices() if item.endpoint == endpoint)
    return dict(endpoint=device.key, device_id=directory.device_id(endpoint), configured=True,
                configuration_changed=changed, attached=directory.attachment(endpoint) is not None,
                connection_changed=connection_changed, connection_phase=device.connection_phase,
                identity_pending=device.identity_pending, identity_conflict=device.identity_conflict)
