"""Only presentation preferences. Never read or rewrite the API-key document."""
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import os
import tempfile


PATH = Path(__file__).resolve().parents[1] / "config" / "ultimate.json"
PRESETS = ("Classic JARVIS", "Minimal AI", "Neural Intelligence", "Voice dots", "Original HUD",
           "Claude style · Light", "Claude style · Dark")
CLAUDE_PRESETS = PRESETS[5:]           # the whole window restyled (ultimate/claude_skin.py), no core canvas
PALETTES = {"Ion Blue": "#57d8ec", "Deep Violet": "#a6adff", "Aurora": "#8de7c2"}
STYLES = {"Current style": "", "Concise": "Lead with the answer and keep the wording short.",
          "Conversational": "Use natural, conversational language and short paragraphs.",
          "Step by step": "Break multi-part explanations into clearly ordered steps."}
POWER = {"Normal": 33, "Low power": 100, "Still": 0}
CORNERS = ("Bottom right", "Bottom left", "Top right", "Top left")
SHORTCUTS = ("Ctrl+Shift+F9", "Ctrl+Shift+F10", "Ctrl+Shift+F12", "Ctrl+Alt+F9")


@dataclass(frozen=True, slots=True)
class Preferences:
    preset: str = PRESETS[0]
    palette: str = next(iter(PALETTES))
    power: str = "Normal"
    style: str = next(iter(STYLES))
    background: bool = True
    floating: bool = False
    corner: str = CORNERS[0]
    topmost: bool = True
    push_to_talk: bool = False
    shortcut: str = SHORTCUTS[0]
    briefing: bool = False
    tour_seen: bool = False

    @classmethod
    def load(cls, path=None):
        path = path or PATH
        try:
            values = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        if not isinstance(values, dict):
            return cls()
        choices = {"preset": PRESETS, "palette": PALETTES, "power": POWER,
                   "corner": CORNERS, "shortcut": SHORTCUTS, "style": STYLES}
        valid = {}
        for key, default in asdict(cls()).items():
            value = values.get(key, default)
            if isinstance(default, bool):
                valid[key] = value if type(value) is bool else default
            elif isinstance(value, str) and value in choices[key]:
                valid[key] = value
        return cls(**valid)

    def save(self, path=None):
        path = path or PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as f:
            tmp = Path(f.name)
            json.dump(asdict(self), f, indent=2)
        try:
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
