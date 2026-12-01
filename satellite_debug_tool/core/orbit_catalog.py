"""应用进程共用的 TLE 星表、Space-Track 刷新与设备更新候选。"""

from __future__ import annotations

import calendar
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date
from email.utils import parsedate_to_datetime
from hashlib import sha256
import logging
from pathlib import Path
import re
import sqlite3
import time

from PySide6.QtCore import QCoreApplication, QObject, QTimer, Signal, Slot

from satellite_debug_tool.core.orbit_credentials import OrbitCredentials
from satellite_debug_tool.core.orbit_spacetrack import SpaceTrackClient
from satellite_debug_tool.edition import Edition, build_edition
from satellite_debug_tool.i18n import tr_source


_ALPHA5 = "ABCDEFGHJKLMNPQRSTUVWXYZ"
_GEO_NORADS = frozenset((45863, 55686, 42662, 49125, 42942, 52904))
_ONLINE_SOURCE = tr_source("Space-Track")
_SEED_CELESTRAK = tr_source("CelesTrak GP / USSPACECOM")
_SEED_SATCHECKER = tr_source("Space-Track / IAU CPS SatChecker")
_SYNC_SOURCES = frozenset((_ONLINE_SOURCE, _SEED_CELESTRAK, _SEED_SATCHECKER))
_EPOCH = date(1970, 1, 1)
_HOUR = 3_600_000_000
_DAY = 24 * _HOUR
_EXPIRE = 7 * _DAY
_PREPASS_AGE = 12 * _HOUR
_PREPASS_LEAD = 2 * _HOUR
_MAX_BATCH = 200
_SEED_FILE = Path(__file__).parents[1] / "resources" / "orbit_seed.tle"
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class TLEEntry:
    """普通 TLE 与 Alpha-5 使用同一数值 NORAD 键。"""

    norad_id: int
    epoch_us: int
    name: str
    line1: str
    line2: str
    source: str


def _catalog_id(field: str) -> int:
    field = field.lstrip(" ")
    if field and field.isdigit():
        result = int(field)
    elif len(field) == 5 and field[0].upper() in _ALPHA5 and field[1:].isdigit():
        result = (10 + _ALPHA5.index(field[0].upper())) * 10_000 + int(field[1:])
    else:
        raise ValueError(tr_source("Invalid TLE catalog number"))
    if result == 0:
        raise ValueError(tr_source("Invalid TLE catalog number"))
    return result


def _line_valid(line: str, number: str) -> bool:
    if len(line) != 69 or not line.startswith(number + " ") or not line[-1].isdigit():
        return False
    if any(not " " <= char <= "~" for char in line):
        return False
    checksum = sum(int(char) if char.isdigit() else (char == "-") for char in line[:-1])
    return checksum % 10 == int(line[-1])


def _parse_pair(name: str, line1: str, line2: str, source: str) -> TLEEntry:
    if not _line_valid(line1, "1") or not _line_valid(line2, "2"):
        raise ValueError(tr_source("Each TLE line must contain 69 ASCII characters and a valid checksum"))
    norad_id = _catalog_id(line1[2:7])
    if norad_id != _catalog_id(line2[2:7]):
        raise ValueError(tr_source("The two TLE catalog numbers differ"))
    if line1[7] not in "UCS" or any(line1[n] != " " for n in (8, 17, 32, 43, 52, 61, 63)):
        raise ValueError(tr_source("Invalid TLE fixed columns"))
    if any(line2[n] != " " for n in (7, 16, 25, 33, 42, 51)):
        raise ValueError(tr_source("Invalid TLE fixed columns"))
    if not all(re.fullmatch(pattern, field) for pattern, field in (
        (r"[0-9]{5}\.[0-9]{8}", line1[18:32]),
        (r"[ +\-]\.[0-9]{8}", line1[33:43]),
        (r"[ +\-][0-9]{5}[+\-][0-9]", line1[44:52]),
        (r"[ +\-][0-9]{5}[+\-][0-9]", line1[53:61]),
        (r"[0-9]", line1[62]),
        (r" *[0-9]+", line1[64:68]),
        (r"[0-9]{7}", line2[26:33]),
        (r" *[0-9]+", line2[63:68]),
    )):
        raise ValueError(tr_source("Invalid TLE fixed columns"))
    decimal_fields = [line2[start:stop] for start, stop in ((8, 16), (17, 25), (34, 42), (43, 51), (52, 63))]
    if not all(re.fullmatch(r" *[0-9]+\.[0-9]+", value) for value in decimal_fields):
        raise ValueError(tr_source("Invalid TLE orbit fields"))
    inclination, raan, argument, anomaly, motion = map(float, decimal_fields)
    if inclination > 180 or max(raan, argument, anomaly) >= 360 or motion <= 0:
        raise ValueError(tr_source("Invalid TLE orbit fields"))

    yy, day = int(line1[18:20]), int(line1[20:23])
    year = 1900 + yy if yy > 56 else 2000 + yy
    if not 1 <= day <= 365 + calendar.isleap(year):
        raise ValueError(tr_source("Invalid TLE epoch"))
    # 每个 1e-8 日历元刻度恰好等于 864 微秒。
    epoch_us = ((date(year, 1, 1) - _EPOCH).days + day - 1) * _DAY + int(line1[24:32]) * 864
    if not 1_000_000 <= epoch_us < (1 << 32) * 1_000_000:
        raise ValueError(tr_source("Invalid TLE epoch"))
    if len(name) > 48 or any(not " " <= char <= "~" for char in name):
        raise ValueError(tr_source("TLE name must contain at most 48 ASCII characters"))
    return TLEEntry(norad_id, epoch_us, name or str(norad_id), line1, line2, source)


def parse_tle(text: str, *, source: str = tr_source("Local import"), single: bool = False) -> tuple[TLEEntry, ...]:
    """校验完整 2LE/3LE 文本。数据行的空格用于固定列，保留原样。"""
    lines = [line.rstrip("\r") for line in text.split("\n") if line.strip()]
    parsed: list[TLEEntry] = []
    cursor = 0
    while cursor < len(lines):
        name = ""
        if not lines[cursor].startswith("1 "):
            name = lines[cursor].removeprefix("0 ").strip()
            cursor += 1
        if cursor + 1 >= len(lines):
            raise ValueError(tr_source("Incomplete TLE record"))
        parsed.append(_parse_pair(name, lines[cursor], lines[cursor + 1], source))
        cursor += 2
    if not parsed or (single and len(parsed) != 1):
        raise ValueError(tr_source("Paste one TLE record") if single else tr_source("No TLE records found"))
    return tuple(parsed)


def encode_tle(entries: Iterable[TLEEntry]) -> bytes:
    """序列化设备上传需要的 3LE 字节，保留两条固定列数据行。"""
    return "".join(f"0 {item.name}\n{item.line1}\n{item.line2}\n" for item in entries).encode("ascii")


class OrbitLibrary(QObject):
    """持有跨窗口缓存和按账户节流的单一查询调度器。"""

    changed = Signal()
    sync_requested = Signal()
    query_status_changed = Signal(str)

    def __init__(
        self,
        parent: QObject | None = None,
        path: Path | None = None,
        *,
        edition: Edition | None = None,
        clock: Callable[[], int] = lambda: time.time_ns() // 1000,
        credential_store: OrbitCredentials | None = None,
        client: SpaceTrackClient | None = None,
        seed_path: Path = _SEED_FILE,
    ) -> None:
        super().__init__(parent)
        self._clock = clock
        self._credentials_store = credential_store or OrbitCredentials(edition or build_edition())
        self._credentials: tuple[str, str] | None = None
        self._client = client or SpaceTrackClient(self)
        self._client.completed.connect(self._fetch_completed)
        self._credential_revision = 0
        self._pending: tuple[int, str, dict[int, int]] | None = None
        self._devices: dict[str, dict[int, int]] = {}
        self._prepasses: dict[tuple[str, int], int] = {}
        self._checked_passes: dict[tuple[str, int], int] = {}
        self.query_status = tr_source("Space-Track account is not configured")
        self._persistent = True
        path = path or (Path.home() / ".satellite_debug_tool" / "orbit.sqlite3")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._db = self._open(path)
        except (OSError, sqlite3.Error):
            self._persistent = False
            self._db = self._open(":memory:")
            self.query_status = tr_source("Orbit cache is unavailable")
            _LOG.warning("Cannot open persistent Orbit cache", exc_info=True)
        try:
            self._seed(seed_path)
        except (OSError, ValueError, sqlite3.Error):
            _LOG.warning("Cannot load the bundled Orbit catalog", exc_info=True)
        if self._persistent:
            try:
                self._credentials = self._credentials_store.load()
            except RuntimeError:
                self.query_status = tr_source("Space-Track credential store is unavailable")
            if self._credentials:
                self.query_status = (tr_source("Space-Track authentication failed")
                                     if self._account_state()[1] else tr_source("Space-Track ready"))

        self._timer = QTimer(self)
        self._timer.setInterval(30_000)
        self._timer.timeout.connect(self.tick)
        self._timer.start()

    @staticmethod
    def _open(path: Path | str) -> sqlite3.Connection:
        db = sqlite3.connect(path, timeout=0.2)
        try:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS tle (
                    norad_id INTEGER PRIMARY KEY, epoch_us INTEGER NOT NULL, name TEXT NOT NULL,
                    line1 TEXT NOT NULL, line2 TEXT NOT NULL, source TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS account (
                    id TEXT PRIMARY KEY, next_gp_us INTEGER NOT NULL, auth_paused INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS retry (
                    account TEXT NOT NULL, norad_id INTEGER NOT NULL, next_us INTEGER NOT NULL,
                    PRIMARY KEY (account, norad_id)
                );
            """)
        except sqlite3.Error:
            db.close()
            raise
        return db

    def _seed(self, path: Path) -> None:
        entries = parse_tle(path.read_text(encoding="ascii"), source=_SEED_CELESTRAK)
        with self._db:
            self._merge(replace(entry, source=_SEED_SATCHECKER) if entry.norad_id == 100615 else entry
                        for entry in entries)

    def entries(self) -> tuple[TLEEntry, ...]:
        return tuple(TLEEntry(*row) for row in self._db.execute("SELECT * FROM tle ORDER BY norad_id"))

    def _merge(self, entries: Iterable[TLEEntry]) -> int:
        newest: dict[int, TLEEntry] = {}
        for item in entries:
            old = newest.get(item.norad_id)
            if old is None or item.epoch_us > old.epoch_us:
                newest[item.norad_id] = item
        cursor = self._db.executemany(
            """INSERT INTO tle VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(norad_id) DO UPDATE
               SET epoch_us=excluded.epoch_us, name=excluded.name, line1=excluded.line1,
                   line2=excluded.line2, source=excluded.source
               WHERE excluded.epoch_us > tle.epoch_us""",
            ((item.norad_id, item.epoch_us, item.name, item.line1, item.line2, item.source)
             for item in newest.values()),
        )
        return cursor.rowcount

    def import_text(self, text: str, *, source: str = tr_source("Local import"), single: bool = False) -> int:
        """原子导入一批本地星历，仅保留每个 NORAD 的较新历元。"""
        entries = parse_tle(text, source=source, single=single)
        with self._db:
            changed_count = self._merge(entries)
        if changed_count:
            self.changed.emit()
        return changed_count

    def account_username(self) -> str:
        return self._credentials[0] if self._credentials else ""

    def configure_account(self, username: str, password: str) -> None:
        """保存账户，或在用户名和密码都为空时清除凭据。"""
        username = username.strip()
        if bool(username) != bool(password):
            raise RuntimeError(tr_source("Enter both the Space-Track username and password"))
        try:
            self._credentials_store.save(username, password)
            self._credentials = (username, password) if username else None
            self._credential_revision += 1
            if self._credentials:
                with self._db:
                    self._db.execute("UPDATE account SET auth_paused=0 WHERE id=?", (self._account_id(),))
        except sqlite3.Error as exc:
            raise RuntimeError(tr_source("Orbit cache is unavailable")) from exc
        self._set_status(tr_source("Space-Track ready") if username else tr_source("Space-Track account is not configured"))

    def _account_id(self) -> str:
        return sha256(self.account_username().casefold().encode("utf-8")).hexdigest()

    def _account_state(self) -> tuple[int, bool]:
        row = self._db.execute(
            "SELECT next_gp_us, auth_paused FROM account WHERE id=?", (self._account_id(),)
        ).fetchone()
        return (row[0], bool(row[1])) if row else (0, False)

    def _set_status(self, status: str) -> None:
        if status != self.query_status:
            self.query_status = status
            self.query_status_changed.emit(status)

    def set_device_catalog(self, device_key: str, epochs: Mapping[int, int]) -> None:
        """接收绑定设备身份的整份目录读回，供合批查新与仅更新已有项。"""
        candidate = dict(epochs)
        if self._devices.get(device_key) == candidate:
            return
        self._devices[device_key] = candidate

    def remove_device(self, device_key: str) -> None:
        self._devices.pop(device_key, None)
        for key in tuple(self._prepasses):
            if key[0] == device_key:
                del self._prepasses[key]
                self._checked_passes.pop(key, None)

    def schedule_prepass(self, device_key: str, norad_id: int, aos_utc_ms: int) -> None:
        aos_us = aos_utc_ms * 1000
        if (aos_us > self._clock() and norad_id not in _GEO_NORADS
                and norad_id in self._devices.get(device_key, {})):
            self._prepasses[(device_key, norad_id)] = aos_us

    @staticmethod
    def _refresh_age(norad_id: int) -> int:
        return 72 * _HOUR if norad_id in _GEO_NORADS else _DAY

    @staticmethod
    def _usable_candidate(entry: TLEEntry | None, epoch_us: int, at_us: int) -> bool:
        return (entry is not None and entry.source in _SYNC_SOURCES
                and entry.epoch_us > epoch_us and abs(at_us - entry.epoch_us) <= _EXPIRE)

    def _prepass(self, device_key: str, norad_id: int, now: int, epoch_us: int) -> int:
        aos = self._prepasses.get((device_key, norad_id), 0)
        return aos if 0 < aos - now <= _PREPASS_LEAD and aos - epoch_us > _PREPASS_AGE else 0

    def updates_for_device(self, device_key: str) -> tuple[TLEEntry, ...]:
        """筛选已存在、到龄且本地有较新有效数据的 NORAD。"""
        return self._cached_updates(device_key, {item.norad_id: item for item in self.entries()}, self._clock())

    def _cached_updates(self, device_key: str, entries: Mapping[int, TLEEntry], now: int) -> tuple[TLEEntry, ...]:
        result = []
        for norad_id, epoch_us in self._devices.get(device_key, {}).items():
            aos = self._prepass(device_key, norad_id, now, epoch_us)
            if (aos or now - epoch_us >= self._refresh_age(norad_id)):
                entry = entries.get(norad_id)
                if self._usable_candidate(entry, epoch_us, aos or now):
                    result.append(entry)
        return tuple(result)

    def _reserve_query(self, account: str, now: int) -> bool:
        """持久化查询额度，按账户在同一主机的工程与用户进程中互斥。"""
        with self._db:
            cursor = self._db.execute(
                """INSERT INTO account VALUES (?, ?, 0) ON CONFLICT(id) DO UPDATE
                   SET next_gp_us=excluded.next_gp_us
                   WHERE account.next_gp_us <= ? AND account.auth_paused=0""",
                (account, now + _HOUR, now),
            )
            return cursor.rowcount == 1

    def _due_lookups(
        self, entries: Mapping[int, TLEEntry], account: str, now: int
    ) -> tuple[dict[int, int], dict[tuple[str, int], int]]:
        epochs = {norad_id: entry.epoch_us for norad_id, entry in entries.items()}
        normal = {norad_id for norad_id, epoch in epochs.items() if now - epoch >= self._refresh_age(norad_id)}
        priority: dict[tuple[str, int], int] = {}
        for device_key, catalog in self._devices.items():
            for norad_id, epoch in catalog.items():
                epochs[norad_id] = max(epoch, epochs.get(norad_id, 0))
                entry = entries.get(norad_id)
                if now - epoch >= self._refresh_age(norad_id) and not self._usable_candidate(entry, epoch, now):
                    normal.add(norad_id)
                aos = self._prepass(device_key, norad_id, now, epoch)
                key = (device_key, norad_id)
                if aos and self._checked_passes.get(key) != aos:
                    if self._usable_candidate(entry, epoch, aos) and aos - entry.epoch_us <= _PREPASS_AGE:
                        self._checked_passes[key] = aos
                    else:
                        priority[key] = aos
        cooldown = dict(self._db.execute("SELECT norad_id, next_us FROM retry WHERE account=?", (account,)))
        urgent = sorted({norad_id for _, norad_id in priority})
        routine = sorted((norad_id for norad_id in normal.difference(urgent)
                          if cooldown.get(norad_id, 0) <= now),
                         key=lambda norad_id: (cooldown.get(norad_id, 0), norad_id))
        due_ids = (urgent + routine)[:_MAX_BATCH]
        return {norad_id: epochs[norad_id] for norad_id in due_ids}, priority

    @Slot()
    def tick(self) -> None:
        """推进一次缓存同步与到期 Internet 查询。"""
        try:
            self._tick()
        except sqlite3.Error:
            self._set_status(tr_source("Orbit cache is unavailable"))
            _LOG.warning("Orbit cache operation failed", exc_info=True)

    def _tick(self) -> None:
        now = self._clock()
        entries = {item.norad_id: item for item in self.entries()}
        for key, aos in tuple(self._prepasses.items()):
            if aos <= now:
                del self._prepasses[key]
                self._checked_passes.pop(key, None)
        if any(self._cached_updates(device, entries, now) for device in self._devices):
            self.sync_requested.emit()
        if not self._credentials or not self._persistent or self._pending is not None:
            return
        next_query, paused = self._account_state()
        if paused or now < next_query:
            return
        account = self._account_id()
        due, priority = self._due_lookups(entries, account, now)
        if not due or not self._reserve_query(account, now):
            return
        self._checked_passes.update({key: aos for key, aos in priority.items() if key[1] in due})
        self._pending = self._credential_revision, account, due
        self._set_status(tr_source("Checking Space-Track"))
        self._client.fetch(*self._credentials, tuple(due))

    @Slot(str, str)
    def _fetch_completed(self, status: str, contents: str) -> None:
        pending, self._pending = self._pending, None
        if pending is None or pending[0] != self._credential_revision:
            return
        _, account, due = pending
        try:
            self._publish_fetch(account, due, status, contents)
        except sqlite3.Error:
            self._set_status(tr_source("Orbit cache is unavailable"))
            _LOG.warning("Cannot commit Space-Track query result", exc_info=True)

    def _publish_fetch(self, account: str, due: dict[int, int], status: str, contents: str) -> None:
        now = self._clock()
        if status == "auth":
            with self._db:
                self._db.execute("UPDATE account SET auth_paused=1 WHERE id=?", (account,))
            self._set_status(tr_source("Space-Track authentication failed"))
            return
        if status == "limited":
            with self._db:
                self._db.execute(
                    "UPDATE account SET next_gp_us=max(next_gp_us, ?) WHERE id=?",
                    (self._retry_deadline(contents, now), account),
                )
            self._set_status(tr_source("Space-Track rate limit reached"))
            return
        if status != "ok":
            self._set_status(tr_source("Space-Track returned invalid TLE data") if status == "invalid"
                             else tr_source("Space-Track is unavailable"))
            return
        try:
            result = parse_tle(contents, source=_ONLINE_SOURCE) if contents.strip() else ()
        except ValueError:
            self._set_status(tr_source("Space-Track returned invalid TLE data"))
            return
        returned: dict[int, int] = {}
        for item in result:
            returned[item.norad_id] = max(item.epoch_us, returned.get(item.norad_id, 0))
        with self._db:
            changed_count = self._merge(item for item in result if item.norad_id in due)
            self._db.executemany(
                """INSERT INTO retry VALUES (?, ?, ?) ON CONFLICT(account, norad_id)
                   DO UPDATE SET next_us=excluded.next_us""",
                ((account, norad_id, now + 6 * _HOUR if returned.get(norad_id, 0) <= epoch else 0)
                 for norad_id, epoch in due.items()),
            )
        self._set_status(tr_source("Space-Track check complete"))
        if changed_count:
            self.changed.emit()
        self.sync_requested.emit()

    @staticmethod
    def _retry_deadline(raw: str, now: int) -> int:
        raw = raw.strip()
        if raw.isascii() and raw.isdecimal() and len(raw) < 8:
            return now + int(raw) * 1_000_000
        try:
            return int(parsedate_to_datetime(raw).timestamp() * 1_000_000)
        except (ValueError, TypeError, OverflowError):
            return now + _HOUR


def get_orbit_library(edition: Edition | None = None) -> OrbitLibrary:
    """在 Qt 应用对象上保留唯一的星历库和后台查询调度器。"""
    app = QCoreApplication.instance()
    if app is None:
        raise RuntimeError("Orbit library requires a Qt application")
    library = getattr(app, "_orbit_library", None)
    if library is None:
        library = OrbitLibrary(app, edition=edition)
        app._orbit_library = library
    return library
