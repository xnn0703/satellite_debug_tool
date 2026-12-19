"""夹具高频证据格式 v1。小端，流头后为类型、长度和载荷，文件摘要由会话清单保存。"""
from __future__ import annotations

from contextlib import ExitStack
import hashlib
import json
import math
from pathlib import Path
import struct
from typing import BinaryIO, Callable, Iterator

from ..motion_platform.lingjing_protocol import parse_feedback_frame
from ..motion_platform.models import MotionCommandEvent, PlatformPose, TrajectoryPointTiming
from .fixture_analysis import TimedAttitude
from .ms6222_protocol import Ms6222FrameEnvelope, Ms6222GnssRecord, Ms6222InsRecord

MS = "ms6222.bin"
RAW = "ms6222.raw.bin"
COMMAND = "platform_commands.bin"
FEEDBACK = "platform_feedback.bin"
_HEADERS = {MS: b"MS62", COMMAND: b"MCMD", FEEDBACK: b"MFBK"}
_HEAD = struct.Struct("<BH")
_INS = struct.Struct("<QQBBHIHBIII3d")
_GNSS = struct.Struct("<QQBBHIBB3d")
_OTHER = struct.Struct("<QQBBHI")
_CMD = struct.Struct("<IQIiBBBHH")
_POSE = struct.Struct("<6d")
_TIMING = struct.Struct("<i4Q")
_HOLD = struct.Struct("<Q3d")
_FB = struct.Struct("<IQQIq68s")


def _write(file: BinaryIO, data: bytes) -> None:
    if file.write(data) != len(data):
        raise OSError("short fixture evidence write")


def _rows(folder: Path, name: str) -> Iterator[tuple[int, bytes]]:
    with (folder / name).open("rb") as stream:
        if stream.read(6) != _HEADERS[name] + b"\x01L":
            raise ValueError(f"unsupported {name} version or byte order")
        while header := stream.read(_HEAD.size):
            if len(header) != _HEAD.size:
                raise ValueError(f"truncated {name} record header")
            kind, size = _HEAD.unpack(header)
            data = stream.read(size)
            if len(data) != size:
                raise ValueError(f"truncated {name} record")
            yield kind, data


class BinaryEvidence:
    """仅在会话已有文件线程中操作流和顺序号。"""

    def __init__(self, folder: Path, raw_enabled: bool) -> None:
        self.folder = folder
        self.raw_enabled = raw_enabled
        self._streams: dict[str, BinaryIO] = {}
        self.counts = dict(ins=0, usable=0, gnss=0, other=0, commands=0, feedback=0, holds=0)
        self.raw_bytes = 0
        self.segments: list[dict] = []

    def completeness_error(self) -> str:
        if self.raw_enabled and self.raw_bytes == 0 and any(
            self.counts[key] for key in ("ins", "gnss", "other")
        ):
            return "MS-6222 serial evidence is empty"
        return ""

    def metadata(self) -> dict:
        return {"version": 1, "raw_enabled": self.raw_enabled, "raw_bytes": self.raw_bytes,
                "segments": self.segments, "counts": self.counts}

    def open(self, stack: ExitStack, *, motion: bool) -> None:
        names = [MS]
        if motion:
            names.extend((COMMAND, FEEDBACK))
        if self.raw_enabled:
            names.append(RAW)
        for name in names:
            stream = stack.enter_context((self.folder / name).open("wb", buffering=65536))
            self._streams[name] = stream
            if name != RAW:
                _write(stream, _HEADERS[name] + b"\x01L")

    def flush(self) -> None:
        for stream in self._streams.values():
            stream.flush()

    def _row(self, name: str, kind: int, data: bytes) -> None:
        _write(self._streams[name], _HEAD.pack(kind, len(data)) + data)

    def raw(self, segment: str, stamp: int, chunk: bytes) -> None:
        if not self.segments or self.segments[-1]["connection"] != segment:
            self.segments.append(dict(connection=segment, offset=self.raw_bytes, monotonic_ns=stamp))
        _write(self._streams[RAW], chunk)
        self.raw_bytes += len(chunk)

    def frame(self, frame: Ms6222FrameEnvelope, eligible: bool | None = None) -> None:
        record = frame.record
        flags = int(frame.crc_valid) | int(frame.valid) << 1
        stamp = (frame.host_monotonic_ns, frame.host_wall_time_ns, frame.protocol_version)
        if frame.valid and isinstance(record, Ms6222InsRecord):
            angles = (record.roll_deg, record.pitch_deg, record.yaw_deg)
            valid = record.gnss_state in {1, 3} and all(map(math.isfinite, angles))
            usable = valid and eligible is not False
            self._row(MS, 1, _INS.pack(*stamp, flags | int(valid) << 2 | int(usable) << 3,
                      record.gps_week, record.gps_ms, record.message_sequence, record.time_state,
                      record.gnss_state, record.fix_type, record.ekf_state, *angles))
            self.counts["ins"] += 1
            self.counts["usable"] += int(usable)
        elif frame.valid and isinstance(record, Ms6222GnssRecord):
            self._row(MS, 2, _GNSS.pack(*stamp, flags, record.gps_week, record.gps_ms, record.time_state,
                      record.fix_sign, record.latitude_deg, record.longitude_deg, record.altitude_m))
            self.counts["gnss"] += 1
        else:
            details = json.dumps([frame.frame_type.value, frame.error], ensure_ascii=False).encode()
            self._row(MS, 3, _OTHER.pack(*stamp, flags, getattr(record, "gps_week", 0),
                                         getattr(record, "gps_ms", 0)) + details)
            self.counts["other"] += 1

    def command(self, event: MotionCommandEvent) -> None:
        action = event.action.encode()
        timing = event.timing
        mode = timing.mode.encode() if timing else b""
        sequence = self.counts["commands"] + 1
        data = _CMD.pack(sequence, event.monotonic_ns, event.generation,
                         -1 if event.duration_ms is None else event.duration_ms,
                         event.target_eligible, event.target_pose is not None, len(mode), len(action),
                         len(event.raw_command))
        if event.target_pose:
            data += _POSE.pack(*event.target_pose.as_tuple())
        if timing:
            data += _TIMING.pack(timing.point_index, timing.deadline_ns, timing.wake_ns,
                                 timing.send_start_ns, timing.parent_received_ns)
        self._row(COMMAND, 1, data + mode + action + event.raw_command)
        self.counts["commands"] = sequence

    def hold(self, point: TimedAttitude) -> None:
        self._row(COMMAND, 2, _HOLD.pack(point.monotonic_ns, *point.values()))
        self.counts["holds"] += 1

    def feedback(self, payload: dict, wall: int) -> None:
        sequence = self.counts["feedback"] + 1
        raw = payload["raw"]
        if len(raw) != 68:
            raise ValueError("invalid controller feedback length")
        interval = payload["interval_ns"]
        self._row(FEEDBACK, 1, _FB.pack(sequence, payload["received_ns"], wall, payload["generation"],
                                        -1 if interval is None else interval, raw))
        self.counts["feedback"] = sequence


def iter_ms(folder: Path) -> Iterator[dict]:
    for kind, data in _rows(folder, MS):
        if kind == 1 and len(data) == _INS.size:
            mono, wall, version, flags, week, ms, seq, state, gnss, fix, ekf, r, p, y = _INS.unpack(data)
            row = dict(frame_type="inspvaxb", message_sequence=seq, time_state=state, gnss_state=gnss,
                       fix_type=fix, ekf_state=ekf, roll_deg=r, pitch_deg=p, yaw_deg=y,
                       attitude_valid=bool(flags & 4), usable=bool(flags & 8))
        elif kind == 2 and len(data) == _GNSS.size:
            mono, wall, version, flags, week, ms, state, fix, lat, lon, height = _GNSS.unpack(data)
            row = dict(frame_type="gnss", time_state=state, fix_sign=fix,
                       latitude_deg=lat, longitude_deg=lon, altitude_m=height)
        elif kind == 3 and len(data) > _OTHER.size:
            mono, wall, version, flags, week, ms = _OTHER.unpack_from(data)
            name, reason = json.loads(data[_OTHER.size:])
            row = dict(frame_type=name, error=reason)
            if not flags & 2:
                week = ms = None
        else:
            raise ValueError("invalid MS record type or length")
        yield dict(row, host_monotonic_ns=mono, host_wall_time_ns=wall, protocol_version=version,
                   gps_week=week, gps_ms=ms, crc_valid=bool(flags & 1), valid=bool(flags & 2))


def iter_commands(folder: Path) -> Iterator[MotionCommandEvent | TimedAttitude]:
    sequence = 0
    for kind, data in _rows(folder, COMMAND):
        if kind == 2 and len(data) == _HOLD.size:
            yield TimedAttitude(*_HOLD.unpack(data))
            continue
        if kind != 1 or len(data) < _CMD.size:
            raise ValueError("invalid motion command record")
        seq, stamp, generation, duration, eligible, pose, m, a, n = _CMD.unpack_from(data)
        sequence += 1
        size = _CMD.size + pose * _POSE.size + bool(m) * _TIMING.size
        if seq != sequence or pose > 1 or eligible > 1 or not n or len(data) != size + m + a + n:
            raise ValueError("invalid motion command sequence or length")
        target = PlatformPose(*_POSE.unpack_from(data, _CMD.size)) if pose else None
        timing = TrajectoryPointTiming(data[size:size+m].decode(), *_TIMING.unpack_from(
            data, size - _TIMING.size)) if m else None
        raw = data[-n:]
        pulses = struct.unpack_from("<6i", raw, 7) if len(raw) == 33 and raw[4] == 0xc0 else ()
        yield MotionCommandEvent(data[size+m:size+m+a].decode(), raw, target, pulses,
                                 None if duration == -1 else duration, stamp, generation, timing, bool(eligible))


def iter_feedback(folder: Path) -> Iterator[dict]:
    for index, (kind, data) in enumerate(_rows(folder, FEEDBACK), 1):
        if kind != 1 or len(data) != _FB.size:
            raise ValueError("invalid motion feedback record")
        sequence, mono, wall, generation, interval, raw = _FB.unpack(data)
        if sequence != index:
            raise ValueError("invalid feedback sequence")
        yield dict(sequence=index, received_ns=mono, host_wall_time_ns=wall, generation=generation,
                   interval_ns=None if interval < 0 else interval, raw=raw, feedback=parse_feedback_frame(raw))


def verify_session(folder: Path, *, cancelled: Callable[[], bool] = lambda: False,
                   require_reference: bool = False) -> dict:
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("schema_version") != 2 or manifest.get("status") != "complete":
        raise ValueError("unsupported or incomplete fixture session")
    binary = manifest["binary"]
    if binary["version"] != 1 or type(binary["raw_enabled"]) is not bool:
        raise ValueError("unsupported fixture binary version")
    hashes = manifest.get("file_sha256", manifest.get("files"))
    required = {MS, "summary.json"}
    if manifest["schema"] == "satellite.fixture-session":
        required.update({COMMAND, FEEDBACK, "fixture_profile.json", "motion_config.json"})
    elif manifest["schema"] != "satellite.ms6222-debug-session":
        raise ValueError("unknown fixture schema")
    if binary["raw_enabled"]:
        required.add(RAW)
    if not required.issubset(hashes):
        raise ValueError("missing fixture evidence digest")
    for name, expected in hashes.items():
        path = folder / name
        if Path(name).name != name or path.is_symlink():
            raise ValueError("invalid fixture evidence path")
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                if cancelled():
                    raise InterruptedError
                digest.update(chunk)
        if digest.hexdigest() != expected:
            raise ValueError(f"fixture SHA-256 mismatch: {name}")
    summary = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
    if (summary["binary"] != binary or summary["status"] != "complete" or summary["writer_error"]
            or summary["session_id"] != manifest["session_id"] or summary["schema_version"] != 2):
        raise ValueError("inconsistent fixture summary")
    if binary["raw_enabled"] and (folder / RAW).stat().st_size != binary["raw_bytes"]:
        raise ValueError("MS raw byte count mismatch")
    if binary["raw_enabled"] and binary["counts"]["ins"] and not binary["raw_bytes"]:
        raise ValueError("MS raw data is empty")
    if require_reference and binary["counts"]["usable"] <= 0:
        raise ValueError("missing usable MS attitude")
    return manifest
