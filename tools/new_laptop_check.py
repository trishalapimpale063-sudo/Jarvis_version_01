"""
tools/new_laptop_check.py - run once after copying JARVIS to a new laptop (SETUP_NEW_LAPTOP.bat runs it for you).

  * checks the Python version and that every package JARVIS needs loads, at the version the old laptop had
  * reads the encrypted secrets in config/vault. Windows locks them to the PC (and account) that wrote them, so on a
    new laptop they cannot be opened; those files are moved to config/vault/from-old-laptop/ (nothing is deleted) and
    you connect that service again (for the phone link: pair the phone again in JARVIS Anywhere)
  * checks the settings files and that the browser JARVIS drives is installed

    python tools/new_laptop_check.py
"""
from __future__ import annotations

import importlib
import json
import os
import shutil
import sys
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

problems: list[str] = []
notes: list[str] = []


def say(ok: bool, text: str) -> None:
    print(("  OK    " if ok else "  FIX   ") + text)
    if not ok:
        problems.append(text)


print("\nJARVIS new-laptop check\n")

# 1. Python
v = sys.version_info
say(v[:2] == (3, 13), f"Python {v.major}.{v.minor}.{v.micro} (the old laptop had 3.13.14)")

# 2. exact package versions
lock = ROOT / "requirements-lock.txt"
wrong = []
for line in lock.read_text(encoding="utf-8").splitlines():
    line = line.strip()
    if not line or line.startswith("#") or "==" not in line:
        continue
    name, want = line.split("==", 1)
    try:
        have = metadata.version(name)
        if have != want:
            wrong.append(f"{name} {have} (old laptop: {want})")
    except metadata.PackageNotFoundError:
        wrong.append(f"{name} missing (old laptop: {want})")
say(not wrong, "all packages at the old laptop's versions" if not wrong else
    f"{len(wrong)} package(s) differ: " + "; ".join(wrong[:8]) + (" ..." if len(wrong) > 8 else ""))

# 3. settings files
for f in ["config/api_keys.json", "config/integrations.json", "memory/conversation_history.json"]:
    p = ROOT / f
    if not p.exists():
        notes.append(f"{f} not present (JARVIS creates it when needed)")
        continue
    try:
        json.loads(p.read_text(encoding="utf-8"))
        say(True, f"{f} readable")
    except Exception as e:                                       # noqa: BLE001
        say(False, f"{f} is damaged ({type(e).__name__}); restore it from the backup")

# 4. vault secrets (locked to the old PC)
vault_dir = ROOT / "config" / "vault"
try:
    from integrations.credential_vault import CredentialVault, VaultError
    vault = CredentialVault(vault_dir)
    aside = vault_dir / "from-old-laptop"
    for p in sorted(vault_dir.glob("*.bin")):
        try:
            vault.get(p.stem)
            say(True, f"saved secrets '{p.stem}' open on this PC")
        except VaultError:
            aside.mkdir(exist_ok=True)
            shutil.move(str(p), str(aside / p.name))
            notes.append(f"'{p.stem}' was locked to the old laptop: moved to config/vault/from-old-laptop/. "
                         + ("Pair your phone again in JARVIS Anywhere." if p.stem.startswith("jarvis-anywhere")
                            else "Connect it again in Integrations."))
except Exception as e:                                           # noqa: BLE001
    say(False, f"could not check config/vault ({type(e).__name__}: {e})")

# 5. JARVIS's own code loads
os.environ.setdefault("JARVIS_DISABLE_INDEXING", "1")
failed = []
for m in ["main", "ui", "core.brain", "core.llm_router", "core.tool_runtime", "core.cursor_controller",
          "core.hand_tracker", "core.skills.engine", "core.self_healing.recovery_manager",
          "integrations.integration_registry", "cv2", "PyQt6.QtWidgets", "sounddevice", "google.genai"]:
    try:
        importlib.import_module(m)
    except Exception as e:                                       # noqa: BLE001
        failed.append(f"{m} ({type(e).__name__}: {str(e)[:120]})")
say(not failed, "JARVIS code and libraries load" if not failed else "these do not load: " + "; ".join(failed))
try:
    from core.hand_tracker import HandTracker
    HandTracker().close()
    say(True, "Air Cursor loaded the hand model")
except Exception as e:                                           # noqa: BLE001
    say(False, f"Air Cursor hand tracking not ready ({type(e).__name__}: {e})")

# 6. browser for web tasks
pw = Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright"
say(any(pw.glob("chromium-*")), "browser for web tasks installed" if any(pw.glob("chromium-*")) else
    "browser for web tasks missing: run  python -m playwright install chromium")

# 7. microphone / camera are per-PC
notes.append("Microphone: if the old one is not found JARVIS uses this laptop's default; pick it in Settings if needed.")
notes.append("Air Cursor: if the camera does not open, choose the camera again in Air Cursor settings.")

print()
for n in notes:
    print("  NOTE  " + n)
print("\n" + ("All set. Start JARVIS with:  python main.py" if not problems else
              f"{len(problems)} thing(s) to fix above, then run this check again."))
sys.exit(1 if problems else 0)
