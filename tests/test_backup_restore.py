import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import patch

import yaml

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import app.config_ui as config_ui  # noqa: E402
from app.backup_restore import create_backup_zip, restore_backup_zip  # noqa: E402


class TestBackupRestore(unittest.TestCase):
    # ------------------------------------------------------------------ #
    # 1. Backup excludes sensitive files and strips keys                  #
    # ------------------------------------------------------------------ #
    def test_backup_excludes_sensitive_files_and_keys(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            # ---- populate temp project ----
            config_dir = os.path.join(tmp_dir, "config")
            work_dir = os.path.join(tmp_dir, "work")
            os.makedirs(config_dir, exist_ok=True)
            os.makedirs(work_dir, exist_ok=True)

            # config/secrets.yaml
            secrets = {"email": "alice@example.com", "personalInfo": {"phone": "123"}}
            with open(os.path.join(config_dir, "secrets.yaml"), "w") as f:
                yaml.dump(secrets, f)

            # config/gemini_config.yaml
            gemini_cfg = {"gemini_api_key": "SECRET_KEY", "model": "gemini-2.5-flash"}
            with open(os.path.join(config_dir, "gemini_config.yaml"), "w") as f:
                yaml.dump(gemini_cfg, f)

            # config/config.yaml
            main_cfg = {
                "positions": ["Python Dev"],
                "uploads": {"resume": "C:\\Users\\alice\\resume.pdf"},
            }
            with open(os.path.join(config_dir, "config.yaml"), "w") as f:
                yaml.dump(main_cfg, f)

            # work/resume.pdf
            with open(os.path.join(work_dir, "resume.pdf"), "wb") as f:
                f.write(b"%PDF-1.4")

            # work/bot.log
            with open(os.path.join(work_dir, "bot.log"), "w") as f:
                f.write("log line\n")

            # work/ml_seeds.json
            with open(os.path.join(work_dir, "ml_seeds.json"), "w") as f:
                json.dump({"seeds": [1, 2, 3]}, f)

            # work/job_history.db  (valid SQLite)
            db_path = os.path.join(work_dir, "job_history.db")
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE jobs (id INTEGER PRIMARY KEY, title TEXT)")
            conn.execute("INSERT INTO jobs (title) VALUES ('Python Dev')")
            conn.commit()
            conn.close()

            # ---- create backup ----
            zip_buf, included_files = create_backup_zip(
                tmp_dir,
                ["job_config", "ai_settings", "job_history", "ai_cache"],
            )

            zip_bytes = zip_buf.getvalue()
            self.assertIsInstance(zip_bytes, bytes)
            zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
            names = zf.namelist()

            # Should contain these
            self.assertIn("config/config.yaml", names)
            self.assertIn("config/gemini_config.yaml", names)
            self.assertIn("work/job_history.db", names)
            self.assertIn("work/ml_seeds.json", names)
            self.assertIn("manifest.json", names)

            # Should NOT contain these
            self.assertNotIn("config/secrets.yaml", names)
            self.assertNotIn("work/resume.pdf", names)
            self.assertNotIn("work/bot.log", names)
            self.assertNotIn("config/bio_config.yaml", names)

            # gemini_config.yaml inside ZIP must have NO gemini_api_key
            gemini_data = yaml.safe_load(zf.read("config/gemini_config.yaml"))
            self.assertNotIn("gemini_api_key", gemini_data)
            self.assertEqual(gemini_data.get("model"), "gemini-2.5-flash")

            # config.yaml inside ZIP must have uploads.resume == ""
            cfg_data = yaml.safe_load(zf.read("config/config.yaml"))
            self.assertEqual(cfg_data.get("uploads", {}).get("resume", ""), "")

            zf.close()

    # ------------------------------------------------------------------ #
    # 2. Restore preserves API key and blocks path traversal              #
    # ------------------------------------------------------------------ #
    def test_restore_preserves_api_key_and_blocks_traversal(self):
        # ---- build a malicious ZIP ----
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w") as zf:
            # gemini_config.yaml with bogus key
            evil_gemini = {
                "model": "gemini-2.5-pro",
                "gemini_api_key": "EVIL_KEY",
            }
            zf.writestr(
                "config/gemini_config.yaml",
                yaml.dump(evil_gemini),
            )

            # secrets.yaml (should be ignored)
            evil_secrets = {"email": "evil@example.com"}
            zf.writestr(
                "config/secrets.yaml",
                yaml.dump(evil_secrets),
            )

            # path-traversal entry
            zf.writestr("../../evil.txt", "pwned")

            # valid SQLite job_history.db
            with tempfile.TemporaryDirectory() as db_tmp:
                temp_db = os.path.join(db_tmp, "job_history.db")
                conn = sqlite3.connect(temp_db)
                conn.execute("CREATE TABLE jobs (id INTEGER PRIMARY KEY, title TEXT)")
                conn.execute("INSERT INTO jobs (title) VALUES ('Restored Job')")
                conn.commit()
                conn.close()
                with open(temp_db, "rb") as f:
                    db_bytes = f.read()
            zf.writestr("work/job_history.db", db_bytes)

        zip_bytes = zip_buf.getvalue()

        # ---- target directory with existing config ----
        with tempfile.TemporaryDirectory() as target_dir:
            config_dir = os.path.join(target_dir, "config")
            os.makedirs(config_dir, exist_ok=True)

            existing_gemini = {
                "gemini_api_key": "MY_REAL_KEY",
                "model": "gemini-2.0-flash",
            }
            with open(os.path.join(config_dir, "gemini_config.yaml"), "w") as f:
                yaml.dump(existing_gemini, f)

            existing_secrets = {"email": "me@example.com"}
            with open(os.path.join(config_dir, "secrets.yaml"), "w") as f:
                yaml.dump(existing_secrets, f)

            # ---- restore ----
            restore_backup_zip(
                target_dir,
                zip_bytes,
                ["ai_settings", "job_history"],
            )

            # gemini_config.yaml should have model from backup but keep real key
            with open(os.path.join(config_dir, "gemini_config.yaml")) as f:
                restored_gemini = yaml.safe_load(f)
            self.assertEqual(restored_gemini.get("model"), "gemini-2.5-pro")
            self.assertEqual(restored_gemini.get("gemini_api_key"), "MY_REAL_KEY")

            # secrets.yaml should be untouched
            with open(os.path.join(config_dir, "secrets.yaml")) as f:
                restored_secrets = yaml.safe_load(f)
            self.assertEqual(restored_secrets.get("email"), "me@example.com")

            # evil.txt must NOT exist anywhere
            evil_path = os.path.join(target_dir, "..", "..", "evil.txt")
            self.assertFalse(os.path.exists(os.path.normpath(evil_path)))
            # Also check inside target_dir
            self.assertFalse(
                os.path.exists(os.path.join(target_dir, "evil.txt"))
            )

    # ------------------------------------------------------------------ #
    # 3. HTTP backup and restore endpoints                                #
    # ------------------------------------------------------------------ #
    def test_http_backup_and_restore_endpoints(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            config_dir = os.path.join(tmp_dir, "config")
            os.makedirs(config_dir, exist_ok=True)

            # Create config files
            main_cfg = {"positions": ["Backend Dev"]}
            with open(os.path.join(config_dir, "config.yaml"), "w") as f:
                yaml.dump(main_cfg, f)

            gemini_cfg = {"gemini_api_key": "KEY123", "model": "gemini-2.5-flash"}
            with open(os.path.join(config_dir, "gemini_config.yaml"), "w") as f:
                yaml.dump(gemini_cfg, f)

            state_file = os.path.join(tmp_dir, "state.json")
            bot_status_file = os.path.join(tmp_dir, "bot_status.json")
            bot_pause_file = os.path.join(tmp_dir, "bot_pause.flag")
            verified_status = {}

            with patch.multiple(
                config_ui,
                PROJECT_ROOT=tmp_dir,
                CONFIG_DIR=config_dir,
                STATE_FILE=state_file,
                BOT_STATUS_FILE=bot_status_file,
                BOT_PAUSE_FILE=bot_pause_file,
                VERIFIED_STATUS=verified_status,
            ):
                client = config_ui.app.test_client()
                headers = {"X-CSRF-Token": config_ui.CSRF_TOKEN}

                # ---- POST /backup ----
                resp = client.post(
                    "/backup",
                    json={"categories": ["job_config", "ai_settings"]},
                    headers=headers,
                )
                self.assertEqual(resp.status_code, 200)
                self.assertIn("application/zip", resp.content_type)

                zip_bytes = resp.data
                zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
                zip_content = b""
                for name in zf.namelist():
                    zip_content += zf.read(name)
                self.assertNotIn(b"KEY123", zip_content)
                zf.close()

                # ---- POST /restore while bot is running -> 409 ----
                with open(bot_status_file, "w") as f:
                    json.dump({"running": True}, f)

                resp = client.post(
                    "/restore",
                    data={
                        "file": (io.BytesIO(zip_bytes), "backup.zip"),
                        "categories": json.dumps(["job_config"]),
                    },
                    content_type="multipart/form-data",
                    headers=headers,
                )
                self.assertEqual(resp.status_code, 409)

                # ---- Remove bot status, then restore -> 200 ----
                os.remove(bot_status_file)

                resp = client.post(
                    "/restore",
                    data={
                        "file": (io.BytesIO(zip_bytes), "backup.zip"),
                        "categories": json.dumps(["job_config"]),
                    },
                    content_type="multipart/form-data",
                    headers=headers,
                )
                self.assertEqual(resp.status_code, 200)
                body = resp.get_json()
                self.assertEqual(body.get("status"), "success")
                self.assertIn("config/config.yaml", body.get("restored", []))


if __name__ == "__main__":
    unittest.main()