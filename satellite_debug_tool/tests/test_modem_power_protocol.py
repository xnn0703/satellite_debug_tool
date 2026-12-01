"""MODEM_POWER 请求、响应和能力声明的 DEBUG v2 线协议回归。"""

from __future__ import annotations

import pytest

from satellite_debug_tool.core.protocol import (
    CmdType,
    CodecError,
    CommandResponse,
    FrameReceiverV2,
    MODEM_POWER_CAPABILITY,
    ModemPowerAction,
    ModemPowerPhase,
    ModemPowerResponse,
    ProfileSemanticCapabilityEntry,
    RespCode,
    build_frame,
    build_modem_power,
    decode_profile_semantics,
    parse_modem_power_response,
)


def test_modem_power_request_fixed_envelope_and_little_endian_id() -> None:
    request_id = 0x89ABCDEF
    frame = build_modem_power(ModemPowerAction.RESET, request_id)
    assert frame == bytes.fromhex("AA 55 0D 03 06 00 14 01 EF CD AB 89 1B A3 EE")
    assert build_modem_power(ModemPowerAction.POWER_ON, 1)[6:12] == bytes.fromhex("14 02 01 00 00 00")
    assert build_modem_power(ModemPowerAction.POWER_OFF, 0xFFFFFFFF)[6:12] == bytes.fromhex("14 03 FF FF FF FF")


@pytest.mark.parametrize("action", [0, 4, 256, True, 1.0, "1"])
def test_modem_power_request_rejects_undefined_actions(action: int) -> None:
    with pytest.raises(CodecError, match="unknown action"):
        build_modem_power(action, 7)


@pytest.mark.parametrize("request_id", [0, -1, 0x100000000, True, 1.0, "1"])
def test_modem_power_request_rejects_invalid_request_ids(request_id: int) -> None:
    with pytest.raises(CodecError, match="nonzero u32"):
        build_modem_power(ModemPowerAction.RESET, request_id)


@pytest.mark.parametrize(("code", "message", "action", "phase", "gpio"), [
    (0, b"1,LOW,0", ModemPowerAction.RESET, ModemPowerPhase.LOW, 0),
    (0, b"1,DONE,1", ModemPowerAction.RESET, ModemPowerPhase.DONE, 1),
    (0, b"2,DONE,1", ModemPowerAction.POWER_ON, ModemPowerPhase.DONE, 1),
    (0, b"3,DONE,0", ModemPowerAction.POWER_OFF, ModemPowerPhase.DONE, 0),
    (2, b"2,REJECTED,?", ModemPowerAction.POWER_ON, ModemPowerPhase.REJECTED, None),
    (3, b"3,REJECTED,?", ModemPowerAction.POWER_OFF, ModemPowerPhase.REJECTED, None),
    (5, b"1,REJECTED,?", ModemPowerAction.RESET, ModemPowerPhase.REJECTED, None),
    (6, b"1,REJECTED,?", ModemPowerAction.RESET, ModemPowerPhase.REJECTED, None),
    (4, b"1,FAILED,1", ModemPowerAction.RESET, ModemPowerPhase.FAILED, 1),
    (4, b"1,FAILED,0", ModemPowerAction.RESET, ModemPowerPhase.FAILED, 0),
    (4, b"2,FAILED,0", ModemPowerAction.POWER_ON, ModemPowerPhase.FAILED, 0),
    (4, b"3,FAILED,1", ModemPowerAction.POWER_OFF, ModemPowerPhase.FAILED, 1),
    (4, b"3,FAILED,?", ModemPowerAction.POWER_OFF, ModemPowerPhase.FAILED, None),
])
def test_modem_power_response_matches_phase_and_gpio_contract(
    code: int, message: bytes, action: ModemPowerAction, phase: ModemPowerPhase, gpio: int | None,
) -> None:
    receiver = FrameReceiverV2()
    wire = build_frame(CmdType.COMMAND_RESPONSE, bytes([code]) + b"MODEM_POWER=89ABCDEF," + message)
    assert receiver.feed(wire[:12]) == []
    response, = receiver.feed(wire[12:])
    assert isinstance(response, CommandResponse)
    assert parse_modem_power_response(response) == ModemPowerResponse(0x89ABCDEF, action, phase, gpio, RespCode(code))


@pytest.mark.parametrize(("code", "message"), [
    (0, b"OK"),
    (0, b"PARA_SET=example"),
    (0, b"MODEM_POWER=00000000,1,DONE,1"),
    (0, b"MODEM_POWER=89abcdef,1,DONE,1"),
    (0, b"MODEM_POWER=89ABCDE,1,DONE,1"),
    (0, b"MODEM_POWER=89ABCDEF,01,DONE,1"),
    (2, b"MODEM_POWER=89ABCDEF,4,REJECTED,?"),
    (0, b"MODEM_POWER=89ABCDEF,1,done,1"),
    (0, b"MODEM_POWER=89ABCDEF,1,DONE,1\n"),
    (0, b"MODEM_POWER=89ABCDEF,1,DONE,1\x00"),
    (0, b"MODEM_POWER=89ABCDEF,1,DONE,1\xff"),
    (0, b"MODEM_POWER=89ABCDEF,1,DONE,1,extra"),
    (0, b"MODEM_POWER=89ABCDEF,2,LOW,0"),
    (0, b"MODEM_POWER=89ABCDEF,1,LOW,1"),
    (0, b"MODEM_POWER=89ABCDEF,1,DONE,0"),
    (0, b"MODEM_POWER=89ABCDEF,3,DONE,?"),
    (3, b"MODEM_POWER=89ABCDEF,1,DONE,1"),
    (0, b"MODEM_POWER=89ABCDEF,1,REJECTED,?"),
    (3, b"MODEM_POWER=89ABCDEF,2,REJECTED,0"),
    (7, b"MODEM_POWER=89ABCDEF,2,REJECTED,?"),
    (3, b"MODEM_POWER=89ABCDEF,1,FAILED,?"),
    (4, b"MODEM_POWER=89ABCDEF,2,FAILED,1"),
    (255, b"MODEM_POWER=89ABCDEF,1,FAILED,?"),
])
def test_invalid_or_unrelated_command_response_cannot_confirm_modem_power(code: int, message: bytes) -> None:
    response, = FrameReceiverV2().feed(build_frame(CmdType.COMMAND_RESPONSE, bytes([code]) + message))
    assert isinstance(response, CommandResponse)
    assert parse_modem_power_response(response) is None


def _profile_capability_payload(*values: int) -> bytes:
    name = b"modem_power_control"
    entries = b"".join(bytes([len(name)]) + name + bytes([value]) for value in values)
    return bytes([1, 0, 0, len(values)]) + entries


@pytest.mark.parametrize("supported", [True, False])
def test_profile_semantics_modem_power_capability_uses_explicit_boolean(supported: bool) -> None:
    wire = build_frame(CmdType.PROFILE_SEMANTICS, _profile_capability_payload(int(supported)))
    report, = FrameReceiverV2().feed(wire)
    assert report.capabilities == [ProfileSemanticCapabilityEntry(MODEM_POWER_CAPABILITY, supported)]


@pytest.mark.parametrize("values", [(2,), (0, 1), (1, 1)])
def test_profile_semantics_rejects_ambiguous_modem_power_capability(values: tuple[int, ...]) -> None:
    with pytest.raises(CodecError, match="invalid MODEM_POWER capability"):
        decode_profile_semantics(_profile_capability_payload(*values))
