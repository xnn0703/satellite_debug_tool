"""运维工程 OTA，构建清单与镜像身份遵循固件端 afd01_image_manifest.h。"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
import struct
from typing import Callable
import uuid

from PySide6.QtCore import QObject, Slot

from satellite_debug_tool.core.customer.device_directory import CustomerDeviceDirectory
from satellite_debug_tool.core.security.firmware_package import firmware_version_is_older, verify_firmware_package
from satellite_debug_tool.core.session.device_session import customer_ota_identity
from satellite_debug_tool.core.session.ota_controller import OtaController, OtaStatus


@dataclass(frozen=True)
class AppImage:
    data: bytes
    name: str
    build: str
    version: str


def _read(path: Path, limit: int) -> bytes:
    if not path.is_file() or path.is_symlink():
        raise ValueError("invalid_artifact_path")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if not data or len(data) > limit:
        raise ValueError("invalid_artifact_size")
    return data


def load_app(path: Path, digest: str, target: str) -> AppImage:
    """只接收独立 App，校验实际发送的同一份字节。"""
    match = re.fullmatch(r"([0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3})_(beta|release)", target)
    if not match or not path.is_absolute() or path.name != f"afd01c_app_{target}.bin":
        raise ValueError("invalid_app_target")
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("invalid_sha256")
    try:
        manifest = _read(path.with_name("afd01c_app.artifact"), 8192).decode("utf-8")
        facts = {}
        for line in manifest.splitlines():
            key, sep, value = line.partition("=")
            if not sep or not key or key in facts:
                raise ValueError("invalid_manifest")
            facts[key] = value
        required = dict(schema="firmware-artifact-v1", project="afd01c", source_family="afd01",
                        target_type="app", build_type="Release", hardware_compat_id="0x41464402",
                        hardware_variant="KaTR003B", antenna_profile="ka256_v2_txrx",
                        image_base="0x08040000", image_limit="0x08100000",
                        version=target, bin_file=path.name, bin_sha256=digest)
        if not required.items() <= facts.items():
            raise ValueError("artifact_mismatch")
        data = _read(path, 0xC0000)
    except (OSError, UnicodeError) as exc:
        raise ValueError("artifact_read_failed") from exc
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("sha256_mismatch")
    if data[0xBF800:0xBF808] != bytes.fromhex("7be21c5ac8f34ad9"):
        raise ValueError("invalid_app_magic")
    sp, reset = struct.unpack_from("<II", data)
    ram = ((0x20000000, 0x20020000), (0x24000000, 0x24080000),
           (0x30000000, 0x30048000), (0x38000000, 0x38010000))
    if (sp % 8 or not any(a <= sp <= b for a, b in ram)
            or reset % 2 != 1 or not 0x08040000 <= reset - 1 < 0x08040000 + len(data)):
        raise ValueError("invalid_app_vectors")
    tag, schema, role, major, minor, patch, flags, hw, git, dirty = struct.unpack_from("<8s6BI13sB", data, 0x298)
    if ((tag, schema, role, flags, hw) != (b"AFD01IMG", 1, 1, 0, 0x41464402)
            or f"{major}.{minor}.{patch}" != match[1] or dirty not in (0, 1)
            or not re.fullmatch(rb"[0-9a-f]{12}\x00", git)):
        raise ValueError("invalid_app_identity")
    build = f"V{match[1]} {match[2]} {git[:-1].decode('ascii')}" + (".d" if dirty else "")
    if build.encode("ascii") + b"\0" not in data:
        raise ValueError("invalid_build_identity")
    return AppImage(data, path.name, build, match[1] if match[2] == "release" else target)


class FirmwareUpgrade(QObject):
    """每个运维进程保留最近一次升级结果，控制器独占实际操作租约。"""

    def __init__(self, parent: QObject):
        super().__init__(parent)
        self.controller: OtaController | None = None
        self.result: dict = {}

    @property
    def active(self) -> bool:
        return self.controller is not None and self.controller.active

    def status(self, params: dict) -> dict:
        if not isinstance(params, dict) or params.keys() - {"endpoint", "upgrade_id"}:
            raise ValueError("invalid_params")
        if (not self.result or self.result["endpoint"] != params.get("endpoint")
                or params.get("upgrade_id", self.result["upgrade_id"]) != self.result["upgrade_id"]):
            raise ValueError("unknown_upgrade")
        return dict(self.result, active=self.active)

    def start(self, directory: CustomerDeviceDirectory, params: dict,
              guard: Callable[[tuple[str, int]], None], method: str) -> dict:
        customer = method != "firmware_upgrade"
        inspect = method == "firmware_inspect_package"
        required = {"endpoint", "model", "serial_number", "device_uid", "current_firmware",
                    "package_path" if customer else "bin_path"}
        if not inspect:
            required.update(("sha256", "target_version"))
        if (not isinstance(params, dict) or params.keys() != required
                or not all(isinstance(v, str) and v.strip() for v in params.values())):
            raise ValueError("invalid_params")
        if self.active:
            raise ValueError("upgrade_busy")
        if directory.configuration_blocked:
            raise ValueError("configuration_blocked")
        device = next((d for d in directory.devices() if d.key == params["endpoint"]), None)
        if device is None:
            raise ValueError("unknown_endpoint")
        lease = directory.attachment(device.endpoint)
        if lease is None or device.connection_phase != "ONLINE" or device.identity_pending or device.identity_conflict:
            raise ValueError("device_identity_unavailable")
        guard(device.endpoint)
        if device.operation_busy or device.recording_active or lease.runtime.recorder_count:
            raise ValueError("device_busy")
        scope = lease.core.device_scope()
        identity = dict(scope.immutable_identity_facts)
        if (scope.endpoint != device.endpoint or not scope.identity_facts_consistent
                or not scope.firmware_facts_consistent or scope.product_identity != params["model"].lower()
                or (not customer and (params["model"] != "AFD01C" or scope.hardware_type != "afd01c"))
                or identity.get("product_serial_number") != params["serial_number"]
                or identity.get("product_device_uid") != params["device_uid"]
                or scope.product_firmware != params["current_firmware"]):
            raise ValueError("device_identity_mismatch")
        if customer:
            path = Path(params["package_path"])
            if not path.is_absolute() or path.suffix.lower() != ".sfpkg" or path.is_symlink() or not path.is_file():
                raise ValueError("invalid_package_path")
            core = lease.core
            match = customer_ota_identity(scope, str(core.profile_store.current_hw_type()).strip().lower(),
                                          core.product_store.snapshot())
            if not match or not core.customer_service_state().customer_service_supported:
                raise ValueError("customer_ota_unavailable")
            package = verify_firmware_package(path, expected_product=match[1], expected_hardware=scope.hardware_type,
                                              current_version=scope.product_firmware)
            target = package.version
            size = len(package.firmware)
            if inspect:
                return dict(endpoint=device.key, product=package.product, target_version=target,
                            sha256=package.firmware_sha256, size=size, version_policy=package.version_policy)
            if package.firmware_sha256 != params["sha256"] or target != params["target_version"]:
                raise ValueError("package_mismatch")
        else:
            image = load_app(Path(params["bin_path"]), params["sha256"], params["target_version"])
            if (firmware_version_is_older(scope.product_firmware, "0.0.132_beta")
                    or not firmware_version_is_older(scope.product_firmware, image.version)):
                raise ValueError("upgrade_version_refused")
            target, size = image.build, len(image.data)
        ota = OtaController(lease.core, self, operation_gateway=lease.new_operation_gateway())
        token = None
        if customer:
            token = ota.configure_verified_package(package)
            configured = token is not None
        else:
            configured = ota.configure_engineering_file(image.data, image.name, expected_build=image.build)
        if not ota.supported or not configured:
            ota.deleteLater()
            raise ValueError("ota_unavailable")
        if self.controller:
            self.controller.deleteLater()
        self.controller = ota
        self.result = dict(upgrade_id=uuid.uuid4().hex, endpoint=device.key, serial_number=params["serial_number"],
                           device_uid=params["device_uid"], before=scope.product_firmware, target=target,
                           sha256=params["sha256"], size=size, progress=0, status="prepared")
        ota.status_changed.connect(self._status)
        ota.progress_changed.connect(self._progress)
        # 准入已确认 Debug 关闭，直接进入现有控制器的 BEGIN 阶段。
        if not ota.start(pause_debug=False, required_artifact=token):
            raise ValueError("ota_start_refused: " + self.result["status"])
        return self.status({"endpoint": device.key})

    @Slot(int)
    def _progress(self, percent: int) -> None:
        self.result["progress"] = percent

    @Slot(object, object)
    def _status(self, status: OtaStatus, values: dict) -> None:
        if status is OtaStatus.ABORT_PENDING and self.result["status"] != status.value:
            self.result["prior_status"] = self.result["status"]
            self.result["prior_detail"] = self.result.get("detail", {})
        self.result.update(status=status.value, detail=dict(values))
        if status is OtaStatus.REBOOTING:
            self.result["transfer_verified"] = True
        if not self.active:
            self.controller.status_changed.disconnect(self._status)
            self.controller.progress_changed.disconnect(self._progress)
