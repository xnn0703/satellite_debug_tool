"""M75 每台夹具的阵面安装设置、旧配置读取和原子保存。"""

import json
from pathlib import Path

import pytest

from satellite_debug_tool.core.production.fixture_geo import MountAngles
from satellite_debug_tool.core.production.fixture_geo_config import (
    ArrayMountConfig, ArrayMountStore, ArrayMountStoreError,
)


def _write_legacy(path: Path, *, selected: str) -> bytes:
    payload = {
        "schema": "satellite.fixture-panel-mounts.v1",
        "fixture_id": path.stem,
        "selected": selected,
        "presets": [
            {
                "profile_id": "adapter", "name": "斜装支架", "revision": 2, "confirmed": False,
                "angles": {"roll_deg": 4, "pitch_deg": -30, "yaw_deg": 2},
                "max_off_axis_deg": 60,
            },
            {
                "profile_id": "terminal", "name": "直装终端", "revision": 1, "confirmed": True,
                "angles": {"roll_deg": 1, "pitch_deg": 2, "yaw_deg": 3},
            },
        ],
    }
    original = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    path.write_bytes(original)
    return original


def test_array_mount_persists_current_config_by_fixture(tmp_path: Path) -> None:
    store = ArrayMountStore(tmp_path)
    assert store.load("motion-a") == ArrayMountConfig()
    adapter = ArrayMountConfig(MountAngles(4, -30, 2), 60)
    terminal = ArrayMountConfig(MountAngles(1, 2, 3))
    store.save("motion-a", adapter)
    store.save("motion-b", terminal)
    assert ArrayMountStore(tmp_path).load("motion-a") == adapter
    store.save("motion-a", ArrayMountConfig())
    restarted = ArrayMountStore(tmp_path)
    assert restarted.load("motion-a") == ArrayMountConfig()
    assert restarted.load("motion-b") == terminal


@pytest.mark.parametrize(("selected", "expected"), [
    ("adapter", ArrayMountConfig(MountAngles(4, -30, 2), 60)),
    ("terminal", ArrayMountConfig(MountAngles(1, 2, 3))),
    ("flat", ArrayMountConfig()),
])
def test_array_mount_seeds_legacy_selected_config_without_editing_legacy_file(
    tmp_path: Path, selected: str, expected: ArrayMountConfig,
) -> None:
    legacy = tmp_path / "motion-a.json"
    original_bytes = _write_legacy(legacy, selected=selected)
    store = ArrayMountStore(tmp_path)
    assert store.load("motion-a") == expected
    assert not (tmp_path / "current").exists()
    updated = ArrayMountConfig(MountAngles(-4, 5, 3), 45)
    store.save("motion-a", updated)
    assert legacy.read_bytes() == original_bytes
    assert ArrayMountStore(tmp_path).load("motion-a") == updated
    payload = json.loads((tmp_path / "current" / "motion-a.json").read_text(encoding="utf-8"))
    assert set(payload) == {"schema", "fixture_id", "angles", "max_off_axis_deg"}


def test_array_mount_can_report_an_invalid_current_file_even_with_valid_legacy(tmp_path: Path) -> None:
    _write_legacy(tmp_path / "motion-a.json", selected="adapter")
    store = ArrayMountStore(tmp_path)
    store.save("motion-a", ArrayMountConfig())
    (tmp_path / "current" / "motion-a.json").write_text('{"invalid":true}', encoding="utf-8")
    with pytest.raises(ArrayMountStoreError, match="invalid"):
        store.load("motion-a")


def test_array_mount_keeps_last_complete_settings_if_atomic_replace_fails(tmp_path: Path, monkeypatch) -> None:
    store = ArrayMountStore(tmp_path)
    initial = ArrayMountConfig(MountAngles(4, -30, 2))
    store.save("motion-a", initial)

    def fail_replace(_temporary: Path, _target: Path) -> None:
        raise OSError("simulated replace failure")

    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(ArrayMountStoreError, match="simulated replace failure"):
        store.save("motion-a", ArrayMountConfig(MountAngles(0, 0, 0), 90))
    assert store.load("motion-a") == initial
    assert list((tmp_path / "current").iterdir()) == [tmp_path / "current" / "motion-a.json"]


@pytest.mark.parametrize("limit", [0.0, -0.1, 90.01, float("inf"), float("nan"), True])
def test_array_mount_rejects_invalid_limit(limit: float) -> None:
    with pytest.raises(ArrayMountStoreError, match="off-axis limit"):
        ArrayMountConfig(max_off_axis_deg=limit)


def test_array_mount_rejects_invalid_ids_and_angles(tmp_path: Path) -> None:
    store = ArrayMountStore(tmp_path)
    with pytest.raises(ArrayMountStoreError, match="invalid"):
        store.load("../motion-a")
    with pytest.raises(ArrayMountStoreError, match="invalid"):
        store.save("../motion-a", ArrayMountConfig())
    with pytest.raises(ArrayMountStoreError, match="angles"):
        ArrayMountConfig(MountAngles(0, False, 0))
    with pytest.raises(ValueError, match="finite"):
        MountAngles(float("inf"), 0, 0)
