"""两阶段批次：台架完成挂起、恢复续测车辆段的协调层合同。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from satellite_debug_tool.core.production import (
    AttemptStatus,
    BatchStatus,
    ProductionRecipe,
    ProductionResultStore,
    ResultStoreError,
)
from satellite_debug_tool.core.production.coordinators import BatchCoordinator
from satellite_debug_tool.core.production.fixture_profile import FixtureControlLease
from satellite_debug_tool.core.production.result_store import scan_suspended_batches
from satellite_debug_tool.tests.test_production_recipe import valid_recipe


def _bind(coordinator: BatchCoordinator, store, output: Path) -> None:
    """模拟 create() 之后的绑定状态（既有测试惯例：直连内部事实）。"""

    coordinator._store = store
    coordinator._batch = store.get_batch("BATCH-RESUME")
    coordinator._output_dir = output


def _bench_finished_store(tmp_path: Path) -> ProductionResultStore:
    payload = valid_recipe()
    payload["tests"]["locked_drive"] = {"enabled": True, "duration_s": 30}
    payload["tests"]["power_on_drive"] = {"enabled": True, "duration_s": 30}
    store = ProductionResultStore(tmp_path / "batch.sqlite3")
    store.create_batch(
        "BATCH-RESUME",
        ProductionRecipe.from_mapping(payload),
        operator="测试员甲",
        output_dir=tmp_path,
    )
    serial = "AFD01C-001"
    store.register_device(
        "BATCH-RESUME",
        serial_number=serial,
        slot=1,
        endpoint_ip="192.168.1.12",
        endpoint_port=4004,
        hardware_type="AFD01C",
        device_uid="111111112222222233333333",
        mac_address="02:00:00:00:00:01",
        metadata={},
    )
    store.start_batch(
        "BATCH-RESUME",
        (serial,),
        ("static_acquisition", "locked_rocking", "power_on_rocking",
         "locked_drive", "power_on_drive"),
    )
    for attempt in store.list_attempts("BATCH-RESUME"):
        if attempt["test_id"] in ("locked_drive", "power_on_drive"):
            if attempt["test_id"] == "locked_drive":
                for status in (
                    AttemptStatus.WAITING_PREREQUISITE, AttemptStatus.ARMED,
                    AttemptStatus.RUNNING, AttemptStatus.ANALYZING, AttemptStatus.PASS,
                ):
                    store.transition_attempt(
                        int(attempt["attempt_id"]), status,
                        result={"reason": "sample"} if status is AttemptStatus.PASS else None,
                    )
            continue
        for status in (
            AttemptStatus.WAITING_PREREQUISITE, AttemptStatus.ARMED,
            AttemptStatus.RUNNING, AttemptStatus.ANALYZING, AttemptStatus.PASS,
        ):
            store.transition_attempt(
                int(attempt["attempt_id"]), status,
                result={"reason": "sample"} if status is AttemptStatus.PASS else None,
            )
    return store


def test_bench_completion_suspends_batch_and_resume_completes(tmp_path: Path) -> None:
    """台架全终态 + 车辆 PENDING → complete 自动挂起；恢复补终态后才转完成。"""
    output = tmp_path / "out"
    store = _bench_finished_store(output)
    coordinator = BatchCoordinator(FixtureControlLease())
    _bind(coordinator, store, output)
    try:
        suspended = coordinator.complete()
        assert suspended["status"] == BatchStatus.SUSPENDED.value
        statuses = {
            row["test_id"]: row["status"]
            for row in store.list_attempts("BATCH-RESUME")
        }
        assert statuses["locked_drive"] == AttemptStatus.PASS.value
        assert statuses["power_on_drive"] == AttemptStatus.PENDING.value
        assert statuses["static_acquisition"] == AttemptStatus.PASS.value

        # 挂起批次不能跳过车载段直接完成。
        with pytest.raises(ResultStoreError):
            store.transition_batch("BATCH-RESUME", BatchStatus.COMPLETED)

        resumed = coordinator.resume_vehicle_phase()
        assert resumed["status"] == BatchStatus.RUNNING.value

        for attempt in store.list_attempts("BATCH-RESUME"):
            if attempt["test_id"] == "power_on_drive":
                for status in (
                    AttemptStatus.WAITING_PREREQUISITE, AttemptStatus.ARMED,
                    AttemptStatus.RUNNING, AttemptStatus.ANALYZING, AttemptStatus.PASS,
                ):
                    store.transition_attempt(
                        int(attempt["attempt_id"]), status,
                        result={"reason": "sample"} if status is AttemptStatus.PASS else None,
                    )
        completed = coordinator.complete()
        assert completed["status"] == BatchStatus.COMPLETED.value
    finally:
        coordinator.close()


def test_resume_requires_suspended_and_rejects_active_workspace(tmp_path: Path) -> None:
    """恢复只接受挂起批次；工作区已有活动批次时拒绝接续。"""
    output = tmp_path / "out"
    store = _bench_finished_store(output)
    coordinator = BatchCoordinator(FixtureControlLease())
    _bind(coordinator, store, output)
    try:
        coordinator.complete()
        assert coordinator._batch["status"] == BatchStatus.SUSPENDED.value

        # 已绑定批次的工作区不能再接续；空工作区恢复挂起批次成功。
        with pytest.raises(ResultStoreError):
            coordinator.adopt_suspended(
                store=store, batch_id="BATCH-RESUME", output_dir=tmp_path / "out"
            )
        restored = BatchCoordinator(FixtureControlLease())
        try:
            batch = restored.adopt_suspended(
                store=store, batch_id="BATCH-RESUME", output_dir=tmp_path / "out"
            )
            assert batch["status"] == BatchStatus.SUSPENDED.value
            assert restored._output_dir == tmp_path / "out"
        finally:
            restored.close()
    finally:
        coordinator.close()


@pytest.mark.parametrize("dated_storage", [False, True])
def test_suspended_batch_reopens_from_local_archive(tmp_path: Path, dated_storage: bool) -> None:
    from satellite_debug_tool.core.config import Settings
    from satellite_debug_tool.tests.test_production_configuration_workspace import _catalog
    from satellite_debug_tool.ui.production_workspace import ProductionWorkspace

    root = tmp_path / "recordings"
    batch_root = root / "2026-12-03" if dated_storage else root
    output = batch_root / "BATCH-RESUME"
    lease = FixtureControlLease()
    original = BatchCoordinator(lease)
    store = _bench_finished_store(output)
    _bind(original, store, output)
    original._lease_handle = lease.acquire("batch:BATCH-RESUME")
    configuration = _catalog(tmp_path / "catalog.json").resolve("afd01c-standard", "line-1", 1)
    (output / "production_configuration.json").write_text(
        json.dumps(configuration.to_snapshot()), encoding="utf-8",
    )

    assert original.complete()["status"] == BatchStatus.SUSPENDED.value
    assert lease.owner == ""
    original.reset_terminal_batch()
    assert original.batch is None

    found, = scan_suspended_batches(root)
    assert found["batch_id"] == "BATCH-RESUME"
    assert Path(found["output_dir"]) == output
    assert found["pending_tests"] == ["power_on_drive"]

    # 从新工作区加载真实 sqlite3 和配置快照，保持挂起并重新核验在线身份。
    workspace = ProductionWorkspace(Settings())
    try:
        workspace.resume_batch(output, found["batch_id"])
        assert workspace.batch_output_dir == output
        assert workspace._batch["status"] == BatchStatus.SUSPENDED.value
        assert workspace._resolved_configuration.sha256 == configuration.sha256
        assert workspace._participant_serials == ("AFD01C-001",)
        assert workspace._identity_checks == {"AFD01C-001": "pending"}
        assert workspace._frozen_identities["AFD01C-001"] == (
            "111111112222222233333333", "02:00:00:00:00:01",
        )
    finally:
        assert workspace.shutdown()
        workspace.deleteLater()


def test_retest_verification_replays_failed_item(tmp_path: Path) -> None:
    """核验补测：INCOMPLETE 批次回到运行态，新建 attempt 完成后批次完成。"""
    store = ProductionResultStore(tmp_path / "batch.sqlite3")
    payload = valid_recipe()
    payload["tests"] = {
        "parameter_verification": {"enabled": True},
        "static_acquisition": {"enabled": True, "duration_s": 600},
    }
    store.create_batch(
        "BATCH-RETEST", ProductionRecipe.from_mapping(payload),
        operator="测试员甲", output_dir=tmp_path / "out",
    )
    serial = "AFD01C-001"
    store.register_device("BATCH-RETEST", serial_number=serial, slot=1)
    store.start_batch("BATCH-RETEST", (serial,),
                      ("parameter_verification", "static_acquisition"))
    for attempt in store.list_attempts("BATCH-RETEST"):
        verdict = AttemptStatus.FAIL if attempt["test_id"] == "parameter_verification" else AttemptStatus.PASS
        for status in (
            AttemptStatus.WAITING_PREREQUISITE, AttemptStatus.ARMED,
            AttemptStatus.RUNNING, AttemptStatus.ANALYZING, verdict,
        ):
            store.transition_attempt(
                int(attempt["attempt_id"]), status,
                result={"reason": "sample"} if status is verdict else None,
            )
    store.transition_batch("BATCH-RETEST", BatchStatus.INCOMPLETE)
    coordinator = BatchCoordinator(FixtureControlLease())
    coordinator._store = store
    coordinator._batch = store.get_batch("BATCH-RETEST")
    coordinator._output_dir = tmp_path / "out"
    try:
        resumed = coordinator.resume_retest()
        assert resumed["status"] == BatchStatus.RUNNING.value
        store.create_attempt("BATCH-RETEST", serial, "parameter_verification")
        new_attempt = [
            row for row in store.list_attempts("BATCH-RETEST")
            if row["test_id"] == "parameter_verification" and row["status"] == AttemptStatus.PENDING.value
        ][0]
        for status in (
            AttemptStatus.WAITING_PREREQUISITE, AttemptStatus.ARMED,
            AttemptStatus.RUNNING, AttemptStatus.ANALYZING, AttemptStatus.PASS,
        ):
            store.transition_attempt(
                int(new_attempt["attempt_id"]), status,
                result={"reason": "retest pass"} if status is AttemptStatus.PASS else None,
            )
        completed = coordinator.complete()
        assert completed["status"] == BatchStatus.COMPLETED.value
    finally:
        coordinator.close()
        store.close()
