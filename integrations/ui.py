"""
integrations/ui.py — Settings → Integrations: the Integration Manager.

Sections: Communication · Email and Productivity · Developer Tools · Storage · Custom Integrations (MCP servers) ·
AI Providers (status and test only; keys stay in "API Key & Setup") · Advanced Developer Tools (native actions and the
custom Python plugins from the existing Plugin Manager).

Every row shows the real state from the registry (never assumed), the time of the last check and of the last success,
the error if any, and what the connector can do. Connect, Test and Disconnect run on worker threads.
"""
from __future__ import annotations

import time

from PyQt6.QtCore import QObject, Qt, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices, QFont
from PyQt6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QFrame, QHBoxLayout, QLabel,
                             QLineEdit, QMessageBox, QPushButton, QVBoxLayout, QWidget)

from integrations import base_connector as bc
from integrations import connection_manager as cm

def _theme() -> dict:
    """Colours from the main window's palette (ui.C) when it is loaded, so this page
    follows the user's accent; otherwise the same defaults ui.py ships with.
    sys.modules is checked instead of importing ui, which would start its
    telemetry thread just to read a few colour strings."""
    import sys as _sys
    c = getattr(_sys.modules.get("ui"), "C", None)
    g = (lambda n, d: getattr(c, n, d)) if c is not None else (lambda n, d: d)
    return {"PRI": g("PRI", "#36d0f5"), "TEXT": g("TEXT", "#d3ecf5"), "DIM": g("TEXT_DIM", "#5f8193"),
            "BORDER": g("BORDER_B", "#1d4a63"), "AMBER": g("ACC", "#ffa94d"), "RED": g("RED", "#ff5a6e"),
            "GREEN": g("GREEN", "#4fe3a6"), "BG": g("PANEL", "#060d14")}


_T = _theme()
PRI, TEXT, DIM, BORDER, AMBER, RED, GREEN = (_T[k] for k in ("PRI", "TEXT", "DIM", "BORDER", "AMBER", "RED", "GREEN"))
_FIELD = f"background: rgba(0,0,0,0.25); color: {TEXT}; border: 1px solid {BORDER}; border-radius: 4px; padding: 4px;"
_STATUS = {bc.CONNECTED: ("● Connected", GREEN), bc.ERROR: ("● Error", RED), bc.DISCONNECTED: ("○ Disconnected", DIM),
           bc.NOT_CONFIGURED: ("○ Not set up", DIM), bc.UNAVAILABLE: ("○ Unavailable", DIM),
           bc.NEEDS_APPROVAL: ("◐ Needs your approval", AMBER)}
_STATUS[bc.UNVERIFIED] = ("◐ Sign-in unverified", AMBER)
_SIGN_IN = {"instagram_web": ("Open Instagram", "https://www.instagram.com/"),
            "whatsapp_desktop": ("Open WhatsApp", "whatsapp://")}


def _btn(text: str, primary: bool = False) -> QPushButton:
    b = QPushButton(text)
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    b.setFixedHeight(26)
    b.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold if primary else QFont.Weight.Normal))
    b.setStyleSheet(f"""QPushButton {{ background: {'rgba(54,208,245,0.14)' if primary else 'transparent'}; color: {PRI if primary else TEXT};
        border: 1px solid {PRI if primary else BORDER}; border-radius: 4px; padding: 0 10px; }}
        QPushButton:hover {{ background: rgba(54,208,245,0.22); color: white; }} QPushButton:disabled {{ color: {DIM}; }}""")
    return b


def _lbl(text: str, size: int = 9, color: str = TEXT, bold: bool = False) -> QLabel:
    lab = QLabel(text)
    lab.setFont(QFont("Segoe UI", size, QFont.Weight.Bold if bold else QFont.Weight.Normal))
    lab.setStyleSheet(f"color: {color}; background: transparent; border: none;")
    lab.setWordWrap(True)
    return lab


def _when(t) -> str:
    if not t:
        return "never"
    d = time.time() - float(t)
    return "just now" if d < 60 else f"{int(d // 60)} min ago" if d < 3600 else time.strftime("%d %b %H:%M", time.localtime(t))


class _Bridge(QObject):
    done = pyqtSignal(str, bool, str)
    changed = pyqtSignal()


class FieldsDialog(QDialog):
    def __init__(self, row: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Set up {row['name']}")
        self.setStyleSheet(f"background: #060d14; color: {TEXT};")
        lay = QVBoxLayout(self)
        lay.addWidget(_lbl(row["description"], 9, DIM))
        if row.get("docs"):
            lay.addWidget(_lbl("Where to get these: " + row["docs"], 8, DIM))
        form = QFormLayout()
        self.inputs = {}
        for f in row["fields"]:
            e = QLineEdit("" if f["secret"] else str(row["settings"].get(f["key"]) or f.get("default") or ""))
            e.setStyleSheet(_FIELD)
            if f["secret"]:
                e.setEchoMode(QLineEdit.EchoMode.Password)
                e.setPlaceholderText("stored encrypted on this PC; leave blank to keep the saved one")
            form.addRow(_lbl(f["label"] + ("" if f["required"] else " (optional)")), e)
            if f.get("help"):
                form.addRow(_lbl(f["help"], 8, DIM))
            self.inputs[f["key"]] = e
        lay.addLayout(form)
        if row["auth"] == "oauth":
            lay.addWidget(_lbl("Connect opens your browser to sign in. JARVIS first asks only for read access; sending or "
                               "deleting is asked for separately when you enable it.", 8, AMBER))
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.button(QDialogButtonBox.StandardButton.Ok).setText("Connect")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def values(self) -> dict:
        return {k: e.text() for k, e in self.inputs.items()}


class McpDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Add an MCP server")
        self.setStyleSheet(f"background: #060d14; color: {TEXT};")
        lay = QVBoxLayout(self)
        lay.addWidget(_lbl("Only add servers you trust. A new server stays switched off until you approve it, and any tool "
                           "that is not marked read-only asks you before every use.", 8, AMBER))
        form = QFormLayout()
        self.name, self.cmd, self.args, self.url, self.token = (QLineEdit() for _ in range(5))
        self.kind = QComboBox()
        self.kind.addItems(["stdio", "http"])
        self.token.setEchoMode(QLineEdit.EchoMode.Password)
        for w in (self.name, self.cmd, self.args, self.url, self.token, self.kind):
            w.setStyleSheet(_FIELD)
        self.cmd.setPlaceholderText("e.g. npx or C:\\tools\\server.exe")
        self.args.setPlaceholderText("e.g. -y @modelcontextprotocol/server-filesystem C:\\Users\\me\\Documents")
        self.url.setPlaceholderText("https://example.com/mcp  (http transport)")
        for label, w in (("Name", self.name), ("Transport", self.kind), ("Command (stdio)", self.cmd), ("Arguments (stdio)", self.args),
                         ("URL (http)", self.url), ("Bearer token (http, optional)", self.token)):
            form.addRow(_lbl(label), w)
        lay.addLayout(form)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)


class IntegrationsPage(QWidget):
    def __init__(self, reg=None, parent=None):
        super().__init__(parent)
        from integrations.integration_registry import registry
        self.reg = reg or registry()
        self._bridge = _Bridge()
        self._bridge.done.connect(self._on_done)
        self._bridge.changed.connect(self.refresh)
        unsubscribe = self.reg.on_change(lambda: self._bridge.changed.emit())
        self.destroyed.connect(lambda *_: unsubscribe())
        self.lay = QVBoxLayout(self)
        self.lay.setSpacing(6)
        self._check_summary = ""
        self.refresh()

    def _clear(self) -> None:
        while self.lay.count():
            it = self.lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.deleteLater()

    def refresh(self) -> None:
        self._clear()
        self.lay.addWidget(_lbl("Integrations", 12, PRI, True))
        checking = cm.busy("all_integrations")
        check = _btn("Checking integrations…" if checking else "Check available integrations")
        check.setEnabled(not checking)
        check.clicked.connect(self._test_all)
        self.lay.addWidget(check)
        if self._check_summary:
            self.lay.addWidget(_lbl(self._check_summary, 9, TEXT))
        self.lay.addWidget(_lbl("Real connections to outside services. A service shows Connected only after JARVIS has actually "
                                "reached it with your credentials. Secrets are encrypted on this PC (Windows DPAPI).", 8, DIM))
        rows = self.reg.list_for_ui()
        for cat in ("Communication", "Email and Productivity", "Developer Tools", "Storage"):
            items = [r for r in rows if r["category"] == cat]
            self._section(cat, items, empty="No connectors in this group yet." if cat == "Storage" else "")
        self._section("Custom Integrations (MCP servers)", [r for r in rows if r["category"] == "Custom Integrations"],
                      empty="No MCP servers added.", add_mcp=True)
        self._providers()
        self._advanced()
        self.lay.addStretch(1)

    def _section(self, title: str, items: list, empty: str = "", add_mcp: bool = False) -> None:
        head = QHBoxLayout()
        head.addWidget(_lbl(title, 10, PRI, True))
        head.addStretch(1)
        if add_mcp:
            b = _btn("+ Add MCP server")
            b.clicked.connect(self._add_mcp)
            head.addWidget(b)
        box = QWidget()
        box.setLayout(head)
        self.lay.addWidget(box)
        if not items and empty:
            self.lay.addWidget(_lbl(empty, 8, DIM))
        for r in items:
            self.lay.addWidget(self._row(r))

    def _row(self, r: dict) -> QWidget:
        card = QFrame()
        card.setStyleSheet(f"QFrame {{ border: 1px solid {BORDER}; border-radius: 6px; background: rgba(0,0,0,0.18); }}")
        v = QVBoxLayout(card)
        v.setContentsMargins(10, 6, 10, 6)
        top = QHBoxLayout()
        top.addWidget(_lbl(f"{r['icon']}  {r['name']}", 10, TEXT, True))
        txt, col = _STATUS.get(r["status"], (r["status"], DIM))
        if cm.busy(r["id"]):
            txt, col = "… working", AMBER
        top.addWidget(_lbl(txt, 9, col, True))
        top.addStretch(1)
        is_mcp = r["id"].startswith("mcp_")
        needs_approval = is_mcp and (r["status"] == bc.NEEDS_APPROVAL or not self._approved(r["id"]))
        can_recheck = r["enabled"] and r["status"] in (bc.CONNECTED, bc.UNVERIFIED, bc.ERROR)
        if needs_approval:
            b = _btn("Approve", True)
            b.clicked.connect(lambda _, cid=r["id"]: self._approve(cid))
            top.addWidget(b)
        if r["id"] in _SIGN_IN and r["status"] != bc.CONNECTED:
            label, url = _SIGN_IN[r["id"]]
            b = _btn(label)
            b.clicked.connect(lambda _, url=url: self._open_sign_in(url))
            top.addWidget(b)
        if can_recheck and not needs_approval:
            b = _btn("Check sign-in" if r["auth"] == "app" else "Test")
            b.clicked.connect(lambda _, cid=r["id"]: self._test(cid))
            top.addWidget(b)
            b = _btn("Disconnect")
            b.clicked.connect(lambda _, row=r: self._disconnect(row))
            top.addWidget(b)
        if not needs_approval and (not can_recheck or r["status"] == bc.ERROR and r["auth"] != "app"):
            b = _btn("Connect", True)
            b.clicked.connect(lambda _, row=r: self._connect(row))
            top.addWidget(b)
        if is_mcp:
            b = _btn("Remove")
            b.clicked.connect(lambda _, cid=r["id"]: self._remove_mcp(cid))
            top.addWidget(b)
        v.addLayout(top)
        v.addWidget(_lbl(r["description"], 8, DIM))
        if r["auth"] == "app" and r["status"] != bc.CONNECTED:
            v.addWidget(_lbl(r["docs"] + " Keep the app or tab visible while checking sign-in.", 8, TEXT))
        if r["capabilities"]:
            v.addWidget(_lbl("Can: " + "; ".join(r["capabilities"][:8]), 8, TEXT))
        info = f"Last check: {_when(r['last_check'])} · last success: {_when(r['last_ok'])}"
        if r.get("detail") and r["status"] in (bc.CONNECTED, bc.UNVERIFIED):
            info += f" · {r['detail'][:160]}"
        v.addWidget(_lbl(info, 8, DIM))
        if r.get("error") and r["status"] == bc.ERROR:
            v.addWidget(_lbl("Error: " + r["error"][:300], 8, RED))
        if r["features"] and r["status"] == bc.CONNECTED:
            fl = QHBoxLayout()
            for key, (on, label) in r["features"].items():
                cb = QCheckBox(label)
                cb.setChecked(on)
                cb.setEnabled(not on)
                cb.setStyleSheet(f"color: {TEXT};")
                cb.toggled.connect(lambda checked, cid=r["id"], k=key: checked and cm.enable_feature(cid, k, self._done, reg=self.reg))
                fl.addWidget(cb)
            fl.addStretch(1)
            w = QWidget()
            w.setLayout(fl)
            v.addWidget(w)
        if cm.busy(r["id"]):
            for control in card.findChildren(QPushButton) + card.findChildren(QCheckBox):
                control.setEnabled(False)
        return card

    def _approved(self, cid: str) -> bool:
        c = self.reg.connectors.get(cid)
        return bool(getattr(c, "approved", True))

    # ── actions ────────────────────────────────────────────────────────────────────────────────────────────────
    def _done(self, cid: str, ok: bool, msg: str) -> None:
        self._bridge.done.emit(cid, ok, msg)

    def _test(self, cid: str) -> None:
        cm.test(cid, self._done, reg=self.reg)
        self.refresh()

    def _test_all(self) -> None:
        self._check_summary = ""
        cm.test_all(self._done, reg=self.reg)
        self.refresh()

    def _open_sign_in(self, url: str) -> None:
        if not QDesktopServices.openUrl(QUrl(url)):
            QMessageBox.warning(self, "Integration", "Open the service on this PC, sign in, then check again.")

    def _on_done(self, cid: str, ok: bool, msg: str) -> None:
        if cid == "all_integrations":
            self._check_summary = msg
        self.refresh()
        if not ok:
            QMessageBox.warning(self, "Integration", msg[:600])

    def _connect(self, r: dict) -> None:
        values = None
        if r["fields"]:
            d = FieldsDialog(r, self)
            if d.exec() != QDialog.DialogCode.Accepted:
                return
            values = d.values()
        cm.connect(r["id"], values, self._done, reg=self.reg)
        self.refresh()

    def _disconnect(self, r: dict) -> None:
        if QMessageBox.question(self, "Disconnect", f"Disconnect {r['name']} and delete its stored credentials from this PC?") \
                == QMessageBox.StandardButton.Yes:
            cm.disconnect(r["id"], self._done, reg=self.reg)
            self.refresh()

    def _add_mcp(self) -> None:
        from integrations import mcp_client
        d = McpDialog(self)
        if d.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            mcp_client.add_server(self.reg, d.name.text(), transport=d.kind.currentText(), command=d.cmd.text(),
                                  args=d.args.text(), url=d.url.text(), bearer_token=d.token.text())
        except Exception as e:
            QMessageBox.warning(self, "MCP server", str(e))
        self.refresh()

    def _approve(self, cid: str) -> None:
        from integrations import mcp_client
        c = self.reg.connectors.get(cid)
        if QMessageBox.question(self, "Approve MCP server",
                                f"Allow JARVIS to start and use {getattr(c, 'name', cid)}?\n\n{getattr(c, 'description', '')}\n\n"
                                "Its tools can then be offered to the AI. Tools not marked read-only will still ask you every time.") \
                != QMessageBox.StandardButton.Yes:
            return
        mcp_client.approve_server(self.reg, cid[len("mcp_"):], True)
        cm.connect(cid, None, self._done, reg=self.reg)
        self.refresh()

    def _remove_mcp(self, cid: str) -> None:
        if QMessageBox.question(self, "Remove", "Remove this MCP server from JARVIS?") == QMessageBox.StandardButton.Yes:
            self.reg.vault.delete(cid)
            self.reg.save_mcp_server(cid[len("mcp_"):], None)
            self.refresh()

    # ── providers and developer tools ──────────────────────────────────────────────────────────────────────────
    def _test_provider(self, name: str) -> None:
        cm.test_provider(name, self._done, reg=self.reg)
        self.refresh()

    def _providers(self) -> None:
        from core import providers
        self.lay.addWidget(_lbl("AI Providers", 10, PRI, True))
        self.lay.addWidget(_lbl("Manage provider settings in API Key & Setup. A saved key is not a verified connection.", 8, DIM))
        for p in providers.all_status():
            row = QHBoxLayout()
            row.addWidget(_lbl(p["label"], 9, TEXT, True))
            name = p["name"]
            testing = cm.busy(f"provider_{name}")
            status, color = ("Key saved", DIM) if p["configured"] else ("No key", DIM)
            if testing:
                status, color = "Checking…", AMBER
            elif p["configured"]:
                last = self.reg.provider_check(name)
                if last:
                    status, color = ("Last test passed", GREEN) if last["ok"] else ("Last test failed", RED)
                    status += " · " + _when(last["last_check"])
            row.addWidget(_lbl(status, 8, color))
            row.addStretch(1)
            if p["configured"]:
                b = _btn("Test")
                b.setEnabled(not testing)
                b.clicked.connect(lambda _, n=name: self._test_provider(n))
                row.addWidget(b)
            w = QWidget()
            w.setLayout(row)
            self.lay.addWidget(w)

    def _advanced(self) -> None:
        self.lay.addWidget(_lbl("Advanced Developer Tools", 10, PRI, True))
        try:
            from core.tool_bus import BUS
            actions = sorted(BUS.action_registry.names()) if BUS.action_registry is not None else []
            plugins = BUS.plugin_registry.list_for_ui() if BUS.plugin_registry is not None else []
        except Exception:
            actions, plugins = [], []
        self.lay.addWidget(_lbl(f"Native actions: {len(actions)} loaded built-in tools.", 8, TEXT))
        if actions:
            button = _btn("Show native action names")
            names = _lbl(", ".join(actions), 8, DIM)
            names.setTextFormat(Qt.TextFormat.PlainText)
            names.hide()
            def toggle():
                show = names.isHidden()
                names.setVisible(show)
                button.setText("Hide native action names" if show else "Show native action names")
            button.clicked.connect(toggle)
            self.lay.addWidget(button)
            self.lay.addWidget(names)
        if plugins:
            names = ", ".join(f"{p.get('name')}{'' if p.get('enabled', True) else ' (off)'}" for p in plugins)
            self.lay.addWidget(_lbl(f"Custom Python plugins (Plugin Manager): {names}", 8, TEXT))
        else:
            self.lay.addWidget(_lbl("Custom Python plugins: none installed. Copy plugins/_template.py to a new file to write one; "
                                    "manage them in the Plugins tab.", 8, DIM))
