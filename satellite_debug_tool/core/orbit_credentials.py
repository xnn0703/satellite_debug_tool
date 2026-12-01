"""系统凭据库中的 Space-Track 账户。"""

from __future__ import annotations

import json
import sys

from satellite_debug_tool.edition import Edition
from satellite_debug_tool.i18n import tr_source


class OrbitCredentials:
    """工程版和用户版使用独立的原生凭据项。"""

    _ENTRY = "account"

    def __init__(self, edition: Edition) -> None:
        self._service = f"SoftHz Space-Track ({edition.value})"

    @staticmethod
    def _backend():
        if sys.platform == "darwin":
            from keyring.backends.macOS import Keyring

            return Keyring()
        if sys.platform == "win32":
            from keyring.backends.Windows import WinVaultKeyring

            return WinVaultKeyring()
        raise RuntimeError("System credential store is unavailable")

    def load(self) -> tuple[str, str] | None:
        """取得当前系统用户保存的凭据。"""
        if sys.platform not in ("darwin", "win32"):
            return None
        try:
            raw = self._backend().get_password(self._service, self._ENTRY)
            if raw is None:
                return None
            record = json.loads(raw)
            if not isinstance(record, list) or len(record) != 2:
                raise ValueError("Invalid Space-Track credentials")
            username, password = record
            if isinstance(username, str) and isinstance(password, str) and username and password:
                return username, password
        except Exception as exc:
            raise RuntimeError(tr_source("Cannot read Space-Track account from the system credential store")) from exc
        raise RuntimeError(tr_source("Invalid Space-Track credential entry"))

    def save(self, username: str, password: str) -> None:
        """更新或删除当前系统用户的凭据。"""
        try:
            backend = self._backend()
            if username:
                backend.set_password(self._service, self._ENTRY, json.dumps([username, password]))
            elif backend.get_password(self._service, self._ENTRY) is not None:
                backend.delete_password(self._service, self._ENTRY)
        except Exception as exc:
            raise RuntimeError(tr_source("Cannot change Space-Track account in the system credential store")) from exc
