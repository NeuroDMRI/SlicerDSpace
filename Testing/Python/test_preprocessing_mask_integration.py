"""Selected-mask integration using small NIfTI images and external test tools."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

import nibabel as nib
import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from preprocessing import DwiPreprocessingConfig, run_dwi_preprocessing
from shared.brain_mask import validate_brain_mask
from shared.validation import InputValidationConfig, validate_subject_inputs
from test_preprocessing_pipeline import _write_fake_backend, _write_fake_command, _write_nifti_subject


# The pnl_cnn backend runs [PythonSlicer, shared/pnl_mask_native.py, ...] (T2 A1/A7). The tests put a fake
# PythonSlicer in place of Slicer's interpreter; it ignores the module path and writes a fixed mask.
_FAKE_PYTHONSLICER: list[Path] = []
_RESOLVER = mock.patch("shared.brain_mask._pnl_native_python",
                       side_effect=lambda: _FAKE_PYTHONSLICER[-1] if _FAKE_PYTHONSLICER else None)


def setUpModule():
    _RESOLVER.start()


def tearDownModule():
    _RESOLVER.stop()


def _pnl_options(root: Path) -> dict:
    models = root / "pnl models"
    models.mkdir()
    (models / "weights.json").write_text("{}")
    nib.save(nib.Nifti1Image(np.ones((5, 5, 5), np.float32), np.eye(4)), models / "IITmean_b0_256.nii.gz")
    for view in ("sagittal", "coronal", "axial"):
        (models / f"{view}.pt").write_text("test weights")
    # Windows: the fake is PythonSlicer.cmd, which the product treats as an external Python (no PYTHONPATH).
    python = _write_fake_with_test_imports(
        root / "slicer bin" / "PythonSlicer",
        "import json, pathlib, sys\n"
        "import nibabel as nib\n"
        "import numpy as np\n"
        "assert pathlib.Path(sys.argv[1]).name == 'pnl_mask_native.py'\n"
        "baseline = pathlib.Path(sys.argv[sys.argv.index('--input') + 1])\n"
        "image = nib.load(baseline)\n"
        "mask = np.zeros(image.shape, dtype=np.uint8)\n"
        "mask[1:4, 1:4, 1:4] = 1\n"
        "output = pathlib.Path(sys.argv[sys.argv.index('--output') + 1])\n"
        "nib.save(nib.Nifti1Image(mask, image.affine), output)\n"
        "record = pathlib.Path(sys.argv[sys.argv.index('--record') + 1])\n"
        "record.write_text(json.dumps({'requested': 'cpu', 'resolved': 'cpu', 'route': 'native-sitk'}))\n"
        f"with pathlib.Path({str(root / 'pnl_calls.jsonl')!r}).open('a') as stream:\n"
        "    stream.write(json.dumps({'b0_mean': float(image.get_fdata().mean()), 'affine': image.affine.tolist()}) + '\\n')\n"
        "print('test PNL inference completed')\n",
    )
    _FAKE_PYTHONSLICER[:] = [python]
    return {
        "brain_mask_backend": "pnl_cnn",
        # The fake PythonSlicer is the native route's interpreter. Route "auto" is "managed" on Linux (SC-1a),
        # which needs the conda runner and ANTs, so the route is pinned to keep the tests host-independent.
        "pnl_mask_route": "native",
        "brain_mask_device": "cpu",
        "pnl_mask_model_dir": models,
    }


def _write_fake_with_test_imports(path: Path, body: str) -> Path:
    """A fake command whose body may import the test process's packages (nibabel, numpy).

    The product runs dwifslpreproc with ``managed_tool_environment``, which removes PYTHONPATH on purpose. The
    CI job installs nibabel only into a folder on PYTHONPATH, so the fake must get the test process's import
    path from the script itself. The entries are appended, so the child's own site-packages keep priority.
    """
    paths = [entry for entry in sys.path if isinstance(entry, str) and entry]
    prelude = f"import sys\nsys.path.extend(p for p in {paths!r} if p not in sys.path)\n"
    return _write_fake_command(path, prelude + body)


def _shifted_dwifslpreproc(bin_dir: Path) -> None:
    """A dwifslpreproc stand-in that moves the corrected image by 2 mm, as a motion/eddy correction can."""
    _write_fake_with_test_imports(
        bin_dir / "dwifslpreproc",
        """
import pathlib, shutil, sys
import nibabel as nib
image = nib.load(sys.argv[1])
affine = image.affine.copy()
affine[0, 3] += 2.0
nib.save(nib.Nifti1Image(image.get_fdata() + 4, affine), sys.argv[2])
idx = sys.argv.index('-export_grad_fsl')
pathlib.Path(sys.argv[idx + 1]).write_text('0 1 0\\n0 0 1\\n0 0 0\\n')
pathlib.Path(sys.argv[idx + 2]).write_text('0 1000 1000\\n')
""",
    )


def _config(subject: Path, bin_dir: Path, **options) -> DwiPreprocessingConfig:
    # W2a (D1): one route. The Gibbs step is skipped here only to keep the test fast; the route test covers it.
    return DwiPreprocessingConfig(
        subject_id="100307", input_root=subject, execute=True,
        mrtrix_bin_dir=bin_dir, fsl_bin_dir=bin_dir,
        dipy_run_gibbs=False,
        **options,
    )


class PreprocessingMaskIntegrationTest(unittest.TestCase):
    def test_pnl_options_select_the_native_route_on_every_host(self):
        """The fake PythonSlicer serves only the native route; route ``auto`` is ``managed`` on Linux (SC-1a).

        Ubuntu CI (stock Slicer, no bundled pnl_cnn_torch weights) resolved ``auto`` to ``managed`` and reported
        pnl_mask_python, pnl_mask_script and the ANTs tools missing, so the test options must pin the route.
        """
        from preprocessing.pipeline import _brain_mask_config
        from shared.brain_mask import inspect_brain_mask_backend

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("shared.brain_mask._has_bundled_native_pnl_assets", return_value=False):
            root = Path(tmp)
            config = _config(_write_nifti_subject(root), root / "bin", **_pnl_options(root))
            for system in ("Linux", "Darwin", "Windows"):
                with self.subTest(system=system):
                    inspection = inspect_brain_mask_backend(_brain_mask_config(config), system=system)
                    self.assertEqual(inspection["pnl_route_resolved"], "native")
                    self.assertTrue(inspection["available"], inspection["missing_required"])

    def test_planning_and_skip_never_generate_a_missing_mask(self):
        for skip in (False, True):
            with self.subTest(skip=skip), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                subject = _write_nifti_subject(root)
                canonical = subject / "input/nodif_brain_mask.nii.gz"
                canonical.unlink()
                bin_dir = root / "bin"
                _write_fake_backend(bin_dir)
                config = replace(_config(subject, bin_dir), execute=False, skip=skip)
                with mock.patch("shared.pipeline.generate_brain_mask") as raw_generator, \
                        mock.patch("preprocessing.pipeline.generate_brain_mask") as final_generator, \
                        mock.patch("preprocessing.pipeline._execute_preprocessing_backend") as executor:
                    result = run_dwi_preprocessing(config)
                raw_generator.assert_not_called()
                final_generator.assert_not_called()
                executor.assert_not_called()
                self.assertFalse(canonical.exists())
                self.assertEqual(result.status, "skipped" if skip else "planned")
                manifest = json.loads(result.manifest_path.read_text())
                self.assertEqual(manifest["brain_mask_backend"]["backend"], "pnl_cnn")
                self.assertFalse(manifest["brain_mask_backend"]["available"])

    def test_pnl_runs_once_on_corrected_dwi_and_refreshes_only_mask(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subject = _write_nifti_subject(root)
            bin_dir = root / "bin"
            _write_fake_backend(bin_dir)
            canonical = subject / "input/nodif_brain_mask.nii.gz"
            original_mask = canonical.read_bytes()
            original_dwi = (subject / "input/data.nii.gz").read_bytes()
            config = _config(subject, bin_dir, **_pnl_options(root))
            log = []
            result = run_dwi_preprocessing(config, log=log.append)
            self.assertTrue(any("test PNL inference completed" in line for line in log))
            calls = root / "pnl_calls.jsonl"
            call_records = [json.loads(line) for line in calls.read_text().splitlines()]
            self.assertEqual(len(call_records), 1)
            final_image = nib.load(result.final_dwi_path)
            self.assertAlmostEqual(call_records[0]["b0_mean"], float(final_image.get_fdata()[..., 0].mean()), places=4)
            np.testing.assert_allclose(call_records[0]["affine"], final_image.affine)
            qc = json.loads(result.qc_path.read_text())
            self.assertEqual(qc["brain_mask_backend"]["backend"], "pnl_cnn")
            self.assertTrue(qc["brain_mask_qc"]["geometry_pass"])
            self.assertEqual(qc["brain_mask_qc"]["brain_voxels"], 27)
            self.assertEqual(qc["mask_generation"]["source"], result.final_dwi_path.as_posix())
            signature = qc["mask_generation"]["signature"]
            self.assertEqual([record["path"] for record in signature["inputs"]], [
                str(result.final_dwi_path.resolve()), str(result.final_bval_path.resolve()),
                str(result.final_bvec_path.resolve()),
            ])
            manifest = json.loads(result.manifest_path.read_text())
            self.assertFalse(any(Path(record["argv"][0]).name == "dwi2mask" for record in manifest["commands"]))
            self.assertFalse(result.final_dwi_path.with_name("mask_calls.txt").exists())
            core_stat = result.final_dwi_path.stat().st_mtime_ns
            with mock.patch("preprocessing.pipeline._execute_preprocessing_backend", side_effect=AssertionError("core rerun")):
                self.assertEqual(run_dwi_preprocessing(config).status, "cached")
                self.assertEqual(len(calls.read_text().splitlines()), 1)
                result.final_mask_path.unlink()
                refreshed = run_dwi_preprocessing(config)
            self.assertEqual(refreshed.status, "cached")
            self.assertEqual(len(calls.read_text().splitlines()), 2)
            self.assertEqual(refreshed.final_dwi_path.stat().st_mtime_ns, core_stat)
            refreshed_qc = json.loads(refreshed.qc_path.read_text())
            self.assertEqual(refreshed_qc["mask_refresh_status"], "regenerated_from_corrected_dwi")
            self.assertEqual(canonical.read_bytes(), original_mask)
            self.assertEqual((subject / "input/data.nii.gz").read_bytes(), original_dwi)

    def test_missing_raw_mask_is_generated_only_in_final_space(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subject = _write_nifti_subject(root)
            canonical = subject / "input/nodif_brain_mask.nii.gz"
            canonical.unlink()
            bin_dir = root / "bin"
            _write_fake_backend(bin_dir)
            config = _config(subject, bin_dir, **_pnl_options(root))
            result = run_dwi_preprocessing(config)
            self.assertFalse(canonical.exists())
            self.assertTrue(validate_brain_mask(result.final_dwi_path, result.final_mask_path)["geometry_pass"])
            self.assertEqual(len((root / "pnl_calls.jsonl").read_text().splitlines()), 1)

    def test_provided_mask_is_copied_after_motion_with_review_warning_and_cached(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subject = _write_nifti_subject(root)
            bin_dir = root / "bin"
            _write_fake_backend(bin_dir)
            canonical = subject / "input/nodif_brain_mask.nii.gz"
            original = canonical.read_bytes()
            config = _config(subject, bin_dir, brain_mask_backend="provided")
            with mock.patch("preprocessing.pipeline.generate_brain_mask") as generator:
                result = run_dwi_preprocessing(config)
                self.assertEqual(run_dwi_preprocessing(config).status, "cached")
            generator.assert_not_called()
            self.assertFalse(result.final_mask_path.is_symlink())
            self.assertEqual(result.final_mask_path.read_bytes(), original)
            qc = json.loads(result.qc_path.read_text())
            self.assertTrue(qc["mask_generation"]["motion_applied"])
            self.assertTrue(qc["mask_generation"]["human_review_required"])
            self.assertTrue(any("human review" in warning and "motion correction" in warning for warning in qc["warnings"]))
            self.assertTrue(qc["brain_mask_qc"]["geometry_pass"])
            self.assertEqual(qc["mask_refresh_status"], "not_needed")
            result.final_mask_path.unlink()
            with mock.patch("preprocessing.pipeline._execute_preprocessing_backend", side_effect=AssertionError("core rerun")):
                self.assertEqual(run_dwi_preprocessing(config).status, "cached")
            self.assertEqual(canonical.read_bytes(), original)
            self.assertEqual(json.loads(result.qc_path.read_text())["mask_refresh_status"], "copied_from_input")

    def test_provided_mask_mismatching_corrected_geometry_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subject = _write_nifti_subject(root)
            canonical = subject / "input/nodif_brain_mask.nii.gz"
            original = canonical.read_bytes()
            bin_dir = root / "bin"
            _write_fake_backend(bin_dir)
            _shifted_dwifslpreproc(bin_dir)
            config = _config(subject, bin_dir, brain_mask_backend="provided")
            with self.assertRaisesRegex(ValueError, "native 3D voxel grid"):
                run_dwi_preprocessing(config)
            self.assertEqual(canonical.read_bytes(), original)
            qc = json.loads((subject / "preprocessed/05_qc/100307_preproc_qc.json").read_text())
            self.assertEqual(qc["status"], "failed")

    def test_fake_correction_imports_a_package_reachable_only_through_pythonpath(self):
        """CI condition (M7): the test packages are on PYTHONPATH only, and the tool environment removes it."""
        import subprocess
        from shared.external_process import managed_tool_environment

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            site = root / "test site"
            site.mkdir()
            (site / "m7_ci_only_package.py").write_text("VALUE = 7\n")
            bin_dir = root / "bin"
            bin_dir.mkdir()
            with mock.patch.dict("os.environ", {"PYTHONPATH": str(site)}), \
                    mock.patch.object(sys, "path", [*sys.path, str(site)]):
                fake = _write_fake_with_test_imports(
                    bin_dir / "dwifslpreproc", "import m7_ci_only_package\nprint(m7_ci_only_package.VALUE)\n")
                env = managed_tool_environment(mrtrix_bin_dir=bin_dir, fsl_bin_dir=bin_dir)
            self.assertNotIn("PYTHONPATH", env)
            result = subprocess.run([str(fake)], env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(result.stdout.strip(), "7")

    def test_fake_pythonslicer_carries_the_test_import_path(self):
        """Windows CI: the fake is ``PythonSlicer.cmd``, a name that ``is_slicer_python`` rejects.

        The product then removes PYTHONPATH from the child (``external_python_environment``) and the fake's
        ``import nibabel`` failed (run 46246407403). The fake must be written like the dwifslpreproc fakes (M7).
        """
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch(f"{__name__}._write_fake_with_test_imports", wraps=_write_fake_with_test_imports) as spy:
            _pnl_options(Path(tmp))
        self.assertEqual([call.args[0].name for call in spy.call_args_list], ["PythonSlicer"])

    def test_provided_missing_mask_fails_without_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subject = _write_nifti_subject(root)
            canonical = subject / "input/nodif_brain_mask.nii.gz"
            canonical.unlink()
            bin_dir = root / "bin"
            _write_fake_backend(bin_dir)
            config = _config(subject, bin_dir, brain_mask_backend="provided")
            with mock.patch("preprocessing.pipeline.generate_brain_mask") as generator, \
                    self.assertRaisesRegex(FileNotFoundError, "provided.*supplied mask"):
                run_dwi_preprocessing(config)
            generator.assert_not_called()
            self.assertFalse(canonical.exists())

    def test_w5_mask_step_runs_pnl_cnn_unless_provided_and_refuses_removed_backends(self):
        """W5 (D1/D2): the final mask is made by PNL CNN, or copied when provided. A removed backend never runs."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subject = _write_nifti_subject(root)
            bin_dir = root / "bin"
            _write_fake_backend(bin_dir)
            options = _pnl_options(root)
            options.pop("brain_mask_backend")  # the default selection is the PNL CNN
            result = run_dwi_preprocessing(_config(subject, bin_dir, **options))
            qc = json.loads(result.qc_path.read_text())
            self.assertEqual(qc["mask_generation"]["backend"], "pnl_cnn")
            self.assertEqual(qc["mask_generation"]["method"], "pnl_cnn_corrected_dwi")
            self.assertEqual(len((root / "pnl_calls.jsonl").read_text().splitlines()), 1)
            self.assertFalse(result.final_dwi_path.with_name("mask_calls.txt").exists())
        for removed in ("synthstrip", "mrtrix", "dipy"):
            with self.subTest(removed=removed), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                subject = _write_nifti_subject(root)
                bin_dir = root / "bin"
                _write_fake_backend(bin_dir)
                config = _config(subject, bin_dir, brain_mask_backend=removed)
                with self.assertRaisesRegex(ValueError, "pnl_cnn.*provided"):
                    run_dwi_preprocessing(config)
                self.assertFalse((subject / "preprocessed/mask_calls.txt").exists())

    def test_unavailable_selected_backend_never_falls_back_to_mrtrix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subject = _write_nifti_subject(root)
            bin_dir = root / "bin"
            _write_fake_backend(bin_dir)
            config = _config(subject, bin_dir)
            with self.assertRaisesRegex(FileNotFoundError, "pnl_cnn unavailable"):
                run_dwi_preprocessing(config)
            self.assertFalse((subject / "preprocessed/mask_calls.txt").exists())
            qc = json.loads((subject / "preprocessed/05_qc/100307_preproc_qc.json").read_text())
            self.assertEqual(qc["status"], "failed")
            self.assertEqual(qc["brain_mask_backend"]["backend"], "pnl_cnn")

    def test_mask_backend_tools_resources_and_options_invalidate_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subject = _write_nifti_subject(root)
            bin_dir = root / "bin"
            _write_fake_backend(bin_dir)
            config = _config(subject, bin_dir, **_pnl_options(root))
            result = run_dwi_preprocessing(config)
            initial_key = json.loads(result.manifest_path.read_text())["cache_key"]["brain_mask"]
            changes = (
                replace(config, b0_threshold=25),
                replace(config, brain_mask_backend="provided"),
            )
            for settings in changes:
                with self.subTest(settings=settings):
                    result = run_dwi_preprocessing(settings)
                    self.assertEqual(result.status, "completed")
                    self.assertNotEqual(json.loads(result.manifest_path.read_text())["cache_key"]["brain_mask"], initial_key)
            result = run_dwi_preprocessing(config)
            # A-O5: each change below must be the only reason for a rerun, so first show that nothing changed means reuse.
            self.assertEqual(run_dwi_preprocessing(config).status, "cached")
            python = _FAKE_PYTHONSLICER[-1]
            python.write_text(python.read_text() + "\n# interpreter changed\n")
            # Non-scientific interpreter binary edits do not invalidate scientific mask cache;
            # changing model weights strictly invalidates and forces recomputation.
            self.assertEqual(run_dwi_preprocessing(config).status, "cached")
            (config.pnl_mask_model_dir / "axial.pt").write_text("different test weights")
            self.assertEqual(run_dwi_preprocessing(config).status, "completed")
            self.assertEqual(run_dwi_preprocessing(config).status, "cached")

    def test_b12_native_mask_part_of_the_preprocessing_key_ignores_threads(self):
        """B12 (M-A2): native route, SLICERDSPACE_STAGE_CPUS 1 vs 8 gives one mask key; managed differs; device differs."""
        from preprocessing.pipeline import _brain_mask_cache_key
        from shared.brain_mask import inspect_brain_mask_backend
        from preprocessing.pipeline import _brain_mask_config

        def mask_key(config, cpus):
            with mock.patch.dict("os.environ", {"SLICERDSPACE_STAGE_CPUS": str(cpus)}):
                return _brain_mask_cache_key(config, inspect_brain_mask_backend(_brain_mask_config(config)))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subject = _write_nifti_subject(root)
            native = _config(subject, root, **_pnl_options(root))
            self.assertEqual(native.pnl_mask_route, "native")
            self.assertEqual(mask_key(native, 1), mask_key(native, 8))
            self.assertEqual(mask_key(replace(native, eddy_threads=2), 1), mask_key(replace(native, eddy_threads=8), 1))
            self.assertNotEqual(mask_key(native, 1), mask_key(replace(native, brain_mask_device="cuda"), 1))
            managed = replace(native, pnl_mask_route="managed")
            first = json.dumps(mask_key(replace(managed, eddy_threads=2), 1), sort_keys=True, default=str)
            second = json.dumps(mask_key(replace(managed, eddy_threads=8), 1), sort_keys=True, default=str)
            self.assertNotEqual(first, second)

    def test_cached_invalid_mask_is_not_silently_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subject = _write_nifti_subject(root)
            bin_dir = root / "bin"
            _write_fake_backend(bin_dir)
            config = _config(subject, bin_dir, brain_mask_backend="provided")
            result = run_dwi_preprocessing(config)
            nib.save(nib.Nifti1Image(np.zeros((5, 5, 5), np.uint8), np.eye(4)), result.final_mask_path)
            with self.assertRaisesRegex(ValueError, "binary and nonempty"):
                run_dwi_preprocessing(config)


class ValidationMaskIntegrationTest(unittest.TestCase):
    def test_validation_generates_selected_pnl_mask_with_selection_and_qc_metrics(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subject = _write_nifti_subject(root)
            (subject / "input/nodif_brain_mask.nii.gz").unlink()
            result = validate_subject_inputs(InputValidationConfig(
                subject_id="100307", input_root=subject, dependency_groups=(), **_pnl_options(root),
            ))
            self.assertTrue(result.passed, result.messages)
            self.assertEqual(result.metrics["brain_mask_selection"]["backend"], "pnl_cnn")
            self.assertTrue(result.metrics["brain_mask_qc"]["geometry_pass"])
            self.assertEqual(result.metrics["brain_mask_qc"]["brain_voxels"], 27)
            self.assertEqual(len((root / "pnl_calls.jsonl").read_text().splitlines()), 1)

    def test_validation_selected_backend_failure_does_not_mention_other_backend(self):
        for backend in ("pnl_cnn", "provided"):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                subject = _write_nifti_subject(root)
                (subject / "input/nodif_brain_mask.nii.gz").unlink()
                result = validate_subject_inputs(InputValidationConfig(
                    subject_id="100307", input_root=subject, dependency_groups=(),
                    brain_mask_backend=backend, write_report=False,
                ))
                self.assertFalse(result.passed)
                errors = [issue.message for issue in result.messages if "selected backend" in issue.message]
                self.assertEqual(len(errors), 1)
                self.assertIn(backend, errors[0])
                self.assertNotIn("MRtrix", errors[0])
                self.assertEqual(result.metrics["brain_mask_qc"]["status"], "not_run")

    def test_validation_retains_supplied_mask_without_requiring_selected_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subject = _write_nifti_subject(root)
            mask = subject / "input/nodif_brain_mask.nii.gz"
            original = mask.read_bytes()
            with mock.patch("shared.pipeline.generate_brain_mask") as generator:
                result = validate_subject_inputs(InputValidationConfig(
                    subject_id="100307", input_root=subject, dependency_groups=(), write_report=False,
                ))
            generator.assert_not_called()
            self.assertTrue(result.passed, result.messages)
            self.assertFalse(result.metrics["brain_mask_backend"]["available"])
            self.assertTrue(result.metrics["brain_mask_qc"]["geometry_pass"])
            self.assertEqual(mask.read_bytes(), original)

    def test_validation_rejects_invalid_supplied_mask_geometry_and_content(self):
        invalid_masks = (
            (np.ones((4, 5, 5), np.uint8), np.eye(4)),
            (np.ones((5, 5, 5), np.uint8), np.diag([2, 2, 2, 1])),
            (np.zeros((5, 5, 5), np.uint8), np.eye(4)),
            (np.full((5, 5, 5), 0.5, np.float32), np.eye(4)),
            (np.full((5, 5, 5), np.nan, np.float32), np.eye(4)),
        )
        for data, affine in invalid_masks:
            with self.subTest(shape=data.shape, value=data.flat[0]), tempfile.TemporaryDirectory() as tmp:
                subject = _write_nifti_subject(Path(tmp))
                nib.save(nib.Nifti1Image(data, affine), subject / "input/nodif_brain_mask.nii.gz")
                result = validate_subject_inputs(InputValidationConfig(
                    subject_id="100307", input_root=subject, dependency_groups=(),
                    brain_mask_backend="provided", write_report=False,
                ))
                self.assertFalse(result.passed)
                self.assertFalse(result.metrics["brain_mask_qc"]["valid"])
                self.assertTrue(any("provided" in issue.message and issue.category == "brain_mask" for issue in result.messages))

    def test_module_logic_forwards_plain_brain_mask_settings(self):
        from preprocessing.module_logic import PreprocessingLogicMixin

        logic = PreprocessingLogicMixin()
        logic.log = mock.Mock()
        expected = mock.Mock()
        expected.final_dwi_path.is_file.return_value = False
        with mock.patch("preprocessing.module_logic.run_dwi_preprocessing", return_value=expected) as runner:
            actual = logic.runDwiPreprocessingPipeline(
                subject_id="100307", input_root=Path("/subject"), brain_mask_backend="provided",
                pnl_mask_python=Path("/python"), pnl_mask_script=Path("/script"),
                pnl_mask_model_dir=Path("/models"), pnl_mask_ants_bin_dir=Path("/ants"),
            )
        self.assertIs(actual, expected)
        config = runner.call_args.args[0]
        self.assertEqual(config.brain_mask_backend, "provided")
        self.assertEqual(config.pnl_mask_python, Path("/python"))
        self.assertEqual(config.pnl_mask_script, Path("/script"))
        self.assertEqual(config.pnl_mask_model_dir, Path("/models"))
        self.assertEqual(config.pnl_mask_ants_bin_dir, Path("/ants"))


if __name__ == "__main__":
    unittest.main()
