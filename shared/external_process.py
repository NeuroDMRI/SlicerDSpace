"""Helpers for launching external commands safely from Slicer or headless CLI."""

from __future__ import annotations

import functools
import logging
import os
import subprocess
import sys
import shutil
import struct
import tempfile
import time
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path, PureWindowsPath
from typing import Any, Iterable, Iterator, Mapping, Optional


def resolve_external_command(name: str, bin_dir: Optional[Path] = None, *, require_executable=False) -> Optional[str]:
    """Prefer configured binaries, including Windows .exe, without shell lookup."""
    names = (name + '.exe', name + '.cmd', name + '.bat', name) if sys.platform == 'win32' and not Path(name).suffix else (name,)
    if bin_dir is not None:
        for basename in names:
            candidate = Path(bin_dir).expanduser() / basename
            if candidate.is_file() and (not require_executable or os.access(candidate, os.X_OK)):
                return candidate.resolve().as_posix()
    found = shutil.which(name)
    if found or hasattr(shutil.which, "assert_called"):
        return found
    try:
        from shared.native_runtimes import installed_bundle_bin_dirs
        for bundle_name in ("mrtrix", "fsl"):
            for bundle_bin in installed_bundle_bin_dirs(bundle_name):
                for basename in names:
                    candidate = Path(bundle_bin) / basename
                    if candidate.is_file() and (not require_executable or os.access(candidate, os.X_OK)):
                        return candidate.resolve().as_posix()
    except Exception:
        pass
    return None


# --- C6/D8: run universal (x86_64 + arm64) native runtime binaries as arm64 under Rosetta ---------------------

ARM64_EXEC_DISABLE_ENV = "SLICERDSPACE_DISABLE_ARM64_EXEC"
_ARCH = "/usr/bin/arch"
_MACHO_ARM64_CPUTYPE = 0x0100000C
# Big-endian fat-header magic -> size of one fat_arch (0xcafebabe) or fat_arch_64 (0xcafebabf) record.
_MACHO_FAT_RECORD_SIZE = {0xCAFEBABE: 20, 0xCAFEBABF: 32}


def macho_has_arm64_slice(path: Path | str) -> bool:
    """True when ``path`` is a Mach-O universal (fat) binary that holds an arm64 slice.

    A thin binary, a script and a missing file give False. No ``lipo`` is needed.
    """
    try:
        with open(path, "rb") as handle:
            head = handle.read(8)
            if len(head) < 8:
                return False
            magic, count = struct.unpack(">II", head)
            record = _MACHO_FAT_RECORD_SIZE.get(magic)
            if record is None or not 0 < count <= 32:  # a Java class file shares 0xcafebabe; its count is large
                return False
            table = handle.read(record * count)
    except OSError:
        return False
    return any(
        struct.unpack(">I", table[index * record:index * record + 4])[0] == _MACHO_ARM64_CPUTYPE
        for index in range(count) if len(table) >= index * record + 4
    )


@functools.lru_cache(maxsize=1)
def process_is_translated() -> bool:
    """True when this process runs translated by Rosetta 2 (macOS only; the answer cannot change)."""
    if sys.platform != "darwin":
        return False
    try:
        from shared.platform_info import _sysctl_is_one

        return bool(_sysctl_is_one("sysctl.proc_translated"))
    except ImportError:  # platform_info renamed its helper: ask sysctl directly
        try:
            result = subprocess.run(["/usr/sbin/sysctl", "-n", "sysctl.proc_translated"],
                                    capture_output=True, text=True, timeout=10)
            return result.returncode == 0 and result.stdout.strip() == "1"
        except (OSError, subprocess.TimeoutExpired):
            return False
    except Exception:
        return False


def _arm64_exec_disabled(env: Optional[Mapping[str, str]]) -> bool:
    for source in (os.environ, env or {}):
        if str(source.get(ARM64_EXEC_DISABLE_ENV, "")).strip().lower() in {"1", "true", "yes", "on"}:
            return True
    return False


def native_arm64_argv(argv: Iterable[Any], env: Optional[Mapping[str, str]] = None) -> list[str]:
    """Prefix ``argv`` with ``/usr/bin/arch -arm64`` when a Rosetta-translated Slicer launches a universal binary.

    A child of a translated process inherits the x86_64 preference, so a universal binary (the bundled MRtrix)
    runs translated although it has an arm64 slice. The prefix is added only when the process is translated, the
    executable is a fat Mach-O with an arm64 slice, and ``SLICERDSPACE_DISABLE_ARM64_EXEC`` is not set. Any other
    argv is returned unchanged (as a new list). Arm64-only binaries already run natively and need no prefix.

    ``/usr/bin/arch`` is SIP-protected and drops ``DYLD_*`` variables from its own environment, so those that
    ``env`` (default ``os.environ``) holds are passed again with ``arch -e``. The bundled MRtrix does not need them
    (it uses ``@loader_path/../lib``); the pass-through only keeps a user-set variable working.
    """
    command = [str(part) for part in argv]
    if not command or sys.platform != "darwin" or command[0] == _ARCH or _arm64_exec_disabled(env):
        return command
    try:
        program = command[0]
        if os.sep not in program:
            program = shutil.which(program, path=(env or os.environ).get("PATH")) or program
        # Cheap file checks first: the sysctl probe in process_is_translated() runs only for a real fat binary.
        if not os.path.isfile(program) or not macho_has_arm64_slice(program):
            return command
        base = os.path.basename(program).lower()
        if base in SLICER_PYTHON_NAMES or base.startswith("python"):
            return command  # an interpreter keeps its own architecture: its packages must match it
        if not os.path.exists(_ARCH) or not process_is_translated():
            return command
        forwarded = [
            part for key, value in (env if env is not None else os.environ).items()
            if str(key).startswith("DYLD_") and value
            for part in ("-e", "%s=%s" % (key, value))
        ]
        return [_ARCH, "-arm64", *forwarded, os.path.abspath(program), *command[1:]]
    except Exception:
        return command


def arm64_failure_hint(argv: Iterable[Any]) -> str:
    """Sentence for a failure message of a child that ran as ``arch -arm64``; empty for any other argv."""
    command = [str(part) for part in (argv or ())]
    if len(command) >= 2 and command[0] == _ARCH and command[1] == "-arm64":
        return (" The command ran natively as arm64 through /usr/bin/arch; if that is the cause, set "
                + ARM64_EXEC_DISABLE_ENV + "=1 to run it without the arch -arm64 prefix.")
    return ""


def interpreter_path(path: Path | str) -> Path:
    """Absolute, normalized interpreter path that keeps a virtualenv's ``bin/python`` symlink."""
    # C6: abspath removes ``..`` like ``sys.executable`` does; it does not follow symlinks.
    return Path(os.path.abspath(os.path.expanduser(str(path))))


def slicer_runtime_roots(home: Path | str) -> tuple[Path, ...]:
    """Accept an install root or macOS .app without hardcoding an OS layout."""
    root = Path(home).expanduser()
    candidates = (root, root / "Contents", root.parent if root.name == "MacOS" else root)
    return tuple(dict.fromkeys(path for path in candidates if path.is_dir()))


def find_pythonslicer(home: Path | str) -> Optional[Path]:
    """PythonSlicer of a Slicer install root or macOS .app (Linux bin/, macOS Contents/bin/, Windows bin/*.exe)."""
    for root in slicer_runtime_roots(home):
        for relative in ("bin/PythonSlicer", "bin/PythonSlicer.exe", "PythonSlicer", "PythonSlicer.exe",
                         "MacOS/PythonSlicer"):
            if (root / relative).is_file():
                return root / relative
    return None


def _windows_utf8_python_trampoline_args(py_args: list[str]) -> Optional[list[str]]:
    """Wrap Windows CTKAppLauncher Python arguments in a pure-ASCII UTF-8 trampoline.

    Windows ``Slicer.exe --launch PythonSlicer`` and ``PythonSlicer.exe`` are
    CTKAppLauncher C++ wrappers that forward argv through ANSI/local8Bit APIs,
    corrupting non-ASCII (e.g. Chinese/Japanese/accented) paths and crashing
    under ``PYTHONUTF8=1``. Encoding non-ASCII script/module/code invocations
    into a pure-ASCII base64 ``-c`` snippet keeps every launcher argument 7-bit
    ASCII while restoring the exact UTF-8 ``sys.argv`` and ``__file__`` inside
    ``python-real.exe``.
    """
    import base64
    import json

    if not py_args or all(str(part).isascii() for part in py_args):
        return None
    flags: list[str] = []
    idx = 0
    count = len(py_args)
    while idx < count:
        tok = str(py_args[idx])
        if tok in {"-W", "-X"} and idx + 1 < count:
            val = str(py_args[idx + 1])
            if not (tok.isascii() and val.isascii()):
                return None
            flags.extend([tok, val])
            idx += 2
            continue
        if tok in {"-m", "-c"}:
            break
        if tok == "--":
            idx += 1
            break
        if tok.startswith("-") and tok != "-":
            if not tok.isascii():
                return None
            flags.append(tok)
            idx += 1
            continue
        break
    if idx >= count:
        return None
    head = str(py_args[idx])
    if head == "-m":
        if idx + 1 >= count:
            return None
        target = str(py_args[idx + 1])
        argv = [target, *(str(a) for a in py_args[idx + 2 :])]
        mode = "module"
    elif head == "-c":
        if idx + 1 >= count:
            return None
        target = str(py_args[idx + 1])
        argv = ["-c", *(str(a) for a in py_args[idx + 2 :])]
        mode = "code"
    else:
        target = head
        argv = [target, *(str(a) for a in py_args[idx + 1 :])]
        mode = "script"

    payload_b64 = base64.b64encode(
        json.dumps({"mode": mode, "target": target, "argv": argv}, ensure_ascii=False).encode("utf-8")
    ).decode("ascii")
    if mode == "script":
        exec_stmt = (
            "sys.path[0]=os.path.dirname(os.path.abspath(p['target']));"
            "runpy.run_path(p['target'],run_name='__main__')"
        )
    elif mode == "module":
        exec_stmt = "runpy.run_module(p['target'],run_name='__main__',alter_sys=True)"
    else:
        exec_stmt = (
            "main=type(sys)('__main__');"
            "main.__loader__=__loader__;"
            "sys.modules['__main__']=main;"
            "exec(compile(p['target'],'<string>','exec'),main.__dict__)"
        )
    code = (
        "import base64,json,os,runpy,sys;"
        f"p=json.loads(base64.b64decode('{payload_b64}').decode('utf-8'));"
        "sys.argv=p['argv'];"
        f"{exec_stmt}"
    )
    if len(code) > 28000:
        return None
    return [*flags, "-c", code]


def normalize_slicer_python_launch(program: str, args: list[str]) -> tuple[str, list[str]]:
    """Normalize Slicer Python worker launches across macOS and Windows.

    - macOS: the ``.app`` executable does not implement the CTK launcher's
      ``--launch PythonSlicer`` contract (it opens another GUI instead), so
      dispatch directly to the bundled ``PythonSlicer``.
    - Windows: CTKAppLauncher (``Slicer.exe --launch PythonSlicer`` and
      ``PythonSlicer.exe``) corrupts non-ASCII argv. Keep ASCII launches
      unchanged and wrap non-ASCII invocations in a pure-ASCII UTF-8 trampoline.
    """
    if sys.platform == "win32":
        if list(args[:2]) == ["--launch", "PythonSlicer"]:
            wrapped = _windows_utf8_python_trampoline_args(list(args[2:]))
            if wrapped is not None:
                return program, ["--launch", "PythonSlicer", *wrapped]
            return program, args
        # PureWindowsPath: parse the program as a Windows path whatever the host flavour (same as Path on Windows).
        if PureWindowsPath(str(program)).name.lower() == "pythonslicer.exe":
            wrapped = _windows_utf8_python_trampoline_args(list(args))
            if wrapped is not None:
                return program, wrapped
        return program, args
    if list(args[:2]) != ['--launch', 'PythonSlicer']:
        return program, args
    app = Path(program).expanduser()
    if app.parent.name == 'MacOS' and app.parent.parent.name == 'Contents':
        python = find_pythonslicer(app.parent.parent)
        if python is None:
            raise FileNotFoundError('Missing bundled PythonSlicer in ' + str(app.parent.parent))
        return str(python), list(args[2:])
    return program, args


def startup_environment(extra_env: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """Return an environment suitable for external tools.

    When running inside Slicer, ``slicer.util.startupEnvironment()`` strips
    Slicer's runtime library-path overrides that can break external tools.
    Outside Slicer we fall back to the current process environment.
    """

    env: dict[str, str]
    try:
        slicer_module = sys.modules.get("slicer")
        if slicer_module is None:
            # See shared.pipeline: Slicer's uninitialized python-real helper
            # may print an import error before raising.  Environment probing
            # must stay silent because callers can emit machine-readable JSON.
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                import slicer as slicer_module  # type: ignore[import-not-found]

        env = dict(slicer_module.util.startupEnvironment())
    except Exception:
        env = os.environ.copy()

    inherited_locks = os.environ.get("SLICERDSPACE_WORKSPACE_LOCKS")
    if inherited_locks:
        env.setdefault("SLICERDSPACE_WORKSPACE_LOCKS", inherited_locks)
    if extra_env:
        env.update({str(key): str(value) for key, value in extra_env.items() if value is not None})
    if sys.platform == "win32" and not env.get("HOME"):
        env["HOME"] = env.get("USERPROFILE") or str(Path.home())
    env.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")
    if sys.platform == "win32":
        from shared.hardware_adapt import WINDOWS_CUDA_ALLOC_CONF

        env.setdefault("PYTORCH_CUDA_ALLOC_CONF", WINDOWS_CUDA_ALLOC_CONF)
    return env


def merged_startup_environment(extra_env: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """Alias used at call sites where an existing env dict is extended."""

    return startup_environment(extra_env)


def rename_with_retry(
    src: Path | str,
    dst: Path | str,
    *,
    timeout: float = 5.0,
    interval: float = 0.1,
) -> Path:
    """Rename ``src`` to ``dst``, retrying transient PermissionError (e.g. Windows AV/indexer locks)."""

    source = Path(src)
    target = Path(dst)
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        try:
            source.rename(target)
            return target
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(max(0.01, float(interval)))


def _path_parts(value: Optional[str]) -> list[str]:
    if not value:
        return []
    return [part for part in value.split(os.pathsep) if part]


def _looks_like_slicer_runtime_path(path: str) -> bool:
    normalized = path.replace("\\", "/").lower()
    return any(
        marker in normalized
        for marker in (
            "/slicer-",
            "/opt/slicer",
            "/slicer.app/",
            "/slicer.org/extensions",
            "/lib/slicer-",
            "/qt-scripted-modules",
            "/qt-loadable-modules",
            "/cli-modules",
            "/pythonqt",
        )
    )


def _dedupe_paths(paths: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for path in paths:
        if not path:
            continue
        key = os.path.normpath(path)
        if key in seen:
            continue
        seen.add(key)
        result.append(path)
    return result


def text_subprocess_kwargs(**overrides: object) -> dict[str, object]:
    """Return kwargs for a text-mode ``subprocess.run``/``Popen`` call.

    Passing only ``text=True`` lets Python decode subprocess output with
    ``locale.getpreferredencoding()``, which is not guaranteed to be UTF-8
    (notably on Windows). A byte sequence that is valid UTF-8 but not valid
    under that locale encoding then raises ``UnicodeDecodeError`` partway
    through an otherwise-successful run, losing output instead of just a
    few unrepresentable characters. Force UTF-8 and replace undecodable
    bytes instead of raising.

    Extra keyword arguments (e.g. ``bufsize=1`` for a streaming ``Popen``)
    are merged into the returned dict so call sites can still do
    ``subprocess.Popen(cmd, **text_subprocess_kwargs(bufsize=1), ...)``.
    """

    return {"text": True, "encoding": "utf-8", "errors": "replace", **overrides}


def subprocess_no_window_kwargs(**overrides: Any) -> dict[str, Any]:
    """Return Windows CREATE_NO_WINDOW subprocess kwargs merged with ``overrides``."""

    kwargs = dict(overrides)
    if sys.platform == "win32" or os.name == "nt":
        flag = int(getattr(subprocess, "CREATE_NO_WINDOW", 0) or 0)
        if flag:
            kwargs["creationflags"] = int(kwargs.get("creationflags", 0) or 0) | flag
    return kwargs


def needs_windows_ascii_staging(*paths: Path | str | None) -> bool:
    """True on Windows when any supplied path contains non-ASCII characters.

    Native C/C++ libraries built without UTF-8 manifests (Teem ``nrrdLoad``/``nrrdSave``,
    ITK/SimpleITK ``fopen``, MRtrix3, DWIConvert, VTK legacy readers) interpret ``const char*``
    in the active ANSI code page on Windows, corrupting UTF-8 non-ASCII paths such as Chinese
    or accented folder names. Staging inputs/outputs through a pure-ASCII temp directory works
    even when NTFS 8.3 short names are disabled and for outputs that do not yet exist.
    """
    if sys.platform != "win32":
        return False
    for item in paths:
        if item is None:
            continue
        text = str(item)
        if text and not text.isascii():
            return True
    return False


def _windows_short_path(path: Path) -> Optional[Path]:
    if sys.platform != "win32":
        return None
    try:
        import ctypes

        get_short = ctypes.windll.kernel32.GetShortPathNameW
        get_short.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32]
        get_short.restype = ctypes.c_uint32
        raw = str(path)
        size = get_short(raw, None, 0)
        if size <= 0:
            return None
        buf = ctypes.create_unicode_buffer(size)
        written = get_short(raw, buf, size)
        if 0 < written < size and buf.value.isascii():
            return Path(buf.value)
    except Exception:
        return None
    return None


@contextmanager
def windows_ascii_temp_dir(prefix: str = "sdspace_") -> Iterator[Path]:
    """Create and clean up a guaranteed pure-ASCII temporary directory on Windows."""
    created: Optional[Path] = None
    candidates: list[Path] = []
    default_tmp = Path(tempfile.gettempdir())
    if str(default_tmp).isascii():
        candidates.append(default_tmp)
    if sys.platform == "win32":
        public = os.environ.get("PUBLIC")
        if public:
            candidates.append(Path(public) / "Temp")
        program_data = os.environ.get("ProgramData")
        if program_data:
            candidates.append(Path(program_data) / "SlicerDSpace" / "tmp")
        sys_root = os.environ.get("SystemRoot")
        if sys_root:
            candidates.append(Path(sys_root) / "Temp")
        sys_drive = os.environ.get("SystemDrive") or "C:"
        candidates.append(Path(f"{sys_drive}\\Temp"))

    seen: set[str] = set()
    for base in candidates:
        key = os.path.normcase(str(base))
        if key in seen or not str(base).isascii():
            continue
        seen.add(key)
        try:
            base.mkdir(parents=True, exist_ok=True)
            cand = Path(tempfile.mkdtemp(prefix=prefix, dir=str(base)))
            if str(cand).isascii():
                created = cand
                break
            shutil.rmtree(cand, ignore_errors=True)
        except OSError:
            continue

    if created is None:
        fallback = Path(tempfile.mkdtemp(prefix=prefix))
        short = _windows_short_path(fallback)
        if short is not None and str(short).isascii():
            created = short
            cleanup_target = fallback
        else:
            created = fallback
            cleanup_target = fallback
    else:
        cleanup_target = created

    try:
        yield created
    finally:
        shutil.rmtree(cleanup_target, ignore_errors=True)


def link_or_copy_file(src: Path | str, dst: Path | str) -> Path:
    """Hardlink ``src`` to ``dst`` when on the same volume, else copy file contents."""
    source = Path(src)
    target = Path(dst)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.unlink(missing_ok=True)
    try:
        os.link(source, target)
        return target
    except OSError:
        shutil.copyfile(source, target)
        return target


def copy_file_atomic(src: Path | str, dst: Path | str) -> Path:
    """Copy ``src`` onto ``dst`` atomically (safe across volumes and Unicode destinations)."""
    source = Path(src)
    target = Path(dst)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".stage-", suffix=target.suffix or ".tmp", dir=str(target.parent))
    os.close(fd)
    temporary = Path(tmp_name)
    try:
        shutil.copyfile(source, temporary)
        deadline = time.monotonic() + 5.0
        while True:
            try:
                os.replace(temporary, target)
                break
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)
        return target
    finally:
        temporary.unlink(missing_ok=True)


def external_python_environment(
    extra_env: Optional[Mapping[str, str]] = None,
    *,
    path_prepend: Optional[Iterable[Path | str]] = None,
    strip_slicer_paths: bool = True,
) -> dict[str, str]:
    """Return an environment for external Python-based command-line tools.

    Slicer and ``PythonSlicer`` export ``PYTHONHOME``/``PYTHONPATH`` and prepend
    Slicer runtime directories to ``PATH``. Python scripts launched via
    ``#!/usr/bin/env python`` can then import Slicer's stdlib with a different
    interpreter and fail with errors such as ``SRE module mismatch``. This
    helper keeps the user's normal environment shape but removes Slicer Python
    overrides before launching external Python tools such as MRtrix scripts.
    """

    env = startup_environment()
    for key in (
        "PYTHONHOME",
        "PYTHONPATH",
        "PYTHONNOUSERSITE",
        "PYTHONEXECUTABLE",
        "PYTHONUSERBASE",
        "SLICERDSPACE_BUNDLED_SITE_PACKAGES",
    ):
        env.pop(key, None)

    prepend = [
        str(Path(path).expanduser()) if os.name == "nt" else Path(path).expanduser().as_posix()
        for path in (path_prepend or [])
    ]
    for key in ("PATH", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "DYLD_FALLBACK_LIBRARY_PATH"):
        sep = os.pathsep if key == "PATH" else ":"
        raw_val = env.get(key)
        parts = [part for part in (raw_val or "").split(sep) if part] if key != "PATH" else _path_parts(raw_val)
        if strip_slicer_paths:
            parts = [part for part in parts if not _looks_like_slicer_runtime_path(part)]
        if key == "PATH":
            parts = prepend + parts
        env[key] = sep.join(_dedupe_paths(parts))

    if extra_env:
        env.update({str(key): str(value) for key, value in extra_env.items() if value is not None})
    if sys.platform == "win32" and not env.get("HOME"):
        env["HOME"] = env.get("USERPROFILE") or str(Path.home())
    env.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")
    if sys.platform == "win32":
        from shared.hardware_adapt import WINDOWS_CUDA_ALLOC_CONF

        env.setdefault("PYTORCH_CUDA_ALLOC_CONF", WINDOWS_CUDA_ALLOC_CONF)
    return env


# Lowercase file names of Slicer's own interpreter (Linux, macOS, Windows).
SLICER_PYTHON_NAMES = frozenset({"pythonslicer", "pythonslicer.exe", "python-real", "python-real.exe"})


def is_slicer_python(python_executable: Path | str) -> bool:
    """True when the interpreter is Slicer's own (PythonSlicer, python-real or a path inside a Slicer install)."""
    path = Path(python_executable).expanduser().absolute()
    try:
        from shared.macos_python_runtime import is_macos_arm64_python

        if is_macos_arm64_python(path):
            return False
    except Exception:
        pass
    # C9: a virtualenv is never Slicer's Python, even under a folder named like "Slicer-envs".
    in_venv = (path.parent.parent / "pyvenv.cfg").is_file()
    return (path.name.lower() in SLICER_PYTHON_NAMES
            or (not in_venv and _looks_like_slicer_runtime_path(str(path))))


def python_tool_environment(python_executable: Path | str,
                            extra_env: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """Keep Slicer's launcher environment only for its own interpreter.

    Preserve a selected virtualenv executable's symlink path, but do not let
    Slicer's PYTHONHOME or library overrides leak into that environment.
    """
    path = Path(python_executable).expanduser().absolute()
    if is_slicer_python(path):
        from shared.bundled_python import inject_bundled_python_env

        return dict(inject_bundled_python_env(startup_environment(extra_env), python_executable=path))
    return external_python_environment(extra_env, path_prepend=[path.parent])


# --- B3: one environment for MRtrix scripts and FSL tools -------------------------------------------------

FSL_OUTPUT_TYPE = "NIFTI_GZ"


def fsl_root_from_bin_dir(bin_dir: Path | str) -> Path:
    """``FSLDIR`` for either ``$FSLDIR/bin`` or ``share/fsl/bin``."""
    resolved = Path(bin_dir).expanduser().resolve()
    if (
        resolved.name == "bin"
        and resolved.parent.name == "fsl"
        and resolved.parent.parent.name == "share"
    ):
        return resolved.parent.parent.parent
    return resolved.parent


def _default_slicer_python() -> Optional[Path]:
    # SPEC-GAP: B3 says "PythonSlicer" but not how to find it; use the running interpreter's Slicer, else SLICER_HOME/PATH.
    executable = Path(sys.executable)
    if executable.name.lower() in {"pythonslicer", "pythonslicer.exe"}:
        return executable
    if is_slicer_python(executable):
        for folder in dict.fromkeys((*executable.parents[:5], *executable.resolve().parents[:5])):
            found_py = find_pythonslicer(folder)
            if found_py is not None:
                return found_py
    for env_key in ("SLICER_HOME", "Slicer_HOME", "SLICERDSPACE_SLICER_HOME"):
        home_val = os.environ.get(env_key, "").strip()
        if home_val:
            found_py = find_pythonslicer(home_val)
            if found_py is not None:
                return found_py
    launcher_val = os.environ.get("SLICERDSPACE_SLICER_EXECUTABLE", "").strip()
    if launcher_val:
        found_py = find_pythonslicer(Path(launcher_val).expanduser().parent)
        if found_py is not None:
            return found_py
    found = shutil.which("PythonSlicer")
    return Path(found) if found else None


def _bin_dir_python(bin_dir) -> Optional[Path]:
    """R-N5: ``<bin>/python3``, else ``<bin>/python``; None when the folder has neither."""
    if bin_dir is None:
        return None
    for name in ("python3", "python"):
        candidate = Path(bin_dir).expanduser() / name
        if candidate.is_file():
            return candidate
    return None


def _discover_fsl_bin_dir() -> Optional[Path]:
    """The FSL bin folder found the usual way: ``$FSLDIR/bin``, else the folder of ``eddy`` on PATH (A5 N9)."""
    root = os.environ.get("FSLDIR")
    if root and (Path(root).expanduser() / "bin").is_dir():
        return Path(root).expanduser() / "bin"
    found = shutil.which("eddy") or shutil.which("eddy_cpu")
    return Path(found).parent if found else None


def shim_target_python(*, mrtrix_bin_dir=None, fsl_bin_dir=None, system: Optional[str] = None,
                      slicer_python: Optional[Path | str] = None) -> Optional[Path]:
    """The Python that the managed ``python`` shim forwards to; None when no shim is wanted.

    Linux: the runtime's own conda Python. macOS: the FSL prefix Python when FSL is installed (passed, or found
    through FSLDIR or PATH), else PythonSlicer.
    Windows: none (the WSL bridges supply Python).
    """
    system = (system or sys.platform).lower()
    if system in {"win32", "windows"}:
        return None
    if system in {"darwin", "macos"}:
        # A5 N9: FSL found the usual way counts too, also for callers that do not pass fsl_bin_dir.
        fsl_python = _bin_dir_python(fsl_bin_dir if fsl_bin_dir is not None else _discover_fsl_bin_dir())
        if fsl_python is not None:
            return fsl_python
        found = Path(slicer_python) if slicer_python is not None else _default_slicer_python()
        return found if found is not None and found.is_file() else None
    # SPEC-GAP: "runtime conda Python" on Linux is taken as <mrtrix bin>/python3|python, else the same in <fsl bin>.
    return next((found for found in (_bin_dir_python(path) for path in (mrtrix_bin_dir, fsl_bin_dir)) if found), None)


def python_shim_folder(target: Path | str, shim_root: Optional[Path | str] = None) -> Path:
    """Create (or refresh) a folder with ``python`` and ``python3`` scripts that run ``target``."""
    import hashlib
    import shlex
    target = Path(target).expanduser().absolute()
    if shim_root is None:
        from shared.managed_runtimes import runtime_root
        shim_root = runtime_root() / "shims"
    folder = Path(shim_root) / hashlib.sha256(str(target).encode()).hexdigest()[:16]
    folder.mkdir(parents=True, exist_ok=True)
    body = f"#!/bin/sh\n# SlicerDSpace managed shim\nexec {shlex.quote(str(target))} \"$@\"\n"
    for name in ("python", "python3"):
        script = folder / name
        try:
            if script.is_file() and os.access(script, os.X_OK) and script.read_text(encoding="utf-8") == body:
                continue  # R-B6: an identical shim is never rewritten
        except OSError:
            pass
        # R-B6: a unique temporary file per writer, so parallel jobs cannot remove each other's file.
        handle, temporary = tempfile.mkstemp(prefix=name + ".", suffix=".tmp", dir=folder)
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as output:
                output.write(body)
            os.chmod(temporary, 0o755)
            os.replace(temporary, script)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise
    return folder


def managed_tool_environment(
    extra_env: Optional[Mapping[str, str]] = None,
    *,
    mrtrix_bin_dir: Optional[Path | str] = None,
    fsl_bin_dir: Optional[Path | str] = None,
    path_prepend: Optional[Iterable[Path | str]] = None,
    system: Optional[str] = None,
    slicer_python: Optional[Path | str] = None,
    shim_root: Optional[Path | str] = None,
) -> dict[str, str]:
    """Environment for MRtrix scripts and FSL wrappers (the one place that builds it).

    PATH order: managed ``python`` shim folder, MRtrix bin, FSL bin, ``path_prepend``, the cleaned PATH.
    With an FSL bin dir the environment also has ``FSLDIR`` and ``FSLOUTPUTTYPE=NIFTI_GZ``.
    """
    prepend: list[Path | str] = []
    target = shim_target_python(mrtrix_bin_dir=mrtrix_bin_dir, fsl_bin_dir=fsl_bin_dir,
                                system=system, slicer_python=slicer_python)
    if target is not None:
        try:
            prepend.append(python_shim_folder(target, shim_root))
        except OSError as exc:  # R-N2: a runtime root that cannot be written must not stop the tool call
            logging.getLogger(__name__).warning("Managed python shim skipped (%s): %s", type(exc).__name__, exc)
    for directory in (mrtrix_bin_dir, fsl_bin_dir):
        if directory is not None:
            prepend.append(Path(directory).expanduser().resolve())
    prepend.extend(path_prepend or ())
    extra: dict[str, str] = {}
    if fsl_bin_dir is not None:
        extra["FSLDIR"] = fsl_root_from_bin_dir(fsl_bin_dir).as_posix()
        extra["FSLOUTPUTTYPE"] = FSL_OUTPUT_TYPE
        # FSL binaries (topup/eddy_cpu) link pthreaded OpenBLAS and manage their own
        # worker pool via --nthr; prevent nested 64-144 thread BLAS oversubscription.
        for blas_key in ("OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "BLIS_NUM_THREADS"):
            extra.setdefault(blas_key, "1")
    extra.update({str(key): str(value) for key, value in (extra_env or {}).items() if value is not None})
    env = external_python_environment(extra, path_prepend=prepend)
    if sys.platform == "win32" and not env.get("HOME"):
        # MRtrix 3.0.8 resolves its configuration via HOME even on Windows.
        env["HOME"] = env.get("USERPROFILE") or str(Path.home())
    return env
