"""M77 复用固定 UDP 端点、实时能力和客户设备操作租约。"""

from __future__ import annotations

from itertools import count
import struct
import time

import pytest

from satellite_debug_tool.core.comm import EndpointDatagram, UdpEndpointBroker
from satellite_debug_tool.core.config import Settings
from satellite_debug_tool.core.customer.device_directory import CustomerDeviceDirectory
from satellite_debug_tool.core.customer.session_binding import CustomerEndpointSessionBinding
from satellite_debug_tool.core.protocol import CmdType, MODEM_POWER_CAPABILITY, RespCode, SubCmd, build_frame
from satellite_debug_tool.core.session.command_sender import SessionRecorderKind
from satellite_debug_tool.core.session.registry import EndpointSessionDirectory
from satellite_debug_tool.core.session.runtime import RuntimeOperationGateState
from satellite_debug_tool.core.session.modem_power_controller import (
    ModemPowerAction,
    ModemPowerController,
    ModemPowerStatus,
)


_ENDPOINT = ("192.168.1.13", 4004)


def _meta(*, model: str = "afd01c", firmware: str = "0.0.135_beta") -> bytes:
    payload = bytes([2])
    for field in (firmware, model, "SN-M77"):
        encoded = field.encode("ascii")
        payload += bytes([len(encoded)]) + encoded
    return build_frame(CmdType.META_INFO, payload)


def _capability(supported: bool, *, table_ver: int = 1) -> bytes:
    name = MODEM_POWER_CAPABILITY.encode("ascii")
    return build_frame(CmdType.PROFILE_SEMANTICS, bytes([table_ver, 0, 0, 1, len(name)]) + name + bytes([supported]))


def _ack(request: int, action: ModemPowerAction, stage: str, level: str, code: RespCode = RespCode.SUCCESS) -> bytes:
    return build_frame(
        CmdType.COMMAND_RESPONSE,
        bytes([code]) + f"MODEM_POWER={request:08X},{action.value},{stage},{level}".encode("ascii"),
    )


@pytest.fixture
def modem(tmp_path, monkeypatch, qapplication_session):
    settings = Settings(config_directory=tmp_path)
    settings.set("customer.devices", [{"ip": _ENDPOINT[0], "port": _ENDPOINT[1]}])
    broker = UdpEndpointBroker(local_port=0)
    sent: list[tuple[tuple[str, int], bytes]] = []
    monkeypatch.setattr(broker, "start_broker", lambda: True)
    monkeypatch.setattr(broker, "send_to", lambda endpoint, frame: not sent.append((endpoint, bytes(frame))))
    sessions = EndpointSessionDirectory(broker)
    devices = CustomerDeviceDirectory(settings, sessions)
    binding = CustomerEndpointSessionBinding(devices, _ENDPOINT)
    controller = ModemPowerController(binding)
    serial = count(1)

    def feed(data: bytes) -> None:
        binding.runtime.feed_datagram(EndpointDatagram(
            endpoint=_ENDPOINT,
            data=data,
            wall_time_ns=next(serial),
            monotonic_ns=time.monotonic_ns(),
        ))

    def commands() -> list[tuple[tuple[str, int], int, int]]:
        return [
            (endpoint, *struct.unpack_from("<BI", frame, 7))
            for endpoint, frame in sent
            if frame[3] == CmdType.CONTROL and frame[6] == SubCmd.MODEM_POWER
        ]

    try:
        assert binding.attach()
        yield controller, binding, broker, feed, commands
    finally:
        controller.shutdown()
        binding.shutdown()
        devices.shutdown()
        broker.stop_broker()


@pytest.mark.parametrize("table_ver", [1, 67])
def test_modem_sends_one_debug_control_and_requires_the_matching_result(modem, table_ver: int) -> None:
    controller, binding, _, feed, commands = modem
    assert controller.status is ModemPowerStatus.OFFLINE
    assert not controller.authorized
    feed(_meta())
    assert controller.status is ModemPowerStatus.CAPABILITY_PENDING
    assert not controller.authorized
    feed(build_frame(CmdType.PROFILE_SEMANTICS, bytes([table_ver, 0, 0, 0])))
    assert not controller.authorized
    feed(_capability(False, table_ver=table_ver))
    assert controller.status is ModemPowerStatus.UNSUPPORTED
    assert not controller.authorized
    feed(_capability(True, table_ver=table_ver))
    assert controller.status is ModemPowerStatus.READY
    assert controller.authorized

    for action, level, expected in (
        (ModemPowerAction.RESET, "1", ModemPowerStatus.RESET_COMPLETE),
        (ModemPowerAction.POWER_ON, "1", ModemPowerStatus.POWER_ON_CONFIRMED),
        (ModemPowerAction.POWER_OFF, "0", ModemPowerStatus.POWER_OFF_CONFIRMED),
    ):
        scope = controller.capture_scope()
        assert scope is not None
        previous = len(commands())
        assert controller.request(action, scope)
        assert controller.status is ModemPowerStatus.SENT
        assert len(commands()) == previous + 1
        endpoint, wire_action, request = commands()[-1]
        assert (endpoint, wire_action) == (_ENDPOINT, action.value)
        assert controller.capture_scope() is None
        assert controller.authorized
        assert binding.runtime.operation_gate.state is RuntimeOperationGateState.MUTATING

        feed(_ack(request ^ 0xFFFFFFFF, action, "DONE", level))
        feed(build_frame(CmdType.COMMAND_RESPONSE, b"\0OTA_END=VERIFIED"))
        assert controller.status is ModemPowerStatus.SENT
        if action is ModemPowerAction.RESET:
            feed(_ack(request, action, "LOW", "0"))
            assert controller.status is ModemPowerStatus.RESET_LOW
            assert binding.runtime.operation_gate.state is RuntimeOperationGateState.MUTATING
        feed(_ack(request, action, "DONE", level))
        assert controller.status is expected
        assert controller.authorized
        assert binding.runtime.operation_gate.state is RuntimeOperationGateState.IDLE
        feed(_ack(request, ModemPowerAction.RESET, "LOW", "0"))
        assert controller.status is expected


def test_stale_session_requires_new_metadata_and_live_capability(modem) -> None:
    controller, binding, _, feed, commands = modem
    feed(_meta())
    feed(_capability(True))
    scope = controller.capture_scope()
    assert scope is not None and controller.request(ModemPowerAction.RESET, scope)
    _, _, request = commands()[-1]
    runtime = binding.runtime
    runtime.refresh_presence(now_monotonic=time.monotonic() + 100.0)
    assert controller.status is ModemPowerStatus.RESULT_UNKNOWN
    assert not controller.authorized
    assert runtime.operation_gate.state is RuntimeOperationGateState.IDLE

    feed(_ack(request, ModemPowerAction.RESET, "DONE", "1"))
    feed(_capability(True))
    assert controller.capture_scope() is None
    assert not controller.authorized
    feed(_meta())
    assert controller.capture_scope() is None
    assert not controller.authorized
    feed(_capability(True))
    live_scope = controller.capture_scope()
    assert live_scope is not None and live_scope != scope
    assert controller.authorized
    assert not controller.request(ModemPowerAction.RESET, scope)
    assert len(commands()) == 1


def test_firmware_identity_and_other_transactions_block_modem_send(modem) -> None:
    controller, binding, _, feed, commands = modem
    feed(_meta())
    feed(_capability(True))
    scope = controller.capture_scope()
    assert scope is not None

    gateway = binding.new_operation_gateway()
    owner = object()
    assert gateway.try_acquire_operation(owner, purpose="ota-test")
    assert controller.status is ModemPowerStatus.BUSY
    assert controller.authorized
    assert not controller.request(ModemPowerAction.POWER_OFF, scope)
    assert commands() == []
    assert gateway.release_operation(owner)

    recorder = gateway.acquire_recorder(owner, kind=SessionRecorderKind.CUSTOMER_RECORDING)
    assert recorder is not None
    assert controller.capture_scope() == scope
    assert controller.status is ModemPowerStatus.READY and controller.authorized
    assert controller.request(ModemPowerAction.POWER_OFF, scope)
    _, action, request = commands()[-1]
    assert action == ModemPowerAction.POWER_OFF.value
    feed(_ack(request, ModemPowerAction.POWER_OFF, "DONE", "0"))
    assert controller.status is ModemPowerStatus.POWER_OFF_CONFIRMED
    assert recorder.release()

    feed(_meta(firmware="0.0.134_beta"))
    assert controller.capture_scope() is None
    assert not controller.authorized
    assert not controller.request(ModemPowerAction.POWER_OFF, scope)
    assert len(commands()) == 1


@pytest.mark.parametrize(
    ("model", "authorized"),
    [
        ("afd01b2", True),
        ("afd01c", True),
        ("afd01d", True),
        ("ufd45", False),
        ("afd01a", False),
        ("afd01", False),
        ("unknown", False),
    ],
)
def test_modem_authorization_requires_a_supported_identity(
    modem, model: str, authorized: bool
) -> None:
    controller, _, _, feed, _ = modem
    feed(_meta(model=model))
    feed(_capability(True))
    assert controller.authorized is authorized
    assert (controller.capture_scope() is not None) is authorized


@pytest.mark.parametrize("model,serial", [(b"AFD01C", b"SN-CONFLICT"), (b"AFD01D", b"SN-M77")])
def test_modem_authorization_revoked_by_conflicting_product_identity(
    modem, model: bytes, serial: bytes
) -> None:
    controller, binding, _, feed, _ = modem
    feed(_meta())
    feed(_capability(True))
    assert controller.authorized
    observed = []
    controller.changed.connect(lambda: observed.append(controller.authorized))

    identity = struct.pack("<BII", 1, 100, 0x13)
    identity += bytes([len(model)]) + model + bytes([len(serial)]) + serial
    identity += b"\x00\x00\x08"
    feed(build_frame(CmdType.SERVICE_IDENTITY, identity))
    assert binding.runtime.debug_capability(MODEM_POWER_CAPABILITY) is True
    assert controller.capture_scope() is None
    assert observed and observed[-1] is False


def test_confirmed_result_expires_with_the_presence_scope(modem) -> None:
    controller, binding, _, feed, commands = modem
    feed(_meta())
    feed(_capability(True))
    scope = controller.capture_scope()
    assert scope is not None and controller.request(ModemPowerAction.POWER_ON, scope)
    _, _, request = commands()[-1]
    feed(_ack(request, ModemPowerAction.POWER_ON, "DONE", "1"))
    assert controller.status is ModemPowerStatus.POWER_ON_CONFIRMED
    binding.runtime.refresh_presence(now_monotonic=time.monotonic() + 100.0)
    assert controller.status is ModemPowerStatus.OFFLINE
    feed(_meta())
    feed(_capability(True))
    assert controller.status is ModemPowerStatus.READY


def test_rejection_send_failure_and_timeout_release_the_lease(modem, monkeypatch) -> None:
    controller, binding, broker, feed, commands = modem
    feed(_meta())
    feed(_capability(True))
    scope = controller.capture_scope()
    assert scope is not None
    send_to = broker.send_to
    monkeypatch.setattr(broker, "send_to", lambda _endpoint, _data: False)
    assert not controller.request(ModemPowerAction.POWER_OFF, scope)
    assert controller.status is ModemPowerStatus.SEND_FAILED
    assert binding.runtime.operation_gate.state is RuntimeOperationGateState.IDLE
    monkeypatch.setattr(broker, "send_to", send_to)

    assert controller.request(ModemPowerAction.POWER_OFF, scope)
    _, _, request = commands()[-1]
    feed(_ack(request, ModemPowerAction.POWER_OFF, "REJECTED", "?", RespCode.BUSY))
    assert controller.status is ModemPowerStatus.BUSY
    assert binding.runtime.operation_gate.state is RuntimeOperationGateState.IDLE
    assert controller.request(ModemPowerAction.POWER_OFF, scope)
    _, _, request = commands()[-1]
    controller._on_timeout()
    feed(_ack(request, ModemPowerAction.POWER_OFF, "DONE", "0"))
    assert controller.status is ModemPowerStatus.RESULT_UNKNOWN
    assert binding.runtime.operation_gate.state is RuntimeOperationGateState.IDLE
