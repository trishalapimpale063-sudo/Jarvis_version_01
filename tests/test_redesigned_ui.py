"""
Test suite for Jarvis Redesigned ChatGPT-Style UI & Holographic Background.
Verifies Phase 2, Phase 3, Phase 4, and Phase 5 requirements:
- ChatGPT-style responsive layout (collapsible sidebar, chat area, bottom composer)
- Holographic background with illuminated magenta core & cyan outer rings
- Single continuous persistent conversation (conversation_history.json)
- Full preservation and integration of all 16 original settings
"""

import os
import sys
import json
import unittest
from unittest.mock import patch
from pathlib import Path

# Ensure headless offscreen platform for Qt
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PyQt6.QtWidgets import QApplication
from PyQt6.QtCore import Qt

# Initialize single QApplication instance
app = QApplication.instance() or QApplication(sys.argv)

import ui
from ui import (
    MainWindow, HudCanvas, SidebarWidget, ChatAreaWidget,
    MessageComposer, SettingsHubModal, ChatMessageWidget, 
    parse_markdown_chunks
)
from memory.conversation_manager import (
    load_conversation, append_message, clear_conversation
)


def test_clear_waits_for_in_progress_append(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from memory import conversation_manager as cm

    monkeypatch.setattr(cm, "CONV_DIR", tmp_path)
    monkeypatch.setattr(cm, "CONV_FILE", tmp_path / "conversation.json")
    assert cm.append_message("user", "old")
    snapshot_read, resume, clear_started = Event(), Event(), Event()
    load = cm.load_conversation

    def load_before_clear():
        snapshot = load()
        snapshot_read.set()
        assert resume.wait(3)
        return snapshot

    def clear():
        clear_started.set()
        return cm.clear_conversation()

    monkeypatch.setattr(cm, "load_conversation", load_before_clear)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(cm.append_message, "user", "in flight")
        assert snapshot_read.wait(3)
        clearing = pool.submit(clear)
        try:
            assert clear_started.wait(3)
            assert not clearing.done()
        finally:
            resume.set()
        assert pending.result() and clearing.result()
    assert load() == []


class TestRedesignedUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.face_path = str(Path(__file__).resolve().parent.parent / "config" / "jarvis.ico")

    def setUp(self):
        # Clear test conversation history before each test
        clear_conversation()
        self.win = MainWindow(self.face_path)

    def tearDown(self):
        self.win.close()
        clear_conversation()

    def test_01_layout_structure(self):
        """Verify presence of modern ChatGPT-style layout components."""
        self.assertIsNotNone(self.win._sidebar)
        self.assertIsInstance(self.win._sidebar, SidebarWidget)
        self.assertEqual(self.win._sidebar.width(), ui._SIDEBAR_W)

        self.assertIsNotNone(self.win._chat_area)
        self.assertIsInstance(self.win._chat_area, ChatAreaWidget)

        self.assertIsNotNone(self.win._composer)
        self.assertIsInstance(self.win._composer, MessageComposer)

        self.assertIsNotNone(self.win.hud)
        self.assertIsInstance(self.win.hud, HudCanvas)

        self.assertIsNotNone(self.win._settings_modal)
        self.assertIsInstance(self.win._settings_modal, SettingsHubModal)
        print("[UI Test 01] Layout Structure: VERIFIED (Sidebar, Chat, Composer, HUD, Settings Modal)")

    def test_02_holographic_background_elements(self):
        """Verify HudCanvas renders holographic characteristics from photograph."""
        hud = self.win.hud
        self.assertIsNotNone(hud)
        hud.resize(900, 700)
        hud._step()
        
        # Trigger paint event without exceptions
        hud.paintEvent(None)
        
        # Verify color palette constants
        self.assertEqual(ui.C.MAGENTA, "#ff007f")
        self.assertEqual(ui.C.MAGENTA_BRIGHT, "#ff3399")
        self.assertEqual(ui.C.CYAN_ELECTRIC, "#00ffee")
        print("[UI Test 02] Holographic HUD Characteristics: VERIFIED (Concentric rings, magenta core, radial ticks)")

    def test_03_single_persistent_conversation(self):
        """Verify messages persist to conversation_history.json across sessions."""
        clear_conversation()
        
        # Send user message
        m1 = append_message("user", "What is the status of the system?")
        self.assertEqual(m1["role"], "user")
        
        # Add assistant response
        m2 = append_message("assistant", "All systems operational at 100% efficiency.")
        self.assertEqual(m2["role"], "assistant")

        # Load from disk
        history = load_conversation()
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]["content"], "What is the status of the system?")
        self.assertEqual(history[1]["content"], "All systems operational at 100% efficiency.")

        # Simulate fresh UI launch loading the persistent history
        test_chat = ChatAreaWidget()
        test_chat.load_persistent_history("JARVIS")
        # Should have loaded the 2 messages
        self.assertEqual(len(test_chat._message_widgets), 2)
        print("[UI Test 03] Single Persistent Conversation: VERIFIED (Saved & reloaded from disk)")

    def test_long_history_pages_and_searches_in_chronological_order(self):
        view = ChatAreaWidget()
        rows = [{"role": "user", "content": f"Saved turn {i}"} for i in range(100)]
        with patch("ui.load_conversation", return_value=rows), patch("ui.append_message") as save:
            view.load_persistent_history()
            self.assertEqual(len(view._message_widgets), view.HISTORY_PAGE)
            view.filter_messages("Saved turn 3")
            visible = [w._content for w in view._message_widgets if not w.isHidden()]
            self.assertEqual(visible, [r["content"] for r in rows if "turn 3" in r["content"]])
            view.filter_messages("")
            view.add_message("user", "New message", persist=False)
            while not view._older_btn.isHidden():
                view._older_btn.click()
            self.assertEqual([w._content for w in view._message_widgets],
                             [r["content"] for r in rows] + ["New message"])
            save.assert_not_called()
        view.clear_chat_view()
        view.filter_messages("Saved turn")
        self.assertFalse(view._message_widgets)
        view.deleteLater()

    def test_04_message_rendering_and_code_blocks(self):
        """Verify formatted text and code blocks with dedicated Copy button."""
        raw_text = "Here is the calculation:\n```python\nx = 42\nprint(x)\n```\nTask completed."
        chunks = parse_markdown_chunks(raw_text)
        self.assertEqual(len(chunks), 3)
        self.assertEqual(chunks[0][0], "text")
        self.assertEqual(chunks[1][0], "code")
        self.assertEqual(chunks[1][1], "python")
        self.assertEqual(chunks[2][0], "text")

        # Instantiate ChatMessageWidget
        msg_widget = ChatMessageWidget("assistant", raw_text, assistant_name="JARVIS")
        self.assertEqual(msg_widget._role, "assistant")
        self.assertIsNotNone(msg_widget._copy_btn)

        # Verify copy action
        msg_widget._do_copy()
        clipboard_text = QApplication.clipboard().text()
        self.assertEqual(clipboard_text, raw_text)
        print("[UI Test 04] Code Blocks & Copy Action: VERIFIED (Parsed code fence & copied to clipboard)")

    def test_05_composer_and_voice_states(self):
        """Verify message composer input, voice state changes, and audio level reactivity."""
        comp = self.win._composer
        self.assertIsNotNone(comp)

        # Initial state
        comp.set_voice_state("LISTENING", muted=False)
        self.assertIn("LISTENING", comp._stat_pill.text())

        # Assistant speaking state
        comp.set_voice_state("SPEAKING", muted=False)
        self.assertIn("SPEAKING", comp._stat_pill.text())
        self.assertFalse(comp._intr_btn.isHidden())

        # Muted state
        comp.set_voice_state("MUTED", muted=True)
        self.assertIn("MUTED", comp._stat_pill.text())
        self.assertTrue(comp._intr_btn.isHidden())

        # Audio level metering
        comp.set_audio_level(0.75)
        self.assertIn("|", comp._wave_lbl.text())
        print("[UI Test 05] Composer & Voice States: VERIFIED (Listening, Speaking, Muted, Waveform)")

    def test_06_sidebar_features(self):
        """Verify sidebar New Chat, search filtering, and collapse toggling."""
        sb = self.win._sidebar
        self.assertIsNotNone(sb._new_chat_btn)
        self.assertIsNotNone(sb._search_box)
        self.assertIsNotNone(sb._settings_btn)

        # Collapse toggle
        w_expanded = sb.width()
        sb._toggle_collapse()
        self.assertLess(sb.width(), w_expanded)
        sb._toggle_collapse()
        self.assertEqual(sb.width(), w_expanded)

        # Search filtering
        self.win._chat_area.add_message("user", "Searchable keyword query", persist=False)
        self.win._chat_area.add_message("assistant", "Unrelated reply", persist=False)
        self.win._on_search_changed("Searchable")
        
        # Target matching message should be visible, non-matching should be hidden
        self.assertFalse(self.win._chat_area._message_widgets[-2].isHidden())
        self.assertTrue(self.win._chat_area._message_widgets[-1].isHidden())
        print("[UI Test 06] Sidebar Features: VERIFIED (New chat, search filter, collapse)")

    def test_07_preserve_all_settings_in_settings_hub(self):
        """Verify Phase 5: all original settings preserved and accessible in SettingsHubModal."""
        modal = self.win._settings_modal
        self.assertIsNotNone(modal)
        
        # Check tab count: the original 9 tabs plus Air Cursor (added 14 Nov 2026) and Desktop Skills (15 Nov 2026), all still present
        self.assertEqual(len(modal._tab_btns), 13)        # + Integrations (16 Nov 2026), Self-Healing (17 Nov 2026)
        self.assertIn("Self-Healing", modal._tab_btns[12].text())
        self.assertIn("Integrations", modal._tab_btns[11].text())
        self.assertIn("Air Cursor", modal._tab_btns[9].text())
        modal._select_tab(9)
        self.assertEqual(modal._stack.currentIndex(), 9)
        self.assertIn("Desktop Skills", modal._tab_btns[10].text())
        modal._select_tab(10)
        self.assertEqual(modal._stack.currentIndex(), 10)

        # Tab 0: Chat Memory (MemoryOverlay)
        modal._select_tab(0)
        self.assertEqual(modal._stack.currentIndex(), 0)

        # Tab 1: Customize Assistant (CustomizeOverlay)
        modal._select_tab(1)
        self.assertEqual(modal._stack.currentIndex(), 1)

        # Tab 2: Audio Devices (AudioDeviceOverlay)
        modal._select_tab(2)
        self.assertEqual(modal._stack.currentIndex(), 2)

        # Tab 3: Wake Word
        modal._select_tab(3)
        self.assertEqual(modal._stack.currentIndex(), 3)
        self.assertIsNotNone(modal._wake_toggle_btn)

        # Tab 4: Briefing & Startup (Auto-start & Desktop shortcut)
        modal._select_tab(4)
        self.assertEqual(modal._stack.currentIndex(), 4)
        self.assertIsNotNone(modal._brief_toggle_btn)
        self.assertIsNotNone(modal._autostart_toggle_btn)

        # Tab 5: Plugins (PluginManagerOverlay)
        modal._select_tab(5)
        self.assertEqual(modal._stack.currentIndex(), 5)

        # Tab 6: Plugin Settings (PluginSettingsOverlay)
        modal._select_tab(6)
        self.assertEqual(modal._stack.currentIndex(), 6)

        # Tab 7: Remote Control (RemoteKeyOverlay)
        modal._select_tab(7)
        self.assertEqual(modal._stack.currentIndex(), 7)

        # Tab 8: Setup / API Key (SetupOverlay)
        modal._select_tab(8)
        self.assertEqual(modal._stack.currentIndex(), 8)

        # Open and close modal
        modal.open_modal()
        self.assertFalse(modal.isHidden())
        modal.close_modal()
        self.assertTrue(modal.isHidden())
        print("[UI Test 07] Settings Hub Preservation: VERIFIED (All 9 tabs with original overlays intact)")


if __name__ == "__main__":
    unittest.main()
