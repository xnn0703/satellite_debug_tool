"""设备授时的线格式、时效与设备身份隔离。"""

from dataclasses import replace
import struct

import pytest

from satellite_debug_tool.core.product import Availability, ProductServiceStore
from satellite_debug_tool.core.protocol import (
    CmdType, CodecError, DeviceTimeState, FrameReceiverV2, SERVICE_CAPABILITY_DEVICE_TIME,
    ServiceCapabilities, ServiceDeviceTime, ServiceIdentity, build_frame, decode_service_device_time,
)


def _identity(model: str) -> ServiceIdentity:
    return ServiceIdentity(1, 100, 0x17, model, "SN1", "0.0.139", "", 11 if model == "UFD45" else 8)


_CAPS = ServiceCapabilities(1, 101, SERVICE_CAPABILITY_DEVICE_TIME, 0, 0, 0, 0, 0, 0, 0)
_REPORT = ServiceDeviceTime(1, 102, DeviceTimeState.SYNCHRONIZED, 0x12345678, -120)


def test_device_time_firmware_vector() -> None:
    # 与固件 sys_time_contract 的负偏移样例逐字节一致。
    payload = bytes.fromhex("01 67 45 23 01 01 78 56 34 12 88 ff")
    assert CmdType.SERVICE_DEVICE_TIME == 0x38
    assert SERVICE_CAPABILITY_DEVICE_TIME == 1 << 15
    receiver = FrameReceiverV2()
    assert receiver.feed(build_frame(0x38, payload)) == [replace(_REPORT, timestamp=0x01234567)]


@pytest.mark.parametrize("payload", [
    b"", bytes(11), bytes(13),
    *(struct.pack("<BIBIh", schema, 100, state, utc, offset)
      for schema, state, utc, offset in (
          (2, 1, 1, 0), (1, 4, 1, 0), (1, 1, 0, 0), (1, 2, 1, -721),
          (1, 1, 1, 841), (1, 0, 1, 0), (1, 3, 0, 1),
      )),
])
def test_device_time_rejects_malformed_payload(payload: bytes) -> None:
    with pytest.raises(CodecError):
        decode_service_device_time(payload)


@pytest.mark.parametrize("model", ["AFD01", "AFD01A", "AFD01B2", "AFD01C", "AFD01D", "UFD45"])
def test_device_time_is_scoped_to_identity_capabilities_and_epoch(model: str) -> None:
    store = ProductServiceStore()
    identity = _identity(model)
    store.feed(identity)
    assert store.snapshot().device_time.availability == Availability.PENDING
    store.feed(replace(_CAPS, valid_mask=0xFF))
    assert store.snapshot().device_time.availability == Availability.UNSUPPORTED
    assert not store.feed(_REPORT)
    store.feed(_CAPS)
    assert store.feed(_REPORT, received_monotonic=10)
    assert not store.feed(_REPORT, received_monotonic=12)
    assert not store.feed(replace(_REPORT, timestamp=101), received_monotonic=12)
    assert store.snapshot(now_monotonic=12.999).device_time.availability == Availability.VALID
    stale = store.snapshot(now_monotonic=13).device_time
    assert stale.availability == Availability.STALE and stale.value == _REPORT
    assert store.feed(replace(_REPORT, timestamp=103))
    assert store.snapshot().device_time.availability == Availability.VALID
    store.invalidate_presence_reports()
    assert store.snapshot().device_time.availability == Availability.PENDING
    store.feed(_CAPS)
    assert not store.feed(_REPORT)
    store.feed(identity)
    assert store.feed(_REPORT)
    store.begin_telemetry_epoch()
    assert store.snapshot().device_time.availability == Availability.PENDING
    assert store.feed(replace(_REPORT, timestamp=0xFFFFFFFE))
    assert store.feed(replace(_REPORT, timestamp=1))
    store.feed(replace(identity, serial_number="SN2"))
    assert store.snapshot().device_time.availability == Availability.PENDING
    assert not store.feed(_REPORT)
    store.feed(_CAPS)
    assert store.feed(_REPORT)
    store.feed(replace(_CAPS, valid_mask=0xFF))
    store.feed(_CAPS)
    assert store.snapshot().device_time.value is None
    store.clear()
    assert store.snapshot().device_time is None


@pytest.mark.parametrize("model", ["ESA01", "unknown"])
def test_other_products_keep_original_layout(model: str) -> None:
    store = ProductServiceStore()
    store.feed(replace(_identity(model), protocol_version=6))
    store.feed(_CAPS)
    assert not store.feed(_REPORT)
    assert store.snapshot().device_time is None
