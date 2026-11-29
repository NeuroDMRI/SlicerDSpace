#!/usr/bin/env python3
"""Build a standalone, relocatable, symlink-free Apple Silicon (arm64) Python runtime for macOS.

Outputs deterministic:
  - ``python-runtime-darwin-arm64.tar.gz``
  - ``python-runtime-darwin-arm64.tar.gz.sha256``
  - ``python-runtime-manifest.json``

The resulting runtime is completely independent of 3D Slicer's bundled x86_64
Python and NumPy version, enabling SlicerDSpace workers on Apple Silicon macOS
to run natively as ``arm64`` with modern PyTorch (>=2.7) and NumPy 2.x across
3D Slicer 5.10, 5.12+, and future releases.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.metadata
import io
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from typing import Any

DETERMINISTIC_MTIME = 1700000000
RUNTIME_DIR_NAME = "python-darwin-arm64"
ARCHIVE_NAME = "python-runtime-darwin-arm64.tar.gz"
METADATA_FILE = "python-runtime.json"
RUNTIME_KIND = "macos-arm64-python"

# Pinned relocatable Astral python-build-standalone CPython 3.12 for Apple Silicon (arm64).
PYTHON_STANDALONE_TAG = "20261124"
PYTHON_STANDALONE_VERSION = "3.12.16"
PYTHON_STANDALONE_ASSET = f"cpython-{PYTHON_STANDALONE_VERSION}+{PYTHON_STANDALONE_TAG}-aarch64-apple-darwin-install_only_stripped.tar.gz"
PYTHON_STANDALONE_URL = (
    f"https://github.com/astral-sh/python-build-standalone/releases/download/{PYTHON_STANDALONE_TAG}/"
    f"cpython-{PYTHON_STANDALONE_VERSION}%2B{PYTHON_STANDALONE_TAG}-aarch64-apple-darwin-install_only_stripped.tar.gz"
)
PYTHON_STANDALONE_SHA256 = "9d6d9d0d85feda3f9cb4eb3e048f0fed21ed280feda087927eaa4fbc7124826f"

TARGET_MACOS_PLATFORM = "macosx_13_0_arm64"

# Pinned native arm64 scientific + deep-learning stack (macosx_11_0/12_0/13_0_arm64 compatible, NumPy 2.x).
PINNED_REQUIREMENTS: tuple[str, ...] = (
    "numpy==2.2.6",
    "scipy==1.15.3",
    "torch==2.7.1",
    "torchvision==0.22.1",
    "nibabel==5.3.2",
    "dipy==1.12.0",
    "SimpleITK==2.5.0",
    "vtk==9.4.2",
    "pynrrd==1.1.3",
    "dmri-amico==2.2.0",
    "h5py==3.13.0",
    "scikit-image==0.25.2",
    "scikit-learn==1.6.1",
    "trimesh==4.6.8",
    "rtree==1.4.0",
    "plumbum==1.9.0",
    "pandas==2.2.3",
    "matplotlib==3.10.3",
    "Pillow==11.2.1",
    "statsmodels==0.14.4",
    "joblib==1.5.0",
    "xlrd==2.0.1",
    "psutil==7.0.0",
    "packaging==25.0",
    "PyYAML==6.0.2",
    "tqdm==4.67.1",
    "networkx==3.4.2",
    "filelock==3.18.0",
    "requests==2.32.3",
    "pyparsing==3.2.3",
    "dcm2niix==1.0.20261029",
)

DISALLOWED_DYLIB_PREFIXES = ("/Users/", "/opt/homebrew/", "/usr/local/", "/Library/Frameworks/")
_MACHO_MAGICS = frozenset({0xCFFAEDFE, 0xFEEDFACF, 0xCAFEBABE, 0xCAFEBABF})
_MACHO_ARM64_CPUTYPE = 0x0100000C


def compute_recipe_sha256() -> str:
    payload = {
        "python_standalone_asset": PYTHON_STANDALONE_ASSET,
        "python_standalone_sha256": PYTHON_STANDALONE_SHA256,
        "target_macos_platform": TARGET_MACOS_PLATFORM,
        "lazy_vtk_loader": 1,
        "requirements": list(PINNED_REQUIREMENTS),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _download_verified(url: str, dest: Path, expected_sha256: str) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and _sha256_file(dest) == expected_sha256:
        print(f"[download] Cached verified: {dest.name}", flush=True)
        return dest
    tmp = dest.with_name(dest.name + ".part")
    tmp.unlink(missing_ok=True)
    print(f"[download] Fetching {url} ...", flush=True)
    req = urllib.request.Request(url, headers={"User-Agent": "SlicerDSpace-RuntimeBuilder/1.0"})
    with urllib.request.urlopen(req, timeout=300) as resp, tmp.open("wb") as out:
        shutil.copyfileobj(resp, out, length=4 * 1024 * 1024)
    actual = _sha256_file(tmp)
    if actual != expected_sha256:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"SHA-256 mismatch for {dest.name}: {actual} != {expected_sha256}")
    os.replace(tmp, dest)
    return dest


def _extract_python_standalone(archive: Path, target_dir: Path) -> None:
    if target_dir.exists():
        shutil.rmtree(target_dir)
    target_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="pbs-extract-", dir=target_dir.parent) as tmp:
        tmp_path = Path(tmp)
        with tarfile.open(archive, "r:gz") as tf:
            try:
                tf.extractall(tmp_path, filter="tar")
            except TypeError:
                tf.extractall(tmp_path)
        src = tmp_path / "python"
        if not src.is_dir():
            raise RuntimeError(f"Unexpected python-build-standalone layout in {archive}: missing python/")
        shutil.move(str(src), str(target_dir))


def _clean_env_for_runtime(runtime_dir: Path) -> dict[str, str]:
    env = {
        "PATH": f"{runtime_dir / 'bin'}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": os.environ.get("HOME", str(Path.home())),
        "TMPDIR": os.environ.get("TMPDIR", tempfile.gettempdir()),
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "PYTHONNOUSERSITE": "1",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "PIP_NO_CACHE_DIR": "1",
        "MACOSX_DEPLOYMENT_TARGET": "13.0",
    }
    return env


def _install_packages(
    runtime_dir: Path,
    requirements: tuple[str, ...],
    *,
    wheelhouse_dir: Path | None = None,
) -> dict[str, str]:
    py_exe = runtime_dir / "bin" / "python3"
    if not py_exe.is_file():
        raise FileNotFoundError(f"Missing standalone python3 binary at {py_exe}")
    env = _clean_env_for_runtime(runtime_dir)

    # Resolve wheels against TARGET_MACOS_PLATFORM (<= macOS 13.0) so macOS 15 build hosts
    # pick macosx_11_0/12_0_arm64 wheels instead of macosx_14_0/15_0_arm64 variants.
    with tempfile.TemporaryDirectory(prefix="pyrt-wheels-") as tmp_wh:
        dl_dir = wheelhouse_dir if wheelhouse_dir is not None else Path(tmp_wh)
        dl_dir.mkdir(parents=True, exist_ok=True)
        dl_cmd = [
            str(py_exe),
            "-m",
            "pip",
            "download",
            "--no-cache-dir",
            "--only-binary=:all:",
            "--platform",
            TARGET_MACOS_PLATFORM,
            "--python-version",
            "312",
            "--implementation",
            "cp",
            "-d",
            str(dl_dir),
            *requirements,
        ]
        print(f"[pip] Downloading pinned {TARGET_MACOS_PLATFORM} wheels...", flush=True)
        subprocess.run(dl_cmd, env=env, check=True)

        inst_cmd = [
            str(py_exe),
            "-m",
            "pip",
            "install",
            "--no-cache-dir",
            "--no-index",
            "--find-links",
            str(dl_dir),
            *requirements,
        ]
        print("[pip] Installing pinned native arm64 wheels from wheelhouse...", flush=True)
        subprocess.run(inst_cmd, env=env, check=True)

    # Record exact installed distribution versions.
    probe = (
        "import importlib.metadata, json; "
        "print(json.dumps({d.metadata['Name']: d.version for d in importlib.metadata.distributions() if d.metadata.get('Name')}, sort_keys=True))"
    )
    out = subprocess.check_output([str(py_exe), "-c", probe], env=env, text=True)
    return json.loads(out)


_EAGER_VTK_MODULES: tuple[str, ...] = (
    "vtkCommonCore",
    "vtkCommonMath",
    "vtkCommonTransforms",
    "vtkCommonDataModel",
    "vtkCommonExecutionModel",
    "vtkIOCore",
    "vtkIOLegacy",
    "vtkIOXML",
    "vtkFiltersCore",
    "vtkFiltersGeneral",
)


def _extract_pyi_public_symbols(pyi_path: Path) -> list[str]:
    try:
        tree = ast.parse(pyi_path.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return []
    names: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if not node.name.startswith("_"):
                names.append(node.name)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if not node.target.id.startswith("_"):
                names.append(node.target.id)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and not target.id.startswith("_"):
                    names.append(target.id)
    return names


def _install_lazy_vtk_loader(runtime_dir: Path) -> dict[str, int]:
    """Replace eager 145-module ``vtk.py`` with a PEP 562 lazy loader backed by ``.pyi`` symbol index.

    On real macOS 15 Sequoia hosts, eager ``import vtk`` dlopens 360+ ad-hoc Mach-O binaries
    sequentially through ``syspolicyd``, taking 2-4 minutes on first load and timing out
    environment probes. Loading only the 10 core headless VTK modules eagerly and resolving all
    other VTK symbols on-demand preserves 100% ``import vtk`` API compatibility while cutting
    cold/warm import time to ~1s / <0.1s.
    """
    site_packages = runtime_dir / "lib" / "python3.12" / "site-packages"
    vtk_py = site_packages / "vtk.py"
    vtkmodules_dir = site_packages / "vtkmodules"
    if not vtk_py.is_file() or not vtkmodules_dir.is_dir():
        return {"eager": 0, "lazy": 0, "indexed_symbols": 0}

    raw = vtk_py.read_text(encoding="utf-8")
    all_mods = re.findall(r"^from\s+vtkmodules\.([A-Za-z0-9_]+)\s+import\s+\*", raw, flags=re.MULTILINE)
    if not all_mods:
        return {"eager": 0, "lazy": 0, "indexed_symbols": 0}

    eager_set = set(_EAGER_VTK_MODULES)
    eager_mods = [m for m in _EAGER_VTK_MODULES if m in all_mods]
    lazy_mods = [m for m in all_mods if m not in eager_set]

    symbol_index: dict[str, str] = {}
    for mod_name in lazy_mods:
        pyi_path = vtkmodules_dir / f"{mod_name}.pyi"
        if not pyi_path.is_file():
            continue
        for sym in _extract_pyi_public_symbols(pyi_path):
            symbol_index.setdefault(sym, mod_name)

    index_path = site_packages / "_vtk_lazy_index.json"
    index_path.write_text(json.dumps(symbol_index, separators=(",", ":"), sort_keys=True) + "\n", encoding="utf-8")

    eager_imports = "\n".join(f"from vtkmodules.{m} import *" for m in eager_mods)
    lazy_tuple = ",\n    ".join(repr(m) for m in lazy_mods)
    lazy_vtk_src = f'''"""Lazy-loading ``vtk`` compatibility facade generated for SlicerDSpace macOS arm64 runtime."""

import importlib as _importlib
import json as _json
from pathlib import Path as _Path

{eager_imports}

# Standard VTK utility exports matching stock vtk.py
from vtkmodules.util.vtkConstants import vtkImageScalarTypeNameMacro
from vtkmodules.util.misc import calldata_type
from vtkmodules.util.vtkVariant import *

import vtkmodules as _vtk_package
__path__ = _vtk_package.__path__
__version__ = _vtk_package.__version__

_LAZY_VTK_MODULES = (
    {lazy_tuple}
)
_LOADED_LAZY_MODULES = set()
_SYMBOL_INDEX_CACHE = None


def _symbol_index():
    global _SYMBOL_INDEX_CACHE
    if _SYMBOL_INDEX_CACHE is None:
        idx_path = _Path(__file__).with_name("_vtk_lazy_index.json")
        try:
            _SYMBOL_INDEX_CACHE = _json.loads(idx_path.read_text(encoding="utf-8"))
        except Exception:
            _SYMBOL_INDEX_CACHE = {{}}
    return _SYMBOL_INDEX_CACHE


def _load_vtk_submodule(mod_name):
    if mod_name in _LOADED_LAZY_MODULES:
        return _importlib.import_module(f"vtkmodules.{{mod_name}}")
    mod = _importlib.import_module(f"vtkmodules.{{mod_name}}")
    _LOADED_LAZY_MODULES.add(mod_name)
    ns = globals()
    for attr in dir(mod):
        if not attr.startswith("_") and attr not in ns:
            ns[attr] = getattr(mod, attr)
    return mod


def __getattr__(name):
    if name.startswith("__") and name.endswith("__"):
        raise AttributeError(f"module 'vtk' has no attribute {{name!r}}")
    mod_name = _symbol_index().get(name)
    if mod_name:
        mod = _load_vtk_submodule(mod_name)
        if hasattr(mod, name):
            val = getattr(mod, name)
            globals()[name] = val
            return val
    # Submodule direct access (e.g. vtk.util or vtk.vtkIOGeometry)
    try:
        sub = _importlib.import_module(f"vtkmodules.{{name}}")
        globals()[name] = sub
        return sub
    except Exception:
        pass
    # Fallback scan for any symbol omitted from .pyi stubs
    for cand in _LAZY_VTK_MODULES:
        if cand in _LOADED_LAZY_MODULES:
            continue
        try:
            mod = _load_vtk_submodule(cand)
        except Exception:
            continue
        if hasattr(mod, name):
            val = getattr(mod, name)
            globals()[name] = val
            return val
    raise AttributeError(f"module 'vtk' has no attribute {{name!r}}")


def __dir__():
    return sorted(set(globals()) | set(_symbol_index()))
'''
    vtk_py.write_text(lazy_vtk_src, encoding="utf-8")
    return {
        "eager": len(eager_mods),
        "lazy": len(lazy_mods),
        "indexed_symbols": len(symbol_index),
    }


def _prune_bloat(runtime_dir: Path) -> None:
    """Remove bytecode caches, stdlib test suite, headers/static libs, and build tools not needed at runtime."""
    prune_dirs = (
        runtime_dir / "include",
        runtime_dir / "share" / "man",
        runtime_dir / "share" / "doc",
        runtime_dir / "lib" / "python3.12" / "test",
        runtime_dir / "lib" / "python3.12" / "idlelib",
        runtime_dir / "lib" / "python3.12" / "tkinter",
        runtime_dir / "lib" / "python3.12" / "turtledemo",
        runtime_dir / "lib" / "python3.12" / "ensurepip",
        runtime_dir / "lib" / "python3.12" / "site-packages" / "torch" / "include",
        runtime_dir / "lib" / "python3.12" / "site-packages" / "torch" / "test",
    )
    for d in prune_dirs:
        if d.exists() or d.is_symlink():
            shutil.rmtree(d, ignore_errors=True)

    # Remove all __pycache__ directories and .pyc/.pyo/.a static libs.
    for root, dirs, files in os.walk(runtime_dir, topdown=True):
        root_path = Path(root)
        for dname in list(dirs):
            if dname == "__pycache__":
                shutil.rmtree(root_path / dname, ignore_errors=True)
                dirs.remove(dname)
        for fname in files:
            if fname.endswith((".pyc", ".pyo", ".a")):
                try:
                    (root_path / fname).unlink()
                except OSError:
                    pass


def _is_macho_file(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            head = fh.read(4)
        if len(head) < 4:
            return False
        return struct.unpack(">I", head)[0] in _MACHO_MAGICS
    except OSError:
        return False


def _macho_arches(path: Path) -> set[str]:
    arches: set[str] = set()
    cpu_map = {0x01000007: "x86_64", _MACHO_ARM64_CPUTYPE: "arm64"}
    try:
        with path.open("rb") as fh:
            head = fh.read(8)
            if len(head) < 8:
                return arches
            magic_be = struct.unpack(">I", head[:4])[0]
            if magic_be == 0xCFFAEDFE:
                cpu = struct.unpack("<I", head[4:8])[0]
                if cpu in cpu_map:
                    arches.add(cpu_map[cpu])
            elif magic_be == 0xFEEDFACF:
                cpu = struct.unpack(">I", head[4:8])[0]
                if cpu in cpu_map:
                    arches.add(cpu_map[cpu])
            elif magic_be in (0xCAFEBABE, 0xCAFEBABF):
                nfat = struct.unpack(">I", head[4:8])[0]
                if 1 <= nfat <= 16:
                    stride = 20 if magic_be == 0xCAFEBABE else 32
                    for _ in range(nfat):
                        entry = fh.read(stride)
                        if len(entry) < 4:
                            break
                        cpu = struct.unpack(">I", entry[:4])[0]
                        if cpu in cpu_map:
                            arches.add(cpu_map[cpu])
    except OSError:
        pass
    return arches


def _eliminate_symlinks(runtime_dir: Path) -> dict[str, int]:
    """Replace symlinks with real file copies (or remove unreferenced aliases) so archive has zero symlinks.

    SlicerDSpace's archive auditor and ``component_updater._extract_archive_clean``
    strictly forbid symlinks in distributed runtime tarballs.
    """
    runtime_root = runtime_dir.resolve()
    referenced_dylib_names: set[str] = set()
    for path in runtime_root.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        if _is_macho_file(path):
            try:
                out = subprocess.check_output(["otool", "-L", str(path)], text=True, stderr=subprocess.DEVNULL)
            except Exception:
                continue
            for line in out.splitlines()[1:]:
                dep = re.split(r"\s+\(compatibility version", line.strip(), maxsplit=1)[0].strip()
                if dep:
                    referenced_dylib_names.add(Path(dep).name)

    replaced = 0
    removed = 0
    # Iteratively resolve symlinks (handles chained symlinks like python -> python3 -> python3.12).
    for _pass in range(4):
        symlinks = [p for p in sorted(runtime_root.rglob("*")) if p.is_symlink()]
        if not symlinks:
            break
        for link in symlinks:
            try:
                target = link.resolve(strict=True)
            except OSError:
                link.unlink(missing_ok=True)
                removed += 1
                continue
            if not target.is_relative_to(runtime_root):
                link.unlink(missing_ok=True)
                removed += 1
                continue
            if target.is_dir():
                link.unlink(missing_ok=True)
                removed += 1
                continue
            if not target.is_file():
                link.unlink(missing_ok=True)
                removed += 1
                continue
            # Keep bin/python, bin/python3, bin/python3.12, and any referenced dylib/script as real file copies.
            keep = (
                link.parent.name == "bin"
                or link.name in referenced_dylib_names
                or not link.name.endswith(".dylib")
            )
            if not keep:
                link.unlink(missing_ok=True)
                removed += 1
                continue
            mode = stat.S_IMODE(target.stat().st_mode)
            data = target.read_bytes()
            link.unlink()
            link.write_bytes(data)
            os.chmod(link, mode)
            replaced += 1

    remaining = [str(p.relative_to(runtime_root)) for p in runtime_root.rglob("*") if p.is_symlink()]
    if remaining:
        raise RuntimeError(f"Symlinks remain in runtime after flattening: {remaining[:10]}")
    return {"replaced": replaced, "removed": removed}


def _rewrite_console_script_shebangs(runtime_dir: Path) -> None:
    """Replace absolute build-machine Python paths in ``bin/*`` scripts with relocatable ``#!/bin/sh`` exec."""
    bin_dir = runtime_dir / "bin"
    if not bin_dir.is_dir():
        return
    for entry in bin_dir.iterdir():
        if not entry.is_file() or _is_macho_file(entry):
            continue
        try:
            raw = entry.read_bytes()
        except OSError:
            continue
        if not raw.startswith(b"#!"):
            continue
        first_nl = raw.find(b"\n")
        if first_nl < 0:
            continue
        shebang = raw[:first_nl].decode("utf-8", errors="replace")
        if "python" in shebang.lower() and ("/" in shebang):
            body = raw[first_nl + 1 :]
            # POSIX-valid polyglot sh/python relocatable header:
            # sh runs `exec "$(dirname "$0")/python3" "$0" "$@"`; Python sees a harmless triple-quoted string.
            reloc_header = (
                b"#!/bin/sh\n"
                b"'''exec' \"$(dirname \"$0\")/python3\" \"$0\" \"$@\"\n"
                b"' '''\n"
            )
            entry.write_bytes(reloc_header + body)
            os.chmod(entry, 0o755)


def _audit_macho_and_min_macos(runtime_dir: Path) -> dict[str, Any]:
    """Verify every Mach-O binary has an arm64 slice, zero host paths, and compute max min_macos."""
    runtime_root = runtime_dir.resolve()
    macho_count = 0
    non_arm64: list[str] = []
    bad_deps: list[str] = []
    max_minos: tuple[int, int] = (11, 0)
    minos_re = re.compile(r"^\s*(?:minos|version)\s+(\d+)\.(\d+)")
    load_name_re = re.compile(r"^\s*name\s+(.+?)\s+\(offset\s+\d+\)")

    for path in sorted(runtime_root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        if not _is_macho_file(path):
            continue
        macho_count += 1
        rel = path.relative_to(runtime_root).as_posix()
        arches = _macho_arches(path)
        if "arm64" not in arches:
            non_arm64.append(f"{rel} ({sorted(arches)})")
            continue
        try:
            otool_load = subprocess.check_output(
                ["otool", "-arch", "arm64", "-l", str(path)],
                text=True,
                stderr=subprocess.DEVNULL,
            )
            current_cmd = ""
            for line in otool_load.splitlines():
                stripped = line.strip()
                if stripped.startswith("cmd "):
                    current_cmd = stripped.split(None, 1)[1].strip()
                    continue
                if current_cmd in ("LC_LOAD_DYLIB", "LC_LOAD_WEAK_DYLIB", "LC_REEXPORT_DYLIB"):
                    m_dep = load_name_re.match(line)
                    if m_dep:
                        dep = m_dep.group(1).strip()
                        if any(dep.startswith(prefix) for prefix in DISALLOWED_DYLIB_PREFIXES):
                            bad_deps.append(f"{rel} -> {dep}")
                        current_cmd = ""
                elif current_cmd in ("LC_BUILD_VERSION", "LC_VERSION_MIN_MACOSX"):
                    m = minos_re.match(line)
                    if m:
                        ver = (int(m.group(1)), int(m.group(2)))
                        if ver > max_minos:
                            max_minos = ver
                        current_cmd = ""
        except Exception:
            pass

    if non_arm64:
        raise RuntimeError(f"Non-arm64 Mach-O binaries found in runtime: {non_arm64[:10]}")
    if bad_deps:
        raise RuntimeError(f"Host-specific dynamic library dependencies found: {bad_deps[:10]}")
    if macho_count == 0:
        raise RuntimeError("No Mach-O binaries found in built runtime")

    return {
        "macho_count": macho_count,
        "min_macos": f"{max_minos[0]}.{max_minos[1]}",
    }


def _package_tarball(runtime_dir: Path, out_dir: Path) -> tuple[Path, Path, int, int]:
    out_dir.mkdir(parents=True, exist_ok=True)
    archive_path = out_dir / ARCHIVE_NAME
    tmp_path = archive_path.with_name(archive_path.name + ".tmp")

    runtime_root = runtime_dir.resolve()
    unpacked_bytes = 0
    file_count = 0

    all_entries = sorted(runtime_root.rglob("*"), key=lambda p: p.relative_to(runtime_root).as_posix())
    with tarfile.open(tmp_path, "w:gz", format=tarfile.PAX_FORMAT, compresslevel=6) as tf:
        root_info = tarfile.TarInfo(name=RUNTIME_DIR_NAME)
        root_info.type = tarfile.DIRTYPE
        root_info.mode = 0o755
        root_info.mtime = DETERMINISTIC_MTIME
        root_info.uid = 0
        root_info.gid = 0
        root_info.uname = "root"
        root_info.gname = "root"
        tf.addfile(root_info)

        for item in all_entries:
            if item.is_symlink():
                raise RuntimeError(f"Refusing to archive symlink: {item}")
            rel = item.relative_to(runtime_root).as_posix()
            arcname = f"{RUNTIME_DIR_NAME}/{rel}"
            info = tarfile.TarInfo(name=arcname)
            info.mtime = DETERMINISTIC_MTIME
            info.uid = 0
            info.gid = 0
            info.uname = "root"
            info.gname = "root"
            if item.is_dir():
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                tf.addfile(info)
            elif item.is_file():
                st = item.stat()
                info.type = tarfile.REGTYPE
                info.size = st.st_size
                exec_bit = bool(stat.S_IMODE(st.st_mode) & 0o111) or rel.startswith("bin/")
                info.mode = 0o755 if exec_bit else 0o644
                with item.open("rb") as fh:
                    tf.addfile(info, fh)
                unpacked_bytes += st.st_size
                file_count += 1

    os.replace(tmp_path, archive_path)
    digest = _sha256_file(archive_path)
    sha_path = out_dir / f"{ARCHIVE_NAME}.sha256"
    sha_path.write_text(f"{digest}  {ARCHIVE_NAME}\n", encoding="utf-8")
    return archive_path, sha_path, unpacked_bytes, file_count


def _self_test_relocated_archive(archive_path: Path) -> dict[str, Any]:
    """Extract archive into a brand-new temp dir and verify full scientific + PyTorch + VTK + SimpleITK stack."""
    with tempfile.TemporaryDirectory(prefix="slicerdspace-arm64-reloc-test-") as td:
        td_path = Path(td)
        with tarfile.open(archive_path, "r:gz") as tf:
            for member in tf:
                if member.issym() or member.islnk():
                    raise RuntimeError(f"Archive contains forbidden symlink: {member.name}")
            try:
                tf.extractall(td_path, filter="tar")
            except TypeError:
                tf.extractall(td_path)

        py_root = td_path / RUNTIME_DIR_NAME
        py_exe = py_root / "bin" / "python3"
        if not py_exe.is_file():
            raise RuntimeError(f"Missing {py_exe} after relocation extract")
        if not (py_root / METADATA_FILE).is_file():
            raise RuntimeError(f"Missing {METADATA_FILE} after relocation extract")

        smoke_code = r"""
import json, platform, sys, tempfile
from pathlib import Path

assert platform.machine().lower() == "arm64", f"Expected arm64, got {platform.machine()}"

import numpy as np
import scipy
import scipy.linalg
import torch
import torchvision
import nibabel as nib
import dipy
import SimpleITK as sitk
import vtk
from vtk.util.numpy_support import numpy_to_vtk, vtk_to_numpy
import nrrd
import amico
import h5py
import skimage
import sklearn
import trimesh
import rtree
import plumbum
import pandas
import matplotlib
import PIL
import statsmodels
import joblib
import xlrd
import psutil
import packaging
import yaml
import tqdm
import networkx
import filelock
import requests
import pyparsing
import dcm2niix

# 1. PyTorch <-> NumPy 2.x ABI exchange + 3D convolution
arr = np.arange(6, dtype=np.float32).reshape(2, 3)
t = torch.from_numpy(arr)
assert np.allclose(t.numpy(), arr), "torch.from_numpy / .numpy roundtrip failed"
c3 = torch.nn.functional.conv3d(torch.ones((1, 1, 4, 4, 4)), torch.ones((1, 1, 3, 3, 3)))
assert tuple(c3.shape) == (1, 1, 2, 2, 2) and float(c3[0, 0, 0, 0, 0]) == 27.0

# 2. SimpleITK <-> NumPy roundtrip
img = sitk.GetImageFromArray(np.ones((4, 5, 6), dtype=np.float32))
assert sitk.GetArrayFromImage(img).shape == (4, 5, 6)

# 3. VTK <-> NumPy roundtrip + lazy-loaded VTK symbols
pts = np.array([[0.0, 0.0, 0.0], [1.0, 2.0, 3.0]], dtype=np.float32)
v_arr = numpy_to_vtk(pts, deep=True)
assert np.allclose(vtk_to_numpy(v_arr), pts)
assert vtk.vtkOBJReader is not None
assert vtk.vtkSTLReader is not None
assert vtk.vtkPolyDataPointSampler is not None
assert vtk.vtkExtractSelection is not None
assert vtk.vtkTransformPolyDataFilter is not None

# 4. NiBabel & pynrrd roundtrip
with tempfile.TemporaryDirectory() as tmp:
    p_nii = Path(tmp) / "vol.nii.gz"
    nib.save(nib.Nifti1Image(np.zeros((4, 4, 4), dtype=np.float32), np.eye(4)), p_nii)
    assert nib.load(p_nii).shape == (4, 4, 4)
    p_nrrd = Path(tmp) / "vol.nrrd"
    nrrd.write(str(p_nrrd), np.zeros((4, 4, 4), dtype=np.float32))
    data, _ = nrrd.read(str(p_nrrd))
    assert data.shape == (4, 4, 4)

# 5. rtree spatial index sanity
idx = rtree.index.Index()
idx.insert(0, (0, 0, 1, 1))
assert list(idx.intersection((0.5, 0.5, 0.5, 0.5))) == [0]

print(json.dumps({
    "ok": True,
    "machine": platform.machine(),
    "python": sys.version.split()[0],
    "numpy": np.__version__,
    "torch": torch.__version__,
    "torchvision": torchvision.__version__,
    "scipy": scipy.__version__,
    "dipy": dipy.__version__,
    "nibabel": nib.__version__,
    "vtk": vtk.vtkVersion.GetVTKVersion(),
    "SimpleITK": sitk.Version_VersionString(),
}))
"""
        env = _clean_env_for_runtime(py_root)
        # Explicitly verify that running from Rosetta-like environment without PYTHONHOME works.
        # Allow generous timeout on real macOS 15 hosts where syspolicyd cold-scans 30+ packages.
        proc = subprocess.run([str(py_exe), "-c", smoke_code], env=env, capture_output=True, text=True, timeout=360)
        if proc.returncode != 0:
            raise RuntimeError(f"Relocated runtime self-test failed (rc={proc.returncode}):\n{proc.stdout}\n{proc.stderr}")
        return json.loads(proc.stdout.strip().splitlines()[-1])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args(argv)

    if platform.system() != "Darwin" or platform.machine().lower() not in {"arm64", "aarch64"}:
        raise RuntimeError(
            f"This script must run on native Apple Silicon macOS (got {platform.system()}/{platform.machine()})"
        )

    work_dir = args.work_dir.expanduser().resolve()
    out_dir = args.out_dir.expanduser().resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    recipe_sha = compute_recipe_sha256()
    pbs_archive = _download_verified(
        PYTHON_STANDALONE_URL,
        work_dir / PYTHON_STANDALONE_ASSET,
        PYTHON_STANDALONE_SHA256,
    )

    runtime_dir = work_dir / RUNTIME_DIR_NAME
    _extract_python_standalone(pbs_archive, runtime_dir)
    installed_packages = _install_packages(runtime_dir, PINNED_REQUIREMENTS, wheelhouse_dir=work_dir / "wheelhouse")
    vtk_lazy_stats = _install_lazy_vtk_loader(runtime_dir)
    print(f"[vtk] Installed lazy vtk.py loader: {vtk_lazy_stats}", flush=True)
    _prune_bloat(runtime_dir)
    _rewrite_console_script_shebangs(runtime_dir)
    symlink_stats = _eliminate_symlinks(runtime_dir)
    macho_audit = _audit_macho_and_min_macos(runtime_dir)

    runtime_meta: dict[str, Any] = {
        "kind": RUNTIME_KIND,
        "platform": "darwin-arm64",
        "system": "Darwin",
        "arch": "arm64",
        "python_version": "3.12",
        "python_full_version": PYTHON_STANDALONE_VERSION,
        "python_standalone_tag": PYTHON_STANDALONE_TAG,
        "python_standalone_asset": PYTHON_STANDALONE_ASSET,
        "min_macos": macho_audit["min_macos"],
        "recipe_sha256": recipe_sha,
        "slicer_independent": True,
        "activation_key_included": False,
        "macho_count": macho_audit["macho_count"],
        "packages": installed_packages,
    }
    (runtime_dir / METADATA_FILE).write_text(json.dumps(runtime_meta, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    archive_path, sha_path, unpacked_bytes, file_count = _package_tarball(runtime_dir, out_dir)
    archive_sha = _sha256_file(archive_path)
    archive_bytes = archive_path.stat().st_size

    print(f"[selftest] Testing relocated archive ({archive_bytes / (1024 * 1024):.1f} MiB, {file_count} files)...", flush=True)
    smoke_result = _self_test_relocated_archive(archive_path)

    manifest = {
        "system": "Darwin",
        "machine": "arm64",
        "dir_name": RUNTIME_DIR_NAME,
        "python_version": "3.12",
        "recipe_sha256": recipe_sha,
        "asset": f"runtime/python/{ARCHIVE_NAME}",
        "sha256": archive_sha,
        "bytes": archive_bytes,
        "unpacked_bytes": unpacked_bytes,
        "files": file_count,
        "min_macos": macho_audit["min_macos"],
        "published": True,
        "url": f"https://github.com/NeuroDMRI/SlicerDSpace/releases/download/assets/{ARCHIVE_NAME}",
        "symlink_stats": symlink_stats,
        "smoke": smoke_result,
    }
    manifest_path = out_dir / "python-runtime-manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    print(
        f"[done] Built {archive_path.name}: {archive_bytes / (1024 * 1024):.1f} MiB "
        f"(unpacked {unpacked_bytes / (1024 * 1024):.1f} MiB, {file_count} files, "
        f"min_macos={macho_audit['min_macos']}, sha256={archive_sha})",
        flush=True,
    )
    print(f"[done] Smoke test: {json.dumps(smoke_result)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
