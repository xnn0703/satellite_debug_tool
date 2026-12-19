"""SDB v3 的 MS 同步样本。每个文件的写线程独占上下文序号。"""
from __future__ import annotations

import json
import struct
import zlib

from satellite_debug_tool.core.production.fixture_telemetry import FIXTURE_ATTITUDE_SCHEMA, FixtureAttitudeSource

SOURCES = (FixtureAttitudeSource.MS6222_RELATIVE.value, FixtureAttitudeSource.MS6222_TRUE_HEADING.value)
_IDENTITY = ("fixture_profile_id", "fixture_profile_sha256", "calibration_id", "control_session_id")
_ANGLES = ("roll_deg", "pitch_deg", "yaw_deg")
_QUALITY = ("gnss_state", "fix_type", "ekf_state", "roll_std_deg", "pitch_std_deg", "yaw_std_deg")
_CONTEXT = struct.Struct("<BI")
_SAMPLE = struct.Struct("<BIBHQQ3d3I3dHH")
_CRC = struct.Struct("<I")


def _checked(data: bytes) -> bytes:
    return data + _CRC.pack(zlib.crc32(data))


def freeze_sample(event: dict) -> tuple[tuple[str, ...], bytes]:
    identity = tuple(event[key] for key in _IDENTITY)
    quality = dict(event["quality"])
    fields = [event[key] for key in _ANGLES] + [quality.pop(key, None) for key in _QUALITY]
    flags = sum(1 << i for i, value in enumerate(fields) if value is not None)
    sample_id = event["sample_id"].encode()
    reason = event["invalid_reason"].encode()
    extra = json.dumps(quality, separators=(",", ":")).encode() if quality else b""
    fixed = _SAMPLE.pack(1, 0, SOURCES.index(event["source"]), flags | int(event["valid"]) << 9,
                         event["host_monotonic_ns"], event["host_wall_time_ns"],
                         *(0 if v is None else v for v in fields), len(sample_id), len(reason))
    return identity, fixed + sample_id + reason + extra


class MsContext:
    def __init__(self) -> None:
        self.identity: tuple[str, ...] = ()
        self.sequence = 0

    def encode(self, frozen: tuple[tuple[str, ...], bytes]) -> tuple[bytes | None, bytes]:
        identity, data = frozen
        context = None
        if self.identity != identity:
            self.sequence += 1
            self.identity = identity
            context = _checked(_CONTEXT.pack(1, self.sequence) + json.dumps(identity, ensure_ascii=False).encode())
        return context, _checked(_CONTEXT.pack(1, self.sequence) + data[_CONTEXT.size:])

    def decode(self, payload: bytes, *, context: bool) -> dict | None:
        data = payload[:-4]
        if len(data) < _CONTEXT.size or zlib.crc32(data) != _CRC.unpack(payload[-4:])[0]:
            raise ValueError("MS record checksum or length mismatch")
        version, number = _CONTEXT.unpack_from(data)
        if version != 1:
            raise ValueError("unsupported MS record version")
        if context:
            values = json.loads(data[_CONTEXT.size:])
            if (number != self.sequence + 1 or not isinstance(values, list)
                    or len(values) != len(_IDENTITY) or not all(isinstance(v, str) for v in values)):
                raise ValueError("invalid MS context")
            self.identity, self.sequence = tuple(values), number
            return None
        if not self.identity or self.sequence != number or len(data) < _SAMPLE.size:
            raise ValueError("invalid MS sample length or context reference")
        _, _, source, flags, mono, wall, *values, size, length = _SAMPLE.unpack_from(data)
        end = _SAMPLE.size + size
        if end + length > len(data) or source >= len(SOURCES) or flags >= 1024:
            raise ValueError("invalid MS sample fields")
        quality = json.loads(data[end + length:]) if end + length < len(data) else {}
        if not isinstance(quality, dict):
            raise ValueError("invalid MS quality")
        quality.update((key, values[i]) for i, key in enumerate(_QUALITY, 3) if flags & (1 << i))
        return dict(schema=FIXTURE_ATTITUDE_SCHEMA, source=SOURCES[source],
                    sample_id=data[_SAMPLE.size:end].decode(), invalid_reason=data[end:end + length].decode(),
                    host_monotonic_ns=mono, host_wall_time_ns=wall, valid=bool(flags & 512), quality=quality,
                    **dict(zip(_IDENTITY, self.identity)),
                    **{key: values[i] if flags & (1 << i) else None for i, key in enumerate(_ANGLES)})
