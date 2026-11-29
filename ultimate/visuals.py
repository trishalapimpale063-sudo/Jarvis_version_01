"""Editable, zoomable diagrams and charts. Provider generation is explicit and tool-free."""
import json
import math
import ast
from pathlib import Path
from itertools import islice
from threading import Thread

from PyQt6.QtCore import QRectF, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QImage, QPainter, QPen
from PyQt6.QtWidgets import (QDialog, QFileDialog, QGraphicsScene, QGraphicsView, QHBoxLayout,
                             QLineEdit, QPlainTextEdit, QPushButton, QSplitter, QVBoxLayout)
from core.presentation import task_snapshot
from .panel import STYLE, plain
from .visual_spec import EXAMPLE, Visual


class GraphView(QGraphicsView):
    def wheelEvent(self, event):
        multiplier = 1.2 if event.angleDelta().y() > 0 else 1 / 1.2
        if .15 <= self.transform().m11() * multiplier <= 5:
            self.scale(multiplier, multiplier)
        event.accept()


class VisualHub(QDialog):
    generated = pyqtSignal(str, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Jarvis Ultimate · Visual Intelligence Hub")
        self.resize(980, 640)
        self.setStyleSheet(STYLE)
        lay = QVBoxLayout(self)
        row = QHBoxLayout()
        self.ask = QLineEdit()
        self.ask.setMaxLength(1500)
        self.ask.setPlaceholderText("Describe a diagram or chart to generate")
        row.addWidget(self.ask, 1)
        self.generate_button = QPushButton("Generate with AI")
        self.generate_button.clicked.connect(self.generate)
        row.addWidget(self.generate_button)
        lay.addLayout(row)
        lay.addWidget(plain("Generating sends this prompt to your configured model. Edit the JSON to make changes locally."))
        split = QSplitter()
        self.editor = QPlainTextEdit(json.dumps(EXAMPLE, indent=2))
        split.addWidget(self.editor)
        self.scene = QGraphicsScene(self)
        self.scene.setBackgroundBrush(QColor("#091421"))
        self.view = GraphView(self.scene)
        self.view.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.view.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.view.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        split.addWidget(self.view)
        split.setSizes([305, 640])
        lay.addWidget(split, 1)
        bar = QHBoxLayout()
        for title, fn in (("Render", self.render_edit), ("Use last task", self.from_task), ("Map Python folder", self.project), ("Fit", self.fit), ("Export PNG", self.export)):
            button = QPushButton(title)
            button.clicked.connect(fn)
            bar.addWidget(button)
        bar.addStretch()
        lay.addLayout(bar)
        self.status = plain()
        self.status.setWordWrap(True)
        lay.addWidget(self.status)
        self.generated.connect(self.generated_result)
        self.render_edit()

    def fit(self):
        self.view.fitInView(self.scene.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)

    def _item(self, text, x, y, *, width=None, size=11):
        item = self.scene.addText(text, QFont("Segoe UI", size))
        item.setDefaultTextColor(QColor("#d1e4f0"))
        if width:
            item.setTextWidth(width)
        item.setPos(x, y)
        return item

    def render_edit(self):
        try:
            v = Visual.parse(self.editor.toPlainText())
        except ValueError as exc:
            self.status.setText(str(exc))
            return False
        self.scene.clear()
        self._item(v.title, 24, 10, size=17)
        if v.kind == "chart":
            self._chart(v)
        else:
            self._diagram(v)
        rect = self.scene.itemsBoundingRect().adjusted(-22, -16, 22, 16)
        self.scene.setSceneRect(rect)
        self.fit()
        self.status.setText(v.explanation or "Drag to pan; scroll to zoom.")
        return True

    def _chart(self, v):
        left = 205
        low, high = min(0, *v.values), max(0, *v.values)
        scale = 442 / (high - low or 1)
        zero = left - low * scale
        self.scene.addLine(zero, 61, zero, 68 + len(v.labels) * 33, QPen(QColor("#53697b")))
        for n, (label, value) in enumerate(zip(v.labels, v.values)):
            y = 68 + n * 33
            end = zero + value * scale
            self._item(label, 16, y - 1, width=170, size=9)
            item = self.scene.addRect(min(end, zero), y + 3, max(1, abs(end - zero)), 18,
                                      QPen(Qt.PenStyle.NoPen), QColor("#55ccdf" if value >= 0 else "#a6adff"))
            item.setToolTip(f"{label}: {value:g}")
            self._item(f"{value:g}", max(end, zero) + 5, y - 2, size=9)

    def _diagram(self, v):
        n = len(v.labels)
        if v.kind == "map" and n > 1:
            radius = max(180, n * 34)
            coords = [(radius + 110, radius + 96)] + [(radius + 110 + radius * math.cos(i * math.tau / (n - 1)),
                      radius + 96 + radius * .74 * math.sin(i * math.tau / (n - 1))) for i in range(n - 1)]
        else:
            cols = min(4, n)
            coords = [(102 + (i % cols) * 206, 100 + (i // cols) * 121) for i in range(n)]
        pen = QPen(QColor("#5486a4"), 2)
        for src, dst in v.links:
            x1, y1 = coords[src]
            x2, y2 = coords[dst]
            dx, dy = x2 - x1, y2 - y1
            margin = min(76 / abs(dx) if dx else 1e9, 35 / abs(dy) if dy else 1e9)
            u, w = x2 - dx * margin, y2 - dy * margin
            self.scene.addLine(x1 + dx * margin, y1 + dy * margin, u, w, pen)
            a = math.atan2(dy, dx)
            for b in (a - .48, a + .48):
                self.scene.addLine(u, w, u - 10 * math.cos(b), w - 10 * math.sin(b), pen)
        for (x, y), label in zip(coords, v.labels):
            item = self.scene.addRect(x - 76, y - 34, 152, 68, QPen(QColor("#3995ab")), QColor("#132a3d"))
            item.setToolTip(label)
            title = self._item(label, x - 68, y - 19, width=137, size=10)
            title.setY(y - title.boundingRect().height() / 2)

    def generate(self):
        prompt = self.ask.text().strip()
        if not prompt:
            self.status.setText("Describe what to visualize first.")
            return
        self.generate_button.setEnabled(False)
        self.status.setText("Generating a visual with your configured model…")

        def run():
            try:
                from core import llm_router
                system = ('Return only a JSON object with kind (flowchart/map/chart), title, labels (1–16 short labels), '
                          'links (pairs of zero-based indices for diagrams), values (one finite number per label for charts), '
                          'and explanation (short text). Quote unknown facts as uncertain. Do not invent chart data.')
                result = llm_router.chat([{"role": "system", "content": system}, {"role": "user", "content": prompt}])
                raw = (result.text or "").strip().removeprefix("```json").removesuffix("```").strip()
                Visual.parse(raw)
                self.generated.emit(raw, "")
            except Exception:
                self.generated.emit("", "No valid visual returned. Try a shorter prompt or check your model connection.")
        Thread(target=run, daemon=True, name="ultimate-visual").start()

    def generated_result(self, raw, error):
        self.generate_button.setEnabled(True)
        if error and error != "local":
            self.status.setText(error)
            return
        self.editor.setPlainText(raw)
        self.render_edit()
        if error != "local":
            self.status.setText("AI-generated · Check labels and data before sharing. " + self.status.text())

    def from_task(self):
        task, _ = task_snapshot()
        if not task:
            self.status.setText("No task workflow has run in this session yet.")
            return
        data = {"kind": "chart", "title": task.goal[:100] or "Workflow progress",
                "labels": ["Succeeded", "Other steps"], "values": [task.finished, task.total - task.finished],
                "explanation": f"Task state: {task.status.replace('_', ' ').lower()}. Other steps may be pending, skipped or failed."}
        self.editor.setPlainText(json.dumps(data, indent=2))
        self.render_edit()

    def project(self):
        path = QFileDialog.getExistingDirectory(self, "Select a Python folder to map locally")
        if not path:
            return
        if not self.generate_button.isEnabled():
            return
        self.generate_button.setEnabled(False)
        def run():
            try:
                data = project_visual(Path(path))
                self.generated.emit(json.dumps(data, indent=2), "local")
            except (OSError, ValueError) as ex:
                self.generated.emit("", str(ex))
        Thread(target=run, daemon=True, name="ultimate-project-map").start()

    def export(self):
        if not self.render_edit():
            return
        path, _ = QFileDialog.getSaveFileName(self, "Export visual", "jarvis-visual.png", "PNG (*.png)")
        if path:
            self.status.setText("PNG saved." if self.save_png(path) else "Could not save PNG.")

    def save_png(self, path):
        image = QImage(1600, 1000, QImage.Format.Format_RGB32)
        image.fill(QColor("#091421"))
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.scene.render(painter, QRectF(0, 0, 1600, 1000), self.scene.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)
        painter.end()
        return image.save(str(path), "PNG")


def project_visual(folder):
    sources = sorted(p for p in islice(folder.iterdir(), 1000) if p.suffix == ".py" and p.is_file()
                     and not p.is_symlink() and p.stat().st_size <= 250_000)[:24]
    if not sources:
        raise ValueError("No readable Python files were found in this folder.")
    names = {p.stem: n for n, p in enumerate(sources)}
    edges = set()
    for n, path in enumerate(sources):
        try:
            tree = ast.parse(path.read_bytes(), filename=path.name)
        except (OSError, ValueError, SyntaxError, RecursionError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                imports = [node.module.split(".")[0]] if node.module else [a.name for a in node.names]
            else:
                continue
            for name in imports:
                if name in names and names[name] != n:
                    edges.add((n, names[name]))
    return {"kind": "flowchart", "title": f"Python imports · {folder.name}"[:100],
            "labels": [p.name[:52] for p in sources], "links": [list(edge) for edge in sorted(edges)[:48]],
            "explanation": "Local static map of up to 24 Python files in the selected folder. Edges show imports with a matching file name; dynamic imports and other folders are excluded."}
