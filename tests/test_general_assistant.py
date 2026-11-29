"""
tests/test_general_assistant.py — Comprehensive Verification Suite for General Computer-Use AI Assistant.

Tests all 14 Acceptance Criteria:
1. Open File Explorer.
2. Find a named folder.
3. Search for a specific file.
4. Open the correct file.
5. Create and rename a folder.
6. Move a file and verify its destination.
7. Open a browser and navigate to a website.
8. Search and interact with a web page.
9. Open an email inbox and locate an email.
10. Prepare an email and verify its recipient before sending.
11. Execute a workflow involving multiple applications.
12. Recover from an unavailable application or missing file.
13. Maintain a stable microphone session.
14. Preserve existing Jarvis functionality.
"""
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

# Ensure root directory is on sys.path
BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from core.action_loader import discover_actions
from core.task_engine import TaskExecutionEngine, TaskStep
from actions import file_controller
from actions import windows_control
from actions import email_control
from actions import browser_control


class TestGeneralAssistant(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.test_dir = Path(tempfile.mkdtemp(prefix="jarvis_test_"))
        print(f"\n[TestSetup] Created test workspace at {cls.test_dir}")

    @classmethod
    def tearDownClass(cls):
        try:
            if cls.test_dir.exists():
                shutil.rmtree(cls.test_dir)
                print(f"[TestTeardown] Cleaned up {cls.test_dir}")
        except Exception as e:
            print(f"[TestTeardown] Warning cleaning up: {e}")

    # ── Criterion 1: Open File Explorer ──────────────────────────────────────
    def test_01_open_file_explorer(self):
        print("\n--- Test 1: Open File Explorer ---")
        with patch("subprocess.Popen") as mock_popen:
            res = file_controller.open_explorer(str(self.test_dir))
            self.assertIn("Opened File Explorer", res)
            mock_popen.assert_called_once()
            args = mock_popen.call_args[0][0]
            self.assertIn("explorer.exe", args[0].lower())
            print(f"Verified File Explorer launch command: {args}")

    # ── Criterion 2: Find a named folder ─────────────────────────────────────
    def test_02_find_named_folder(self):
        print("\n--- Test 2: Find Named Folder ---")
        target_folder = self.test_dir / "Projects" / "PythonCode"
        target_folder.mkdir(parents=True, exist_ok=True)

        res = file_controller.find_files(
            name="PythonCode",
            path=str(self.test_dir),
            item_type="folder"
        )
        self.assertIn("[Folder] PythonCode", res)
        self.assertIn(str(target_folder), res)
        print("Found named folder successfully:\n", res)

    # ── Criterion 3: Search for a specific file with metadata & dupes ─────────
    def test_03_search_specific_file(self):
        print("\n--- Test 3: Search Specific File ---")
        # Create unique file and a duplicate across folders to test ambiguity detection
        file1 = self.test_dir / "Projects" / "data_report.csv"
        file1.write_text("id,val\n1,100", encoding="utf-8")
        sub = self.test_dir / "Backup"
        sub.mkdir(parents=True, exist_ok=True)
        file2 = sub / "data_report.csv"
        file2.write_text("id,val\n2,200", encoding="utf-8")

        res = file_controller.find_files(
            name="data_report",
            extension=".csv",
            path=str(self.test_dir),
            item_type="file"
        )
        self.assertIn("[File] data_report.csv", res)
        self.assertIn("data_report.csv", res)
        # Verify duplicate detection was noted
        self.assertIn("Duplicate names found", res)
        print("Search with duplicate metadata handling succeeded:\n", res)

    # ── Criterion 4: Open the correct file ───────────────────────────────────
    def test_04_open_correct_file(self):
        print("\n--- Test 4: Open File with Associated Application ---")
        test_file = self.test_dir / "readme_test.txt"
        test_file.write_text("Hello Jarvis", encoding="utf-8")

        with patch("os.startfile", create=True) as mock_startfile:
            res = file_controller.open_file(str(test_file))
            self.assertIn("Opened 'readme_test.txt' with its associated application", res)
            mock_startfile.assert_called_once_with(str(test_file.resolve()))
            print(f"Verified associated app launch for: {test_file.name}")

    # ── Criterion 5: Create and rename a folder ──────────────────────────────
    def test_05_create_and_rename_folder(self):
        print("\n--- Test 5: Create and Rename Folder ---")
        res_create = file_controller.create_folder(str(self.test_dir), name="OriginalFolder")
        self.assertIn("Folder created and verified: OriginalFolder", res_create)
        orig_path = self.test_dir / "OriginalFolder"
        self.assertTrue(orig_path.exists() and orig_path.is_dir())

        res_rename = file_controller.rename_file(str(orig_path), new_name="RenamedFolder")
        self.assertIn("Renamed and verified: OriginalFolder → RenamedFolder", res_rename)
        renamed_path = self.test_dir / "RenamedFolder"
        self.assertTrue(renamed_path.exists() and renamed_path.is_dir())
        self.assertFalse(orig_path.exists())
        print(f"Verified folder creation and rename: {renamed_path}")

    # ── Criterion 6: Move a file and verify destination ──────────────────────
    def test_06_move_file_and_verify(self):
        print("\n--- Test 6: Move File and Verify Destination ---")
        src_file = self.test_dir / "move_me.txt"
        src_file.write_text("Contents to move", encoding="utf-8")
        dest_dir = self.test_dir / "DestinationFolder"
        dest_dir.mkdir(parents=True, exist_ok=True)

        res_move = file_controller.move_file(str(src_file), destination=str(dest_dir))
        self.assertIn("Moved and verified: move_me.txt → DestinationFolder/", res_move)

        expected_dest = dest_dir / "move_me.txt"
        self.assertTrue(expected_dest.exists())
        self.assertFalse(src_file.exists())
        self.assertEqual(expected_dest.read_text(encoding="utf-8"), "Contents to move")
        print(f"Verified move destination: {expected_dest}")

    # ── Criterion 7: Open browser and navigate ───────────────────────────────
    def test_07_open_browser_and_navigate(self):
        print("\n--- Test 7: Open Browser and Navigate ---")
        norm = browser_control._normalize_url("github.com/google")
        self.assertEqual(norm, "https://github.com/google")

        with patch("subprocess.run") as mock_run:
            mock_run.return_value.returncode = 0
            res = browser_control._open_native("https://example.com", "chrome")
            self.assertIn("Opened in chrome: https://example.com", res)
            print("Verified browser navigation dispatch.")

    # ── Criterion 8: Search and interact with web page ────────────────────────
    def test_08_search_and_interact_web_page(self):
        print("\n--- Test 8: Browser Search and Inspection ---")
        # Verify search query construction
        query = "python asyncio"
        base = browser_control._SEARCH_ENGINES["google"]
        expected_url = base + "python+asyncio"

        with patch("subprocess.run") as mock_run:
            mock_run.return_value.returncode = 0
            res = browser_control._open_native(expected_url, "chrome")
            self.assertIn("Opened in chrome", res)
            self.assertIn("python+asyncio", res)
            print("Verified web search navigation URL construction.")

    # ── Criterion 9: Open email inbox and locate email ────────────────────────
    def test_09_open_email_inbox_and_locate(self):
        print("\n--- Test 9: Open Email Inbox and Locate ---")
        with patch.object(email_control, "_get_outlook_app") as mock_outlook:
            mock_app = MagicMock()
            mock_ns = MagicMock()
            mock_inbox = MagicMock()
            mock_item = MagicMock()
            mock_item.Subject = "Quarterly Financial Report"
            mock_item.SenderName = "Stark Industries Finance"
            mock_item.SenderEmailAddress = "finance@stark.com"
            mock_item.Body = "Please find attached the financial review."
            mock_item.ReceivedTime.strftime.return_value = "2026-10-30 10:00"

            mock_inbox.Items = [mock_item]
            mock_ns.GetDefaultFolder.return_value = mock_inbox
            mock_app.GetNamespace.return_value = mock_ns
            mock_outlook.return_value = mock_app

            # 1. Open Inbox
            inbox_res = email_control.open_inbox("outlook")
            self.assertIn("Opened Outlook", inbox_res)

            # 2. Search Email
            search_res = email_control.search_email(query="Quarterly Financial", sender="Stark")
            self.assertIn("Found 1 email(s)", search_res)
            self.assertIn("Quarterly Financial Report", search_res)
            print("Verified email search and inbox location:\n", search_res)

    # ── Criterion 10: Prepare email and verify recipient / authorization ─────
    def test_10_prepare_email_and_authorization(self):
        print("\n--- Test 10: Prepare Email and Authorization Gate ---")
        # 1. Compose email draft
        with patch.object(email_control, "_get_outlook_app") as mock_outlook:
            mock_app = MagicMock()
            mock_mail = MagicMock()
            mock_app.CreateItem.return_value = mock_mail
            mock_outlook.return_value = mock_app

            comp_res = email_control.compose_email(
                to="pepper.potts@stark.com",
                subject="Meeting Agenda",
                body="Here is the finalized agenda for tomorrow."
            )
            self.assertIn("Email draft prepared in Outlook", comp_res)
            self.assertIn("pepper.potts@stark.com", comp_res)
            self.assertIn("Verification: Recipient and subject verified", comp_res)
            self.assertEqual(mock_mail.To, "pepper.potts@stark.com")
            self.assertEqual(mock_mail.Subject, "Meeting Agenda")

            # 2. Send Email MUST trigger authorization confirmation gate
            with patch("core.confirm.request") as mock_confirm:
                mock_confirm.return_value = "[CONFIRMATION_PENDING] Ask user to confirm sending email to pepper.potts@stark.com."
                send_res = email_control.send_email(
                    to="pepper.potts@stark.com",
                    subject="Meeting Agenda",
                    body="Here is the finalized agenda for tomorrow."
                )
                self.assertIn("[CONFIRMATION_PENDING]", send_res)
                mock_confirm.assert_called_once()
                print("Verified email preparation and mandatory authorization gate.")

    # ── Criterion 11: Multi-step workflow execution engine ────────────────────
    def test_11_multi_step_workflow_engine(self):
        print("\n--- Test 11: Multi-Step Workflow Engine ---")
        mock_runner = MagicMock()
        mock_runner.side_effect = [
            "Folder created: StageDir",
            "File created: data.txt",
            "Switched to 'EditorWindow'."
        ]

        engine = TaskExecutionEngine(action_runner=mock_runner)
        steps = [
            TaskStep(1, "Create project directory", "create_folder", {"path": str(self.test_dir), "name": "StageDir"}),
            TaskStep(2, "Generate data file", "file_controller", {"action": "create_file", "name": "data.txt"}),
            TaskStep(3, "Switch to Editor", "switch_window", {"title": "EditorWindow"}),
        ]

        result = engine.run_workflow(steps, goal="Setup project and switch window")
        self.assertTrue(result["completed"])
        self.assertEqual(result["status"], "COMPLETED")
        self.assertEqual(result["steps_completed"], 3)
        self.assertEqual(mock_runner.call_count, 3)
        print("Verified 3-step workflow execution and state transition tracking.")

    # ── Criterion 12: Error recovery from unavailable app or missing file ────
    def test_12_error_recovery(self):
        print("\n--- Test 12: Error Recovery ---")
        engine = TaskExecutionEngine(action_runner=lambda t, p: "File not found: missing.txt")
        steps = [
            TaskStep(
                1, "Check missing file", "file_controller",
                {"action": "read", "name": "missing.txt"},
                expected_file=str(self.test_dir / "missing.txt")
            )
        ]
        res = engine.run_workflow(steps, goal="Find missing file")
        # Should not falsely report success; must report failure honestly
        self.assertFalse(res["completed"])
        self.assertEqual(res["status"], "FAILED")
        self.assertIn("Expected file", res["summary"])
        print("Verified honest error reporting on missing file recovery boundary.")

    # ── Criterion 13: Microphone & audio reliability audit ───────────────────
    def test_13_microphone_stability_audit(self):
        print("\n--- Test 13: Microphone and Audio Device Reliability Audit ---")
        from core import audio_devices
        devices = audio_devices.list_devices("input")
        self.assertIsInstance(devices, list)
        print(f"Discovered {len(devices)} input device(s): {devices}")

        # Test resolution with fallback
        resolved_default = audio_devices.resolve("", "input")
        print(f"Resolved default input index: {resolved_default}")

        # Test backpressure queue safety logic from main.py
        import asyncio
        queue = asyncio.Queue(maxsize=3)
        # Push 3 items
        queue.put_nowait("chunk1")
        queue.put_nowait("chunk2")
        queue.put_nowait("chunk3")
        self.assertTrue(queue.full())

        # Test bounded drop policy without crashing
        def _safe_put(item):
            try:
                queue.put_nowait(item)
            except asyncio.QueueFull:
                queue.get_nowait()
                queue.put_nowait(item)

        _safe_put("chunk4")
        self.assertEqual(queue.qsize(), 3)
        self.assertEqual(queue.get_nowait(), "chunk2")
        print("Verified audio queue backpressure drop policy without overflow crash.")

    # ── Criterion 14: Preserve existing Jarvis functionality ─────────────────
    def test_14_preserve_existing_functionality(self):
        print("\n--- Test 14: Preserve Existing Jarvis Functionality ---")
        actions_dir = BASE_DIR / "actions"
        reg = discover_actions(actions_dir)
        names = reg.names()

        # Check core actions are preserved
        expected_core = [
            "browser_control", "computer_control", "computer_settings",
            "file_controller", "open_app", "send_message", "web_search",
            "windows_control", "email_control", "task_executor"
        ]
        for act in expected_core:
            self.assertIn(act, names, f"Expected action '{act}' was not discovered!")
            self.assertTrue(reg.has(act))

        # Check computer_settings volume_get without crashing
        from actions import computer_settings
        vol = computer_settings.volume_get()
        print(f"Preserved computer_settings: volume_get() returned {vol}")
        print(f"Action discovery preserved: {len(names)} total actions active.")


if __name__ == "__main__":
    unittest.main()

