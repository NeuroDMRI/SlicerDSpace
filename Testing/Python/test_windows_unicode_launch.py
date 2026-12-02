"""Exercise the Windows launcher boundary with harmless child processes."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from shared.external_process import find_pythonslicer, python_tool_environment


@unittest.skipUnless(sys.platform == "win32", "requires the Windows Slicer launcher")
class WindowsUnicodeLaunchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        candidate = Path(sys.executable).resolve().parent.parent
        if (candidate / "Slicer.exe").is_file():
            cls.slicer_home = candidate
        else:
            cls.slicer_home = Path(os.environ.get("LOCALAPPDATA", "")) / "slicer.org" / "Slicer 5.10.0"
        cls.launcher = find_pythonslicer(cls.slicer_home)
        if cls.launcher is None or not (cls.slicer_home / "Slicer.exe").is_file():
            raise unittest.SkipTest("an installed Windows Slicer was not found")

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="dspace-unicode-launch-")
        self.addCleanup(temp.cleanup)
        # The product resolves paths: Windows long names (runneradmin), not the 8.3 TEMP form (RUNNER~1).
        self.root = Path(temp.name).resolve() / "受试者 数据"
        self.root.mkdir()
        utf8 = patch.dict(os.environ, {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})
        utf8.start()
        self.addCleanup(utf8.stop)

    def test_surface_and_mask_children_read_the_exact_path(self):
        from anatomy.surface.backend_bridge import run_backend
        from shared.brain_mask import _run

        target = self.root / "输入.txt"
        target.write_text("data", encoding="utf-8")
        helper = self.root / "读取输入.py"
        helper.write_text(
            "import json, sys\n"
            "from pathlib import Path\n"
            "print(json.dumps([sys.argv[1], Path(sys.argv[1]).read_text(encoding='utf-8')]))\n",
            encoding="utf-8",
        )
        expected = [str(target), "data"]

        surface_log = []
        run_backend([helper, target], python_bin=self.launcher, log=surface_log.append)
        surface_line = next(line for line in surface_log if line.startswith('["'))
        self.assertEqual(json.loads(surface_line), expected)

        mask_output = _run(
            [str(self.launcher), str(helper), str(target)],
            python_tool_environment(self.launcher),
            None,
        )
        self.assertEqual(json.loads(mask_output.splitlines()[-1]), expected)

    def test_ddseg_standalone_child_retains_unicode_paths(self):
        from anatomy.segmentation.module_logic import SegmentationLogicMixin

        class TestLogic(SegmentationLogicMixin):
            def __init__(self, root):
                self.segmentation_dir = root
                self.lines = []

            def _ensure_ddseg_on_path(self):
                pass

            def _resolve_optional_output_dir(self, path, **kwargs):
                return path

            def log(self, message):
                self.lines.append(message)

        (self.root / "run_ddseg.py").write_text(
            "import json,sys; print(json.dumps(sys.argv[1:]))\n", encoding="utf-8"
        )
        mask = self.root / "掩膜.nii.gz"
        logic = TestLogic(self.root)
        with patch("anatomy.segmentation.module_logic.resolve_pythonslicer_executable", return_value=str(self.launcher)):
            logic.runDDSegPipeline(
                mask_path=mask,
                dwi_path=self.root / "dwi.nii.gz",
                bval_path=self.root / "dwi.bval",
                bvec_path=self.root / "dwi.bvec",
                output_dir=self.root,
                weights_dir=self.root,
                device="cpu",
            )
        line = next(item for item in logic.lines if item.startswith('[DDSeg] ["'))
        args = json.loads(line.removeprefix("[DDSeg] "))
        self.assertEqual(args[args.index("--mask") + 1], mask.as_posix())

    def test_tractcloud_command_reads_unicode_paths_in_main_module(self):
        from tractography import tractcloud

        tractogram = self.root / "追踪.vtk"
        tractogram.write_text("test", encoding="utf-8")
        receipt = self.root / "argv.json"
        config = tractcloud.TractCloudConfig(
            subject_id="fixture",
            input_tractography=tractogram,
            output_dir=self.root / "分束",
            python_executable=self.launcher,
            data_dir=self.root,
            execute=True,
        )
        bootstrap = (
            "import json, os, sys; from pathlib import Path; "
            "track = sys.argv[sys.argv.index('--input') + 1]; "
            "from __main__ import track; "
            "Path(os.environ['DSPACE_TEST_RECEIPT']).write_text(json.dumps([track, Path(track).read_text()]))"
        )
        backend = {"available": True, "python_executable": str(self.launcher), "source": {}}
        with (
            patch.object(tractcloud, "inspect_tractcloud_backend", return_value=backend),
            patch.object(tractcloud, "TRACTCLOUD_COMPAT_BOOTSTRAP", bootstrap),
            patch.object(tractcloud, "_tractcloud_output_contract_error", return_value=None),
            patch.dict(os.environ, {"DSPACE_TEST_RECEIPT": str(receipt)}),
        ):
            result = tractcloud.run_tractcloud_parcellation(config)
        self.assertEqual(result.status, "completed")
        self.assertEqual(json.loads(receipt.read_text()), [tractogram.as_posix(), "test"])

    def test_bat_bootstrap_reads_the_installer_from_a_unicode_folder(self):
        from shared import installer_script_builder

        payload = (
            "# __SLICERDSPACE_PY_BEGIN__\n"
            "import json; print(json.dumps(__file__))\n"
            "# __SLICERDSPACE_PY_END__\n"
        )
        with patch.object(installer_script_builder, "_build_python_payload", return_value=payload):
            script = installer_script_builder.generate_installer_script(
                target_os="windows", slicer_path=str(self.slicer_home)
            )
        bat = self.root / "Install-SlicerDSpace.bat"
        bat.write_bytes(script.encode("utf-8"))
        process = subprocess.run(
            ["cmd.exe", "/d", "/c", "call", str(bat)],
            env=dict(os.environ, SLICERDSPACE_INSTALLER_NONINTERACTIVE="1"),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(json.loads(process.stdout.splitlines()[0]), str(bat))

    def test_wma_python_stage_reads_from_a_unicode_checkout(self):
        from tractography import wma

        scripts = self.root / "bin"
        scripts.mkdir()
        target = self.root / "轨迹.txt"
        target.write_text("fixture data", encoding="utf-8")
        (scripts / "echo.py").write_text(
            "import sys; from pathlib import Path; print(Path(sys.argv[1]).read_text(encoding='utf-8'))",
            encoding="utf-8",
        )
        config = SimpleNamespace(
            use_virtual_x=False, num_threads=1, atlas_dir=self.root, atlas_family="org",
            registration_mode="rigid", clean_files=False, transform_path=None, device="cpu",
            input_tractography=target,
        )

        def fake_atlas(**kwargs):
            kwargs["run_stage"]("fixture", ["echo.py", str(target)])

        stdout = self.root / "stdout.log"
        with (
            patch("tractography.wma_native.run_org_atlas_native", side_effect=fake_atlas),
            patch.object(wma, "detect_atlas_family", return_value="org"),
            patch.object(wma, "_wma_supports_gpu_flag", return_value=False),
        ):
            wma._run_native_org(
                config, self.root, self.root, self.slicer_home / "Slicer.exe", self.launcher,
                python_tool_environment(self.launcher), {"stage_commands": []}, stdout,
                self.root / "stderr.log", None,
            )
        self.assertIn("fixture data", stdout.read_text(encoding="utf-8"))
