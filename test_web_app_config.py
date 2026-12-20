"""Startup configuration checks for the dashboard.

web_app reads its settings at import time, so each case imports it in a fresh
subprocess with a controlled environment and a temporary data directory.
"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
STRONG_SECRET = "x" * 48


def _import_web_app(extra_env: dict[str, str], code: str = "import web_app") -> subprocess.CompletedProcess:
    with tempfile.TemporaryDirectory() as temp_dir:
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in {"APP_SECRET_KEY", "OWNER_TWITCH_LOGIN"}
        }
        env.update(
            {
                "DATABASE_PATH": str(Path(temp_dir) / "test.db"),
                "MEDIA_ROOT": str(Path(temp_dir) / "media"),
                "TWITCH_CLIENT_ID": "test-client-id",
                "TWITCH_CLIENT_SECRET": "test-client-secret",
            }
        )
        env.update(extra_env)
        # Run from the temp dir so a developer's real .env is not loaded.
        return subprocess.run(
            [sys.executable, "-c", f"import sys; sys.path.insert(0, {str(PROJECT_ROOT)!r}); {code}"],
            cwd=temp_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )


class WebAppConfigTests(unittest.TestCase):
    def test_refuses_to_start_without_app_secret(self) -> None:
        result = _import_web_app({"OWNER_TWITCH_LOGIN": "someone"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("APP_SECRET_KEY", result.stderr)

    def test_refuses_short_app_secret(self) -> None:
        result = _import_web_app({"OWNER_TWITCH_LOGIN": "someone", "APP_SECRET_KEY": "short"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("APP_SECRET_KEY", result.stderr)

    def test_refuses_to_start_without_owner(self) -> None:
        result = _import_web_app({"APP_SECRET_KEY": STRONG_SECRET})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("OWNER_TWITCH_LOGIN", result.stderr)

    def test_dashboard_shows_configured_owner(self) -> None:
        code = (
            "import asyncio, web_app; "
            "page = asyncio.run(web_app.homepage()); "
            "assert '__OWNER_LOGIN__' not in page; "
            "assert 'Sign in as <strong>exampleowner</strong>' in page; "
            "assert 'roboticsam' not in page; "
            "print('ok')"
        )
        result = _import_web_app(
            {"APP_SECRET_KEY": STRONG_SECRET, "OWNER_TWITCH_LOGIN": "ExampleOwner"}, code
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ok", result.stdout)

    def test_existing_database_gains_moment_column(self) -> None:
        code = (
            "import os, sqlite3; "
            "db = os.environ['DATABASE_PATH']; "
            "con = sqlite3.connect(db); "
            "con.execute('CREATE TABLE vods (id TEXT PRIMARY KEY, filename TEXT NOT NULL, "
            "path TEXT NOT NULL, size_bytes INTEGER NOT NULL, duration_seconds REAL NOT NULL, "
            "created_at INTEGER NOT NULL)'); "
            "con.execute(\"INSERT INTO vods VALUES ('old', 'a.mp4', 'a.mp4', 1, 10.0, 0)\"); "
            "con.commit(); con.close(); "
            "import web_app; "
            "assert web_app.media_store.get_vod('old')['moment_json'] is None; "
            "vod = web_app.media_store.add_vod(vod_id='new', filename='b.mp4', path='b.mp4', "
            "size_bytes=1, duration_seconds=50.0, moment={'relative_seconds': 40, 'recent_messages': 30}); "
            "public = web_app._public_vod(vod); "
            "assert public['moment']['relative_seconds'] == 40, public; "
            "assert 'moment_json' not in public; "
            "print('ok')"
        )
        result = _import_web_app(
            {"APP_SECRET_KEY": STRONG_SECRET, "OWNER_TWITCH_LOGIN": "someone"}, code
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ok", result.stdout)


if __name__ == "__main__":
    unittest.main()
