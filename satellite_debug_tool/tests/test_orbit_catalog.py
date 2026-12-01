from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
import time

import pytest
from PySide6.QtCore import QObject, Signal

from satellite_debug_tool.core.orbit_catalog import OrbitLibrary, encode_tle, parse_tle
from satellite_debug_tool.core.orbit_spacetrack import SpaceTrackClient


HOUR = 3_600_000_000
NOW = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)
NOW_US = int(NOW.timestamp()) * 1_000_000
SEED = Path(__file__).parents[1] / "resources" / "orbit_seed.tle"
GEO, LEO = 45863, 44057


@dataclass
class Clock:
    now: int = NOW_US

    def __call__(self) -> int:
        return self.now


class CredentialStore:
    def __init__(self, account: tuple[str, str] | None = ("ops@example.test", "example")) -> None:
        self.account = account

    def load(self) -> tuple[str, str] | None:
        return self.account

    def save(self, username: str, password: str) -> None:
        self.account = (username, password) if username else None


class Client(QObject):
    completed = Signal(str, str)

    def __init__(self) -> None:
        super().__init__()
        self.queries: list[tuple[str, tuple[int, ...]]] = []

    def fetch(self, username: str, password: str, catalog_ids: tuple[int, ...]) -> None:
        self.queries.append((username, catalog_ids))


def _checksum(line: str) -> str:
    return line + str(sum(int(char) if char.isdigit() else char == "-" for char in line) % 10)


def _sample(norad: int, age_hours: int, clock: Clock | None = None) -> str:
    now = NOW if clock is None else datetime.fromtimestamp(clock.now / 1_000_000, timezone.utc)
    when = now - timedelta(hours=age_hours)
    noon = when.replace(hour=0, minute=0, second=0, microsecond=0)
    epoch = f"{when:%y%j}.{int((when - noon).total_seconds() * 10**8 / 86400):08d}"
    source = next(entry for entry in parse_tle(SEED.read_text("ascii")) if entry.norad_id == norad)
    first = _checksum(source.line1[:18] + epoch + source.line1[32:68])
    return "\n".join((f"0 {source.name}", first, source.line2)) + "\n"


def _library(
    directory: Path,
    clock: Clock,
    client: Client,
    credentials: CredentialStore | None = None,
    *,
    seed: str | None = None,
) -> OrbitLibrary:
    seed_path = directory / "seed.tle"
    if seed is not None:
        seed_path.write_text(seed, encoding="ascii")
    return OrbitLibrary(path=directory / "orbit.sqlite3", seed_path=seed_path, clock=clock,
                        client=client, credential_store=credentials or CredentialStore())


def test_bundled_tles_parse_and_keep_alpha5_fixed_columns():
    records = parse_tle(SEED.read_text("ascii"))
    assert {entry.norad_id for entry in records} == {
        45863, 55686, 42662, 49125, 42942, 52904, 44057, 100615
    }
    assert next(entry.name for entry in records if entry.norad_id == 55686) == "CHINASAT-26"
    alpha = records[-1]
    assert alpha.line1[2:7] == alpha.line2[2:7] == "A0615"
    assert parse_tle(encode_tle(records).decode("ascii")) == records


def test_import_keeps_exact_epoch_and_rejects_bad_batch(tmp_path):
    clock = Clock()
    initial = _sample(LEO, 5)
    library = _library(tmp_path, clock, Client(), CredentialStore(None), seed=initial)
    old = parse_tle(initial)[0]
    next_fraction = int(old.line1[24:32]) + 1
    new_line = _checksum(old.line1[:24] + f"{next_fraction:08d}" + old.line1[32:68])
    new = parse_tle("\r\n".join((new_line, old.line2)), single=True)[0]
    assert new.epoch_us - old.epoch_us == 864
    assert library.import_text(initial + encode_tle((new,)).decode()) == 1
    assert library.entries()[0].epoch_us == new.epoch_us
    assert library.import_text(initial) == 0
    checksum_bad = "0 BAD\n" + new_line[:-1] + str((int(new_line[-1]) + 1) % 10) + "\n" + old.line2
    with pytest.raises(ValueError, match="checksum"):
        library.import_text(_sample(GEO, 0) + checksum_bad)
    assert [entry.norad_id for entry in library.entries()] == [LEO]

    reopened = _library(tmp_path, clock, Client(), CredentialStore(None))
    assert reopened.entries() == library.entries()
    reopened.tick()
    assert reopened.query_status == "Space-Track account is not configured"


def test_regular_age_batch_and_account_limit_survive_restart(tmp_path):
    clock = Clock()
    original = _sample(GEO, 71) + _sample(LEO, 23)
    client = Client()
    library = _library(tmp_path, clock, client, seed=original)
    library.tick()
    assert client.queries == []
    clock.now += HOUR + 1000
    library.set_device_catalog("UID1", {LEO: NOW_US - 23 * HOUR, 54321: NOW_US - 40 * HOUR})
    library.tick()
    assert set(client.queries[-1][1]) == {GEO, LEO, 54321}

    other_client = Client()
    restarted = _library(tmp_path, clock, other_client)
    restarted.set_device_catalog("UID1", {54321: NOW_US - 40 * HOUR})
    restarted.tick()
    assert other_client.queries == []

    # 同历元 GEO、缺失的 LEO 和未知对象都从本次查询起冷却 6 小时。
    client.completed.emit("ok", _sample(GEO, 71))
    clock.now += 5 * HOUR
    restarted.tick()
    assert other_client.queries == []
    clock.now += HOUR
    restarted.tick()
    assert set(other_client.queries[-1][1]) == {GEO, LEO, 54321}


def test_prepass_uses_upcoming_pass_age_and_batches_existing_only(tmp_path):
    clock = Clock()
    client = Client()
    recent = _sample(LEO, 11)
    library = _library(tmp_path, clock, client, seed=recent)
    old = parse_tle(recent)[0]
    library.set_device_catalog("UID1", {LEO: old.epoch_us})
    library.set_device_catalog("UID2", {GEO: NOW_US - 96 * HOUR})
    library.schedule_prepass("UID1", LEO, (NOW_US + (5 * HOUR // 2)) // 1000)
    library.tick()
    assert client.queries[-1][1] == (GEO,)
    client.completed.emit("ok", _sample(GEO, 0))
    assert [entry.norad_id for entry in library.updates_for_device("UID2")] == [GEO]
    assert library.updates_for_device("UID1") == ()

    clock.now += HOUR
    library.tick()
    assert client.queries[-1][1] == (LEO,)
    client.completed.emit("ok", _sample(LEO, 0, clock=clock))
    assert [entry.norad_id for entry in library.updates_for_device("UID1")] == [LEO]
    library.set_device_catalog("UID1", {})
    assert library.updates_for_device("UID1") == ()
    assert [entry.norad_id for entry in library.updates_for_device("UID2")] == [GEO]


def test_expired_cache_and_manual_import_are_not_background_updates(tmp_path):
    clock = Clock()
    library = _library(tmp_path, clock, Client(), seed=_sample(GEO, 8 * 24))
    library.set_device_catalog("UID1", {GEO: NOW_US - 9 * 24 * HOUR})
    assert library.updates_for_device("UID1") == ()
    library.import_text(_sample(GEO, 0))
    assert library.updates_for_device("UID1") == ()


def test_auth_pause_is_persisted_and_new_credentials_release_it(tmp_path):
    clock = Clock()
    client = Client()
    credentials = CredentialStore()
    library = _library(tmp_path, clock, client, credentials, seed=_sample(GEO, 90))
    library.tick()
    client.completed.emit("auth", "")
    assert library.query_status == "Space-Track authentication failed"
    clock.now += 2 * HOUR
    restarted_client = Client()
    restarted = _library(tmp_path, clock, restarted_client, credentials)
    restarted.tick()
    assert restarted_client.queries == []
    restarted.configure_account("ops@example.test", "different")
    restarted.tick()
    assert restarted_client.queries == [("ops@example.test", (GEO,))]
    restarted.configure_account("ops@example.test", "newer")
    restarted_client.completed.emit("auth", "")
    assert restarted.query_status == "Space-Track ready"
    assert b"different" not in (tmp_path / "orbit.sqlite3").read_bytes()
    assert b"ops@example.test" not in (tmp_path / "orbit.sqlite3").read_bytes()


def test_rate_limit_preserves_cache_and_extends_account_deadline(tmp_path):
    clock = Clock()
    client = Client()
    library = _library(tmp_path, clock, client, seed=_sample(LEO, 27))
    library.tick()
    entry = library.entries()[0]
    client.completed.emit("limited", "7200")
    clock.now += HOUR
    library.tick()
    assert len(client.queries) == 1
    assert library.entries() == (entry,)
    clock.now += HOUR
    library.tick()
    assert len(client.queries) == 2


def test_qt_spacetrack_transport_login_then_batch_and_empty_reply(qapplication_session, monkeypatch):
    traffic = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_POST(self):
            payload = self.rfile.read(int(self.headers["Content-Length"]))
            traffic.append(("POST", self.path, payload))
            self.send_response(200)
            self.send_header("Set-Cookie", "test_session=ok; Path=/")
            self.end_headers()
            self.wfile.write(b"{}")

        def do_GET(self):
            traffic.append(("GET", self.path, self.headers.get("Cookie")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"No results found")

    completed = []
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            monkeypatch.setattr(SpaceTrackClient, "_HOST", f"http://127.0.0.1:{server.server_port}")
            owner = QObject()
            client = SpaceTrackClient(owner)
            client.completed.connect(lambda status, contents: completed.append((status, contents)))
            client.fetch("user@example.test", "test pass", (GEO, 100615))
            until = time.monotonic() + 3
            while not completed and time.monotonic() < until:
                qapplication_session.processEvents()
                time.sleep(0.005)
        finally:
            server.shutdown()
            worker.join()
    assert completed == [("ok", "")]
    assert traffic[0] == ("POST", "/ajaxauth/login", b"identity=user%40example.test&password=test+pass")
    assert "NORAD_CAT_ID/45863,100615/" in traffic[1][1]
    assert traffic[1][2] == "test_session=ok"
