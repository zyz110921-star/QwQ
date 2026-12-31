"""Unit tests for the shared outbound URL safety guard."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.core import net_guard  # noqa: E402


class NetGuardTest(unittest.TestCase):
    def test_blocks_local_private_and_metadata_addresses(self) -> None:
        for url in (
            "http://127.0.0.1:11434/v1",
            "https://10.0.0.5/v1",
            "http://172.16.0.1/",
            "http://192.168.1.10/",
            "http://169.254.169.254/latest/meta-data",
            "http://localhost:8765/",
            "http://[::1]/",
            "http://0.0.0.0/",
        ):
            with self.subTest(url=url), self.assertRaises(net_guard.BlockedURLAddress):
                net_guard.validate_public_url(url, resolve=False)
                net_guard.validate_public_url(url)

    def test_rejects_non_http_and_requires_https_when_asked(self) -> None:
        with self.assertRaises(net_guard.InvalidURLScheme):
            net_guard.validate_public_url("ftp://example.com/")
        with self.assertRaises(net_guard.InvalidURLScheme):
            net_guard.validate_public_url("not-a-url")
        with self.assertRaises(net_guard.InvalidURLScheme):
            net_guard.validate_public_url("http://8.8.8.8/v1", https_only=True)

    def test_allows_public_literal_and_proxy_fake_ip_range(self) -> None:
        self.assertEqual(
            net_guard.validate_public_url("https://8.8.8.8/v1"),
            "https://8.8.8.8/v1",
        )
        # Some VPN/TUN clients map public hosts into 198.18.0.0/15.
        self.assertEqual(
            net_guard.validate_public_url("https://198.18.0.17/v1"),
            "https://198.18.0.17/v1",
        )

    def test_guarded_connection_refuses_loopback(self) -> None:
        with self.assertRaises(net_guard.BlockedURLAddress):
            net_guard.create_connection(("127.0.0.1", 9))

    def test_redirect_targets_are_validated(self) -> None:
        handler = net_guard.PublicRedirectHandler(https_only=True)
        with self.assertRaises(net_guard.BlockedURLAddress):
            handler.redirect_request(
                None, None, 302, "Found", {}, "https://127.0.0.1/admin"
            )
        with self.assertRaises(net_guard.InvalidURLScheme):
            handler.redirect_request(
                None, None, 302, "Found", {}, "http://8.8.8.8/"
            )

    def test_public_only_context_toggle(self) -> None:
        self.assertFalse(net_guard.public_only())
        token = net_guard.set_public_only(True)
        try:
            self.assertTrue(net_guard.public_only())
        finally:
            net_guard.reset_public_only(token)
        self.assertFalse(net_guard.public_only())


if __name__ == "__main__":
    unittest.main()
