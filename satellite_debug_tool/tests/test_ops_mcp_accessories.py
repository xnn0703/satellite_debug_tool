"""M92 配置、目标核对、连接代际以及只读权限。"""
from dataclasses import replace
import time
from types import SimpleNamespace as NS

import pytest

from satellite_debug_tool.core.external_power_monitor import (
    ExternalPowerAction, ExternalPowerConfig, ExternalPowerPhase, ExternalPowerSample, ExternalPowerStore,
    ExternalPowerWorker, PowerIdentity,
)
from satellite_debug_tool.core.iperf_test import IperfTestStore
from satellite_debug_tool.ops_mcp import accessories, protocol
from satellite_debug_tool.ops_mcp.controls import Controls
from satellite_debug_tool.ops_mcp.mode import McpMode

EP = "192.0.2.1:4004"
TARGET = dict(endpoint=EP, device_id="slot")
POWER = dict(**TARGET, host="192.0.2.3", generation=4, supply_serial="PSW-1", action="prepare")


@pytest.fixture(params=[False, True])
def setup(tmp_path, request):
    executable = tmp_path / "iperf3"
    executable.touch()
    device = NS(key=EP, endpoint=("192.0.2.1", 4004), identity_conflict=False, operation_busy=False,
                recording_active=request.param)
    directory = NS(devices=lambda: [device], configuration_blocked=False)
    commands = []
    monitor = NS(active=True, host=POWER["host"], last_outcome=None, action_pending=False,
                 request_action=lambda *args: commands.append(args))
    store = ExternalPowerStore()
    store.clear(host=monitor.host)
    store.apply_sample(ExternalPowerSample(time.time_ns(), time.monotonic_ns(), 4,
                       PowerIdentity("GW", "PSW", "PSW-1", "1", "raw"), 0, 0, 0, False, 0, 0, False))
    bundle = NS(device_id="slot", _power_monitor=monitor, _external_power_store=store,
                _power_profile={}, _power_window=None, _iperf_profile={}, _iperf=None,
                _iperf_store=IperfTestStore(), _settings=NS(get=lambda *args: str(executable)),
                _iperf_controller=NS(active=False, start=lambda c, **_: commands.append(c), stop=lambda: commands.append("stop")))
    bundle._save_iperf_profile = bundle._iperf_profile.update
    factory = NS(bundle=lambda ep: bundle)
    window = NS(_customer_devices=directory, _customer_bundle_factory=factory, _production=None,
                _mcp_server=NS(_guard_change=lambda ep: None))
    return accessories.Handler(window), bundle, commands


def test_power_action_checks_and_outcome(setup):
    handler, bundle, commands = setup
    result = handler.dispatch("power_status", {"endpoint": EP})
    assert result["supply"]["identity"]["serial_number"] == "PSW-1"
    assert protocol.encode(result) and not commands
    for k in ("device_id", "host", "supply_serial", "generation", "action", "extra"):
        with pytest.raises(ValueError):
            handler.dispatch("power_action", dict(POWER, **{k: "wrong" if k != "generation" else 5}))
    assert not commands
    result = handler.dispatch("power_action", POWER)
    assert commands == [(ExternalPowerAction.PREPARE, result["action_id"])]
    store = bundle._external_power_store
    store.apply_sample(replace(store.snapshot.sample, protection_tripped=True))
    with pytest.raises(ValueError, match="power_protection"):
        handler.dispatch("power_action", dict(POWER, action="enable"))
    store.apply_sample(replace(store.snapshot.sample, output_enabled=True))
    with pytest.raises(ValueError, match="output_enabled"):
        handler.dispatch("power_action", dict(POWER, action="release_local"))
    store.clear(phase=ExternalPowerPhase.READ_FAILED)
    with pytest.raises(ValueError, match="power_unavailable"):
        handler.dispatch("power_action", POWER)
    assert len(commands) == 1


def test_queued_action_cannot_cross_reconnect():
    outcomes = []
    session = NS(connect=lambda: None, close=lambda: None, execute=lambda *_: pytest.fail("wrong generation"))
    worker = ExternalPowerWorker(ExternalPowerConfig("192.0.2.3"), session_factory=lambda _: session)
    worker.set_initial_generation(4)
    worker.request_action(ExternalPowerAction.ENABLE, "old", 4)
    worker.action_finished.connect(outcomes.append)
    worker._wait_interruptibly = lambda _: True
    # 同步驱动一次轮询。动作完成后终止循环。
    worker.isInterruptionRequested = lambda: bool(outcomes)
    worker.run()
    assert len(outcomes) == 1 and not outcomes[0].succeeded and "changed" in outcomes[0].error


def test_network_config_and_session(setup, monkeypatch):
    handler, bundle, commands = setup
    monkeypatch.setattr(accessories, "_local_hosts", lambda: ["192.0.2.8"])
    params = dict(TARGET, server="192.0.2.7", local_host="192.0.2.8", protocol="udp", direction="both",
                  ul_port=5201, dl_port=5202, ul_rate="491K", dl_rate="200K", duration_seconds=60)
    for invalid in (dict(ul_port=5202), dict(local_host="192.0.2.10"), dict(ul_rate="--version"),
                    dict(duration_seconds=True), dict(executable="/tmp/file")):
        with pytest.raises(ValueError):
            handler.dispatch("iperf_configure", dict(params, **invalid))
    result = handler.dispatch("iperf_configure", params)
    assert result["profile"]["duration_hours"] == 1/60 and not commands
    args = dict(TARGET, configuration_id=result["configuration_id"])
    bundle._iperf_profile["ul_port"] += 2
    with pytest.raises(ValueError, match="configuration_changed"):
        handler.dispatch("iperf_start", args)
    bundle._iperf_profile["ul_port"] -= 2
    handler.dispatch("iperf_start", args)
    assert commands[0].duration_seconds == 60
    bundle._iperf_controller.active = True
    with pytest.raises(ValueError, match="unknown_iperf_session"):
        handler.dispatch("iperf_stop", dict(TARGET, session_id="wrong"))
    assert len(commands) == 1


def test_registry_checks_permissions_before_constructing_handlers():
    controls = Controls(None)
    all_methods = set()
    for module in controls.modules():
        assert not (module.READ & module.WRITE or all_methods & (module.READ | module.WRITE))
        all_methods.update(module.READ | module.WRITE)
        for name in module.WRITE:
            for mode in (McpMode.READ_ONLY, McpMode.DEVICES, McpMode.OFF):
                with pytest.raises(ValueError, match="control_disabled"):
                    controls.dispatch(mode, name, {})
    assert not controls.handlers


@pytest.mark.parametrize("method", ["power_connect", "rf_set_mode", "modem_power", "ms6222_connect", "motion_run",
                                   "iperf_start", "maintenance_set_mount", "recording_start"])
def test_production_lease_guards_actions(method):
    production = NS(_batch_coordinator=NS(lease_active=True))
    controls = Controls(NS(_production=production))
    with pytest.raises(ValueError, match="production_busy"):
        controls.dispatch(McpMode.FULL, method, {})
    assert not controls.handlers


def test_expired_iperf_probe_cannot_launch_traffic(tmp_path, monkeypatch):
    from satellite_debug_tool.core.iperf_test import IperfTestConfig, IperfTestController, IperfValidationError
    import sys

    claims = []
    controller = IperfTestController(IperfTestStore(), ExternalPowerStore(), tmp_path, resource_claim=claims.append)
    monkeypatch.setattr(controller, "inspect_executable", lambda _: (3, 18, 0))
    config = IperfTestConfig(executable=sys.executable, local_host="192.0.2.8")
    with pytest.raises(IperfValidationError, match="preflight_expired"):
        controller.start(config, launch_by=0)
    assert not claims and not controller.active


def test_late_network_inspection_never_starts_action(monkeypatch):
    from PySide6.QtNetwork import QLocalSocket
    from satellite_debug_tool.ops_mcp import server
    from unittest.mock import Mock

    callbacks = []
    window = NS(_fixture_runtime=NS(network=NS(inspect_for_action=callbacks.append)))
    client = Mock()
    client.state.return_value = QLocalSocket.LocalSocketState.ConnectedState
    owner = NS(controls=Controls(window), clients={client}, _send=Mock(), _dispatch=Mock())
    now = [1.]
    monkeypatch.setattr(server, "time", NS(monotonic=lambda: now[0]))
    def inspect():
        assert server.OpsServer._inspect_network(owner, "motion_connect", b"request", client)
        return callbacks.pop()

    resume = inspect()
    now[0] += 4
    resume()
    owner._send.assert_called_once_with(client, {"error": "motion_network_check_expired"})
    resume = inspect()
    owner.clients.clear()
    resume()
    owner._dispatch.assert_not_called()
    owner.clients.add(client)
    inspect()()
    owner._dispatch.assert_called_once_with(b"request")
