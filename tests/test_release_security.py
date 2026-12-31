from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.web import server  # noqa: E402


class ReleaseSecurityTest(unittest.TestCase):
    def test_unauthenticated_mode_cannot_bind_non_loopback(self) -> None:
        with mock.patch.dict(os.environ, {"QWQ_AUTH_DISABLED": "1"}, clear=False):
            for host in ("0.0.0.0", "::", "192.168.1.10", "10.0.0.5"):
                self.assertIsNotNone(server.validate_bind_security(host), host)
            for host in ("127.0.0.1", "::1", "localhost"):
                self.assertIsNone(server.validate_bind_security(host), host)
            with mock.patch.object(server, "QwQHTTPServer") as server_cls:
                code = server.main(["--host", "0.0.0.0", "--port", "0"])
            self.assertEqual(code, 2)
            server_cls.assert_not_called()
        with mock.patch.dict(os.environ, {"QWQ_AUTH_DISABLED": "0"}, clear=False):
            self.assertIsNone(server.validate_bind_security("0.0.0.0"))

    def test_local_start_script_shell_syntax(self) -> None:
        subprocess.run(["bash", "-n", str(PROJECT_ROOT / "scripts/start-local.sh")], check=True)

    def test_clean_archive_has_checksums_no_test_data_and_smoke_passes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="qwq-release-package-test-") as tmp:
            out = Path(tmp) / "out"
            subprocess.run(
                [sys.executable, str(PROJECT_ROOT / "scripts/build_packages.py"), "--output", str(out)],
                check=True,
                capture_output=True,
                text=True,
            )
            archive = out / "QwQ-GitHub-Source.zip"
            self.assertTrue(archive.is_file())
            sidecar = archive.with_suffix(".zip.sha256").read_text(encoding="utf-8")
            self.assertTrue(sidecar.startswith(hashlib.sha256(archive.read_bytes()).hexdigest()))
            extract_root = Path(tmp) / "extracted"
            with zipfile.ZipFile(archive) as zf:
                names = zf.namelist()
                self.assertIn("QwQ/LICENSE", names)
                self.assertIn("QwQ/SHA256SUMS", names)
                self.assertIn("QwQ/src/web/server.py", names)
                self.assertIn("QwQ/.github/workflows/ci.yml", names)
                for name in names:
                    rel = name.split("QwQ/", 1)[1]
                    parts = rel.split("/")
                    self.assertNotIn("tests", parts)
                    self.assertNotIn("qa", parts)
                    self.assertNotIn(".git", parts)
                    self.assertNotIn("__pycache__", parts)
                    self.assertNotEqual(Path(rel).name, ".env")
                    self.assertFalse(rel.endswith((".db", ".sqlite", ".log", ".pyc", ".key")))
                for info in zf.infolist():
                    if not info.filename.endswith("/"):
                        self.assertFalse(
                            "/Users/" in zf.read(info.filename).decode("utf-8", errors="ignore")
                            or "fictional-user" in zf.read(info.filename).decode("utf-8", errors="ignore")
                            or "示例姓名" in zf.read(info.filename).decode("utf-8", errors="ignore"),
                            info.filename,
                        )
                zf.extractall(extract_root)

            package_root = extract_root / "QwQ"
            for line in (package_root / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
                digest, rel = line.split("  ", 1)
                self.assertEqual(hashlib.sha256((package_root / rel).read_bytes()).hexdigest(), digest, rel)

            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", no_proxy="*", NO_PROXY="*")
            for key in ("QWQ_AUTH_DISABLED", "QWQ_LLM_API_KEY", "APP_MASTER_KEY"):
                env.pop(key, None)
            proc = subprocess.run(
                [sys.executable, str(package_root / "scripts/smoke_check.py")],
                cwd=str(package_root), env=env, capture_output=True, text=True, timeout=40,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertTrue(json.loads(proc.stdout)["ok"])
            self.assertFalse((package_root / "data").exists(), "smoke check wrote data into package directory")


if __name__ == "__main__":
    unittest.main()
