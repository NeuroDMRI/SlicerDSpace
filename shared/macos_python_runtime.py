"""Standalone relocatable Apple Silicon (arm64) Python runtime for macOS workers.

3D Slicer on macOS currently ships as an x86_64 bundle (running under Rosetta 2
on Apple Silicon), and Slicer 5.12+ ships NumPy 2.4+, whereas official macOS
x86_64 PyTorch wheels stopped at 2.2.2 (compiled against the NumPy 1.x ABI).

On macOS Apple Silicon hosts, SlicerDSpace isolates heavy scientific and deep
learning worker subprocesses into a standalone, relocatable native ``arm64``
Python runtime (``python-darwin-arm64``) carrying modern native ``arm64``
PyTorch and NumPy 2.x wheels. Only Slicer-bound operations (``teem_dti.py`` in
``PythonSlicer``, Slicer CLI binaries such as ``BRAINSFit`` /
``ResampleScalarVectorDWIVolume`` / ``DWIConvert``, and ``Slicer`` MRML
hardening for WMA) call back into Slicer.

Windows, Linux, and Intel macOS are unaffected: every resolver in this module
returns ``None`` / ``False`` outside Apple Silicon macOS.
"""

from __future__ import annotations

import functools
import json
import os
from pathlib import Path
import platform
import shutil
import struct
import subprocess
import sys
from typing import Any, Mapping, Optional

RUNTIME_DIR_NAME = "python-darwin-arm64"
ARCHIVE_NAME = "python-runtime-darwin-arm64.tar.gz"
METADATA_FILE = "python-runtime.json"
RUNTIME_KIND = "macos-arm64-python"

DISABLE_ENV = "SLICERDSPACE_DISABLE_MACOS_ARM64_PYTHON"
OVERRIDE_ENV = "SLICERDSPACE_MACOS_ARM64_PYTHON"
ALLOW_AUTO_MPS_ENV = "SLICERDSPACE_ALLOW_AUTO_MPS"
DISABLE_AUTO_MPS_ENV = "SLICERDSPACE_DISABLE_AUTO_MPS"
MANIFEST_OVERRIDE_ENV = "SLICERDSPACE_PYTHON_RUNTIME_MANIFEST_OVERRIDE"

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})
_DEQUARANTINED_DIRS: set[Path] = set()
_MACHO_ARM64_CPUTYPE = 0x0100000C


def _env_truthy(name: str, env: Optional[Mapping[str, str]] = None) -> bool:
    source = env if env is not None else os.environ
    return str(source.get(name, "")).strip().lower() in _TRUTHY


def _normalize_arch(raw: Optional[str]) -> str:
    value = str(raw or "").strip().lower()
    return {
        "amd64": "x86_64",
        "x64": "x86_64",
        "x86_64": "x86_64",
        "arm64": "arm64",
        "aarch64": "arm64",
    }.get(value, value)


def is_macos_arm64_host(
    system: Optional[str] = None,
    machine: Optional[str] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """True only on Apple Silicon macOS when the arm64 Python runtime is not disabled."""
    if _env_truthy(DISABLE_ENV, env):
        return False
    sys_name = system or platform.system()
    if sys_name != "Darwin":
        return False
    if machine is not None:
        arch = _normalize_arch(machine)
    else:
        try:
            from shared.platform_info import host_machine

            arch = _normalize_arch(host_machine())
        except Exception:
            arch = _normalize_arch(platform.machine())
    return arch == "arm64"


def _read_metadata(root: Path) -> Optional[dict[str, Any]]:
    meta_path = root / METADATA_FILE
    if not meta_path.is_file():
        return None
    try:
        loaded = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(loaded, dict):
        return None
    return loaded


def _macho_supports_arm64(path: Path) -> bool:
    """Return True when ``path`` is a thin arm64 or fat Mach-O containing an arm64 slice."""
    try:
        with path.open("rb") as fh:
            head = fh.read(8)
            if len(head) < 8:
                return False
            magic_be = struct.unpack(">I", head[:4])[0]
            if magic_be == 0xCFFAEDFE:  # MH_CIGAM_64 (little-endian 64-bit Mach-O)
                return struct.unpack("<I", head[4:8])[0] == _MACHO_ARM64_CPUTYPE
            if magic_be == 0xFEEDFACF:  # MH_MAGIC_64 (big-endian 64-bit Mach-O)
                return struct.unpack(">I", head[4:8])[0] == _MACHO_ARM64_CPUTYPE
            if magic_be in (0xCAFEBABE, 0xCAFEBABF):  # FAT_MAGIC / FAT_MAGIC_64
                count = struct.unpack(">I", head[4:8])[0]
                if not 1 <= count <= 16:
                    return False
                stride = 20 if magic_be == 0xCAFEBABE else 32
                for _ in range(count):
                    entry = fh.read(stride)
                    if len(entry) < 4:
                        break
                    if struct.unpack(">I", entry[:4])[0] == _MACHO_ARM64_CPUTYPE:
                        return True
    except OSError:
        return False
    return False


def _clear_quarantine_once(root: Path) -> None:
    if sys.platform != "darwin" or os.environ.get("SLICERDSPACE_SKIP_DEQUARANTINE") == "1":
        return
    resolved = root.expanduser().resolve()
    if resolved in _DEQUARANTINED_DIRS:
        return
    _DEQUARANTINED_DIRS.add(resolved)
    xattr_bin = shutil.which("xattr")
    if not xattr_bin:
        return
    targets = [resolved, resolved / "bin" / "python3"]
    has_q = False
    for target in targets:
        if not target.exists():
            continue
        try:
            probe = subprocess.run(
                [xattr_bin, "-p", "com.apple.quarantine", str(target)],
                capture_output=True,
                timeout=5,
            )
            if probe.returncode == 0:
                has_q = True
                break
        except Exception:
            continue
    if not has_q:
        return
    try:
        subprocess.run(
            [xattr_bin, "-dr", "com.apple.quarantine", str(resolved)],
            capture_output=True,
            timeout=60,
        )
    except Exception:
        pass


def python_runtime_root_for_executable(python_executable: Path | str | None) -> Optional[Path]:
    """Return the ``python-darwin-arm64`` root directory if ``python_executable`` belongs to it."""
    if not python_executable:
        return None
    try:
        raw = Path(os.path.abspath(os.path.expanduser(str(python_executable))))
    except (OSError, ValueError, TypeError):
        return None
    candidates: list[Path] = []
    if raw.parent.name == "bin":
        candidates.append(raw.parent.parent)
    try:
        resolved = raw.resolve()
        if resolved.parent.name == "bin" and resolved.parent.parent not in candidates:
            candidates.append(resolved.parent.parent)
    except OSError:
        pass
    for root in candidates:
        meta = _read_metadata(root)
        if meta is not None and str(meta.get("kind") or "") == RUNTIME_KIND:
            return root
    return None


def is_macos_arm64_python(python_executable: Path | str | None) -> bool:
    """True when ``python_executable`` is SlicerDSpace's standalone macOS arm64 Python runtime."""
    return python_runtime_root_for_executable(python_executable) is not None


def auto_mps_allowed(
    python_executable: Path | str | None = None,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """Return True when ``auto`` device selection may use Apple Silicon MPS.

    Apple Silicon unified-memory hosts enable MPS automatically for ``auto``
    device selection (with ``PYTORCH_ENABLE_MPS_FALLBACK=1`` and OOM fallback
    to CPU). Set ``SLICERDSPACE_DISABLE_AUTO_MPS=1`` (or
    ``SLICERDSPACE_ALLOW_AUTO_MPS=0``) to keep ``auto`` on CPU while still
    allowing explicit ``--device mps``.
    """
    source = env if env is not None else os.environ
    if _env_truthy(DISABLE_AUTO_MPS_ENV, source):
        return False
    raw_allow = str(source.get(ALLOW_AUTO_MPS_ENV, "")).strip().lower()
    if raw_allow in _FALSY:
        return False
    return True


def default_user_python_runtime_dir() -> Path:
    """Writable per-user install directory for incremental updates when the extension dir is read-only."""
    from shared.managed_runtimes import runtime_root

    return runtime_root() / RUNTIME_DIR_NAME


def _extension_container_roots(module_root: Path | str | None = None) -> tuple[Path, ...]:
    base = Path(module_root) if module_root is not None else Path(__file__).resolve().parents[1]
    resolved = base.expanduser().resolve()
    roots: list[Path] = []
    if resolved.name == "qt-scripted-modules" and len(resolved.parents) >= 3:
        roots.append(resolved.parents[2])
    roots.append(resolved)
    deduped: list[Path] = []
    for item in roots:
        if item not in deduped:
            deduped.append(item)
    return tuple(deduped)


def candidate_python_runtime_dirs(module_root: Path | str | None = None) -> tuple[Path, ...]:
    """Candidate directories for ``python-darwin-arm64`` in discovery order.

    A valid per-user runtime installed via incremental update takes precedence
    when the extension directory itself was read-only; explicit
    ``SLICERDSPACE_BUNDLED_RUNTIMES_ROOT`` overrides bundled discovery.
    """
    candidates: list[Path] = []
    env_rt_root = os.environ.get("SLICERDSPACE_BUNDLED_RUNTIMES_ROOT", "").strip()
    if env_rt_root:
        candidates.append(Path(env_rt_root).expanduser().resolve() / RUNTIME_DIR_NAME)

    try:
        user_dir = default_user_python_runtime_dir().expanduser().resolve()
        candidates.append(user_dir)
    except Exception:
        pass

    if not env_rt_root:
        for ext_root in _extension_container_roots(module_root):
            candidates.append(ext_root / "bundled-runtimes" / RUNTIME_DIR_NAME)

    deduped: list[Path] = []
    for item in candidates:
        if item not in deduped:
            deduped.append(item)
    return tuple(deduped)


def is_valid_python_runtime_dir(
    root: Path | str,
    *,
    require_macho_arm64: Optional[bool] = None,
    check_min_macos: bool = True,
) -> bool:
    """Return True when ``root`` holds a verified ``python-darwin-arm64`` runtime."""
    path = Path(root).expanduser()
    if not path.is_dir():
        return False
    meta = _read_metadata(path)
    if meta is None:
        return False
    if str(meta.get("kind") or "") != RUNTIME_KIND:
        return False
    if _normalize_arch(str(meta.get("arch") or "")) != "arm64":
        return False
    if check_min_macos and not min_macos_satisfied(meta.get("min_macos")):
        return False
    py_exe = path / "bin" / "python3"
    if not py_exe.is_file():
        return False
    check_macho = (sys.platform == "darwin") if require_macho_arm64 is None else bool(require_macho_arm64)
    if check_macho:
        if not os.access(py_exe, os.X_OK):
            return False
        if not _macho_supports_arm64(py_exe):
            return False
    return True


def _macos_version_tuple() -> Optional[tuple[int, int]]:
    if platform.system() != "Darwin":
        return None
    ver = platform.mac_ver()[0]
    if not ver:
        return None
    try:
        parts = [int(x) for x in ver.split(".")[:2]]
        return (parts[0], parts[1] if len(parts) > 1 else 0)
    except ValueError:
        return None


def min_macos_satisfied(min_macos: Optional[str]) -> bool:
    """Return True when the running macOS satisfies ``min_macos`` (or outside macOS)."""
    text = str(min_macos or "").strip()
    if not text or platform.system() != "Darwin":
        return True
    current = _macos_version_tuple()
    if current is None:
        return True
    try:
        parts = [int(x) for x in text.split(".")[:2]]
        required = (parts[0], parts[1] if len(parts) > 1 else 0)
    except ValueError:
        return True
    return current >= required


def python_runtime_bundle_records(repo_root: Path | str | None = None) -> list[dict[str, Any]]:
    """Return ``python_runtime`` bundle descriptors from ``models/runtime_bundles.json``."""
    override = os.environ.get(MANIFEST_OVERRIDE_ENV, "").strip()
    if override:
        override_path = Path(override).expanduser()
        if override_path.is_file():
            try:
                loaded = json.loads(override_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and isinstance(loaded.get("python_runtime"), list):
                    return [dict(item) for item in loaded["python_runtime"] if isinstance(item, dict)]
                if isinstance(loaded, dict) and loaded.get("system"):
                    return [dict(loaded)]
            except Exception:
                pass
    root = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[1]
    bundles_path = root / "models" / "runtime_bundles.json"
    if not bundles_path.is_file():
        return []
    try:
        data = json.loads(bundles_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    raw = data.get("python_runtime") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return []
    return [dict(item) for item in raw if isinstance(item, dict)]


def expected_python_runtime_record(
    repo_root: Path | str | None = None,
    *,
    system: str = "Darwin",
    machine: str = "arm64",
) -> Optional[dict[str, Any]]:
    """Return the published ``python_runtime`` bundle record for ``(system, machine)``, if any."""
    arch = _normalize_arch(machine)
    for item in python_runtime_bundle_records(repo_root):
        if (
            str(item.get("system") or "") == system
            and _normalize_arch(str(item.get("machine") or "")) == arch
            and bool(item.get("published"))
        ):
            return item
    return None


def _installed_runtime_matches_record(root: Path, record: Mapping[str, Any]) -> bool:
    exp_sha = str(record.get("sha256") or "").strip().lower()
    exp_recipe = str(record.get("recipe_sha256") or "").strip().lower()
    stamp = root / ".slicerdspace_archive_sha256"
    if stamp.is_file():
        try:
            stamp_sha = stamp.read_text(encoding="utf-8").strip().lower()
            if exp_sha and stamp_sha == exp_sha:
                return True
            if exp_sha and stamp_sha != exp_sha:
                return False
        except OSError:
            pass
    meta = _read_metadata(root) or {}
    meta_archive_sha = str(meta.get("archive_sha256") or "").strip().lower()
    if exp_sha and meta_archive_sha:
        return meta_archive_sha == exp_sha
    meta_recipe = str(meta.get("recipe_sha256") or "").strip().lower()
    if exp_recipe and meta_recipe:
        return meta_recipe == exp_recipe
    return False


def resolve_macos_arm64_python(
    *,
    module_root: Path | str | None = None,
    system: Optional[str] = None,
    machine: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    require_macho_arm64: Optional[bool] = None,
) -> Optional[Path]:
    """Return the native arm64 ``python3`` path on Apple Silicon macOS, or ``None``.

    Always returns ``None`` on Windows, Linux, Intel macOS, or when
    ``SLICERDSPACE_DISABLE_MACOS_ARM64_PYTHON=1``.
    """
    if not is_macos_arm64_host(system, machine, env=env):
        return None
    source_env = env if env is not None else os.environ
    explicit = str(source_env.get(OVERRIDE_ENV, "")).strip()
    if explicit:
        candidate = Path(os.path.abspath(os.path.expanduser(explicit)))
        if candidate.is_file():
            return candidate
        return None

    valid_dirs: list[Path] = []
    for candidate_dir in candidate_python_runtime_dirs(module_root):
        if is_valid_python_runtime_dir(candidate_dir, require_macho_arm64=require_macho_arm64):
            valid_dirs.append(candidate_dir)

    if not valid_dirs:
        return None

    selected_dir = valid_dirs[0]
    if len(valid_dirs) > 1:
        expected = expected_python_runtime_record(module_root)
        if expected is not None:
            for cand in valid_dirs:
                if _installed_runtime_matches_record(cand, expected):
                    selected_dir = cand
                    break

    _clear_quarantine_once(selected_dir)
    return Path(os.path.abspath(str(selected_dir / "bin" / "python3")))


def current_slicer_context() -> dict[str, str]:
    """Capture Slicer home and launcher executable for child workers to call back into Slicer."""
    out: dict[str, str] = {}
    slicer_home = ""
    slicer_exe = ""
    slicer_mod = sys.modules.get("slicer")
    if slicer_mod is not None and hasattr(slicer_mod, "app"):
        try:
            home_val = getattr(slicer_mod.app, "slicerHome", "")
            home_val = home_val() if callable(home_val) else home_val
            if home_val:
                slicer_home = str(Path(str(home_val)).expanduser().resolve())
        except Exception:
            pass
        try:
            for attr in ("launcherExecutableFilePath", "applicationFilePath"):
                exe_val = getattr(slicer_mod.app, attr, "")
                exe_val = exe_val() if callable(exe_val) else exe_val
                if exe_val and Path(str(exe_val)).is_file():
                    slicer_exe = str(Path(str(exe_val)).expanduser().resolve())
                    break
        except Exception:
            pass
    if not slicer_home:
        for key in ("SLICER_HOME", "Slicer_HOME", "SLICERDSPACE_SLICER_HOME"):
            val = os.environ.get(key, "").strip()
            if val:
                slicer_home = str(Path(val).expanduser().resolve())
                break
    if not slicer_exe:
        val = os.environ.get("SLICERDSPACE_SLICER_EXECUTABLE", "").strip()
        if val:
            slicer_exe = str(Path(val).expanduser().resolve())
    if slicer_home:
        out["SLICER_HOME"] = slicer_home
        out["SLICERDSPACE_SLICER_HOME"] = slicer_home
    if slicer_exe:
        out["SLICERDSPACE_SLICER_EXECUTABLE"] = slicer_exe
    return out


def macos_arm64_worker_environment(
    extra_env: Optional[Mapping[str, str]] = None,
    *,
    python_executable: Path | str | None = None,
    slicer_home: Optional[Path | str] = None,
    slicer_executable: Optional[Path | str] = None,
) -> dict[str, str]:
    """Build a clean, Slicer-isolated environment for ``python-darwin-arm64`` workers.

    Strips Slicer's ``PYTHONHOME``/``PYTHONPATH``/``DYLD_LIBRARY_PATH``/
    ``ITK_AUTOLOAD_PATH``/``QT_PLUGIN_PATH``/``SLICERDSPACE_BUNDLED_SITE_PACKAGES``
    while forwarding ``SLICER_HOME`` and ``SLICERDSPACE_SLICER_EXECUTABLE`` so
    callbacks to ``PythonSlicer`` (``teem_dti.py``) and Slicer CLIs
    (``BRAINSFit``, ``ResampleScalarVectorDWIVolume``, ``DWIConvert``) succeed.
    """
    from shared.external_process import external_python_environment

    prepend: list[Path] = []
    if python_executable:
        prepend.append(Path(python_executable).expanduser().absolute().parent)

    inherited_slicer = current_slicer_context()
    if slicer_home:
        resolved_home = str(Path(slicer_home).expanduser().resolve())
        inherited_slicer["SLICER_HOME"] = resolved_home
        inherited_slicer["SLICERDSPACE_SLICER_HOME"] = resolved_home
    if slicer_executable:
        inherited_slicer["SLICERDSPACE_SLICER_EXECUTABLE"] = str(Path(slicer_executable).expanduser().resolve())

    merged_extra: dict[str, str] = {**inherited_slicer}
    if extra_env:
        merged_extra.update({str(k): str(v) for k, v in extra_env.items() if v is not None})

    env = external_python_environment(merged_extra, path_prepend=prepend)
    for key in ("ITK_AUTOLOAD_PATH", "QT_PLUGIN_PATH", "SLICERDSPACE_BUNDLED_SITE_PACKAGES"):
        env.pop(key, None)
    return env


def macos_arm64_setup_job_env_overrides(
    python_executable: Path | str | None = None,
    *,
    slicer_home: Optional[Path | str] = None,
    slicer_executable: Optional[Path | str] = None,
) -> dict[str, Optional[str]]:
    """Build a ``SetupJob`` env-override dict (``None`` removes a key) for ``python-darwin-arm64``."""
    clean = macos_arm64_worker_environment(
        python_executable=python_executable,
        slicer_home=slicer_home,
        slicer_executable=slicer_executable,
    )
    overrides: dict[str, Optional[str]] = {
        key: None
        for key in (
            "PYTHONHOME",
            "PYTHONPATH",
            "PYTHONEXECUTABLE",
            "DYLD_LIBRARY_PATH",
            "DYLD_FALLBACK_LIBRARY_PATH",
            "ITK_AUTOLOAD_PATH",
            "QT_PLUGIN_PATH",
            "SLICERDSPACE_BUNDLED_SITE_PACKAGES",
        )
    }
    for key in (
        "PATH",
        "PYTHONNOUSERSITE",
        "PYTHONUTF8",
        "PYTHONIOENCODING",
        "SLICER_HOME",
        "SLICERDSPACE_SLICER_HOME",
        "SLICERDSPACE_SLICER_EXECUTABLE",
    ):
        if key in clean:
            overrides[key] = clean[key]
    return overrides


def resolve_macos_arm64_worker_launch(
    program: str,
    args: list[str],
    *,
    module_root: Path | str | None = None,
    system: Optional[str] = None,
    machine: Optional[str] = None,
) -> tuple[str, list[str], bool]:
    """Swap ``Slicer --launch PythonSlicer ...`` to ``python-darwin-arm64/bin/python3`` on Apple Silicon macOS.

    Returns ``(program, args, used_macos_arm64)``. Outside Apple Silicon macOS
    or when ``python-darwin-arm64`` is not installed, returns the input command
    unchanged with ``used_macos_arm64=False``.
    """
    if list(args[:2]) != ["--launch", "PythonSlicer"]:
        return program, list(args), False
    arm64_py = resolve_macos_arm64_python(module_root=module_root, system=system, machine=machine)
    if arm64_py is None:
        return program, list(args), False
    return str(arm64_py), list(args[2:]), True
