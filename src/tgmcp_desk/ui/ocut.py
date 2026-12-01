"""OpenChatCut keep-alive relay: controller (start/stop/status) and its main-window tab."""

from __future__ import annotations

import threading
import time
from urllib.parse import urlsplit

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ..core import supervisor
from ..core.ocut_relay import MCP_PATH, OcutRelay
from ..core.settings import Settings

RETRY_SECONDS = 10


def _ago(ts: float | None) -> str:
    if not ts:
        return ""
    sec = int(time.time() - ts)
    if sec < 60:
        return f"{sec} 秒前"
    if sec < 3600:
        return f"{sec // 60} 分钟前"
    return f"{sec // 3600} 小时前"


class OcutController(QObject):
    """Owns the in-process relay; states mirror ServerController's: stopped/starting/running/error."""

    stateChanged = Signal(str, str)
    notify = Signal(str, str)

    def __init__(self, settings: Settings, parent: QObject | None = None):
        super().__init__(parent)
        self.settings = settings
        self.relay: OcutRelay | None = None
        self.state = "stopped"
        self.state_text = "未开启"
        self._log_lock = threading.Lock()
        self._next_try = 0.0
        self._warned_port = False
        self.timer = QTimer(self)
        self.timer.setInterval(2000)
        self.timer.timeout.connect(self._poll)

    # ----- log -----
    def _write_log(self, line: str) -> None:
        path = self.settings.ocut_log_path
        with self._log_lock:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                supervisor.rotate_log(path)
                with path.open("a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError:
                pass

    # ----- control -----
    def is_running(self) -> bool:
        return bool(self.relay and self.relay.running)

    def set_enabled(self, on: bool) -> None:
        self.settings.ocut_relay_enabled = on
        self.settings.save()
        if on:
            self._warned_port = False
            self.start()
        else:
            self.stop()

    def start(self) -> None:
        self.timer.start()
        if self.is_running():
            return
        port = int(self.settings.ocut_listen_port)
        relay = OcutRelay(port, self.settings.ocut_upstream, log=self._write_log)
        try:
            relay.start()
        except OSError as e:
            self.relay = None
            self._next_try = time.time() + RETRY_SECONDS
            self._write_log(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] 启动失败：{e}")
            self._set("error", f"端口 {port} 被占用")
            if not self._warned_port:
                self._warned_port = True
                self.notify.emit(
                    f"OpenChatCut 中转启动失败：端口 {port} 被占用。"
                    "如果还开着旧的中转（黑窗口或托盘脚本），关掉它，这里会每 10 秒自动重试。",
                    "warning",
                )
            return
        self.relay = relay
        self._warned_port = False
        self._poll()

    def stop(self) -> None:
        self.timer.stop()
        if self.relay:
            self.relay.stop()
        self.relay = None
        self._set("stopped", "未开启")

    def restart(self) -> None:
        if self.relay:
            self.relay.stop()
            self.relay = None
        self._warned_port = False
        self.start()

    def snapshot(self) -> dict:
        return self.relay.snapshot() if self.relay else {}

    def _poll(self) -> None:
        if not self.settings.ocut_relay_enabled:
            return
        if not self.is_running():
            if time.time() >= self._next_try:
                self.start()
            return
        online = self.relay.stats.get("upstream_online")
        if online is None:
            online = self.relay.upstream_online()
            self.relay.stats["upstream_online"] = online
        if online:
            self._set("running", "运行中 · OpenChatCut 在线")
        else:
            self._set("starting", "运行中 · OpenChatCut 没打开")

    def _set(self, state: str, text: str) -> None:
        if (state, text) != (self.state, self.state_text):
            self.state, self.state_text = state, text
            self.stateChanged.emit(state, text)


class OcutTab(QWidget):
    def __init__(self, settings: Settings, ocut: OcutController, log_view: QWidget):
        super().__init__()
        self.settings = settings
        self.ocut = ocut

        self.state = QLabel()
        f = self.state.font()
        f.setPointSize(f.pointSize() + 4)
        f.setBold(True)
        self.state.setFont(f)

        self.enabled = QCheckBox("启用 OpenChatCut 中转（随本程序启动）")
        self.enabled.setChecked(settings.ocut_relay_enabled)
        self.enabled.toggled.connect(ocut.set_enabled)
        restart = QPushButton("重启中转")
        restart.clicked.connect(ocut.restart)
        top = QHBoxLayout()
        top.addWidget(self.enabled)
        top.addStretch(1)
        top.addWidget(restart)

        cfg = QGroupBox("地址")
        self.port = QSpinBox()
        self.port.setRange(1024, 65535)
        self.port.setValue(int(settings.ocut_listen_port))
        self.upstream = QLineEdit(settings.ocut_upstream)
        save = QPushButton("保存并重启")
        save.clicked.connect(self._save)
        cl = QFormLayout(cfg)
        cl.addRow("中转监听（本机）", self.port)
        cl.addRow("OpenChatCut 地址", self.upstream)
        cl.addRow(save)

        info = QGroupBox("运行情况")
        self.session = QLabel("-")
        self.calls = QLabel("-")
        self.last = QLabel("-")
        self.error = QLabel("-")
        self.error.setWordWrap(True)
        il = QFormLayout(info)
        il.addRow("上游会话", self.session)
        il.addRow("已转发调用", self.calls)
        il.addRow("最近调用", self.last)
        il.addRow("最近错误", self.error)

        note = QLabel(
            "作用：Claude 经 Cloudflare MCP 门户调 OpenChatCut 时，门户每次调用都会新开一条连接，"
            "而 OpenChatCut 的编辑草稿绑在连接上，多步剪辑会断。中转自己和 OpenChatCut 保持一条固定连接，"
            "把门户发来的请求都转进这条连接。Cloudflare 隧道要指向上面的「中转监听」端口。"
            "只监听 127.0.0.1，不对外开放。"
        )
        note.setWordWrap(True)
        note.setStyleSheet("color: gray")

        lay = QVBoxLayout(self)
        lay.addWidget(self.state)
        lay.addLayout(top)
        row = QHBoxLayout()
        row.addWidget(cfg, 1)
        row.addWidget(info, 1)
        lay.addLayout(row)
        lay.addWidget(QLabel("中转日志"))
        lay.addWidget(log_view, 1)
        lay.addWidget(note)

        ocut.stateChanged.connect(self._state)
        self._state(ocut.state, ocut.state_text)
        self.timer = QTimer(self)
        self.timer.setInterval(2000)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()
        self.refresh()

    def _state(self, state: str, text: str) -> None:
        self.state.setText("OpenChatCut 中转：" + text)
        self.reload()

    def refresh(self) -> None:
        snap = self.ocut.snapshot()
        self.session.setText(snap.get("session") or "-")
        self.calls.setText(str(snap.get("calls", 0)) if snap else "-")
        last = snap.get("last_call")
        self.last.setText(f"{last}（{_ago(snap.get('last_call_at'))}）" if last else "-")
        err = snap.get("last_error")
        self.error.setText(f"{err}（{_ago(snap.get('last_error_at'))}）" if err else "-")

    def _save(self) -> None:
        up = self.upstream.text().strip()
        u = urlsplit(up)
        if u.scheme != "http" or not u.hostname or not u.port:
            QMessageBox.warning(self, "中转", "OpenChatCut 地址要写成 http://127.0.0.1:5199 这样。")
            return
        if u.port == self.port.value():
            QMessageBox.warning(self, "中转", "中转端口不能和 OpenChatCut 的端口一样。")
            return
        self.settings.ocut_listen_port = self.port.value()
        self.settings.ocut_upstream = f"http://{u.hostname}:{u.port}"
        self.settings.save()
        if self.settings.ocut_relay_enabled:
            self.ocut.restart()
        QMessageBox.information(self, "中转", f"已保存。OpenChatCut 接口路径固定为 {MCP_PATH}。")

    def reload(self) -> None:
        self.enabled.blockSignals(True)
        self.enabled.setChecked(self.settings.ocut_relay_enabled)
        self.enabled.blockSignals(False)
