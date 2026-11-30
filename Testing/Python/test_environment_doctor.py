from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from shared.environment import (
    DEPENDENCY_PROBE_TIMEOUT_SECONDS,
    DependencySpec,
    EnvironmentDoctorConfig,
    _apply_default_python,
    _check_cuda_device,
    _check_spec,
    _common_command_dirs,
    _common_freesurfer_homes,
    _common_slicer_executables,
    _install_hint,
    _model_asset_spec_path,
    _parse_json_probe_output,
    _python_requirement_details,
    build_dependency_specs,
    run_environment_doctor,
    write_environment_report,
)


REPO_ROOT = Path(__file__).resolve().parents[2]


class EnvironmentDoctorDiscoveryTest(unittest.TestCase):
    def test_wmql_doctor_checks_dependencies_in_the_selected_worker(self) -> None:
        worker = Path(sys.executable).absolute().with_name("wmql-worker.exe")
        config = EnvironmentDoctorConfig(repo_root=REPO_ROOT, targets=("bundles",), wmql_python_executable=worker)

        specs = {spec.key: spec for spec in build_dependency_specs(config)}

        self.assertEqual(specs["python:tract_querier"].python_executable, worker)
        for name in ("nibabel", "numpy", "vtk"):
            self.assertEqual(specs[f"python:wmql:{name}"].python_executable, worker)
        self.assertNotEqual(specs["python:nibabel"].python_executable, worker)

    def test_default_pythonpath_does_not_leak_into_an_external_python(self) -> None:
        default_python = Path(sys.executable).resolve()
        external_python = default_python.with_name("external-python.exe")
        default_packages = default_python.parent / "slicer-packages"
        external_packages = external_python.parent / "tractcloud-src"
        specs = (
            DependencySpec(
                key="python:default",
                kind="python",
                label="default",
                required=True,
                targets=("validation",),
                python_import="default_package",
            ),
            DependencySpec(
                key="python:external",
                kind="python",
                label="external",
                required=True,
                targets=("tractcloud",),
                python_import="tractcloud",
                python_executable=external_python,
                python_path_entries=(external_packages,),
            ),
        )

        default_spec, external_spec = _apply_default_python(
            specs,
            default_python,
            (default_packages,),
        )

        self.assertEqual(default_spec.python_executable, default_python)
        self.assertEqual(default_spec.python_path_entries, (default_packages.resolve(),))
        self.assertEqual(external_spec.python_executable, external_python.resolve())
        self.assertEqual(external_spec.python_path_entries, (external_packages,))

    def test_python_probe_prioritizes_configured_pythonpath(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            package_root = Path(tmp)
            (package_root / "doctor_external_package.py").write_text(
                "VALUE = 'external'\n",
                encoding="utf-8",
            )
            status = _check_spec(
                DependencySpec(
                    key="python:doctor_external_package",
                    kind="python",
                    label="doctor_external_package",
                    required=True,
                    targets=("validation",),
                    python_import="doctor_external_package",
                    python_package="",
                    python_executable=Path(sys.executable),
                    python_path_entries=(package_root,),
                ),
                sys.platform,
            )

        self.assertEqual(status.status, "available")
        self.assertEqual(status.details["pythonpath"], [package_root.as_posix()])

    def test_external_python_probe_drops_slicer_pythonhome(self) -> None:
        # PythonSlicer exports PYTHONHOME; an external venv probed with it fails ("SRE module mismatch").
        slicer_env = {"PYTHONHOME": "/Applications/Slicer.app/Contents/lib/Python",
                      "PYTHONPATH": "/Applications/Slicer.app/Contents/lib/Slicer-5.12"}
        probe_python = Path(sys.executable)
        if probe_python.stem.lower() == "python-real":
            for candidate in (probe_python.with_name("PythonSlicer.exe"), probe_python.with_name("PythonSlicer")):
                if candidate.is_file():
                    probe_python = candidate
                    break
        with mock.patch.dict(os.environ, slicer_env), \
                mock.patch("shared.external_process.is_slicer_python", return_value=False):
            status = _check_spec(
                DependencySpec(
                    key="python:json",
                    kind="python",
                    label="json",
                    required=True,
                    targets=("tractcloud",),
                    python_import="json",
                    python_package="",
                    python_executable=probe_python,
                ),
                sys.platform,
            )

        self.assertEqual(status.status, "available", status.details.get("error"))

    def test_python_version_requirement_rejects_old_torch(self) -> None:
        specifier, satisfied = _python_requirement_details("torch>=2.0.0", "1.8.1+cpu")
        self.assertEqual(specifier, ">=2.0.0")
        self.assertFalse(satisfied)
        self.assertTrue(_python_requirement_details("torch>=2.0.0", "2.2.2+cpu")[1])

    def test_python_probe_ignores_launcher_startup_notice(self) -> None:
        self.assertEqual(
            _parse_json_probe_output('No module named \'logic\'\n{"available": true}\n'),
            {"available": True},
        )

    def _make_mrtrix_bin(self, root: Path) -> Path:
        bin_dir = root / "mrtrix_bin"
        bin_dir.mkdir(parents=True)
        for command in ("mrconvert", "dwi2response", "dwi2fod", "mtnormalise", "tckgen", "tcksift2"):
            command_path = bin_dir / command
            command_path.write_text("#!/usr/bin/env sh\n", encoding="utf-8")
            command_path.chmod(0o755)
        return bin_dir

    def _make_windows_mrtrix_bin(self, root: Path) -> Path:
        bin_dir = root / "MRtrix3" / "bin"
        bin_dir.mkdir(parents=True)
        for command in ("mrconvert", "dwi2response", "dwi2fod", "mtnormalise", "tckgen", "tcksift2"):
            command_path = bin_dir / f"{command}.exe"
            command_path.write_text("", encoding="utf-8")
        return bin_dir

    def _make_freesurfer_home(self, root: Path) -> Path:
        freesurfer_home = root / "software" / "freesurfer"
        bin_dir = freesurfer_home / "bin"
        bin_dir.mkdir(parents=True)
        (freesurfer_home / "subjects" / "fsaverage").mkdir(parents=True)
        for command in (
            "recon-all",
            "mris_sphere",
            "mris_curvature",
            "mris_inflate",
            "mris_register",
            "mri_label2label",
            "mri_surf2surf",
            "mris_thickness",
            "mri_annotation2label",
            "mri_segstats",
        ):
            command_path = bin_dir / command
            command_path.write_text("#!/usr/bin/env sh\n", encoding="utf-8")
            command_path.chmod(0o755)
        return freesurfer_home

    def test_fsl_preprocessing_requires_corrected_dwi_mask_command(self) -> None:
        specs = build_dependency_specs(
            EnvironmentDoctorConfig(
                targets=("preprocessing",),
                repo_root=REPO_ROOT,
            )
        )
        self.assertIn("command:dwi2mask", {spec.key for spec in specs})

    def test_w2a_preprocessing_target_needs_the_one_route_tools_on_every_os(self) -> None:
        """W2a (D1): DIPY, MRtrix3 (dwifslpreproc, dwi2mask) and FSL (eddy, topup); no dwidenoise or mrdegibbs."""
        for platform_name in ("Linux", "Darwin", "Windows"):
            with self.subTest(platform_name=platform_name):
                specs = build_dependency_specs(EnvironmentDoctorConfig(
                    targets=("preprocessing",), repo_root=REPO_ROOT, platform_name=platform_name))
                keys = {spec.key: spec for spec in specs if "preprocessing" in spec.targets}
                for command, group in (("dwifslpreproc", "mrtrix"), ("dwi2mask", "mrtrix"), ("eddy", "fsl"), ("topup", "fsl")):
                    self.assertTrue(keys[f"command:{command}"].required, command)
                    self.assertEqual(keys[f"command:{command}"].install_group, group, command)
                self.assertTrue(keys["python:dipy"].required)
                self.assertNotIn("command:dwidenoise", keys)
                self.assertNotIn("command:mrdegibbs", keys)

    def test_r85_nrrd_input_requires_pynrrd_for_every_target(self) -> None:
        from shared.environment import input_is_nrrd

        for target in ("tractography", "connectome", "preprocessing"):
            with self.subTest(target=target):
                plain = {spec.key: spec for spec in build_dependency_specs(EnvironmentDoctorConfig(
                    targets=(target,), repo_root=REPO_ROOT, tractography_backend="csd_act"))}
                self.assertNotIn("python:nrrd", plain)
                nrrd_specs = {spec.key: spec for spec in build_dependency_specs(EnvironmentDoctorConfig(
                    targets=(target,), repo_root=REPO_ROOT, tractography_backend="csd_act", input_is_nrrd=True))}
                self.assertTrue(nrrd_specs["python:nrrd"].required)
                self.assertEqual(nrrd_specs["python:nrrd"].python_package, "pynrrd")
        self.assertTrue(input_is_nrrd(Path("/data/sub/dwi.NRRD")))
        self.assertTrue(input_is_nrrd(Path("/data/sub/dwi.nhdr")))
        self.assertFalse(input_is_nrrd(Path("/data/sub/dwi.nii.gz")))
        self.assertFalse(input_is_nrrd(None))

    def test_r85_fix_a_a_subject_folder_holding_one_nhdr_requires_pynrrd(self) -> None:
        from shared.environment import input_is_nrrd
        from shared.environment_check import check_config, config_from_dict

        with tempfile.TemporaryDirectory() as tmp:
            nrrd_folder = Path(tmp) / "sub01"
            nrrd_folder.mkdir()
            (nrrd_folder / "dwi.nhdr").write_text("NRRD0004\n")
            (nrrd_folder / "dwi.raw").write_bytes(b"\x00")
            plain_folder = Path(tmp) / "sub02"
            plain_folder.mkdir()
            self.assertTrue(input_is_nrrd(nrrd_folder))
            self.assertFalse(input_is_nrrd(plain_folder))
            self.assertTrue(input_is_nrrd(Path(tmp), "sub01"))  # <parent>/<subject_id> as the runner resolves it
            values = check_config({"targets": ("preprocessing",), "subject_root": nrrd_folder},
                                  repo_root=REPO_ROOT, output_dir=Path(tmp) / "o", loaded_modules=())
            config = config_from_dict(json.loads(json.dumps(values, default=str)))
            self.assertTrue(config.input_is_nrrd)
            specs = {spec.key: spec for spec in build_dependency_specs(config)}
            self.assertTrue(specs["python:nrrd"].required)

    def test_r85_check_config_and_products_set_the_flag(self) -> None:
        from shared.environment_check import check_config, config_from_dict

        values = check_config({"targets": ("tractography",), "subject_root": Path("/s/dwi.nrrd")},
                              repo_root=REPO_ROOT, output_dir=Path("/o"), loaded_modules=())
        self.assertTrue(config_from_dict(json.loads(json.dumps(values, default=str))).input_is_nrrd)
        values = check_config({"targets": ("tractography",), "subject_root": Path("/s")},
                              repo_root=REPO_ROOT, output_dir=Path("/o"), loaded_modules=())
        self.assertFalse(config_from_dict(json.loads(json.dumps(values, default=str))).input_is_nrrd)

    def test_dti_runtime_requires_real_slicer_python(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_python = Path(tmp) / "python-without-slicer"
            fake_python.write_text(
                f"#!{sys.executable}\nprint('{{\"available\": false}}')\n",
                encoding="utf-8",
            )
            fake_python.chmod(0o755)
            result = run_environment_doctor(
                EnvironmentDoctorConfig(
                    targets=("microstructure", "tractography"),
                    repo_root=REPO_ROOT,
                    python_executable=fake_python,
                    tractography_backend="dti_det",
                )
            )

        runtime = next(item for item in result.statuses if item.key == "python:slicer.util")
        self.assertEqual(runtime.status, "missing")
        self.assertEqual(runtime.details["package"], "")
        self.assertIn("slicer-runtime", result.missing_external_groups)
        self.assertNotIn("slicer.util", result.missing_python_packages)
        self.assertEqual(set(result.blocked_targets), {"microstructure", "tractography"})

    def test_user_path_source_overrides_environment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            user_bin = self._make_mrtrix_bin(tmp_path / "user")
            env_bin = self._make_mrtrix_bin(tmp_path / "env")
            old_env = os.environ.get("SLICERDSPACE_MRTRIX_BIN_DIR")
            os.environ["SLICERDSPACE_MRTRIX_BIN_DIR"] = env_bin.as_posix()
            try:
                result = run_environment_doctor(
                    EnvironmentDoctorConfig(
                        targets=("tractography",),
                        repo_root=REPO_ROOT,
                        tractography_backend="csd_act",
                        mrtrix_bin_dir=user_bin,
                    )
                )
            finally:
                if old_env is None:
                    os.environ.pop("SLICERDSPACE_MRTRIX_BIN_DIR", None)
                else:
                    os.environ["SLICERDSPACE_MRTRIX_BIN_DIR"] = old_env

            mrconvert = next(item for item in result.statuses if item.key == "command:mrconvert")
            self.assertEqual(mrconvert.status, "available")
            self.assertEqual(mrconvert.details["detected_source"], "user setting")
            self.assertTrue(mrconvert.details["resolved"].startswith(user_bin.as_posix()))

    def test_explicit_wma_paths_do_not_leave_environment_false_alarms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wma_root = root / "whitematteranalysis"
            wma_bin = wma_root / "bin"
            wma_bin.mkdir(parents=True)
            wma_command = wma_bin / "wm_apply_ORG_atlas_to_subject.sh"
            wma_command.write_text("#!/usr/bin/env sh\n", encoding="utf-8")
            wma_command.chmod(0o755)
            atlas_root = root / "ORG-Atlases"
            for child in ("ORG-RegAtlas-100HCP", "ORG-800FC-100HCP"):
                (atlas_root / child).mkdir(parents=True)
            slicer_executable = root / "Slicer"
            slicer_executable.write_text("#!/usr/bin/env sh\n", encoding="utf-8")
            slicer_executable.chmod(0o755)

            specs = build_dependency_specs(
                EnvironmentDoctorConfig(
                    targets=("wma",),
                    repo_root=REPO_ROOT,
                    wma_root=wma_root,
                    wma_atlas_dir=atlas_root,
                    slicer_executable=slicer_executable,
                )
            )
            statuses = {
                spec.key: _check_spec(spec, "Linux")
                for spec in specs
                if spec.key in {"env:wma_root", "env:slicer_executable"}
            }

            self.assertEqual(statuses["env:wma_root"].status, "available")
            self.assertEqual(statuses["env:wma_root"].details["detected_source"], "user setting")
            self.assertEqual(statuses["env:slicer_executable"].status, "available")
            self.assertEqual(statuses["env:slicer_executable"].details["detected_source"], "user setting")

    def test_wma_checks_the_python_packages_the_author_package_imports(self) -> None:
        # Real-run finding (macOS EDDEN run, 2026-10-23): the doctor reported WMA ready, then
        # `import whitematteranalysis` failed in Slicer's Python with "No module named 'xlrd'".
        specs = build_dependency_specs(EnvironmentDoctorConfig(targets=("wma",), repo_root=REPO_ROOT))
        keys = {spec.key for spec in specs}
        for module in ("joblib", "scipy", "xlrd"):
            self.assertIn(f"python:wma:{module}", keys)

    def test_c3_wma_package_checks_use_the_configured_slicers_pythonslicer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            contents = Path(tmp).resolve() / "Slicer.app/Contents"
            (contents / "MacOS").mkdir(parents=True)
            (contents / "bin").mkdir()
            launcher = contents / "MacOS/Slicer"
            launcher.touch()
            pythonslicer = contents / "bin/PythonSlicer"
            pythonslicer.touch()
            with mock.patch.object(sys, "platform", "darwin"):
                specs = {spec.key: spec for spec in build_dependency_specs(EnvironmentDoctorConfig(
                    targets=("wma",), repo_root=REPO_ROOT, slicer_executable=launcher))}
                for module in ("joblib", "scipy", "xlrd"):
                    self.assertEqual(specs[f"python:wma:{module}"].python_executable, pythonslicer, module)
                # Fallback: a launcher with no PythonSlicer keeps the doctor's own Python.
                bare = Path(tmp).resolve() / "bare/Slicer"
                bare.parent.mkdir()
                bare.touch()
                specs = {spec.key: spec for spec in build_dependency_specs(EnvironmentDoctorConfig(
                    targets=("wma",), repo_root=REPO_ROOT, slicer_executable=bare))}
                for module in ("joblib", "scipy", "xlrd"):
                    self.assertNotEqual(getattr(specs[f"python:wma:{module}"].python_executable, "name", ""),
                                        "PythonSlicer", module)

    def test_n1_wma_scipy_check_stays_separate_from_the_host_scipy_check(self) -> None:
        # N1: WMA probes PythonSlicer; segmentation/saf probe the host interpreter. They must not merge.
        host_python = Path(sys.executable).resolve()
        with tempfile.TemporaryDirectory() as tmp:
            contents = Path(tmp).resolve() / "Slicer.app/Contents"
            (contents / "MacOS").mkdir(parents=True)
            (contents / "bin").mkdir()
            launcher = contents / "MacOS/Slicer"
            launcher.touch()
            pythonslicer = contents / "bin/PythonSlicer"
            pythonslicer.touch()
            extra = Path(tmp).resolve() / "extra_site"
            extra.mkdir()
            for host_target in ("segmentation", "saf"):
                with self.subTest(host_target=host_target), mock.patch.object(sys, "platform", "darwin"):
                    specs = {spec.key: spec for spec in build_dependency_specs(EnvironmentDoctorConfig(
                        targets=(host_target, "wma"), repo_root=REPO_ROOT, slicer_executable=launcher,
                        python_executable=host_python, python_path_entries=(extra,)))}
                    host = specs["python:scipy"]
                    wma = specs["python:wma:scipy"]
                    self.assertEqual(host.targets, (host_target,))
                    self.assertEqual(wma.targets, ("wma",))
                    self.assertEqual(wma.python_executable, pythonslicer)
                    self.assertNotEqual(host.python_executable, pythonslicer)
                    self.assertIn(extra, host.python_path_entries)
                    self.assertNotIn("WMA", host.label)
                    self.assertIn("WMA", wma.label)
                    self.assertIn(pythonslicer.as_posix(), _install_hint(wma, "Darwin"))

    def test_environment_path_source_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_bin = self._make_mrtrix_bin(Path(tmp))
            old_env = os.environ.get("SLICERDSPACE_MRTRIX_BIN_DIR")
            os.environ["SLICERDSPACE_MRTRIX_BIN_DIR"] = env_bin.as_posix()
            try:
                result = run_environment_doctor(
                    EnvironmentDoctorConfig(
                        targets=("tractography",),
                        repo_root=REPO_ROOT,
                        tractography_backend="csd_act",
                    )
                )
            finally:
                if old_env is None:
                    os.environ.pop("SLICERDSPACE_MRTRIX_BIN_DIR", None)
                else:
                    os.environ["SLICERDSPACE_MRTRIX_BIN_DIR"] = old_env

            mrconvert = next(item for item in result.statuses if item.key == "command:mrconvert")
            self.assertEqual(mrconvert.status, "available")
            self.assertEqual(mrconvert.details["detected_source"], "env:SLICERDSPACE_MRTRIX_BIN_DIR")

    def test_path_source_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path_bin = self._make_windows_mrtrix_bin(Path(tmp)) if sys.platform == "win32" else self._make_mrtrix_bin(Path(tmp))
            old_path = os.environ.get("PATH", "")
            old_env = os.environ.get("SLICERDSPACE_MRTRIX_BIN_DIR")
            os.environ.pop("SLICERDSPACE_MRTRIX_BIN_DIR", None)
            os.environ["PATH"] = path_bin.as_posix() + os.pathsep + old_path
            try:
                result = run_environment_doctor(
                    EnvironmentDoctorConfig(
                        targets=("tractography",),
                        repo_root=REPO_ROOT,
                        tractography_backend="csd_act",
                    )
                )
            finally:
                os.environ["PATH"] = old_path
                if old_env is not None:
                    os.environ["SLICERDSPACE_MRTRIX_BIN_DIR"] = old_env

            mrconvert = next(item for item in result.statuses if item.key == "command:mrconvert")
            self.assertEqual(mrconvert.status, "available")
            self.assertEqual(mrconvert.details["detected_source"], "PATH")

    def test_common_path_source_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            common_bin = Path(tmp) / "common"
            common_bin.mkdir()
            fake_tool = common_bin / "fake_tool"
            fake_tool.write_text("#!/usr/bin/env sh\n", encoding="utf-8")
            fake_tool.chmod(0o755)
            status = _check_spec(
                DependencySpec(
                    key="command:fake_tool",
                    kind="command",
                    label="fake_tool",
                    required=True,
                    targets=("fake",),
                    command="fake_tool",
                    install_group="fake",
                    common_paths=(common_bin,),
                ),
                "Linux",
            )
            self.assertEqual(status.status, "available")
            self.assertEqual(status.details["detected_source"], "common path")

    def test_windows_common_path_checks_executable_suffixes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            common_bin = Path(tmp) / "common"
            common_bin.mkdir()
            fake_tool = common_bin / "fake_tool.exe"
            fake_tool.write_text("", encoding="utf-8")
            status = _check_spec(
                DependencySpec(
                    key="command:fake_tool",
                    kind="command",
                    label="fake_tool",
                    required=True,
                    targets=("fake",),
                    command="fake_tool",
                    install_group="fake",
                    common_paths=(common_bin,),
                ),
                "Windows",
            )
            self.assertEqual(status.status, "available")
            self.assertEqual(status.details["detected_source"], "common path")
            self.assertEqual(status.details["resolved"], fake_tool.as_posix())
            self.assertIn(fake_tool.as_posix(), status.details["checked_locations"])

    def test_platform_override_is_reported_and_used_for_windows_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            user_bin = self._make_windows_mrtrix_bin(tmp_path)
            result = run_environment_doctor(
                EnvironmentDoctorConfig(
                    targets=("tractography",),
                    repo_root=REPO_ROOT,
                    platform_name="Windows",
                    tractography_backend="csd_act",
                    mrtrix_bin_dir=user_bin,
                )
            )
            self.assertEqual(result.platform, "Windows")
            self.assertTrue(result.host_platform)
            mrconvert = next(item for item in result.statuses if item.key == "command:mrconvert")
            self.assertEqual(mrconvert.status, "available")
            self.assertEqual(mrconvert.details["detected_source"], "user setting")
            self.assertEqual(mrconvert.details["resolved"], (user_bin / "mrconvert.exe").as_posix())
            self.assertIn((user_bin / "mrconvert.exe").as_posix(), mrconvert.details["checked_locations"])

            written = write_environment_report(result, tmp_path / "report")
            profile = json.loads(written["profile"].read_text(encoding="utf-8"))
            self.assertEqual(profile["platform"], "Windows")
            self.assertEqual(profile["host_platform"], result.host_platform)
            self.assertTrue(profile["portability_policy"]["revalidate_after_import"])

    def test_platform_override_is_reported_and_used_for_macos_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            user_bin = self._make_mrtrix_bin(tmp_path)
            result = run_environment_doctor(
                EnvironmentDoctorConfig(
                    targets=("tractography",),
                    repo_root=REPO_ROOT,
                    platform_name="Darwin",
                    tractography_backend="csd_act",
                    mrtrix_bin_dir=user_bin,
                )
            )

            self.assertEqual(result.platform, "Darwin")
            mrconvert = next(item for item in result.statuses if item.key == "command:mrconvert")
            self.assertEqual(mrconvert.status, "available")
            self.assertEqual(mrconvert.details["detected_source"], "user setting")
            self.assertEqual(mrconvert.details["resolved"], (user_bin / "mrconvert").as_posix())

            written = write_environment_report(result, tmp_path / "report")
            profile = json.loads(written["profile"].read_text(encoding="utf-8"))
            self.assertEqual(profile["platform"], "Darwin")
            # The override is honored regardless of the host: when the test
            # itself runs on a Darwin host, the override and host platform
            # legitimately coincide, so only assert divergence when the host
            # is something else (the common CI case).
            if platform.system() != "Darwin":
                self.assertNotEqual(profile["platform"], profile["host_platform"])
            else:
                self.assertEqual(profile["platform"], profile["host_platform"])
            self.assertTrue(profile["portability_policy"]["revalidate_after_import"])

    def test_common_platform_paths_include_macos_and_windows_runtime_locations(self) -> None:
        mac_slicers = {path.as_posix() for path in _common_slicer_executables("Darwin")}
        win_slicers = {path.as_posix() for path in _common_slicer_executables("Windows")}
        mac_mrtrix = {path.as_posix() for path in _common_command_dirs("mrtrix", "Darwin")}
        win_mrtrix = {path.as_posix() for path in _common_command_dirs("mrtrix", "Windows")}
        win_fsl = {path.as_posix() for path in _common_command_dirs("fsl", "Windows")}
        mac_freesurfer = {path.as_posix() for path in _common_freesurfer_homes("Darwin")}
        win_freesurfer = {path.as_posix() for path in _common_freesurfer_homes("Windows")}

        self.assertIn("/Applications/Slicer.app/Contents/MacOS/Slicer", mac_slicers)
        self.assertIn("C:/Program Files/Slicer 5.10.0/Slicer.exe", win_slicers)
        self.assertIn("/Applications/MRtrix3.app/Contents/bin", mac_mrtrix)
        self.assertIn("C:/Program Files/MRtrix3/bin", win_mrtrix)
        self.assertIn("C:/Program Files/FSL/bin", win_fsl)
        self.assertIn("/Applications/FreeSurfer", mac_freesurfer)
        self.assertIn("C:/Program Files/FreeSurfer", win_freesurfer)

    def test_python_install_requirement_survives_default_python_assignment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("shared.environment._repo_checkout_roots", return_value=()), \
                mock.patch("shared.environment._common_checkout_roots", return_value=()):
            missing_python = Path(tmp) / "missing-python"
            result = run_environment_doctor(
                EnvironmentDoctorConfig(
                    targets=("bundles",),
                    repo_root=REPO_ROOT,
                    python_executable=missing_python,
                )
            )
            tract_querier = next(item for item in result.statuses if item.key == "python:tract_querier")
            self.assertEqual(
                tract_querier.details["install_requirement"],
                "git+https://github.com/demianw/tract_querier.git",
            )
            self.assertIn("git+https://github.com/demianw/tract_querier.git", result.missing_python_packages)

    def test_b10_wmql_git_pip_line_is_not_listed_when_the_checkout_passes(self) -> None:
        url = "git+https://github.com/demianw/tract_querier.git"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tract_querier"
            (root / "scripts").mkdir(parents=True)
            (root / "scripts" / "cli_tract_querier.py").write_text("# fixture\n")
            missing_python = Path(tmp) / "missing-python"
            with_root = run_environment_doctor(EnvironmentDoctorConfig(
                targets=("bundles",), repo_root=REPO_ROOT, python_executable=missing_python, tract_querier_root=root))
            by_key = {item.key: item for item in with_root.statuses}
            self.assertEqual(by_key["path:tract_querier_root"].status, "available")
            self.assertEqual(by_key["python:tract_querier"].status, "missing")
            self.assertNotIn(url, with_root.missing_python_packages)
            without_root = run_environment_doctor(EnvironmentDoctorConfig(
                targets=("bundles",), repo_root=REPO_ROOT, python_executable=missing_python,
                tract_querier_root=Path(tmp) / "absent"))
            self.assertEqual({item.key: item for item in without_root.statuses}["path:tract_querier_root"].status, "missing")
            self.assertIn(url, without_root.missing_python_packages)

    def test_freesurfer_home_is_discovered_from_local_software_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Resolve up front: on macOS `tempfile` returns a path under the
            # `/tmp` -> `/private/tmp` symlink, while the code under test
            # resolves user-supplied paths before reporting them.
            tmp_path = Path(tmp).resolve()
            freesurfer_home = self._make_freesurfer_home(tmp_path)
            old_home = os.environ.get("HOME")
            old_user = os.environ.get("USER")
            old_fs_home = os.environ.get("FREESURFER_HOME")
            old_slicer_fs_home = os.environ.get("SLICERDSPACE_FREESURFER_HOME")
            os.environ["HOME"] = tmp_path.as_posix()
            os.environ["USER"] = "slicerddsurfer-test-user"
            os.environ.pop("FREESURFER_HOME", None)
            os.environ.pop("SLICERDSPACE_FREESURFER_HOME", None)
            try:
                # Verify local discovery independently of /opt or PATH on this host.
                self.assertIn(freesurfer_home, _common_freesurfer_homes())
                from shutil import which
                def fixture_which(command, *args, **kwargs):
                    return None if command in {'recon-all', 'mri_surf2surf'} else which(command, *args, **kwargs)
                with mock.patch('shared.environment._common_freesurfer_homes', return_value=(freesurfer_home,)), \
                        mock.patch('shared.environment.shutil.which', side_effect=fixture_which):
                    result = run_environment_doctor(
                        EnvironmentDoctorConfig(
                            targets=("surface_postprocess",),
                            repo_root=REPO_ROOT,
                        )
                    )
            finally:
                if old_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = old_home
                if old_user is None:
                    os.environ.pop("USER", None)
                else:
                    os.environ["USER"] = old_user
                if old_fs_home is None:
                    os.environ.pop("FREESURFER_HOME", None)
                else:
                    os.environ["FREESURFER_HOME"] = old_fs_home
                if old_slicer_fs_home is None:
                    os.environ.pop("SLICERDSPACE_FREESURFER_HOME", None)
                else:
                    os.environ["SLICERDSPACE_FREESURFER_HOME"] = old_slicer_fs_home

            freesurfer_env = next(item for item in result.statuses if item.key == "env:freesurfer_home")
            surface_mapping = next(item for item in result.statuses if item.key == "command:mri_surf2surf")
            rtree = next(item for item in result.statuses if item.key == "python:rtree")
            self.assertEqual(freesurfer_env.status, "available")
            self.assertEqual(freesurfer_env.details["detected_source"], "common path")
            self.assertEqual(freesurfer_env.details["resolved"], freesurfer_home.as_posix())
            self.assertEqual(surface_mapping.status, "available")
            self.assertEqual(surface_mapping.details["detected_source"], "common path")
            self.assertTrue(surface_mapping.details["resolved"].startswith((freesurfer_home / "bin").as_posix()))
            self.assertTrue(rtree.required)
            self.assertEqual(rtree.details["package"], "rtree")

    def test_cli_dependency_config_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            subject_root = tmp_path / "subject"
            subject_root.mkdir()
            user_bin = self._make_mrtrix_bin(tmp_path)
            config_path = tmp_path / "deps.json"
            first = subprocess.run(
                [
                    sys.executable,
                    (REPO_ROOT / "run_subject_pipeline.py").as_posix(),
                    "--subject-root",
                    subject_root.as_posix(),
                    "--no-user-config",
                    "--targets",
                    "tractography",
                    "--doctor",
                    "--mrtrix-bin-dir",
                    user_bin.as_posix(),
                    "--save-dependency-config",
                    config_path.as_posix(),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertIn("Dependency config written", first.stderr)
            config = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(config["external_dependencies"]["mrtrix_bin_dir"], user_bin.as_posix())

            second = subprocess.run(
                [
                    sys.executable,
                    (REPO_ROOT / "run_subject_pipeline.py").as_posix(),
                    "--subject-root",
                    subject_root.as_posix(),
                    "--no-user-config",
                    "--targets",
                    "tractography",
                    "--doctor",
                    "--dependency-config",
                    config_path.as_posix(),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            payload = json.loads(second.stdout)
            mrconvert = next(
                item for item in payload["environment"]["dependencies"] if item["key"] == "command:mrconvert"
            )
            self.assertEqual(mrconvert["details"]["detected_source"], "user setting")

    def test_environment_doctor_resolves_conda_environment_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            expected_python = root / "envs" / "slicerdsurfer" / "bin" / "python"
            expected_python.parent.mkdir(parents=True)
            expected_python.write_text("", encoding="utf-8")
            conda_py = root / "conda_fake.py"
            conda_py.write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "assert sys.argv[1:4] == ['run', '-n', 'slicerdsurfer']\n"
                f"print({expected_python.as_posix()!r})\n",
                encoding="utf-8",
            )
            conda_py.chmod(0o755)
            if sys.platform == "win32":
                conda = root / "conda.cmd"
                conda.write_text(
                    "@echo off\r\n"
                    'if not "%~1"=="run" exit /b 1\r\n'
                    'if not "%~2"=="-n" exit /b 1\r\n'
                    'if not "%~3"=="slicerdsurfer" exit /b 1\r\n'
                    f"echo {expected_python.as_posix()}\r\n",
                    encoding="utf-8",
                )
            else:
                conda = conda_py

            result = run_environment_doctor(
                EnvironmentDoctorConfig(
                    targets=("validation",),
                    repo_root=REPO_ROOT,
                    python_environment="slicerdsurfer",
                    conda_executable=conda,
                )
            )

            self.assertEqual(result.python_executable, expected_python.as_posix())

    def test_cuda_probe_reports_timeout_status_instead_of_hanging(self) -> None:
        timeout_exc = subprocess.TimeoutExpired(cmd=["python", "-c", "..."], timeout=DEPENDENCY_PROBE_TIMEOUT_SECONDS)
        with mock.patch("shared.environment.subprocess.run", side_effect=timeout_exc) as mock_run:
            available, details = _check_cuda_device("cuda:0", None)

        self.assertFalse(available)
        self.assertIn("timed out", details["error"])
        self.assertEqual(mock_run.call_args.kwargs["timeout"], DEPENDENCY_PROBE_TIMEOUT_SECONDS)

    def test_python_package_probe_reports_timeout_status_instead_of_hanging(self) -> None:
        timeout_exc = subprocess.TimeoutExpired(cmd=["python", "-c", "..."], timeout=DEPENDENCY_PROBE_TIMEOUT_SECONDS)
        spec = DependencySpec(
            key="python:slow_package",
            kind="python",
            label="slow_package",
            required=True,
            targets=("validation",),
            python_import="slow_package",
            python_package="slow_package",
            python_executable=Path(sys.executable).with_name("external-python.exe"),
        )

        with mock.patch("shared.environment.subprocess.run", side_effect=timeout_exc) as mock_run:
            status = _check_spec(spec, "Linux")

        self.assertEqual(status.status, "missing")
        self.assertIn("timed out", status.details["error"])
        self.assertEqual(mock_run.call_args.kwargs["timeout"], DEPENDENCY_PROBE_TIMEOUT_SECONDS)


class ModelAssetIntegrityDoesNotAbortTheDoctorScanTest(unittest.TestCase):
    """A tampered model checkpoint must become one "missing" dependency item
    with an actionable note, not an exception that aborts build_dependency_specs()
    (and therefore run_environment_doctor()) before every other target's
    checks even run.
    """

    def setUp(self) -> None:
        import shared.model_assets as model_assets_module

        self.model_assets_module = model_assets_module
        self._cache_tmp = tempfile.TemporaryDirectory()
        cache_path = Path(self._cache_tmp.name) / "model_asset_sha256_cache.json"
        model_assets_module._SHA256_CACHE = None
        self._cache_path_patch = mock.patch.object(
            model_assets_module, "_sha256_cache_path", return_value=cache_path
        )
        self._cache_path_patch.start()
        self.addCleanup(self._cache_path_patch.stop)
        self.addCleanup(setattr, model_assets_module, "_SHA256_CACHE", None)
        self.addCleanup(self._cache_tmp.cleanup)

    def test_model_asset_spec_path_reports_failure_without_raising(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            user_root = tmp_path / "user-assets"
            repo_root = tmp_path / "repo"
            planted = user_root / "segmentation" / "weights" / "dti_axial.pt"
            planted.parent.mkdir(parents=True)
            planted.write_bytes(b"a planted, untrusted checkpoint")
            manifest_dir = repo_root / "models"
            manifest_dir.mkdir(parents=True)
            (manifest_dir / "assets_manifest.json").write_text(
                json.dumps({"asset_records": {"segmentation/weights/dti_axial.pt": {"sha256": "0" * 64}}}),
                encoding="utf-8",
            )
            config = EnvironmentDoctorConfig(targets=("segmentation",), repo_root=repo_root)

            with mock.patch.object(
                self.model_assets_module, "default_user_model_assets_root", return_value=user_root
            ):
                path, candidates, notes = _model_asset_spec_path(config, "segmentation/weights")

            self.assertFalse(path.exists())
            self.assertIn("Integrity check failed", notes)
            self.assertIn("re-download", notes)

    def test_model_asset_spec_path_names_a_bundled_copy_of_another_release_without_the_delete_advice(self) -> None:
        # Install test finding 4: an older base package under newer code. The bundled DDSurfer weights match their
        # own SHA256SUMS, not the manifest. The note must ask for the current files, not call the copy damaged.
        import hashlib

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            user_root = tmp_path / "user-assets"
            user_root.mkdir()
            repo_root = tmp_path / "repo"
            weights = repo_root / "bundled-model-assets" / "surface" / "weights"
            weights.mkdir(parents=True)
            (weights / "ddsurfer_lh_wm.pt").write_bytes(b"release 1 weights")
            (weights / "SHA256SUMS").write_text(
                hashlib.sha256(b"release 1 weights").hexdigest() + "  ddsurfer_lh_wm.pt\n", encoding="utf-8")
            manifest_dir = repo_root / "models"
            manifest_dir.mkdir(parents=True)
            (manifest_dir / "assets_manifest.json").write_text(json.dumps({"asset_records": {
                "surface/weights/ddsurfer_lh_wm.pt": {"sha256": hashlib.sha256(b"release 2 weights").hexdigest()},
            }}), encoding="utf-8")
            config = EnvironmentDoctorConfig(targets=("surface",), repo_root=repo_root)
            env = {key: value for key, value in os.environ.items()
                   if key not in (self.model_assets_module.MODEL_ASSETS_ENV,
                                  self.model_assets_module.BUNDLED_MODEL_ASSETS_ENV)}

            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
                self.model_assets_module, "default_user_model_assets_root", return_value=user_root
            ):
                path, candidates, notes = _model_asset_spec_path(config, "surface/weights/ddsurfer_lh_wm.pt")

            self.assertFalse(path.exists())
            self.assertEqual(candidates, ())
            self.assertIn("is from another release", notes)
            self.assertIn("Download the current model files", notes)
            self.assertNotIn("Integrity check failed", notes)
            self.assertNotIn("Delete the file", notes)

    def test_panel_hint_for_a_bundled_copy_of_another_release_asks_for_the_download(self) -> None:
        # Opus P1 (other-release message): the generic hint names "--profile core", which holds no surface file.
        # The Markdown notes report shows only the hint, and the panel card shows the notes and then a hint that
        # differs from them, so the hint must be the message itself.
        import hashlib

        from shared.environment import _install_hint, build_dependency_specs

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            user_root = tmp_path / "user-assets"
            user_root.mkdir()
            repo_root = tmp_path / "repo"
            weights = repo_root / "bundled-model-assets" / "surface" / "weights"
            weights.mkdir(parents=True)
            (weights / "ddsurfer_lh_wm.pt").write_bytes(b"release 1 weights")
            (weights / "SHA256SUMS").write_text(
                hashlib.sha256(b"release 1 weights").hexdigest() + "  ddsurfer_lh_wm.pt\n", encoding="utf-8")
            manifest_dir = repo_root / "models"
            manifest_dir.mkdir(parents=True)
            (manifest_dir / "assets_manifest.json").write_text(json.dumps({"asset_records": {
                "surface/weights/ddsurfer_lh_wm.pt": {"sha256": hashlib.sha256(b"release 2 weights").hexdigest()},
            }}), encoding="utf-8")
            env = {key: value for key, value in os.environ.items()
                   if key not in (self.model_assets_module.MODEL_ASSETS_ENV,
                                  self.model_assets_module.BUNDLED_MODEL_ASSETS_ENV)}

            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
                self.model_assets_module, "default_user_model_assets_root", return_value=user_root
            ):
                specs = build_dependency_specs(EnvironmentDoctorConfig(targets=("surface",), repo_root=repo_root))

            spec = next(item for item in specs if item.key.endswith("ddsurfer_lh_wm_pt"))
            hint = _install_hint(spec, "Darwin")
            self.assertIn("is from another release", hint)
            self.assertIn("Download the current model files", hint)
            self.assertNotIn("--profile core", hint)

    def test_build_dependency_specs_completes_and_reports_the_blocker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            user_root = tmp_path / "user-assets"
            repo_root = tmp_path / "repo"
            planted = user_root / "segmentation" / "weights" / "dti_axial.pt"
            planted.parent.mkdir(parents=True)
            planted.write_bytes(b"a planted, untrusted checkpoint")
            manifest_dir = repo_root / "models"
            manifest_dir.mkdir(parents=True)
            (manifest_dir / "assets_manifest.json").write_text(
                json.dumps({"asset_records": {"segmentation/weights/dti_axial.pt": {"sha256": "0" * 64}}}),
                encoding="utf-8",
            )
            config = EnvironmentDoctorConfig(targets=("segmentation",), repo_root=repo_root)

            with mock.patch.object(
                self.model_assets_module, "default_user_model_assets_root", return_value=user_root
            ):
                # Must not raise ModelAssetIntegrityError.
                specs = build_dependency_specs(config)

            ddseg_spec = next(spec for spec in specs if spec.key == "path:ddseg_weights")
            self.assertIn("Integrity check failed", ddseg_spec.notes)
            status = _check_spec(ddseg_spec, "Linux")
            self.assertEqual(status.status, "missing")
            self.assertIn("Integrity check failed", status.details["notes"])

    def test_cuda_probe_is_cached_across_auto_device_targets_in_one_doctor_scan(self) -> None:
        from types import SimpleNamespace
        from shared.environment import run_environment_doctor

        self.assertGreaterEqual(DEPENDENCY_PROBE_TIMEOUT_SECONDS, 90)
        cuda_probe_calls = []

        def fake_run(cmd, *args, **kwargs):
            code = cmd[2] if len(cmd) > 2 else ""
            if "torch.cuda.is_available" in code:
                cuda_probe_calls.append((cmd, kwargs.get("timeout")))
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps(
                        {
                            "torch_importable": True,
                            "cuda_available": False,
                            "device_count": 0,
                            "torch_version": "2.2.2",
                            "error": None,
                        }
                    ),
                    stderr="",
                )
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            config = EnvironmentDoctorConfig(
                targets=("segmentation", "surface", "tractcloud"),
                repo_root=Path(tmp),
                ddseg_device="auto",
                surface_device="auto",
                tractcloud_device="auto",
                python_executable=Path(sys.executable),
                tractcloud_python_executable=Path(sys.executable),
            )
            with mock.patch("shared.environment.subprocess.run", side_effect=fake_run):
                result = run_environment_doctor(config)

        self.assertEqual(len(cuda_probe_calls), 1, cuda_probe_calls)
        device_statuses = [s for s in result.statuses if s.kind == "device"]
        self.assertEqual(len(device_statuses), 3)
        self.assertTrue(
            all(s.status == "available" and s.details.get("resolved_device") == "cpu" for s in device_statuses),
            [(s.key, s.status, s.details) for s in device_statuses],
        )

    def test_mps_probe_reuses_single_doctor_cache_for_auto_and_explicit_mps(self) -> None:
        from types import SimpleNamespace
        from shared.environment import run_environment_doctor

        probe_calls = []

        def fake_run(cmd, *args, **kwargs):
            code = cmd[2] if len(cmd) > 2 else ""
            if "torch.cuda.is_available" in code:
                probe_calls.append(cmd)
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps(
                        {
                            "torch_importable": True,
                            "cuda_available": False,
                            "device_count": 0,
                            "mps_available": True,
                            "torch_version": "2.2.2",
                            "error": None,
                        }
                    ),
                    stderr="",
                )
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            config = EnvironmentDoctorConfig(
                targets=("segmentation", "surface"),
                repo_root=Path(tmp),
                ddseg_device="auto",
                surface_device="mps",
                python_executable=Path(sys.executable),
            )
            with mock.patch("shared.environment.subprocess.run", side_effect=fake_run):
                result = run_environment_doctor(config)

        self.assertEqual(len(probe_calls), 1, probe_calls)
        by_key = {s.key: s for s in result.statuses if s.kind == "device"}
        self.assertEqual(by_key["device:segmentation:auto"].status, "available")
        self.assertEqual(by_key["device:segmentation:auto"].details.get("resolved_device"), "mps")
        self.assertEqual(by_key["device:surface:mps"].status, "available")
        self.assertEqual(by_key["device:surface:mps"].details.get("detected_source"), "MPS runtime")


if __name__ == "__main__":
    unittest.main()
