"""单实例守卫：第二次启动通过本地套接字通知已有实例露脸，而不是再开一份。"""
from __future__ import annotations

import ctypes
import getpass
import sys
from ctypes import wintypes

from PySide6.QtCore import QObject, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

ASFW_ANY = -1
ERROR_ALREADY_EXISTS = 183

if sys.platform == "win32":
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    _k32.CreateMutexW.restype = wintypes.HANDLE
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]


def _allow_foreground() -> None:
    """第二次启动通常拥有前台权限；转授给已有实例，聚焦才不会被前台锁拦下。"""
    try:
        ctypes.windll.user32.AllowSetForegroundWindow(ASFW_ANY)
    except Exception:
        pass


def default_name() -> str:
    """按用户区分：同一台机器不同 Windows 账户可以各跑一份。"""
    user = getpass.getuser() or "user"
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in user)
    return f"transE-single-{safe}"


class SingleInstance(QObject):
    show_requested = Signal()

    def __init__(self, name: str | None = None):
        super().__init__()
        self.name = name or default_name()
        self._server: QLocalServer | None = None
        self._mutex = None

    def _wake(self, attempts: int = 1) -> bool:
        """给已有实例发露脸请求；首实例繁忙时单次探测可能超时，可重试。"""
        for _ in range(max(1, attempts)):
            sock = QLocalSocket()
            sock.connectToServer(self.name)
            if sock.waitForConnected(250):
                _allow_foreground()
                sock.write(b"show\n")
                sock.flush()
                sock.waitForBytesWritten(250)
                sock.disconnectFromServer()
                sock.close()
                return True
            sock.abort()
            sock.close()
        return False

    def try_start(self) -> bool:
        """拿到守卫返回 True；已有实例则唤醒它并返回 False。"""
        if sys.platform == "win32":
            # Windows 的命名管道允许多个同名监听（QLocalServer.listen 不互斥），
            # 套接字探测又可能在首实例繁忙时超时——两者都会放进第二个实例。
            # 命名互斥体由内核保证原子性：已存在即说明首实例活着。
            h = _k32.CreateMutexW(None, False, self.name)
            if h and ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
                self._wake(attempts=3)
                _k32.CloseHandle(h)
                return False
            self._mutex = h
        elif self._wake():
            return False

        srv = QLocalServer(self)
        srv.newConnection.connect(self._on_new_connection)
        if not srv.listen(self.name):
            # Unix：崩溃可能残留套接字文件，清掉重试。
            # Windows 走到这里说明互斥体没拿到（API 失败），同样兜底。
            QLocalServer.removeServer(self.name)
            if not srv.listen(self.name):
                srv.close()
                return False
        self._server = srv
        return True

    def _on_new_connection(self) -> None:
        if self._server is None:
            return
        # 只要是本机连上来的第二个实例就露脸；不再依赖消息是否及时可读，
        # Windows 上 newConnection 与 pending 状态有竞态，读数据会漏掉唤醒。
        self.show_requested.emit()
        while self._server.hasPendingConnections():
            conn = self._server.nextPendingConnection()
            if conn is not None:
                conn.disconnectFromServer()
                conn.deleteLater()

    def close(self) -> None:
        if self._server is not None:
            self._server.close()
            QLocalServer.removeServer(self.name)
            self._server = None
        if self._mutex is not None:
            _k32.CloseHandle(self._mutex)
            self._mutex = None
