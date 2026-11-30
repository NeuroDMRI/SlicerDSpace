"""Unit tests for the standalone macOS Apple Silicon (arm64) Python runtime (Plan A)."""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import struct
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _make_fake_arm64_macho() -> bytes:
    """Minimal 8-byte little-endian 64-bit Mach-O header with CPU_TYPE_ARM64 (0x0100000C)."""
    return struct.pack(">I", 0xCFFAEDFE) + struct.pack("<I", 0x0100000C) + b"\x00" * 16


def _create_fake_python_runtime(root: Path, *, recipe_sha: str = "a" * 64, archive_sha: str = "") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    py3 = bin_dir / "python3"
    py3.write_bytes(_make_fake_arm64_macho())
    try:
        py3.chmod(0o755)
    except OSError:
        pass
    meta = {
        "kind": "macos-arm64-python",
        "platform": "darwin-arm64",
        "system": "Darwin",
        "arch": "arm64",
        "python_version": "3.12",
        "min_macos": "13.0",
        "recipe_sha256": recipe_sha,
        "activation_key_included": False,
    }
    if archive_sha:
        meta["archive_sha256"] = archive_sha
    (root / "python-runtime.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return py3


def _build_python_runtime_tarball(dest: Path, *, recipe_sha: str = "b" * 64) -> tuple[Path, str, int]:
    meta = {
        "kind": "macos-arm64-python",
        "platform": "darwin-arm64",
        "system": "Darwin",
        "arch": "arm64",
        "python_version": "3.12",
        "min_macos": "13.0",
        "recipe_sha256": recipe_sha,
        "activation_key_included": False,
    }
    meta_bytes = (json.dumps(meta, indent=2) + "\n").encode("utf-8")
    py_bytes = _make_fake_arm64_macho()

    with tarfile.open(dest, "w:gz", format=tarfile.PAX_FORMAT) as tf:
        for d in ("python-darwin-arm64", "python-darwin-arm64/bin"):
            di = tarfile.TarInfo(name=d)
            di.type = tarfile.DIRTYPE
            di.mode = 0o755
            tf.addfile(di)
        for name, data, mode in (
            ("python-darwin-arm64/python-runtime.json", meta_bytes, 0o644),
            ("python-darwin-arm64/bin/python3", py_bytes, 0o755),
        ):
            fi = tarfile.TarInfo(name=name)
            fi.type = tarfile.REGTYPE
            fi.size = len(data)
            fi.mode = mode
            tf.addfile(fi, io.BytesIO(data))

    digest = hashlib.sha256(dest.read_bytes()).hexdigest()
    return dest, digest, dest.stat().st_size


class TestMacosArm64PythonRuntime(unittest.TestCase):
    def _restore_flush_denormal_after_test(self) -> None:
        """Undo torch.set_flush_denormal(True) that product code calls; it is thread-global and survives the test."""
        import torch

        def _restore() -> None:
            torch.set_flush_denormal(False)
            # Subnormal float32 values must survive arithmetic again (later tests rely on this).
            self.assertNotEqual(float((torch.tensor([1.0e-40], dtype=torch.float32) * 1.0)[0]), 0.0)

        self.addCleanup(_restore)

    def _forget_real_dd_pred_after_test(self) -> None:
        """Drop DDSurfer_Pred if this test is the one that first imported it.

        ``from . import DDSurfer_Pred`` prefers the package attribute over sys.modules, so a stale real module
        defeats later tests that inject a fake via ``patch.dict(sys.modules, ...)``.
        """
        was_loaded = "anatomy.parcellation.DDSurfer_Pred" in sys.modules

        def _forget() -> None:
            if was_loaded:
                return
            sys.modules.pop("anatomy.parcellation.DDSurfer_Pred", None)
            pkg = sys.modules.get("anatomy.parcellation")
            if pkg is not None and hasattr(pkg, "DDSurfer_Pred"):
                delattr(pkg, "DDSurfer_Pred")
            self.assertNotIn("anatomy.parcellation.DDSurfer_Pred", sys.modules)

        self.addCleanup(_forget)

    def test_host_guard_only_matches_darwin_arm64(self) -> None:
        from shared.macos_python_runtime import is_macos_arm64_host

        self.assertFalse(is_macos_arm64_host("Windows", "AMD64"))
        self.assertFalse(is_macos_arm64_host("Linux", "x86_64"))
        self.assertFalse(is_macos_arm64_host("Linux", "aarch64"))
        self.assertFalse(is_macos_arm64_host("Darwin", "x86_64"))
        self.assertTrue(is_macos_arm64_host("Darwin", "arm64"))
        self.assertTrue(is_macos_arm64_host("Darwin", "aarch64"))
        self.assertFalse(
            is_macos_arm64_host("Darwin", "arm64", env={"SLICERDSPACE_DISABLE_MACOS_ARM64_PYTHON": "1"})
        )

    def test_bundled_inside_slicer_app_is_not_treated_as_slicer_python(self) -> None:
        from shared.external_process import is_slicer_python
        from shared.macos_python_runtime import is_macos_arm64_python

        with tempfile.TemporaryDirectory() as td:
            # Realistic path nested inside a macOS Slicer.app extension folder.
            rt_dir = (
                Path(td)
                / "Slicer.app"
                / "Contents"
                / "Extensions-34045"
                / "SlicerDSpace"
                / "bundled-runtimes"
                / "python-darwin-arm64"
            )
            py3 = _create_fake_python_runtime(rt_dir)
            self.assertTrue(is_macos_arm64_python(py3))
            self.assertFalse(is_slicer_python(py3))

    def test_bundled_python_is_noop_for_arm64_runtime(self) -> None:
        from shared import bundled_python

        with tempfile.TemporaryDirectory() as td:
            rt_dir = Path(td) / "bundled-runtimes" / "python-darwin-arm64"
            py3 = _create_fake_python_runtime(rt_dir)
            env = {"SLICERDSPACE_BUNDLED_SITE_PACKAGES": "/old/x86_64/site-packages"}
            result_env = bundled_python.inject_bundled_python_env(env, python_executable=py3)
            self.assertNotIn("SLICERDSPACE_BUNDLED_SITE_PACKAGES", result_env)
            self.assertNotIn("PYTHONPATH", result_env)

            with patch.object(sys, "executable", str(py3)):
                self.assertEqual(bundled_python.activate_bundled_python(), ())
                self.assertIsNone(bundled_python.activation_problem())

    def test_auto_mps_policy_defaults_enabled_with_env_opt_out(self) -> None:
        from shared.environment import resolve_auto_torch_device
        from shared.macos_python_runtime import auto_mps_allowed

        with tempfile.TemporaryDirectory() as td:
            rt_dir = Path(td) / "python-darwin-arm64"
            py3 = _create_fake_python_runtime(rt_dir)

            # Apple Silicon arm64 runtime defaults auto -> mps (unified memory), with opt-out env flags.
            self.assertTrue(auto_mps_allowed(Path(td) / "other" / "python3", env={}))
            self.assertTrue(auto_mps_allowed(py3, env={}))
            self.assertFalse(auto_mps_allowed(py3, env={"SLICERDSPACE_DISABLE_AUTO_MPS": "1"}))
            self.assertFalse(auto_mps_allowed(py3, env={"SLICERDSPACE_ALLOW_AUTO_MPS": "0"}))

            with patch(
                "shared.environment._check_cuda_device",
                return_value=(False, {"device_count": 0, "mps_available": True}),
            ):
                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("SLICERDSPACE_ALLOW_AUTO_MPS", None)
                    os.environ.pop("SLICERDSPACE_DISABLE_AUTO_MPS", None)
                    self.assertEqual(resolve_auto_torch_device("auto", py3), "mps")
                    self.assertEqual(resolve_auto_torch_device("mps", py3), "mps")
                with patch.dict(os.environ, {"SLICERDSPACE_DISABLE_AUTO_MPS": "1"}, clear=False):
                    self.assertEqual(resolve_auto_torch_device("auto", py3), "cpu")
                    # Explicit mps is never blocked by auto opt-out.
                    self.assertEqual(resolve_auto_torch_device("mps", py3), "mps")

    def test_worker_launch_and_environment_isolation(self) -> None:
        from shared.macos_python_runtime import (
            macos_arm64_worker_environment,
            resolve_macos_arm64_worker_launch,
        )

        with tempfile.TemporaryDirectory() as td:
            ext_root = Path(td) / "SlicerDSpace"
            mod_root = ext_root / "lib" / "Slicer-5.12" / "qt-scripted-modules"
            mod_root.mkdir(parents=True)
            py3 = _create_fake_python_runtime(ext_root / "bundled-runtimes" / "python-darwin-arm64")

            fake_slicer_home = Path(td) / "Slicer.app" / "Contents"
            fake_slicer_home.mkdir(parents=True)
            fake_launcher = fake_slicer_home / "MacOS" / "Slicer"
            fake_launcher.parent.mkdir(parents=True)
            fake_launcher.write_text("#!/bin/sh\n", encoding="utf-8")

            # On Windows/Linux, command is untouched.
            p_win, a_win, used_win = resolve_macos_arm64_worker_launch(
                "Slicer.exe", ["--launch", "PythonSlicer", "cli.py"], module_root=mod_root, system="Windows", machine="AMD64"
            )
            self.assertFalse(used_win)
            self.assertEqual(p_win, "Slicer.exe")
            self.assertEqual(a_win, ["--launch", "PythonSlicer", "cli.py"])

            # On Darwin/arm64, swaps to bundled python-darwin-arm64.
            with patch("shared.macos_python_runtime.default_user_python_runtime_dir", return_value=Path(td) / "empty-user"):
                p_mac, a_mac, used_mac = resolve_macos_arm64_worker_launch(
                    str(fake_launcher),
                    ["--launch", "PythonSlicer", "shared/run_subject_pipeline_cli.py", "--execute"],
                    module_root=mod_root,
                    system="Darwin",
                    machine="arm64",
                )
            self.assertTrue(used_mac)
            self.assertEqual(Path(p_mac).resolve(), py3.resolve())
            self.assertEqual(a_mac, ["shared/run_subject_pipeline_cli.py", "--execute"])

            # Worker environment strips Slicer Python vars while forwarding SLICER_HOME.
            dirty_env = {
                "PYTHONHOME": "/Applications/Slicer.app/Contents/lib/Python",
                "PYTHONPATH": "/Applications/Slicer.app/Contents/lib/Slicer-5.12/qt-scripted-modules",
                "ITK_AUTOLOAD_PATH": "/Applications/Slicer.app/Contents/lib/Slicer-5.12/ITKFactories",
                "QT_PLUGIN_PATH": "/Applications/Slicer.app/Contents/lib/QtPlugins",
                "SLICERDSPACE_BUNDLED_SITE_PACKAGES": "/old/bundled-python/site-packages",
            }
            with patch.dict(os.environ, dirty_env, clear=False):
                clean = macos_arm64_worker_environment(
                    {"PYTHONUNBUFFERED": "1"},
                    python_executable=py3,
                    slicer_home=fake_slicer_home,
                    slicer_executable=fake_launcher,
                )
            for forbidden in ("PYTHONHOME", "PYTHONPATH", "ITK_AUTOLOAD_PATH", "QT_PLUGIN_PATH", "SLICERDSPACE_BUNDLED_SITE_PACKAGES"):
                self.assertNotIn(forbidden, clean)
            self.assertEqual(Path(clean["SLICER_HOME"]).resolve(), fake_slicer_home.resolve())
            self.assertEqual(Path(clean["SLICERDSPACE_SLICER_HOME"]).resolve(), fake_slicer_home.resolve())
            self.assertEqual(Path(clean["SLICERDSPACE_SLICER_EXECUTABLE"]).resolve(), fake_launcher.resolve())
            self.assertEqual(clean["PYTHONUNBUFFERED"], "1")

    def test_pipeline_cli_resolution_works_from_arm64_python_via_slicer_home(self) -> None:
        from shared import pipeline

        with tempfile.TemporaryDirectory() as td:
            rt_dir = Path(td) / "python-darwin-arm64"
            py3 = _create_fake_python_runtime(rt_dir)

            slicer_home = Path(td) / "Slicer.app" / "Contents"
            cli_dir = slicer_home / "lib" / "Slicer-5.12" / "cli-modules"
            cli_dir.mkdir(parents=True)
            brainsfit = cli_dir / "BRAINSFit"
            brainsfit.write_text("#!/bin/sh\n", encoding="utf-8")
            launcher = slicer_home / "MacOS" / "Slicer"
            launcher.parent.mkdir(parents=True)
            launcher.write_text("#!/bin/sh\n", encoding="utf-8")
            py_slicer = slicer_home / "bin" / "PythonSlicer"
            py_slicer.parent.mkdir(parents=True)
            py_slicer.write_text("#!/bin/sh\n", encoding="utf-8")

            pipeline._cli_search_dirs.cache_clear()
            try:
                with patch.object(pipeline, "slicer", None), \
                     patch.object(pipeline, "SLICER_IMPORT_ERROR", ImportError("no slicer")), \
                     patch.object(sys, "executable", str(py3)), \
                     patch.dict(
                         os.environ,
                         {
                             "SLICER_HOME": str(slicer_home),
                             "SLICERDSPACE_SLICER_EXECUTABLE": str(launcher),
                         },
                         clear=False,
                     ):
                    self.assertEqual(Path(pipeline.resolve_cli_executable("BRAINSFit")).resolve(), brainsfit.resolve())
                    self.assertEqual(Path(pipeline.resolve_launcher_executable()).resolve(), launcher.resolve())
                    self.assertEqual(Path(pipeline.resolve_pythonslicer_executable()).resolve(), py_slicer.resolve())
            finally:
                pipeline._cli_search_dirs.cache_clear()

    def test_environment_doctor_keeps_slicer_util_on_pythonslicer_while_routing_ml_to_arm64(self) -> None:
        from shared.environment import EnvironmentDoctorConfig, build_dependency_specs

        with tempfile.TemporaryDirectory() as td:
            ext_root = Path(td) / "SlicerDSpace"
            mod_root = ext_root / "lib" / "Slicer-5.12" / "qt-scripted-modules"
            mod_root.mkdir(parents=True)
            py3 = _create_fake_python_runtime(ext_root / "bundled-runtimes" / "python-darwin-arm64")

            slicer_home = Path(td) / "Slicer.app" / "Contents"
            py_slicer = slicer_home / "bin" / "PythonSlicer"
            py_slicer.parent.mkdir(parents=True)
            py_slicer.write_text("#!/bin/sh\n", encoding="utf-8")
            launcher = slicer_home / "MacOS" / "Slicer"
            launcher.parent.mkdir(parents=True)
            launcher.write_text("#!/bin/sh\n", encoding="utf-8")

            cfg = EnvironmentDoctorConfig(
                repo_root=mod_root,
                targets=("microstructure", "segmentation", "parcellation", "surface", "tractcloud"),
                slicer_executable=launcher,
                platform_name="Darwin",
            )
            with patch("shared.macos_python_runtime.is_macos_arm64_host", return_value=True), \
                 patch("shared.macos_python_runtime.default_user_python_runtime_dir", return_value=Path(td) / "empty-user"), \
                 patch("shared.pipeline.resolve_pythonslicer_executable", side_effect=RuntimeError("use configured slicer")):
                specs = {s.key: s for s in build_dependency_specs(cfg)}

            self.assertEqual(specs["python:torch"].python_executable.resolve(), py3.resolve())
            self.assertEqual(specs["python:numpy"].python_executable.resolve(), py3.resolve())
            self.assertEqual(specs["python:tractcloud:torch"].python_executable.resolve(), py3.resolve())
            # slicer.util stays on PythonSlicer, NOT python-darwin-arm64!
            self.assertEqual(specs["python:slicer.util"].python_executable.resolve(), py_slicer.resolve())

    def test_incremental_component_updater_scan_and_apply_darwin_arm64_only(self) -> None:
        from shared.component_updater import apply_component_updates, scan_component_updates

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ext_root = td_path / "SlicerDSpace"
            mod_root = ext_root / "lib" / "Slicer-5.12" / "qt-scripted-modules"
            mod_root.mkdir(parents=True)
            (ext_root / "bundled-runtimes").mkdir(parents=True)

            offline_dir = td_path / "offline"
            offline_dir.mkdir(parents=True)
            arc_path, arc_sha, arc_size = _build_python_runtime_tarball(
                offline_dir / "python-runtime-darwin-arm64.tar.gz", recipe_sha="c" * 64
            )
            manifest_override = td_path / "override_runtime_bundles.json"
            manifest_override.write_text(
                json.dumps(
                    {
                        "python_runtime": [
                            {
                                "system": "Darwin",
                                "machine": "arm64",
                                "dir_name": "python-darwin-arm64",
                                "python_version": "3.12",
                                "recipe_sha256": "c" * 64,
                                "sha256": arc_sha,
                                "bytes": arc_size,
                                "min_macos": "13.0",
                                "published": True,
                                "url": "https://example.invalid/assets/python-runtime-darwin-arm64.tar.gz",
                            }
                        ]
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

            comp_manifest = {
                "version": 1,
                "model_packs": {},
                "wma_packs": {},
                "algorithm_sources": {},
                "runtimes": {
                    "surface": [],
                    "ukf_standalone": [],
                    "native": [],
                    "python_runtime": json.loads(manifest_override.read_text(encoding="utf-8"))["python_runtime"],
                },
            }

            user_rt_root = td_path / "user-rt"
            with patch.dict(
                os.environ,
                {
                    "SLICERDSPACE_PYTHON_RUNTIME_MANIFEST_OVERRIDE": str(manifest_override),
                    "SLICERDSPACE_SKIP_PYTHON_RUNTIME_SMOKE": "1",
                },
                clear=False,
            ), patch("shared.macos_python_runtime.default_user_python_runtime_dir", return_value=user_rt_root / "python-darwin-arm64"):
                # Windows and Linux must NEVER see python_runtime updates.
                win_updates = scan_component_updates(mod_root, comp_manifest, system="Windows", machine="x86_64")
                self.assertEqual([u for u in win_updates if u["kind"] == "python_runtime"], [])
                lin_updates = scan_component_updates(mod_root, comp_manifest, system="Linux", machine="x86_64")
                self.assertEqual([u for u in lin_updates if u["kind"] == "python_runtime"], [])
                mac_x64_updates = scan_component_updates(mod_root, comp_manifest, system="Darwin", machine="x86_64")
                self.assertEqual([u for u in mac_x64_updates if u["kind"] == "python_runtime"], [])

                # Darwin/arm64 detects missing python-darwin-arm64 immediately!
                mac_updates = scan_component_updates(mod_root, comp_manifest, system="Darwin", machine="arm64")
                py_updates = [u for u in mac_updates if u["kind"] == "python_runtime"]
                self.assertEqual(len(py_updates), 1)
                self.assertEqual(py_updates[0]["id"], "runtime:python-darwin-arm64")

                # Apply incremental update cleanly from offline archive.
                res = apply_component_updates(mod_root, py_updates, offline_dir=offline_dir)
                self.assertEqual(res["updated_count"], 1)
                self.assertEqual(res["updated_components"], ["runtime:python-darwin-arm64"])
                installed_dir = ext_root / "bundled-runtimes" / "python-darwin-arm64"
                self.assertTrue((installed_dir / "python-runtime.json").is_file())
                self.assertTrue((installed_dir / "bin" / "python3").is_file())
                self.assertEqual(
                    (installed_dir / ".slicerdspace_archive_sha256").read_text(encoding="utf-8").strip(),
                    arc_sha,
                )

                # Re-scanning now reports 0 pending python_runtime updates!
                after_updates = scan_component_updates(mod_root, comp_manifest, system="Darwin", machine="arm64")
                self.assertEqual([u for u in after_updates if u["kind"] == "python_runtime"], [])

    def test_audit_extension_package_accepts_python_darwin_arm64(self) -> None:
        from scripts.audit_extension_package import audit_package
        from scripts.extension_runtime.runtime_resources import runtime_files

        with tempfile.TemporaryDirectory() as td:
            arc = Path(td) / "test-ext.tar.gz"
            expected = runtime_files(REPO_ROOT)
            meta_bytes = json.dumps(
                {"kind": "macos-arm64-python", "arch": "arm64", "activation_key_included": False}
            ).encode("utf-8")
            with tarfile.open(arc, "w:gz", format=tarfile.PAX_FORMAT) as tf:
                for rel in expected:
                    src = REPO_ROOT / rel
                    data = src.read_bytes()
                    fi = tarfile.TarInfo(name=f"SlicerDSpace/lib/Slicer-5.12/qt-scripted-modules/{rel}")
                    fi.size = len(data)
                    fi.mode = 0o644
                    tf.addfile(fi, io.BytesIO(data))
                for name, data, mode in (
                    ("SlicerDSpace/bundled-runtimes/python-darwin-arm64/python-runtime.json", meta_bytes, 0o644),
                    ("SlicerDSpace/bundled-runtimes/python-darwin-arm64/bin/python3", _make_fake_arm64_macho(), 0o755),
                ):
                    fi = tarfile.TarInfo(name=name)
                    fi.size = len(data)
                    fi.mode = mode
                    tf.addfile(fi, io.BytesIO(data))
            report = audit_package(arc, REPO_ROOT)
            self.assertEqual(report["status"], "pass", msg=str(report))
            self.assertIn("python-darwin-arm64", report["bundled_runtimes"])
            self.assertEqual(report["unsafe"], [])

    def test_min_macos_gate_rejects_newer_runtime_on_older_macos(self) -> None:
        from shared.macos_python_runtime import is_valid_python_runtime_dir, resolve_macos_arm64_python

        with tempfile.TemporaryDirectory() as td:
            ext_root = Path(td) / "SlicerDSpace"
            mod_root = ext_root / "lib" / "Slicer-5.12" / "qt-scripted-modules"
            mod_root.mkdir(parents=True)
            rt_dir = ext_root / "bundled-runtimes" / "python-darwin-arm64"
            _create_fake_python_runtime(rt_dir)
            meta_path = rt_dir / "python-runtime.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta["min_macos"] = "14.7"
            meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")

            with patch("shared.macos_python_runtime.platform.system", return_value="Darwin"), \
                 patch("shared.macos_python_runtime._macos_version_tuple", return_value=(14, 6)), \
                 patch("shared.macos_python_runtime.default_user_python_runtime_dir", return_value=Path(td) / "empty-user"):
                self.assertFalse(is_valid_python_runtime_dir(rt_dir, require_macho_arm64=False))
                self.assertIsNone(
                    resolve_macos_arm64_python(
                        module_root=mod_root,
                        system="Darwin",
                        machine="arm64",
                        require_macho_arm64=False,
                    )
                )

            with patch("shared.macos_python_runtime.platform.system", return_value="Darwin"), \
                 patch("shared.macos_python_runtime._macos_version_tuple", return_value=(15, 0)), \
                 patch("shared.macos_python_runtime.default_user_python_runtime_dir", return_value=Path(td) / "empty-user"):
                self.assertTrue(is_valid_python_runtime_dir(rt_dir, require_macho_arm64=False))
                resolved = resolve_macos_arm64_python(
                    module_root=mod_root,
                    system="Darwin",
                    machine="arm64",
                    require_macho_arm64=False,
                )
                self.assertIsNotNone(resolved)
                self.assertEqual(resolved.resolve(), (rt_dir / "bin" / "python3").resolve())

    def test_regions_command_routes_to_arm64_and_respects_explicit_user_python(self) -> None:
        from types import SimpleNamespace
        from shared.ui_regions import _command

        with tempfile.TemporaryDirectory() as td:
            rt_dir = Path(td) / "python-darwin-arm64"
            py3 = _create_fake_python_runtime(rt_dir)
            launcher = Path(td) / "Slicer.app" / "Contents" / "MacOS" / "Slicer"
            launcher.parent.mkdir(parents=True)
            launcher.write_text("#!/bin/sh\n", encoding="utf-8")

            owner_default = SimpleNamespace(
                _slicer_launcher_program=lambda: str(launcher),
                _environment_dependency_path_kwargs=lambda: {},
            )
            with patch("shared.macos_python_runtime.resolve_macos_arm64_python", return_value=py3):
                cmd_list = _command(owner_default, ["--inspect", "/tmp/m.json"])
            prog, args, env_ov = cmd_list[0]
            self.assertEqual(Path(prog).resolve(), py3.resolve())
            self.assertNotIn("--launch", args)
            self.assertIsNone(env_ov.get("PYTHONHOME"))
            self.assertIsNone(env_ov.get("DYLD_LIBRARY_PATH"))
            self.assertEqual(Path(env_ov["SLICERDSPACE_SLICER_EXECUTABLE"]).resolve(), launcher.resolve())

            # Explicit user python_executable keeps Slicer launcher path instead of silently overriding.
            owner_explicit = SimpleNamespace(
                _slicer_launcher_program=lambda: str(launcher),
                _environment_dependency_path_kwargs=lambda: {"python_executable": Path("/custom/python")},
            )
            with patch("shared.macos_python_runtime.resolve_macos_arm64_python", return_value=py3):
                cmd_list2 = _command(owner_explicit, ["--inspect", "/tmp/m.json"])
            prog2, args2, env_ov2 = cmd_list2[0]
            self.assertEqual(prog2, str(launcher))
            self.assertEqual(args2[:2], ["--launch", "PythonSlicer"])
            self.assertEqual(env_ov2, {})

    def test_background_and_roi_launchers_honor_explicit_user_python_source_contract(self) -> None:
        mw_src = (REPO_ROOT / "shared" / "module_widget.py").read_text(encoding="utf-8")
        roi_src = (REPO_ROOT / "shared" / "ui_roi_tracking.py").read_text(encoding="utf-8")
        repack_src = (REPO_ROOT / ".github" / "scripts" / "repackage_release_assets.py").read_text(encoding="utf-8")
        self.assertGreaterEqual(mw_src.count("explicit_user_python"), 2)
        self.assertIn("resolve_macos_arm64_worker_launch", roi_src)
        self.assertIn("explicit_user_python", roi_src)
        self.assertIn(".slicerdspace_archive_sha256", repack_src)

    def test_input_import_resolves_dwiconvert_from_slicer_home_in_arm64_worker(self) -> None:
        from shared import input_import, pipeline

        with tempfile.TemporaryDirectory() as td:
            rt_dir = Path(td) / "python-darwin-arm64"
            py3 = _create_fake_python_runtime(rt_dir)
            slicer_home = Path(td) / "Slicer.app" / "Contents"
            cli_dir = slicer_home / "lib" / "Slicer-5.12" / "cli-modules"
            cli_dir.mkdir(parents=True)
            dwiconvert = cli_dir / "DWIConvert"
            dwiconvert.write_text("#!/bin/sh\n", encoding="utf-8")

            pipeline._cli_search_dirs.cache_clear()
            try:
                with patch("shutil.which", return_value=None), \
                     patch.object(pipeline, "slicer", None), \
                     patch.object(pipeline, "SLICER_IMPORT_ERROR", ImportError("no slicer")), \
                     patch.object(sys, "executable", str(py3)), \
                     patch.dict(os.environ, {"SLICER_HOME": str(slicer_home)}, clear=False):
                    found = input_import._resolve_executable(None, "DWIConvert")
                    self.assertEqual(Path(found).resolve(), dwiconvert.resolve())
            finally:
                pipeline._cli_search_dirs.cache_clear()

    def test_ddparcel_roi_box_and_staged_memmap_match_full_fp32_exactly(self) -> None:
        self._forget_real_dd_pred_after_test()
        try:
            import numpy as np
            import torch
            from anatomy.parcellation import DDSurfer_Pred as dd_pred
        except ImportError as exc:
            self.skipTest(f"optional ML dependency unavailable: {exc}")

        vol = np.full((16, 16, 16), -4.0, dtype=np.float32)
        vol[5:11, 4:12, 3:13] = 1.5
        roi = dd_pred._compute_foreground_roi_box(vol, pad=2)
        self.assertEqual(roi, (3, 13, 2, 14, 1, 15))
        self.assertIsNone(dd_pred._compute_foreground_roi_box(np.ones((8, 8, 8), dtype=np.float32), pad=2))
        self.assertIsNone(dd_pred._compute_foreground_roi_box(np.full((8, 8, 8), -4.0, dtype=np.float32), pad=2))

        # Verify ROI-cropped + staged memmap accumulation produces exact FP32 bit parity inside the ROI.
        x0, x1, y0, y1, z0, z1 = roi
        rx, ry, rz, nc = x1 - x0, y1 - y0, z1 - z0, 12
        rng = np.random.default_rng(1234)
        ax_full = rng.normal(size=(16, 16, 16, nc)).astype(np.float32)
        cor_full = rng.normal(size=(16, 16, 16, nc)).astype(np.float32)
        sag_full = rng.normal(size=(16, 16, 16, nc)).astype(np.float32)
        ref = torch.from_numpy(ax_full[x0:x1, y0:y1, z0:z1]) * 0.4 \
            + torch.from_numpy(cor_full[x0:x1, y0:y1, z0:z1]) * 0.4 \
            + torch.from_numpy(sag_full[x0:x1, y0:y1, z0:z1]) * 0.2
        _, ref_idx = torch.max(ref, 3)

        from shared.hardware_adapt import GIB
        with tempfile.TemporaryDirectory() as td:
            buf = dd_pred._allocate_prediction_probability(
                (1, rx, ry, rz, nc), avail_ram_bytes=4 * GIB, temp_root=td
            )
            try:
                self.assertEqual(buf.mode, "memmap_fp32")
                prob = buf.tensor
                # Axial staged X-slab flush
                ax_roi = torch.from_numpy(ax_full[x0:x1, y0:y1, z0:z1]) * 0.4
                for cx0 in range(0, rx, 4):
                    cx1 = min(rx, cx0 + 4)
                    dd_pred._accumulate_prob_slice(prob[0, cx0:cx1, :, :, :], ax_roi[cx0:cx1], overwrite=True)
                # Coronal staged X-slab flush
                cor_roi = torch.from_numpy(cor_full[x0:x1, y0:y1, z0:z1]) * 0.4
                for cx0 in range(0, rx, 4):
                    cx1 = min(rx, cx0 + 4)
                    dd_pred._accumulate_prob_slice(prob[0, cx0:cx1, :, :, :], cor_roi[cx0:cx1], overwrite=False)
                # Sagittal fused argmax directly into full-size pred_labels
                pred_labels = np.zeros((16, 16, 16), dtype=np.int16)
                sag_roi = torch.from_numpy(sag_full[x0:x1, y0:y1, z0:z1]) * 0.2
                _, got_idx = torch.max(prob[0].float() + sag_roi, 3)
                pred_labels[x0:x1, y0:y1, z0:z1] = got_idx.numpy()
                np.testing.assert_array_equal(pred_labels[x0:x1, y0:y1, z0:z1], ref_idx.numpy().astype(np.int16))
                self.assertEqual(int(pred_labels[:x0].sum()), 0)
            finally:
                buf.close()

    def test_ddsurfer_mps_maxpool3d_matches_torch_max_pool3d_bit_exact(self) -> None:
        try:
            import torch
        except ImportError as exc:
            self.skipTest(f"torch unavailable: {exc}")
        backend_dir = str(REPO_ROOT / "anatomy" / "surface" / "ddsurfer_backend")
        added = backend_dir not in sys.path
        if added:
            sys.path.append(backend_dir)
        try:
            from model.ddsurfer import VelocityFieldNet
        finally:
            if added and backend_dir in sys.path:
                sys.path.remove(backend_dir)

        net = VelocityFieldNet(
            input_channel=5, dims=(8, 16, 24, 32, 48), depths=(1, 1, 1, 1, 1),
            kernels=(3, 3, 3, 3, 3), inshape=(16, 32, 16),
        ).eval()
        x = torch.randn(1, 8, 16, 32, 16)
        expected = net.Maxpool(x)
        # Check reshape+amax formula directly on CPU and via _maxpool3d on MPS if available.
        n, c, d, h, w = x.shape
        got_formula = x.reshape(n, c, d // 2, 2, h // 2, 2, w // 2, 2).amax(dim=(3, 5, 7))
        self.assertTrue(torch.equal(got_formula, expected))
        if hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
            got_mps = net._maxpool3d(x.to("mps")).cpu()
            self.assertTrue(torch.equal(got_mps, expected))

    def test_preview_and_prepare_inputs_route_to_arm64_and_respect_explicit_user_python(self) -> None:
        mw_src = (REPO_ROOT / "shared" / "module_widget.py").read_text(encoding="utf-8")
        # Both _on_input_preview_clicked and _on_prepare_inputs_clicked route via resolve_macos_arm64_worker_launch
        # and guard against overriding explicit_user_python.
        preview_block = mw_src[mw_src.index("def _on_input_preview_clicked") : mw_src.index("def _on_prepare_inputs_clicked")]
        prepare_block = mw_src[mw_src.index("def _on_prepare_inputs_clicked") : mw_src.index("def _startBackgroundPipeline")]
        self.assertIn("resolve_macos_arm64_worker_launch", preview_block)
        self.assertIn("macos_arm64_worker_environment", preview_block)
        self.assertIn("explicit_user_python", preview_block)
        self.assertIn("if preview_arm64_python is None:", preview_block)
        self.assertIn("resolve_macos_arm64_worker_launch", prepare_block)
        self.assertIn("macos_arm64_worker_environment", prepare_block)
        self.assertIn("explicit_user_python", prepare_block)

    def test_ddsurfer_8gb_macos_auto_cpu_guard_and_mps_oom_fallback(self) -> None:
        import argparse
        from anatomy.surface.prediction import PredictionStageConfig, predict_subject
        from shared import environment as env

        # 1. surface_gpu_memory_decision: 8 GiB Mac auto -> cpu; 16 GiB Mac auto -> ok; explicit mps -> ok.
        with patch.object(env, "_is_macos", return_value=True), \
             patch.object(env, "_global_vram_cap_gib", return_value=None), \
             patch("shared.hardware_adapt.host_total_ram_gib", return_value=8.0):
            action_8, note_8 = env.surface_gpu_memory_decision("auto", resolved_device="mps")
            self.assertEqual(action_8, "cpu")
            self.assertIn("12 GiB", note_8)
            action_explicit, _ = env.surface_gpu_memory_decision("mps", resolved_device="mps")
            self.assertEqual(action_explicit, "ok")

        with patch.object(env, "_is_macos", return_value=True), \
             patch.object(env, "_global_vram_cap_gib", return_value=None), \
             patch("shared.hardware_adapt.host_total_ram_gib", return_value=16.0):
            action_16, note_16 = env.surface_gpu_memory_decision("auto", resolved_device="mps")
            self.assertEqual(action_16, "ok")
            self.assertEqual(note_16, "")

        # 2. predict_subject CLI routing: 8 GiB auto -> cpu; 16 GiB auto -> mps + --allow-mps-cpu-fallback; explicit mps -> no fallback flag.
        captured_cmds: list[list[str]] = []

        def _fake_run_backend(cmd, **kwargs):
            captured_cmds.append([str(c) for c in cmd])

        with tempfile.TemporaryDirectory() as td:
            base_cfg = PredictionStageConfig(
                subject_id="sub1",
                hemisphere="left",
                predict_mode="all",
                device="auto",
                step_size=0.02,
                n_svf=2,
                n_res=3,
                template_dir=Path(td),
                checkpoint_root=Path(td),
                input_root=Path(td),
                output_root=Path(td),
                python_bin=Path(sys.executable),
            )
            with patch("anatomy.surface.prediction.run_backend", side_effect=_fake_run_backend), \
                 patch("shared.environment.resolve_auto_torch_device", return_value="mps"), \
                 patch.object(env, "_is_macos", return_value=True), \
                 patch.object(env, "_global_vram_cap_gib", return_value=None), \
                 patch("shared.hardware_adapt.host_total_ram_gib", return_value=8.0):
                predict_subject(base_cfg)
            self.assertEqual(captured_cmds[-1][captured_cmds[-1].index("--device") + 1], "cpu")
            self.assertNotIn("--allow-mps-cpu-fallback", captured_cmds[-1])

            with patch("anatomy.surface.prediction.run_backend", side_effect=_fake_run_backend), \
                 patch("shared.environment.resolve_auto_torch_device", return_value="mps"), \
                 patch.object(env, "_is_macos", return_value=True), \
                 patch.object(env, "_global_vram_cap_gib", return_value=None), \
                 patch("shared.hardware_adapt.host_total_ram_gib", return_value=16.0):
                predict_subject(base_cfg)
            self.assertEqual(captured_cmds[-1][captured_cmds[-1].index("--device") + 1], "mps")
            self.assertIn("--allow-mps-cpu-fallback", captured_cmds[-1])

            explicit_cfg = PredictionStageConfig(**{**base_cfg.__dict__, "device": "mps"})
            with patch("anatomy.surface.prediction.run_backend", side_effect=_fake_run_backend), \
                 patch("shared.environment.resolve_auto_torch_device", return_value="mps"):
                predict_subject(explicit_cfg)
            self.assertEqual(captured_cmds[-1][captured_cmds[-1].index("--device") + 1], "mps")
            self.assertNotIn("--allow-mps-cpu-fallback", captured_cmds[-1])

        # 3. SurfacePredictor.predict() catches MPS OOM and falls back cleanly to CPU when allowed.
        try:
            import numpy as np
            import torch
        except ImportError:
            return
        self._restore_flush_denormal_after_test()
        backend_dir = str(REPO_ROOT / "anatomy" / "surface" / "ddsurfer_backend")
        added_backend = backend_dir not in sys.path
        if added_backend:
            sys.path.append(backend_dir)
        try:
            from inference import predict as surf_predict
            from inference.coordinates import Geometry
        except ImportError:
            return
        finally:
            if added_backend and backend_dir in sys.path:
                sys.path.remove(backend_dir)

        class _OomModel(torch.nn.Module):
            execution_devices = {"vf_net": "mps", "att_net": "mps"}

            def forward(self, vertices, volumes):
                raise RuntimeError("MPS backend out of memory (MPS allocated: 6.10 GB)")

        class _CpuFallbackModel(torch.nn.Module):
            execution_devices = {"vf_net": "cpu", "att_net": "cpu"}

            def forward(self, vertices, volumes):
                return vertices + 0.25

        with tempfile.TemporaryDirectory() as td:
            pred = surf_predict.SurfacePredictor.__new__(surf_predict.SurfacePredictor)
            pred.device = type("FakeDev", (), {"type": "mps"})()
            pred.precision = "fp32"
            pred._lazy_models = True
            pred._lazy_mps_models = True
            pred._allow_mps_cpu_fallback = True
            pred.checkpoint_dir = Path(td)
            pred.architecture = {}
            affine = np.eye(4)
            affine[:3, 3] = [-88.3, -129.0, -69.0]
            pred.geometry = Geometry(affine, (176, 224, 176), "left")
            pred.vertices = np.array([[10.0, 20.0, 30.0], [11.0, 20.0, 30.0], [10.0, 21.0, 30.0]], np.float32)
            pred.faces = np.array([[0, 1, 2]], np.int64)
            pred.args = argparse.Namespace(output_dir=Path(td), surf_hemi="left", save_debug=False, allow_mps_cpu_fallback=True)
            entry = dict(postprocess_iters=0, checkpoint_file="dummy.pt", sha256="a" * 64, template_output_sha256="b" * 64)
            pred.entries = {"white": dict(entry)}
            pred.models = {"white": _OomModel()}
            pred.load_volumes = lambda folder, volume_cache=None: torch.zeros(1, 5, 2, 2, 2)

            orig_to = torch.Tensor.to

            def _safe_to(tensor, *a, **kw):
                if a and getattr(a[0], "type", None) == "mps":
                    return tensor
                return orig_to(tensor, *a, **kw)

            with patch.object(torch.Tensor, "to", _safe_to), \
                 patch.object(surf_predict, "load_model", return_value=_CpuFallbackModel()), \
                 patch.object(surf_predict, "_clear_mps_memory"):
                pred.predict(Path(td) / "sub1")

            self.assertEqual(pred.device.type, "cpu")
            out_json = Path(td) / "mni" / "sub1" / "sub1_predicted_wm_surface_left.json"
            self.assertTrue(out_json.is_file())
            meta = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(meta.get("execution_devices"), {"vf_net": "cpu", "att_net": "cpu"})

    def test_ddparcel_ram_thresholds_do_not_false_warn_on_16gb_mac(self) -> None:
        from shared import orchestrator as orch

        GIB = 1024 ** 3
        self.assertLessEqual(orch._DDPARCEL_RECOMMENDED_RAM_GIB, 3.0)
        self.assertLessEqual(orch._DDPARCEL_CRITICAL_RAM_GIB, 1.5)
        with patch("shared.hardware_adapt.query_host_memory_snapshot", return_value={"available_ram_gib": 4.8, "effective_available_ram_gib": 4.8}), \
             patch("shared.platform_info.available_host_ram_bytes", return_value=int(4.8 * GIB)):
            level, msg = orch._ddparcel_host_memory_preflight()
            self.assertEqual((level, msg), ("ok", ""))
        with patch("shared.hardware_adapt.query_host_memory_snapshot", return_value={"available_ram_gib": 2.4, "effective_available_ram_gib": 2.4}), \
             patch("shared.platform_info.available_host_ram_bytes", return_value=int(2.4 * GIB)):
            level, msg = orch._ddparcel_host_memory_preflight()
            self.assertEqual(level, "warn")
            self.assertIn("3.0 GiB", msg)
        with patch("shared.hardware_adapt.query_host_memory_snapshot", return_value={"available_ram_gib": 1.2, "effective_available_ram_gib": 1.2}), \
             patch("shared.platform_info.available_host_ram_bytes", return_value=int(1.2 * GIB)):
            level, msg = orch._ddparcel_host_memory_preflight()
            self.assertEqual(level, "critical")


if __name__ == "__main__":
    unittest.main()
