"""Cross-platform incremental code-overlay updater (~2-3 MB) for SlicerDSpace."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import sys
import tarfile
import tempfile
import time
import urllib.request
from typing import Any, Callable

_PACKAGE_ROOT = Path(__file__).resolve().parents[1]
if str(_PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(_PACKAGE_ROOT))

from scripts.extension_runtime.runtime_resources import runtime_files
from shared.network_config import (
    PRESET_MIRRORS,
    expand_candidate_urls,
    find_local_pack_archive,
    load_network_settings,
    open_url,
)
# U1: the journal code lives in a standard-library-only module that SlicerDSpace.py loads before `shared`.
from shared.update_journal import (
    JOURNAL_DIRNAME,
    JOURNAL_FILENAME as _JOURNAL_FILENAME,
    acquire_update_lock,
    clear_stale_pyc as _clear_stale_pyc,
    current_process_identity as _current_process_identity,
    discard_journal as _discard_journal,
    journal_dir as _journal_dir,
    journal_owner_is_running as _journal_owner_is_running,
    recover_interrupted_update,
    release_update_lock,
    rollback_apply as _rollback_apply,
    win_fs_path as _win_fs_path,
    write_json_atomic as _write_json_atomic,
    write_update_journal as _write_update_journal,
)

REPO_ROOT = _PACKAGE_ROOT

EXTENSION_VERSION = "1.0.0"
RUNTIME_ABI_VERSION = 1
GITHUB_REPO = "NeuroDMRI/SlicerDSpace"
DEFAULT_UPDATE_MANIFEST_URL = (
    f"https://github.com/{GITHUB_REPO}/releases/latest/download/update_manifest.json"
)
UPDATE_MANIFEST_URL_ENV = "SLICERDSPACE_UPDATE_MANIFEST_URL"

_MAX_OVERLAY_FILES = 5000
_MAX_OVERLAY_UNPACKED_BYTES = 256 * 1024 * 1024

ProgressCallback = Callable[[int, int], None]
PhaseCallback = Callable[[str], None]

_REPLACE_RETRY_SECONDS = 5.0
_REPLACE_RETRY_INTERVAL = 0.1


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with _win_fs_path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def compute_code_tree_sha256(root: Path | None = None) -> tuple[str, list[str]]:
    """Return deterministic SHA-256 fingerprint and sorted runtime file list."""

    resolved = (root or REPO_ROOT).expanduser().resolve()
    files = runtime_files(resolved)
    digest = hashlib.sha256()
    for relative in files:
        file_hash = _sha256_file(_win_fs_path(resolved / relative))
        digest.update(f"{relative}\0{file_hash}\n".encode("utf-8"))
    return digest.hexdigest(), files


def _is_directory_writable(directory: Path) -> bool:
    if not directory.is_dir():
        return False
    probe = directory / f".slicerdspace_write_probe_{os.getpid()}"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        try:
            probe.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def current_installation_info(module_root: Path | None = None) -> dict[str, Any]:
    """Inspect local SlicerDSpace installation root, writability, ABI, and tree hash."""

    resolved = (module_root or REPO_ROOT).expanduser().resolve()
    is_git_checkout = (resolved / ".git").exists()
    code_sha256 = ""
    file_count = 0
    try:
        code_sha256, files = compute_code_tree_sha256(resolved)
        file_count = len(files)
    except Exception:
        code_sha256 = ""
        file_count = 0
    return {
        "module_root": str(resolved),
        "version": EXTENSION_VERSION,
        "runtime_abi_version": RUNTIME_ABI_VERSION,
        "code_sha256": code_sha256,
        "file_count": file_count,
        "is_git_checkout": is_git_checkout,
        "writable": _is_directory_writable(resolved),
    }


def _candidate_urls_with_fallback(url: str, *, mirror_prefix: str | None = None) -> list[str]:
    """Expand GitHub URLs with configured mirror first, then preset fallback mirrors."""

    primary = expand_candidate_urls(url, mirror_prefix=mirror_prefix, allow_mirror=True)
    candidates = list(primary)
    for _preset_id, prefix, _en, _zh in PRESET_MIRRORS:
        if not prefix:
            continue
        for extra in expand_candidate_urls(url, mirror_prefix=prefix, allow_mirror=True):
            if extra not in candidates:
                candidates.append(extra)
    return candidates


def _validate_manifest_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("Invalid update manifest: expected JSON object.")
    if int(payload.get("schema_version") or 0) != 1:
        raise ValueError(f"Unsupported update manifest schema_version: {payload.get('schema_version')!r}")
    code_sha = str(payload.get("code_sha256") or "").strip().lower()
    if len(code_sha) != 64:
        raise ValueError("Invalid update manifest: missing or malformed code_sha256.")
    try:
        runtime_abi = int(payload.get("runtime_abi_version"))
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid update manifest: missing runtime_abi_version.") from exc
    overlay = payload.get("overlay")
    if not isinstance(overlay, dict):
        raise ValueError("Invalid update manifest: missing overlay metadata.")
    filename = str(overlay.get("filename") or "").strip()
    url = str(overlay.get("url") or "").strip()
    overlay_sha = str(overlay.get("sha256") or "").strip().lower()
    try:
        size_bytes = int(overlay.get("size_bytes") or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid update manifest: invalid overlay size_bytes.") from exc
    if not filename or not url or len(overlay_sha) != 64 or size_bytes <= 0:
        raise ValueError("Invalid update manifest: incomplete overlay fields.")

    normalized = dict(payload)
    normalized["code_sha256"] = code_sha
    normalized["runtime_abi_version"] = runtime_abi
    normalized["version"] = str(payload.get("version") or EXTENSION_VERSION)
    normalized["release_tag"] = str(payload.get("release_tag") or f"v{normalized['version']}")
    normalized["git_commit"] = str(payload.get("git_commit") or "")
    normalized["git_short_commit"] = str(payload.get("git_short_commit") or normalized["git_commit"][:7])
    normalized["summary"] = str(payload.get("summary") or "")
    normalized["release_url"] = str(
        payload.get("release_url")
        or f"https://github.com/{GITHUB_REPO}/releases/tag/{normalized['release_tag']}"
    )
    normalized["overlay"] = {
        "filename": filename,
        "url": url,
        "sha256": overlay_sha,
        "size_bytes": size_bytes,
    }
    return normalized


def fetch_update_manifest(
    *,
    manifest_url: str | None = None,
    timeout: int = 12,
    offline_dir: Path | str | None = None,
    mirror_prefix: str | None = None,
    proxy_url: str | None = None,
    urlopen_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Fetch and validate remote update_manifest.json (supporting offline folder, mirror, proxy)."""

    settings = load_network_settings()
    resolved_offline = str(offline_dir if offline_dir is not None else settings.get("offline_assets_dir") or "").strip()
    if resolved_offline and manifest_url is None and urlopen_fn is None:
        local_manifest = Path(resolved_offline).expanduser() / "update_manifest.json"
        if local_manifest.is_file():
            payload = json.loads(local_manifest.read_text(encoding="utf-8"))
            return _validate_manifest_payload(payload)

    effective_url = (
        str(manifest_url or "").strip()
        or str(os.environ.get(UPDATE_MANIFEST_URL_ENV) or "").strip()
        or DEFAULT_UPDATE_MANIFEST_URL
    )
    candidates = _candidate_urls_with_fallback(effective_url, mirror_prefix=mirror_prefix)
    errors: list[str] = []
    for candidate in candidates:
        req = urllib.request.Request(
            candidate,
            headers={"User-Agent": f"SlicerDSpace-Updater/{EXTENSION_VERSION}"},
        )
        try:
            with open_url(req, timeout=timeout, proxy_url=proxy_url, urlopen_fn=urlopen_fn) as resp:
                raw = resp.read()
            payload = json.loads(raw.decode("utf-8"))
            validated = _validate_manifest_payload(payload)
            validated["manifest_url_used"] = candidate  # R98: the candidate that answered
            return validated
        except Exception as exc:
            errors.append(f"{candidate}: {exc}")
    raise RuntimeError("Failed to fetch update manifest: " + "; ".join(errors[-3:]))


def check_for_code_update(
    *,
    module_root: Path | None = None,
    manifest_url: str | None = None,
    manifest: dict[str, Any] | None = None,
    timeout: int = 12,
    offline_dir: Path | str | None = None,
    mirror_prefix: str | None = None,
    proxy_url: str | None = None,
    urlopen_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Compare local installation against remote manifest and classify update status."""

    local = current_installation_info(module_root)
    remote = (
        _validate_manifest_payload(manifest)
        if manifest is not None
        else fetch_update_manifest(
            manifest_url=manifest_url,
            timeout=timeout,
            offline_dir=offline_dir,
            mirror_prefix=mirror_prefix,
            proxy_url=proxy_url,
            urlopen_fn=urlopen_fn,
        )
    )
    if remote["runtime_abi_version"] > int(local["runtime_abi_version"]):
        status = "runtime_upgrade_required"
    elif local["code_sha256"] and local["code_sha256"] == remote["code_sha256"]:
        status = "up_to_date"
    else:
        status = "update_available"

    overlay = remote["overlay"]
    return {
        "status": status,
        "local": local,
        "remote": remote,
        "is_git_checkout": bool(local["is_git_checkout"]),
        "writable": bool(local["writable"]),
        "overlay_size_bytes": int(overlay["size_bytes"]),
        "release_url": remote["release_url"],
        "summary": remote.get("summary", ""),
    }


def check_for_updates(
    *,
    module_root: Path | None = None,
    manifest_url: str | None = None,
    manifest: dict[str, Any] | None = None,
    timeout: int = 12,
    offline_dir: Path | str | None = None,
    mirror_prefix: str | None = None,
    proxy_url: str | None = None,
    urlopen_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Check remote code overlay plus local companion models, sources, and runtimes."""

    resolved_root = (module_root or REPO_ROOT).expanduser().resolve()
    base = check_for_code_update(
        module_root=resolved_root,
        manifest_url=manifest_url,
        manifest=manifest,
        timeout=timeout,
        offline_dir=offline_dir,
        mirror_prefix=mirror_prefix,
        proxy_url=proxy_url,
        urlopen_fn=urlopen_fn,
    )
    if base["status"] == "runtime_upgrade_required":
        return {
            **base,
            "code_update_available": False,
            "component_updates": [],
            "component_size_bytes": 0,
            "total_size_bytes": int(base["overlay_size_bytes"]),
        }

    code_update_available = base["status"] == "update_available"
    comp_updates: list[dict[str, Any]] = []
    if not base["is_git_checkout"]:
        try:
            from shared.component_updater import scan_component_updates

            remote_components = base["remote"].get("components")
            comp_updates = scan_component_updates(
                resolved_root,
                remote_components if isinstance(remote_components, dict) else None,
            )
        except Exception:
            comp_updates = []

    comp_bytes = sum(max(0, int(item.get("size_bytes") or 0)) for item in comp_updates)
    overlay_bytes = int(base["overlay_size_bytes"]) if code_update_available else 0
    status = "update_available" if (code_update_available or bool(comp_updates)) else "up_to_date"
    return {
        **base,
        "status": status,
        "code_update_available": code_update_available,
        "component_updates": comp_updates,
        "component_size_bytes": comp_bytes,
        "total_size_bytes": overlay_bytes + comp_bytes,
    }


def check_local_component_updates(
    *,
    module_root: Path | None = None,
) -> dict[str, Any]:
    """Fast zero-network scan of installed companion components against local manifests."""

    resolved_root = (module_root or REPO_ROOT).expanduser().resolve()
    local = current_installation_info(resolved_root)
    comp_updates: list[dict[str, Any]] = []
    if not local["is_git_checkout"]:
        try:
            from shared.component_updater import scan_component_updates

            comp_updates = scan_component_updates(resolved_root, None)
        except Exception:
            comp_updates = []
    comp_bytes = sum(max(0, int(item.get("size_bytes") or 0)) for item in comp_updates)
    status = "update_available" if comp_updates else "up_to_date"
    return {
        "status": status,
        "local": local,
        "remote": {
            "schema_version": 1,
            "version": EXTENSION_VERSION,
            "release_tag": f"v{EXTENSION_VERSION}",
            "runtime_abi_version": RUNTIME_ABI_VERSION,
            "git_commit": "",
            "git_short_commit": "",
            "code_sha256": local["code_sha256"],
            "summary": "",
            "release_url": f"https://github.com/{GITHUB_REPO}/releases/tag/v{EXTENSION_VERSION}",
        },
        "is_git_checkout": bool(local["is_git_checkout"]),
        "writable": True,
        "code_update_available": False,
        "components_only": True,
        "component_updates": comp_updates,
        "component_size_bytes": comp_bytes,
        "overlay_size_bytes": 0,
        "total_size_bytes": comp_bytes,
        "release_url": f"https://github.com/{GITHUB_REPO}/releases/tag/v{EXTENSION_VERSION}",
        "summary": "",
    }


def _safe_overlay_member_path(name: str) -> PurePosixPath:
    raw = str(name or "").replace("\\", "/")
    if raw.startswith("/"):
        raise ValueError(f"Unsafe overlay member path: {name!r}")
    while raw.startswith("./"):
        raw = raw[2:]
    posix = PurePosixPath(raw)
    if (
        not raw
        or ".." in posix.parts
        or any(":" in part for part in posix.parts)
    ):
        raise ValueError(f"Unsafe overlay member path: {name!r}")
    return posix


def _download_verified_overlay(
    overlay: dict[str, Any],
    dest: Path,
    *,
    timeout: int = 60,
    offline_dir: Path | str | None = None,
    mirror_prefix: str | None = None,
    proxy_url: str | None = None,
    urlopen_fn: Callable[..., Any] | None = None,
    progress_callback: ProgressCallback | None = None,
    served: dict[str, str] | None = None,
) -> Path:
    filename = str(overlay["filename"])
    expected_sha = str(overlay["sha256"]).lower()
    expected_size = int(overlay["size_bytes"])

    settings = load_network_settings()
    resolved_offline = str(offline_dir if offline_dir is not None else settings.get("offline_assets_dir") or "").strip()
    if resolved_offline and urlopen_fn is None:
        local_pack = find_local_pack_archive(resolved_offline, filename, expected_sha256=expected_sha)
        if local_pack is not None and local_pack.is_file():
            shutil.copy2(local_pack, dest)
            if dest.stat().st_size == expected_size and _sha256_file(dest) == expected_sha:
                if progress_callback is not None:
                    progress_callback(expected_size, expected_size)
                return dest
            dest.unlink(missing_ok=True)

    candidates = _candidate_urls_with_fallback(str(overlay["url"]), mirror_prefix=mirror_prefix)
    errors: list[str] = []
    part_path = dest.with_name(dest.name + ".part")
    for candidate in candidates:
        part_path.unlink(missing_ok=True)
        req = urllib.request.Request(
            candidate,
            headers={"User-Agent": f"SlicerDSpace-Updater/{EXTENSION_VERSION}"},
        )
        try:
            downloaded = 0
            digest = hashlib.sha256()
            with open_url(req, timeout=timeout, proxy_url=proxy_url, urlopen_fn=urlopen_fn) as resp:
                with part_path.open("wb") as out_fh:
                    while True:
                        chunk = resp.read(256 * 1024)
                        if not chunk:
                            break
                        out_fh.write(chunk)
                        digest.update(chunk)
                        downloaded += len(chunk)
                        if downloaded > _MAX_OVERLAY_UNPACKED_BYTES:
                            raise ValueError("Overlay download exceeded maximum allowed size.")
                        if progress_callback is not None:
                            progress_callback(downloaded, expected_size)
            if downloaded != expected_size:
                raise ValueError(f"Overlay size mismatch: {downloaded} != {expected_size}")
            actual_sha = digest.hexdigest()
            if actual_sha != expected_sha:
                raise ValueError(f"Overlay SHA-256 mismatch: {actual_sha} != {expected_sha}")
            os.replace(part_path, dest)
            if served is not None:
                served["url"] = candidate  # R98: the candidate that answered
            return dest
        except Exception as exc:
            part_path.unlink(missing_ok=True)
            errors.append(f"{candidate}: {exc}")
    raise RuntimeError("Failed to download code overlay: " + "; ".join(errors[-3:]))


def _extract_overlay_safely(archive_path: Path, staging_dir: Path) -> dict[str, int]:
    """Extract overlay tar.gz into ``staging_dir`` with strict path/link/size validation."""

    file_modes: dict[str, int] = {}
    total_files = 0
    total_bytes = 0
    staging_abs = os.path.abspath(os.fspath(staging_dir))
    staging_root_path = Path(staging_abs)
    with tarfile.open(_win_fs_path(archive_path), "r:*") as tf:
        for member in tf:
            if member.issym() or member.islnk() or member.isdev() or member.ischr() or member.isblk() or member.isfifo():
                raise ValueError(f"Unsupported link or special member in code overlay: {member.name!r}")
            raw_name = member.name.rstrip("/")
            if not raw_name or raw_name == ".":
                continue
            posix = _safe_overlay_member_path(raw_name)
            rel_str = posix.as_posix()
            target = staging_dir / posix
            target_abs = os.path.abspath(os.fspath(target))
            if not Path(target_abs).is_relative_to(staging_root_path):
                raise ValueError(f"Overlay member escapes staging root: {member.name!r}")
            target_fs = _win_fs_path(target)
            if member.isdir():
                target_fs.mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                continue
            total_files += 1
            total_bytes += int(member.size)
            if total_files > _MAX_OVERLAY_FILES:
                raise ValueError(f"Overlay exceeds maximum file limit ({_MAX_OVERLAY_FILES}).")
            if total_bytes > _MAX_OVERLAY_UNPACKED_BYTES:
                raise ValueError("Overlay exceeds maximum unpacked byte limit.")
            target_fs.parent.mkdir(parents=True, exist_ok=True)
            src_fh = tf.extractfile(member)
            if src_fh is None:
                raise ValueError(f"Unable to read archive member: {member.name!r}")
            with src_fh, target_fs.open("wb") as dst_fh:
                shutil.copyfileobj(src_fh, dst_fh, length=1024 * 1024)
            is_exec = bool((member.mode or 0) & stat.S_IXUSR)
            file_modes[rel_str] = 0o755 if is_exec else 0o644
    return file_modes


def _replace_with_retry(src: Path, dst: Path) -> None:
    """os.replace that retries PermissionError for a few seconds (X5: Windows scanners lock new files)."""

    src_fs = _win_fs_path(src)
    dst_fs = _win_fs_path(dst)
    deadline = time.monotonic() + _REPLACE_RETRY_SECONDS
    while True:
        try:
            os.replace(src_fs, dst_fs)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(_REPLACE_RETRY_INTERVAL)


def download_and_apply_code_overlay(
    *,
    module_root: Path | None = None,
    manifest_url: str | None = None,
    manifest: dict[str, Any] | None = None,
    timeout: int = 60,
    offline_dir: Path | str | None = None,
    mirror_prefix: str | None = None,
    proxy_url: str | None = None,
    urlopen_fn: Callable[..., Any] | None = None,
    progress_callback: ProgressCallback | None = None,
    phase_callback: PhaseCallback | None = None,
    allow_git_checkout: bool = False,
    _apply_hook: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Download, verify, and atomically apply a code-overlay update with rollback."""

    resolved_root = (module_root or REPO_ROOT).expanduser().resolve()
    check = check_for_code_update(
        module_root=resolved_root,
        manifest_url=manifest_url,
        manifest=manifest,
        timeout=min(timeout, 30),
        offline_dir=offline_dir,
        mirror_prefix=mirror_prefix,
        proxy_url=proxy_url,
        urlopen_fn=urlopen_fn,
    )
    local = check["local"]
    remote = check["remote"]
    if check["status"] == "up_to_date":
        return {
            "status": "up_to_date",
            "version": remote["version"],
            "git_short_commit": remote["git_short_commit"],
            "code_sha256": remote["code_sha256"],
            "updated_files": 0,
            "removed_files": 0,
            "restart_required": False,
            "manifest_url_used": str(remote.get("manifest_url_used") or ""),
            "overlay_url_used": "",
        }
    if check["status"] == "runtime_upgrade_required":
        raise RuntimeError(
            "This update requires a newer Python/native runtime package "
            f"(remote ABI {remote['runtime_abi_version']} > local ABI {local['runtime_abi_version']}). "
            f"Please update from {remote['release_url']}."
        )
    if local["is_git_checkout"] and not allow_git_checkout:
        raise RuntimeError(
            "Refusing to overwrite a Git development checkout; run `git pull` instead."
        )
    if not local["writable"]:
        raise PermissionError(
            f"Extension directory is not writable: {resolved_root}"
        )

    # U2: one updater at a time. The OS frees the lock when its process dies, so a killed worker never blocks.
    lock_status, update_lock = acquire_update_lock(resolved_root)
    if lock_status == "busy":
        raise RuntimeError(
            "Another SlicerDSpace update is running for this installation; wait until it finishes, then check again."
        )
    if lock_status != "acquired":
        # R3-U2: without the lock a second worker could interleave its apply or recovery with this one.
        lock_error = f" ({update_lock})" if update_lock else ""
        locking_hint = (
            " File locking may not be supported on this folder."
            if update_lock in ("ENOLCK", "ENOTSUP", "EOPNOTSUPP", "ENOSYS") else ""
        )
        raise RuntimeError(
            f"Cannot take the SlicerDSpace update lock in {resolved_root}{lock_error}; no file was changed.{locking_hint} "
            "Check that the extension folder is writable, then check again."
        )
    try:
        # A leftover journal means an earlier apply was killed half way; restore the old files first.
        recovery = recover_interrupted_update(resolved_root, lock_held=True)
        if recovery is not None and recovery.get("status") != "rolled_back":
            # Going on would delete the journal and its backup, the only copy of the old files.
            raise RuntimeError(
                f"An earlier SlicerDSpace update is not finished ({recovery.get('status')}); "
                f"restart Slicer, or reinstall the SlicerDSpace package if this message stays."
            )
        tmp_root = Path(tempfile.mkdtemp(prefix="slicerdspace_code_update_"))
    except BaseException:
        release_update_lock(update_lock)
        raise
    journal_dir = _journal_dir(resolved_root)

    try:
        archive_path = tmp_root / remote["overlay"]["filename"]
        staging_dir = tmp_root / "staging"
        backup_dir = journal_dir / "backup"
        staging_dir.mkdir(parents=True, exist_ok=True)

        if phase_callback is not None:
            phase_callback("downloading")
        served_overlay: dict[str, str] = {}
        _download_verified_overlay(
            remote["overlay"],
            archive_path,
            timeout=timeout,
            offline_dir=offline_dir,
            mirror_prefix=mirror_prefix,
            proxy_url=proxy_url,
            urlopen_fn=urlopen_fn,
            progress_callback=progress_callback,
            served=served_overlay,
        )
        if phase_callback is not None:
            phase_callback("verifying")
        file_modes = _extract_overlay_safely(archive_path, staging_dir)
        if not (staging_dir / "SlicerDSpace.py").is_file():
            raise ValueError("Overlay archive does not contain SlicerDSpace.py at its root.")
        staged_sha, new_files_list = compute_code_tree_sha256(staging_dir)
        if staged_sha != remote["code_sha256"]:
            raise ValueError(
                f"Staged code tree SHA-256 mismatch: {staged_sha} != {remote['code_sha256']}"
            )

        try:
            old_files = set(runtime_files(resolved_root))
        except Exception:
            old_files = set()
        new_files = set(new_files_list)
        obsolete_files = sorted(old_files - new_files)

        # From here on files change in place: a kill must not stop the worker (H6/X5).
        if phase_callback is not None:
            phase_callback("applying")
        shutil.rmtree(_win_fs_path(journal_dir), ignore_errors=True)
        _win_fs_path(backup_dir).mkdir(parents=True, exist_ok=True)
        backed_up: list[str] = []
        backup_map: dict[str, str] = {}
        created: list[str] = []
        for idx, rel in enumerate(sorted(old_files | new_files)):
            existing_fs = _win_fs_path(resolved_root / rel)
            if existing_fs.is_file():
                # Store backups flat in the journal directory to stay well under Windows MAX_PATH (260).
                flat_name = f"{idx:05d}.bak"
                b_dst = _win_fs_path(backup_dir / flat_name)
                b_dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(existing_fs, b_dst)
                backed_up.append(rel)
                backup_map[rel] = flat_name
        created_planned = [rel for rel in sorted(new_files) if not _win_fs_path(resolved_root / rel).exists()]
        _write_update_journal(
            journal_dir,
            target_version=str(remote["version"]),
            backed_up=backed_up,
            created=created_planned,
            backup_map=backup_map,
        )

        try:
            # R3-N1: SlicerDSpace.py goes last, after the obsolete files are removed, so a kill before that point
            # leaves the old entry file, which matches the tree that its startup recovery restores.
            for rel in [*(rel for rel in sorted(new_files) if rel != "SlicerDSpace.py"), "SlicerDSpace.py"]:
                if rel == "SlicerDSpace.py":
                    for obsolete in obsolete_files:
                        target_fs = _win_fs_path(resolved_root / obsolete)
                        if target_fs.is_file():
                            target_fs.unlink()
                if _apply_hook is not None:
                    _apply_hook(rel)
                src = staging_dir / rel
                dst = resolved_root / rel
                dst_fs = _win_fs_path(dst)
                was_present = dst_fs.exists()
                dst_fs.parent.mkdir(parents=True, exist_ok=True)
                tmp_dst = dst.with_name(f".{dst.name}.upd.{os.getpid()}")
                tmp_dst_fs = _win_fs_path(tmp_dst)
                shutil.copy2(_win_fs_path(src), tmp_dst_fs)
                if os.name != "nt":
                    try:
                        tmp_dst_fs.chmod(file_modes.get(rel, 0o644))
                    except OSError:
                        pass
                _replace_with_retry(tmp_dst, dst)
                if not was_present:
                    created.append(rel)

            _clear_stale_pyc(resolved_root, old_files | new_files)

            applied_sha, _ = compute_code_tree_sha256(resolved_root)
            if applied_sha != remote["code_sha256"]:
                raise RuntimeError(
                    f"Applied code tree verification failed: {applied_sha} != {remote['code_sha256']}"
                )
        except Exception as apply_exc:
            rollback_created = list(dict.fromkeys([*created, *created_planned]))
            rollback_report = _rollback_apply(
                resolved_root, backup_dir, backed_up, rollback_created, backup_map=backup_map
            )
            _clear_stale_pyc(resolved_root, old_files | new_files)
            if rollback_report.get("ok"):
                _discard_journal(journal_dir)
                raise
            err_summary = "; ".join(rollback_report.get("errors") or ("unknown rollback error",))
            raise RuntimeError(
                f"Update apply failed ({apply_exc}) and rollback was incomplete "
                f"(journal preserved at {journal_dir}): {err_summary}"
            ) from apply_exc

        _discard_journal(journal_dir)
        return {
            "status": "applied",
            "version": remote["version"],
            "release_tag": remote["release_tag"],
            "git_short_commit": remote["git_short_commit"],
            "code_sha256": remote["code_sha256"],
            "updated_files": len(new_files),
            "removed_files": len(obsolete_files),
            "restart_required": True,
            "manifest_url_used": str(remote.get("manifest_url_used") or ""),
            "overlay_url_used": served_overlay.get("url", ""),
        }
    finally:
        shutil.rmtree(_win_fs_path(tmp_root), ignore_errors=True)
        release_update_lock(update_lock)


def download_and_apply_updates(
    *,
    module_root: Path | None = None,
    manifest_url: str | None = None,
    manifest: dict[str, Any] | None = None,
    components_only: bool = False,
    timeout: int = 180,
    offline_dir: Path | str | None = None,
    mirror_prefix: str | None = None,
    proxy_url: str | None = None,
    urlopen_fn: Callable[..., Any] | None = None,
    progress_callback: ProgressCallback | None = None,
    phase_callback: PhaseCallback | None = None,
    allow_git_checkout: bool = False,
) -> dict[str, Any]:
    """Unified apply for incremental code overlay and changed companion components."""

    resolved_root = (module_root or REPO_ROOT).expanduser().resolve()
    overlay_applied = False
    updated_files = 0
    removed_files = 0
    target_version = EXTENSION_VERSION
    target_tag = f"v{EXTENSION_VERSION}"
    short_commit = ""
    code_sha = ""
    remote_components: dict[str, Any] | None = None
    overlay_bytes = 0
    manifest_url_used = ""
    overlay_url_used = ""

    if not components_only:
        check = check_for_updates(
            module_root=resolved_root,
            manifest_url=manifest_url,
            manifest=manifest,
            timeout=min(timeout, 30),
            offline_dir=offline_dir,
            mirror_prefix=mirror_prefix,
            proxy_url=proxy_url,
            urlopen_fn=urlopen_fn,
        )
        remote = check["remote"]
        manifest_url_used = str(remote.get("manifest_url_used") or "")
        target_version = str(remote.get("version") or EXTENSION_VERSION)
        target_tag = str(remote.get("release_tag") or f"v{target_version}")
        short_commit = str(remote.get("git_short_commit") or "")
        code_sha = str(remote.get("code_sha256") or "")
        if isinstance(remote.get("components"), dict):
            remote_components = remote["components"]

        if check["status"] == "runtime_upgrade_required":
            local = check["local"]
            raise RuntimeError(
                "This update requires a newer Python/native runtime package "
                f"(remote ABI {remote['runtime_abi_version']} > local ABI {local['runtime_abi_version']}). "
                f"Please update from {remote['release_url']}."
            )

        if check.get("code_update_available"):
            overlay_bytes = int(check.get("overlay_size_bytes") or 0)
            est_comp_bytes = int(check.get("component_size_bytes") or 0)
            est_total = max(1, overlay_bytes + est_comp_bytes)

            def _overlay_prog(downloaded: int, _ov_total: int) -> None:
                if progress_callback is not None:
                    progress_callback(min(overlay_bytes, downloaded), est_total)

            ov_res = download_and_apply_code_overlay(
                module_root=resolved_root,
                manifest=remote,
                timeout=timeout,
                offline_dir=offline_dir,
                mirror_prefix=mirror_prefix,
                proxy_url=proxy_url,
                urlopen_fn=urlopen_fn,
                progress_callback=_overlay_prog,
                phase_callback=phase_callback,
                allow_git_checkout=allow_git_checkout,
            )
            if ov_res.get("status") == "applied":
                overlay_applied = True
                updated_files = int(ov_res.get("updated_files") or 0)
                removed_files = int(ov_res.get("removed_files") or 0)
                overlay_url_used = str(ov_res.get("overlay_url_used") or "")
                code_sha = str(ov_res.get("code_sha256") or code_sha)
    else:
        local_info = current_installation_info(resolved_root)
        code_sha = str(local_info.get("code_sha256") or "")

    comp_updated: list[str] = []
    if not ((resolved_root / ".git").exists() and not allow_git_checkout):
        try:
            from shared.component_updater import apply_component_updates, scan_component_updates
        except ImportError:
            apply_component_updates = None  # type: ignore[assignment]
            scan_component_updates = None  # type: ignore[assignment]

        if scan_component_updates is not None and apply_component_updates is not None:
            # Re-scan after any code overlay so freshly updated manifests in resolved_root take effect.
            pending = scan_component_updates(
                resolved_root,
                remote_components,
                allow_git_checkout=allow_git_checkout,
            )
            if pending:
                comp_total = sum(max(0, int(u.get("size_bytes") or 0)) for u in pending)
                grand_total = max(1, overlay_bytes + comp_total)
                comp_res = apply_component_updates(
                    resolved_root,
                    pending,
                    timeout=timeout,
                    offline_dir=offline_dir,
                    mirror_prefix=mirror_prefix,
                    proxy_url=proxy_url,
                    urlopen_fn=urlopen_fn,
                    progress_callback=progress_callback,
                    phase_callback=phase_callback,
                    base_completed_bytes=overlay_bytes,
                    grand_total_bytes=grand_total,
                )
                comp_updated = list(comp_res.get("updated_components") or ())

    if not overlay_applied and not comp_updated:
        return {
            "status": "up_to_date",
            "version": target_version,
            "release_tag": target_tag,
            "git_short_commit": short_commit,
            "code_sha256": code_sha,
            "updated_files": 0,
            "removed_files": 0,
            "updated_components": [],
            "updated_component_count": 0,
            "restart_required": False,
            "manifest_url_used": manifest_url_used,
            "overlay_url_used": overlay_url_used,
        }

    return {
        "status": "applied",
        "version": target_version,
        "release_tag": target_tag,
        "git_short_commit": short_commit,
        "code_sha256": code_sha,
        "updated_files": updated_files,
        "removed_files": removed_files,
        "updated_components": comp_updated,
        "updated_component_count": len(comp_updated),
        "restart_required": bool(overlay_applied),
        "manifest_url_used": manifest_url_used,
        "overlay_url_used": overlay_url_used,
    }


def main(argv: list[str] | None = None) -> int:
    """CLI worker entrypoint so Slicer UI runs update checks/applies out-of-process."""

    parser = argparse.ArgumentParser(description="SlicerDSpace incremental updater worker")
    sub = parser.add_subparsers(dest="command", required=True)

    check_p = sub.add_parser("check", help="Check whether code or companion component updates are available")
    check_p.add_argument("--module-root", required=True)
    check_p.add_argument("--result-file", required=True)
    check_p.add_argument("--manifest-url", default=None)
    check_p.add_argument("--timeout", type=int, default=12)

    local_p = sub.add_parser("check-local", help="Check installed companion components against local manifests")
    local_p.add_argument("--module-root", required=True)
    local_p.add_argument("--result-file", required=True)

    apply_p = sub.add_parser("apply", help="Download and apply incremental code and companion component updates")
    apply_p.add_argument("--module-root", required=True)
    apply_p.add_argument("--manifest-file", default=None)
    apply_p.add_argument("--components-only", action="store_true")
    apply_p.add_argument("--result-file", required=True)
    apply_p.add_argument("--timeout", type=int, default=180)

    args = parser.parse_args(argv)
    result_file = Path(args.result_file).expanduser()
    module_root = Path(args.module_root).expanduser()

    try:
        if args.command == "check":
            print("SLICERDSPACE_UPDATE_STAGE:checking", flush=True)
            res = check_for_updates(
                module_root=module_root,
                manifest_url=args.manifest_url,
                timeout=int(args.timeout),
            )
        elif args.command == "check-local":
            print("SLICERDSPACE_UPDATE_STAGE:checking", flush=True)
            res = check_local_component_updates(module_root=module_root)
        else:
            manifest_payload = None
            if args.manifest_file:
                manifest_payload = json.loads(
                    Path(args.manifest_file).expanduser().read_text(encoding="utf-8")
                )
            last_pct = [-1]
            last_beat = [0.0]

            def _on_progress(downloaded: int, total: int) -> None:
                if total <= 0:
                    return
                pct = max(0, min(100, int(downloaded * 100 / total)))
                now = time.monotonic()
                if pct != last_pct[0] or (now - last_beat[0]) >= 2.0:
                    last_pct[0] = pct
                    last_beat[0] = now
                    print(f"SLICERDSPACE_UPDATE_PROGRESS:{pct}", flush=True)

            def _on_phase(phase: str) -> None:
                print(f"SLICERDSPACE_UPDATE_STAGE:{phase}", flush=True)

            res = download_and_apply_updates(
                module_root=module_root,
                manifest=manifest_payload,
                components_only=bool(args.components_only),
                timeout=int(args.timeout),
                progress_callback=_on_progress,
                phase_callback=_on_phase,
            )
        _write_json_atomic(result_file, {"ok": True, "result": res})
        return 0
    except Exception as exc:
        try:
            _write_json_atomic(result_file, {"ok": False, "error": str(exc)})
        except Exception:
            pass
        print(f"SLICERDSPACE_UPDATE_ERROR:{exc}", flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
