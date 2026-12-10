import os
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from app import config_ui


class TestUIStatus(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        cfg_dir = os.path.join(self._tmp_dir.name, "config")
        os.makedirs(cfg_dir, exist_ok=True)
        self._patchers = [
            patch.object(config_ui, "PROJECT_ROOT", self._tmp_dir.name),
            patch.object(config_ui, "CONFIG_DIR", cfg_dir),
            patch.object(config_ui, "STATE_FILE", os.path.join(cfg_dir, ".config_state.json")),
            patch.object(config_ui, "GEMINI_CONFIG", os.path.join(cfg_dir, "gemini_config.yaml")),
            patch.object(config_ui, "JOB_CONFIG", os.path.join(cfg_dir, "config.yaml")),
            patch.object(config_ui, "SECRETS_CONFIG", os.path.join(cfg_dir, "secrets.yaml")),
            patch.object(config_ui, "BIO_CONFIG", os.path.join(cfg_dir, "bio_config.yaml")),
            patch.object(config_ui, "VERIFIED_STATUS", {}),
            patch.object(config_ui, "BOT_PAUSE_FILE", os.path.join(cfg_dir, ".bot_paused")),
        ]
        for p in self._patchers:
            p.start()
        self.client = config_ui.app.test_client()

    def tearDown(self):
        for p in reversed(self._patchers):
            p.stop()
        self._tmp_dir.cleanup()

    def test_bot_status_reports_stopped_and_modes(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            status_path = os.path.join(tmp_dir, ".bot_active")
            pause_path = os.path.join(tmp_dir, ".bot_paused")
            with patch.object(config_ui, "BOT_STATUS_FILE", status_path), \
                 patch.object(config_ui, "BOT_PAUSE_FILE", pause_path):
                headers = {"X-CSRF-Token": config_ui.CSRF_TOKEN}
                res_stopped = self.client.get("/bot_status")
                self.assertEqual(res_stopped.status_code, 200)
                self.assertEqual(res_stopped.get_json(), {"running": False, "mode": None, "paused": False})

                with open(status_path, "w", encoding="utf-8") as f:
                    f.write("scout")
                res_scout = self.client.get("/bot_status")
                self.assertEqual(res_scout.status_code, 200)
                self.assertEqual(res_scout.get_json(), {"running": True, "mode": "scout", "paused": False})

                with open(status_path, "w", encoding="utf-8") as f:
                    f.write("apply")
                res_apply = self.client.get("/bot_status")
                self.assertEqual(res_apply.status_code, 200)
                self.assertEqual(res_apply.get_json(), {"running": True, "mode": "apply", "paused": False})

    def test_index_renders_single_stop_button_with_mode_labels(self):
        res = self.client.get("/")
        self.assertEqual(res.status_code, 200)
        html = res.get_data(as_text=True)

        self.assertEqual(html.count('id="btnStop"'), 1)
        self.assertIn("🛑 Stop Bot Execution", html)
        self.assertIn("'Scout'", html)
        self.assertIn("'Applying'", html)
        self.assertEqual(html.count('id="btnPauseResume"'), 1)
        self.assertIn("Pause Bot", html)

    def test_pause_resume_and_stop_clears_pause(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            status_path = os.path.join(tmp_dir, ".bot_active")
            pause_path = os.path.join(tmp_dir, ".bot_paused")
            with patch.object(config_ui, "BOT_STATUS_FILE", status_path), \
                 patch.object(config_ui, "BOT_PAUSE_FILE", pause_path):
                headers = {"X-CSRF-Token": config_ui.CSRF_TOKEN}
                # When stopped, POST /pause_bot returns status == "ignored"
                res = self.client.post("/pause_bot", headers=headers)
                self.assertEqual(res.status_code, 200)
                data = res.get_json()
                self.assertEqual(data["status"], "ignored")

                # When .bot_active exists, POST /pause_bot returns success
                with open(status_path, "w", encoding="utf-8") as f:
                    f.write("scout")
                res = self.client.post("/pause_bot", headers=headers)
                self.assertEqual(res.status_code, 200)
                data = res.get_json()
                self.assertEqual(data["status"], "success")
                self.assertTrue(data["paused"])

                # GET /bot_status returns paused: True
                res = self.client.get("/bot_status")
                self.assertEqual(res.status_code, 200)
                data = res.get_json()
                self.assertTrue(data["paused"])

                # .bot_paused exists
                self.assertTrue(os.path.exists(pause_path))

                # POST /resume_bot returns success and paused == False
                res = self.client.post("/resume_bot", headers=headers)
                self.assertEqual(res.status_code, 200)
                data = res.get_json()
                self.assertEqual(data["status"], "success")
                self.assertFalse(data["paused"])

                # GET /bot_status returns paused: False
                res = self.client.get("/bot_status")
                self.assertEqual(res.status_code, 200)
                data = res.get_json()
                self.assertFalse(data["paused"])

                # .bot_paused is removed
                self.assertFalse(os.path.exists(pause_path))

                # Pausing again then POST /stop_bot removes both files
                res = self.client.post("/pause_bot", headers=headers)
                self.assertEqual(res.status_code, 200)
                data = res.get_json()
                self.assertEqual(data["status"], "success")
                self.assertTrue(data["paused"])
                self.assertTrue(os.path.exists(pause_path))

                res = self.client.post("/stop_bot", headers=headers)
                self.assertEqual(res.status_code, 200)
                self.assertFalse(os.path.exists(status_path))
                self.assertFalse(os.path.exists(pause_path))

    def test_check_stop_signal_waits_while_paused_and_resumes(self):
        from app.bot import utils as bot_utils

        original_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg_dir = os.path.join(tmp_dir, "config")
            os.makedirs(cfg_dir, exist_ok=True)
            status_path = os.path.join(cfg_dir, ".bot_active")
            pause_path = os.path.join(cfg_dir, ".bot_paused")

            try:
                os.chdir(tmp_dir)

                # Test 1: check_stop_signal blocks while .bot_paused exists,
                # then completes cleanly after .bot_paused is removed
                with open(status_path, "w", encoding="utf-8") as f:
                    f.write("scout")
                with open(pause_path, "w", encoding="utf-8") as f:
                    f.write("")

                thread_error = [None]
                thread_done = threading.Event()

                def run_check():
                    try:
                        bot_utils.check_stop_signal()
                    except Exception as e:
                        thread_error[0] = e
                    finally:
                        thread_done.set()

                t = threading.Thread(target=run_check, daemon=True)
                t.start()

                # Verify it blocks while paused
                time.sleep(0.3)
                self.assertFalse(thread_done.is_set(),
                                 "check_stop_signal should block while paused")

                # Remove .bot_paused to allow it to proceed
                os.remove(pause_path)

                # Wait for thread to complete
                thread_done.wait(timeout=5)
                self.assertTrue(thread_done.is_set(),
                                "Thread should complete after pause is removed")
                self.assertIsNone(thread_error[0],
                                  f"Thread should not raise, got: {thread_error[0]}")

                # Test 2: check_stop_signal raises STOP_SIGNAL when .bot_active
                # is removed while paused
                with open(status_path, "w", encoding="utf-8") as f:
                    f.write("scout")
                with open(pause_path, "w", encoding="utf-8") as f:
                    f.write("")

                thread_error2 = [None]
                thread_done2 = threading.Event()

                def run_check2():
                    try:
                        bot_utils.check_stop_signal()
                    except Exception as e:
                        thread_error2[0] = e
                    finally:
                        thread_done2.set()

                t2 = threading.Thread(target=run_check2, daemon=True)
                t2.start()

                # Let it start and block on pause
                time.sleep(0.3)
                self.assertFalse(thread_done2.is_set(),
                                 "check_stop_signal should block while paused")

                # Remove .bot_active while paused
                os.remove(status_path)

                # Wait for thread to complete
                thread_done2.wait(timeout=5)
                self.assertTrue(thread_done2.is_set(),
                                "Thread should complete after .bot_active removed")
                self.assertIsNotNone(thread_error2[0],
                                     "Thread should raise an exception")
                self.assertIn("STOP_SIGNAL", str(thread_error2[0]))

                # Cleanup pause file if still present
                if os.path.exists(pause_path):
                    os.remove(pause_path)

            finally:
                os.chdir(original_cwd)


if __name__ == "__main__":
    unittest.main()