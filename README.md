# JARVIS — Version 01

**A Windows AI desktop assistant you can talk to.** It holds a real-time voice conversation, reads your screen, opens and drives your apps and browser, carries out multi-step tasks, remembers what you tell it, learns desktop skills you teach it, and asks you before it does anything that can't be undone.

[![License: CC BY-NC 4.0](https://img.shields.io/badge/License-CC%20BY--NC%204.0-lightgrey.svg)](LICENSE)
![Python 3.13](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)
![Windows 10/11](https://img.shields.io/badge/Windows-10%20%7C%2011-0078D6?logo=windows&logoColor=white)
![Tests](https://img.shields.io/badge/tests-1%2C174%20passed-brightgreen)

> **Built on [MARK LIII](https://github.com/FatihMakes/Mark-LIII) by [FatihMakes](https://www.youtube.com/@FatihMakes).**
> This repository is a modified version of that project and is shared under the same
> [CC BY-NC 4.0](LICENSE) licence: free for personal and non-commercial use, with credit.
> The original README is kept in [docs/MARK_LIII_ORIGINAL_README.md](docs/MARK_LIII_ORIGINAL_README.md).
> [What changed in this version](#what-this-version-adds-to-mark-liii) is listed below.

---

## Contents

- [What it can do](#what-it-can-do)
- [What this version adds to MARK LIII](#what-this-version-adds-to-mark-liii)
- [Quick start](#quick-start)
- [Optional features](#optional-features)
- [Your data stays on your PC](#your-data-stays-on-your-pc)
- [How it works](#how-it-works)
- [Project structure](#project-structure)
- [Running the tests](#running-the-tests)
- [Known limits](#known-limits)
- [Licence and credits](#licence-and-credits)

---

## What it can do

| Area | What you get |
|---|---|
| 🎙️ **Voice** | Real-time conversation in any language on the Gemini Live API, an optional local "Hey Jarvis" wake word, push-to-talk, a choice of microphone and speakers, and a voice gate that ignores background noise and the PC's own music |
| ⌨️ **Typed chat** | The same assistant by keyboard. Basic commands such as "open youtube" or "play Believer on Spotify" run instantly without an AI call, and the time, sums and unit conversions are answered locally |
| 🖥️ **Computer control** | Open installed apps, find any file on the PC, move/rename/organise files, volume, brightness, Wi-Fi, windows and shortcuts. It reads the screen with Windows' own OCR and UI Automation and checks that every action worked |
| 🌐 **Browser** | Playwright-driven browsing: page state (login, CAPTCHA, error, loading), tabs, links, and verified downloads and uploads |
| 🧩 **Multi-step tasks** | Requests are planned, then run step by step with dependencies, conditions, retries, timeouts, cancel and resume. Each step is checked against the real tool list |
| 🧠 **Memory** | Remembers facts about you with no size cap and recalls them on demand. You can correct or forget any fact, and duplicates and conflicts are detected |
| 🎓 **Learned skills** | Teach Mode: show JARVIS a desktop routine once and it can repeat it later. A self-healing agent spots why a step failed and recovers safely |
| 🔌 **Integrations** | Gmail (OAuth or app password), Outlook (Microsoft Graph or desktop), Telegram, WhatsApp (Desktop and Business), Instagram and GitHub, plus any **MCP server**. Secrets are encrypted with Windows DPAPI |
| 🤖 **AI providers** | Gemini for voice. Typed chat and planning can use Gemini, OpenAI, DeepSeek or Anthropic in the order you choose, or route through a local **OmniRoute** gateway |
| ✋ **Air Cursor** | Move and click the mouse with your hand in front of the webcam. Hand tracking runs on your PC with Google's MediaPipe model, and no video leaves it |
| 📱 **JARVIS Anywhere** | Send tasks to your PC from your phone through a private relay that only your own devices can reach, over Tailscale, with no public port. See [anywhere/README.md](anywhere/README.md) |
| ✨ **Ultimate menu** | A notebook and reminders, editable diagrams and charts, document excerpts, a scoped desktop copilot, a global hotkey, a visualiser and timing diagnostics |
| 🛡️ **Safety** | Shutdown, restart, Wi-Fi and, by default, every message send wait for a button **you** press, so the model can't confirm them itself. File and settings changes can be undone ("undo"), and a local audit log records what was changed |

## What this version adds to MARK LIII

MARK LIII already had the voice core, wake word, plugins, undo, the confirmation gate, theming and the remote dashboard. This version adds the following:

- **One route for every tool call.** Voice, chat, tasks and the screen agent all go through `core/tool_runtime.py`: argument checks, permission levels, duplicate detection, confirmation, a typed result and an audit entry.
- **A task engine and planner.** Multi-step requests are planned and checked, then run with dependencies, retries and resume (`core/task_engine.py`, `core/orchestrator.py`).
- **Real screen reading.** Windows OCR, UI Automation, app-readiness checks and a spell-fix for OCR mistakes. It works without an API key or internet.
- **An integration manager.** Connectors, OAuth with PKCE, a DPAPI credential vault, health checks and an MCP client (`integrations/`).
- **Several AI providers.** Gemini, OpenAI, DeepSeek and Anthropic behind one router, plus optional OmniRoute (`core/llm_router.py`, `core/providers/`).
- **Learned desktop skills and a self-healing agent** (`core/skills/`, `core/self_healing/`).
- **Air Cursor**, hand-gesture mouse control (`core/air_cursor.py`, `core/hand_tracker.py`).
- **JARVIS Anywhere**, phone-to-PC access over Tailscale (`anywhere/`).
- **The Ultimate menu**, productivity and visual tools (`ultimate/`).
- **Many reliability fixes**, including:
  - atomic saves of memory and history
  - a single running instance
  - a voice gate against room noise
  - a safer messaging path
  - secrets saved on another PC are set aside so the service can be reconnected
- **A regression suite of 1,174 tests** that runs in a throwaway copy of the project, so it never touches your real keys or history.

## Quick start

**You need:** Windows 10 or 11, **Python 3.13**, a microphone and speakers, and a free [Gemini API key](https://aistudio.google.com/apikey).

```powershell
git clone https://github.com/trishalapimpale063-sudo/Jarvis_version_01.git
cd Jarvis_version_01
python setup.py          # installs the packages for your OS and the Playwright browser
python main.py
```

On first launch, JARVIS opens a setup screen. Paste your Gemini key there and it is saved locally in `config/api_keys.json`. You can add other providers later in **Settings**.

**To get the exact package versions this version was tested with**, double-click `SETUP_NEW_LAPTOP.bat`. It runs the following, then checks the install:

```powershell
python -m pip install --no-deps -r requirements-lock.txt
python -m playwright install chromium
python tools\new_laptop_check.py
```

## Optional features

| Feature | How to turn it on |
|---|---|
| "Hey Jarvis" wake word | **⚙ → WAKE WORD** in the app (one-click local download) |
| Air Cursor | `python setup.py --air-cursor`, then **Settings → Air Cursor** |
| Integrations | **Settings → Integrations → Connect** on a service's row |
| MCP servers | **Settings → Integrations → Custom Integrations** |
| OmniRoute gateway | Start OmniRoute, then run `Setup_OmniRoute.bat` |
| JARVIS Anywhere (phone) | Install [Tailscale](https://tailscale.com/download) on the PC and the phone, then use **Ultimate → Anywhere → Share → Start pairing** |
| Word, Excel and PDF reading | `pip install pypdf python-docx pandas openpyxl` |

## Your data stays on your PC

Nothing personal is in this repository. JARVIS creates the following on first run, and [.gitignore](.gitignore) keeps them out of git:

| What | Where |
|---|---|
| API keys and settings | `config/api_keys.json` |
| Connector secrets (encrypted with DPAPI, readable only by your Windows account) | `config/vault/` |
| Long-term memory, chat history, learned skills and tasks | `memory/*.json`, `memory/skills/`, `memory/tasks/` |
| Logs and the action audit log | `logs/` |
| Backups and diagnostic reports | `backups/`, `reports/` |

## How it works

```
 voice ── Gemini Live session ─────────────┐
 typed chat ── command router (no AI) ─────┤
            ── intent → planner ───────────┼──► task engine ──┐
            ── text brain tool loop ───────┘                  │
 phone (Anywhere relay) ── allowlisted gateway ───────────────┤
                                                              ▼
                               tool runtime  (every tool call goes through here)
         arguments → permission level → duplicates → confirmation → run → result → audit
                                                              │
         actions/*.py (built-in tools) · plugins/*.py (drop-in) · integrations · MCP servers
```

Every built-in action describes itself with a `TOOL` dict in its own file, and every plugin does the same with a `PLUGIN` dict. Both are discovered at launch. To add a skill, copy `plugins/_template.py`.

## Project structure

```
main.py              Gemini Live session, audio I/O, wake/sleep, tool dispatch
ui.py, ui_extras.py  PyQt6 HUD: chat, settings, memory panel, plugin manager
setup.py             OS-aware installer (--air-cursor adds hand tracking)
actions/             Built-in tools: apps, files, browser, email, messages, media, screen agent, tasks…
core/                Tool runtime, task engine, planner, LLM router, vision/OCR, voice gate, undo, confirm,
                     Air Cursor, wake word, learned skills (skills/), self-healing (self_healing/), providers/
integrations/        Integration manager, OAuth, credential vault, MCP client, connectors/
anywhere/            JARVIS Anywhere: private relay, pairing, phone web app (web/)
ultimate/            Ultimate menu: notebook, visuals, copilot, documents, hotkey, push-to-talk, diagnostics
memory/              Memory, conversation history, retrieval, safe atomic storage
dashboard/           Local LAN dashboard
plugins/             Drop-in plugins (_template.py to start)
models/              hand_landmarker.task (MediaPipe hand model for Air Cursor)
tools/               Test runner, live checks, benchmarks, new-laptop check
tests/               Regression suite (pytest)
docs/                Original MARK LIII README
```

## Running the tests

```powershell
python tools\run_tests.py                 # whole suite in one process
python tools\run_tests.py --per-file      # each test file in its own process, with logs
```

The runner copies the source into a temporary folder, runs the tests there and deletes the copy afterwards, so your real keys, memory and history are never touched. Close JARVIS before running the tests.

**Last full run** (28 Nov 2026, Windows 11, Python 3.13): 37 of 37 test files passed, with **1,174 tests passed** and 1 skipped (a known Qt test).

## Known limits

- **Windows first.** The original MARK LIII also targets macOS and Linux. Many of the additions here are Windows-only and have not been tested elsewhere: the DPAPI vault, UI Automation, Windows OCR, Outlook desktop and Air Cursor.
- Tests use fakes for outside services. Sending real messages and driving real apps end to end has been checked only on the author's PC.
- The voice is only as fast as the Gemini Live API and your connection.
- JARVIS Anywhere needs Tailscale on both the PC and the phone.

## Licence and credits

- **Licence:** [Creative Commons Attribution-NonCommercial 4.0](LICENSE) (CC BY-NC 4.0), the same as the original. You may share and adapt it for **non-commercial** purposes, with credit. Commercial use is not permitted.
- **Original project:** MARK LIII, © 2026 FatihMakes ([YouTube](https://www.youtube.com/@FatihMakes) · [Instagram](https://www.instagram.com/fatihmakes)). This repository changes and extends that work, as described in [What this version adds](#what-this-version-adds-to-mark-liii).
- **Third-party files included:**
  - `models/hand_landmarker.task`: Google MediaPipe Hand Landmarker model, Apache 2.0.
  - `dashboard/static/crypto-js.min.js`: CryptoJS, MIT.
