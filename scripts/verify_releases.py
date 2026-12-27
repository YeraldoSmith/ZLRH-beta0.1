#!/usr/bin/env python3
"""Verify ZLRH-beta0.1 release archives, manifests, docs, and Linux install/CLI flow.

Pure Python standard library; safe to run against this release-only repository
without modifying any files under releases/.

Usage:
    python3 scripts/verify_releases.py
    python3 scripts/verify_releases.py --skip-smoke
    python3 scripts/verify_releases.py --repo-root /path/to/repo --skip-smoke
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import os
import platform
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path
from typing import Any

EXPECTED_PLATFORMS = (
    "linux-x86_64",
    "macos-arm64",
    "macos-x86_64",
    "windows-x86_64",
)
COMMON_PACKAGE_FILES = {
    "COPYRIGHT.md",
    "EULA.md",
    "INSTALL.md",
    "MANUAL.md",
    "SHA256SUMS",
    "THIRD_PARTY_LICENSES.txt",
}
REQUIRED_MANIFEST_KEYS = ("product", "version", "label", "published", "notes", "files")
REQUIRED_FILE_KEYS = ("path", "size", "sha256", "bin", "bin_sha256")
SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64}) [ *](.+)$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
ARCHIVE_VER_RE = re.compile(r"zlrh-(\d+\.\d+\.\d+-[A-Za-z0-9._-]+?)-(?:linux|macos|windows)-")
WILDCARD_CMD_RE = re.compile(r"\b(?:tar\s+-[a-zA-Z]*f|cd)\s+zlrh-\*")
BASH_COMMENT_RE = re.compile(r"(?:^|\s)#")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_sha256sums(path: Path) -> tuple[dict[str, str], list[str]]:
    errors: list[str] = []
    entries: dict[str, str] = {}
    if not path.is_file():
        return entries, [f"missing SHA256SUMS: {path}"]

    raw = path.read_bytes()
    if b"\r\n" in raw:
        errors.append(f"SHA256SUMS must use LF line endings: {path}")

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return entries, [f"SHA256SUMS is not valid UTF-8 ({path}): {exc}"]

    for lineno, line in enumerate(text.splitlines(), 1):
        if not line:
            continue
        match = SHA256_LINE_RE.match(line)
        if not match:
            errors.append(f"malformed SHA256SUMS line {path}:{lineno}: {line!r}")
            continue
        checksum, name = match.group(1).lower(), match.group(2)
        if "/" in name or "\\" in name or name in ("", ".", ".."):
            errors.append(f"unsafe filename in SHA256SUMS {path}:{lineno}: {name!r}")
            continue
        if name in entries:
            errors.append(f"duplicate entry in SHA256SUMS {path}:{lineno}: {name}")
            continue
        entries[name] = checksum
    return entries, errors


def _verify_dir_checksums(directory: Path, expected_names: set[str], label: str) -> list[str]:
    sums_path = directory / "SHA256SUMS"
    entries, errors = parse_sha256sums(sums_path)
    if set(entries) != expected_names:
        missing = sorted(expected_names - set(entries))
        extra = sorted(set(entries) - expected_names)
        if missing:
            errors.append(f"{label} SHA256SUMS missing entries: {missing}")
        if extra:
            errors.append(f"{label} SHA256SUMS unexpected entries: {extra}")
    for name, expected_hash in sorted(entries.items()):
        target = directory / name
        if not target.is_file():
            errors.append(f"{label} file referenced by SHA256SUMS is missing: {name}")
            continue
        actual_hash = sha256_file(target)
        if actual_hash != expected_hash:
            errors.append(
                f"{label} SHA-256 mismatch for {name}: expected {expected_hash}, got {actual_hash}"
            )
    return errors


def _is_archive_name(name: str) -> bool:
    return name.endswith(".tar.gz") or name.endswith(".zip")


def verify_release_dirs(releases_dir: Path) -> list[str]:
    errors: list[str] = []
    if not releases_dir.is_dir():
        return [f"missing releases directory: {releases_dir}"]

    subdirs = sorted(p for p in releases_dir.iterdir() if p.is_dir())
    if not subdirs:
        return [f"no version subdirectories found in {releases_dir}"]

    for subdir in subdirs:
        files = {p.name for p in subdir.iterdir() if p.is_file()}
        dirs = [p.name for p in subdir.iterdir() if p.is_dir()]
        if dirs:
            errors.append(f"{subdir.name} contains unexpected subdirectories: {sorted(dirs)}")
        archives = {name for name in files if _is_archive_name(name)}
        stray = sorted(files - archives - {"SHA256SUMS"})
        if stray:
            errors.append(f"{subdir.name} contains unexpected files: {stray}")
        if not archives:
            errors.append(f"{subdir.name} contains no release archives")
            continue
        errors.extend(_verify_dir_checksums(subdir, archives, f"releases/{subdir.name}"))
    return errors


def _safe_extract_tar(archive_path: Path, dest: Path) -> list[str]:
    errors: list[str] = []
    dest_resolved = dest.resolve()
    with tarfile.open(archive_path, "r:gz") as tf:
        members = tf.getmembers()
        for member in members:
            member_path = Path(member.name)
            if member_path.is_absolute() or ".." in member_path.parts or "\\" in member.name:
                errors.append(f"{archive_path.name}: unsafe tar member path: {member.name!r}")
                continue
            if member.issym() or member.islnk() or member.isdev():
                errors.append(f"{archive_path.name}: disallowed special tar member: {member.name!r}")
                continue
            resolved = (dest_resolved / member_path).resolve()
            if not resolved.is_relative_to(dest_resolved):
                errors.append(f"{archive_path.name}: tar member escapes root: {member.name!r}")
        if errors:
            return errors
        if hasattr(tarfile, "data_filter"):
            tf.extractall(dest_resolved, members=members, filter="data")
        else:
            tf.extractall(dest_resolved, members=members)
    return errors


def _safe_extract_zip(archive_path: Path, dest: Path) -> list[str]:
    errors: list[str] = []
    dest_resolved = dest.resolve()
    with zipfile.ZipFile(archive_path, "r") as zf:
        infos = zf.infolist()
        for info in infos:
            if "\\" in info.filename:
                errors.append(f"{archive_path.name}: unsafe backslash in zip member: {info.filename!r}")
                continue
            member_path = Path(info.filename)
            if member_path.is_absolute() or ".." in member_path.parts:
                errors.append(f"{archive_path.name}: unsafe zip member path: {info.filename!r}")
                continue
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                errors.append(f"{archive_path.name}: disallowed symlink in zip: {info.filename!r}")
                continue
            resolved = (dest_resolved / member_path).resolve()
            if not resolved.is_relative_to(dest_resolved):
                errors.append(f"{archive_path.name}: zip member escapes root: {info.filename!r}")
        if errors:
            return errors
        zf.extractall(dest_resolved)
    return errors


def verify_archive(
    archive_path: Path,
    plat: str,
    bin_name: str,
    expected_bin_sha256: str,
    expected_dir_name: str,
) -> list[str]:
    errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix="zlrh-verify-") as tmp:
        dest = Path(tmp)
        try:
            if archive_path.name.endswith(".tar.gz"):
                errors.extend(_safe_extract_tar(archive_path, dest))
            elif archive_path.name.endswith(".zip"):
                errors.extend(_safe_extract_zip(archive_path, dest))
            else:
                return [f"unsupported archive format: {archive_path.name}"]
        except (tarfile.TarError, zipfile.BadZipFile, OSError) as exc:
            return [f"failed to extract {archive_path.name}: {exc}"]
        if errors:
            return errors

        pkg_dir = dest / expected_dir_name
        if not pkg_dir.is_dir():
            found = sorted(p.name for p in dest.iterdir())
            return [
                f"{archive_path.name}: expected top-level directory {expected_dir_name!r}, found {found}"
            ]
        top_entries = sorted(p.name for p in dest.iterdir())
        if top_entries != [expected_dir_name]:
            errors.append(f"{archive_path.name}: unexpected top-level entries: {top_entries}")

        actual_files = {p.name for p in pkg_dir.iterdir() if p.is_file()}
        platform_scripts = (
            {"install.ps1", "uninstall.ps1"}
            if plat.startswith("windows-")
            else {"install.sh", "uninstall.sh"}
        )
        expected_files = COMMON_PACKAGE_FILES | platform_scripts | {bin_name}
        if actual_files != expected_files:
            missing = sorted(expected_files - actual_files)
            extra = sorted(actual_files - expected_files)
            if missing:
                errors.append(f"{archive_path.name}: missing package files: {missing}")
            if extra:
                errors.append(f"{archive_path.name}: unexpected package files: {extra}")

        errors.extend(
            _verify_dir_checksums(pkg_dir, actual_files - {"SHA256SUMS"}, archive_path.name)
        )

        bin_path = pkg_dir / bin_name
        if bin_path.is_file():
            actual_bin_hash = sha256_file(bin_path)
            if actual_bin_hash != expected_bin_sha256:
                errors.append(
                    f"{archive_path.name}: bin_sha256 mismatch for {bin_name}: "
                    f"expected {expected_bin_sha256}, got {actual_bin_hash}"
                )

        if plat.startswith("windows-"):
            for script_name in sorted(platform_scripts):
                script = pkg_dir / script_name
                if script.is_file():
                    raw = script.read_bytes()
                    if not raw.startswith(b"\xef\xbb\xbf"):
                        errors.append(
                            f"{archive_path.name}: {script_name} missing UTF-8 BOM (needed by PowerShell 5.1)"
                        )
        else:
            for script_name in sorted(platform_scripts):
                script = pkg_dir / script_name
                if not script.is_file():
                    continue
                if not os.access(script, os.X_OK):
                    errors.append(f"{archive_path.name}: {script_name} is not executable")
                if b"\r\n" in script.read_bytes():
                    errors.append(f"{archive_path.name}: {script_name} must use LF line endings")
                proc = subprocess.run(
                    ["sh", "-n", str(script)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode != 0:
                    errors.append(
                        f"{archive_path.name}: sh -n failed for {script_name}: {proc.stderr.strip()}"
                    )
    return errors


def verify_latest_manifest(repo_root: Path) -> tuple[dict[str, Any] | None, list[str]]:
    errors: list[str] = []
    releases_dir = repo_root / "releases"
    manifest_path = releases_dir / "latest.json"
    sig_path = releases_dir / "latest.json.sig"

    if not manifest_path.is_file():
        return None, [f"missing manifest: {manifest_path}"]
    raw_manifest = manifest_path.read_bytes()
    if b"\r\n" in raw_manifest:
        errors.append("releases/latest.json must use LF line endings")
    try:
        manifest = json.loads(raw_manifest.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, [f"invalid releases/latest.json: {exc}"]

    if not isinstance(manifest, dict):
        return None, ["releases/latest.json must be a JSON object"]

    for key in REQUIRED_MANIFEST_KEYS:
        if key not in manifest or not manifest[key]:
            errors.append(f"releases/latest.json missing or empty required field: {key}")

    if not sig_path.is_file():
        errors.append(f"missing signature file: {sig_path}")
    else:
        sig_raw = sig_path.read_bytes().strip()
        try:
            sig_bytes = base64.b64decode(sig_raw, validate=True)
        except (binascii.Error, ValueError) as exc:
            errors.append(f"releases/latest.json.sig is not valid Base64: {exc}")
        else:
            if len(sig_bytes) != 64:
                errors.append(
                    f"releases/latest.json.sig must decode to 64 bytes (Ed25519), got {len(sig_bytes)}"
                )

    if manifest.get("product") != "zlrh":
        errors.append(f"unexpected product in latest.json: {manifest.get('product')!r}")
    published = manifest.get("published", "")
    if not isinstance(published, str) or not DATE_RE.match(published):
        errors.append(f"invalid published date in latest.json: {published!r}")

    version = manifest.get("version")
    label = manifest.get("label")
    files_map = manifest.get("files")
    if not isinstance(version, str) or not isinstance(label, str) or not isinstance(files_map, dict):
        return manifest, errors

    ver_dir_name = f"{version}-{label}"
    ver_dir = releases_dir / ver_dir_name
    if not ver_dir.is_dir():
        errors.append(f"latest.json points to missing directory: releases/{ver_dir_name}")
        return manifest, errors

    if tuple(sorted(files_map)) != tuple(sorted(EXPECTED_PLATFORMS)):
        errors.append(
            f"latest.json files keys mismatch: expected {sorted(EXPECTED_PLATFORMS)}, "
            f"got {sorted(files_map)}"
        )

    referenced_archives: set[str] = set()
    releases_resolved = releases_dir.resolve()
    for plat, info in sorted(files_map.items()):
        if not isinstance(info, dict):
            errors.append(f"latest.json files.{plat} must be an object")
            continue
        for key in REQUIRED_FILE_KEYS:
            if key not in info:
                errors.append(f"latest.json files.{plat} missing key: {key}")
        if not all(key in info for key in REQUIRED_FILE_KEYS):
            continue

        rel_path = Path(str(info["path"]))
        if rel_path.is_absolute() or ".." in rel_path.parts:
            errors.append(f"latest.json files.{plat}.path is unsafe: {info['path']!r}")
            continue
        archive_path = (releases_resolved / rel_path).resolve()
        if not archive_path.is_relative_to(releases_resolved):
            errors.append(f"latest.json files.{plat}.path escapes releases/: {info['path']!r}")
            continue
        if archive_path.parent != ver_dir.resolve():
            errors.append(
                f"latest.json files.{plat}.path must live under releases/{ver_dir_name}/: {info['path']}"
            )
        if not archive_path.is_file():
            errors.append(f"latest.json files.{plat} archive does not exist: {info['path']}")
            continue

        referenced_archives.add(archive_path.name)
        actual_size = archive_path.stat().st_size
        if actual_size != info["size"]:
            errors.append(
                f"latest.json files.{plat}.size mismatch: expected {info['size']}, got {actual_size}"
            )
        actual_sha = sha256_file(archive_path)
        expected_sha = str(info["sha256"]).lower()
        if actual_sha != expected_sha:
            errors.append(
                f"latest.json files.{plat}.sha256 mismatch: expected {expected_sha}, got {actual_sha}"
            )
        expected_top = f"zlrh-{ver_dir_name}-{plat}"
        errors.extend(
            verify_archive(
                archive_path,
                plat,
                str(info["bin"]),
                str(info["bin_sha256"]).lower(),
                expected_top,
            )
        )

    actual_archives = {p.name for p in ver_dir.iterdir() if p.is_file() and _is_archive_name(p.name)}
    if actual_archives != referenced_archives:
        extra = sorted(actual_archives - referenced_archives)
        if extra:
            errors.append(f"releases/{ver_dir_name} has archives absent from latest.json: {extra}")

    return manifest, errors


def _iter_doc_sections(text: str) -> tuple[list[tuple[int, str]], list[tuple[int, str, str]]]:
    """Return (prose_lines, fenced_code_lines) as (lineno, line) and (lineno, lang, line)."""
    prose: list[tuple[int, str]] = []
    fenced: list[tuple[int, str, str]] = []
    in_fence = False
    fence_lang = ""
    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = line.lstrip()
        if stripped.startswith("```"):
            if not in_fence:
                in_fence = True
                fence_lang = stripped[3:].strip().split()[0].lower() if stripped[3:].strip() else ""
            else:
                in_fence = False
                fence_lang = ""
            continue
        if in_fence:
            fenced.append((lineno, fence_lang, line))
        else:
            prose.append((lineno, line))
    return prose, fenced


def verify_docs(repo_root: Path, manifest: dict[str, Any] | None) -> list[str]:
    errors: list[str] = []
    for doc_name in ("README.md", "INSTALL.md", "EULA.md", "COPYRIGHT.md"):
        doc_path = repo_root / doc_name
        if not doc_path.is_file():
            errors.append(f"missing doc file: {doc_name}")
            continue
        raw = doc_path.read_bytes()
        if b"\r\n" in raw:
            errors.append(f"{doc_name} must use LF line endings")
        text = raw.decode("utf-8")
        prose, fenced = _iter_doc_sections(text)

        for lineno, line in prose:
            for match in LINK_RE.finditer(line):
                target = match.group(1).strip()
                if (
                    target.startswith(("http://", "https://", "mailto:", "#"))
                    or not target
                ):
                    continue
                target_path_str = target.split("#", 1)[0]
                if not target_path_str:
                    continue
                resolved = (doc_path.parent / target_path_str).resolve()
                if not resolved.exists():
                    errors.append(f"{doc_name}:{lineno}: broken relative link target: {target}")

        if doc_name not in ("README.md", "INSTALL.md"):
            continue

        for lineno, lang, line in fenced:
            if WILDCARD_CMD_RE.search(line):
                errors.append(
                    f"{doc_name}:{lineno}: wildcard zlrh-* command breaks when multiple versions exist: {line.strip()}"
                )
            if lang in ("bash", "sh", "zsh") and BASH_COMMENT_RE.search(line):
                errors.append(
                    f"{doc_name}:{lineno}: shell comment '#' breaks zsh line-by-line paste: {line.strip()}"
                )
            if manifest and isinstance(manifest.get("version"), str) and isinstance(manifest.get("label"), str):
                expected_ver = f"{manifest['version']}-{manifest['label']}"
                for ver_match in ARCHIVE_VER_RE.finditer(line):
                    found_ver = ver_match.group(1)
                    if found_ver != expected_ver:
                        errors.append(
                            f"{doc_name}:{lineno}: stale archive version {found_ver!r} in code block (expected {expected_ver!r})"
                        )

        if manifest and isinstance(manifest.get("version"), str) and isinstance(manifest.get("label"), str):
            ver_dir = f"releases/{manifest['version']}-{manifest['label']}"
            if ver_dir not in text:
                errors.append(f"{doc_name}: missing reference to current release dir {ver_dir}")
            files_map = manifest.get("files")
            if isinstance(files_map, dict):
                for plat, info in sorted(files_map.items()):
                    archive_name = Path(str(info["path"])).name
                    if archive_name not in text:
                        errors.append(
                            f"{doc_name}: missing reference to {plat} archive {archive_name}"
                        )
    return errors


def run_linux_smoke_test(repo_root: Path, manifest: dict[str, Any]) -> list[str]:
    if sys.platform != "linux" or platform.machine().lower() not in ("x86_64", "amd64"):
        return []
    linux_info = manifest.get("files", {}).get("linux-x86_64")
    if not linux_info:
        return ["missing linux-x86_64 entry in latest.json"]

    archive_path = repo_root / "releases" / linux_info["path"]
    ver_label = f"{manifest['version']}-{manifest['label']}"
    top_dir = f"zlrh-{ver_label}-linux-x86_64"
    expected_version_str = f"zlrh {manifest['version']} ({manifest['label']})"

    errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix="zlrh-smoke-") as tmp:
        root = Path(tmp)
        extract_dir = root / "extract"
        fake_home = root / "home"
        install_dir = root / "bin"
        work_dir = root / "work"
        for d in (extract_dir, fake_home, install_dir, work_dir):
            d.mkdir(parents=True)

        errors.extend(_safe_extract_tar(archive_path, extract_dir))
        if errors:
            return errors
        pkg_dir = extract_dir / top_dir

        base_env = {
            "HOME": str(fake_home),
            "ZLRH_HOME": str(fake_home / ".zlrh"),
            "ZLRH_INSTALL_DIR": str(install_dir),
            "ZLRH_NO_UPDATE_CHECK": "1",
            "PATH": "/usr/local/bin:/usr/bin:/bin",
        }

        inst = subprocess.run(
            ["sh", str(pkg_dir / "install.sh")],
            env=base_env,
            capture_output=True,
            text=True,
            check=False,
        )
        if inst.returncode != 0:
            return [f"install.sh failed ({inst.returncode}): {inst.stderr.strip()}"]
        zlrh_bin = install_dir / "zlrh"
        if not zlrh_bin.is_file() or not os.access(zlrh_bin, os.X_OK):
            return ["install.sh did not install executable zlrh binary"]

        ver = subprocess.run([str(zlrh_bin), "--version"], env=base_env, capture_output=True, text=True, check=False)
        if ver.returncode != 0 or ver.stdout.strip() != expected_version_str:
            errors.append(
                f"zlrh --version mismatch: rc={ver.returncode}, stdout={ver.stdout.strip()!r}, expected={expected_version_str!r}"
            )

        # Must refuse to run before license terms are accepted.
        unaccepted = subprocess.run([str(zlrh_bin), "ps"], env=base_env, capture_output=True, text=True, check=False)
        if unaccepted.returncode == 0 or "用户协议" not in (unaccepted.stdout + unaccepted.stderr):
            errors.append(
                f"zlrh ps should refuse unaccepted terms: rc={unaccepted.returncode}, out={(unaccepted.stdout + unaccepted.stderr)!r}"
            )

        accepted_env = {**base_env, "ZLRH_ACCEPT_TERMS": "1"}
        for args in (
            ["doctor"],
            ["init"],
            ["plan"],
            ["arena", "check"],
            ["arena", "list"],
        ):
            proc = subprocess.run(
                [str(zlrh_bin), *args],
                cwd=work_dir,
                env=accepted_env,
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                errors.append(f"zlrh {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip()}")

        ps_proc = subprocess.run(
            [str(zlrh_bin), "ps", "--json"],
            cwd=work_dir,
            env=accepted_env,
            capture_output=True,
            text=True,
            check=False,
        )
        if ps_proc.returncode != 0:
            errors.append(f"zlrh ps --json failed ({ps_proc.returncode}): {ps_proc.stderr.strip()}")
        else:
            try:
                ps_data = json.loads(ps_proc.stdout)
                if not isinstance(ps_data, dict) or not {"zlrh", "external"} <= set(ps_data):
                    errors.append(f"zlrh ps --json unexpected shape: {ps_data!r}")
            except json.JSONDecodeError as exc:
                errors.append(f"zlrh ps --json invalid JSON: {exc}")

        if not (work_dir / "zlrh.toml").is_file():
            errors.append("zlrh init did not create zlrh.toml")

        revoke = subprocess.run(
            [str(zlrh_bin), "license", "--revoke"],
            env=base_env,
            capture_output=True,
            text=True,
            check=False,
        )
        if revoke.returncode != 0:
            errors.append(f"zlrh license --revoke failed ({revoke.returncode}): {revoke.stderr.strip()}")
        after_revoke = subprocess.run([str(zlrh_bin), "ps"], env=base_env, capture_output=True, text=True, check=False)
        if after_revoke.returncode == 0:
            errors.append("zlrh ps unexpectedly succeeded after license --revoke")

        uninst = subprocess.run(
            ["sh", str(pkg_dir / "uninstall.sh")],
            env=base_env,
            capture_output=True,
            text=True,
            check=False,
        )
        if uninst.returncode != 0:
            errors.append(f"uninstall.sh failed ({uninst.returncode}): {uninst.stderr.strip()}")
        if zlrh_bin.exists():
            errors.append("uninstall.sh did not remove installed zlrh binary")
    return errors


def verify_repo(repo_root: Path, skip_smoke: bool = False) -> list[str]:
    errors: list[str] = []
    errors.extend(verify_release_dirs(repo_root / "releases"))
    manifest, manifest_errors = verify_latest_manifest(repo_root)
    errors.extend(manifest_errors)
    errors.extend(verify_docs(repo_root, manifest))
    if not skip_smoke and manifest and not errors:
        errors.extend(run_linux_smoke_test(repo_root, manifest))
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify ZLRH-beta0.1 releases, docs, and Linux CLI.")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Path to the ZLRH-beta0.1 repository root",
    )
    parser.add_argument(
        "--skip-smoke",
        action="store_true",
        help="Skip extracting and running the Linux binary install/CLI smoke test",
    )
    args = parser.parse_args(argv)

    errors = verify_repo(args.repo_root.resolve(), skip_smoke=args.skip_smoke)
    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        print(f"\nVerification failed with {len(errors)} error(s).", file=sys.stderr)
        return 1

    scope = "integrity + docs" if args.skip_smoke else "integrity + docs + Linux E2E smoke"
    print(f"OK: {scope} checks passed.")
    print(
        "Note: cryptographic verification of releases/latest.json.sig against the "
        "embedded Ed25519 public key is performed by `zlrh update`."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
