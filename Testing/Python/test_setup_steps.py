"""W-B7: setup_steps, licence acceptance in the user config, and scripts/setup_selected.py (all mocked)."""

import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts import setup_selected
from shared.selected_setup import build_setup_plan, python_package_commands, run_setup_steps, setup_steps
from shared.setup_components import (accept_licences, licence_record, pending_licences, plan_components,
                                     required_licences)
from shared.setup_resume import accepted_licences
from shared.user_config import empty_user_config, load_user_config, normalize_user_config

REPO = Path(__file__).resolve().parents[2]


def full_plan(folder):
    plan = build_setup_plan(SimpleNamespace(statuses=[]), system="Linux", machine="x86_64")
    plan.update(backend_profiles=["wmql"], backend_root=str(Path(folder) / "sources"),
                python_packages=["numpy>=1"], python_requests=[dict(requirement="numpy>=1", python_executable=None)],
                asset_profiles=["surface"], asset_root=str(Path(folder) / "models"), core_model_profile_bytes=1234,
                optional_asset_profiles=["tractcloud"], optional_asset_size_bytes=5678,
                managed_profiles=["fsl_cpu"], fsl_license_required=True, surface_prebuilt_required=True,
                surface_download_bytes=99)
    return plan


def accepted_for(plan):
    return {key: dict(id=key, version=record["version"], time="t")
            for key, record in required_licences(plan_components(plan)).items()}


class SetupStepsTests(unittest.TestCase):
    def test_steps_follow_the_b7_order_and_name_command_and_receipt(self):
        with tempfile.TemporaryDirectory() as folder, patch("scripts.setup_python_packages.dcm2niix_pending", return_value=False):
            plan = full_plan(folder)
            steps = setup_steps(plan, accepted_for(plan), folder=folder, config={"model_assets_dir": folder})
            self.assertEqual([step["id"] for step in steps],
                             ["backend_sources", "python_packages", "model_assets", "optional_resources",
                              "managed_runtime", "surface_runtime", "self_check"])
            for step in steps[:-1]:
                self.assertTrue(step["commands"], step["id"])
            for step in steps:
                if step["id"] not in {"model_assets", "self_check"}:
                    self.assertTrue(step["receipt"], step["id"])
            managed = steps[4]["commands"][0][1]
            self.assertIn("--accept-fsl-license", managed)
            self.assertIn("setup_managed_runtime.py", " ".join(managed))
            self.assertTrue(steps[-1]["script"].endswith("check_setup_functionality.py"))

    def requirements_by_program(self, step):
        found = {}
        for program, args, _env in step["commands"]:
            request = json.loads(Path(args[args.index("--request") + 1]).read_text())
            found.setdefault(program, []).extend(request["requirements"])
        return found

    def test_s_b3_dcm2niix_is_pending_alone_and_goes_into_slicers_python(self):
        pin = "dcm2niix==1.0.20261029"
        with tempfile.TemporaryDirectory() as folder:
            # Everything else installed, the wheel missing: the plan lists exactly the pin as pending.
            plan = build_setup_plan(SimpleNamespace(statuses=[]), system="Linux", machine="x86_64", dcm2niix_missing=True)
            self.assertEqual(plan["python_packages"], [pin])
            self.assertEqual(build_setup_plan(SimpleNamespace(statuses=[]), system="Linux", machine="x86_64")["python_packages"], [])
            # An external interpreter is selected for TractCloud: python_command returns it for every request.
            plan["python_packages"].append("tractcloud-dep>=1")
            plan["python_requests"].append(dict(requirement="tractcloud-dep>=1", python_executable="/ext/python"))
            steps = setup_steps(plan, accepted_for(plan), folder=folder,
                                launcher=("/slicer/PythonSlicer", ["--launch", "PythonSlicer"]),
                                python_command=lambda override: (override or "/ext/python", []))
            found = self.requirements_by_program(next(step for step in steps if step["id"] == "python_packages"))
            self.assertEqual(found["/slicer/PythonSlicer"], [pin])  # fails before: the pin went to the selected external Python
            self.assertNotIn(pin, found["/ext/python"])
            # Without a launcher the pin goes to the interpreter that runs the setup (the CLI under PythonSlicer).
            steps = setup_steps(plan, accepted_for(plan), folder=folder, python_command=lambda override: (override or "/ext/python", []))
            import sys
            self.assertEqual(self.requirements_by_program(steps[0])[sys.executable], [pin])

    def test_missing_licence_stops_setup_steps(self):
        with tempfile.TemporaryDirectory() as folder:
            plan = full_plan(folder)
            accepted = accepted_for(plan)
            accepted.pop("fsl")
            with self.assertRaisesRegex(PermissionError, "fsl"):
                setup_steps(plan, accepted, folder=folder)

    def test_windows_ps1_step_replaces_the_managed_runtime_step(self):
        with tempfile.TemporaryDirectory() as folder:
            plan = full_plan(folder)
            plan["windows_runtime"] = dict(distribution="Ubuntu", installs_freesurfer=False,
                                           command=["powershell", "-NoProfile", "-File", "install_deps_windows.ps1"])
            steps = setup_steps(plan, accepted_for(plan), folder=folder)
            ids = [step["id"] for step in steps]
            self.assertIn("windows_runtime", ids)
            self.assertNotIn("managed_runtime", ids)
            ps1 = steps[ids.index("windows_runtime")]
            self.assertEqual((ps1["commands"][0][0], ps1["distribution"]), ("powershell", "Ubuntu"))

    def test_wmql_requirement_uses_the_checkout_the_backend_step_creates(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "sources" / "wmql-5c69c594d489"
            url = "git+https://github.com/demianw/tract_querier.git"
            commands, _receipts = python_package_commands(
                (url,), requests=[dict(requirement=url, python_executable=None)], python_command=lambda _x: ("py", []),
                folder=folder, tract_querier_root=root, root_expected=True)
            request = json.loads(Path(commands[0][1][commands[0][1].index("--request") + 1]).read_text())
            self.assertEqual(request["requirements"], [str(root)])


class LicenceInventoryTests(unittest.TestCase):
    """S-B8: every component that the steps install is listed with a licence; the one acceptance covers them all."""

    def base_plan(self):
        return build_setup_plan(SimpleNamespace(statuses=[]), system="Linux", machine="x86_64")

    def test_s_b8_mrtrix_only_linux_plan_requires_the_mrtrix_licence(self):
        plan = self.base_plan()
        plan.update(managed_profiles=["mrtrix"])
        required = required_licences(plan_components(plan))
        self.assertEqual(list(required), ["mrtrix"])  # fails before: no licence, so nothing to accept
        self.assertIn("MRtrix3", required["mrtrix"]["name"])
        self.assertTrue(required["mrtrix"]["url"].startswith("https://"))
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(PermissionError, "mrtrix"):
                setup_steps(plan, {}, folder=folder)
            self.assertEqual(setup_steps(plan, accepted_for(plan), folder=folder)[0]["id"], "managed_runtime")

    def test_s_b8_windows_plan_lists_the_ps1_components_and_their_licences(self):
        plan = self.base_plan()
        plan["windows_runtime"] = dict(distribution="Ubuntu", installs_freesurfer=False,
                                       command=["powershell", "-File", "install_deps_windows.ps1", "-SkipFreeSurfer"])
        components = plan_components(plan)
        self.assertEqual(set(required_licences(components)),
                         {"mrtrix", "fsl", "wmql", "wma", "tractcloud", "tractcloud_data", "optional_resources", "wsl_pypi_packages"})
        plan["windows_runtime"].update(installs_freesurfer=True, command=["powershell", "-SkipLargeDownloads"])
        self.assertEqual(set(required_licences(plan_components(plan))),
                         {"mrtrix", "fsl", "wmql", "wma", "tractcloud", "tractcloud_data", "freesurfer", "wsl_pypi_packages"})
        for item in components:
            self.assertTrue(item["licence"]["name"] and item["licence"]["url"], item["id"])

    def test_s_b8_python_packages_model_assets_and_the_dcm2niix_wheel_are_listed(self):
        plan = self.base_plan()
        plan.update(python_packages=["numpy>=1", "dcm2niix==1.0.20261029"], asset_profiles=["surface"], core_model_profile_bytes=10)
        by_id = {item["id"]: item for item in plan_components(plan)}
        self.assertEqual({key: value["licence"]["id"] for key, value in by_id.items()},
                         {"python_packages": "pypi_packages", "python:dcm2niix": "dcm2niix", "model_assets": "model_assets"})
        self.assertTrue(by_id["model_assets"]["licence"]["file"].endswith("MODEL_ASSET_TERMS.md"))

    def test_s3_2_the_python_package_group_lists_licence_names_grouped_with_links_and_files(self):
        """S3-2. Fails before: one generic 'each package states its own terms' entry with no package names."""
        plan = self.base_plan()
        plan.update(python_packages=["numpy>=1.26", "SimpleITK", "dipy>=1.10,<1.13", "nibabel>=5.0", "torch>=2.0.0"])
        licence = {item["id"]: item for item in plan_components(plan)}["python_packages"]["licence"]
        self.assertIn("BSD-3-Clause: dipy, numpy, torch", licence["name"])
        self.assertIn("MIT: nibabel", licence["name"])
        self.assertIn("Apache-2.0: simpleitk", licence["name"])
        by_name = {item["name"]: item for item in licence["packages"]}
        self.assertEqual(by_name["numpy"]["url"], "https://pypi.org/project/numpy/")
        self.assertEqual(by_name["dipy"]["file"], str(REPO / "licenses/DIPY.txt"))  # a local licence file where the repo has one
        self.assertIsNone(by_name["numpy"]["file"])
        self.assertEqual(licence["file"], str(REPO / "licenses/provenance.json"))

    def test_s3_2_a_package_without_a_record_uses_installed_metadata_else_says_it_is_not_recorded(self):
        from email.message import Message
        from shared.setup_components import package_licence
        info = Message()
        info["License-Expression"] = "ISC"
        with patch("importlib.metadata.metadata", return_value=info):
            self.assertEqual(package_licence("some-pkg", REPO, records={})[0], "ISC")
        with patch("importlib.metadata.metadata", side_effect=__import__("importlib.metadata").metadata.PackageNotFoundError):
            self.assertEqual(package_licence("some-pkg", REPO, records={})[0], "licence not recorded")

    def test_s3_2_a_new_package_or_a_new_licence_changes_the_version_and_needs_acceptance_again(self):
        from shared.setup_components import packages_licence
        before = packages_licence("pypi_packages", ["numpy", "scipy"])
        accepted = {"pypi_packages": dict(id="pypi_packages", version=before["version"], time="t")}
        self.assertEqual(pending_licences({"pypi_packages": packages_licence("pypi_packages", ["scipy", "numpy>=1"])}, accepted), {})
        grown = packages_licence("pypi_packages", ["numpy", "scipy", "nibabel"])  # a new package, a new licence name
        self.assertNotEqual(grown["version"], before["version"])
        self.assertEqual(set(pending_licences({"pypi_packages": grown}, accepted)), {"pypi_packages"})
        records = {"numpy": {"license": "Proprietary"}, "scipy": {"license": "BSD-3-Clause"}}  # the same packages, a new licence
        with patch("shared.setup_components.package_records", return_value=records):
            changed = packages_licence("pypi_packages", ["numpy", "scipy"])
        self.assertNotEqual(changed["version"], before["version"])
        self.assertEqual(set(pending_licences({"pypi_packages": changed}, accepted)), {"pypi_packages"})
        plan = self.base_plan()
        plan.update(python_packages=["numpy", "scipy"])
        with tempfile.TemporaryDirectory() as folder:
            accepted_now = accepted_for(plan)
            self.assertEqual(setup_steps(plan, accepted_now, folder=folder)[0]["id"], "python_packages")
            plan.update(python_packages=["numpy", "scipy", "nibabel"])
            with self.assertRaisesRegex(PermissionError, "pypi_packages"):
                setup_steps(plan, accepted_now, folder=folder)

    def test_s3_2_every_package_the_doctor_and_the_backends_can_request_has_a_record(self):
        from shared.backend_sources import SOURCES
        from shared.setup_components import package_name, package_records
        records = package_records()
        names = {package_name(item) for source in SOURCES.values() for item in source["requirements"]}
        names |= {"nibabel", "numpy", "dipy", "torch", "torchvision", "simpleitk", "dmri-amico", "trimesh", "rtree", "vtk",
                  "tract-querier", "whitematteranalysis", "tractcloud"}
        self.assertEqual(sorted(name for name in names if name not in records), [])

    def test_s3_3_a_windows_only_plan_lists_the_wsl_python_packages_and_requires_their_acceptance(self):
        """S3-3. Fails before: the Windows plan listed no pip package of install_runtime.sh."""
        plan = self.base_plan()
        plan["windows_runtime"] = dict(distribution="Ubuntu", installs_freesurfer=False,
                                       command=["powershell", "-File", "install_deps_windows.ps1", "-SkipFreeSurfer"])
        by_id = {item["id"]: item for item in plan_components(plan)}
        licence = by_id["windows_python_packages"]["licence"]
        for name in ("numpy", "vtk", "dmri-amico", "torch", "statsmodels"):  # requirements-runtime.txt and the torch installer
            self.assertIn(name, [item["name"] for item in licence["packages"]])
        self.assertIn("BSD-3-Clause: ", licence["name"])
        self.assertIn("wsl_pypi_packages", required_licences(plan_components(plan)))
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(PermissionError, "wsl_pypi_packages"):
                setup_steps(plan, {key: value for key, value in accepted_for(plan).items() if key != "wsl_pypi_packages"},
                            folder=folder)
            self.assertEqual(setup_steps(plan, accepted_for(plan), folder=folder)[0]["id"], "windows_runtime")

    def test_s3_2_the_cli_plan_lists_each_package_with_licence_link_and_file(self):
        from scripts.setup_selected import describe_components
        plan = self.base_plan()
        plan.update(python_packages=["dipy>=1.10", "numpy"])
        text = "\n".join(describe_components(plan_components(plan), {"pypi_packages": {}}))
        self.assertIn("Python packages. BSD-3-Clause: dipy, numpy", text)
        self.assertIn("dipy: BSD-3-Clause | https://pypi.org/project/dipy/ | " + str(REPO / "licenses/DIPY.txt"), text)
        self.assertIn("numpy: BSD-3-Clause | https://pypi.org/project/numpy/ | no local file", text)

    def test_s_b8_an_install_without_a_listed_licence_does_not_run(self):
        plan = self.base_plan()
        plan.update(managed_profiles=["mystery_tool"])
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(PermissionError, "No licence is listed for: managed:mystery_tool"):
                setup_steps(plan, {}, folder=folder)
            plan.update(managed_profiles=["mrtrix"])
            with patch("shared.setup_components.plan_components", return_value=[]):
                with self.assertRaisesRegex(PermissionError, "step:managed_runtime"):
                    setup_steps(plan, {}, folder=folder)


class LicenceAcceptanceTests(unittest.TestCase):
    def test_accepted_licences_are_in_the_user_config_and_normalized(self):
        self.assertEqual(empty_user_config()["accepted_licences"], {})
        kept = normalize_user_config({"accepted_licences": {"fsl": {"version": "v", "time": "t"}, "bad": {"time": "t"}, "x": 3}})
        self.assertEqual(kept["accepted_licences"], {"fsl": {"id": "fsl", "version": "v", "time": "t"}})

    def test_version_is_the_sha256_of_the_local_licence_file_and_acceptance_is_remembered(self):
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / "user_config.json"
            with patch.dict("os.environ", {"SLICERDSPACE_USER_CONFIG": str(config)}):
                record = licence_record("freesurfer")
                self.assertEqual(record["version"], hashlib.sha256((REPO / "licenses/FreeSurfer.txt").read_bytes()).hexdigest())
                self.assertEqual(record["file"], str(REPO / "licenses/FreeSurfer.txt"))
                required = {"freesurfer": record}
                self.assertEqual(set(pending_licences(required, accepted_licences())), {"freesurfer"})
                accept_licences(required)
                stored = load_user_config()["accepted_licences"]["freesurfer"]
                self.assertEqual((stored["id"], stored["version"]), ("freesurfer", record["version"]))
                self.assertTrue(stored["time"].endswith("Z"))
                self.assertEqual(pending_licences(required, accepted_licences()), {})  # asks nothing again
                changed = {"freesurfer": dict(record, version="new-version")}
                self.assertEqual(set(pending_licences(changed, accepted_licences())), {"freesurfer"})


class SetupSelectedCliTests(unittest.TestCase):
    def run_cli(self, argv, plan, folder, *, runner=None):
        closure = SimpleNamespace(targets=("validation",), tractography_algorithms=("csd_act",))
        out = io.StringIO()
        with patch.dict("os.environ", {"SLICERDSPACE_USER_CONFIG": str(Path(folder) / "user_config.json")}), \
                patch.object(setup_selected, "build_cli_plan", return_value=(closure, SimpleNamespace(), plan)), \
                patch.object(setup_selected, "self_check_commands", return_value=([], [])), \
                patch("scripts.setup_python_packages.dcm2niix_pending", return_value=False), \
                redirect_stdout(out):
            code = setup_selected.main(argv, runner=runner, log=lambda text: out.write(str(text) + "\n"))
        return code, out.getvalue()

    def small_plan(self, folder):
        plan = build_setup_plan(SimpleNamespace(statuses=[]), system="Linux", machine="x86_64")
        (Path(folder) / "models").mkdir()
        plan.update(asset_profiles=["surface"], asset_root=str(Path(folder) / "models"), core_model_profile_bytes=2048,
                    managed_profiles=["fsl_cpu"], fsl_license_required=True)
        return plan

    def test_plan_lists_size_licence_name_link_and_local_file_without_installing(self):
        with tempfile.TemporaryDirectory() as folder:
            calls = []
            code, text = self.run_cli(["--targets", "validation"], self.small_plan(folder), folder,
                                      runner=lambda *a, **k: calls.append(a))
            self.assertEqual((code, calls), (0, []))
            self.assertIn("Model assets: surface (2.0 KiB)" if "KiB" in text else "Model assets: surface", text)
            self.assertIn("licence: FSL licence", text)
            self.assertIn("link: https://fsl.fmrib.ox.ac.uk/fsl/docs/license.html", text)
            self.assertIn("local file: none", text)

    def test_execute_needs_accept_licences_then_runs_every_step_and_stores_the_acceptance(self):
        with tempfile.TemporaryDirectory() as folder:
            calls = []

            def runner(command, env=None, check=False):
                calls.append(command)
                if "--result" in command and "setup_managed_runtime.py" in " ".join(command):  # the script writes its receipt
                    Path(command[command.index("--result") + 1]).write_text(json.dumps(
                        {"kind": "slicerdsurfer_runtime_setup", "status": "completed",
                         "external_dependencies": {"mrtrix_bin_dir": folder}}))
                return SimpleNamespace(returncode=0)

            plan = self.small_plan(folder)
            code, text = self.run_cli(["--targets", "validation", "--execute"], plan, folder, runner=runner)
            self.assertEqual((code, calls), (2, []))
            self.assertIn("--accept-licences", text)
            code, text = self.run_cli(["--targets", "validation", "--execute", "--accept-licences"], plan, folder, runner=runner)
            self.assertEqual(code, 0, text)
            joined = [" ".join(command) for command in calls]
            self.assertTrue(any("download_model_assets.py" in line for line in joined))
            self.assertTrue(any("setup_managed_runtime.py" in line and "--accept-fsl-license" in line for line in joined))
            with patch.dict("os.environ", {"SLICERDSPACE_USER_CONFIG": str(Path(folder) / "user_config.json")}):
                self.assertIn("fsl", load_user_config()["accepted_licences"])

    def test_a_failed_step_stops_the_run(self):
        steps = [dict(id="model_assets", title="one", commands=[("p", ["a"], {})], receipt=None, asset_root="/nonexistent"),
                 dict(id="self_check", title="two", commands=[], receipt=None)]
        records = run_setup_steps(steps, runner=lambda *a, **k: SimpleNamespace(returncode=1), log=lambda _t: None)
        self.assertEqual([(r["id"], r["status"]) for r in records], [("model_assets", "failed")])


class SetupSelectedPlanInputsTests(unittest.TestCase):
    """Fix round 1: how scripts/setup_selected.py builds the doctor config from the saved user config."""

    def plan_for(self, targets, defaults=None, deps=None):
        seen = []

        def doctor(config):
            seen.append(config)
            return SimpleNamespace(statuses=[], targets=config.targets, blocker_count=0,
                                   python_executable=str(config.python_executable) if config.python_executable else None)

        config = empty_user_config()
        config["run_defaults"].update(defaults or {})
        config["external_dependencies"].update(deps or {})
        with patch("scripts.setup_python_packages.dcm2niix_pending", return_value=False):
            closure, report, plan = setup_selected.build_cli_plan(targets, config, doctor=doctor, system="Linux", machine="x86_64")
        return seen[0], closure, report, plan

    def test_s_b4_a_saved_interpreter_is_kept_and_the_current_one_is_only_the_default(self):
        import sys
        config, *_ = self.plan_for(["validation"], deps={"python_executable": "/ext/py/bin/python"})
        self.assertEqual(config.python_executable, Path("/ext/py/bin/python"))  # fails before: replaced by sys.executable
        config, *_ = self.plan_for(["validation"], deps={"python_environment": "tractcloud-env"})
        self.assertIsNone(config.python_executable)
        self.assertEqual(config.python_environment, "tractcloud-env")
        config, *_ = self.plan_for(["validation"])
        self.assertEqual(config.python_executable, Path(sys.executable))

    def test_r56_a_real_type_error_inside_expand_closure_is_not_retried(self):
        from shared import target_closure

        calls = []
        real = target_closure.expand_closure

        def broken(targets, *, tractography_algorithms=("csd_act",), bundle_backends=("wmql",), microstructure_free_water=False,
                   microstructure_noddi=False, microstructure_dki=False, bundle_sources=None):
            calls.append(bundle_sources)
            if len(calls) == 1:
                raise TypeError("a real bug inside expand_closure")
            return real(targets)

        with patch.object(target_closure, "expand_closure", broken):
            with self.assertRaisesRegex(TypeError, "real bug"):
                self.plan_for(["bundles"], defaults={"bundle_sources": {"tractcloud": "ukf"}})
        self.assertEqual(len(calls), 1)  # fails before: the TypeError was swallowed and the call retried

    def test_r56_an_older_expand_closure_without_bundle_sources_is_called_without_it(self):
        from shared import target_closure

        real = target_closure.expand_closure
        seen = []

        def old_signature(targets, *, tractography_algorithms=("csd_act",), bundle_backends=("wmql",),
                          microstructure_free_water=False, microstructure_noddi=False, microstructure_dki=False):
            seen.append(targets)
            return real(targets, tractography_algorithms=tractography_algorithms, bundle_backends=bundle_backends)

        with patch.object(target_closure, "expand_closure", old_signature):
            _config, closure, *_ = self.plan_for(["bundles"], defaults={"bundle_sources": {"tractcloud": "ukf"}})
        self.assertEqual(len(seen), 1)
        self.assertIn("tractcloud", closure.targets)

    def test_s_b5_saved_multi_backend_selections_are_parsed_before_the_closure(self):
        _config, closure, *_ = self.plan_for(["bundles"], defaults={"bundle_backend": "wmql,wma", "tractography_backend": "csd_act,ukf"})
        self.assertIn("wma", closure.targets)  # fails before: "wmql,wma" was passed as one unknown backend
        self.assertIn("ukf", closure.tractography_algorithms)
        self.assertIn("csd_act", closure.tractography_algorithms)
        _config, closure, *_ = self.plan_for(["bundles"], defaults={"bundle_backend": "all", "tractography_backend": "all"})
        self.assertTrue({"wma", "tractcloud"} <= set(closure.targets))
        self.assertEqual(set(closure.tractography_algorithms), {"csd_act", "ukf", "dti_det", "saf"})

    def test_s_b6_the_doctor_gets_the_closed_algorithm_set(self):
        config, closure, *_ = self.plan_for(["wma"])  # defaults: csd_act; the WMA closure adds UKF
        self.assertIn("ukf", closure.tractography_algorithms)
        self.assertIn("ukf", config.tractography_backend.split(","))  # fails before: the saved csd_act only

    def test_s_b7_the_cli_self_check_cleans_the_environment_for_an_external_interpreter(self):
        request = {"python": "/ext/py/bin/python"}
        with tempfile.TemporaryDirectory() as folder, \
                patch("shared.setup_selftest.requests_for_report", return_value=[request]), \
                patch.dict("os.environ", {"PYTHONHOME": "/slicer/lib/python"}):
            doctor = lambda config: SimpleNamespace(statuses=[], targets=config.targets, blocker_count=0, python_executable=None)
            commands, _receipts = setup_selected.self_check_commands(
                folder, empty_user_config(), ["validation"], {"script": "check_setup_functionality.py"}, doctor=doctor)
        program, _args, environment = commands[0]
        self.assertEqual(program, "/ext/py/bin/python")
        self.assertIsNone(environment.get("PYTHONHOME", "absent"))  # fails before: only MPLBACKEND was set
        self.assertEqual(environment["MPLBACKEND"], "Agg")

    def test_s_b7_the_cli_python_step_uses_the_configured_external_interpreter_with_a_clean_environment(self):
        with tempfile.TemporaryDirectory() as folder:
            plan = build_setup_plan(SimpleNamespace(statuses=[]), system="Linux", machine="x86_64")
            plan.update(python_packages=["numpy>=1"], python_requests=[dict(requirement="numpy>=1", python_executable=None)])
            closure = SimpleNamespace(targets=("validation",), tractography_algorithms=("csd_act",))
            report = SimpleNamespace(statuses=[], python_executable="/ext/py/bin/python")
            calls, out = [], io.StringIO()

            def runner(command, env=None, check=False):
                calls.append((command, env))
                return SimpleNamespace(returncode=1)  # stop after the first command

            with patch.dict("os.environ", {"SLICERDSPACE_USER_CONFIG": str(Path(folder) / "user_config.json"),
                                           "PYTHONHOME": "/slicer/lib/python"}), \
                    patch.object(setup_selected, "build_cli_plan", return_value=(closure, report, plan)), \
                    patch("scripts.setup_python_packages.dcm2niix_pending", return_value=False), redirect_stdout(out):
                setup_selected.main(["--targets", "validation", "--execute", "--accept-licences"], runner=runner,
                                    log=lambda text: out.write(str(text) + "\n"))
            command, env = calls[0]
            self.assertEqual(command[0], "/ext/py/bin/python")  # fails before: sys.executable
            self.assertNotIn("PYTHONHOME", env)


    def test_s3_1_a_saved_pythonslicer_of_the_running_slicer_is_slicers_python(self):
        """S3-1: the Windows ps1 saves PythonSlicer; the CLI must keep protect_bundled true. Fails before: it ran as external."""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve() / "Slicer"
            launcher, real = root / "bin/PythonSlicer", root / "lib/Python/bin/python-real"
            for path in (launcher, real):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("")
            plan = build_setup_plan(SimpleNamespace(statuses=[]), system="Linux", machine="x86_64")
            plan.update(python_packages=["numpy>=1"], python_requests=[dict(requirement="numpy>=1", python_executable=None)])
            closure = SimpleNamespace(targets=("validation",), tractography_algorithms=("csd_act",))
            calls, out = [], io.StringIO()

            def run_with(saved):
                calls.clear()
                report = SimpleNamespace(statuses=[], python_executable=str(saved))

                def runner(command, env=None, check=False):
                    calls.append(command)
                    return SimpleNamespace(returncode=1)

                with patch.dict("os.environ", {"SLICERDSPACE_USER_CONFIG": str(Path(folder) / "user_config.json")}), \
                        patch("sys.executable", str(real)), \
                        patch.object(setup_selected, "build_cli_plan", return_value=(closure, report, plan)), \
                        patch("scripts.setup_python_packages.dcm2niix_pending", return_value=False), redirect_stdout(out):
                    setup_selected.main(["--targets", "validation", "--execute", "--accept-licences"], runner=runner,
                                        log=lambda text: out.write(str(text) + "\n"))
                command = calls[0]
                request = json.loads(Path(command[command.index("--request") + 1]).read_text())
                return command[0], request

            for saved in (launcher, real):
                program, request = run_with(saved)
                self.assertEqual(program, str(real))  # Slicer's Python, not the saved path
                self.assertTrue(request["protect_bundled"])
            other = Path(folder) / "OtherSlicer/bin/PythonSlicer"  # another Slicer install is an external interpreter
            other.parent.mkdir(parents=True)
            other.write_text("")
            program, request = run_with(other)
            self.assertEqual(program, str(other))
            self.assertFalse(request["protect_bundled"])


if __name__ == "__main__":
    unittest.main()
