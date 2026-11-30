"""Batch 2 fix round, lane os: the review findings F1-F8 (one test or more per finding, each red before the fix).

Lead decision for F1: when Surface postprocess is OS-blocked (remedy 'none'), it is skipped, and every ticked target
whose closure requires it (SAF) is skipped with it. The rest of the selection runs. The skip is named in the readiness
warning, in the run log and in batch mode, in English and Chinese. If nothing runnable remains, Run does not start and
the status says why. R33: the auto-run after Prepare starts when the preflight blockers of the filtered targets are empty.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from Testing.Python.test_b2_os_block import MacCase, _catalog_record, _import_module_widget  # noqa: E402
from Testing.Python.test_preproc_fsl_gate import make_surface_bundle  # noqa: E402

BLOCKED = {"state": "os_blocked", "remedy": "none", "macos_required": "15.0", "macos_current": "13.4",
           "reason": "The bundled surface runtime needs macOS 15.0 or later (this Mac: 13.4)",
           "reason_zh": "随包的表面运行环境需要 macOS 15.0 或更高版本（本机：13.4）"}


def _runner_closure(kwargs):
    """The closure the runner recomputes from the request (the CLI gets requested_targets + tractography_backend)."""
    from shared.orchestrator import orchestrator_closure

    return orchestrator_closure(
        tuple(kwargs.get("requested_targets") or kwargs["targets"]),
        tractography_backend=kwargs["tractography_backend"], bundle_backend=kwargs["bundle_backend"],
        microstructure_run_free_water=kwargs["microstructure_run_free_water"],
        microstructure_run_noddi=kwargs["microstructure_run_noddi"],
        microstructure_run_dki=kwargs["microstructure_run_dki"],
        microstructure_run_ifw=kwargs["microstructure_run_ifw"])


class RunClickCase(MacCase):
    """The Run click harness of the data skip (test_ui_algorithm_availability.RunRequestTest)."""

    def setUp(self):
        super().setUp()
        from Testing.Python import test_ui_algorithm_availability as taa

        self.taa = taa
        self.subject = taa.write_subject(Path(tempfile.mkdtemp(dir=self.root)) / "s1", taa.THREE_GROUPS)

    def widget(self, batch=False, **node):
        from Testing.Python.test_ui_algorithm_availability import RunRequestTest

        widget = RunRequestTest.build_widget(self, self.subject, "dti", batch=batch)
        for key, value in node.items():
            setattr(widget._parameterNode, key, value)
        return widget

    def click(self, widget, blocked=BLOCKED, auto_install=True):
        """Click Run on a Mac where the OS blocks Surface postprocess. The preflight blocks the surface step only."""
        widget._parameterNode.autoInstallPythonDependencies = auto_install
        self.prepare_calls, self.preflight_targets = [], []

        def blockers(_result, targets):
            self.preflight_targets.append(tuple(targets))
            return {"surface_postprocess": "missing"} if "surface_postprocess" in targets else {}

        mw = widget._mw
        with mock.patch("shared.surface_runtime.surface_postprocess_os_skip", return_value=blocked), \
                mock.patch.object(mw, "preflight_blockers_for_targets", side_effect=blockers), \
                mock.patch("shared.ui_selected_setup.prepare_selected_environment",
                           side_effect=lambda *a, **k: self.prepare_calls.append(k)), \
                mock.patch("shared.setup_resume.pending_setup", return_value=None), \
                mock.patch("shared.ui_input_inspection.inspect_input_directory", return_value={"mode": "subject_root"}), \
                mock.patch("shared.ui_compact.sync_detected_input_format"):
            widget._onRunSelectedClicked()


class F1RunSkipTest(RunClickCase):
    def test_b2fix_os_F1_saf_is_skipped_with_the_os_blocked_surface_postprocess_and_no_prepare_starts(self):
        """F1 (Opus P1-1, Codex P1-a): SAF's closure re-added the blocked step, so the click went to Prepare and looped.
        The SAF tracking algorithm is skipped; CSD/ACT tractography runs; the runner's own closure has no surface step."""
        widget = self.widget(targetTractography=True, orchestrationTractographyBackend="csd_act,saf",
                             autoInstallPythonDependencies=True)
        before = dict(vars(widget._parameterNode))
        self.click(widget)
        self.assertEqual(self.prepare_calls, [])
        self.assertEqual(len(self.started), 1, self.status)
        kwargs, _ = self.started[0]
        for name in ("surface_postprocess", "saf"):
            self.assertNotIn(name, kwargs["targets"])
            self.assertNotIn(name, _runner_closure(kwargs).targets)
        self.assertIn("tractography", kwargs["targets"])
        self.assertEqual(kwargs["tractography_backend"], "csd_act")
        self.assertEqual(vars(widget._parameterNode), before)  # the stored selection stays
        skipped = [line for line in self.logged if line.startswith("Skipped CSD + SAF")]
        self.assertEqual(len(skipped), 1, self.logged)
        self.assertIn("Surface postprocess", skipped[0])
        self.assertIn("15.0", skipped[0])

    def test_b2fix_os_F1_saf_only_skips_every_target_that_needs_it_and_never_runs_csd_instead(self):
        """F1: with SAF as the only tracking algorithm, Tractography and Bundles need the blocked step: both skipped.
        No CSD/ACT is put in their place; Microstructure runs."""
        widget = self.widget(targetTractography=True, targetBundles=True, targetSurfacePostprocess=True,
                             orchestrationTractographyBackend="saf")
        self.click(widget)
        self.assertEqual(self.prepare_calls, [])
        self.assertEqual(len(self.started), 1, self.status)
        kwargs, selected = self.started[0]
        runner = _runner_closure(kwargs)
        for name in ("surface_postprocess", "saf", "tractography", "bundles", "surface"):
            self.assertNotIn(name, runner.targets)
        self.assertIn("microstructure", runner.targets)
        self.assertEqual(selected, ["Microstructure"])
        names = [line.split(":")[0] for line in self.logged if line.startswith("Skipped")]
        self.assertEqual(names, ["Skipped Surface postprocess", "Skipped CSD + SAF", "Skipped Tractography",
                                 "Skipped Fiber bundles"])

    def test_b2fix_os_F1_nothing_runnable_does_not_start_and_the_status_says_why(self):
        """F1: only the blocked step is ticked: no run, no Prepare, and the status names the OS reason (en and zh)."""
        for lang, needle in (("en", "macOS 15.0"), ("zh", "本机")):
            with self.subTest(lang=lang):
                widget = self.widget(targetSurfacePostprocess=True, targetMicrostructure=False)
                widget._onboardingLanguage = lang
                self.click(widget)
                self.assertEqual((self.started, self.prepare_calls), ([], []))
                text = " ".join(str(part) for call in self.status for part in call)
                self.assertIn(needle, text)
                self.assertIn("15.0", text)

    def test_b2fix_os_F1_a_download_remedy_is_not_skipped(self):
        """F1 scope: remedy 'download' is no OS skip; the step stays in the request and Prepare installs it."""
        widget = self.widget(targetTractography=True, orchestrationTractographyBackend="csd_act,saf")
        self.click(widget, blocked=None)
        self.assertEqual(self.prepare_calls, [{"auto_run_after": True}])


class R34RunPreflightTest(RunClickCase):
    def test_r34_run_preflight_uses_the_filtered_backend_when_the_os_skips_saf(self):
        """R34 (fixed by R15): ``dti_det,saf`` ticked, Surface postprocess OS-blocked, MRtrix missing only for SAF. The doctor
        kwargs that Run builds carry ``dti_det``, so the real preflight finds no blocker and the run starts (no Prepare)."""
        from shared.environment import blocked_target_reasons  # noqa: F401  (the real preflight reads this)

        widget = self.widget(targetTractography=True, orchestrationTractographyBackend="dti_det,saf",
                             autoInstallPythonDependencies=True)
        for name in ("_environment_check_kwargs", "_environment_check_signature"):
            delattr(widget, name)  # the real methods, not the harness stubs
        widget._effective_output_root_text = lambda text="": text
        widget._batch_mask_state = lambda *a: (0, False)
        asked = []

        def doctor(kwargs, _signature):
            asked.append(kwargs["tractography_backend"])
            blocked = "saf" in str(kwargs["tractography_backend"]).split(",")  # MRtrix is missing for SAF only
            statuses = (SimpleNamespace(target="tractography", status="blocked", missing_required=("command:tckgen",)),) \
                if blocked else ()
            return SimpleNamespace(target_statuses=statuses, statuses=[])

        widget._environment_doctor_result_for_run = doctor
        self.prepare_calls = []
        mw = widget._mw
        with mock.patch("shared.surface_runtime.surface_postprocess_os_skip", return_value=BLOCKED), \
                mock.patch.object(mw, "inspect_input_directory", return_value={"mode": "subject_root"}), \
                mock.patch("shared.ui_selected_setup.prepare_selected_environment",
                           side_effect=lambda *a, **k: self.prepare_calls.append(k)), \
                mock.patch("shared.setup_resume.pending_setup", return_value=None), \
                mock.patch("shared.ui_input_inspection.inspect_input_directory", return_value={"mode": "subject_root"}), \
                mock.patch("shared.ui_compact.sync_detected_input_format"):
            widget._onRunSelectedClicked()
        self.assertEqual(asked, ["dti_det"])
        self.assertEqual(self.prepare_calls, [])
        self.assertEqual(len(self.started), 1, self.status)
        self.assertEqual(self.started[0][0]["tractography_backend"], "dti_det")


class F8BatchLogTest(RunClickCase):
    def test_b2fix_os_F8_batch_run_logs_the_skip_before_submitting(self):
        """F8 (Opus P2, Codex P2): the batch branch returned before _log_data_skips."""
        batch_root = self.root / "batch"
        (batch_root / "sub-01" / "input").mkdir(parents=True)  # R99: the batch folder needs a runnable subject
        for name in ("data.nii.gz", "bvals", "bvecs"):
            (batch_root / "sub-01" / "input" / name).touch()
        widget = self.widget(batch=True, targetSurfacePostprocess=True, batchRoot=str(batch_root))
        self.click(widget)
        self.assertEqual(len(self.started), 1, (self.status, self.logged))
        self.assertEqual(self.started[0][0], "batch")
        skipped = [line for line in self.logged if line.startswith("Skipped Surface postprocess")]
        self.assertEqual(len(skipped), 1, self.logged)
        submit = next(i for i, line in enumerate(self.logged) if line.startswith("Submitting batch"))
        self.assertLess(self.logged.index(skipped[0]), submit)


# --------------------------------------------------------------------------- F1 readiness, F2, F8 warning


def _os_row(zh_notes=BLOCKED["reason_zh"]):
    return SimpleNamespace(key="surface_postprocess_runtime", label="Surface postprocessing components",
                           install_group="surface-runtime", kind="setting", targets=("surface_postprocess",),
                           required=True, status="missing", install_hint="Upgrade macOS.",
                           details={"state": "os_blocked", "remedy": "none", "notes": BLOCKED["reason"],
                                    "notes_zh": zh_notes})


class PrepareReadinessTest(unittest.TestCase):
    def setUp(self):
        from Testing.Python.test_selected_setup import SelectedSetupTests

        self.harness = SelectedSetupTests("test_ready_environment_skips_confirmation_installation_and_redundant_check")
        self.harness.setUp()
        self.addCleanup(self.harness.doCleanups)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.temp = Path(tmp.name)
        for patcher in (mock.patch("shared.user_config.default_user_config_path",
                                   return_value=self.temp / "config.json"),
                        mock.patch.dict("os.environ", {"SLICERDSPACE_USER_CONFIG": str(self.temp / "config.json")})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def prepare(self, lang="en", requests=(), job=None, blocked_targets=(), run_targets=("validation",),
                os_filtered_run=None, closure_error=None, **kwargs):
        from Testing.Python.test_selected_setup import result
        from shared.target_closure import expand_closure
        from shared.ui_selected_setup import prepare_selected_environment

        # The only open rows are the OS-blocked ones (the closure is kept to "validation", so no asset step is planned).
        report = result(_os_row(), targets=("validation",), blockers=1)
        # R33: the doctor result names the targets it blocks; the owner's run closure is the filtered request.
        report.target_statuses = tuple(SimpleNamespace(target=name, status="blocked", missing_required=("surface_postprocess_runtime",))
                                       for name in blocked_targets)
        owner = self.harness.owner(report, closure=expand_closure(run_targets))
        if os_filtered_run is not None:
            owner._os_filtered_run = os_filtered_run  # R35: a real widget's method, not a Mock's
        owner._onboardingLanguage = lang
        if closure_error is not None:
            closure = owner._run_closure.return_value

            self.closure_raised = 0

            def failing_after_status_is_written():  # earlier callers (the setup plan) still get the closure
                if any(self.temp.glob("setup-history/*/result.json")):
                    self.closure_raised += 1
                    raise closure_error
                return closure

            owner._run_closure.side_effect = failing_after_status_is_written
        context, _ = self.harness.run_preparation(owner, report)
        self.requests = mock.Mock(return_value=list(requests))
        with context, mock.patch("shared.setup_selftest.requests_for_report", self.requests), \
                mock.patch("shared.ui_setup_jobs.start_setup_job",
                           side_effect=job or (lambda *a, **k: self.fail("no job"))), \
                mock.patch("shared.ui_selected_setup._schedule_auto_run") as self.auto_run:
            prepare_selected_environment(owner, report, **kwargs)
        self.record = json.loads(next(self.temp.glob("setup-history/*/result.json")).read_text())
        return owner

    def test_b2fix_os_F1_r33_an_os_block_alone_starts_the_auto_run_when_the_filtered_targets_are_clear(self):
        """F1 flipped by R33: the 'ready' label keeps the discount, and the auto-run starts when the preflight blockers
        of the targets that Run sends (without the OS-skipped Surface postprocess) are empty. The Run click uses the
        same test (``preflight_blockers_for_targets`` on the filtered targets), so Prepare and Run cannot loop."""
        self.prepare(auto_run_after=True, blocked_targets=("surface_postprocess",))
        self.assertEqual(self.record["status"], "ready")
        self.auto_run.assert_called_once()

    def test_r33_a_blocker_left_in_the_filtered_targets_does_not_start_the_auto_run(self):
        """R33 no-loop: the doctor still blocks a target that Run sends: Run would stop at preflight again, so no auto-run."""
        self.prepare(auto_run_after=True, blocked_targets=("surface_postprocess", "validation"))
        self.assertEqual(self.record["status"], "ready")
        self.auto_run.assert_not_called()

    def test_p2_r33guard_a_failing_run_closure_means_no_auto_run_and_no_exception(self):
        """P2-R33guard: ``owner._run_closure()`` raising must not escape ``record_readiness``; no auto-run starts."""
        owner = self.prepare(auto_run_after=True, closure_error=RuntimeError("closure failed"))
        self.assertGreaterEqual(self.closure_raised, 1)  # the closure really raised inside record_readiness
        self.assertEqual(self.record["status"], "ready")  # the status was already written
        self.auto_run.assert_not_called()
        self.assertTrue(any("closure failed" in str(call.args[0]) for call in owner.appendLog.call_args_list))

    def test_b2fix_os_F2_ready_needs_the_functional_self_test_also_with_os_blocked_rows(self):
        """F2 (Opus P1-2): functional_check used the raw count and skipped the self-test; a failed test is not ready."""
        self.prepare(requests=[{"python": "python"}],
                     job=lambda widget, title, commands, done: done("failed", "Synthetic self-test failed", None))
        self.requests.assert_called_once()
        self.assertEqual(self.record["status"], "failed")

    def test_b2fix_os_F8_readiness_warning_names_the_skip_in_chinese(self):
        """F8 (Codex P2): the warning appended to the Chinese status was English (label and reason)."""
        owner = self.prepare(lang="zh")
        message = owner._setStatus.call_args.args[1]
        self.assertIn("表面后处理", message)
        self.assertIn(BLOCKED["reason_zh"], message)
        self.assertNotIn("Surface postprocessing components", message)
        self.assertNotIn(BLOCKED["reason"], message)
        english = self.prepare(lang="en")._setStatus.call_args.args[1]
        self.assertIn("Surface postprocess", english)
        self.assertIn(BLOCKED["reason"], english)



class R35RealWidgetReadinessTest(RunClickCase):
    def test_r35_readiness_warning_names_saf_when_the_widget_filters_the_run(self):
        """R35 (coverage): the readiness warning built from a real widget's ``_os_filtered_run()`` (csd_act,saf) names SAF,
        in English and Chinese. The Mock owner of PrepareReadinessTest never reached the label code."""
        from shared.algorithm_selection import LABELS

        widget = self.widget(targetTractography=True, orchestrationTractographyBackend="csd_act,saf")
        readiness = PrepareReadinessTest("test_b2fix_os_F8_readiness_warning_names_the_skip_in_chinese")
        readiness.setUp()
        self.addCleanup(readiness.doCleanups)
        with mock.patch("shared.surface_runtime.surface_postprocess_os_skip", return_value=BLOCKED):
            for lang in ("en", "zh"):
                with self.subTest(lang=lang):
                    owner = readiness.prepare(lang=lang, os_filtered_run=widget._os_filtered_run)
                    message = owner._setStatus.call_args.args[1]
                    self.assertIn(LABELS["saf"], message)
                    self.assertIn(BLOCKED["reason_zh"] if lang == "zh" else BLOCKED["reason"], message)


class R40ChooserForDownloadRemedyTest(MacCase):
    def test_r40_an_os_blocked_row_with_remedy_download_offers_the_freesurfer_chooser(self):
        """R40 (Codex r1 P2): decision 5 asks for the chooser on every OS-blocked row, also remedy 'download'. The skip
        rules stay: ``os_blocked_without_remedy`` is still False for it."""
        from shared.ui_environment_panel import (environment_item_button_text, environment_item_button_tooltip,
                                                 os_blocked_without_remedy)

        row = _os_row()
        row.details = dict(row.details, remedy="download")
        self.assertFalse(os_blocked_without_remedy(row))
        self.assertEqual(environment_item_button_text(row), "Choose FreeSurfer folder")
        self.assertEqual(environment_item_button_text(row, zh=True), "选择 FreeSurfer 文件夹")
        self.assertIn("FreeSurfer", environment_item_button_tooltip(row))
        self.assertIn("FreeSurfer", environment_item_button_tooltip(row, zh=True))
        widget = _import_module_widget(self).SharedWidgetMixin()
        widget._is_model_resource_item = lambda item: False
        self.assertEqual(type(widget)._environment_setting_for_item(widget, row), ("postprocess_freesurfer_home", "dir"))

# --------------------------------------------------------------------------- F3 tooltip


class F3TooltipTest(MacCase):
    def test_b2fix_os_F3_surface_postprocess_tooltip_keeps_its_translation(self):
        """F3 (Opus P1-3): the first tooltip was stored and written back on every refresh, so a language switch
        lost the translated tooltip on every platform. Without a block the onboarding text of the language is shown."""
        from shared.ui_compact import _refresh_surface_postprocess_tooltip
        from shared.ui_onboarding import onboarding_text

        class Widget:
            def __init__(self, tooltip):
                self.enabled, self.toolTip = True, tooltip

            def setEnabled(self, value):
                self.enabled = bool(value)

            def setToolTip(self, value):
                self.toolTip = value

        checkbox = Widget("UI-file English tooltip")
        owner = SimpleNamespace(_environment_dependency_path_kwargs=lambda: {}, _surfacePostprocessLabel=Widget(""))
        ui = SimpleNamespace(targetSurfacePostprocessCheckBox=checkbox)
        self.mac("15.1")
        _refresh_surface_postprocess_tooltip(owner, ui, False)
        checkbox.setToolTip(onboarding_text("zh", "surface_postprocess_tooltip"))  # apply_onboarding_language
        _refresh_surface_postprocess_tooltip(owner, ui, True)  # then apply_compact_language refreshes the rows
        self.assertEqual(checkbox.toolTip, onboarding_text("zh", "surface_postprocess_tooltip"))
        self.mac("13.4")
        _refresh_surface_postprocess_tooltip(owner, ui, True)
        self.assertIn("15.0", checkbox.toolTip)
        self.mac("15.1")
        _refresh_surface_postprocess_tooltip(owner, ui, False)
        self.assertEqual(checkbox.toolTip, onboarding_text("en", "surface_postprocess_tooltip"))


# --------------------------------------------------------------------------- F4, F5 runtime state


class F4F5RuntimeStateTest(MacCase):
    def test_b2fix_os_F4_the_doctor_uses_the_configured_asset_root(self):
        """F4 (Codex P1-b): an unpublished 13.0 record whose archive is in the configured model_assets_dir is remedy
        'download' (on-demand and Run said so) but the inspector looked in the default asset folder: remedy 'none'."""
        from shared.environment import EnvironmentDoctorConfig, run_environment_doctor

        self.fake_catalog("13.0", published=False)
        self.mac("13.4")
        custom = self.root / "custom-assets"
        archive = custom / _catalog_record()["asset"]
        archive.parent.mkdir(parents=True)
        archive.write_bytes(b"archive")
        licence = self.root / "license.txt"
        licence.write_text("user@example.edu\n12345\n*Cexample\n FSexample\n")  # R37: the layout usable_license accepts
        with mock.patch("shared.environment.build_dependency_specs", return_value=()), \
                mock.patch("shared.surface_license.resolve_surface_license", return_value=licence), \
                mock.patch("subprocess.run", side_effect=AssertionError("probe must not start")):
            result = run_environment_doctor(EnvironmentDoctorConfig(
                targets=("surface_postprocess",), repo_root=REPO_ROOT, model_assets_dir=custom))
        row = {item.key: item for item in result.statuses}["surface_postprocess_runtime"]
        self.assertEqual(row.details["remedy"], "download")
        self.assertTrue(row.details["build_required"])

    def test_b2fix_os_F5_os_blocked_default_prefix_runtime_is_replaceable_by_a_catalog_download(self):
        """F5 (Codex P1-c): an installed macOS-15 runtime in the default prefix forced remedy 'none' although the
        catalog offers a 13.0 build. prebuilt_surface.prepare() validates and replaces that prefix, so the remedy is
        'download': the on-demand item has the catalog size and the Run does not skip the step."""
        from shared.surface_runtime import surface_postprocess_os_skip, surface_runtime_state

        installed = make_surface_bundle(self.root / "user-cache", minos=(15, 0))
        installed.rename(self.prefix)
        self.fake_catalog("13.0")
        self.mac("13.4")
        self.atlas_present(True)
        state = surface_runtime_state()
        self.assertEqual((state["state"], state["remedy"]), ("os_blocked", "download"))
        self.assertEqual(state["download_bytes"], _catalog_record()["bytes"])
        self.assertIsNone(surface_postprocess_os_skip({}))
        self.assertEqual([item["size_bytes"] for item in self.surface_items()], [_catalog_record()["bytes"]])

    def test_b2fix_os_F5_an_explicit_blocked_runtime_stays_remedy_none(self):
        """F5 scope: a path the user set is kept by the resolver, so a download cannot replace it."""
        from shared.surface_runtime import surface_runtime_state

        explicit = make_surface_bundle(self.root / "mine", minos=(15, 0))
        self.fake_catalog("13.0")
        self.mac("13.4")
        state = surface_runtime_state(runtime=explicit)
        self.assertEqual((state["state"], state["remedy"]), ("os_blocked", "none"))


# --------------------------------------------------------------------------- F6 on-demand


class F6OnDemandTest(RunClickCase):
    def items(self, widget):
        from shared import ui_on_demand_resources as od

        return {item["id"]: item for item in od.detect_missing_task_resources(widget)}

    def test_b2fix_os_F6_blocked_surface_postprocess_adds_no_surface_weights_item(self):
        """F6 (Codex P1-d): the closure of the blocked step still added the 223 MB DDSurfer weights item."""
        self.mac("13.4")
        self.atlas_present(False)
        widget = self.widget(targetSurfacePostprocess=True, targetMicrostructure=False)
        items = self.items(widget)
        self.assertNotIn("surface", items)
        self.assertNotIn("surface_postprocess", items)

    def test_b2fix_os_F6_ticked_ddsurfer_keeps_its_weights_item(self):
        """F6 scope: a prerequisite that a runnable target selects by itself stays."""
        self.mac("13.4")
        self.atlas_present(False)
        widget = self.widget(targetSurfacePostprocess=True, targetSurface=True, targetMicrostructure=False)
        self.assertIn("surface", self.items(widget))


# --------------------------------------------------------------------------- R39 blocker count


class R39BlockerCountTest(MacCase):
    """R39: the status line, the colour and the summary use the readiness count, not the raw blocker count."""

    def result(self):
        return SimpleNamespace(targets=("surface_postprocess",), statuses=(_os_row(),), blocker_count=1,
                               runnable_targets=(), blocked_targets=("surface_postprocess",),
                               missing_python_packages=(), missing_external_groups=(), tracking_backend_blockers={})

    def test_r39_the_summary_and_detail_text_do_not_count_the_os_blocked_row(self):
        from shared.ui_environment_panel import environment_detail_lines, environment_summary_text

        result = self.result()
        self.assertIn("0 required missing", environment_summary_text(result))
        self.assertTrue(any("missing required items: 0;" in line for line in environment_detail_lines(result)))

    def test_r39_the_status_line_is_not_an_error_when_only_the_os_blocked_row_is_missing(self):
        mw = _import_module_widget(self)
        widget = mw.SharedWidgetMixin()
        statuses = []
        widget._update_onboarding_dashboard = lambda result: None
        widget._setStatus = lambda kind, message: statuses.append((kind, message))
        widget._evaluateInputs = lambda: (True, [])
        widget._selected_workflows = lambda: ["Surface postprocess"]
        widget._update_environment_status(self.result())
        self.assertEqual(statuses[0][0], "ready", statuses)
        self.assertNotIn("missing required", statuses[0][1])

    def test_r39_the_result_label_is_not_error_coloured_for_only_the_os_blocked_row(self):
        mw = _import_module_widget(self)
        widget = mw.SharedWidgetMixin()
        label = mock.Mock()
        widget.ui = SimpleNamespace(environmentResultLabel=label)
        with mock.patch("shared.ui_styles.is_dark_mode", return_value=False):
            widget._update_environment_result_label(self.result())
        self.assertNotIn("#C62828", label.setStyleSheet.call_args.args[0])
        label.setText.assert_called_once()


# --------------------------------------------------------------------------- F7 chooser


class F7ChooserTest(MacCase):
    def test_b2fix_os_F7_choose_freesurfer_folder_clears_the_blocked_runtime_override(self):
        """F7 (Codex P1-e): the resolver prefers postprocess_runtime, so the chosen FreeSurfer folder had no effect."""
        mw = _import_module_widget(self)
        widget = mw.SharedWidgetMixin()
        saved, logged = [], []
        runtime_edit, home_edit = mock.Mock(), mock.Mock()
        widget._environmentPathLineEdits = {"postprocess_runtime": runtime_edit,
                                            "postprocess_freesurfer_home": home_edit}
        widget._is_model_resource_item = lambda item: False
        widget._read_environment_path_setting = lambda key: {"postprocess_runtime": "/blocked/runtime"}.get(key, "")
        widget._line_edit_text = lambda edit: "/blocked/runtime" if edit is runtime_edit else ""
        widget._save_environment_path_setting = lambda key, value: saved.append((key, value))
        widget.appendLog = logged.append
        seen = {}
        widget._run_environment_dependency_check = lambda: seen.setdefault("runtime_edit", runtime_edit.setText.call_args)
        widget._show_environment_results_dialog = lambda result: None
        mw.qt.QFileDialog.getExistingDirectory.return_value = "/Applications/freesurfer"
        row = _os_row()
        self.assertTrue(widget._configure_path_for_environment_item(row))
        self.assertIn(("postprocess_freesurfer_home", "/Applications/freesurfer"), saved)
        self.assertIn(("postprocess_runtime", ""), saved)
        self.assertEqual(seen["runtime_edit"], mock.call(""))  # cleared before the re-check reads the widgets
        # Another row keeps the override.
        saved.clear()
        other = SimpleNamespace(**dict(vars(row), key="env:freesurfer_home", install_group="freesurfer", details={}))
        widget._configure_path_for_environment_item(other)
        self.assertNotIn(("postprocess_runtime", ""), saved)

    def test_r36_the_cleared_runtime_log_line_is_chinese_for_a_chinese_widget(self):
        """R36: the F7 'Cleared postprocess_runtime' log line follows _onboardingLanguage like the OS skip lines."""
        for lang, needle in (("zh", "已清除"), ("en", "Cleared postprocess_runtime")):
            with self.subTest(lang=lang):
                mw = _import_module_widget(self)
                widget = mw.SharedWidgetMixin()
                logged = []
                runtime_edit = mock.Mock()
                widget._onboardingLanguage = lang
                widget._environmentPathLineEdits = {"postprocess_runtime": runtime_edit,
                                                    "postprocess_freesurfer_home": mock.Mock()}
                widget._is_model_resource_item = lambda item: False
                widget._read_environment_path_setting = lambda key: {"postprocess_runtime": "/blocked/runtime"}.get(key, "")
                widget._line_edit_text = lambda edit: "/blocked/runtime" if edit is runtime_edit else ""
                widget._save_environment_path_setting = lambda key, value: None
                widget.appendLog = logged.append
                widget._run_environment_dependency_check = lambda: None
                widget._show_environment_results_dialog = lambda result: None
                mw.qt.QFileDialog.getExistingDirectory.return_value = "/Applications/freesurfer"
                self.assertTrue(widget._configure_path_for_environment_item(_os_row()))
                line = [text for text in logged if "postprocess_runtime" in text and "/blocked/runtime" in text]
                self.assertEqual(len(line), 1, logged)
                self.assertIn(needle, line[0])
                if lang == "zh":
                    self.assertNotIn("Cleared", line[0])

    def test_b2fix_os_F7b_choose_freesurfer_folder_clears_a_stored_override_that_the_reader_hides(self):
        """F7 re-review (item not complete): after a restart the REAL reader hides the OS-blocked runtime override, so the
        guard saw an empty value and left it in QSettings and in the shared JSON config. The chooser clears both stores."""
        self.mac("13.4")
        mw = _import_module_widget(self)
        values = {}

        class Settings:  # the QSettings stand-in: a plain dict behind value/setValue/remove
            def value(self, key, default=None):
                return values.get(key, default)

            def setValue(self, key, value):
                values[key] = value

            def remove(self, key):
                values.pop(key, None)

        mw.slicer.app.userSettings.return_value = Settings()
        config_path = self.root / "user_config.json"
        env = mock.patch.dict("os.environ", {"SLICERDSPACE_USER_CONFIG": str(config_path)})
        env.start()
        self.addCleanup(env.stop)
        widget = mw.SharedWidgetMixin()
        key = widget._environment_settings_key("postprocess_runtime")
        blocked_runtime = self.bundle.as_posix()  # a real runtime directory whose binaries need macOS 15.0
        values[key] = blocked_runtime
        mw.update_user_config({"external_dependencies": {"postprocess_runtime": blocked_runtime}})
        logged = []
        widget.appendLog = logged.append
        # The real reader shows nothing for it (this is the state after a Slicer restart).
        self.assertEqual(widget._read_environment_path_setting("postprocess_runtime"), "")
        self.assertEqual(values.get(key), blocked_runtime)
        runtime_edit = mock.Mock()
        runtime_edit.text = ""
        widget._environmentPathLineEdits = {"postprocess_runtime": runtime_edit, "postprocess_freesurfer_home": mock.Mock()}
        widget._is_model_resource_item = lambda item: False
        widget._run_environment_dependency_check = lambda: None
        mw.qt.QFileDialog.getExistingDirectory.return_value = "/Applications/freesurfer"
        self.assertTrue(widget._configure_path_for_environment_item(_os_row()))
        self.assertNotIn(key, values)  # QSettings
        stored = mw.load_user_config().get("external_dependencies") or {}
        self.assertFalse(stored.get("postprocess_runtime"))  # shared JSON config
        self.assertEqual(values.get(widget._environment_settings_key("postprocess_freesurfer_home")),
                         "/Applications/freesurfer")
        self.assertTrue(any("Cleared postprocess_runtime" in line and blocked_runtime in line for line in logged), logged)
        # Nothing stored: nothing cleared, nothing logged.
        logged.clear()
        self.assertTrue(widget._configure_path_for_environment_item(_os_row()))
        self.assertFalse(any("Cleared postprocess_runtime" in line for line in logged), logged)

    def test_r40_choose_freesurfer_folder_clears_a_hidden_override_on_a_download_row(self):
        """R40 review fix (Codex P1): a 'download' row means the doctor got no explicit runtime, not that none is stored. After
        a restart the reader hides an incompatible stored override; the chooser must clear it (QSettings and shared config)
        also for a download row, or after a macOS upgrade the old runtime wins over the chosen FreeSurfer folder."""
        self.mac("13.4")
        mw = _import_module_widget(self)
        values = {}

        class Settings:
            def value(self, key, default=None):
                return values.get(key, default)

            def setValue(self, key, value):
                values[key] = value

            def remove(self, key):
                values.pop(key, None)

        mw.slicer.app.userSettings.return_value = Settings()
        env = mock.patch.dict("os.environ", {"SLICERDSPACE_USER_CONFIG": str(self.root / "user_config.json")})
        env.start()
        self.addCleanup(env.stop)
        widget = mw.SharedWidgetMixin()
        key = widget._environment_settings_key("postprocess_runtime")
        blocked_runtime = self.bundle.as_posix()
        values[key] = blocked_runtime
        mw.update_user_config({"external_dependencies": {"postprocess_runtime": blocked_runtime}})
        widget.appendLog = lambda text: None
        self.assertEqual(widget._read_environment_path_setting("postprocess_runtime"), "")  # hidden, still stored
        runtime_edit = mock.Mock()
        runtime_edit.text = ""
        widget._environmentPathLineEdits = {"postprocess_runtime": runtime_edit, "postprocess_freesurfer_home": mock.Mock()}
        widget._is_model_resource_item = lambda item: False
        widget._run_environment_dependency_check = lambda: None
        mw.qt.QFileDialog.getExistingDirectory.return_value = "/Applications/freesurfer"
        row = _os_row()
        row.details = dict(row.details, remedy="download")
        self.assertTrue(widget._configure_path_for_environment_item(row))
        self.assertNotIn(key, values)
        self.assertFalse((mw.load_user_config().get("external_dependencies") or {}).get("postprocess_runtime"))
        self.assertEqual(values.get(widget._environment_settings_key("postprocess_freesurfer_home")),
                         "/Applications/freesurfer")


if __name__ == "__main__":
    unittest.main()
