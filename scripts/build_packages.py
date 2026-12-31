#!/usr/bin/env python3
"""Build secret-free GitHub source and offline local-kit archives from a whitelist."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOP_FILES = (
    ".dockerignore", ".env.example", ".gitignore", "Dockerfile", "LICENSE",
    "README.md", "SECURITY.md", "docker-compose.yml", "requirements.txt",
)
DOC_FILES = (
    "docs/ARCHITECTURE.md",
    "docs/WORKFLOW_IR_GUIDE.md",
    "docs/EXECUTION_CONTEXT_DESIGN.md",
)
FORBIDDEN_NAMES = {".env", ".git", "app_master_key", "settings.json", "tests", "qa", "__pycache__"}
FORBIDDEN_SUFFIXES = {".pyc", ".pyo", ".log", ".db", ".sqlite", ".sqlite3", ".pem", ".key"}
TEXT_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),
)


def collect_files() -> list[Path]:
    files = [ROOT / name for name in TOP_FILES]
    files.extend(ROOT / name for name in DOC_FILES)
    for folder in ("scripts", "src", ".github"):
        base = ROOT / folder
        if not base.exists():
            continue
        files.extend(path for path in base.rglob("*") if path.is_file())
    clean = []
    for path in files:
        rel = path.relative_to(ROOT)
        if path.is_symlink():
            raise ValueError(f"发布白名单不允许符号链接：{rel}")
        if any(part in FORBIDDEN_NAMES for part in rel.parts):
            continue
        if path.suffix in FORBIDDEN_SUFFIXES:
            continue
        clean.append(path)
    return sorted(set(clean))


def assert_safe_tree(stage: Path) -> list[str]:
    failures = []
    count = 0
    for path in sorted(stage.rglob("*")):
        if path.is_dir():
            if path.name in ("__pycache__", "qa", "tests"):
                failures.append(f"目录违规：{path.relative_to(stage)}")
            continue
        count += 1
        rel = path.relative_to(stage)
        if path.name in FORBIDDEN_NAMES or path.suffix in FORBIDDEN_SUFFIXES or "data" in rel.parts[:-1] and rel.parts[0] == "data":
            failures.append(f"文件名违规：{rel}")
        if path.suffix not in (".png", ".whl"):
            text = path.read_text(encoding="utf-8", errors="strict")
            if ("/" + "Users" + "/") in text:
                failures.append(f"包含本机绝对路径：{rel}")
            for pattern in TEXT_SECRET_PATTERNS:
                if pattern.search(text):
                    failures.append(f"疑似密钥字符串：{rel}（{pattern.pattern[:18]}…）")
    if failures:
        raise RuntimeError("发布包安全扫描失败：\n" + "\n".join(failures[:20]))
    return [str(p.relative_to(stage)) for p in sorted(stage.rglob("*")) if p.is_file()]


def write_checksums(stage: Path) -> None:
    lines = []
    for path in sorted(stage.rglob("*")):
        if path.is_file() and path.name != "SHA256SUMS":
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            lines.append(f"{digest}  {path.relative_to(stage).as_posix()}")
    (stage / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")


def zip_stage(stage: Path, archive: Path) -> None:
    if archive.exists():
        archive.unlink()
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for path in sorted(stage.rglob("*")):
            if path.is_file():
                arcname = (Path("QwQ") / path.relative_to(stage)).as_posix()
                zf.write(path, arcname)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_suffix(archive.suffix + ".sha256").write_text(f"{digest}  {archive.name}\n", encoding="utf-8")


def build_stage(target: Path) -> None:
    for source in collect_files():
        destination = target / source.relative_to(ROOT)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
    for script in (target / "scripts").glob("*.sh"):
        script.chmod(0o755)


def main() -> int:
    parser = argparse.ArgumentParser(description="构建零测试数据发布包")
    parser.add_argument("--output", default="dist/open-source", help="输出目录（默认 dist/open-source，已被 gitignore）")
    parser.add_argument("--offline-wheels", action="store_true", help="额外下载当前平台 wheels 并构建断网安装包（仅打包机需要网络）")
    args = parser.parse_args()
    out = (ROOT / args.output).resolve()
    out.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="qwq-package-stage-") as tmp:
        base = Path(tmp) / "source"
        build_stage(base)
        files = assert_safe_tree(base)
        write_checksums(base)
        source_zip = out / "QwQ-GitHub-Source.zip"
        zip_stage(base, source_zip)

        offline_zip = None
        if args.offline_wheels:
            kit = Path(tmp) / "offline-kit"
            build_stage(kit)
            subprocess.run(
                [sys.executable, "-m", "pip", "download", "--disable-pip-version-check", "-r", str(kit / "requirements.txt"), "-d", str(kit / "wheels")],
                check=True,
            )
            is_mac_arm = platform.system() == "Darwin" and platform.machine() == "arm64"
            if is_mac_arm and sys.version_info[:2] != (3, 12):
                subprocess.run(
                    [
                        sys.executable, "-m", "pip", "download", "--disable-pip-version-check",
                        "--only-binary=:all:", "--python-version", "3.12", "--implementation", "cp",
                        "--abi", "cp312", "--platform", "macosx_11_0_arm64",
                        "-r", str(kit / "requirements.txt"), "-d", str(kit / "wheels"),
                    ],
                    check=True,
                )
            assert_safe_tree(kit)
            write_checksums(kit)
            if is_mac_arm:
                label = "macOS-arm64-Py312-313"
            else:
                label = f"{platform.system().lower()}-{platform.machine().lower()}-Py{sys.version_info.major}{sys.version_info.minor}"
            offline_zip = out / f"QwQ-Offline-Kit-{label}.zip"
            zip_stage(kit, offline_zip)

    artifacts = [source_zip] + ([offline_zip] if offline_zip else [])
    manifest = {
        "source_file_count": len(files),
        "excluded_by_policy": ["tests/", "qa/", ".git/", ".env", "data/", "*.db", "app_master_key", "qa/runs/"],
        "artifacts": [
            {
                "file": archive.name,
                "bytes": archive.stat().st_size,
                "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
            }
            for archive in artifacts if archive
        ],
    }
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
