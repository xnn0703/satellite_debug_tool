"""M91 构建身份、升级准入和结果冻结。"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import struct
import tempfile
from types import SimpleNamespace

import pytest

from satellite_debug_tool.core.session.device_session import DeviceSessionScope
from satellite_debug_tool.ops_mcp import protocol
from satellite_debug_tool.ops_mcp.firmware import load_app
from satellite_debug_tool.ops_mcp.mode import McpMode
from satellite_debug_tool.ops_mcp.server import OpsServer

BEFORE = "V0.0.136 release 8f19798e6a74.d"
BUILD = "V0.0.143 beta a87b51114915.d"


def artifact(tmp_path, *, fault=None):
    data = bytearray(0xBF808)
    struct.pack_into("<II", data, 0, 0x24080000, 0x80402c1)
    struct.pack_into("<8s6BI13sB", data, 0x298, b"AFD01IMG", 1, 1, 0, 0, 143, 0, 0x41464402,
                     b"a87b51114915", 1)
    data[1000:1000 + len(BUILD)] = BUILD.encode()
    data[-8:] = bytes.fromhex("7be21c5ac8f34ad9")
    if fault is not None:
        data[fault] ^= 1
    path = tmp_path / "afd01c_app_0.0.143_beta.bin"
    path.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    path.with_name("afd01c_app.artifact").write_text(f"""schema=firmware-artifact-v1
project=afd01c
source_family=afd01
hardware_variant=KaTR003B
antenna_profile=ka256_v2_txrx
hardware_compat_id=0x41464402
target_type=app
build_type=Release
version=0.0.143_beta
image_base=0x08040000
image_limit=0x08100000
bin_file={path.name}
bin_sha256={digest}
""")
    return path, digest


@pytest.mark.parametrize("fault", [4, 0x298, 0x2a1, 0x2a4, 0x2a6, 1000, -1])
def test_image_requires_valid_vectors_manifest_and_build(tmp_path, fault):
    path, digest = artifact(tmp_path, fault=fault)
    with pytest.raises(ValueError, match="invalid_"):
        load_app(path, digest, "0.0.143_beta")


def test_frozen_bytes_and_manifest(tmp_path):
    path, digest = artifact(tmp_path)
    image = load_app(path, digest, "0.0.143_beta")
    assert image.build == BUILD
    for name in ("afd01c_bootloader_0.0.3_release.bin", "afd01c_factory.bin"):
        with pytest.raises(ValueError, match="invalid_app_target"):
            load_app(path.with_name(name), digest, "0.0.143_beta")
    with pytest.raises(ValueError, match="artifact_mismatch"):
        load_app(path, "0"*64, "0.0.143_beta")
    path.write_bytes(b"changed")
    assert hashlib.sha256(image.data).hexdigest() == digest
    with pytest.raises(ValueError, match="sha256_mismatch"):
        load_app(path, digest, "0.0.143_beta")


@pytest.fixture
def host(tmp_path):
    ep = ("127.0.0.1", 4004)
    device = SimpleNamespace(key="127.0.0.1:4004", endpoint=ep, connection_phase="ONLINE",
                             identity_pending=False, identity_conflict=False, recording_active=False,
                             operation_busy=False)
    scope = DeviceSessionScope(1, ep, "afd01c", "SN-1", BEFORE, "afd01c", "SN-1", "1234", BEFORE)
    lease = SimpleNamespace(core=SimpleNamespace(device_scope=lambda: scope), runtime=SimpleNamespace(recorder_count=0))
    directory = SimpleNamespace(configuration_blocked=False, devices=lambda: [device], attachment=lambda e: lease)
    path, digest = artifact(tmp_path)
    args = dict(endpoint=device.key, model="AFD01C", serial_number="SN-1", device_uid="1234",
                current_firmware=BEFORE, bin_path=str(path), sha256=digest, target_version="0.0.143_beta")
    with tempfile.TemporaryDirectory(dir=None if os.name == "nt" else "/tmp") as root:
        server = OpsServer(directory, mode=McpMode.FULL, root=Path(root), shell_root=tmp_path)
        try:
            yield server, args, device
        finally:
            server.close()


def invoke(server, method, **params):
    return server._dispatch(protocol.encode(dict(version=protocol.VERSION, instance=server.instance,
                                                 method=method, params=params)), lambda reply: pytest.fail(str(reply)))


@pytest.mark.parametrize("key", ["serial_number", "device_uid", "current_firmware", "model", "endpoint",
                                 "sha256", "target_version"])
def test_wrong_target_never_starts(host, key):
    server, args, _ = host
    args[key] += "X"
    assert "error" in invoke(server, "firmware_upgrade", **args)
    assert server.firmware.controller is None


@pytest.mark.parametrize("key", ["operation_busy", "identity_conflict", "identity_pending"])
def test_busy_and_identity_guards(host, key):
    server, args, device = host
    setattr(device, key, True)
    assert "error" in invoke(server, "firmware_upgrade", **args)
    assert server.firmware.controller is None


def test_permissions_and_exclusion(host):
    server, args, device = host
    for mode in (McpMode.DEVICES, McpMode.READ_ONLY):
        server.mode = mode
        assert invoke(server, "firmware_upgrade", **args)["error"] == "firmware_disabled"
    server.mode = McpMode.FULL
    server._manual_open = lambda: True
    assert invoke(server, "firmware_upgrade", **args)["error"] == "shell_busy"
    server._manual_open = lambda: False
    server.firmware.controller = SimpleNamespace(active=True)
    server.firmware.result = dict(endpoint=device.key, upgrade_id="token", status="transferring")
    assert invoke(server, "firmware_upgrade", **args)["error"] == "upgrade_busy"
    assert invoke(server, "shell_connect", endpoint=device.key)["error"] == "upgrade_busy"
    with pytest.raises(ValueError, match="upgrade_busy"):
        server._guard_change(device.endpoint)
    assert invoke(server, "firmware_status", endpoint=device.key)["status"] == "transferring"
    assert invoke(server, "firmware_status", endpoint=device.key, upgrade_id="old")["error"] == "unknown_upgrade"


def test_authenticated_package_inspection_and_replacement(host, tmp_path, monkeypatch):
    from satellite_debug_tool.core.security import FirmwareEncryptionKey
    from satellite_debug_tool.core.security import firmware_package
    from satellite_debug_tool.core.product import Availability
    from satellite_debug_tool.tests.test_firmware_package import _write_package

    server, params, device = host
    device.recording_active = True
    core = server.directory.attachment(device.endpoint).core
    key = FirmwareEncryptionKey("test-package-key", bytes(range(32)), "test")
    monkeypatch.setattr(firmware_package, "load_bundled_encryption_keys", lambda: {key.key_id: key})
    path = tmp_path / "customer.sfpkg"
    def write(data):
        _write_package(path, key, product="AFD01C", hardware_types=("afd01c",), version="0.0.143", firmware=data)
    write(b"first")
    model = SimpleNamespace(value="AFD01C", availability=Availability.VALID)
    main_firmware = SimpleNamespace(value=BEFORE, availability=Availability.VALID)
    identity = SimpleNamespace(model=model, main_firmware=main_firmware)
    core.product_store = SimpleNamespace(snapshot=lambda: SimpleNamespace(identity=identity))
    core.profile_store = SimpleNamespace(current_hw_type=lambda: "afd01c")
    core.customer_service_state = lambda: SimpleNamespace(customer_service_supported=True)
    target = {k: v for k, v in params.items() if k not in ("sha256", "target_version", "bin_path")}
    target.update(package_path=str(path))
    checked = invoke(server, "firmware_inspect_package", **target)
    assert checked["sha256"] == hashlib.sha256(b"first").hexdigest()
    assert checked["target_version"] == "0.0.143" and server.firmware.controller is None
    write(b"replacement")
    result = invoke(server, "firmware_install_package", **target, sha256=checked["sha256"],
                    target_version=checked["target_version"])
    assert result["error"] == "package_mismatch" and server.firmware.controller is None
    model.availability = Availability.STALE
    assert invoke(server, "firmware_inspect_package", **target)["error"] == "customer_ota_unavailable"
    server.mode = McpMode.READ_ONLY
    for method in ("firmware_inspect_package", "firmware_install_package"):
        assert invoke(server, method, **target)["error"] == "firmware_disabled"
