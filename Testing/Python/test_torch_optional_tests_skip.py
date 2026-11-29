"""Tests that need PyTorch must skip, not error, where torch is not installed.

Compat matrix run 46100158222, repo-only jobs (stock Slicer, no PyTorch extension): 19 tests in these three files raised
``ModuleNotFoundError: No module named 'torch'`` or, in one case, ``AttributeError: model_loader`` (22 error lines with
subtests) in every run since 27 November.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKIP_REASON = "PyTorch is not installed"
TORCH_TESTS = {
    "test_windows_cuda_simulation": (
        "test_consumer_fp64_detection_and_cudnn_benchmark_across_four_profiles",
        "test_fp64_tdr_batch_capping_for_consumer_windows_vs_h100_linux",
        "test_ddparcel_cpu_accumulation_and_oom_halving_plus_auto_cpu_fallback",
        "test_ddseg_oom_batch_halving_cudnn_guard_and_auto_cpu_fallback",
        "test_pnl_native_oom_batch_halving_and_auto_cpu_fallback",
        "test_tractcloud_bootstrap_wddm_caps_and_real_oom_fallback",
        "test_preprocessing_mppca_gibbs_oom_and_fsl_eddy_windows_cpu_routing",
        "test_freewater_wls_tdr_cap_and_auto_vs_cuda_oom",
        "test_noddi_tdr_cap_and_auto_vs_cuda_oom",
        "test_dki_tdr_cap_and_auto_vs_cuda_oom",
        "test_mkcurve_tdr_cap_refinement_bound_and_auto_vs_cuda_oom",
        "test_dti_det_tdr_cap_and_auto_vs_cuda_oom",
    ),
    "test_review_r4_cuda_gpu_correctness": (
        "test_late_cuda_oom_preserves_original_mk_and_reports_cpu_device",
        "test_late_cuda_oom_chunk_halving_preserves_original_b0_and_caller_buffer",
        "test_noddi_init_oom_records_cpu_device_in_exec_meta_and_config_pickle",
        "test_noddi_wddm_tdr_timeout_auto_fallback_vs_explicit_cuda_error",
        "test_noddi_chunk_level_oom_fallback_records_cpu_device",
        "test_ddseg_cpu_fallback_records_cpu_device_in_ddseg_qc_json",
    ),
    "test_mps_and_cross_platform": ("test_ddparcel_decoder_scatter_unpool_matches_maxunpool2d_bit_exact",),
}

# Runs the three modules with "import torch" failing as it does where torch is not installed, and prints one JSON line
# with every skipped test (id, reason) and every errored or failed test (id, last traceback line).
RUN_WITHOUT_TORCH = """
import io, json, sys, unittest
for name in [n for n in sys.modules if n == "torch" or n.startswith("torch.")]:
    del sys.modules[name]
sys.modules["torch"] = None
sys.path.insert(0, sys.argv[1])
suite = unittest.defaultTestLoader.loadTestsFromNames(sys.argv[2:])
result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)
problems = [(test.id(), text.strip().splitlines()[-1]) for test, text in result.errors + result.failures]
print("RESULT " + json.dumps({"run": result.testsRun, "skipped": [(t.id(), r) for t, r in result.skipped],
                              "problems": problems}))
"""


class TorchOptionalTestsSkipTest(unittest.TestCase):
    def test_torch_tests_skip_when_torch_cannot_be_imported(self) -> None:
        for module, names in TORCH_TESTS.items():
            # One process per module: in one process these modules change each other's results (test order effects
            # that are not about torch), as each file does when it runs alone. The three processes took about 15 s
            # in total locally (x86_64 PythonSlicer under Rosetta); the 600 s timeout is for a slow CI runner.
            completed = subprocess.run([sys.executable, "-c", RUN_WITHOUT_TORCH, str(HERE), module],
                                       cwd=str(HERE.parents[1]), capture_output=True, text=True, timeout=600,
                                       env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
            lines = [line for line in completed.stdout.splitlines() if line.startswith("RESULT ")]
            self.assertEqual(len(lines), 1, (completed.stdout + completed.stderr)[-4000:])
            result = json.loads(lines[0][len("RESULT "):])
            skipped = {test_id.rsplit(".", 1)[-1]: reason for test_id, reason in result["skipped"]}
            problems = {test_id.split(" ")[0].rsplit(".", 1)[-1]: last for test_id, last in result["problems"]}
            torch_errors = [(name, last) for name, last in problems.items() if "torch" in last and "Error" in last]
            self.assertEqual(torch_errors, [], module)
            for name in names:
                with self.subTest(test=f"{module}.{name}"):
                    self.assertNotIn(name, problems)
                    self.assertEqual(skipped.get(name), SKIP_REASON)


if __name__ == "__main__":
    unittest.main()
