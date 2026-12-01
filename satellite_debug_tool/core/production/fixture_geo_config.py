"""按摇摆台档案保存当前阵面安装角和扫描上限。"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
from uuid import uuid4

from .fixture_geo import MountAngles


_SCHEMA = "satellite.fixture-array-mount.v2"
_LEGACY_SCHEMA = "satellite.fixture-panel-mounts.v1"
_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


class ArrayMountStoreError(ValueError):
    """阵面安装配置无法读取、验证或保存。"""


def _check_id(value: str) -> None:
    if not isinstance(value, str) or not _ID_PATTERN.fullmatch(value):
        raise ArrayMountStoreError("invalid fixture or panel mount ID")


@dataclass(frozen=True)
class ArrayMountConfig:
    angles: MountAngles = MountAngles()
    max_off_axis_deg: float | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.angles, MountAngles) or any(
            type(angle) not in {int, float}
            for angle in (self.angles.roll_deg, self.angles.pitch_deg, self.angles.yaw_deg)
        ):
            raise ArrayMountStoreError("invalid array mount angles")
        limit = self.max_off_axis_deg
        if limit is not None and (type(limit) not in {int, float} or not 0.0 < limit <= 90.0):
            raise ArrayMountStoreError("array off-axis limit must be in (0, 90] degrees")


class ArrayMountStore:
    """每台夹具只保存一份当前设置，以原子替换发布。"""

    def __init__(self, root: Path) -> None:
        self.root = root

    def load(self, fixture_id: str) -> ArrayMountConfig:
        path = self._path(fixture_id)
        try:
            current = self._read(path, fixture_id, _SCHEMA)
        except FileNotFoundError:
            return self._legacy_seed(fixture_id)
        return self._parse_settings(current)

    def save(self, fixture_id: str, settings: ArrayMountConfig) -> None:
        path = self._path(fixture_id)
        if not isinstance(settings, ArrayMountConfig):
            raise ArrayMountStoreError("invalid array mount settings")
        payload = {"schema": _SCHEMA, "fixture_id": fixture_id, **asdict(settings)}
        temp = path.with_suffix(f".{uuid4().hex}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp.write_text(json.dumps(payload, indent=2, allow_nan=False) + "\n", encoding="utf-8")
            temp.replace(path)
        except (OSError, ValueError) as exc:
            with suppress(OSError):
                temp.unlink(missing_ok=True)
            raise ArrayMountStoreError(f"cannot save array mount settings: {exc}") from exc

    def _path(self, fixture_id: str) -> Path:
        _check_id(fixture_id)
        return self.root / "current" / f"{fixture_id}.json"

    @staticmethod
    def _read(path: Path, fixture_id: str, schema: str) -> dict:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise
        except (OSError, ValueError) as exc:
            raise ArrayMountStoreError(f"cannot read array mount settings: {exc}") from exc
        if (
            not isinstance(payload, dict) or payload.get("schema") != schema
            or payload.get("fixture_id") != fixture_id
        ):
            raise ArrayMountStoreError("invalid array mount settings")
        return payload

    @staticmethod
    def _parse_settings(payload: dict) -> ArrayMountConfig:
        angles = payload.get("angles")
        if not isinstance(angles, dict) or set(angles) != {"roll_deg", "pitch_deg", "yaw_deg"}:
            raise ArrayMountStoreError("invalid array mount angles")
        try:
            return ArrayMountConfig(MountAngles(**angles), payload.get("max_off_axis_deg"))
        except (TypeError, ValueError, OverflowError) as exc:
            raise ArrayMountStoreError(f"invalid array mount settings: {exc}") from exc

    def _legacy_seed(self, fixture_id: str) -> ArrayMountConfig:
        """旧目录只提供首次读取的选中安装配置，由首次保存建立当前设置。"""

        try:
            legacy = self._read(self.root / f"{fixture_id}.json", fixture_id, _LEGACY_SCHEMA)
        except FileNotFoundError:
            return ArrayMountConfig()
        selected = legacy.get("selected")
        _check_id(selected)
        if selected == "flat":
            return ArrayMountConfig()
        presets = legacy.get("presets")
        if not isinstance(presets, list):
            raise ArrayMountStoreError("invalid legacy array mount settings")
        matches = [
            entry for entry in presets
            if isinstance(entry, dict) and entry.get("profile_id") == selected
        ]
        if len(matches) != 1:
            raise ArrayMountStoreError("selected legacy array mount is unavailable")
        return self._parse_settings(matches[0])
