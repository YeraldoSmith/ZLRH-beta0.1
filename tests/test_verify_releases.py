"""Unit and regression tests for scripts/verify_releases.py."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import verify_releases as vr  # noqa: E402


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _build_tar_archive(archive_path: Path, top_dir: str, plat_files: dict[str, tuple[bytes, int]]) -> str:
    """Create a .tar.gz archive with valid inner SHA256SUMS and return the binary SHA-256."""
    sums_lines = []
    with tarfile.open(archive_path, "w:gz") as tf:
        for name, (content, mode) in sorted(plat_files.items()):
            info = tarfile.TarInfo(f"{top_dir}/{name}")
            info.size = len(content)
            info.mode = mode
            tf.addfile(info, io.BytesIO(content))
            sums_lines.append(f"{_sha256_bytes(content)}  {name}\n")
        sums_bytes = "".join(sums_lines).encode("utf-8")
        sums_info = tarfile.TarInfo(f"{top_dir}/SHA256SUMS")
        sums_info.size = len(sums_bytes)
        sums_info.mode = 0o644
        tf.addfile(sums_info, io.BytesIO(sums_bytes))
    return _sha256_bytes(plat_files["zlrh"][0])


def _build_zip_archive(archive_path: Path, top_dir: str, plat_files: dict[str, bytes]) -> str:
    """Create a .zip archive with valid inner SHA256SUMS and return the binary SHA-256."""
    sums_lines = []
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in sorted(plat_files.items()):
            zf.writestr(f"{top_dir}/{name}", content)
            sums_lines.append(f"{_sha256_bytes(content)}  {name}\n")
        zf.writestr(f"{top_dir}/SHA256SUMS", "".join(sums_lines).encode("utf-8"))
    return _sha256_bytes(plat_files["zlrh.exe"])


def _create_fixture_repo(root: Path) -> None:
    version = "1.0.0"
    label = "beta1"
    ver_label = f"{version}-{label}"
    rel_dir = root / "releases" / ver_label
    rel_dir.mkdir(parents=True)

    manifest_files: dict[str, dict[str, object]] = {}
    outer_sums: list[str] = []
    archive_names: list[str] = []

    for plat in vr.EXPECTED_PLATFORMS:
        top_dir = f"zlrh-{ver_label}-{plat}"
        if plat.startswith("windows-"):
            archive_name = f"{top_dir}.zip"
            bin_name = "zlrh.exe"
            files = {
                "COPYRIGHT.md": b"copyright\n",
                "EULA.md": b"eula\n",
                "INSTALL.md": b"install\n",
                "MANUAL.md": b"manual\n",
                "THIRD_PARTY_LICENSES.txt": b"licenses\n",
                "install.ps1": b"\xef\xbb\xbfWrite-Host 'ok'\r\n",
                "uninstall.ps1": b"\xef\xbb\xbfWrite-Host 'bye'\r\n",
                bin_name: f"bin-{plat}".encode("utf-8"),
            }
            bin_sha = _build_zip_archive(rel_dir / archive_name, top_dir, files)
        else:
            archive_name = f"{top_dir}.tar.gz"
            bin_name = "zlrh"
            files = {
                "COPYRIGHT.md": (b"copyright\n", 0o644),
                "EULA.md": (b"eula\n", 0o644),
                "INSTALL.md": (b"install\n", 0o644),
                "MANUAL.md": (b"manual\n", 0o644),
                "THIRD_PARTY_LICENSES.txt": (b"licenses\n", 0o644),
                "install.sh": (b"#!/bin/sh\nexit 0\n", 0o755),
                "uninstall.sh": (b"#!/bin/sh\nexit 0\n", 0o755),
                bin_name: (f"bin-{plat}".encode("utf-8"), 0o755),
            }
            bin_sha = _build_tar_archive(rel_dir / archive_name, top_dir, files)

        archive_path = rel_dir / archive_name
        archive_sha = vr.sha256_file(archive_path)
        outer_sums.append(f"{archive_sha}  {archive_name}\n")
        archive_names.append(archive_name)
        manifest_files[plat] = {
            "path": f"{ver_label}/{archive_name}",
            "size": archive_path.stat().st_size,
            "sha256": archive_sha,
            "bin": bin_name,
            "bin_sha256": bin_sha,
        }

    (rel_dir / "SHA256SUMS").write_text("".join(sorted(outer_sums)), encoding="utf-8", newline="\n")
    manifest = {
        "product": "zlrh",
        "version": version,
        "label": label,
        "published": "2026-12-26",
        "notes": "fixture release",
        "files": manifest_files,
    }
    (root / "releases" / "latest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    (root / "releases" / "latest.json.sig").write_bytes(base64.b64encode(b"\x01" * 64))

    doc_body = (
        f"# Fixture\n\nSee [EULA](EULA.md) and `releases/{ver_label}/`.\n\n"
        + "\n".join(f"- `{name}`" for name in archive_names)
        + f"\n\n```bash\ntar -xzf zlrh-{ver_label}-linux-x86_64.tar.gz\n```\n"
    )
    (root / "README.md").write_text(doc_body, encoding="utf-8", newline="\n")
    (root / "INSTALL.md").write_text(doc_body, encoding="utf-8", newline="\n")
    (root / "EULA.md").write_text("# EULA\n", encoding="utf-8", newline="\n")
    (root / "COPYRIGHT.md").write_text("# Copyright\n", encoding="utf-8", newline="\n")


class VerifyReleasesTests(unittest.TestCase):
    def test_real_repository_passes_integrity_and_docs(self) -> None:
        errors = vr.verify_repo(REPO_ROOT, skip_smoke=True)
        self.assertEqual(errors, [])

    def test_fixture_happy_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _create_fixture_repo(root)
            self.assertEqual(vr.verify_repo(root, skip_smoke=True), [])

    def test_detects_corrupted_archive_and_extra_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _create_fixture_repo(root)
            ver_dir = root / "releases" / "1.0.0-beta1"
            (ver_dir / "zlrh-1.0.0-beta1-linux-x86_64.tar.gz").write_bytes(b"corrupted")
            (ver_dir / "stray.txt").write_text("oops\n", encoding="utf-8")
            errors = vr.verify_release_dirs(root / "releases")
            self.assertTrue(any("SHA-256 mismatch" in e for e in errors), errors)
            self.assertTrue(any("unexpected files" in e for e in errors), errors)

    def test_detects_bad_signature_length_and_invalid_base64(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _create_fixture_repo(root)
            (root / "releases" / "latest.json.sig").write_bytes(base64.b64encode(b"short"))
            _, errors = vr.verify_latest_manifest(root)
            self.assertTrue(any("64 bytes" in e for e in errors), errors)

            (root / "releases" / "latest.json.sig").write_bytes(b"not!base64!")
            _, errors = vr.verify_latest_manifest(root)
            self.assertTrue(any("Base64" in e for e in errors), errors)

    def test_detects_bin_sha256_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _create_fixture_repo(root)
            manifest_path = root / "releases" / "latest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["files"]["linux-x86_64"]["bin_sha256"] = "0" * 64
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8", newline="\n")
            _, errors = vr.verify_latest_manifest(root)
            self.assertTrue(any("bin_sha256 mismatch" in e for e in errors), errors)

    def test_detects_unsafe_tar_and_zip_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad_tar = root / "bad.tar.gz"
            with tarfile.open(bad_tar, "w:gz") as tf:
                info = tarfile.TarInfo("../escape.txt")
                data = b"boom"
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            tar_errors = vr._safe_extract_tar(bad_tar, root / "out_tar")
            self.assertTrue(any("unsafe tar member path" in e for e in tar_errors), tar_errors)

            bad_zip = root / "bad.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("../escape.txt", b"boom")
            zip_errors = vr._safe_extract_zip(bad_zip, root / "out_zip")
            self.assertTrue(any("unsafe zip member path" in e for e in zip_errors), zip_errors)

    def test_detects_doc_regressions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _create_fixture_repo(root)
            manifest = json.loads((root / "releases" / "latest.json").read_text(encoding="utf-8"))
            install_md = root / "INSTALL.md"
            install_md.write_text(
                install_md.read_text(encoding="utf-8")
                + "\nSee [missing](MISSING.md)\n\n"
                + "```bash\n"
                + "tar -xzf zlrh-*-linux-x86_64.tar.gz\n"
                + "tar -xzf zlrh-0.9.0-beta0-linux-x86_64.tar.gz\n"
                + "zlrh --version # comment breaks zsh\n"
                + "```\n",
                encoding="utf-8",
                newline="\n",
            )
            errors = vr.verify_docs(root, manifest)
            self.assertTrue(any("broken relative link" in e for e in errors), errors)
            self.assertTrue(any("wildcard zlrh-*" in e for e in errors), errors)
            self.assertTrue(any("stale archive version" in e for e in errors), errors)
            self.assertTrue(any("zsh line-by-line paste" in e for e in errors), errors)

    def test_detects_missing_bom_on_ps1_and_crlf_on_sh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _create_fixture_repo(root)
            win_zip = root / "releases" / "1.0.0-beta1" / "zlrh-1.0.0-beta1-windows-x86_64.zip"
            bad_files = {
                "COPYRIGHT.md": b"copyright\n",
                "EULA.md": b"eula\n",
                "INSTALL.md": b"install\n",
                "MANUAL.md": b"manual\n",
                "THIRD_PARTY_LICENSES.txt": b"licenses\n",
                "install.ps1": b"Write-Host 'no bom'\r\n",
                "uninstall.ps1": b"\xef\xbb\xbfWrite-Host 'bye'\r\n",
                "zlrh.exe": b"bin-windows-x86_64",
            }
            bin_sha = _build_zip_archive(win_zip, "zlrh-1.0.0-beta1-windows-x86_64", bad_files)
            errors = vr.verify_archive(
                win_zip, "windows-x86_64", "zlrh.exe", bin_sha, "zlrh-1.0.0-beta1-windows-x86_64"
            )
            self.assertTrue(any("UTF-8 BOM" in e for e in errors), errors)

            lin_tar = root / "releases" / "1.0.0-beta1" / "zlrh-1.0.0-beta1-linux-x86_64.tar.gz"
            bad_lin = {
                "COPYRIGHT.md": (b"copyright\n", 0o644),
                "EULA.md": (b"eula\n", 0o644),
                "INSTALL.md": (b"install\n", 0o644),
                "MANUAL.md": (b"manual\n", 0o644),
                "THIRD_PARTY_LICENSES.txt": (b"licenses\n", 0o644),
                "install.sh": (b"#!/bin/sh\r\nexit 0\r\n", 0o644),
                "uninstall.sh": (b"#!/bin/sh\nexit 0\n", 0o755),
                "zlrh": (b"bin-linux-x86_64", 0o755),
            }
            lin_sha = _build_tar_archive(lin_tar, "zlrh-1.0.0-beta1-linux-x86_64", bad_lin)
            lin_errors = vr.verify_archive(
                lin_tar, "linux-x86_64", "zlrh", lin_sha, "zlrh-1.0.0-beta1-linux-x86_64"
            )
            self.assertTrue(any("not executable" in e for e in lin_errors), lin_errors)
            self.assertTrue(any("LF line endings" in e for e in lin_errors), lin_errors)


if __name__ == "__main__":
    unittest.main()
