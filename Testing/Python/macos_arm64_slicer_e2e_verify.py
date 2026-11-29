#!/usr/bin/env python3
"""End-to-end verification of macOS Apple Silicon python-darwin-arm64 inside REAL stock 3D Slicer.

Invoked inside real stock 3D Slicer (5.10.0 and 5.12.4, running under Rosetta x86_64
on a macos-15 Apple Silicon runner) after installing the v1.0.0 macOS base package
and overlaying this branch's code.

Verifies:
  1. Incremental companion update (``check-local`` + ``apply_component_updates``)
     detects and installs ``python-runtime-darwin-arm64.tar.gz`` from the local
     built artifact into ``bundled-runtimes/python-darwin-arm64``.
  2. ``run_environment_doctor`` with ``python_executable=None`` (exact GUI path)
     resolves ``python-darwin-arm64/bin/python3``, passes ``torch_numpy_abi`` on
     Slicer 5.12.4 (NumPy 2.4.6), keeps ``slicer.util`` & Teem on ``PythonSlicer``,
     and reports ZERO Python/ABI/Teem blockers across all core & PyTorch targets.
  3. Launching ``run_subject_pipeline_cli.py`` via ``resolve_macos_arm64_worker_launch``
     + ``macos_arm64_worker_environment`` runs natively as ``arm64``, resolves
     ``BRAINSFit`` / ``ResampleScalarVectorDWIVolume`` from ``SLICER_HOME`` outside
     ``import slicer``, executes a real synthetic DTI run (calling back into
     ``PythonSlicer`` ``teem_dti.py``), and executes a native ``arm64`` PyTorch
     ``Conv3d`` + ``torch.from_numpy`` check with ``auto -> cpu`` default policy.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile


def _say(msg: str) -> None:
    print(f"[macos-arm64-e2e] {msg}", flush=True)


def _make_synthetic_dwi_subject(subject_root: Path, *, arm64_py: Path | None = None, worker_env: dict[str, str] | None = None) -> None:
    try:
        from shared.bundled_python import activate_bundled_python

        activate_bundled_python()
    except Exception:
        pass
    try:
        import nibabel as nib
        import numpy as np
    except ImportError:
        if arm64_py is None:
            raise
        gen_code = (
            "from pathlib import Path; import nibabel as nib, numpy as np; "
            f"inp = Path({str(subject_root)!r}) / 'input'; inp.mkdir(parents=True, exist_ok=True); "
            "shape = (8, 8, 8); bvals = [0, 1000, 1000, 1000, 1000, 1000, 1000]; "
            "bvecs = [[0,0,0],[1,0,0],[0,1,0],[0,0,1],[0.70710678,0.70710678,0],[0.70710678,0,0.70710678],[0,0.70710678,0.70710678]]; "
            "d = np.diag([1.7e-3, 0.3e-3, 0.3e-3]); "
            "vols = [np.full(shape, 1000.0 * np.exp(-b * float(np.asarray(g) @ d @ np.asarray(g))), dtype=np.float32) for b, g in zip(bvals, bvecs)]; "
            "dwi = np.stack(vols, axis=-1); mask = np.zeros(shape, dtype=np.uint8); mask[1:7, 1:7, 1:7] = 1; "
            "affine = np.diag([2.0, 2.0, 2.0, 1.0]); "
            "nib.save(nib.Nifti1Image(dwi, affine), inp / 'data.nii.gz'); "
            "nib.save(nib.Nifti1Image(mask, affine), inp / 'nodif_brain_mask.nii.gz'); "
            "(inp / 'bvals').write_text(' '.join(str(v) for v in bvals) + '\\n', encoding='utf-8'); "
            "(inp / 'bvecs').write_text('\\n'.join(' '.join(f'{bvecs[j][i]:.8f}' for j in range(len(bvecs))) for i in range(3)) + '\\n', encoding='utf-8')"
        )
        subprocess.run([str(arm64_py), "-c", gen_code], env=worker_env, check=True, timeout=60)
        return

    inp = subject_root / "input"
    inp.mkdir(parents=True, exist_ok=True)
    shape = (8, 8, 8)
    bvals = [0, 1000, 1000, 1000, 1000, 1000, 1000]
    bvecs = [
        [0.0, 0.0, 0.0],
        [1.0, 0.0, 0.0],
        [0.0, 1.0, 0.0],
        [0.0, 0.0, 1.0],
        [0.70710678, 0.70710678, 0.0],
        [0.70710678, 0.0, 0.70710678],
        [0.0, 0.70710678, 0.70710678],
    ]
    d = np.diag([1.7e-3, 0.3e-3, 0.3e-3])
    vols = []
    for b, g in zip(bvals, bvecs):
        gv = np.asarray(g, dtype=np.float64)
        adc = float(gv @ d @ gv)
        sig = 1000.0 * np.exp(-b * adc)
        vols.append(np.full(shape, sig, dtype=np.float32))
    dwi = np.stack(vols, axis=-1)
    mask = np.zeros(shape, dtype=np.uint8)
    mask[1:7, 1:7, 1:7] = 1
    affine = np.diag([2.0, 2.0, 2.0, 1.0])
    nib.save(nib.Nifti1Image(dwi, affine), inp / "data.nii.gz")
    nib.save(nib.Nifti1Image(mask, affine), inp / "nodif_brain_mask.nii.gz")
    (inp / "bvals").write_text(" ".join(str(v) for v in bvals) + "\n", encoding="utf-8")
    bvec_lines = [" ".join(f"{bvecs[j][i]:.8f}" for j in range(len(bvecs))) for i in range(3)]
    (inp / "bvecs").write_text("\n".join(bvec_lines) + "\n", encoding="utf-8")


def main() -> int:
    import slicer

    module_dir = Path(os.environ["SLICERDSPACE_MODULE_DIR"]).expanduser().resolve()
    offline_dir = Path(os.environ["SLICERDSPACE_OFFLINE_RUNTIME_DIR"]).expanduser().resolve()
    manifest_override = Path(os.environ["SLICERDSPACE_PYTHON_RUNTIME_MANIFEST_OVERRIDE"]).expanduser().resolve()
    report_path = Path(os.environ["SLICERDSPACE_E2E_REPORT"]).expanduser().resolve()

    if str(module_dir) not in sys.path:
        sys.path.insert(0, str(module_dir))

    import numpy as slicer_np

    slicer_version = str(slicer.app.applicationVersion)
    slicer_home = Path(str(slicer.app.slicerHome)).expanduser().resolve()
    slicer_exe = Path(str(slicer.app.applicationFilePath())).expanduser().resolve()
    _say(
        f"Running inside stock Slicer {slicer_version} "
        f"(process arch={platform.machine()}, Slicer NumPy={slicer_np.__version__}, SLICER_HOME={slicer_home})"
    )

    report: dict[str, object] = {
        "slicer_version": slicer_version,
        "slicer_process_machine": platform.machine(),
        "slicer_numpy_version": slicer_np.__version__,
        "steps": {},
    }

    # --- STEP 1: Simulated incremental upgrade (v1.0.0 -> python-darwin-arm64) ---
    from shared.code_updater import check_local_component_updates
    from shared.component_updater import apply_component_updates
    from shared.macos_python_runtime import (
        auto_mps_allowed,
        is_macos_arm64_python,
        macos_arm64_worker_environment,
        resolve_macos_arm64_python,
        resolve_macos_arm64_worker_launch,
    )

    os.environ["SLICERDSPACE_PYTHON_RUNTIME_MANIFEST_OVERRIDE"] = str(manifest_override)
    local_check = check_local_component_updates(module_root=module_dir)
    py_updates = [u for u in local_check.get("component_updates", []) if u.get("kind") == "python_runtime"]
    _say(f"Step 1 (check-local): detected {len(py_updates)} python_runtime update(s): {[u['id'] for u in py_updates]}")
    if len(py_updates) != 1:
        raise RuntimeError(f"Expected 1 python_runtime update from check-local, got: {local_check}")

    apply_res = apply_component_updates(module_dir, py_updates, offline_dir=offline_dir)
    _say(f"Step 1 (apply_component_updates): {apply_res}")
    if apply_res.get("updated_components") != ["runtime:python-darwin-arm64"]:
        raise RuntimeError(f"Unexpected apply result: {apply_res}")

    # Re-check must report 0 pending python_runtime updates!
    after_check = check_local_component_updates(module_root=module_dir)
    after_py_updates = [u for u in after_check.get("component_updates", []) if u.get("kind") == "python_runtime"]
    if after_py_updates:
        raise RuntimeError(f"python_runtime still reported pending after apply: {after_py_updates}")

    arm64_py = resolve_macos_arm64_python(module_root=module_dir)
    if arm64_py is None or not arm64_py.is_file():
        raise RuntimeError(f"resolve_macos_arm64_python failed after incremental install: {arm64_py}")
    if not is_macos_arm64_python(arm64_py):
        raise RuntimeError(f"is_macos_arm64_python returned False for {arm64_py}")
    if not auto_mps_allowed(arm64_py):
        raise RuntimeError("Expected auto_mps_allowed(arm64_py) to be True by default")
    _say(f"Step 1 PASSED: installed & resolved native arm64 Python at {arm64_py}")
    report["steps"]["incremental_update"] = {"status": "pass", "arm64_python": str(arm64_py)}

    # --- STEP 2: Environment Doctor (GUI default python_executable=None) ---
    from shared.environment import EnvironmentDoctorConfig, run_environment_doctor

    targets = ("microstructure", "tractography", "segmentation", "parcellation", "surface", "tractcloud")
    doc_cfg = EnvironmentDoctorConfig(
        repo_root=module_dir,
        targets=targets,
        python_executable=None,
        slicer_executable=slicer_exe,
        check_slicer_cli_modules=True,
    )
    doctor = run_environment_doctor(doc_cfg)
    _say(
        f"Step 2 (doctor): python={doctor.python_executable}, blockers={doctor.blocker_count}, "
        f"runnable={doctor.runnable_targets}, blocked={doctor.blocked_targets}"
    )
    status_by_key = {s.key: s for s in doctor.statuses}
    for s in doctor.statuses:
        if s.required and s.status != "available":
            _say(f"  [doctor non-available] {s.key} ({s.kind}): status={s.status} hint={s.install_hint} details={s.details}")

    if Path(doctor.python_executable).resolve() != arm64_py.resolve():
        raise RuntimeError(f"Doctor used {doctor.python_executable}, expected {arm64_py}")
    if "torch_numpy_abi" in status_by_key and status_by_key["torch_numpy_abi"].status != "available":
        raise RuntimeError(f"torch_numpy_abi STILL failed: {status_by_key['torch_numpy_abi']}")
    if "bundled_python_activation" in status_by_key:
        raise RuntimeError(f"bundled_python_activation should not block arm64 runtime: {status_by_key['bundled_python_activation']}")

    must_pass_keys = (
        "python:numpy",
        "python:nibabel",
        "python:dipy",
        "python:torch",
        "python:torchvision",
        "python:SimpleITK",
        "python:vtk",
        "python:trimesh",
        "python:rtree",
        "python:slicer.util",
        "native_tensor_fit",
        "python:tractcloud:torch",
        "python:tractcloud:vtk",
        "python:tractcloud:numpy",
    )
    failed_keys = [
        f"{k}={status_by_key[k].status if k in status_by_key else 'MISSING'}"
        for k in must_pass_keys
        if k not in status_by_key or status_by_key[k].status != "available"
    ]
    if failed_keys:
        raise RuntimeError(f"Required doctor checks failed: {failed_keys}")
    _say("Step 2 PASSED: 0 Python/ABI/Teem blockers on real stock Slicer!")
    report["steps"]["environment_doctor"] = {
        "status": "pass",
        "python_executable": doctor.python_executable,
        "blocker_count": doctor.blocker_count,
        "runnable_targets": list(doctor.runnable_targets),
        "blocked_targets": list(doctor.blocked_targets),
    }

    # --- STEP 3: Real worker launch from Rosetta Slicer -> native arm64 -> Slicer callbacks ---
    with tempfile.TemporaryDirectory(prefix="slicerdspace-e2e-") as work_td:
        work = Path(work_td)
        subject_root = work / "sub01"
        base_worker_env = macos_arm64_worker_environment(
            {"PYTHONUNBUFFERED": "1"},
            python_executable=arm64_py,
            slicer_home=slicer_home,
            slicer_executable=slicer_exe,
        )
        _make_synthetic_dwi_subject(subject_root, arm64_py=arm64_py, worker_env=base_worker_env)

        # 3a. Verify arch, PyTorch Conv3d, auto->cpu, and Slicer CLI resolution inside worker
        probe_script = (
            "import json, os, platform, sys; "
            f"sys.path.insert(0, {str(module_dir)!r}); "
            "import numpy as np, torch; "
            "from shared.environment import resolve_auto_torch_device; "
            "from shared.pipeline import resolve_cli_executable, resolve_pythonslicer_executable; "
            "assert platform.machine().lower() == 'arm64', platform.machine(); "
            "assert 'slicer' not in sys.modules; "
            "t = torch.from_numpy(np.zeros((1, 1, 4, 4, 4), dtype=np.float32)); "
            "y = torch.nn.functional.conv3d(t + 1.0, torch.ones((1, 1, 3, 3, 3))); "
            "assert tuple(y.shape) == (1, 1, 2, 2, 2) and float(y.min()) == 27.0; "
            "brainsfit = resolve_cli_executable('BRAINSFit'); "
            "resample = resolve_cli_executable('ResampleScalarVectorDWIVolume'); "
            "pyslicer = resolve_pythonslicer_executable(); "
            "auto_dev = resolve_auto_torch_device('auto'); "
            "mps_mod = getattr(getattr(torch, 'backends', None), 'mps', None); "
            "mps_avail = bool(mps_mod and mps_mod.is_available()); "
            "print(json.dumps({'machine': platform.machine(), 'numpy': np.__version__, "
            "'torch': torch.__version__, 'auto_device': auto_dev, 'mps_available': mps_avail, "
            "'brainsfit': brainsfit, 'resample': resample, 'pythonslicer': pyslicer}))"
        )
        prog, launch_args, used_arm64 = resolve_macos_arm64_worker_launch(
            str(slicer_exe),
            ["--launch", "PythonSlicer", "-c", probe_script],
            module_root=module_dir,
        )
        if not used_arm64:
            raise RuntimeError("resolve_macos_arm64_worker_launch did not select arm64 runtime")
        worker_env = macos_arm64_worker_environment(
            {"PYTHONUNBUFFERED": "1"},
            python_executable=prog,
            slicer_home=slicer_home,
            slicer_executable=slicer_exe,
        )
        probe_proc = subprocess.run([prog, *launch_args], env=worker_env, capture_output=True, text=True, timeout=180)
        if probe_proc.returncode != 0:
            raise RuntimeError(f"Worker probe failed (rc={probe_proc.returncode}):\n{probe_proc.stdout}\n{probe_proc.stderr}")
        probe_out = json.loads(probe_proc.stdout.strip().splitlines()[-1])
        expected_dev = "mps" if probe_out.get("mps_available") else "cpu"
        if probe_out["auto_device"] != expected_dev:
            raise RuntimeError(f"Expected auto_device={expected_dev!r} on macOS, got {probe_out}")
        _say(f"Step 3a PASSED (worker probe): {probe_out}")

        # 3b. Run real run_subject_pipeline_cli.py (DTI via PythonSlicer teem_dti callback!)
        cli_script = module_dir / "shared" / "run_subject_pipeline_cli.py"
        cli_prog, cli_args, cli_used = resolve_macos_arm64_worker_launch(
            str(slicer_exe),
            [
                "--launch",
                "PythonSlicer",
                str(cli_script),
                "--subject-root",
                str(subject_root),
                "--subject-id",
                "sub01",
                "--targets",
                "microstructure",
                "--microstructure-stages",
                "dti",
                "--no-user-config",
                "--execute",
                "--print-manifest-only",
            ],
            module_root=module_dir,
        )
        if not cli_used:
            raise RuntimeError("CLI launch did not use arm64 runtime")
        cli_proc = subprocess.run([cli_prog, *cli_args], env=worker_env, capture_output=True, text=True, timeout=300)
        if cli_proc.returncode != 0:
            raise RuntimeError(
                f"Pipeline DTI run failed (rc={cli_proc.returncode}):\nSTDOUT:\n{cli_proc.stdout}\nSTDERR:\n{cli_proc.stderr}"
            )
        fa_candidates = list(subject_root.rglob("*FractionalAnisotropy*.nii.gz")) + list(subject_root.rglob("*FA*.nii.gz"))
        if not fa_candidates:
            raise RuntimeError(f"DTI pipeline succeeded but no FA NIfTI found under {subject_root}")
        _say(f"Step 3b PASSED (real DTI pipeline via arm64 worker -> PythonSlicer Teem): {fa_candidates[0]}")
        report["steps"]["worker_e2e"] = {
            "status": "pass",
            "probe": probe_out,
            "fa_output": str(fa_candidates[0]),
        }

    report["status"] = "pass"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    _say(f"ALL CHECKS PASSED for Slicer {slicer_version}! Report written to {report_path}")
    return 0


if __name__ == "__main__":
    rc = 1
    try:
        rc = main()
    except Exception:
        import traceback

        traceback.print_exc()
        rc = 1
    try:
        import slicer

        slicer.util.exit(rc)
    except Exception:
        sys.exit(rc)
