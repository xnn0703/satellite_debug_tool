"""Space-Track GP 3LE 传输，异步执行登录和合批请求。"""

from __future__ import annotations

import json
from urllib.parse import urlencode

from PySide6.QtCore import QObject, QTimer, QUrl, Signal, Slot
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkCookieJar, QNetworkReply, QNetworkRequest


class SpaceTrackClient(QObject):
    """每批请求持有一份临时登录会话，结束后清理 cookies。"""

    completed = Signal(str, str)
    _HOST = "https://www.space-track.org"
    _TIMEOUT_MS = 20_000
    _MAX_RESPONSE_BYTES = 128 * 1024

    def __init__(self, parent: QObject) -> None:
        super().__init__(parent)
        self._network = QNetworkAccessManager(self)
        self._cookies = QNetworkCookieJar(self._network)
        self._network.setCookieJar(self._cookies)
        self._deadline = QTimer(self)
        self._deadline.setSingleShot(True)
        self._deadline.timeout.connect(self._timeout)
        self._reply: QNetworkReply | None = None
        self._catalog_path = ""
        self._login_pending = False

    @staticmethod
    def _request(url: str) -> QNetworkRequest:
        request = QNetworkRequest(QUrl(url))
        request.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute,
                             QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        request.setRawHeader(b"User-Agent", b"SoftHz Satellite Terminal Manager")
        return request

    def fetch(self, username: str, password: str, catalog_ids: tuple[int, ...]) -> None:
        """为指定的 NORAD 数值编号启动一次 GP 查询。"""
        ids = ",".join(str(item) for item in catalog_ids)
        self._catalog_path = (f"/basicspacedata/query/class/gp/NORAD_CAT_ID/{ids}"
                              "/decay_date/null-val/epoch/%3Enow-10/format/3le/emptyresult/show")
        self._login_pending = True
        request = self._request(self._HOST + "/ajaxauth/login")
        request.setHeader(QNetworkRequest.KnownHeaders.ContentTypeHeader, "application/x-www-form-urlencoded")
        payload = urlencode({"identity": username, "password": password}).encode("ascii")
        self._watch(self._network.post(request, payload))

    def _watch(self, reply: QNetworkReply) -> None:
        self._reply = reply
        reply.finished.connect(self._request_finished)
        self._deadline.start(self._TIMEOUT_MS)

    @Slot()
    def _timeout(self) -> None:
        if self._reply is not None:
            self._reply.abort()

    @Slot()
    def _request_finished(self) -> None:
        self._deadline.stop()
        reply, self._reply = self._reply, None
        if reply is None:
            return
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        error = reply.error()
        payload = bytes(reply.read(self._MAX_RESPONSE_BYTES + 1))
        retry_after = bytes(reply.rawHeader("Retry-After")).decode("ascii", errors="ignore")
        reply.deleteLater()
        if status in (401, 403) or (status is not None and 300 <= int(status) < 400):
            self._complete("auth", "")
            return
        if status == 429:
            self._complete("limited", retry_after)
            return
        if error != QNetworkReply.NetworkError.NoError or status != 200:
            self._complete("network", "")
            return
        if len(payload) > self._MAX_RESPONSE_BYTES:
            self._complete("invalid", "")
            return
        if self._login_pending:
            try:
                result = json.loads(payload)
            except (UnicodeError, ValueError):
                result = None
            if isinstance(result, dict) and result.get("error"):
                self._complete("auth", "")
                return
            if not self._cookies.cookiesForUrl(QUrl(self._HOST + self._catalog_path)):
                self._complete("auth", "")
                return
            self._login_pending = False
            self._watch(self._network.get(self._request(self._HOST + self._catalog_path)))
            return
        try:
            contents = payload.decode("ascii")
        except UnicodeError:
            self._complete("invalid", "")
            return
        self._complete("ok", "" if contents.strip() in ("No results found", "No results found.") else contents)

    def _complete(self, status: str, contents: str) -> None:
        self._cookies.deleteLater()
        self._cookies = QNetworkCookieJar(self._network)
        self._network.setCookieJar(self._cookies)
        self.completed.emit(status, contents)
