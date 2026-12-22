"""M92 设备工具。仅由运维版 stdio 入口注册。"""
from __future__ import annotations

from typing import Any, Literal

from mcp.types import ToolAnnotations
from pydantic import StrictBool, StrictFloat, StrictInt

from satellite_debug_tool.ops_mcp.client import call


_READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False)


def _send(method: str, args: dict) -> dict:
    instance = args.pop("instance")
    return call(method, args, instance=instance)


def register(mcp) -> None:
    @mcp.tool(annotations=_READ)
    def rf_status(endpoint: str, instance: str | None = None) -> dict[str, Any]:
        """Read RF capabilities, mode, beam, arrays, PA and GEO telemetry by IP:port."""
        return _send("rf_status", locals())

    @mcp.tool(annotations=_READ)
    def maintenance_status(endpoint: str, instance: str | None = None) -> dict[str, Any]:
        """Read identity, component inventory, weak-scan and mount data by IP:port."""
        return _send("maintenance_status", locals())

    @mcp.tool(annotations=_READ)
    def device_operation_status(endpoint: str, operation_id: str, instance: str | None = None) -> dict[str, Any]:
        """Check the last MCP RF or maintenance command at IP:port. Wait for applied before claiming readback."""
        return _send("device_operation_status", locals())

    @mcp.tool(annotations=_WRITE)
    def rf_set_mode(endpoint: str, serial_number: str, control_mode: Literal["auto", "manual"],
                    instance: str | None = None) -> dict[str, Any]:
        """Change control mode at IP:port. Requires explicit authorization. Poll device_operation_status."""
        return _send("rf_set_mode", locals())

    @mcp.tool(annotations=_WRITE)
    def rf_configure(endpoint: str, serial_number: str, rx_frequency_mhz: StrictFloat, tx_frequency_mhz: StrictFloat,
                     rx_polarization: StrictInt, tx_polarization: StrictInt,
                     instance: str | None = None) -> dict[str, Any]:
        """Apply explicitly requested RX/TX MHz and polarization codes. Check rf_status mask, ranges and step."""
        return _send("rf_configure", locals())

    @mcp.tool(annotations=_WRITE)
    def rf_set_beam(endpoint: str, serial_number: str, role: Literal["rx", "tx"], theta_deg: StrictFloat,
                    phi_deg: StrictFloat, instance: str | None = None) -> dict[str, Any]:
        """Apply an explicitly authorized manual panel beam in degrees. Requires confirmed manual mode."""
        return _send("rf_set_beam", locals())

    @mcp.tool(annotations=_WRITE)
    def rf_set_array(endpoint: str, serial_number: str, role: Literal["rx", "tx"], enabled: StrictBool,
                     instance: str | None = None) -> dict[str, Any]:
        """Switch the specified array only on explicit instruction. May affect transmission."""
        return _send("rf_set_array", locals())

    @mcp.tool(annotations=_WRITE)
    def rf_set_pa(endpoint: str, serial_number: str, enabled: StrictBool,
                  instance: str | None = None) -> dict[str, Any]:
        """Switch the transmitter PA. Requires explicit authorization. Device readback does not prove RF output."""
        return _send("rf_set_pa", locals())

    @mcp.tool(annotations=_WRITE)
    def rf_set_geo(endpoint: str, serial_number: str, sat_lon_deg: StrictFloat, rx_rf_khz: StrictInt,
                   rx_lo_mhz: StrictInt, rx_polar: StrictInt, receiver_mode: Literal["dvb", "detector", "beacon"],
                   symbol_rate_sps: StrictInt = 0, search_khz: StrictInt = 0, roll_percent: StrictInt = 0,
                   tx_rf_khz: StrictInt = 0, tx_lo_mhz: StrictInt = 0, tx_modem: StrictInt = 0,
                   instance: str | None = None) -> dict[str, Any]:
        """Apply a complete authorized GEO target on supported hardware. RF in kHz, LO in MHz, unused fields zero."""
        return _send("rf_set_geo", locals())

    @mcp.tool(annotations=_WRITE)
    def maintenance_set_weak_scan(endpoint: str, serial_number: str, enabled: StrictBool,
                                  instance: str | None = None) -> dict[str, Any]:
        """Change weak-signal search assistance for this boot. Check device_operation_status for readback."""
        return _send("maintenance_set_weak_scan", locals())

    @mcp.tool(annotations=_WRITE)
    def maintenance_set_mount(endpoint: str, serial_number: str, yaw_deg: StrictFloat, pitch_deg: StrictFloat,
                              roll_deg: StrictFloat, instance: str | None = None) -> dict[str, Any]:
        """Persist all FRD1 mount angles and reboot. Requires explicit save and reboot approval. Poll through restart."""
        return _send("maintenance_set_mount", locals())

    @mcp.tool(annotations=_READ)
    def modem_status(endpoint: str, instance: str | None = None) -> dict[str, Any]:
        """Read Modem authorization, availability, controller result and independent online telemetry."""
        return _send("modem_status", locals())

    @mcp.tool(annotations=_WRITE)
    def modem_power(endpoint: str, serial_number: str, action: Literal["reset", "power_on", "power_off"],
                    instance: str | None = None) -> dict[str, Any]:
        """Switch or reset Modem power on explicit instruction. Check modem_status for device receipt."""
        return _send("modem_power", locals())

    @mcp.tool(annotations=_READ)
    def recording_status(endpoint: str, instance: str | None = None) -> dict[str, Any]:
        """Inspect customer SDB file, capture stage, dropped chunks and close status by IP:port."""
        return _send("recording_status", locals())

    @mcp.tool(annotations=_WRITE)
    def recording_start(endpoint: str, serial_number: str, path: str,
                        instance: str | None = None) -> dict[str, Any]:
        """Start SDB recording at an absolute .sdb path. Use the returned unique path and check recording_status."""
        return _send("recording_start", locals())

    @mcp.tool(annotations=_WRITE)
    def recording_stop(endpoint: str, serial_number: str, instance: str | None = None) -> dict[str, Any]:
        """Stop customer recording. Poll recording_status through closing and capture-profile restoration."""
        return _send("recording_stop", locals())
