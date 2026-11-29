"""
Unit tests for continuous active microphone task routing, voice-activated muting ("stop listening" / "mute"),
and real-time speech-to-text transcript conversion into the chat box.
"""

import os
import sys
import threading
import unittest

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PyQt6.QtWidgets import QApplication
app = QApplication.instance() or QApplication(sys.argv)

from ui import MainWindow, JarvisUI
from main import TOOL_DECLARATIONS, _is_microphone_mute_command


class TestVoiceMuteAndTranscription(unittest.TestCase):
    def setUp(self):
        self.face_path = "config/jarvis.ico"
        self.win = MainWindow(self.face_path)
        self.ui = JarvisUI(self.win)

    def tearDown(self):
        self.win.close()

    def test_01_tool_declaration_mute_assistant(self):
        """Verify mute_assistant is registered in TOOL_DECLARATIONS."""
        names = [t["name"] for t in TOOL_DECLARATIONS]
        self.assertIn("mute_assistant", names)
        tool = next(t for t in TOOL_DECLARATIONS if t["name"] == "mute_assistant")
        self.assertIn("stop listening", tool["description"].lower())

    def test_mute_command_recognition(self):
        for text in ("Mute.", "Hey Jarvis, mute!", "Please mute your mic", "Stop listening to me"):
            self.assertTrue(_is_microphone_mute_command(text), text)
        for text in ("unmute", "Don't mute", "mute the speakers", "What does mute mean?", "commute"):
            self.assertFalse(_is_microphone_mute_command(text), text)

    def test_03_speech_transcription_into_chatbox(self):
        """Verify spoken words are streamed into the composer chat box in real time."""
        # Simulate interim recognized speech arriving
        spoken_text = "What is the CPU usage and memory?"
        self.ui.set_transcript(spoken_text)
        app.processEvents()

        # The chat box beside the mic icon must contain the transcribed text
        self.assertEqual(self.win._composer.edit.toPlainText(), spoken_text)
        self.assertTrue(self.win._transcript_active)

        # When the user turn completes, message is moved to chat area and composer is cleared
        self.win._on_log_received(f"You: {spoken_text}")
        app.processEvents()

        self.assertFalse(self.win._transcript_active)
        self.assertEqual(self.win._composer.edit.toPlainText(), "")
        self.assertTrue(any(spoken_text in getattr(m, "_content", "") for m in self.win._chat_area._message_widgets))

    def test_04_voice_command_stop_listening_mutes(self):
        """Verify saying 'stop listening' or 'mute' immediately mutes the assistant."""
        self.assertFalse(self.ui.muted)

        changes = []
        self.ui.on_mute_changed = changes.append
        def mute_from_voice_thread():
            self.ui.muted = True
            self.ui.muted = True
        worker = threading.Thread(target=mute_from_voice_thread)
        worker.start()
        worker.join()
        self.assertEqual(changes, [True])
        app.processEvents()

        self.assertTrue(self.ui.muted)
        self.assertTrue(self.win.hud.muted)
        self.assertEqual(self.win._composer._voice_state, "MUTED")
        reopened = MainWindow(self.face_path)
        try:
            self.assertTrue(JarvisUI(reopened).muted)
            self.assertEqual(reopened._composer._voice_state, "MUTED")
        finally:
            reopened.close()
        self.win._toggle_mute()
        self.assertEqual(changes, [True, False])
        self.assertFalse(self.win._mute_file.exists())

    def test_05_composer_text_submission(self):
        """Verify typing directly in the chat box sends questions as text commands."""
        command_sent = []
        self.win.on_text_command = lambda cmd: command_sent.append(cmd)

        self.win._composer.edit.setPlainText("List files in downloads")
        self.win._composer._on_send_btn_clicked()
        app.processEvents()

        import time
        time.sleep(0.1)  # Allow thread to start
        self.assertIn("List files in downloads", command_sent)
        self.assertEqual(self.win._composer.edit.toPlainText(), "")


if __name__ == "__main__":
    unittest.main()
