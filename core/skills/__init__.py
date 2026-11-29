"""
core/skills — the Self-Learning Desktop Skill Engine.

JARVIS learns a new way of operating a Windows app from one demonstration, keeps it as a structured skill on disk, and runs
it again later with new values. It only ADDS to JARVIS: every existing tool keeps working exactly as before, and discovery
always prefers an existing tool over a learned skill (see engine.discover).

    schema.py     what a skill is (dataclasses, validation, filling in parameters)
    store.py      where skills live (memory/skills/*.json, atomic writes, versions kept)
    recorder.py   Teach Mode: watches one authorised demonstration (mouse, keys, focused window, UI Automation names)
    inference.py  demonstration -> draft skill (steps, parameters, preconditions, risky steps); one sanitised LLM call at most
    runner.py     runs a skill: finds controls by name, refuses to click blindly, stops at once, verifies the end state
    engine.py     the front door used by the desktop_skill tool, the command router and the Settings page
    ui.py         Settings -> Desktop Skills page and the "Teach Mode is recording" pill
"""
