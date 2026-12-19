"""Crash-tolerant engineering session recording for fixture diagnostics."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timezone
from enum import Enum
import csv
import hashlib
import json
import logging
from pathlib import Path
import queue
import threading
import time
from typing import Any, Mapping, Optional, Callable, Iterator
import uuid
import zipfile

from .fixture_analysis import (
    AttitudeComparison,
    FixtureCalibration,
    TimedAttitude,
    iter_attitude_comparisons,
)
from .fixture_binary import BinaryEvidence, iter_commands, iter_ms, verify_session
from .fixture_profile import WorkstationFixtureProfile
from satellite_debug_tool.core.motion_platform import MotionCommandEvent
from .ms6222_protocol import Ms6222FrameEnvelope


class FixtureSessionError(RuntimeError):
    pass


class FixtureSessionConclusion(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    INCONCLUSIVE = "INCONCLUSIVE"


@dataclass(frozen=True)
class FixtureSessionResult:
    session_id: str
    session_dir: Path
    status: str
    conclusion: FixtureSessionConclusion
    file_hashes: Mapping[str, str]


class FixtureSessionRecorder:
    """Append-only recorder with one dedicated file-writer thread."""

    DEFAULT_QUEUE_SIZE = 8192
    STREAM_FLUSH_INTERVAL_S = 0.25
    HASH_CHUNK_SIZE = 1024 * 1024

    def __init__(
        self,
        profile: WorkstationFixtureProfile,
        *,
        operator: str = "",
        root: Optional[Path] = None,
        session_id: Optional[str] = None,
        raw_enabled: bool = False,
        queue_size: int = DEFAULT_QUEUE_SIZE,
    ) -> None:
        profile.validate()
        if int(queue_size) <= 0:
            raise FixtureSessionError("fixture evidence queue size must be positive")
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        self.session_id = session_id or f"{timestamp}-{uuid.uuid4().hex[:8]}"
        self.root = root or (Path.home() / ".satellite_debug_tool" / "fixture_sessions")
        self.session_dir = self.root / self.session_id
        self.binary = BinaryEvidence(self.session_dir, raw_enabled)
        self.profile = profile
        self.operator = str(operator)
        self._queue: queue.Queue[tuple[str, Any, int]] = queue.Queue(
            maxsize=int(queue_size)
        )
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._started = False
        self._closed = False
        self._writer_error = ""
        self._last_write_ns = 0
        self._peak_pending = 0
        self._max_queue_delay_ns = 0
        self._started_utc = datetime.now(timezone.utc).isoformat()
        self._comparison_settled = False
        self._boundaries: list[int] = []
        self._generation: int | None = None
        self._calibrations: list[dict] = []
        self._counts = {
            "commands": 0,
            "ms_frames": 0,
            "ms_valid": 0,
            "ms_invalid": 0,
            "targets": 0,
            "measurements": 0,
            "comparisons": 0,
            "events": 0,
            "platform_feedback": 0,
            "platform_events": 0,
            "platform_actions": 0,
        }

    def record_raw(self, segment: str, stamp: int, chunk: bytes) -> None:
        if self.binary.raw_enabled:
            self._enqueue("raw", (segment, stamp, chunk))

    @property
    def writer_error(self) -> str:
        return self._writer_error

    @property
    def queue_capacity(self) -> int:
        return self._queue.maxsize

    @property
    def pending_writes(self) -> int:
        return self._queue.qsize()

    def start(self) -> Path:
        if self._started:
            raise FixtureSessionError("fixture session recorder is already started")
        if self.session_dir.exists():
            raise FixtureSessionError("fixture session directory already exists")
        self.session_dir.mkdir(parents=True)
        (self.session_dir / "fixture_profile.json").write_text(
            json.dumps(
                self.profile.to_payload(include_hash=True),
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        (self.session_dir / "motion_config.json").write_text(
            json.dumps(
                asdict(self.profile.to_motion_config()),
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        self._write_manifest(status="incomplete", conclusion=FixtureSessionConclusion.INCONCLUSIVE)
        self._thread = threading.Thread(
            target=self._writer_main,
            name=f"fixture-rec-{self.session_id}",
            daemon=True,
        )
        self._started = True
        self._thread.start()
        if not self._ready.wait(timeout=5.0):
            raise FixtureSessionError("fixture session writer did not start")
        if self._writer_error:
            raise FixtureSessionError(self._writer_error)
        return self.session_dir

    def record(self, stream: str, event_type: str, payload: object) -> None:
        """接收运动平台组件的命令、反馈和状态证据。"""
        kind = {
            "feedback": "platform_feedback",
            "events": "platform_events",
            "commands": "commands",
            "actions": "platform_actions",
        }.get(str(stream))
        if kind is None:
            raise FixtureSessionError(f"unsupported motion evidence stream: {stream}")
        if kind == "commands":
            if not isinstance(payload, MotionCommandEvent):
                raise FixtureSessionError("expected motion command event")
            self._enqueue(kind, payload)
            if payload.target_eligible and payload.target_pose is not None:
                if self._generation is not None and self._generation != payload.generation:
                    self._boundaries.append(payload.monotonic_ns)
                self._generation = payload.generation
                self._counts["targets"] += 1
            elif payload.target_eligible:
                self._boundaries.append(payload.monotonic_ns)
        elif kind == "platform_feedback":
            self._enqueue(kind, (payload, time.time_ns()))
        else:
            self._enqueue(kind, {
                "host_monotonic_ns": time.monotonic_ns(), "host_wall_time_ns": time.time_ns(),
                "event_type": str(event_type), "payload": _evidence_json_value(payload),
            })
        self._counts[kind] += 1

    def record_ms_frame(self, envelope: Ms6222FrameEnvelope, *, eligible: bool | None = None) -> None:
        self._enqueue("ms", (envelope, eligible))
        self._counts["ms_frames"] += 1
        self._counts["ms_valid" if envelope.valid else "ms_invalid"] += 1

    def record_hold(self, target: TimedAttitude) -> None:
        self._enqueue("hold", target)

    def reference_boundary(self) -> None:
        self._boundaries.append(time.monotonic_ns())

    def set_calibration(self, calibration: FixtureCalibration, *, start_ns: int = 0) -> None:
        if calibration.coordinate_valid:
            self._calibrations.append(dict(start_ns=start_ns, calibration=calibration.to_payload(include_hash=True)))

    def freeze_comparison(self, max_target_gap_s: float) -> None:
        data = dict(algorithm="frd-quaternion/v1", clock="host_monotonic_ns", max_target_gap_s=max_target_gap_s,
                    boundaries=self._boundaries, intervals=self._calibrations)
        (self.session_dir / "comparison.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def flush(self, *, timeout_s: float = 10.0) -> None:
        """Wait until all evidence submitted before this call is durable."""
        if not self._started or self._closed:
            raise FixtureSessionError("fixture session recorder is not active")
        if self._writer_error:
            raise FixtureSessionError(self._writer_error)
        completed = threading.Event()
        try:
            self._queue.put(("flush", completed, time.monotonic_ns()), timeout=max(0.1, float(timeout_s)))
        except queue.Full as exc:
            self._set_writer_error("fixture evidence queue is full")
            raise FixtureSessionError(self._writer_error) from exc
        if not completed.wait(timeout=max(0.1, float(timeout_s))):
            self._set_writer_error("fixture evidence flush timed out")
            raise FixtureSessionError(self._writer_error)
        if self._writer_error:
            raise FixtureSessionError(self._writer_error)

    def generate_comparison_sample(
        self,
        *,
        calibration: FixtureCalibration,
        max_target_gap_s: float,
        max_samples: int = 120_000,
    ) -> tuple[AttitudeComparison, ...]:
        """Generate full comparison evidence while retaining a bounded metric sample."""
        if int(max_samples) <= 0:
            raise FixtureSessionError("comparison sample limit must be positive")
        self.flush()
        if not self._calibrations:
            self.set_calibration(calibration)
        self.freeze_comparison(max_target_gap_s)
        sampled: list[AttitudeComparison] = []
        stride = 1
        comparison_count = 0
        latest: Optional[AttitudeComparison] = None
        for comparison in _iter_binary_comparisons(self.session_dir):
            latest = comparison
            if comparison_count % stride == 0:
                sampled.append(comparison)
            comparison_count += 1
            if len(sampled) > int(max_samples):
                sampled = sampled[::2]
                stride *= 2
        self._counts["comparisons"] = comparison_count
        self._comparison_settled = True
        if latest is not None and (not sampled or sampled[-1] != latest):
            if len(sampled) >= int(max_samples):
                sampled[-1] = latest
            else:
                sampled.append(latest)
        return tuple(sampled)

    def record_event(
        self,
        event_type: str,
        message: str,
        *,
        monotonic_ns: Optional[int] = None,
        details: Optional[Mapping[str, Any]] = None,
    ) -> None:
        import time

        self._enqueue(
            "event",
            {
                "host_monotonic_ns": time.monotonic_ns()
                if monotonic_ns is None
                else int(monotonic_ns),
                "host_wall_time_ns": time.time_ns(),
                "event_type": str(event_type),
                "message": str(message),
                "details": dict(details or {}),
            },
        )
        self._counts["events"] += 1

    def complete(
        self,
        *,
        conclusion: FixtureSessionConclusion | str,
        notes: str,
        summary: Optional[Mapping[str, Any]] = None,
    ) -> FixtureSessionResult:
        return self._finish(
            status="complete",
            conclusion=FixtureSessionConclusion(conclusion),
            notes=notes,
            summary=summary,
        )

    def abort(
        self,
        *,
        reason: str,
        summary: Optional[Mapping[str, Any]] = None,
    ) -> FixtureSessionResult:
        payload = dict(summary or {})
        payload["abort_reason"] = str(reason)
        return self._finish(
            status="incomplete",
            conclusion=FixtureSessionConclusion.INCONCLUSIVE,
            notes=str(reason),
            summary=payload,
        )

    def _finish(
        self,
        *,
        status: str,
        conclusion: FixtureSessionConclusion,
        notes: str,
        summary: Optional[Mapping[str, Any]],
    ) -> FixtureSessionResult:
        if not self._started:
            raise FixtureSessionError("fixture session recorder is not started")
        if self._closed:
            raise FixtureSessionError("fixture session recorder is already closed")
        self._closed = True
        thread = self._thread
        if thread is not None and thread.is_alive():
            try:
                self._queue.put(("stop", None, time.monotonic_ns()), timeout=10.0)
            except queue.Full:
                self._set_writer_error("fixture evidence queue did not drain")
        if thread is not None:
            thread.join(timeout=10.0)
            if thread.is_alive():
                raise FixtureSessionError("fixture session writer did not stop")
        self._writer_error = self._writer_error or self.binary.completeness_error()
        if self._writer_error:
            status = "incomplete"
            conclusion = FixtureSessionConclusion.INCONCLUSIVE
        self._counts["measurements"] = self.binary.counts["ins"]
        summary_payload = {
            "schema": "satellite.fixture-session-summary",
            "schema_version": 2,
            "binary": self.binary.metadata(),
            "session_id": self.session_id,
            "result_class": "ENGINEERING_ONLY",
            "status": status,
            "conclusion": conclusion.value,
            "notes": str(notes),
            "counts": dict(self._counts),
            "writer_queue": {
                "peak_observed": self._peak_pending,
                "max_wait_ms": self._max_queue_delay_ns / 1e6,
            },
            "writer_error": self._writer_error,
            "comparison_settled": self._comparison_settled,
            "metrics": dict(summary or {}),
        }
        (self.session_dir / "summary.json").write_text(
            json.dumps(summary_payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        hashes = self._file_hashes()
        self._write_manifest(status=status, conclusion=conclusion, file_hashes=hashes)
        return FixtureSessionResult(
            session_id=self.session_id,
            session_dir=self.session_dir,
            status=status,
            conclusion=conclusion,
            file_hashes=hashes,
        )

    def _enqueue(self, kind: str, payload: Any) -> None:
        if not self._started or self._closed:
            raise FixtureSessionError("fixture session recorder is not active")
        if self._writer_error:
            raise FixtureSessionError(self._writer_error)
        try:
            self._queue.put_nowait((kind, payload, time.monotonic_ns()))
        except queue.Full as exc:
            self._set_writer_error("fixture evidence queue is full")
            raise FixtureSessionError(self._writer_error) from exc

    def _set_writer_error(self, details: str) -> None:
        if not self._writer_error:
            self._writer_error = str(details)
            last_write = self._last_write_ns
            logging.getLogger(__name__).error(
                "fixture session %s: %s, pending=%d/%d, last_write_age_ms=%s",
                self.session_id, details, self.pending_writes, self.queue_capacity,
                (time.monotonic_ns() - last_write) // 1_000_000 if last_write else None,
            )

    def _writer_main(self) -> None:
        pending_flush: threading.Event | None = None
        try:
            with (
                ExitStack() as stack,
                (self.session_dir / "platform_state_events.jsonl").open(
                    "a", encoding="utf-8", buffering=1
                ) as controller_event_file,
                (self.session_dir / "platform_actions.jsonl").open(
                    "a", encoding="utf-8", buffering=1
                ) as controller_action_file,
                (self.session_dir / "events.jsonl").open(
                    "a", encoding="utf-8", buffering=1
                ) as event_file,
            ):
                self.binary.open(stack, motion=True)
                flush_streams = self.binary.flush
                # 高频流按缓冲区或首条待刷新记录的截止时间写出。空闲时只等待新记录。
                flush_streams()
                self._ready.set()
                deadline = None
                while True:
                    timeout = None
                    if deadline is not None:
                        timeout = deadline - time.monotonic()
                        if timeout <= 0:
                            flush_streams()
                            deadline = None
                            timeout = None
                    try:
                        kind, payload, queued_ns = self._queue.get(timeout=timeout)
                        self._max_queue_delay_ns = max(self._max_queue_delay_ns, time.monotonic_ns() - queued_ns)
                        self._peak_pending = max(self._peak_pending, 1 + self._queue.qsize())
                    except queue.Empty:
                        flush_streams()
                        deadline = None
                        continue
                    if kind == "stop":
                        break
                    if kind == "flush":
                        pending_flush = payload
                        flush_streams()
                        deadline = None
                        pending_flush.set()
                        pending_flush = None
                        continue
                    if deadline is None:
                        deadline = time.monotonic() + self.STREAM_FLUSH_INTERVAL_S
                    if kind == "commands":
                        self.binary.command(payload)
                    elif kind == "platform_feedback":
                        self.binary.feedback(*payload)
                    elif kind == "platform_events":
                        _write_json_line(controller_event_file, payload)
                    elif kind == "platform_actions":
                        _write_json_line(controller_action_file, payload)
                    elif kind == "ms":
                        self.binary.frame(*payload)
                    elif kind == "raw":
                        self.binary.raw(*payload)
                    elif kind == "hold":
                        self.binary.hold(payload)
                    elif kind == "event":
                        _write_json_line(event_file, payload)
                    self._last_write_ns = time.monotonic_ns()
        except Exception as exc:  # keep the incomplete manifest for field recovery
            self._set_writer_error(str(exc))
            if pending_flush is not None:
                pending_flush.set()
            self._ready.set()

    def _write_manifest(
        self,
        *,
        status: str,
        conclusion: FixtureSessionConclusion,
        file_hashes: Optional[Mapping[str, str]] = None,
    ) -> None:
        payload = {
            "schema": "satellite.fixture-session",
            "schema_version": 2,
            "binary": self.binary.metadata(),
            "session_id": self.session_id,
            "result_class": "ENGINEERING_ONLY",
            "status": status,
            "conclusion": conclusion.value,
            "operator": self.operator,
            "started_utc": self._started_utc,
            "updated_utc": datetime.now(timezone.utc).isoformat(),
            "fixture_profile_id": self.profile.profile_id,
            "fixture_profile_revision": self.profile.revision,
            "fixture_profile_sha256": self.profile.sha256,
            "timing_mode": "HOST_ARRIVAL_ONLY_NO_PPS",
            "file_sha256": dict(file_hashes or {}),
        }
        path = self.session_dir / "manifest.json"
        temp = path.with_suffix(".tmp")
        temp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        temp.replace(path)

    def _file_hashes(self) -> dict[str, str]:
        hashes = {}
        for path in sorted(self.session_dir.iterdir()):
            if not path.is_file() or path.name == "manifest.json":
                continue
            digest = hashlib.sha256()
            with path.open("rb") as file_object:
                while chunk := file_object.read(self.HASH_CHUNK_SIZE):
                    digest.update(chunk)
            hashes[path.name] = digest.hexdigest()
        return hashes


def _write_json_line(file_object, payload: Mapping[str, Any]) -> None:
    file_object.write(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    )


def _evidence_json_value(value: Any) -> Any:
    if is_dataclass(value):
        value = asdict(value)
    if isinstance(value, bytes):
        return {"hex": value.hex(), "size": len(value)}
    if isinstance(value, Mapping):
        return {str(key): _evidence_json_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_evidence_json_value(item) for item in value]
    if isinstance(value, Enum):
        return value.value
    return value


def _comparison_from_csv(row: Mapping[str, str]) -> AttitudeComparison:
    return AttitudeComparison(
        monotonic_ns=int(row["monotonic_ns"]),
        target_roll_deg=float(row["target_roll_deg"]),
        target_pitch_deg=float(row["target_pitch_deg"]),
        target_yaw_deg=float(row["target_yaw_deg"]),
        measured_roll_deg=float(row["measured_roll_deg"]),
        measured_pitch_deg=float(row["measured_pitch_deg"]),
        measured_yaw_deg=float(row["measured_yaw_deg"]),
        error_roll_deg=float(row["error_roll_deg"]),
        error_pitch_deg=float(row["error_pitch_deg"]),
        error_yaw_deg=float(row["error_yaw_deg"]),
        error_angle_deg=float(row["error_angle_deg"]),
    )


def _iter_binary_comparisons(folder: Path, cancelled: Callable[[], bool] = lambda: False) -> Iterator[AttitudeComparison]:
    config = json.loads((folder / "comparison.json").read_text(encoding="utf-8"))
    if config["algorithm"] != "frd-quaternion/v1" or config["clock"] != "host_monotonic_ns":
        raise FixtureSessionError("不支持该会话的姿态比较算法或时钟")
    intervals = [(entry["start_ns"], FixtureCalibration.from_mapping(entry["calibration"]))
                 for entry in config["intervals"]]
    if not intervals or any(not cal.coordinate_valid for _, cal in intervals):
        raise FixtureSessionError("会话缺少有效的坐标标定")
    boundaries = sorted(config["boundaries"] + [start for start, _ in intervals])

    def targets() -> Iterator[TimedAttitude]:
        for event in iter_commands(folder):
            if cancelled():
                raise InterruptedError
            if isinstance(event, TimedAttitude):
                yield event
            elif event.target_eligible and event.target_pose is not None:
                pose = event.target_pose
                yield TimedAttitude(event.monotonic_ns, pose.roll_deg, pose.pitch_deg, pose.yaw_deg)

    def measurements() -> Iterator[TimedAttitude]:
        index = 0
        for row in iter_ms(folder):
            if cancelled():
                raise InterruptedError
            stamp = row["host_monotonic_ns"]
            if not row.get("usable") or stamp < intervals[0][0]:
                continue
            while index + 1 < len(intervals) and stamp >= intervals[index+1][0]:
                index += 1
            yield intervals[index][1].apply(TimedAttitude(stamp, row["roll_deg"], row["pitch_deg"], row["yaw_deg"]))

    yield from iter_attitude_comparisons(targets(), measurements(), max_target_gap_s=config["max_target_gap_s"],
                                         boundaries_ns=boundaries)


def session_comparisons(folder: Path, cancelled: Callable[[], bool] = lambda: False) -> Iterator[AttitudeComparison]:
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    if manifest["schema_version"] == 1:
        source = folder / "attitude_comparison.csv"
        expected = manifest.get("file_sha256", {}).get(source.name)
        if expected:
            digest = hashlib.sha256()
            with source.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    if cancelled():
                        raise InterruptedError
                    digest.update(chunk)
            if digest.hexdigest() != expected:
                raise FixtureSessionError("历史姿态误差 CSV 摘要校验失败")
        with source.open(encoding="utf-8", newline="") as stream:
            for row in csv.DictReader(stream):
                if cancelled():
                    raise InterruptedError
                yield _comparison_from_csv(row)
        return
    manifest = verify_session(folder, cancelled=cancelled)
    if "comparison.json" not in manifest.get("file_sha256", {}):
        raise FixtureSessionError("会话缺少有效的坐标标定")
    counts = manifest["binary"]["counts"]
    if not counts["commands"]:
        raise FixtureSessionError("会话缺少平台目标")
    if not counts["usable"]:
        raise FixtureSessionError("会话缺少有效的 MS-6222 姿态测量")
    total = 0
    for row in _iter_binary_comparisons(folder, cancelled):
        total += 1
        yield row
    summary = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
    if summary["comparison_settled"] and total != summary["counts"]["comparisons"]:
        raise FixtureSessionError("重算样本数与会话结算不一致")


def export_comparison_csv(folder: Path, destination: Path, cancelled: Callable[[], bool] = lambda: False) -> int:
    """原目录只读。完整计算并关闭文件后才替换选定输出。"""
    if destination.resolve().is_relative_to(folder.resolve()):
        raise FixtureSessionError("请选择会话目录以外的导出位置")
    temporary = destination.with_name(f".{uuid.uuid4().hex}.tmp")
    count = 0
    try:
        with temporary.open("x", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=tuple(AttitudeComparison.__dataclass_fields__))
            writer.writeheader()
            for comparison in session_comparisons(folder, cancelled):
                writer.writerow(vars(comparison))
                count += 1
        if cancelled():
            raise InterruptedError
        if count == 0:
            raise FixtureSessionError("平台目标与有效参考姿态没有可比较的重叠区间")
        temporary.replace(destination)
        return count
    finally:
        temporary.unlink(missing_ok=True)


def create_fixture_session_zip(session_dir: Path) -> Path:
    """Create a self-contained field diagnostic archive beside a finalized session."""
    source = Path(session_dir)
    if not source.is_dir():
        raise FixtureSessionError("fixture session directory does not exist")
    manifest = source / "manifest.json"
    if not manifest.is_file():
        raise FixtureSessionError("fixture session manifest is missing")
    info = json.loads(manifest.read_text(encoding="utf-8"))
    if info.get("schema_version") == 2 and info.get("status") == "complete":
        verify_session(source)
    output = source.with_name(f"{source.name}-diagnostics.zip")
    temporary = output.with_suffix(".tmp")
    with zipfile.ZipFile(
        temporary,
        mode="w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=6,
    ) as archive:
        for path in sorted(source.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(source.parent))
    temporary.replace(output)
    return output


__all__ = [
    "FixtureSessionConclusion",
    "FixtureSessionError",
    "FixtureSessionRecorder",
    "FixtureSessionResult",
    "create_fixture_session_zip",
    "export_comparison_csv", "session_comparisons",
]
