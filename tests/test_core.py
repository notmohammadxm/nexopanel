import datetime as dt
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.user = {
            "id": 1,
            "name": "sample",
            "enabled": 1,
            "expires_at": None,
            "limit_bytes": 100,
            "upload_bytes": 30,
            "download_bytes": 20,
        }

    def test_password_hash_roundtrip(self):
        stored = app.password_hash("correct-horse-battery")
        self.assertTrue(app.verify_password("correct-horse-battery", stored))
        self.assertFalse(app.verify_password("wrong-password", stored))

    def test_quota_is_total_upload_plus_download(self):
        self.assertTrue(app.user_is_usable(self.user))
        self.user["download_bytes"] = 80
        self.assertFalse(app.user_is_usable(self.user))

    def test_zero_quota_means_unlimited(self):
        self.user["limit_bytes"] = 0
        self.user["upload_bytes"] = 10**15
        self.assertTrue(app.user_is_usable(self.user))

    def test_expired_user_is_not_usable(self):
        self.user["expires_at"] = (
            dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)
        ).isoformat()
        self.assertTrue(app.user_is_expired(self.user))
        self.assertFalse(app.user_is_usable(self.user))

    def test_ipv6_uri_is_bracketed(self):
        previous = app.CONFIG
        app.CONFIG = {
            "server_ip": "2001:db8::1",
            "vpn_port": 443,
            "public_key": "pubkey",
            "short_id": "0123456789abcdef",
            "client_server_name": "1.1.1.1",
        }
        try:
            uri = app.reality_uri({"uuid": "00000000-0000-4000-8000-000000000001", "name": "test user"})
            self.assertIn("@[2001:db8::1]:443?", uri)
            self.assertIn("security=reality", uri)
            self.assertIn("flow=xtls-rprx-vision", uri)
        finally:
            app.CONFIG = previous


if __name__ == "__main__":
    unittest.main()
