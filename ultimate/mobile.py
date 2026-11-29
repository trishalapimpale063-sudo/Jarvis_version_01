"""Ultimate → Anywhere: real relay status, in-app pairing with a QR code, approval and disconnect.

All network calls run on a worker thread; the Qt thread only updates widgets. The enrollment
secret is typed here, used once for enrollment and never stored.
"""
import io
import socket
import threading
from pathlib import Path

from PyQt6.QtCore import QObject, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices, QGuiApplication, QPixmap
from PyQt6.QtWidgets import (QDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton,
                             QVBoxLayout, QWidget)

from .panel import STYLE, plain


def _qr_pixmap(text, size=220):
    try:
        import qrcode

        img = qrcode.make(text, border=2)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        pm = QPixmap()
        pm.loadFromData(buf.getvalue())
        return pm.scaled(size, size, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.FastTransformation)
    except Exception:
        return None


def _error_text(exc):
    import requests

    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        code = exc.response.status_code
        try:
            msg = exc.response.json().get("message") or exc.response.json().get("detail")
        except Exception:
            msg = None
        if code == 403:
            return "The relay rejected the enrollment secret."
        if code == 409:
            return "The pairing expired or was already used. Start over."
        return f"Relay error {code}: {msg or 'request refused'}"
    if isinstance(exc, requests.RequestException):
        return "Could not reach the relay. Check the address and your internet connection."
    return str(exc) or type(exc).__name__


class _WorkerResults(QObject):
    done = pyqtSignal(str, object, object)


class Mobile(QDialog):

    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("Jarvis Ultimate · Anywhere")
        self.setStyleSheet(STYLE)
        self.resize(520, 300)
        self._busy = False
        self._candidate = None
        self._shown_link = None
        # Workers can outlive the dialog. Qt disconnects the deleted receiver,
        # while this parentless signal object lives until the last worker exits.
        self._results = _WorkerResults()
        self._results.done.connect(self._finished)

        layout = QVBoxLayout(self)
        self.label = plain()
        self.label.setObjectName("ultimate_state")
        self.label.setWordWrap(True)
        layout.addWidget(self.label)
        self.detail = plain()
        self.detail.setWordWrap(True)
        layout.addWidget(self.detail)

        # ── not paired: private Tailscale network (free) or a cloud relay ─────
        self.start_box = QWidget()
        sv = QVBoxLayout(self.start_box)
        sv.setContentsMargins(0, 4, 0, 0)
        head = plain("Private network (Tailscale) · free, nothing on the public internet")
        head.setObjectName("ultimate_state")
        sv.addWidget(head)
        self.checklist = plain("Checking Tailscale…")
        self.checklist.setWordWrap(True)
        sv.addWidget(self.checklist)
        trow = QHBoxLayout()
        self.dns_btn = QPushButton("Open Tailscale HTTPS settings")
        self.dns_btn.clicked.connect(lambda: QDesktopServices.openUrl(QUrl("https://login.tailscale.com/admin/dns")))
        self.share_btn = QPushButton("Share Jarvis on my tailnet")
        self.share_btn.clicked.connect(self._share)
        self.private_btn = QPushButton("Start pairing")
        self.private_btn.clicked.connect(self._start_private)
        for b in (self.dns_btn, self.share_btn, self.private_btn):
            trow.addWidget(b)
        sv.addLayout(trow)

        self.name = QLineEdit(socket.gethostname()[:60])
        nform = QFormLayout()
        nform.addRow("Laptop name", self.name)
        sv.addLayout(nform)

        self.cloud_toggle = QPushButton("Use a cloud relay instead ▸")
        self.cloud_toggle.setFlat(True)
        self.cloud_toggle.clicked.connect(lambda: self.cloud_box.setVisible(self.cloud_box.isHidden()))
        sv.addWidget(self.cloud_toggle, 0, Qt.AlignmentFlag.AlignLeft)
        self.cloud_box = QWidget()
        form = QFormLayout(self.cloud_box)
        form.setContentsMargins(0, 0, 0, 0)
        self.server = QLineEdit()
        self.server.setPlaceholderText("https://jarvis-anywhere-….run.app")
        self.secret = QLineEdit()
        self.secret.setEchoMode(QLineEdit.EchoMode.Password)
        self.secret.setPlaceholderText("from your password manager (used once, not saved)")
        form.addRow("Relay address", self.server)
        form.addRow("Enrollment secret", self.secret)
        self.start_btn = QPushButton("Start pairing with cloud relay")
        self.start_btn.clicked.connect(self._start)
        form.addRow("", self.start_btn)
        self.cloud_box.hide()
        sv.addWidget(self.cloud_box)
        layout.addWidget(self.start_box)
        self._ts = None                     # last Tailscale state from the worker thread
        self._ts_busy = False

        # ── pending: QR + link + approval ──────────────────────────────────
        self.pair_box = QWidget()
        pv = QVBoxLayout(self.pair_box)
        pv.setContentsMargins(0, 4, 0, 0)
        row = QHBoxLayout()
        self.qr = QLabel()
        self.qr.setFixedSize(224, 224)
        self.qr.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.qr.setStyleSheet("background:#ffffff;border-radius:6px;")
        row.addWidget(self.qr)
        steps = plain("On your Android phone:\n1. Turn Tailscale on (private network) or sign in to your cloud relay.\n"
                      "2. Scan this code with the camera, or open the link.\n3. Tap Request pairing.\n"
                      "4. Check the account shown here, then press Approve.")
        steps.setWordWrap(True)
        row.addWidget(steps, 1)
        pv.addLayout(row)
        self.link = QLineEdit()
        self.link.setReadOnly(True)
        pv.addWidget(self.link)
        btns = QHBoxLayout()
        self.copy_btn = QPushButton("Copy link")
        self.copy_btn.clicked.connect(lambda: QGuiApplication.clipboard().setText(self.link.text()))
        self.approve_btn = QPushButton("Approve")
        self.approve_btn.clicked.connect(self._approve)
        self.cancel_btn = QPushButton("Cancel pairing")
        self.cancel_btn.clicked.connect(self._disconnect)
        for b in (self.copy_btn, self.approve_btn, self.cancel_btn):
            btns.addWidget(b)
        pv.addLayout(btns)
        layout.addWidget(self.pair_box)

        # ── paired ─────────────────────────────────────────────────────────
        self.paired_box = QWidget()
        hv = QHBoxLayout(self.paired_box)
        hv.setContentsMargins(0, 4, 0, 0)
        self.disconnect_btn = QPushButton("Disconnect this laptop")
        self.disconnect_btn.clicked.connect(self._disconnect)
        hv.addWidget(self.disconnect_btn)
        hv.addStretch()
        layout.addWidget(self.paired_box)

        guide = QPushButton("Open Android setup and revocation guide")
        guide.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(
            str(Path(__file__).resolve().parents[1] / "anywhere" / "README.md"))))
        layout.addWidget(guide)
        layout.addStretch()

        self.timer = QTimer(self, interval=1200)
        self.timer.timeout.connect(self.refresh)
        self._poll_tick = 3                 # so the first refresh checks Tailscale straight away

    # ── lifecycle ──────────────────────────────────────────────────────────
    def showEvent(self, event):
        super().showEvent(event)
        self.timer.start()

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def _vault(self):
        from integrations.credential_vault import VAULT
        return VAULT

    def _run(self, op, fn, *args):
        if self._busy:
            return
        self._busy = True
        for b in (self.start_btn, self.private_btn, self.share_btn, self.approve_btn, self.cancel_btn,
                  self.disconnect_btn):
            b.setEnabled(False)

        def work():
            try:
                self._results.done.emit(op, fn(*args), None)
            except Exception as exc:                     # reported in the dialog, never raised into Qt
                self._results.done.emit(op, None, exc)

        threading.Thread(target=work, name=f"anywhere-{op}", daemon=True).start()

    def _finished(self, op, result, error):
        if op == "ts":                                   # background Tailscale check, not a user action
            self._ts_busy = False
            self._ts = result if error is None else None
            self.refresh(poll=False)
            return
        self._busy = False
        for b in (self.start_btn, self.private_btn, self.share_btn, self.approve_btn, self.cancel_btn,
                  self.disconnect_btn):
            b.setEnabled(True)
        if op == "start":
            self.secret.clear()
        if op == "check":
            if error is None:
                self._candidate = (result or {}).get("candidate")
            self.refresh()
            return
        if error is not None:
            QMessageBox.warning(self, "Anywhere", _error_text(error))
        if op == "approve" and error is None:
            self._candidate = None
        self.refresh()

    # ── actions ────────────────────────────────────────────────────────────
    def _start(self):
        from anywhere import pairing

        url = self.server.text().strip().rstrip("/")
        vault, secret, name = self._vault(), self.secret.text(), self.name.text()
        local = url.startswith("http://127.0.0.1")          # loopback test relay only; anything else must be HTTPS
        self._run("start", lambda: pairing.start(vault, url, secret, name, local=local))

    def _share(self):
        from anywhere import private
        from anywhere.gateway import request_restart

        vault = self._vault()

        def work():
            conf = private.enable(vault)
            request_restart()                            # Jarvis starts the relay on 127.0.0.1
            return private.share(conf["port"])

        self._run("share", work)

    def _start_private(self):
        from anywhere import pairing, private

        vault, name, public = self._vault(), self.name.text(), private.public_url(self._ts or {})
        self._run("start", lambda: pairing.start_private(vault, name, public))

    def _poll_tailscale(self):
        if self._ts_busy:
            return
        from anywhere import private

        self._ts_busy = True

        def work():
            try:
                state = private.tailscale_state()
                conf = private.settings(self._vault())
                state["enabled"] = bool(conf.get("enabled"))
                state["relay"] = private.RELAY.running()
                state["relay_error"] = private.RELAY.error
                state["shared"] = state["running"] and private.serving(conf.get("port") or private.DEFAULT_PORT)
                self._results.done.emit("ts", state, None)
            except Exception as exc:
                self._results.done.emit("ts", None, exc)

        threading.Thread(target=work, name="anywhere-tailscale", daemon=True).start()

    def _checklist(self):
        s = self._ts
        if s is None:
            return "Checking Tailscale…", False, False, False
        mark = lambda ok: "✓" if ok else "✗"            # noqa: E731
        lines = [f"{mark(s['installed'])} Tailscale installed on this laptop"
                 + ("" if s["installed"] else " — install it from tailscale.com/download")]
        lines.append(f"{mark(s['running'])} Signed in" + (f" as {s['login']}" if s.get("login") else
                     " — open Tailscale from the taskbar and sign in"))
        lines.append(f"{mark(s['https'])} HTTPS name" + (f": {s['dns']}" if s["https"] else
                     " — turn on HTTPS Certificates in Tailscale's DNS settings"))
        lines.append(f"{mark(s['relay'])} Jarvis relay running on this laptop only (127.0.0.1)"
                     + (f" — {s['relay_error']}" if s.get("relay_error") else
                        "" if s["relay"] else " — press Share; Jarvis must be open"))
        lines.append(f"{mark(s['shared'])} Shared with your own devices (not public)")
        lines.append("On the phone: install Tailscale from the Play Store and sign in with the same account.")
        can_share = s["running"] and s["https"] and not (s["shared"] and s["relay"])
        ready = s["running"] and s["https"] and s["shared"] and s["relay"]
        return "\n".join(lines), not s["https"], can_share, ready

    def _approve(self):
        from anywhere import pairing

        cand = self._candidate
        if not cand:
            return
        ok = QMessageBox.question(self, "Approve phone",
                                  f"Allow this account to send commands to this laptop?\n\n"
                                  f"{cand.get('email')}\nAccount ID: {cand.get('uid')}")
        if ok == QMessageBox.StandardButton.Yes:
            self._run("approve", pairing.approve, self._vault(), cand["uid"])

    def _disconnect(self):
        from anywhere import pairing

        ok = QMessageBox.question(self, "Disconnect", "Remove this laptop's pairing? Pending phone commands will no "
                                  "longer run here. Revoke the laptop from the phone too.")
        if ok == QMessageBox.StandardButton.Yes:
            self._candidate = None
            self._run("disconnect", pairing.disconnect, self._vault())

    # ── view ───────────────────────────────────────────────────────────────
    def refresh(self, poll=True):
        from anywhere import pairing
        from anywhere.gateway import relay_status

        try:
            record = pairing.profile(self._vault())
        except Exception as exc:
            record = None
            self.detail.setText(f"Protected settings could not be read ({type(exc).__name__}).")
        pending = bool(record) and not record.get("active")
        active = bool(record) and record.get("active")
        self.start_box.setVisible(not record)
        self.pair_box.setVisible(pending)
        self.paired_box.setVisible(bool(active))
        self.label.setText(relay_status())

        if active:
            self.detail.setText(f"Paired with {record['server']}\nLaptop ID {record['id']}. "
                                "Phone commands run only while Jarvis is open and the laptop is awake.")
        elif pending:
            left = pairing.seconds_left(record)
            url = pairing.link(record)
            if url != self._shown_link:
                pm = _qr_pixmap(url)
                self.qr.setPixmap(pm) if pm is not None else self.qr.setText("QR unavailable — use the link")
                self.link.setText(url)
                self._shown_link = url
            if left == 0:
                self.detail.setText("This pairing link expired. Press Cancel pairing, then start again.")
            elif self._candidate:
                self.detail.setText(f"Pairing request from {self._candidate.get('email')} — check it, then Approve."
                                    + (f"  ({left}s left)" if left is not None else ""))
            else:
                self.detail.setText("Waiting for your phone to request pairing…"
                                    + (f"  ({left}s left)" if left is not None else ""))
            self.approve_btn.setEnabled(bool(self._candidate) and not self._busy)
            self._poll_tick = (self._poll_tick + 1) % 2          # ask the relay every ~2.4 s
            if not self._candidate and left != 0 and self._poll_tick == 0 and not self._busy:
                self._run("check", pairing.check, self._vault())
        else:
            self._shown_link = None
            text, need_https, can_share, ready = self._checklist()
            self.checklist.setText(text)
            self.dns_btn.setVisible(need_https)
            self.share_btn.setEnabled(can_share and not self._busy)
            self.private_btn.setEnabled(ready and not self._busy)
            self.detail.setText("Pair your Android phone through your private Tailscale network. "
                                "No port is opened to the internet and no cloud account is needed.")
            self._poll_tick = (self._poll_tick + 1) % 4         # Tailscale check every ~5 s
            if poll and self._poll_tick == 0:
                self._poll_tailscale()
