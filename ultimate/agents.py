"""Agent Command Center in the existing Qt Ultimate panel."""
import asyncio
import json
from pathlib import Path
import threading

from PyQt6.QtCore import Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import (QCheckBox, QComboBox, QDialog, QFileDialog, QHBoxLayout, QLabel, QListWidget,
                             QPlainTextEdit, QPushButton, QSplitter, QVBoxLayout, QWidget)

from core.prime.gateway import AutoLocalGateway, LocalGateway
from core.prime.registry import VERSIONS
from core.prime.runtime import FILE_TYPES, coordinator, snapshots
from core.prime.sdk import AgentContext
from .panel import STYLE, plain


class AgentCenter(QDialog):
    activity = pyqtSignal(object)
    checked = pyqtSignal(str, str)
    models_ready = pyqtSignal(object)
    workflow_finished = pyqtSignal(str)

    def __init__(self, panel, parent=None):
        super().__init__(parent)
        self.panel, self.window, self.host = panel, parent, coordinator()
        self.setWindowTitle("Agents · JARVIS Prime")
        self.resize(820, 535)
        self.setStyleSheet(STYLE)
        self.file_scope = None
        self.visual = None
        self.model_ids = []
        self.checking = set()
        self.review_cancel = None
        root = QVBoxLayout(self)
        heading = plain("Specialists")
        heading.setStyleSheet("font-size:20px;font-weight:600")
        root.addWidget(heading)
        split = QSplitter(Qt.Orientation.Horizontal)
        root.addWidget(split, 1)
        self.list = QListWidget()
        self.list.addItems([a.upper() for a in VERSIONS])
        split.addWidget(self.list)
        profile = QWidget()
        layout = QVBoxLayout(profile)
        self.description = plain()
        self.description.setWordWrap(True)
        layout.addWidget(self.description)
        self.state = plain()
        layout.addWidget(self.state)
        controls = QHBoxLayout()
        self.enabled = QCheckBox("Enabled")
        self.enabled.clicked.connect(self.toggle)
        controls.addWidget(self.enabled)
        self.health = QPushButton("Check health")
        self.health.clicked.connect(self.check)
        controls.addWidget(self.health)
        layout.addLayout(controls)
        model_row = QHBoxLayout()
        self.models = QComboBox()
        self.models.setAccessibleName("Local specialist model")
        self.models.activated.connect(self.assign)
        model_row.addWidget(self.models, 1)
        discover = QPushButton("Find local models")
        discover.clicked.connect(self.discover)
        model_row.addWidget(discover)
        layout.addLayout(model_row)
        self.attach = QPushButton("Select a local file for the next message")
        self.attach.clicked.connect(self.select_file)
        layout.addWidget(self.attach)
        self.online = QCheckBox("Send the next research question to Crossref")
        layout.addWidget(self.online)
        buttons = QHBoxLayout()
        self.chat = QPushButton("Chat with specialist")
        self.chat.clicked.connect(self.open_chat)
        buttons.addWidget(self.chat)
        back = QPushButton("Return to JARVIS chat")
        back.clicked.connect(self.reset_chat)
        buttons.addWidget(back)
        layout.addLayout(buttons)
        layout.addWidget(plain("Session activity"))
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        layout.addWidget(self.log, 1)
        footer = QHBoxLayout()
        self.show_visual = QPushButton("Open in Visual Hub")
        self.show_visual.clicked.connect(self.open_visual)
        footer.addWidget(self.show_visual)
        self.review = QPushButton("Run plan reviews")
        self.review.setToolTip("Request local analytical reviews of the proposed stages")
        self.review.clicked.connect(self.run_reviews)
        footer.addWidget(self.review)
        self.save_skill = QPushButton("Save skill draft")
        self.save_skill.clicked.connect(self.save_draft)
        footer.addWidget(self.save_skill)
        clear = QPushButton("Clear session activity")
        clear.clicked.connect(self.clear)
        footer.addWidget(clear)
        layout.addLayout(footer)
        split.addWidget(profile)
        split.setStretchFactor(1, 1)
        self.message = plain()
        self.message.setWordWrap(True)
        root.addWidget(self.message)
        root.addWidget(plain("Projects"))
        self.projects_box = QComboBox()
        self.projects_box.setAccessibleName("Background projects")
        root.addWidget(self.projects_box)
        row = QHBoxLayout()
        for label, handler in (("Task details",self.project_details),("Open deliverable", self.open_project),("Open chart",self.project_chart), ("Save a copy", self.copy_project), ("Cancel project", self.cancel_project),
                               ("Resume interrupted project", self.resume_project)):
            button = QPushButton(label)
            button.clicked.connect(handler)
            row.addWidget(button)
        root.addLayout(row)
        self.project_timer = QTimer(self)
        self.project_timer.setInterval(1200)
        self.project_timer.timeout.connect(self.refresh_projects)
        self.activity.connect(self.event_received)
        self.checked.connect(self.health_received)
        self.models_ready.connect(self.models_received)
        self.workflow_finished.connect(self.review_finished)
        self.list.currentRowChanged.connect(self.select)
        self.list.setCurrentRow(0)

    @property
    def agent(self):
        return self.list.currentItem().text().lower()

    def showEvent(self, event):
        super().showEvent(event)
        with self.host.activity.lock:
            self.host.activity.listeners.add(self.activity.emit)
        self.refresh()
        self.refresh_projects()
        self.project_timer.start()

    def hideEvent(self, event):
        self.project_timer.stop()
        with self.host.activity.lock:
            self.host.activity.listeners.discard(self.activity.emit)
        super().hideEvent(event)

    def select(self, *_):
        self.file_scope = None
        self.online.setChecked(False)
        self.message.clear()
        self.refresh()

    def refresh_projects(self):
        from core.prime.projects import projects
        rows = projects().list()[:50]
        selected = self.projects_box.currentData()
        self.projects_box.clear()
        for row in rows:
            self.projects_box.addItem(f"{row['status']} · {row['objective'][:65]} · {row['id']}", row["id"])
        self.projects_box.setCurrentIndex(max(0, self.projects_box.findData(selected)))

    def project_details(self):
        from core.prime.projects import projects
        key = self.projects_box.currentData()
        if key:
            self.log.setPlainText(projects().describe(key))

    def project_chart(self):
        from core.prime.projects import projects
        from core.prime.artifacts import checked
        from .visuals import VisualHub
        key=self.projects_box.currentData()
        if key:
            service=projects()
            with service.lock:
                receipt=service.rows[key]["artifacts"].get("chart.json")
                folder=service.root/key
                if receipt and checked(folder,receipt):
                    raw=(folder/"chart.json").read_text(encoding="utf-8")
                else:
                    self.message.setText("This project has no verified chart yet.")
                    return
            self.panel.dialog("visuals",VisualHub).generated_result(raw,"local")

    def open_project(self):
        from core.prime.projects import projects
        from core.prime.artifacts import checked
        key = self.projects_box.currentData()
        if key:
            service = projects()
            folder = service.root / key
            with service.lock:
                outputs = dict(service.rows[key]["artifacts"])
            for name in ("interface.html", "report.md"):
                if name in outputs and checked(folder, outputs[name]):
                    QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder/name)))
                    return
            self.message.setText("This project has no verified deliverable yet.")

    def cancel_project(self):
        from core.prime.projects import projects
        if self.projects_box.currentData():
            projects().cancel(self.projects_box.currentData())
            self.refresh_projects()

    def copy_project(self):
        from PyQt6.QtWidgets import QMessageBox
        from core.prime.projects import projects
        key = self.projects_box.currentData()
        if not key:
            return
        service = projects()
        names = service.rows[key]["artifacts"]
        name = next((n for n in ("interface.html","report.md") if n in names), None)
        if not name:
            self.message.setText("No verified deliverable yet.")
            return
        path, _ = QFileDialog.getSaveFileName(self, "Save project deliverable", name)
        if path:
            try:
                request = service.request_copy(key, name, path)
                choice = QMessageBox.question(self, "Approve local copy", f"Copy {name} from task {key} to {path}?")
                service.resolve_copy(key, request["nonce"], choice == QMessageBox.StandardButton.Yes)
            except (ValueError, OSError) as exc:
                self.message.setText(str(exc))

    def resume_project(self):
        from core.prime.projects import projects
        if self.projects_box.currentData():
            try:
                projects().resume(self.projects_box.currentData())
            except (ValueError, OSError) as exc:
                self.message.setText(str(exc))
            self.refresh_projects()

    def refresh(self):
        agent = self.agent
        try:
            manifest = self.host.registry.package(agent).manifest
            self.description.setText(manifest.profession + "  ·  v" + manifest.version)
        except (ValueError, OSError, KeyError, TypeError):
            self.description.setText(agent.upper())
        self.state.setText(self.host.registry.state(agent).replace("_", " ").title())
        self.health.setEnabled(agent not in self.checking)
        self.enabled.setChecked(agent not in self.host.registry.disabled)
        self.chat.setEnabled(self.enabled.isChecked())
        self.attach.setVisible(agent in FILE_TYPES)
        self.online.setVisible(agent == "oracle")
        self.chat.setText("Chat with " + agent.upper())
        self.models.clear()
        self.models.addItem("Deterministic tools", "")
        self.models.addItem("Automatic local selection", AutoLocalGateway.assignment)
        assigned = self.host.registry.local_models.get(agent, "")
        for model in dict.fromkeys([*self.model_ids, *([assigned] if assigned else [])]):
            if model != AutoLocalGateway.assignment:
                self.models.addItem(model, model)
        self.models.setCurrentIndex(max(0, self.models.findData(assigned)))
        self.refresh_activity()

    def refresh_activity(self):
        agent = self.agent
        rows = self.host.activity.rows()
        parents = {r["task"] for r in rows if r["agent"] == agent}
        rows = [r for r in rows if r["agent"] == agent or (not r["agent"] and r["task"] in parents)]
        self.visual = next((r["visual"] for r in reversed(rows) if r.get("visual")), None)
        self.plan_row = next((r for r in reversed(rows) if r.get("proposal")), None)
        self.review.setVisible(agent == "chronos")
        self.save_skill.setVisible(agent == "chronos")
        self.save_skill.setEnabled(self.plan_row is not None)
        self.review.setEnabled(self.review_cancel is not None or self.plan_row is not None)
        self.show_visual.setEnabled(self.visual is not None)
        lines = []
        for r in rows[-30:]:
            detail = {k: v for k, v in r.items() if k not in ("time", "task", "stage", "agent", "visual", "proposal") and v is not None}
            lines.append(r["task"] + "  " + r["stage"].replace("_", " ") +
                         ("\n" + json.dumps(detail, ensure_ascii=False) if detail else ""))
        self.log.setPlainText("\n\n".join(lines) or "No recorded activity for this specialist.")
        self.log.verticalScrollBar().setValue(self.log.verticalScrollBar().maximum())

    def event_received(self, event):
        if self.isVisible():
            self.refresh_activity()
            if event["stage"] == "result" and event["agent"] == self.agent:
                self.state.setText(self.host.registry.state(self.agent).title())

    def toggle(self, value):
        try:
            self.host.registry.enable(self.agent, value)
        except OSError:
            self.message.setText("Could not save the enablement setting.")
        self.refresh()

    def assign(self, index):
        try:
            self.host.registry.assign_local(self.agent, self.models.itemData(index))
        except (ValueError, OSError):
            self.message.setText("Could not save the model assignment.")
            self.refresh()

    def check(self):
        agent = self.agent
        self.checking.add(agent)
        self.health.setEnabled(False)
        def run():
            self.checked.emit(agent, asyncio.run(self.host.health(agent)))
        threading.Thread(target=run, daemon=True).start()

    def health_received(self, agent, state):
        self.checking.discard(agent)
        if self.agent == agent:
            self.refresh()

    def discover(self):
        def run():
            try:
                self.models_ready.emit(LocalGateway.installed())
            except Exception:
                self.models_ready.emit(None)
        threading.Thread(target=run, daemon=True).start()

    def models_received(self, models):
        self.model_ids = models or []
        self.message.setText("Local model service unavailable." if models is None else
                             f"{len(models)} installed local models found.")
        self.refresh()

    def select_file(self):
        filenames, _ = QFileDialog.getOpenFileNames(self, "Share with " + self.agent.upper(), "",
                      "Supported files (" + " ".join("*" + s for s in sorted(FILE_TYPES[self.agent])) + ")")
        if not filenames:
            return
        try:
            items = []
            if len(filenames)>12:
                raise ValueError("Select up to twelve files.")
            for filename in filenames:
                path = Path(filename)
                with path.open("rb") as stream:
                    items.append((path.name, stream.read(240001)))
            self.file_scope = snapshots(self.agent, items)
            self.online.setChecked(False)
            self.message.setText(f"{len(items)} file(s) selected for the next local message.")
        except (OSError, ValueError) as exc:
            self.file_scope = None
            self.message.setText(str(exc))

    def open_chat(self):
        agent = self.agent
        self.window._prime_agent = agent
        self.window._prime_scope = (AgentContext(agent, online=True) if self.online.isChecked()
                                    else self.file_scope)
        self.file_scope = None
        self.online.setChecked(False)
        self.window._composer.edit.setPlaceholderText("Ask " + agent.upper() + " · Agents menu to return to JARVIS")
        self.hide()
        self.window._composer.edit.setFocus()

    def reset_chat(self):
        self.window._prime_agent = self.window._prime_scope = None
        self.window._composer.edit.setPlaceholderText("Message JARVIS")
        self.hide()
        self.window._composer.edit.setFocus()

    def clear(self):
        with self.host.activity.lock:
            self.host.activity.history.clear()
        self.refresh_activity()

    def open_visual(self):
        if self.visual:
            from .visuals import VisualHub
            raw = json.dumps(self.visual, ensure_ascii=False, indent=2)
            self.panel.dialog("visuals", VisualHub).generated_result(raw, "local")

    def run_reviews(self):
        if self.review_cancel:
            self.review_cancel.set()
            return
        if not self.plan_row:
            return
        from PyQt6.QtWidgets import QMessageBox
        from core.prime.workflow import run_reviews
        row = self.plan_row
        prompt = "\n".join(s["specialist"].upper() + " · " + s["description"] for s in row["proposal"]["steps"])
        if QMessageBox.question(self, "Run local specialist reviews?", prompt) != QMessageBox.StandardButton.Yes:
            return
        cancel = self.review_cancel = threading.Event()
        self.review.setText("Stop reviews")
        def work():
            try:
                result = asyncio.run(run_reviews(self.host, row["proposal"], row["objective"], cancel))
                self.workflow_finished.emit("Review workflow " + result["status"].lower() + ".")
            except Exception as exc:
                self.workflow_finished.emit("Review workflow stopped (" + type(exc).__name__ + ").")
        threading.Thread(target=work, daemon=True).start()

    def review_finished(self, text):
        self.review_cancel = None
        self.review.setText("Run plan reviews")
        self.message.setText(text)
        self.refresh_activity()

    def save_draft(self):
        if self.plan_row:
            from core.prime.workflow import save_skill_draft
            row = self.plan_row
            try:
                skill = save_skill_draft(row["proposal"], row["objective"], row["task"])
                self.message.setText(skill.name + " saved. Review and approve it in Learned Skills.")
            except (ValueError, OSError) as exc:
                self.message.setText(str(exc))
