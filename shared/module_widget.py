"""Common scripted-module widget glue for SlicerDSpace."""

from __future__ import annotations

import importlib.util
import os
import json
import platform
import shutil
import sys
import tempfile
from pathlib import Path
from collections import deque
from datetime import datetime, timezone
from time import monotonic
from typing import Any, List, Optional

import qt
import slicer
import vtk
from qt import QPixmap, QSignalBlocker

from shared.dependency_config import UI_DEPENDENCY_PATHS
from shared.docs import doc_path
from shared.input_import import InputImportConfig, prepare_inputs
from shared.model_assets import model_asset_path_or_none
from shared.ui_error_dialogs import show_actionable_error_dialog
from shared.ui_close_guard import install_close_guard, uninstall_close_guard
from shared.ui_compact import close_input_format_help_popovers, install_compact_layout
from shared.ui_help_button import close_help_popup
from shared.ui_environment_dialog import show_environment_results_dialog
from shared.ui_environment_paths import (
    add_environment_path_row,
    add_environment_section_header,
    add_environment_subsection_label,
    add_model_assets_row,
    install_environment_dependency_path_controls,
)
from shared.ui_environment_panel import (
    dependency_profile_payload,
    environment_detail_lines,
    environment_item_text,
    environment_missing_items,
    environment_path_status_from_dependencies,
    environment_path_status_style,
    environment_summary_text,
    external_dependencies_from_profile,
    format_detected_source,
    model_assets_provenance_text,
    optional_backend_label_styles,
    optional_backend_widget_style,
    path_status_dependencies,
    python_install_target_text,
    readiness_blocker_count,
)
from shared.ui_prepare_inputs import install_prepare_inputs_panel
from shared.run_history import manifest_path_for_plan
from shared.topup_parameters import (
    PHASE_ENCODING_CHOICES,
    TopupValidation,
    route_uses_topup,
    topup_summary_text,
    validate_topup_parameters,
)
from shared.ui_run_history import (
    browse_run_directory,
    dock_results_body,
    on_run_combo_changed,
    poll_run_progress,
    refresh_run_history,
    set_live_stage_text,
    set_run_state,
    start_progress_polling,
    stop_progress_polling,
    stop_run_animation,
    validated_selected_manifest,
)
from shared.subject_id import effective_subject_id
from shared.ui_run_state import (
    gui_brain_mask_required,
    parse_live_stage_from_log_line,
    run_button_state,
    run_state_from_manifest_status,
)
from shared.ui_output_loading import qbytearray_to_text
from shared.ui_input_inspection import inspect_input_directory
from shared.ui_parameter_sync import sync_parameter_node_to_ui
from shared.brain_mask import REMOVED_BRAIN_MASK_BACKENDS
from shared.ui_workflow_text import BRAIN_MASK_BACKEND_TEXT_KEYS, PNL_MASK_ROUTE_TEXT_KEYS
from shared.ui_run_controller import (
    BackendSelection,
    ProductTargetFlags,
    RunSelection,
    active_bundle_backend_sections,
    build_background_cli_args,
    build_batch_run_kwargs,
    build_batch_background_cli_args,
    build_single_subject_run_kwargs,
    WORKER_ABNORMAL_EXIT_MARKER,
    WorkerLiveness,
    actionable_plan_blockers,
    cancelled_manifest_path_and_payload,
    classify_background_run_outcome,
    format_heartbeat_status,
    format_last_output,
    default_run_name_for_backend,
    extract_background_manifest_path,
    filter_run_for_data,
    is_auto_generated_run_name,
    compress_mrtrix_dense_value,
    microstructure_dti_enabled,
    microstructure_ifw_enabled,
    microstructure_stage_flags,
    microstructure_optional_stage_flags,
    parse_ifw_echo_time_ms,
    parse_manifest_line,
    blocked_plan_items,
    blocked_plan_log_text,
    environment_blockers_from_plan,
    modal_plan_warnings,
    partial_run_notice_text,
    plan_notice_text,
    plan_warning_lines,
    preflight_blockers_for_targets,
    resolve_single_subject_output_root,
    named_subject_folder,
    resolve_single_subject_workspace_root,
    sibling_subject_folder,
    runnable_targets_from_plan,
    rows_from_batch_manifest,
    rows_from_plan,
    rows_from_result,
    rows_from_single_subject_manifest,
    run_summary_from_manifest,
    selected_closure,
    selected_environment_targets,
    selected_orchestrator_targets,
    selected_product_targets,
    selected_products_summary,
    selected_workflows,
    streamline_control_state,
    task_keys_for_running_line,
    validate_batch_run_options,
    validate_single_subject_inputs,
    worker_kill_info,
    worker_killed_message,
    worker_silence_message,
)
from shared.ui_settings import coerce_user_setting_value, common_user_setting_specs, consume_user_defaults_request
from shared.ui_status_log import (
    append_log,
    apply_widget_styles,
    configure_log_widget,
    install_theme_change_listener,
    set_existing_report_path,
    set_run_progress_message,
    set_run_summary_message,
    set_status,
    uninstall_theme_change_listener,
)
from shared.ui_background_process import (
    Utf8StreamDecoder,
    background_process_env_overrides,
    build_background_run_context,
    qprocess_is_running,
)
from shared.process_group import capture_process_group_id, finish_process_group, grouped_launch_command, kill_process_tree
from shared.ui_run_status_panel import (
    install_run_status_panel,
    mark_unfinished_rows,
    row_open_path,
    set_run_status_table_rows,
    table_item,
    update_run_status_table_item,
)
from shared.ui_onboarding import (
    LANGUAGE_SETTING,
    apply_onboarding_language,
    capability_dashboard_text,
    dependency_ui_text,
    diagnostic_report_text,
    install_onboarding_panel,
    normalized_language,
    onboarding_text,
    prepare_demo_for_owner,
    show_first_run_wizard,
    translated_ui_message,
)
from shared.user_config import (
    canonical_microstructure_stages,
    default_user_config_path,
    extension_root_for_module,
    load_user_config,
    prune_stale_bundled_dependencies,
    selected_microstructure_stages,
    update_user_config,
    write_user_config,
)
from shared.ui_environment_check import start_environment_check


ENVIRONMENT_DEPENDENCY_PATHS = UI_DEPENDENCY_PATHS


def _close_algorithm_picker(owner) -> None:
    """popup-mac: an open algorithm picker is discarded and closed, so its macOS wait loop ends with the module."""

    try:
        from shared.ui_algorithm_picker import close_algorithm_picker

        close_algorithm_picker(owner)
    except Exception:
        pass


class _SurfaceOsBlock:
    """b2-os F1: why the Run leaves out ``name``: Surface postprocess cannot run on this OS (remedy 'none').

    ``name`` is ``surface_postprocess``, ``saf`` (the tracking algorithm) or a product target that needs the step.
    """

    def __init__(self, state, name):
        self.state, self.name = dict(state or {}), name

    @staticmethod
    def _zh(lang):
        return str(lang or "").lower().startswith("zh")

    def reason(self, lang="en"):
        return str((self.state.get("reason_zh") if self._zh(lang) else None) or self.state.get("reason") or "")

    def label(self, lang="en"):
        if self.name == "saf":
            from shared.algorithm_selection import LABELS
            return LABELS["saf"]
        return onboarding_text("zh" if self._zh(lang) else "en", self.name)

    def text(self, lang="en"):
        if self.name == "surface_postprocess":
            return self.reason(lang)
        if self._zh(lang):
            return "需要表面后处理，而本机无法运行表面后处理：" + self.reason(lang)
        return "needs Surface postprocess, which cannot run on this Mac: " + self.reason(lang)

    def log_line(self, lang="en"):
        if self._zh(lang):
            return f"已跳过 {self.label(lang)}：{self.text(lang)}"
        return f"Skipped {self.label(lang)}: {self.text(lang)}"

    def nothing_to_run(self, lang, labels):
        if self._zh(lang):
            return f"本机没有可运行的分析：已跳过 {'、'.join(labels)}。{self.reason(lang)}"
        return f"Nothing to run on this Mac: skipped {', '.join(labels)}. {self.reason(lang)}"


class SharedWidgetMixin:
    """Shared UI helpers used across the unified SlicerDSpace widget."""

    def _connect_common_ui(self) -> None:
        slicer.app.connect("aboutToQuit()", self.cleanup)
        try:
            install_close_guard(self)
        except Exception:
            pass
        if hasattr(self.ui, "runSelectedButton"):
            self.ui.runSelectedButton.connect("clicked()", self._onRunSelectedClicked)
        if hasattr(self.ui, "validateButton"):
            self.ui.validateButton.connect("clicked()", self._onValidateClicked)
        if hasattr(self.ui, "clearLogButton"):
            self.ui.clearLogButton.connect("clicked()", self._onClearLogClicked)
        if hasattr(self.ui, "unifiedTorchDeviceComboBox"):
            self.ui.unifiedTorchDeviceComboBox.currentIndexChanged.connect(self._onUnifiedTorchDeviceChanged)
        if hasattr(self.ui, "orchestrationTractographyBackendComboBox"):
            self.ui.orchestrationTractographyBackendComboBox.currentTextChanged.connect(
                self._onTractographyBackendChanged
            )
        if hasattr(self.ui, "orchestrationBundleBackendComboBox"):
            self.ui.orchestrationBundleBackendComboBox.currentTextChanged.connect(
                self._onBundleBackendChanged
            )
        if hasattr(self.ui, "orchestrationSelectStreamlinesSpinBox"):
            self.ui.orchestrationSelectStreamlinesSpinBox.valueChanged.connect(
                self._onSelectStreamlinesChanged
            )
        if hasattr(self.ui, "batchRootPath"):
            try:
                self.ui.batchRootPath.currentPathChanged.connect(self._onBatchRootPathChanged)
            except Exception:
                self.ui.batchRootPath.connect("currentPathChanged(QString)", self._onBatchRootPathChanged)
        if hasattr(self.ui, "wmaInputTractographyPath"):
            try:
                self.ui.wmaInputTractographyPath.currentPathChanged.connect(
                    self._onWmaInputTractographyPathChanged
                )
            except Exception:
                self.ui.wmaInputTractographyPath.connect(
                    "currentPathChanged(QString)", self._onWmaInputTractographyPathChanged
                )
        self._connect_brain_mask_ui()
        self._connect_microstructure_stage_ui()
        self._connect_topup_ui()

    def _connect_microstructure_stage_ui(self) -> None:
        for name in ("orchestrationFreeWaterCheckBox", "orchestrationNoddiCheckBox", "orchestrationDkiCheckBox",
                     "orchestrationIfwCheckBox"):
            checkbox = getattr(self.ui, name, None)
            if checkbox is not None:
                checkbox.toggled.connect(self._onOptionalMicrostructureStageChanged)
        # T-C2: the T2 values are fixed in code (Cho et al.); the GUI only shows them.
        from microstructure.ifw import IFW_T2_CSF_MS, IFW_T2_GM_MS
        for name, value in (("orchestrationIfwT2TissueLineEdit", IFW_T2_GM_MS),
                            ("orchestrationIfwT2CsfLineEdit", IFW_T2_CSF_MS)):
            field = getattr(self.ui, name, None)
            if field is not None:
                field.setText(f"{value:g}")
                field.setReadOnly(True)
        echo_time = getattr(self.ui, "orchestrationIfwEchoTimeLineEdit", None)
        if echo_time is not None:
            echo_time.textChanged.connect(self._onIfwEchoTimeChanged)

    def _onIfwEchoTimeChanged(self, text: str) -> None:
        self._update_parameter_node("orchestrationIfwEchoTimeMs", str(text or "").strip())
        self._schedule_common_user_settings_save()

    def _onOptionalMicrostructureStageChanged(self, _checked: bool) -> None:
        node = self._parameterNode
        if not node:
            return
        current_selected = set(selected_microstructure_stages(node.orchestrationMicrostructureStages or "dti"))
        stages = ["dti"] if "dti" in current_selected else []
        for name, stage in (
            ("orchestrationFreeWaterCheckBox", "freewater"),
            ("orchestrationNoddiCheckBox", "noddi"),
            ("orchestrationDkiCheckBox", "dki"),
            ("orchestrationIfwCheckBox", "ifw"),
        ):
            checkbox = getattr(self.ui, name, None)
            if checkbox is not None and checkbox.isChecked():
                stages.append(stage)
        if not stages:
            stages = ["dti"]
        with slicer.util.NodeModify(node):
            node.orchestrationMicrostructureStages = ",".join(stages)
            node.orchestrationRunFreeWater = "freewater" in stages
            node.orchestrationRunNoddi = "noddi" in stages
            node.orchestrationRunDki = "dki" in stages
            node.orchestrationRunIfw = "ifw" in stages

    def _connect_brain_mask_ui(self) -> None:
        """Keep readable masking labels separate from canonical backend values."""

        route_combo = getattr(self.ui, "pnlMaskRouteComboBox", None)
        if route_combo is not None:
            # SC-1b: the route is an advanced choice with its own label; "native (experimental)" is only a label.
            blocker = QSignalBlocker(route_combo)
            route_combo.clear()
            for route, key in PNL_MASK_ROUTE_TEXT_KEYS.items():
                route_combo.addItem(onboarding_text(getattr(self, "_onboardingLanguage", "en"), key), route)
            del blocker
            route_combo.currentIndexChanged.connect(self._onPnlMaskRouteChanged)
        combo = getattr(self.ui, "brainMaskBackendComboBox", None)
        if combo is None:
            return
        blocker = QSignalBlocker(combo)
        combo.clear()
        for backend, key in BRAIN_MASK_BACKEND_TEXT_KEYS.items():
            combo.addItem(onboarding_text(getattr(self, "_onboardingLanguage", "en"), key), backend)
        combo.setSizeAdjustPolicy(qt.QComboBox.AdjustToMinimumContentsLengthWithIcon)
        combo.setMinimumContentsLength(8)
        del blocker
        combo.currentIndexChanged.connect(self._onBrainMaskBackendChanged)
        if hasattr(combo, "activated"):
            def _on_mask_activated(_index: int) -> None:
                if hasattr(qt, "QTimer"):
                    from shared.ui_on_demand_resources import maybe_prompt_on_demand_install

                    qt.QTimer.singleShot(0, lambda: maybe_prompt_on_demand_install(self))

            combo.activated.connect(_on_mask_activated)
        self._update_pnl_route_visibility("pnl_cnn")

    def _update_pnl_route_visibility(self, backend: str) -> None:
        """SC-1b: the PNL route choice is shown only for the pnl_cnn backend."""
        target_visible = backend == "pnl_cnn"
        changed = False
        for name in ("pnlMaskRouteLabel", "pnlMaskRouteComboBox"):
            widget = getattr(self.ui, name, None)
            if widget is not None and widget.visible != target_visible:
                widget.setVisible(target_visible)
                changed = True
        if changed and hasattr(self, "_fitAdvancedPage"):
            self._fitAdvancedPage()

    def _onPnlMaskRouteChanged(self, index: int) -> None:
        combo = getattr(self.ui, "pnlMaskRouteComboBox", None)
        if combo is None or index < 0:
            return
        route = str(combo.itemData(index) or "")
        if route not in PNL_MASK_ROUTE_TEXT_KEYS:
            return
        self._lastEnvironmentResult = None
        self._lastEnvironmentSignature = None
        self._update_parameter_node("pnlMaskRoute", route)

    def _onBrainMaskBackendChanged(self, index: int) -> None:
        combo = getattr(self.ui, "brainMaskBackendComboBox", None)
        if combo is None or index < 0:
            return
        backend = str(combo.itemData(index) or "")
        if backend not in BRAIN_MASK_BACKEND_TEXT_KEYS:
            return
        self._lastEnvironmentResult = None
        self._lastEnvironmentSignature = None
        self._update_pnl_route_visibility(backend)
        self._update_parameter_node("brainMaskBackend", backend)

    def _connect_topup_ui(self) -> None:
        """Bind the distortion-correction widgets to the parameter node by hand.

        The phase-encoding combo stores canonical values as item data while
        showing readable labels, so it is synchronized explicitly instead of
        through SlicerParameterName.
        """

        combo = getattr(self.ui, "preprocessingPhaseEncodingDirectionComboBox", None)
        if combo is not None and combo.count == 0:
            for value, label in PHASE_ENCODING_CHOICES:
                combo.addItem(label, value)
            # Do not let the longest item label dictate the panel's minimum width.
            combo.setSizeAdjustPolicy(qt.QComboBox.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(8)
            combo.currentIndexChanged.connect(self._onPhaseEncodingDirectionChanged)
        spin = getattr(self.ui, "preprocessingReadoutTimeSpinBox", None)
        if spin is not None:
            spin.valueChanged.connect(self._onReadoutTimeChanged)
        path = getattr(self.ui, "preprocessingReversePhaseB0Path", None)
        if path is not None:
            try:
                path.currentPathChanged.connect(self._onReversePhaseB0Changed)
            except Exception:
                path.connect("currentPathChanged(QString)", self._onReversePhaseB0Changed)

    def _onPhaseEncodingDirectionChanged(self, index: int) -> None:
        combo = getattr(self.ui, "preprocessingPhaseEncodingDirectionComboBox", None)
        value = str(combo.itemData(index) or "") if combo is not None and index >= 0 else ""
        self._update_parameter_node("preprocessingPhaseEncodingDirection", value)

    def _onReadoutTimeChanged(self, value: float) -> None:
        self._update_parameter_node("preprocessingReadoutTime", float(value or 0.0))

    def _onReversePhaseB0Changed(self, value: str) -> None:
        cleaned = str(value or "").strip()
        self._update_parameter_node("preprocessingReversePhaseB0", cleaned)
        node = getattr(self, "_parameterNode", None)
        if node is None:
            return
        from shared.algorithm_selection import PREPROCESSING, algorithms
        from shared.topup_parameters import topup_unavailable_reason

        is_batch = bool(getattr(node, "batchMode", False))
        if topup_unavailable_reason(cleaned, batch_mode=is_batch):
            raw_stages = str(getattr(node, "orchestrationPreprocessingStages", "") or "").strip()
            if raw_stages:
                chosen = algorithms(raw_stages, PREPROCESSING, "denoise,eddy")
                if "topup" in chosen:
                    kept = [stage for stage in chosen if stage != "topup"]
                    if kept:
                        self._update_parameter_node("orchestrationPreprocessingStages", ",".join(kept))
                    else:
                        self._update_parameter_node("targetPreprocessing", False)

    def _set_batch_mode(self, batch: bool) -> None:
        node = getattr(self, "_parameterNode", None)
        if not node:
            return
        is_batch = bool(batch)
        cleared_reverse = False
        with slicer.util.NodeModify(node):
            node.batchMode = is_batch
            if is_batch:
                if str(getattr(node, "preprocessingReversePhaseB0", "") or "").strip():
                    node.preprocessingReversePhaseB0 = ""
                    cleared_reverse = True
                from shared.topup_parameters import sanitize_unavailable_topup_stage

                sanitize_unavailable_topup_stage(node, batch_mode=True)
        if cleared_reverse:
            self.appendLog(
                "[Preprocessing] Cleared single-subject reverse-PE b=0 image when switching to Batch mode "
                "(Topup requires a per-subject reverse-PE b=0 image)."
            )

    def _sync_combo_data(self, widget, desired: str) -> None:
        if not widget:
            return
        index = widget.findData(desired)
        if index < 0 or widget.currentIndex == index:
            return
        blocker = QSignalBlocker(widget)
        widget.setCurrentIndex(index)
        del blocker

    def _sync_double_spinbox(self, widget, desired: float) -> None:
        if not widget or abs(float(widget.value) - float(desired)) < 1e-12:
            return
        blocker = QSignalBlocker(widget)
        widget.value = float(desired)
        del blocker

    def _effective_output_root_text(
        self,
        output_root_text: str = "",
        *,
        batch_mode: Optional[bool] = None,
    ) -> str:
        node = getattr(self, "_parameterNode", None)
        raw = (output_root_text or ((node.outputDirectory or "") if node else "")).strip()
        if not raw:
            return ""
        if batch_mode is None:
            cohort_experiments = bool(
                node
                and getattr(node, "experimentsEnabled", False)
                and getattr(node, "experimentScope", "subject") == "cohort"
            )
            is_batch = bool(node and (cohort_experiments or getattr(node, "batchMode", False)))
        else:
            is_batch = bool(batch_mode)
        if is_batch:
            return raw
        resolved = resolve_single_subject_output_root(raw, self._effective_subject_id())
        return str(resolved) if resolved is not None else raw

    def _topup_validation(self, *, batch_mode: Optional[bool] = None) -> TopupValidation:
        node = self._parameterNode
        if not node:
            return validate_topup_parameters(preprocessing_selected=False)
        effective_batch_mode = bool(getattr(node, "batchMode", False)) if batch_mode is None else bool(batch_mode)
        return validate_topup_parameters(
            preprocessing_selected=bool(node.targetPreprocessing),
            preprocessing_stages=getattr(node, "orchestrationPreprocessingStages", "") or "",
            phase_encoding_direction=getattr(node, "preprocessingPhaseEncodingDirection", "") or "",
            readout_time=float(getattr(node, "preprocessingReadoutTime", 0.0) or 0.0),
            reverse_phase_b0=getattr(node, "preprocessingReversePhaseB0", "") or "",
            batch_mode=effective_batch_mode,
            # W2b rule 4: the sidecar of the chosen subject decides whether a direction exists.
            subject_root=(getattr(node, "inputDirectory", "") or "").strip() or None,
            output_root=self._effective_output_root_text(batch_mode=effective_batch_mode) or None,
        )

    def _refresh_topup_controls(self) -> TopupValidation:
        """Show the topup group only for the MRtrix3/FSL route and flag bad values."""

        node = self._parameterNode
        validation = self._topup_validation()
        preprocessing_on = bool(node.targetPreprocessing) if node else False
        preprocessing_stages = (getattr(node, "orchestrationPreprocessingStages", "") or "") if node else ""
        group = getattr(self.ui, "topupCollapsibleGroupBox", None)
        if group is not None:
            group.visible = bool(node) and route_uses_topup(preprocessing_on, preprocessing_stages=preprocessing_stages)
        hint = getattr(self.ui, "topupHintLabel", None)
        if hint is not None:
            full_text = topup_summary_text(validation)
            if validation.errors or validation.warnings:
                text = full_text
            else:
                zh = str(getattr(self, "_onboardingLanguage", "en") or "en").startswith("zh")
                text = (
                    "默认从 input/dwi.json 读取参数；提供反向相位 b=0 图像时启用 topup。"
                    if zh
                    else "Leave on 'From sidecar' to read input/dwi.json; set Reverse-PE b=0 to enable topup."
                )
            if hint.text != text:
                hint.setText(text)
            if hasattr(hint, "setToolTip") and hint.toolTip != full_text:
                hint.setToolTip(full_text)
            from shared.ui_styles import is_dark_mode, set_stylesheet_if_changed

            dark = is_dark_mode(hint)
            if dark:
                color = "#FF7B72" if validation.errors else ("#FFB74D" if validation.warnings else "#B8C5D0")
            else:
                color = "#C62828" if validation.errors else ("#E65100" if validation.warnings else "#607D8B")
            set_stylesheet_if_changed(hint, f"QLabel#topupHintLabel {{ color: {color}; }}")
        errors = " ".join(validation.errors).lower()
        self._setWidgetError(getattr(self.ui, "preprocessingPhaseEncodingDirectionComboBox", None), "phase-encoding" in errors)
        self._setWidgetError(getattr(self.ui, "preprocessingReadoutTimeSpinBox", None), "readout" in errors)
        self._setWidgetError(getattr(self.ui, "preprocessingReversePhaseB0Path", None), "reverse-pe" in errors)
        return validation

    def _refresh_run_button_state(self, validation: Optional[TopupValidation] = None) -> None:
        button = getattr(self.ui, "runSelectedButton", None)
        node = self._parameterNode
        if button is None:
            return
        if not node:
            button.enabled = False
            return
        validation = validation or self._topup_validation()
        from shared.ui_prepare_inputs import sync_input_mode
        sync_input_mode(self)
        self._refresh_subject_id_placeholder()
        cohort_experiments = bool(getattr(node, 'experimentsEnabled', False) and
                                  getattr(node, 'experimentScope', 'subject') == 'cohort')
        state = run_button_state(
            pipeline_active=bool(getattr(self, "_pipelineActive", False)),
            selected_targets=self._selected_product_targets(),
            batch_mode=cohort_experiments or bool(getattr(node, "batchMode", False)),
            subject_id=node.subjectId or "",
            subject_root_text=node.inputDirectory or "",
            batch_root_text=(getattr(node, 'experimentRoot', '') if cohort_experiments else getattr(node, "batchRoot", "")) or "",
            topup_errors=validation.errors,
        )
        has_source = bool(self._prepare_inputs_widget_text("source"))
        can_import = has_source and bool(self._selected_product_targets()) and not self._pipelineActive
        button.enabled = (
            (state.enabled or can_import)
            and not getattr(self, "_inputImportPending", False)
            and not getattr(self, "_selectedSetupActive", False)
        )
        button.setToolTip(state.tooltip)
        try:
            self._refresh_input_preview_controls()
        except Exception as exc:
            self.appendLog(f"[Input preview] Could not update the View input button: {exc}")

    def _schedule_run_history_refresh(self) -> None:
        node = self._parameterNode
        if not node:
            return
        key = (
            node.inputDirectory or "",
            node.outputDirectory or "",
            self._effective_subject_id(),
            bool(getattr(node, "batchMode", False)),
            getattr(node, "batchRoot", "") or "",
        )
        if key == getattr(self, "_runHistoryRootsKey", None):
            return
        self._runHistoryRootsKey = key
        timer = getattr(self, "_runHistoryRefreshTimer", None)
        if timer is None:
            timer = qt.QTimer()
            timer.setSingleShot(True)
            timer.setInterval(600)
            timer.connect("timeout()", self._refresh_run_history)
            self._runHistoryRefreshTimer = timer
        timer.start()

    def _on_refresh_inputs_clicked(self) -> None:
        from shared.ui_prepare_inputs import on_refresh_inputs_clicked

        message = on_refresh_inputs_clicked(self)
        try:
            slicer.util.showStatusMessage(message, 3000)
        except Exception:
            pass

    def _refresh_run_history(self, select_path=None) -> None:
        try:
            refresh_run_history(self, select_path=select_path)
        except Exception as exc:
            self.appendLog(f"[Results] Could not scan for previous runs: {exc}")

    def _on_run_history_selection_changed(self) -> None:
        on_run_combo_changed(self)

    def _on_browse_run_directory_clicked(self) -> None:
        browse_run_directory(self)

    def _poll_run_progress(self) -> None:
        poll_run_progress(self)

    def _initialize_common_ui_state(self) -> None:
        self._populateDeviceCombo()
        self._lastProcessEventsAt = 0.0
        self._logLineLimit = 4000
        self._logAppendCount = 0
        self._environmentCacheTtlSeconds = 300.0
        self._lastEnvironmentSignature = None
        self._lastEnvironmentCheckedAt = 0.0
        if hasattr(self.ui, "subjectIdLineEdit"):
            self.ui.subjectIdLineEdit.setClearButtonEnabled(True)
        environment_hint = getattr(self.ui, "environmentHintLabel", None)
        if environment_hint:
            environment_hint.visible = False
        if hasattr(self.ui, "applyButton"):
            self.ui.applyButton.setAutoDefault(True)
            self.ui.applyButton.visible = False

        self._configure_workflow_shell()
        self._hide_legacy_product_panels()
        self._initialize_onboarding_panel()
        self._initialize_prepare_inputs_panel()
        self._initialize_environment_dependency_path_controls()
        self._initialize_product_selection_summary()
        self._initialize_run_status_panel()
        self._initialize_background_run_controls()
        install_compact_layout(self)
        from shared.ui_regions import install_region_panel
        install_region_panel(self)
        from shared.ui_advanced_layout import install_advanced_categories
        install_advanced_categories(self)
        self._apply_slicerddsurfer_ui_style()
        install_theme_change_listener(self)
        self._configure_log_widget()
        self._refresh_advanced_run_settings()
        apply_onboarding_language(self, getattr(self, "_onboardingLanguage", "en"))

        for widget_name in (
            "surfaceOptionsSectionLabel",
            "predictModeLabel",
            "predictModeComboBox",
            "deviceLabel",
            "deviceComboBox",
            "cleanupLabel",
            "cleanupCheckBox",
        ):
            widget = getattr(self.ui, widget_name, None)
            if widget:
                widget.visible = False

        headline = getattr(self.ui, "headlineLabel", None)
        if headline is not None:
            # Let the header shrink with narrow module panels instead of forcing a scroll bar.
            headline.setMinimumWidth(80)
        logo_label = getattr(self.ui, "logoLabel", None)
        if logo_label:
            logo_path = self.resourcePath("Icons/SlicerDSpace.png")
            if os.path.exists(logo_path):
                logo_label.setPixmap(QPixmap(logo_path))

        self.addObserver(slicer.mrmlScene, slicer.mrmlScene.StartCloseEvent, self.onSceneStartClose)
        self.addObserver(slicer.mrmlScene, slicer.mrmlScene.EndCloseEvent, self.onSceneEndClose)
        self.addObserver(slicer.mrmlScene, slicer.mrmlScene.NodeRemovedEvent, self._queue_output_visibility_refresh)
        # b2-dwi: the View input volume stepper resets when its DWI preview node goes away.
        self.addObserver(slicer.mrmlScene, slicer.mrmlScene.NodeRemovedEvent, self._queue_input_preview_stepper_refresh)
        self._observe_slice_composite_nodes()

        progress = getattr(self.ui, "statusProgressBar", None)
        if progress:
            progress.setRange(0, 100)
            progress.setValue(0)

        self._setStatus("waiting", "Waiting for input")
        self.initializeParameterNode()

    def _configure_workflow_shell(self) -> None:
        """Keep the top-level UI focused on input, products, and execution."""

        text_updates = {
            "environmentCollapsibleButton": "Advanced: Dependency profile",
            "advancedRunCollapsibleButton": "Analysis settings",
            "runSelectedButton": "Run SlicerDSpace",
        }
        for widget_name, text in text_updates.items():
            widget = getattr(self.ui, widget_name, None)
            if widget:
                try:
                    widget.text = text
                except Exception:
                    try:
                        widget.setText(text)
                    except Exception:
                        pass
        for widget_name in ("environmentCollapsibleButton", "advancedRunCollapsibleButton"):
            widget = getattr(self.ui, widget_name, None)
            if widget:
                try:
                    widget.collapsed = True
                except Exception:
                    pass
        for widget_name in (
            "parametersCollapsibleButton",
            "runCollapsibleButton",
        ):
            section = getattr(self.ui, widget_name, None)
            if section:
                try:
                    section.collapsed = False
                except Exception:
                    pass

    def _initialize_background_run_controls(self) -> None:
        if getattr(self, "_cancelRunButton", None) is not None:
            return
        actions_layout = getattr(self.ui, "selectedActionsLayout", None)
        if not actions_layout:
            return
        cancel_button = qt.QPushButton("Cancel running job")
        cancel_button.setObjectName("cancelRunButton")
        cancel_button.enabled = False
        cancel_button.visible = False
        cancel_button.setToolTip("Stop the background SlicerDSpace pipeline process and write a cancellation manifest.")
        cancel_button.connect("clicked()", self._onCancelRunClicked)
        actions_layout.addWidget(cancel_button)
        try:
            qt.QWidget.setTabOrder(self.ui.runSelectedButton, cancel_button)
        except Exception:
            pass
        self._cancelRunButton = cancel_button
        self._backgroundProcess = None
        self._backgroundOutputBuffer = ""
        self._backgroundManifestPath = None
        self._backgroundManifestCandidate = None
        self._backgroundExpectedManifestPath = None
        self._backgroundStartedWall = datetime.now(timezone.utc).timestamp()
        self._backgroundCancelRequested = False
        self._backgroundRunContext = {}

    def _hide_legacy_product_panels(self) -> None:
        """Hide old per-product forms; unified subject parameters now drive all runs."""
        for widget_name in (
            "dockerPostprocessCollapsibleButton",
            "ddparcelCollapsibleButton",
            "microstructureCollapsibleButton",
            "ddsegCollapsibleButton",
            "infoCollapsibleButton",
        ):
            widget = getattr(self.ui, widget_name, None)
            if widget:
                widget.visible = False

    def _environment_settings_key(self, dependency_id: str) -> str:
        return f"SlicerDSpace/ExternalDependencies/{dependency_id}"

    def _user_settings_key(self, name: str) -> str:
        return f"SlicerDSpace/UserSettings/{name}"

    def _common_user_setting_specs(self) -> tuple[tuple[str, type], ...]:
        return common_user_setting_specs() + (("brainMaskBackend", str), ("brainMaskDevice", str), ("pnlMaskRoute", str), ("device", str),
                                             ("ddsegDevice", str), ("orchestrationDkiFitMethod", str))

    def _coerce_user_setting_value(self, value: Any, value_type: type) -> Any:
        return coerce_user_setting_value(value, value_type)

    def _restore_common_user_settings_to_node(self) -> None:
        node = self._parameterNode
        if not node:
            return
        settings = slicer.app.userSettings()
        config = None
        try:
            config_path = default_user_config_path().expanduser()
            if config_path.is_file():
                config = load_user_config(config_path)
                for note in config.get("notes", ()):  # W5 / SC-2: a saved removed mask backend loaded as pnl_cnn
                    self.appendLog(f"[Settings] {note}")
                configured_dependencies, pruned_deps = prune_stale_bundled_dependencies(
                    config.get("external_dependencies", {}),
                    current_extension_root=extension_root_for_module(__file__),
                )
                if pruned_deps:
                    self.appendLog(
                        "[Settings] Cleared stale bundled dependency override(s): " + ", ".join(pruned_deps)
                    )
                    cleaned_config = dict(config)
                    cleaned_config["external_dependencies"] = configured_dependencies
                    try:
                        write_user_config(cleaned_config, config_path)
                    except Exception:
                        pass
                for item in ENVIRONMENT_DEPENDENCY_PATHS:
                    dependency_id = item["id"]
                    value = configured_dependencies.get(dependency_id)
                    if value:
                        settings.setValue(self._environment_settings_key(dependency_id), value)
                    else:
                        settings.remove(self._environment_settings_key(dependency_id))
        except Exception as exc:
            self.appendLog(f"[Settings] Shared user config could not be restored: {exc}")
        if not consume_user_defaults_request(node):
            # R20: the tiles stay empty; collect_input_sources must not save them. A module re-entry after a restore
            # this session already applied is not a skipped restore (Opus P2): tiles the user cleared must save.
            if not getattr(self, "_inputRestoreApplied", False):
                self._inputRestoreSkipped = True
            return
        self._inputRestoreApplied = True
        from shared.ui_tractography_params import set_node_parameter

        with slicer.util.NodeModify(node):
            for attribute, value_type in self._common_user_setting_specs():
                key = self._user_settings_key(attribute)
                try:
                    has_key = bool(settings.contains(key))
                except Exception:
                    has_key = settings.value(key, None) is not None
                if not has_key:
                    continue
                try:
                    value = self._coerce_user_setting_value(settings.value(key), value_type)
                    if attribute == 'orchestrationWmqlPreset' and value != 'official':
                        value = 'official'  # Migrate saved defaults, not loaded scientific run records.
                    if attribute == 'brainMaskBackend' and value in REMOVED_BRAIN_MASK_BACKENDS:
                        # W5 / SC-2: a saved removed backend loads as pnl_cnn with one note; the clinician is not blocked.
                        self.appendLog(f"[Settings] Saved brain mask backend {value!r} was removed. Brain masking now uses pnl_cnn.")
                        value = 'pnl_cnn'
                    set_node_parameter(node, attribute, value)
                except Exception:
                    continue
        if config is not None:
            recent = config.get("recent", {})
            defaults = config.get("run_defaults", {})
            targets = set(defaults.get("targets", ()) or ())
            targets_configured = "targets" in defaults
            with slicer.util.NodeModify(node):
                node.subjectId = str(recent.get("subject_id") or node.subjectId or "")
                node.inputDirectory = str(recent.get("subject_root") or node.inputDirectory or "")
                node.outputDirectory = str(recent.get("output_root") or node.outputDirectory or "")
                node.orchestrationRunName = str(defaults.get("run_name") or node.orchestrationRunName or "Test1")
                node.brainMaskBackend = str(defaults.get("brain_mask_backend") or "pnl_cnn")
                node.brainMaskDevice = str(defaults.get("brain_mask_device") or "auto")
                node.pnlMaskRoute = str(defaults.get("pnl_mask_route") or "auto")
                node.device = str(defaults.get("surface_device") or "auto")
                node.ddsegDevice = str(defaults.get("ddseg_device") or "auto")
                from shared.algorithm_selection import choice_value, BUNDLES, TRACKING
                node.orchestrationTractographyBackend = choice_value(
                    defaults.get("tractography_backend") or node.orchestrationTractographyBackend or "ukf", TRACKING, "ukf"
                )
                node.orchestrationBundleBackend = choice_value(
                    defaults.get("bundle_backend") or node.orchestrationBundleBackend or "tractcloud", BUNDLES, "tractcloud"
                )
                stages = defaults.get("microstructure_stages") or ["dti"]
                node.wmaAtlas = str(defaults.get("wma_atlas") or "org")
                from shared.ui_bundle_source import apply_bundle_sources_to_node
                apply_bundle_sources_to_node(node, defaults.get("bundle_sources") or {})
                node.orchestrationMicrostructureStages = ",".join(selected_microstructure_stages(stages))
                node.orchestrationDkiFitMethod = str(defaults.get("dki_fit_method") or "MKCURVE").upper()
                node.connectomeBackend = str(defaults.get("connectome_backend") or node.connectomeBackend or "auto")
                node.orchestrationSelectStreamlines = int(
                    defaults.get("select_streamlines") or node.orchestrationSelectStreamlines or 1_000_000
                )
                node.autoInstallPythonDependencies = bool(
                    defaults.get("auto_install_python_dependencies", node.autoInstallPythonDependencies)
                )
                # Package C1: the distortion-correction inputs come back when something was saved.
                if recent.get("reverse_pe_b0"):
                    node.preprocessingReversePhaseB0 = str(recent["reverse_pe_b0"])
                if recent.get("pe_direction"):
                    node.preprocessingPhaseEncodingDirection = str(recent["pe_direction"])
                if float(recent.get("readout_time") or 0.0) > 0.0:
                    node.preprocessingReadoutTime = float(recent["readout_time"])
                if targets_configured:
                    node.targetPreprocessing = "preprocessing" in targets
                    node.targetSurface = "surface" in targets
                    node.targetSurfacePostprocess = "surface_postprocess" in targets
                    node.targetParcellation = "parcellation" in targets
                    node.targetSegmentation = "segmentation" in targets
                    node.targetMicrostructure = bool(
                        targets & {"microstructure", "microstructure_freewater", "microstructure_noddi", "microstructure_dki",
                                "microstructure_ifw"}
                    )
                    node.targetTractography = bool(targets & {"tractography", "saf"})
                    node.targetBundles = bool(targets & {"bundles", "wma", "tractcloud"})
                    node.targetConnectome = "connectome" in targets
            # D3: the base ID of the last suffixed import comes back when the saved ID and Output Folder still match.
            import re

            saved_base = str(recent.get("subject_id_base") or "").strip()
            saved_output = str(recent.get("output_root") or "")
            restored_id = str(node.subjectId or "")
            self._subjectIdSuffixState = None
            if (saved_base and (node.outputDirectory or "") == saved_output
                    and (restored_id == saved_base
                         or re.fullmatch(re.escape(saved_base) + r"_([2-9]|[1-9]\d+)", restored_id))):
                self._subjectIdSuffixState = {"base": saved_base, "effective": restored_id, "output": saved_output}
            # Package C1: the visible input tiles and the format tab (waits for the panel if it is not built yet).
            from shared.ui_prepare_inputs import restore_input_sources

            restore_input_sources(self, recent)
            from shared.topup_parameters import sanitize_unavailable_topup_stage

            with slicer.util.NodeModify(node):
                sanitize_unavailable_topup_stage(node)
        else:
            from shared.topup_parameters import sanitize_unavailable_topup_stage

            with slicer.util.NodeModify(node):
                sanitize_unavailable_topup_stage(node)
            self._save_common_user_settings()

    def _save_common_user_settings(self) -> None:
        node = self._parameterNode
        if not node:
            return
        from shared.ui_tractography_params import get_node_bool_parameter, get_node_parameter

        settings = slicer.app.userSettings()
        for attribute, value_type in self._common_user_setting_specs():
            try:
                if value_type is bool:
                    sentinel = object()
                    raw_value = get_node_parameter(node, attribute, sentinel)
                    if raw_value is sentinel:
                        continue
                    value = get_node_bool_parameter(node, attribute, True)
                else:
                    sentinel = object()
                    value = get_node_parameter(node, attribute, sentinel)
                    if value is sentinel:
                        continue
            except Exception:
                continue
            settings.setValue(self._user_settings_key(attribute), value)
        from shared.user_config import selected_microstructure_stages
        from shared.ui_bundle_source import node_bundle_sources, stored_bundle_sources

        targets = list(self._requested_product_targets())  # K4: the user's ticks, not the closed set
        stages = list(selected_microstructure_stages(node.orchestrationMicrostructureStages or "dti"))
        external_dependencies = {
            item["id"]: self._read_environment_path_setting(item["id"]) or None
            for item in ENVIRONMENT_DEPENDENCY_PATHS
        }
        from shared.ui_prepare_inputs import collect_input_sources

        # D3: keep the base ID only while the node still shows that import's ID and Output Folder.
        suffix_state = getattr(self, "_subjectIdSuffixState", None) or {}
        subject_id_base = ""
        if (suffix_state.get("effective") == (node.subjectId or "")
                and suffix_state.get("output") == (node.outputDirectory or "")):
            subject_id_base = str(suffix_state.get("base") or "")
        recent = {
            "subject_id": node.subjectId or "",
            "subject_root": node.inputDirectory or "",
            "output_root": node.outputDirectory or "",
            # D3: the base ID of the last import, so a suffixed ID (3167_2) maps back to its base after a restart.
            "subject_id_base": subject_id_base,
            # Package C1: the distortion-correction inputs.
            "reverse_pe_b0": getattr(node, "preprocessingReversePhaseB0", "") or "",
            "pe_direction": getattr(node, "preprocessingPhaseEncodingDirection", "") or "",
            "readout_time": float(getattr(node, "preprocessingReadoutTime", 0.0) or 0.0),
        }
        input_sources = collect_input_sources(self)
        if input_sources is not None:  # None: no panel yet, or a restore still waits for it
            recent["input_sources"] = input_sources
        try:
            _, path = update_user_config(
                {
                    "recent": recent,
                    "run_defaults": {
                        "run_name": node.orchestrationRunName or "Test1",
                        "targets": targets,
                        "brain_mask_backend": getattr(node, "brainMaskBackend", "pnl_cnn") or "pnl_cnn",
                        "brain_mask_device": getattr(node, "brainMaskDevice", "auto") or "auto",
                        "pnl_mask_route": getattr(node, "pnlMaskRoute", "auto") or "auto",
                        "ddseg_device": node.ddsegDevice or "auto",
                        "surface_device": node.device or "auto",
                        "tractcloud_device": (node.ddsegDevice or "auto").strip() or "auto",
                        "tractography_backend": node.orchestrationTractographyBackend or "ukf",
                        "bundle_backend": node.orchestrationBundleBackend or "tractcloud",
                        "wma_atlas": getattr(node, "wmaAtlas", "org") or "org",
                        # Every key is written (``auto`` too): update_user_config merges maps key by key.
                        "bundle_sources": stored_bundle_sources(node_bundle_sources(node)),
                        "microstructure_stages": stages or ["dti"],
                        "dki_fit_method": getattr(node, "orchestrationDkiFitMethod", "MKCURVE") or "MKCURVE",
                        "connectome_backend": node.connectomeBackend or "auto",
                        "select_streamlines": int(node.orchestrationSelectStreamlines),
                        "auto_install_python_dependencies": bool(node.autoInstallPythonDependencies),
                    },
                    "external_dependencies": external_dependencies,
                }
            )
            self._sharedUserConfigPath = path
        except Exception as exc:
            self.appendLog(f"[Settings] Shared user config could not be saved: {exc}")

    def _schedule_common_user_settings_save(self) -> None:
        if not self._parameterNode:
            return
        timer = getattr(self, "_commonUserSettingsSaveTimer", None)
        if timer is None:
            timer = qt.QTimer(self.parent)
            timer.setSingleShot(True)
            timer.setInterval(350)
            timer.connect("timeout()", self._save_common_user_settings)
            self._commonUserSettingsSaveTimer = timer
        timer.start()

    def _save_python_install_status(self, packages: tuple[str, ...], status: str, detail: str = "") -> None:
        try:
            payload = {
                "updated_at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
                "packages": list(packages),
                "status": status,
                "detail": detail,
            }
            slicer.app.userSettings().setValue(
                self._user_settings_key("lastPythonInstall"),
                json.dumps(payload, ensure_ascii=False),
            )
        except Exception:
            pass

    @staticmethod
    def _is_other_slicer_installation_path(raw_value: str) -> bool:
        """Return True when ``raw_value`` points inside a different 3D Slicer installation than the running one."""

        from shared.ui_environment_panel import is_other_slicer_installation_path

        slicer_home_raw = getattr(getattr(slicer, "app", None), "slicerHome", "")
        slicer_home_val = slicer_home_raw() if callable(slicer_home_raw) else slicer_home_raw
        return is_other_slicer_installation_path(raw_value, slicer_home_val)

    def _read_environment_path_setting(self, dependency_id: str) -> str:
        settings = slicer.app.userSettings()
        value = str(settings.value(self._environment_settings_key(dependency_id), "") or "").strip()
        if not value:
            try:
                ext = load_user_config().get("external_dependencies") or {}
                value = str(ext.get(dependency_id) or "").strip()
            except Exception:
                value = ""
        if value and dependency_id in {
            "python_executable",
            "slicer_executable",
            "wmql_python_executable",
            "tractcloud_python_executable",
            "fiber_tract_measurements_cli",
        } and self._is_other_slicer_installation_path(value):
            value = ""
            try:
                settings.setValue(self._environment_settings_key(dependency_id), "")
                update_user_config({"external_dependencies": {dependency_id: ""}})
            except Exception:
                pass
        if value and dependency_id in {
            "mrtrix_bin_dir",
            "preprocessing_mrtrix_bin_dir",
            "preprocessing_fsl_bin_dir",
            "postprocess_runtime",
        }:
            if not Path(value).expanduser().exists():
                value = ""
        saved_blocked = False
        if value and dependency_id == "postprocess_runtime":
            # G-H4: a saved runtime that this macOS cannot load is not applied. The saved setting stays, as the
            # user (or a past run) wrote it; the reason is logged once.
            try:
                from shared.surface_runtime import runtime_dir_macos_block

                reason = runtime_dir_macos_block(Path(value).expanduser())
            except Exception:
                reason = None
            if reason:
                saved_blocked = True
                value = ""
                if getattr(self, "_surfaceRuntimeBlockShown", None) != reason:
                    try:
                        self.appendLog(f"[Surface runtime] {reason}. The saved runtime path is not used.")
                        self._surfaceRuntimeBlockShown = reason  # only after the log took it, so a late log widget still shows it
                    except Exception:
                        pass
        if value and dependency_id == "postprocess_license_file":
            from shared.surface_license import usable_license
            if not usable_license(value):
                value = ""
        if value and dependency_id in {"mrtrix_bin_dir", "preprocessing_mrtrix_bin_dir"}:
            tckedit_name = "tckedit.exe" if sys.platform == "win32" else "tckedit"
            if not (Path(value).expanduser() / tckedit_name).is_file():
                try:
                    from shared.native_runtimes import installed_bundle_bin_dirs
                    for cand_bin in installed_bundle_bin_dirs("mrtrix"):
                        if (cand_bin / tckedit_name).is_file():
                            value = cand_bin.as_posix()
                            settings.setValue(self._environment_settings_key(dependency_id), value)
                            update_user_config({"external_dependencies": {dependency_id: value}})
                            break
                except Exception:
                    pass
        if not value:
            try:
                if dependency_id in {"mrtrix_bin_dir", "preprocessing_mrtrix_bin_dir"}:
                    from shared.native_runtimes import installed_bundle_bin_dirs
                    bins = installed_bundle_bin_dirs("mrtrix")
                    if bins:
                        value = bins[0].as_posix()
                elif dependency_id == "preprocessing_fsl_bin_dir":
                    from shared.native_runtimes import installed_bundle_bin_dirs
                    bins = installed_bundle_bin_dirs("fsl")
                    if bins:
                        value = bins[0].as_posix()
                elif dependency_id == "postprocess_runtime":
                    from shared.surface_runtime import bundled_surface_runtime
                    bundled = bundled_surface_runtime()
                    if bundled is not None:
                        value = bundled.as_posix()
                elif dependency_id == "postprocess_license_file":
                    from shared.surface_license import managed_surface_license_path, usable_license
                    managed = managed_surface_license_path()
                    if usable_license(managed):
                        value = managed.resolve().as_posix()
                if value and not saved_blocked:
                    settings.setValue(self._environment_settings_key(dependency_id), value)
                    update_user_config({"external_dependencies": {dependency_id: value}})
            except Exception:
                pass
        if value and dependency_id == "postprocess_license_file":
            try:
                from shared.surface_license import usable_license
                if usable_license(value):
                    os.environ.setdefault("FS_LICENSE", str(Path(value).expanduser().resolve()))
            except Exception:
                pass
        return value

    def _save_environment_path_setting(self, dependency_id: str, value: str) -> None:
        self._lastEnvironmentResult = None
        self._lastEnvironmentSignature = None
        settings = slicer.app.userSettings()
        clean_value = (value or "").strip()
        if clean_value:
            settings.setValue(self._environment_settings_key(dependency_id), clean_value)
            if dependency_id == "postprocess_license_file":
                try:
                    from shared.surface_license import usable_license
                    if usable_license(clean_value):
                        os.environ["FS_LICENSE"] = str(Path(clean_value).expanduser().resolve())
                except Exception:
                    pass
        else:
            settings.remove(self._environment_settings_key(dependency_id))
        try:
            _, path = update_user_config(
                {"external_dependencies": {dependency_id: clean_value or None}}
            )
            self._sharedUserConfigPath = path
        except Exception as exc:
            self.appendLog(f"[Settings] Dependency path JSON could not be saved: {exc}")

    def _line_edit_text(self, line_edit) -> str:
        text_attr = getattr(line_edit, "text", "")
        return str(text_attr() if callable(text_attr) else text_attr).strip()

    def _show_actionable_error(
        self,
        *,
        title: str,
        what: str,
        why: str,
        next_step: str,
        auto_fix: str,
        details: object,
    ) -> None:
        actions = [
            ("Re-check environment", self._onValidateClicked),
            ("Open dependency guide", self._on_open_model_assets_guide_clicked),
        ]
        lower_title = title.lower()
        if "model asset" in lower_title or "model" in lower_title:
            actions.insert(0, ("Choose/download model assets", lambda: self._install_model_assets_from_environment_dialog(profile="core")))
            actions.append(("Open model asset folder", self._on_open_model_assets_root_clicked))
        show_actionable_error_dialog(
            parent=self.parent,
            title=title,
            what=what,
            why=why,
            next_step=next_step,
            auto_fix=auto_fix,
            details=details,
            actions=tuple(actions),
        )

    def _on_open_model_assets_root_clicked(self) -> None:
        try:
            module = self._load_model_assets_module()
            configured = self._environment_dependency_path_kwargs().get("model_assets_dir")
            asset_root = configured if isinstance(configured, Path) and str(configured) else module.configured_model_assets_root()
            self._open_local_path(Path(asset_root), missing_message="The configured model asset root does not exist yet.")
        except Exception as exc:
            slicer.util.infoDisplay(f"Model asset root is unavailable:\n{exc}", parent=self.parent)

    def _initialize_environment_dependency_path_controls(self) -> None:
        if getattr(self, "_environmentPathLineEdits", None) is not None:
            return
        environment_layout = getattr(self.ui, "environmentLayout", None)
        if not environment_layout:
            return
        install_environment_dependency_path_controls(self, environment_layout)
        for key, name in (
            ("dki_matlab_executable", "dkiMatlabExecutablePathLineEdit"),
            ("dki_mkcurve_root", "dkiMkcurveRootPathLineEdit"),
        ):
            line_edit = self._environmentPathLineEdits.get(key)
            if line_edit is not None:
                line_edit.setObjectName(name)

    def _initialize_prepare_inputs_panel(self) -> None:
        if getattr(self, "_prepareInputWidgets", None) is not None:
            return
        configuration_layout = getattr(self.ui, "configurationLayout", None)
        if not configuration_layout:
            return
        install_prepare_inputs_panel(self, configuration_layout)

    def _initialize_onboarding_panel(self) -> None:
        if getattr(self, "_onboardingWidgets", None) is not None:
            return
        from shared.ui_run_history import section_layout

        parent_layout = section_layout(self, "gettingStartedCollapsibleButton", "gettingStartedLayout")
        if parent_layout is None:
            return
        install_onboarding_panel(self, parent_layout)
        section = getattr(self.ui, "gettingStartedCollapsibleButton", None)
        if section is not None:
            # Expanded for newcomers; collapsed once the first-run wizard was seen.
            try:
                from shared.ui_onboarding import FIRST_RUN_SETTING

                seen = str(slicer.app.userSettings().value(FIRST_RUN_SETTING, "false")).lower() in {"1", "true", "yes"}
            except Exception:
                seen = False
            section.collapsed = seen
        settings = slicer.app.userSettings()
        try:
            config = load_user_config()
            self._sharedUserConfigPath = default_user_config_path()
            configured_language = config.get("ui", {}).get("language")
        except Exception:
            configured_language = None
        language = normalized_language(str(configured_language or settings.value(LANGUAGE_SETTING, "en") or "en"))
        self._onboardingLanguage = language
        apply_onboarding_language(self, language)

    def _on_onboarding_language_changed(self, *args) -> None:
        combo = (getattr(self, "_onboardingWidgets", {}) or {}).get("language_combo")
        language = "en"
        if combo:
            try:
                language = str(combo.itemData(combo.currentIndex) or "en")
            except Exception:
                language = str(getattr(combo, "currentText", "English") or "English")
        language = normalized_language(language)
        self._onboardingLanguage = language
        slicer.app.userSettings().setValue(LANGUAGE_SETTING, language)
        try:
            _, path = update_user_config({"ui": {"language": language}})
            self._sharedUserConfigPath = path
        except Exception as exc:
            self.appendLog(f"[Settings] Language JSON could not be saved: {exc}")
        apply_onboarding_language(self, language)

    def _update_onboarding_dashboard(self, result=None) -> None:
        dashboard = (getattr(self, "_onboardingWidgets", {}) or {}).get("dashboard")
        if not dashboard:
            return
        language = getattr(self, "_onboardingLanguage", "en")
        dashboard.setText(capability_dashboard_text(result, language=language))

    def _on_show_first_run_wizard_clicked(self) -> None:
        show_first_run_wizard(self)

    def _on_try_demo_clicked(self) -> None:
        try:
            subject_root = prepare_demo_for_owner(self)
            result = self._run_environment_dependency_check()
            if result is not None:
                self._update_environment_result_label(result)
                self._update_environment_path_status_labels(result)
                self._update_environment_status(result)
                self._update_onboarding_dashboard(result)
            language = getattr(self, "_onboardingLanguage", "en")
            if language == "zh":
                message = (
                    "合成示例数据已准备完成。\n\n"
                    f"Subject root: {subject_root}\n\n"
                    "将使用 DTI microstructure + dti_det tractography 轻量流程。关闭此提示后，"
                    "SlicerDSpace 会自动执行 preflight 并开始运行。"
                )
            else:
                message = (
                    "Synthetic demo subject is ready.\n\n"
                    f"Subject root: {subject_root}\n\n"
                    "SlicerDSpace will run the lightweight DTI microstructure + dti_det tractography workflow. "
                    "Close this message to start preflight and execution automatically."
                )
            slicer.util.infoDisplay(
                message,
                parent=self.parent,
            )
            qt.QTimer.singleShot(0, self._onRunSelectedClicked)
        except Exception as exc:
            self._show_actionable_error(
                title="Demo Setup Failed",
                what="SlicerDSpace could not prepare the synthetic demo subject.",
                why="The temporary directory may be unavailable, or required Python packages such as nibabel/numpy are missing.",
                next_step="Run Check environment dependencies, install missing Python packages, then try Demo again.",
                auto_fix="No external software or model files were modified.",
                details=exc,
            )

    def _on_copy_diagnostic_report_clicked(self) -> None:
        report = diagnostic_report_text(self)
        try:
            qt.QApplication.clipboard().setText(report)
            slicer.util.infoDisplay("Diagnostic report copied to clipboard.", parent=self.parent)
        except Exception:
            slicer.util.infoDisplay(report, windowTitle="SlicerDSpace diagnostic report", parent=self.parent)

    def _on_open_user_config_clicked(self) -> None:
        path = default_user_config_path().expanduser()
        try:
            if not path.is_file():
                _, path = update_user_config({})
            self._sharedUserConfigPath = path
            self._open_local_path(path, missing_message="The shared user configuration JSON is not available.")
        except Exception as exc:
            slicer.util.infoDisplay(f"Could not open shared user configuration:\n{exc}", parent=self.parent)

    def _add_environment_path_row(self, form_layout, item: dict[str, str]) -> None:
        add_environment_path_row(self, form_layout, item)

    def _add_environment_section_header(self, form_layout, title: str, description: str) -> None:
        add_environment_section_header(form_layout, title, description)

    def _add_environment_subsection_label(self, form_layout, title: str, description: str):
        return add_environment_subsection_label(form_layout, title, description)

    def _add_model_assets_row(self, form_layout) -> None:
        add_model_assets_row(self, form_layout)

    def _open_local_path(self, path: Path, *, missing_message: str) -> None:
        resolved = path.expanduser().resolve()
        if not resolved.exists():
            slicer.util.infoDisplay(missing_message, parent=self.parent)
            return
        try:
            opened = qt.QDesktopServices.openUrl(qt.QUrl.fromLocalFile(resolved.as_posix()))
        except Exception as exc:
            slicer.util.errorDisplay(f"Failed to open path:\n{exc}", parent=self.parent)
            return
        if not opened:
            slicer.util.infoDisplay(f"Path: {resolved}", parent=self.parent)

    def _on_open_model_assets_guide_clicked(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        self._open_local_path(
            doc_path(repo_root, "model_assets"),
            missing_message="docs/assets/MODEL_ASSETS.md is not available in the current repository checkout.",
        )

    def _on_open_model_assets_manifest_clicked(self) -> None:
        self._open_local_path(
            Path(__file__).resolve().parent.parent / "models" / "assets_manifest.json",
            missing_message="models/assets_manifest.json is not available in the current repository checkout.",
        )

    def _on_open_model_asset_terms_clicked(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        self._open_local_path(
            doc_path(repo_root, "model_asset_terms"),
            missing_message="docs/assets/MODEL_ASSET_TERMS.md is not available in the current repository checkout.",
        )

    def _on_open_release_notes_clicked(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        self._open_local_path(
            doc_path(repo_root, "release_notes"),
            missing_message="docs/release/RELEASE_NOTES_v0.1.0.md is not available in the current repository checkout.",
        )

    def _on_show_model_asset_provenance_clicked(self) -> None:
        slicer.util.infoDisplay(
            model_assets_provenance_text(Path(__file__).resolve().parent.parent),
            windowTitle="SlicerDSpace model asset provenance",
            parent=self.parent,
        )

    def _load_model_assets_module(self):
        module_name = "slicerdsurfer_download_model_assets"
        cached = sys.modules.get(module_name)
        if cached is not None:
            return cached
        script_path = Path(__file__).resolve().parent.parent / "scripts" / "download_model_assets.py"
        spec = importlib.util.spec_from_file_location(module_name, script_path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Could not load model asset helper: {script_path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
        return module

    def _model_asset_verification(self, profile: str, *, check_hashes: bool = True) -> tuple[object, object, dict[str, Any]]:
        module = self._load_model_assets_module()
        repo_root = Path(__file__).resolve().parent.parent
        manifest = module.load_manifest(repo_root / "models" / "assets_manifest.json")
        plan = module.resolve_asset_plan(manifest, profile)
        configured = self._environment_dependency_path_kwargs().get("model_assets_dir")
        asset_root = module.resolve_model_assets_root(
            explicit=configured if isinstance(configured, Path) else None,
            repo_root=repo_root,
            required_paths=tuple(plan.required_paths),
            prefer_existing_legacy=True,
        )
        verification = module.verify_asset_plan(asset_root, plan, check_hashes=check_hashes)
        verification["asset_root"] = asset_root.as_posix()
        return module, plan, verification

    def _format_model_asset_status_line(self, profile: str, verification: dict[str, Any]) -> str:
        checked = int(verification.get("checked_count") or 0)
        missing = list(verification.get("missing") or [])
        pointers = list(verification.get("lfs_pointers") or [])
        if verification.get("ok"):
            if int(verification.get("hashes_checked") or 0) > 0:
                return f"{profile}=verified ({checked} file(s))"
            return f"{profile}=present ({checked} file(s))"
        problems = []
        if missing:
            problems.append(f"{len(missing)} missing")
        if pointers:
            problems.append(f"{len(pointers)} LFS pointer")
        problem_text = ", ".join(problems) if problems else "not verified"
        return f"{profile}=needs download ({checked} checked; {problem_text})"

    def _set_model_assets_status_text(self, text: str) -> None:
        label = getattr(self, "_modelAssetsSummaryLabel", None)
        if label:
            from shared.ui_environment_paths import compact_model_assets_summary

            label.setToolTip(text)
            label.setText(compact_model_assets_summary(text))
        self.appendLog("[Model assets] " + text)

    def _on_check_model_assets_status_clicked(self) -> None:
        try:
            _, _, core = self._model_asset_verification("core", check_hashes=False)
            _, _, all_assets = self._model_asset_verification("all", check_hashes=False)
        except Exception as exc:
            self._show_actionable_error(
                title="Model Asset Status Failed",
                what="SlicerDSpace could not verify the model asset manifest.",
                why="The checkout is missing the manifest, Git LFS metadata is unavailable, or the manifest profile is invalid.",
                next_step="Set Model assets root or run scripts/download_model_assets.sh --profile core --asset-root <asset-root>, then check status again.",
                auto_fix="Use the Verify core button for local verification; large downloads are not started by Check status.",
                details=exc,
            )
            return
        text = (
            f"Unified source: models/assets_manifest.json. Asset root: {core.get('asset_root')}. Current status: "
            + self._format_model_asset_status_line("core", core)
            + "; "
            + self._format_model_asset_status_line("all", all_assets)
            + "."
        )
        self._set_model_assets_status_text(text)

    def _on_verify_core_model_assets_clicked(self) -> None:
        self._start_model_asset_verification()

    def _start_model_asset_verification(self, *, lockfile: Optional[Path] = None) -> bool:
        from shared.ui_setup_jobs import start_setup_job
        try:
            # Resolve paths without hashing large files on the GUI thread.
            _, plan, verification = self._model_asset_verification("core", check_hashes=False)
            asset_root = Path(str(verification["asset_root"]))
        except Exception as exc:
            self._show_actionable_error(
                title="Core Model Asset Verification Failed",
                what="SlicerDSpace could not verify the core model assets.",
                why="The manifest or Git LFS file list could not be read.",
                next_step="Set Model assets root or run scripts/download_model_assets.sh --profile core --asset-root <asset-root> and retry.",
                auto_fix="This button verifies existing files only; it does not download large Git LFS objects.",
                details=exc,
            )
            return False
        script = Path(__file__).resolve().parents[1] / "scripts/download_model_assets.py"
        args = ["--launch", "PythonSlicer", "-u", str(script), "--profile", "core",
                "--asset-root", str(asset_root), "--verify-only"]
        if lockfile is not None:
            args.extend(["--write-lockfile", str(lockfile)])

        def done(status, details, log_path):
            self._lastEnvironmentResult = self._lastEnvironmentSignature = None
            if status == "completed":
                text = f"Core model assets verified ({len(plan.required_paths)} files)."
                if lockfile is not None:
                    text += f" Lockfile: {lockfile}"
            else:
                text = "Model asset verification cancelled." if status == "cancelled" else "Model asset verification failed."
            self._set_model_assets_status_text(text)
            self._setStatus("ready" if status == "completed" else "warning", text)
            if status == "failed":
                self._show_actionable_error(
                    title="Core Model Asset Verification Failed", what=text,
                    why="A required file is missing, is an LFS pointer, has a checksum mismatch, or the lockfile destination is not writable.",
                    next_step="Inspect the setup log, select the correct model asset root, and retry.",
                    auto_fix="Verification does not download or modify model files.",
                    details=details + "\nLog: " + str(log_path))

        return start_setup_job(self, "Verify core model assets", [(self._slicer_launcher_program(), args, {})], done)

    def _on_write_model_asset_lockfile_clicked(self) -> None:
        selected = qt.QFileDialog.getSaveFileName(
            slicer.util.mainWindow(),
            "Write SlicerDSpace model asset lockfile",
            str(Path.home() / "model_assets_core_lock.json"),
            "JSON files (*.json)",
        )
        path_text = selected[0] if isinstance(selected, tuple) else selected
        path_text = str(path_text or "").strip()
        if not path_text:
            return
        self._start_model_asset_verification(lockfile=Path(path_text).expanduser().resolve())

    def _on_open_environment_report_dir_clicked(self) -> None:
        report_dir = getattr(self, "_latestEnvironmentReportDir", None)
        if not report_dir:
            slicer.util.infoDisplay("Run Check environment dependencies first.", parent=self.parent)
            return
        self._open_local_path(Path(report_dir), missing_message="The latest environment report directory is unavailable.")

    def _on_open_install_logs_dir_clicked(self) -> None:
        report_dir = getattr(self, "_latestEnvironmentReportDir", None)
        if not report_dir:
            slicer.util.infoDisplay("Run Check environment dependencies or install Python packages first.", parent=self.parent)
            return
        self._open_local_path(Path(report_dir), missing_message="The latest install log directory is unavailable.")

    def _python_install_target_text(self) -> str:
        return python_install_target_text(sys.executable or "unknown")

    def _environment_dependency_config_payload(self) -> dict[str, object]:
        widgets = getattr(self, "_environmentPathLineEdits", {}) or {}
        external_dependencies = {}
        for item in ENVIRONMENT_DEPENDENCY_PATHS:
            dependency_id = item["id"]
            widget = widgets.get(dependency_id)
            value = self._line_edit_text(widget) if widget else self._read_environment_path_setting(dependency_id)
            if value:
                external_dependencies[dependency_id] = value
        return dependency_profile_payload(
            external_dependencies,
            python_executable=sys.executable or "",
            platform_text=platform.platform(),
        )

    def _remember_environment_report_dir(self, subject_root_text: str, output_root_text: str) -> None:
        try:
            subject_root = Path(subject_root_text).expanduser().resolve() if subject_root_text else None
            effective_output = self._effective_output_root_text(output_root_text)
            output_root = Path(effective_output).expanduser().resolve() if effective_output else None
            if subject_root is not None and subject_root.exists():
                from shared.io_layout import subject_layout

                report_dir = subject_layout(subject_root, output_root=output_root).run_metadata / "environment"
            elif output_root is not None:
                report_dir = output_root / "00_run_metadata" / "environment"
            else:
                report_dir = Path(str(slicer.app.temporaryPath)) / "SlicerDSpace" / "00_run_metadata" / "environment"
            self._latestEnvironmentReportDir = report_dir
        except Exception:
            self._latestEnvironmentReportDir = None

    def _apply_environment_dependency_config(self, payload: dict[str, object]) -> int:
        data = external_dependencies_from_profile(payload)
        widgets = getattr(self, "_environmentPathLineEdits", {}) or {}
        applied = 0
        for item in ENVIRONMENT_DEPENDENCY_PATHS:
            dependency_id = item["id"]
            value = data.get(dependency_id, "")
            widget = widgets.get(dependency_id)
            if widget:
                widget.setText(value)
            self._save_environment_path_setting(dependency_id, value)
            status_label = (getattr(self, "_environmentPathStatusLabels", {}) or {}).get(dependency_id)
            if status_label:
                self._set_environment_path_status_label(status_label, "check pending", "pending" if value else "unchecked")
            if value:
                applied += 1
        return applied

    def _on_export_dependency_config_clicked(self) -> None:
        selected = qt.QFileDialog.getSaveFileName(
            slicer.util.mainWindow(),
            "Export SlicerDSpace dependency config",
            str(Path.home() / "slicerdsurfer-deps.json"),
            "JSON files (*.json)",
        )
        path_text = selected[0] if isinstance(selected, tuple) else selected
        path_text = str(path_text or "").strip()
        if not path_text:
            return
        path = Path(path_text).expanduser()
        payload = self._environment_dependency_config_payload()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        self.appendLog(f"[Environment] Exported dependency config: {path}")
        slicer.util.infoDisplay(f"Dependency config exported:\n{path}", parent=self.parent)

    def _on_import_dependency_config_clicked(self) -> None:
        selected = qt.QFileDialog.getOpenFileName(
            slicer.util.mainWindow(),
            "Import SlicerDSpace dependency config",
            str(Path.home()),
            "JSON files (*.json)",
        )
        path_text = selected[0] if isinstance(selected, tuple) else selected
        path_text = str(path_text or "").strip()
        if not path_text:
            return
        path = Path(path_text).expanduser()
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            applied = self._apply_environment_dependency_config(payload)
        except Exception as exc:
            self._show_actionable_error(
                title="Dependency Config Import Failed",
                what="SlicerDSpace could not read or apply the selected dependency profile.",
                why="The file is not valid JSON, does not contain external_dependencies, or contains incompatible values.",
                next_step="Select a SlicerDSpace dependency profile JSON exported by this module, then rerun the environment scan.",
                auto_fix="Not available for malformed config files.",
                details=exc,
            )
            return
        self.appendLog(f"[Environment] Imported dependency config: {path} ({applied} path(s)); re-running environment scan.")
        slicer.util.infoDisplay(
            f"Imported {applied} dependency path(s). A fresh environment scan will verify this machine.",
            parent=self.parent,
        )
        self._onValidateClicked()

    def _prepare_inputs_widget_text(self, key: str) -> str:
        widget = (getattr(self, "_prepareInputWidgets", {}) or {}).get(key)
        if not widget:
            return ""
        return str(widget.property("dspaceSelectedPath") or "").strip()

    def _set_prepare_inputs_widget_text(self, key: str, value: str) -> None:
        widget = (getattr(self, "_prepareInputWidgets", {}) or {}).get(key)
        if widget:
            widget.setProperty("dspaceSelectedPath", value)
            widget.setPlainText(Path(value).name if value else "")
            widget.setToolTip(value)
            self._refresh_run_button_state()

    def _shared_input_directory_text(self) -> str:
        widget = getattr(self.ui, "inputDirectoryPath", None)
        if widget:
            current_path = getattr(widget, "currentPath", "")
            return str(current_path() if callable(current_path) else current_path).strip()
        node = self._parameterNode
        return str((node.inputDirectory if node else "") or "").strip()

    def _effective_subject_id(self) -> str:
        """Typed subject ID, else the ID derived from the input path (C6)."""
        node = self._parameterNode
        if not node:
            return ""
        from shared.subject_id import effective_subject_id
        return effective_subject_id(node.subjectId, node.inputDirectory)

    def _refresh_subject_id_placeholder(self) -> None:
        widget = getattr(self.ui, "subjectIdLineEdit", None)
        node = self._parameterNode
        if widget is None or not node:
            return
        from shared.subject_id import derive_subject_id
        derived = derive_subject_id(node.inputDirectory or "")
        lang = getattr(self, "_onboardingLanguage", "en")
        placeholder = derived or onboarding_text(lang, "subject_id_placeholder")
        try:
            widget.setPlaceholderText(placeholder)
        except Exception:
            pass

    def _shared_subject_id_text(self) -> str:
        widget = getattr(self.ui, "subjectIdLineEdit", None)
        if widget:
            text = self._line_edit_text(widget)
            if text:
                return text
        node = self._parameterNode
        return str((node.subjectId if node else "") or "").strip()

    def _browse_prepare_input_source_path(self, key: str) -> None:
        from shared.ui_prepare_inputs import show_input_format

        start_dir = self._prepare_inputs_widget_text(key) or self._shared_input_directory_text() or os.path.expanduser("~")
        zh = self._onboardingLanguage.startswith("zh")
        if key == "dicom_source":
            caption = "DICOM 文件夹" if zh else "DICOM folder"
            selected = qt.QFileDialog.getExistingDirectory(slicer.util.mainWindow(), caption, start_dir)
            kind = "dicom"
        else:
            caption = "选择影像文件" if zh else "Select image file"
            selected = qt.QFileDialog.getOpenFileName(
                slicer.util.mainWindow(), caption, start_dir,
                "DWI files (*.nii *.nii.gz *.nrrd *.nhdr)",
            )
            if isinstance(selected, tuple):
                selected = selected[0]
            kind = "nrrd" if str(selected).lower().endswith((".nrrd", ".nhdr")) else "nifti"
        if selected:
            show_input_format(self, kind)
            self._set_prepare_inputs_widget_text("source", str(selected))

    def _browse_prepare_input_file(self, key: str) -> None:
        start_dir = self._prepare_inputs_widget_text(key) or self._prepare_inputs_widget_text("source") or os.path.expanduser("~")
        selected = qt.QFileDialog.getOpenFileName(
            slicer.util.mainWindow(),
            "Select sidecar file",
            start_dir,
            "DWI sidecars (*.bval *.bvec *.json *.nii *.nii.gz);;All files (*)",
        )
        selected_text = selected[0] if isinstance(selected, tuple) else selected
        selected_text = str(selected_text or "").strip()
        if selected_text:
            self._set_prepare_inputs_widget_text(key, selected_text)

    def _prepare_inputs_config(self) -> InputImportConfig:
        source_text = self._prepare_inputs_widget_text("source")
        if not source_text:
            raise ValueError("Select a NIfTI or NRRD/NHDR file, or a DICOM folder.")
        from shared.subject_id import derive_subject_id
        from shared.user_config import default_user_config_path

        source = Path(source_text).expanduser().resolve()
        subject_id = self._shared_subject_id_text() or derive_subject_id(str(source))
        safe_id = derive_subject_id(subject_id)
        if not safe_id:
            raise ValueError("Enter a valid subject ID.")
        output_dir_text = (getattr(self._parameterNode, "outputDirectory", "") or "").strip() if self._parameterNode else ""
        workspace_root = resolve_single_subject_workspace_root(output_dir_text, safe_id)
        if workspace_root is not None:
            subject_root = workspace_root.expanduser().resolve()
        else:
            subject_root = default_user_config_path().parent / "subjects" / safe_id
        source_kind = self._prepareInputWidgets["source_kind"]

        def optional_path(key: str) -> Optional[Path]:
            value = self._prepare_inputs_widget_text(key)
            return Path(value).expanduser() if value else None

        external_paths = self._environment_dependency_path_kwargs()
        mrtrix_bin_dir = external_paths.get("mrtrix_bin_dir") or external_paths.get("preprocessing_mrtrix_bin_dir")
        mrconvert = (Path(mrtrix_bin_dir) / "mrconvert") if mrtrix_bin_dir else None
        dwiconvert = None
        if source_kind == "nrrd":
            try:
                from tractography.ukf import resolve_executable

                dwiconvert = resolve_executable(name="DWIConvert")
            except RuntimeError:
                pass

        return InputImportConfig(
            source=source,
            subject_root=subject_root,
            subject_id=subject_id,
            source_kind=source_kind,
            bval_path=optional_path("bval") if source_kind == "nifti" else None,
            bvec_path=optional_path("bvec") if source_kind == "nifti" else None,
            mask_path=optional_path("mask") if self._parameterNode.brainMaskBackend == "provided" else None,
            mrconvert_executable=mrconvert,
            dwiconvert_executable=dwiconvert,
            force=True,
        )

    # ---- Input preview (H1, b2-dwi): show the current input's full DWI in the slice views ----

    def _input_preview_is_batch(self) -> bool:
        node = self._parameterNode
        if node is None:
            return False
        cohort = bool(getattr(node, "experimentsEnabled", False)
                      and getattr(node, "experimentScope", "subject") == "cohort")
        return cohort or bool(getattr(node, "batchMode", False))

    def _input_preview_pending_source(self) -> Optional[dict[str, Any]]:
        """A Prepare Inputs tile source that Run would import first (same test as _onRunSelectedClicked)."""
        node = self._parameterNode
        fields = getattr(self, "_prepareInputWidgets", None) or {}
        if node is None or self._input_preview_is_batch() or "source_kind" not in fields:
            return None
        source = self._prepare_inputs_widget_text("source")
        if not source or getattr(self, "_preparedInputSelection", None) == self._input_import_selection():
            return None
        provided = getattr(node, "brainMaskBackend", "") == "provided"
        kind = fields.get("source_kind")
        # C1: an NHDR with a file in the 'Detached data' tile is imported with that file (see import_detached_nrrd).
        raw = ""
        if kind == "nrrd" and str(source).lower().endswith(".nhdr"):
            raw = self._prepare_inputs_widget_text("raw")
        return {
            "kind": kind,
            "source": source,
            "bval": self._prepare_inputs_widget_text("bval"),
            "bvec": self._prepare_inputs_widget_text("bvec") if kind == "nifti" else "",
            "mask": self._prepare_inputs_widget_text("mask") if provided else "",
            "raw": raw,
        }

    def _resolve_input_preview_source(self):
        """Resolve the current single subject's DWI the way input validation does (batch mode has no preview)."""
        from shared.input_preview import PreviewError, resolve_preview_for_ui

        node = self._parameterNode
        if node is None:
            raise PreviewError("no_input")
        return resolve_preview_for_ui(
            input_dir=node.inputDirectory,
            subject_id=self._effective_subject_id(),
            pending=self._input_preview_pending_source(),
            inspect=lambda path, subject_id: inspect_input_directory(self, path, subject_id),
        )

    def _input_preview_key(self, source: Any = None) -> tuple:
        """What the status line describes: the resolved DWI."""
        if source is None:
            return ("none",)
        return ("source", str(source.dwi), str(getattr(source, "raw", None) or ""))

    def _refresh_input_preview_controls(self) -> None:
        """Enable the View input button only when a DWI can be previewed; the tooltip says why not."""
        widgets = getattr(self, "_inputPreviewWidgets", None)
        if not widgets:
            return
        from shared.input_preview import PreviewError, check_preview_dependencies

        zh = str(getattr(self, "_onboardingLanguage", "en")).startswith("zh")
        tooltip = ("在切片视图中显示当前输入的完整 DWI（全部体积，先显示第一个 b0；如已设置脑掩膜则叠加显示）。"
                   "数据只保存在内存中，不写入任何文件。" if zh else
                   "Show the full DWI of the current input (all volumes, starting at the first b0, and the brain "
                   "mask, if set) in the slice views. It stays in memory; no file is written.")
        enabled = True
        source = None
        try:
            if self._parameterNode is None:
                raise PreviewError("no_input")
            if self._input_preview_is_batch():
                # b2 inputs-help item 3: Batch mode (and the cohort experiment scope, W2) has no input preview. The button is hidden; keep it off and the
                # status line empty, so nothing of the single-subject preview shows in Batch mode.
                widgets["button"].setEnabled(False)
                widgets["button"].setToolTip("")
                self._set_input_preview_status("")
                return
            source = self._resolve_input_preview_source()
            check_preview_dependencies(source)  # O11: nibabel (and pynrrd for NRRD) must be importable
        except PreviewError as exc:
            enabled, tooltip = False, exc.text(zh)
        except Exception as exc:
            enabled, tooltip = False, str(exc)
        busy = bool(getattr(self, "_inputPreviewPending", False) or getattr(self, "_inputImportPending", False))
        widgets["button"].setEnabled(enabled and not busy)
        if getattr(self, "_inputPreviewPending", False):
            widgets["button"].setToolTip("正在载入完整 DWI…" if zh else "Loading the full DWI…")
        else:
            widgets["button"].setToolTip(tooltip)
        # O9: a status line describes the source it was made for; clear it when the resolved source changes.
        shown_for = getattr(self, "_inputPreviewStatusKey", None)
        if shown_for is not None and not getattr(self, "_inputPreviewPending", False) \
                and shown_for != self._input_preview_key(source):
            self._set_input_preview_status("")

    def _set_input_preview_status(self, text: str, *, error: bool = False, key: Optional[tuple] = None) -> None:
        label = (getattr(self, "_inputPreviewWidgets", None) or {}).get("status")
        if label is None:
            return
        self._inputPreviewStatusKey = key if text else None
        label.setText(text)
        label.setVisible(bool(text))
        try:
            from shared.ui_styles import is_dark_mode

            dark = is_dark_mode(label)
        except Exception:
            dark = False
        color = ("#FF7B72" if dark else "#C62828") if error else ("#B7B8BA" if dark else "#606367")
        label.setStyleSheet(f"QLabel#inputPreviewStatusLabel {{ color: {color}; font-size: 11px; }}")

    def _input_preview_failed(self, message: str, key: Optional[tuple] = None) -> None:
        self.appendLog(f"[Input preview] {message}")
        self._set_input_preview_status(message, error=True, key=key)

    def _input_preview_cache_dir(self) -> Path:
        try:
            base = Path(str(slicer.app.temporaryPath))
        except Exception:
            base = Path(tempfile.gettempdir())
        return base / "SlicerDSpace" / "input_preview"

    def _cleanup_input_preview_process(self, *, terminate: bool = False) -> None:
        proc = getattr(self, "_inputPreviewProcess", None)
        self._inputPreviewProcess = None
        if proc is not None:
            try:
                if terminate and qprocess_is_running(proc):
                    if hasattr(proc, "write"):
                        try:
                            proc.write(b"abort\n")
                        except Exception:
                            pass
                    if hasattr(proc, "closeWriteChannel"):
                        try:
                            proc.closeWriteChannel()
                        except Exception:
                            pass
                    if hasattr(proc, "waitForFinished") and not proc.waitForFinished(1500):
                        if hasattr(proc, "kill"):
                            proc.kill()
                        proc.waitForFinished(1500)
            except Exception:
                pass
        tmp_dir = getattr(self, "_inputPreviewTempDir", None)
        self._inputPreviewTempDir = None
        if tmp_dir is not None:
            try:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            except Exception:
                pass

    def _on_input_preview_clicked(self) -> None:
        from concurrent.futures import Future
        from threading import Thread

        from shared import input_preview
        from shared.input_preview import PreviewError
        from shared.ui_compact import set_input_preview_button_loading

        if getattr(self, "_inputPreviewPending", False) or getattr(self, "_inputImportPending", False):
            return
        if self._input_preview_is_batch():
            return  # b2 inputs-help item 3: Batch mode (and the cohort experiment scope, W2) has no input preview
        zh = str(getattr(self, "_onboardingLanguage", "en")).startswith("zh")
        launcher = str(self._slicer_launcher_program() or "").strip() if hasattr(self, "_slicer_launcher_program") else ""
        use_qprocess = bool(launcher) and hasattr(qt, "QProcess")
        dep_kwargs = self._environment_dependency_path_kwargs() if hasattr(self, "_environment_dependency_path_kwargs") else {}
        explicit_user_python = bool(
            (dep_kwargs or {}).get("python_executable")
            or str((dep_kwargs or {}).get("python_environment") or "").strip()
        )
        preview_arm64_python = None
        if use_qprocess and not explicit_user_python:
            try:
                from shared.macos_python_runtime import resolve_macos_arm64_python

                preview_arm64_python = resolve_macos_arm64_python(module_root=Path(__file__).resolve().parents[1])
            except Exception:
                preview_arm64_python = None
        try:
            source = self._resolve_input_preview_source()
            if preview_arm64_python is None:
                input_preview.check_preview_dependencies(source)
        except PreviewError as exc:
            self._input_preview_failed(exc.text(zh), key=self._input_preview_key(None))
            return
        except Exception as exc:
            self._input_preview_failed(str(exc), key=self._input_preview_key(None))
            return
        key = self._input_preview_key(source)
        self.appendLog(f"[Input preview] Loading the full DWI from {source.dwi}")
        # b2-dwi: drop the earlier preview first, so its voxel memory is free before the new DWI is read.
        try:
            input_preview.remove_preview_nodes(slicer)
        except Exception as exc:
            self.appendLog(f"[Input preview] Could not remove the earlier preview: {exc}")
        self._inputPreviewDwiNodeId = None
        self._refresh_input_preview_stepper()
        scroll_bar = None
        saved_scroll = None
        try:
            curr = getattr(self, "parent", None) or (getattr(self, "_uiWidget", None).parentWidget() if getattr(self, "_uiWidget", None) is not None else None)
            while curr is not None:
                if hasattr(curr, "inherits") and curr.inherits("QScrollArea"):
                    scroll_bar = curr.verticalScrollBar()
                    saved_scroll = int(scroll_bar.value) if not callable(getattr(scroll_bar, "value", None)) else int(scroll_bar.value())
                    break
                curr = curr.parentWidget() if hasattr(curr, "parentWidget") else None
        except Exception:
            scroll_bar = None
            saved_scroll = None

        def _restore_scroll_position() -> None:
            if scroll_bar is None or saved_scroll is None:
                return
            try:
                cur_max = scroll_bar.maximum() if callable(getattr(scroll_bar, "maximum", None)) else int(getattr(scroll_bar, "maximum", saved_scroll))
                target = max(0, min(int(saved_scroll), int(cur_max)))
                if hasattr(scroll_bar, "setValue"):
                    scroll_bar.setValue(target)
                else:
                    scroll_bar.value = target
            except Exception:
                pass

        preview_btn = (getattr(self, "_inputPreviewWidgets", None) or {}).get("button")
        if preview_btn is not None and hasattr(preview_btn, "clearFocus"):
            try:
                preview_btn.clearFocus()
            except Exception:
                pass
        self._inputPreviewPending = True
        self._set_input_preview_status("")
        try:
            set_input_preview_button_loading(self, True, language="zh" if zh else "en")
        except Exception:
            self._inputPreviewPending = False
            raise
        self._refresh_input_preview_controls()
        _restore_scroll_position()
        if hasattr(qt, "QTimer") and hasattr(qt.QTimer, "singleShot"):
            try:
                qt.QTimer.singleShot(0, _restore_scroll_position)
            except Exception:
                pass
        cache_dir = self._input_preview_cache_dir()

        def apply_prepared(prepared: Any, err: Optional[BaseException] = None) -> None:
            try:
                if err is not None:
                    raise err
                if prepared.kind == "dwi":
                    nodes = input_preview.show_dwi_in_scene(
                        slicer, prepared.dwi, source.mask, subject_id=source.subject_id, log=self.appendLog
                    )
                    self._inputPreviewDwiNodeId = nodes.get("volume_id")
                else:
                    nodes = input_preview.show_preview_in_scene(
                        slicer, prepared.mean_b0, source.mask, subject_id=source.subject_id, log=self.appendLog
                    )
            except PreviewError as exc:
                self._input_preview_failed(exc.text(zh), key=key)
            except Exception as exc:
                self._input_preview_failed(f"Could not show the input preview: {exc}", key=key)
            else:
                note = ""
                if nodes.get("mask_id"):
                    note = "，并叠加脑掩膜" if zh else " with the brain mask overlay"
                if prepared.kind == "dwi":
                    count, b_value = nodes.get("count", 0), nodes.get("b_value", 0.0)
                    first = int(nodes.get("component", 0)) + 1
                    text = (f"已显示 {source.subject_id} 的完整 DWI（{count} 个体积）{note}。"
                            f"当前为体积 {first}（b = {b_value:g}），可用“体积”切换。" if zh
                            else f"Showing the full DWI of {source.subject_id} ({count} volumes){note}. "
                                 f"Volume {first} (b = {b_value:g}) is shown; use Volume to step.")
                    detail = f"{prepared.estimated_bytes / float(1 << 20):.0f} MiB in memory, no file written"
                else:
                    shown = (f"已显示 {source.subject_id} 的平均 b0 图像{note}。" if zh
                             else f"Showing the mean b0 image of {source.subject_id}{note}.")
                    notice = (input_preview.gradient_notice(zh) if prepared.reason == "no_gradients"
                              else input_preview.size_notice(prepared.estimated_bytes, prepared.limit_bytes, zh))
                    text = notice + " " + shown
                    detail = str(prepared.mean_b0)
                self.appendLog(f"[Input preview] {text} ({detail})")
                self._set_input_preview_status(text, key=key)
            finally:
                self._inputPreviewPending = False
                set_input_preview_button_loading(self, False, language="zh" if zh else "en")
                self._refresh_input_preview_controls()
                self._refresh_input_preview_stepper()
                _restore_scroll_position()
                if hasattr(qt, "QTimer") and hasattr(qt.QTimer, "singleShot"):
                    try:
                        qt.QTimer.singleShot(0, _restore_scroll_position)
                    except Exception:
                        pass

        if use_qprocess:
            from shared.input_preview_cli import READY_SENTINEL

            self._cleanup_input_preview_process(terminate=True)
            tmp_dir = Path(tempfile.mkdtemp(prefix="slicerdspace_preview_"))
            request_path = tmp_dir / "request.json"
            result_path = tmp_dir / "result.json"
            request_payload = {
                "source": {
                    "kind": source.kind,
                    "dwi": str(source.dwi),
                    "bval": str(source.bval) if source.bval else None,
                    "mask": str(source.mask) if source.mask else None,
                    "subject_id": source.subject_id,
                    "origin": source.origin,
                    "raw": str(source.raw) if source.raw else None,
                    "bvec": str(source.bvec) if source.bvec else None,
                },
                "cache_dir": str(cache_dir),
            }
            request_path.write_text(json.dumps(request_payload, indent=2), encoding="utf-8")
            cli_script = Path(__file__).resolve().parent / "input_preview_cli.py"
            args = [
                "--launch",
                "PythonSlicer",
                "-u",
                str(cli_script),
                "--request",
                str(request_path),
                "--result",
                str(result_path),
            ]
            launch_program = launcher
            launch_args = list(args)
            used_macos_arm64 = False
            if not explicit_user_python:
                try:
                    from shared.macos_python_runtime import (
                        macos_arm64_worker_environment,
                        resolve_macos_arm64_worker_launch,
                    )

                    launch_program, launch_args, used_macos_arm64 = resolve_macos_arm64_worker_launch(
                        launcher,
                        args,
                        module_root=Path(__file__).resolve().parents[1],
                    )
                except Exception:
                    used_macos_arm64 = False
            if not used_macos_arm64:
                from shared.external_process import normalize_slicer_python_launch

                try:
                    launch_program, launch_args = normalize_slicer_python_launch(launcher, args)
                except Exception as exc:
                    self._cleanup_input_preview_process(terminate=False)
                    apply_prepared(None, PreviewError("bad_data", f"Could not launch input preview worker ({exc})."))
                    return
            process = qt.QProcess(getattr(self, "parent", None))
            if hasattr(process, "setWorkingDirectory"):
                process.setWorkingDirectory(Path(__file__).resolve().parent.parent.as_posix())
            if hasattr(qt.QProcess, "MergedChannels") and hasattr(process, "setProcessChannelMode"):
                process.setProcessChannelMode(qt.QProcess.MergedChannels)
            if hasattr(qt, "QProcessEnvironment") and hasattr(process, "setProcessEnvironment"):
                if used_macos_arm64:
                    env = qt.QProcessEnvironment()
                    slicer_home_val = str(getattr(getattr(slicer, "app", None), "slicerHome", "") or "").strip() or None
                    arm64_env = macos_arm64_worker_environment(
                        background_process_env_overrides(),
                        python_executable=launch_program,
                        slicer_home=slicer_home_val,
                        slicer_executable=launcher if Path(launcher).is_file() else None,
                    )
                    for env_k, env_v in arm64_env.items():
                        env.insert(env_k, env_v)
                else:
                    env = qt.QProcessEnvironment.systemEnvironment()
                    for env_k, env_v in background_process_env_overrides().items():
                        env.insert(env_k, env_v)
                process.setProcessEnvironment(env)
            self._inputPreviewProcess = process
            self._inputPreviewTempDir = tmp_dir
            state = {"done": False, "buf": ""}

            def _ack_worker() -> None:
                try:
                    if hasattr(process, "write"):
                        process.write(b"ok\n")
                    if hasattr(process, "closeWriteChannel"):
                        process.closeWriteChannel()
                except Exception:
                    pass

            def _consume_result(exit_code: Optional[int] = None) -> None:
                if state["done"]:
                    return
                state["done"] = True
                if getattr(self, "_cleanedUp", False):
                    _ack_worker()
                    self._cleanup_input_preview_process(terminate=True)
                    return
                prepared = None
                err: Optional[BaseException] = None
                try:
                    if not result_path.is_file():
                        tail = state["buf"].strip().splitlines()[-3:]
                        detail = " | ".join(tail) if tail else f"worker exited with code {exit_code}"
                        raise PreviewError("bad_data", f"Input preview worker did not produce a result ({detail}).")
                    payload = json.loads(result_path.read_text(encoding="utf-8"))
                    if not payload.get("ok"):
                        raise PreviewError(
                            str(payload.get("error_code") or "bad_data"),
                            str(payload.get("detail") or "Could not prepare input preview."),
                        )
                    kind = str(payload.get("kind") or "")
                    if kind == "dwi":
                        try:
                            full_dwi = input_preview.full_dwi_from_shared_memory(payload)
                        finally:
                            _ack_worker()
                        prepared = input_preview.PreparedPreview(
                            "dwi",
                            dwi=full_dwi,
                            estimated_bytes=int(payload.get("estimated_bytes", 0)),
                            limit_bytes=int(payload.get("limit_bytes", 0)),
                            reason="",
                        )
                    else:
                        _ack_worker()
                        prepared = input_preview.PreparedPreview(
                            "meanb0",
                            mean_b0=Path(str(payload["mean_b0"])),
                            estimated_bytes=int(payload.get("estimated_bytes", 0)),
                            limit_bytes=int(payload.get("limit_bytes", 0)),
                            reason=str(payload.get("reason") or "size"),
                        )
                except BaseException as exc:
                    _ack_worker()
                    err = exc
                finally:
                    # Wait briefly for worker to unlink SharedMemory and exit, then clean up temp files.
                    try:
                        if hasattr(process, "waitForFinished"):
                            process.waitForFinished(3000)
                    except Exception:
                        pass
                    self._cleanup_input_preview_process(terminate=False)
                apply_prepared(prepared, err)

            def _on_ready_read() -> None:
                if state["done"] or getattr(self, "_cleanedUp", False):
                    return
                chunk = self._qbytearray_to_text(process.readAllStandardOutput())
                state["buf"] += chunk
                if READY_SENTINEL in state["buf"]:
                    _consume_result()

            def _on_finished(exit_code: int, _exit_status: int = 0) -> None:
                if state["done"]:
                    return
                if hasattr(process, "readAllStandardOutput"):
                    try:
                        state["buf"] += self._qbytearray_to_text(process.readAllStandardOutput())
                    except Exception:
                        pass
                _consume_result(exit_code=exit_code)

            def _on_error(proc_err: Any) -> None:
                if state["done"]:
                    return
                _consume_result(exit_code=-1)

            process.connect("readyReadStandardOutput()", _on_ready_read)
            process.connect("finished(int,QProcess::ExitStatus)", _on_finished)
            process.connect("errorOccurred(QProcess::ProcessError)", _on_error)
            process.start(launch_program, launch_args)
            if hasattr(process, "waitForStarted") and not process.waitForStarted(5000):
                _consume_result(exit_code=-1)
            return

        # Fallback path for headless / fake-Qt unit tests without QProcess.
        future: Future = Future()

        def work() -> None:
            # Worker thread: all file I/O and the voxel copy; writes nothing except the size fallback's cache file.
            try:
                future.set_result(input_preview.prepare_input_preview(source, cache_dir))
            except BaseException as exc:
                future.set_exception(exc)

        def finish() -> None:
            try:
                prepared = future.result()
                err = None
            except BaseException as exc:
                prepared = None
                err = exc
            apply_prepared(prepared, err)

        def poll() -> None:
            if getattr(self, "_cleanedUp", False):
                set_input_preview_button_loading(self, False, language="zh" if zh else "en")
                return
            if future.done():
                finish()
            else:
                qt.QTimer.singleShot(100, poll)

        Thread(target=work, daemon=True).start()
        qt.QTimer.singleShot(100, poll)

    # ---- b2-dwi: 'Volume i / N (b = ...)' stepper for the full-DWI preview ----

    def _input_preview_dwi_node(self):
        """The full-DWI preview node that View input made, or None when it is gone (removed, scene closed)."""
        from shared.input_preview import PREVIEW_ATTRIBUTE

        node_id = getattr(self, "_inputPreviewDwiNodeId", None)
        if not node_id:
            return None
        try:
            node = slicer.mrmlScene.GetNodeByID(node_id)
        except Exception:
            return None
        if node is None or node.GetAttribute(PREVIEW_ATTRIBUTE) != "dwi" or not hasattr(node, "GetNumberOfGradients"):
            return None
        return node

    def _observe_slice_composite_nodes(self) -> None:
        """Observe slice viewer layer changes so the Results 4D DWI volume slider tracks the active slice volume."""
        try:
            composites = list(slicer.util.getNodesByClass("vtkMRMLSliceCompositeNode"))
        except Exception:
            return
        for composite in composites:
            if composite is None:
                continue
            try:
                if not self.hasObserver(composite, vtk.vtkCommand.ModifiedEvent, self._queue_input_preview_stepper_refresh):
                    self.addObserver(composite, vtk.vtkCommand.ModifiedEvent, self._queue_input_preview_stepper_refresh)
            except Exception:
                continue

    def _active_results_dwi_node(self):
        """Return the active Results-loaded 4D DWI node shown in the slice views, or None."""
        from shared.input_preview import PREVIEW_ATTRIBUTE

        try:
            composites = list(slicer.util.getNodesByClass("vtkMRMLSliceCompositeNode"))
        except Exception:
            return None
        if not composites:
            return None

        def _priority(comp) -> int:
            try:
                name = str(comp.GetLayoutName() or "") if hasattr(comp, "GetLayoutName") else ""
            except Exception:
                name = ""
            return 0 if name == "Red" else 1

        for composite in sorted(composites, key=_priority):
            for getter_name in ("GetBackgroundVolumeID", "GetForegroundVolumeID"):
                getter = getattr(composite, getter_name, None)
                if not callable(getter):
                    continue
                try:
                    vol_id = getter()
                except Exception:
                    vol_id = None
                if not vol_id:
                    continue
                try:
                    node = slicer.mrmlScene.GetNodeByID(vol_id)
                except Exception:
                    node = None
                if node is None:
                    continue
                if node.GetAttribute(PREVIEW_ATTRIBUTE) == "dwi":
                    continue
                if not node.GetAttribute("SlicerDDSurfer.Product"):
                    continue
                if not hasattr(node, "GetNumberOfGradients"):
                    continue
                try:
                    if int(node.GetNumberOfGradients() or 0) < 1:
                        continue
                except Exception:
                    continue
                display = node.GetDisplayNode() if hasattr(node, "GetDisplayNode") else None
                if display is None or not hasattr(display, "GetDiffusionComponent"):
                    continue
                return node
        return None

    def _refresh_results_dwi_stepper(self) -> bool:
        """Show and sync the Results Volume slider when a Results-loaded 4D DWI is displayed in slice views."""
        widgets = getattr(self, "_resultsDwiWidgets", None) or {}
        spin = widgets.get("spin")
        slider = widgets.get("slider")
        if spin is None:
            return False
        node = self._active_results_dwi_node()
        display = node.GetDisplayNode() if node is not None else None
        if display is not None and not hasattr(display, "GetDiffusionComponent"):
            display = None
        observed = getattr(self, "_resultsDwiObservedDisplay", None)
        if observed is not None and observed is not display:
            try:
                self.removeObserver(observed, vtk.vtkCommand.ModifiedEvent, self._on_results_dwi_display_modified)
            except Exception:
                pass
            self._resultsDwiObservedDisplay = None
        stepper = widgets.get("stepper")
        was_visible = None
        if stepper is not None:
            vis = getattr(stepper, "isVisible", None)
            was_visible = bool(vis()) if callable(vis) else bool(getattr(stepper, "visible", False))
        if display is None:
            self._resultsDwiNodeId = None
            spin.setEnabled(False)
            if slider is not None:
                slider.setEnabled(False)
            if stepper is not None:
                stepper.setVisible(False)
            if was_visible is True:
                fit = getattr(self, "_queueCompactFit", None)
                if callable(fit):
                    fit()
            return False
        self._resultsDwiNodeId = node.GetID() if hasattr(node, "GetID") else None
        if getattr(self, "_resultsDwiObservedDisplay", None) is not display:
            self.addObserver(display, vtk.vtkCommand.ModifiedEvent, self._on_results_dwi_display_modified)
            self._resultsDwiObservedDisplay = display
        count = max(int(node.GetNumberOfGradients()), 1)
        component = min(max(int(display.GetDiffusionComponent()), 0), count - 1)
        for control in (spin, slider):
            if control is None:
                continue
            blocked = control.blockSignals(True)
            try:
                control.setRange(1, count)
                control.setValue(component + 1)
            finally:
                control.blockSignals(blocked)
        info = widgets.get("info")
        if info is not None:
            info.setText(f"/ {count}  (b = {float(node.GetBValue(component)):g})")
        zh = str(getattr(self, "_onboardingLanguage", "en") or "en").startswith("zh")
        label = widgets.get("stepper_label")
        if label is not None:
            label.setText("体积" if zh else "Volume")
        node_name = ""
        if hasattr(node, "GetName"):
            try:
                node_name = str(node.GetName() or "").strip()
            except Exception:
                node_name = ""
        base_tip = (
            "拖动滑块或调整编号切换 DWI 体积（从 1 开始计数）。Volumes 模块中的 DWI Component 显示同一体积，但从 0 开始计数。"
            if zh
            else "Drag the slider or step through DWI volumes (counted from 1). The Volumes module's DWI Component "
                 "shows the same volume, counted from 0."
        )
        tip = (f"{node_name}：{base_tip}" if zh else f"{node_name}: {base_tip}") if node_name else base_tip
        for control in (label, slider, spin):
            if control is not None and hasattr(control, "setToolTip"):
                control.setToolTip(tip)
        spin.setEnabled(True)
        if slider is not None:
            slider.setEnabled(True)
        if stepper is not None:
            stepper.setVisible(True)
        if was_visible is False:
            fit = getattr(self, "_queueCompactFit", None)
            if callable(fit):
                fit()
        return True

    def _on_results_dwi_component_changed(self, value) -> None:
        node = self._active_results_dwi_node()
        if node is None:
            node_id = getattr(self, "_resultsDwiNodeId", None)
            if node_id:
                try:
                    node = slicer.mrmlScene.GetNodeByID(node_id)
                except Exception:
                    node = None
        display = node.GetDisplayNode() if node is not None else None
        if display is None or not hasattr(display, "SetDiffusionComponent"):
            return
        desired = int(value)
        widgets = getattr(self, "_resultsDwiWidgets", None) or {}
        for key in ("spin", "slider"):
            control = widgets.get(key)
            if control is None:
                continue
            current = control.value() if callable(getattr(control, "value", None)) else getattr(control, "value", None)
            if current != desired:
                blocked = control.blockSignals(True)
                try:
                    control.setValue(desired)
                finally:
                    control.blockSignals(blocked)
        component = desired - 1
        if int(display.GetDiffusionComponent()) != component:
            display.SetDiffusionComponent(component)

    def _on_results_dwi_display_modified(self, caller=None, event=None) -> None:
        self._refresh_results_dwi_stepper()

    def _refresh_input_preview_stepper(self) -> None:
        """Show and enable the stepper only while the full-DWI preview exists; follow its display node."""
        refresh_results = getattr(self, "_refresh_results_dwi_stepper", None)
        results_active = bool(refresh_results()) if callable(refresh_results) else False
        widgets = getattr(self, "_inputPreviewWidgets", None) or {}
        spin = widgets.get("spin")
        slider = widgets.get("slider")
        if spin is None:
            return
        node = self._input_preview_dwi_node()
        display = node.GetDisplayNode() if node is not None else None
        if display is not None and not hasattr(display, "GetDiffusionComponent"):
            display = None
        observed = getattr(self, "_inputPreviewObservedDisplay", None)
        if observed is not None and observed is not display:
            try:
                self.removeObserver(observed, vtk.vtkCommand.ModifiedEvent, self._on_input_preview_display_modified)
            except Exception:
                pass
            self._inputPreviewObservedDisplay = None
        stepper = widgets.get("stepper")
        if display is None:
            self._inputPreviewDwiNodeId = None
            spin.setEnabled(False)
            if slider is not None:
                slider.setEnabled(False)
            if stepper is not None:
                stepper.setVisible(False)
            return
        if getattr(self, "_inputPreviewObservedDisplay", None) is not display:
            # Follows a change made in Slicer's Volumes module (DWI Component).
            self.addObserver(display, vtk.vtkCommand.ModifiedEvent, self._on_input_preview_display_modified)
            self._inputPreviewObservedDisplay = display
        count = max(int(node.GetNumberOfGradients()), 1)
        component = min(max(int(display.GetDiffusionComponent()), 0), count - 1)
        for control in (spin, slider):
            if control is None:
                continue
            blocked = control.blockSignals(True)
            try:
                control.setRange(1, count)
                control.setValue(component + 1)
            finally:
                control.blockSignals(blocked)
        info = widgets.get("info")
        if info is not None:
            info.setText(f"/ {count}  (b = {float(node.GetBValue(component)):g})")
        # b2 inputs-help item 3: Batch mode hides the stepper and keeps it hidden on every refresh.
        # Also hide the Inputs stepper while the Results DWI slider is actively controlling a Results 4D DWI.
        shown = (not self._input_preview_is_batch()) and (not results_active)
        spin.setEnabled(shown)
        if slider is not None:
            slider.setEnabled(shown)
        if stepper is not None:
            stepper.setVisible(shown)

    def _on_input_preview_component_changed(self, value) -> None:
        node = self._input_preview_dwi_node()
        display = node.GetDisplayNode() if node is not None else None
        if display is None or not hasattr(display, "SetDiffusionComponent"):
            return
        desired = int(value)
        widgets = getattr(self, "_inputPreviewWidgets", None) or {}
        for key in ("spin", "slider"):
            control = widgets.get(key)
            if control is None:
                continue
            current = control.value() if callable(getattr(control, "value", None)) else getattr(control, "value", None)
            if current != desired:
                blocked = control.blockSignals(True)
                try:
                    control.setValue(desired)
                finally:
                    control.blockSignals(blocked)
        component = desired - 1  # the stepper counts from 1; the display node from 0
        if int(display.GetDiffusionComponent()) != component:
            display.SetDiffusionComponent(component)

    def _on_input_preview_display_modified(self, caller=None, event=None) -> None:
        self._refresh_input_preview_stepper()

    def _queue_input_preview_stepper_refresh(self, caller=None, event=None) -> None:
        if getattr(self, "_inputPreviewStepperRefreshPending", False):
            return
        self._inputPreviewStepperRefreshPending = True

        def refresh():
            self._inputPreviewStepperRefreshPending = False
            if not getattr(self, "_cleanedUp", False):
                self._refresh_input_preview_stepper()

        qt.QTimer.singleShot(0, refresh)

    def _input_import_selection(self) -> tuple:
        source_kind = self._prepareInputWidgets["source_kind"]
        file_fields = ["source", "mask"]
        if source_kind == "nifti":
            file_fields += ["bval", "bvec"]
        elif source_kind == "nrrd":
            file_fields.append("raw")
        output_dir_text = (getattr(self._parameterNode, "outputDirectory", "") or "").strip() if self._parameterNode else ""
        return (source_kind, self._shared_subject_id_text(), output_dir_text, self._parameterNode.brainMaskBackend,
                *(self._prepare_inputs_widget_text(key) for key in file_fields))

    @staticmethod
    def _prepare_config_payload(config: InputImportConfig) -> dict[str, Any]:
        return {
            "source": str(config.source),
            "subject_root": str(config.subject_root),
            "subject_id": config.subject_id,
            "source_kind": config.source_kind,
            "bval_path": str(config.bval_path) if config.bval_path else None,
            "bvec_path": str(config.bvec_path) if config.bvec_path else None,
            "mask_path": str(config.mask_path) if config.mask_path else None,
            "mrconvert_executable": str(config.mrconvert_executable) if config.mrconvert_executable else None,
            "dwiconvert_executable": str(config.dwiconvert_executable) if config.dwiconvert_executable else None,
            "force": bool(config.force),
        }

    def _cleanup_import_process_resources(self, *, terminate: bool = False) -> None:
        process = getattr(self, "_importProcess", None)
        grouped = bool(getattr(self, "_importProcessGrouped", False))
        pgid = getattr(self, "_importProcessGroupId", None)
        if process is not None:
            callbacks = getattr(self, "_importProcessCallbacks", ())
            for signal_name, callback in callbacks:
                try:
                    process.disconnect(signal_name, callback)
                except Exception:
                    pass
            if terminate and qprocess_is_running(process):
                try:
                    pid = int(process.processId())
                except Exception:
                    pid = 0
                if pid > 0 or (grouped and pgid):
                    try:
                        kill_process_tree(pid, grouped=grouped, force=False, pgid=pgid)
                    except OSError:
                        pass
                try:
                    process.terminate()
                except Exception:
                    pass
                if hasattr(qt, "QTimer"):
                    qt.QTimer.singleShot(
                        2000,
                        lambda p=process, proc_pid=pid, proc_grouped=grouped, proc_pgid=pgid: self._kill_import_process_if_running(
                            p, proc_pid, grouped=proc_grouped, pgid=proc_pgid
                        ),
                    )
        self._importProcess = None
        self._importProcessGrouped = False
        self._importProcessGroupId = None
        self._importProcessCallbacks = ()
        temp_dir = getattr(self, "_importTempDir", None)
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)
            self._importTempDir = None
        self._importOutputBuffer = ""

    def _kill_import_process_if_running(
        self,
        process,
        pid: int = 0,
        *,
        grouped: bool = False,
        pgid: Optional[int] = None,
    ) -> None:
        if pid > 0 or (grouped and pgid):
            try:
                kill_process_tree(pid, grouped=grouped, force=True, pgid=pgid)
            except OSError:
                pass
        try:
            if process is not None and qprocess_is_running(process):
                process.kill()
        except Exception:
            pass

    def _set_import_cancel_visible(self, visible: bool) -> None:
        cancel_button = getattr(self, "_cancelRunButton", None)
        if cancel_button is not None:
            cancel_button.enabled = bool(visible)
            cancel_button.visible = bool(visible)

    def _cancel_input_import(self) -> None:
        zh = getattr(self, "_onboardingLanguage", "en").startswith("zh")
        self._inputImportCancelRequested = True
        self._inputImportPending = False
        self.appendLog("[Prepare Inputs] Cancellation requested by user.")
        self._cleanup_import_process_resources(terminate=True)
        panel = (getattr(self, "_prepareInputWidgets", None) or {}).get("panel")
        if panel is not None:
            panel.enabled = True
        status_label = (getattr(self, "_prepareInputWidgets", None) or {}).get("status")
        if status_label is not None:
            status_label.setText("已取消导入" if zh else "Import cancelled")
        self._set_import_cancel_visible(False)
        self._refresh_run_button_state()
        set_run_state(self, "cancelled")
        self._setStatus("warning", "已取消影像导入。" if zh else "Input import cancelled.")

    def _on_prepare_inputs_clicked(self, *, run_after: bool = False) -> None:
        from concurrent.futures import Future
        from threading import Thread

        if getattr(self, "_inputImportPending", False) or self._pipelineActive:
            return
        try:
            config = self._prepare_inputs_config()
        except ValueError as exc:
            slicer.util.errorDisplay(str(exc), parent=self.parent)
            return
        selection = self._input_import_selection()
        # D3: the import job chooses the subject folder from the input identity. The base ID is the typed ID,
        # or the base of the last suffixed import while the field still shows its effective ID.
        from shared.subject_id import derive_subject_id
        from shared.user_config import default_user_config_path

        typed_id = derive_subject_id(config.subject_id)
        output_text = (getattr(self._parameterNode, "outputDirectory", "") or "").strip() if self._parameterNode else ""
        suffix_state = getattr(self, "_subjectIdSuffixState", None)
        if (isinstance(suffix_state, dict) and suffix_state.get("base")
                and typed_id == suffix_state.get("effective") and output_text == suffix_state.get("output")):
            base_id = str(suffix_state["base"])
        else:
            base_id = typed_id
            self._subjectIdSuffixState = None
        subject_choice: Optional[dict[str, str]] = {
            "base_id": base_id,
            "output_dir": output_text,
            "fallback_parent": str(default_user_config_path().parent / "subjects"),
        }
        if self._input_preview_is_batch():
            subject_choice = None  # D3.3: batch mode does not use the subject choice
            self._subjectIdSuffixState = None
        self._inputImportPending = True
        self._inputImportCancelRequested = False
        zh = getattr(self, "_onboardingLanguage", "en").startswith("zh")
        status_label = self._prepareInputWidgets["status"]
        status_label.setText("正在检查并导入影像…" if zh else "Checking and importing images…")
        status_label.show()
        input_panel = self._prepareInputWidgets["panel"]
        input_panel.enabled = False
        self._set_import_cancel_visible(True)
        self._refresh_run_button_state()
        set_run_state(self, "importing")
        set_live_stage_text(
            self,
            "正在导入并校验弥散影像…" if zh else "Importing and validating diffusion images…",
        )

        launcher = str(self._slicer_launcher_program() or "").strip() if hasattr(self, "_slicer_launcher_program") else ""
        use_qprocess = bool(launcher) and hasattr(qt, "QProcess")

        def reset_import_controls() -> None:
            self._inputImportPending = False
            self._cleanup_import_process_resources(terminate=False)
            if not getattr(self, "_cleanedUp", False):
                input_panel.enabled = True
                if not self._pipelineActive:
                    self._set_import_cancel_visible(False)
                self._refresh_run_button_state()

        def start_thread_job(job, callback) -> None:
            future = Future()

            def work():
                try:
                    future.set_result(job())
                except Exception as exc:
                    future.set_exception(exc)

            def poll():
                if getattr(self, "_cleanedUp", False) or getattr(self, "_inputImportCancelRequested", False):
                    return
                if future.done():
                    callback(future)
                else:
                    qt.QTimer.singleShot(100, poll)

            Thread(target=work, daemon=True).start()
            qt.QTimer.singleShot(100, poll)

        def start_subprocess_job(mode: str, extra_payload: dict[str, Any], on_result) -> None:
            tmp_dir = Path(tempfile.mkdtemp(prefix="slicerdsurfer_import_"))
            request_path = tmp_dir / "request.json"
            result_path = tmp_dir / "result.json"
            request_payload = {
                "mode": mode,
                "config": self._prepare_config_payload(config),
                **({"subject_choice": subject_choice} if subject_choice and mode != "scan_dicom" else {}),
                **extra_payload,
            }
            request_path.write_text(json.dumps(request_payload, indent=2, default=str), encoding="utf-8")

            cli_script = Path(__file__).resolve().parent / "prepare_inputs_cli.py"
            args = [
                "--launch",
                "PythonSlicer",
                "-u",
                str(cli_script),
                "--request",
                str(request_path),
                "--result",
                str(result_path),
            ]
            worker_program = launcher
            worker_args = list(args)
            used_macos_arm64 = False
            dep_kwargs = self._environment_dependency_path_kwargs() if hasattr(self, "_environment_dependency_path_kwargs") else {}
            explicit_user_python = bool(
                (dep_kwargs or {}).get("python_executable")
                or str((dep_kwargs or {}).get("python_environment") or "").strip()
            )
            if not explicit_user_python:
                try:
                    from shared.macos_python_runtime import (
                        macos_arm64_worker_environment,
                        resolve_macos_arm64_worker_launch,
                    )

                    worker_program, worker_args, used_macos_arm64 = resolve_macos_arm64_worker_launch(
                        launcher,
                        args,
                        module_root=Path(__file__).resolve().parents[1],
                    )
                except Exception:
                    used_macos_arm64 = False
            program, launch_args, grouped = grouped_launch_command(worker_program, worker_args)
            process = qt.QProcess(self.parent)
            if hasattr(process, "setWorkingDirectory"):
                process.setWorkingDirectory(Path(__file__).resolve().parent.parent.as_posix())
            if hasattr(qt.QProcess, "MergedChannels") and hasattr(process, "setProcessChannelMode"):
                process.setProcessChannelMode(qt.QProcess.MergedChannels)
            if hasattr(qt, "QProcessEnvironment") and hasattr(process, "setProcessEnvironment"):
                if used_macos_arm64:
                    env = qt.QProcessEnvironment()
                    slicer_home_val = str(getattr(getattr(slicer, "app", None), "slicerHome", "") or "").strip() or None
                    arm64_env = macos_arm64_worker_environment(
                        background_process_env_overrides(),
                        python_executable=worker_program,
                        slicer_home=slicer_home_val,
                        slicer_executable=launcher if Path(launcher).is_file() else None,
                    )
                    for key, value in arm64_env.items():
                        env.insert(key, value)
                else:
                    env = qt.QProcessEnvironment.systemEnvironment()
                    for key, value in background_process_env_overrides().items():
                        env.insert(key, value)
                process.setProcessEnvironment(env)

            self._importProcess = process
            self._importProcessGrouped = grouped
            self._importProcessGroupId = None
            self._importTempDir = tmp_dir
            self._importOutputBuffer = ""
            completed = {"done": False}
            last_output_lines: list[str] = []

            def flush_output(text: str) -> None:
                self._importOutputBuffer += text
                while "\n" in self._importOutputBuffer:
                    line, self._importOutputBuffer = self._importOutputBuffer.split("\n", 1)
                    cleaned = line.rstrip()
                    if cleaned:
                        last_output_lines.append(cleaned)
                        if len(last_output_lines) > 20:
                            del last_output_lines[0]
                        self.appendLog(cleaned)

            def on_started() -> None:
                if getattr(self, "_importProcessGroupId", None) is None:
                    self._importProcessGroupId = self._capture_background_process_group_id(process, grouped)
                if getattr(self, "_inputImportCancelRequested", False):
                    pgid = getattr(self, "_importProcessGroupId", None)
                    try:
                        pid = int(process.processId())
                    except Exception:
                        pid = 0
                    if pid > 0 or (grouped and pgid):
                        try:
                            kill_process_tree(pid, grouped=grouped, force=False, pgid=pgid)
                        except OSError:
                            pass

            def on_ready_read() -> None:
                if getattr(self, "_cleanedUp", False) or getattr(self, "_inputImportCancelRequested", False):
                    return
                flush_output(self._qbytearray_to_text(process.readAllStandardOutput()))

            def on_finished(exit_code: int, _exit_status: int = 0) -> None:
                if completed["done"]:
                    return
                completed["done"] = True
                if getattr(self, "_importProcess", None) is process and hasattr(process, "readAllStandardOutput"):
                    try:
                        flush_output(self._qbytearray_to_text(process.readAllStandardOutput()))
                    except Exception:
                        pass
                if self._importOutputBuffer.strip():
                    cleaned = self._importOutputBuffer.strip()
                    last_output_lines.append(cleaned)
                    self.appendLog(cleaned)
                    self._importOutputBuffer = ""
                if getattr(self, "_cleanedUp", False) or getattr(self, "_inputImportCancelRequested", False):
                    self._cleanup_import_process_resources(terminate=False)
                    return
                payload = None
                read_error: Optional[Exception] = None
                if result_path.is_file():
                    try:
                        payload = json.loads(result_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError) as exc:
                        read_error = exc
                self._cleanup_import_process_resources(terminate=False)
                if read_error is not None:
                    on_result(None, RuntimeError(f"Could not read input import result: {read_error}"))
                    return
                if isinstance(payload, dict) and payload.get("status") == "failed":
                    err_text = str(payload.get("error") or f"Input import failed (exit code {exit_code}).")
                    on_result(None, RuntimeError(err_text))
                    return
                if int(exit_code) != 0:
                    tail = last_output_lines[-1] if last_output_lines else ""
                    err_msg = tail or f"Input import subprocess failed (exit code {exit_code})."
                    on_result(None, RuntimeError(err_msg))
                    return
                if not isinstance(payload, dict):
                    on_result(None, RuntimeError("Input import subprocess did not write a result manifest."))
                    return
                on_result(payload, None)

            def on_error(error_code: Any = None) -> None:
                if completed["done"]:
                    return
                if getattr(self, "_cleanedUp", False) or getattr(self, "_inputImportCancelRequested", False):
                    completed["done"] = True
                    self._cleanup_import_process_resources(terminate=False)
                    return
                running = qprocess_is_running(process)
                if running:
                    return
                completed["done"] = True
                self._cleanup_import_process_resources(terminate=False)
                tail = last_output_lines[-1] if last_output_lines else ""
                err_msg = tail or f"Failed to run input import subprocess (Qt error {error_code})."
                on_result(None, RuntimeError(err_msg))

            callbacks = (
                ("started()", on_started),
                ("readyReadStandardOutput()", on_ready_read),
                ("finished(int,QProcess::ExitStatus)", on_finished),
                ("errorOccurred(QProcess::ProcessError)", on_error),
            )
            self._importProcessCallbacks = callbacks
            for signal_name, callback in callbacks:
                process.connect(signal_name, callback)
            self.appendLog(f"[Prepare Inputs] Launching subprocess: {program} {' '.join(launch_args)}")
            process.start(program, launch_args)
            if grouped and getattr(self, "_importProcessGroupId", None) is None:
                self._importProcessGroupId = self._capture_background_process_group_id(process, grouped)

        def finish_with_result(manifest: Optional[dict[str, Any]], exc: Optional[Exception]) -> None:
            if getattr(self, "_cleanedUp", False) or getattr(self, "_inputImportCancelRequested", False):
                reset_import_controls()
                return
            reset_import_controls()
            if exc is not None:
                err_text = str(exc)
                status_label.setText(err_text)
                self.appendLog(f"[Prepare Inputs] Failed: {err_text}")
                set_run_state(self, "failed")
                self._setStatus("error", err_text)
                if run_after:
                    slicer.util.errorDisplay(err_text, parent=self.parent)
                return
            assert manifest is not None
            self.appendLog("[Prepare Inputs] Result:\n" + json.dumps(manifest, indent=2, sort_keys=True))
            if (manifest.get("status") == "completed" and self._parameterNode is not None
                    and selection == self._input_import_selection()):
                status_label.setText("影像已导入" if zh else "Inputs ready")
                # D3: the job reports the folder it chose; without that key the config target was used.
                chosen = manifest.get("subject_choice") if isinstance(manifest.get("subject_choice"), dict) else {}
                effective_id = str(chosen.get("subject_id") or config.subject_id)
                effective_root = str(chosen.get("subject_root") or config.subject_root.as_posix())
                # R28: an Output Folder that names the subject folder moves to the folder the job chose.
                new_output_text = output_text
                named = named_subject_folder(output_text, base_id) if chosen else None
                beside = sibling_subject_folder(output_text, base_id, effective_id) if chosen else None
                if named is not None and beside is not None and beside[0] != named[0]:
                    new_output_text = str(beside[0] / beside[1])
                with slicer.util.NodeModify(self._parameterNode):
                    self._parameterNode.inputDirectory = effective_root
                    self._parameterNode.subjectId = effective_id
                    if new_output_text != output_text:
                        self._parameterNode.outputDirectory = new_output_text
                suffix_message = ""
                if chosen:
                    subject_field = getattr(self.ui, "subjectIdLineEdit", None)
                    if subject_field is not None and self._line_edit_text(subject_field) != effective_id:
                        subject_field.setText(effective_id)
                    self._subjectIdSuffixState = {"base": base_id, "effective": effective_id, "output": new_output_text}
                    if effective_id != base_id:
                        suffix_message = (
                            f"输入与受试者 {base_id} 已保存的数据不同。结果写入受试者 {effective_id}。" if zh
                            else f"The input differs from the data stored for subject {base_id}. "
                                 f"Results go to subject {effective_id}."
                        )
                        self.appendLog("[Prepare Inputs] " + suffix_message)
                self._preparedInputSelection = self._input_import_selection()
                self._apply_shared_inputs_to_workflow_fields()
                self._checkCanApply()
                if suffix_message:
                    # FE4: after _checkCanApply, whose input check would replace the notice.
                    self._setStatus("warning", suffix_message)
                if run_after:
                    self._onRunSelectedClicked()
                    if (
                        getattr(self, "_runState", None) == "importing"
                        and not self._pipelineActive
                        and getattr(self, "_setupJob", None) is None
                        and not getattr(self, "_inputImportPending", False)
                    ):
                        set_run_state(self, "idle")
                else:
                    set_run_state(self, "idle")
            else:
                if manifest.get("status") != "completed":
                    err_text = str(manifest.get("error") or manifest.get("message") or "Input import failed.")
                    status_label.setText(err_text)
                    set_run_state(self, "failed")
                    self._setStatus("error", err_text)
                    if run_after:
                        slicer.util.errorDisplay(err_text, parent=self.parent)
                else:
                    status_label.hide()
                    set_run_state(self, "idle")

        def finish_future(future) -> None:
            try:
                manifest = future.result()
            except Exception as exc:
                finish_with_result(None, exc)
            else:
                finish_with_result(manifest, None)

        if config.source_kind != "dicom":
            raw = self._prepare_inputs_widget_text("raw")
            if config.source_kind == "nrrd" and config.source.suffix.lower() == ".nhdr" and raw:
                resolved_raw = Path(raw).expanduser().resolve()
                if use_qprocess:
                    start_subprocess_job("detached_nrrd", {"raw_path": str(resolved_raw)}, finish_with_result)
                else:
                    from shared.prepare_inputs_cli import execute_import
                    start_thread_job(lambda: execute_import(config, {
                        "mode": "detached_nrrd", "raw_path": str(resolved_raw), "subject_choice": subject_choice,
                    }, log=None), finish_future)
            else:
                if use_qprocess:
                    start_subprocess_job("prepare", {}, finish_with_result)
                else:
                    from shared.prepare_inputs_cli import execute_import
                    start_thread_job(lambda: execute_import(config, {"mode": "prepare",
                                                                     "subject_choice": subject_choice}, log=None),
                                     finish_future)
            return

        def choose_series_from_list(series_raw: Any, exc: Optional[Exception]) -> None:
            if getattr(self, "_cleanedUp", False) or getattr(self, "_inputImportCancelRequested", False):
                reset_import_controls()
                return
            if exc is not None:
                finish_with_result(None, exc)
                return
            series = list(series_raw or [])
            if not series:
                finish_with_result(None, ValueError("No DICOM series found in the selected folder."))
                return
            if selection != self._input_import_selection():
                reset_import_controls()
                status_label.hide()
                set_run_state(self, "idle")
                return
            index = 0
            if len(series) > 1:
                hints = {
                    "diffusion_candidate": " · 疑似 DWI" if zh else " · likely DWI",
                    "map_or_localizer": " · 参数图 / 定位像" if zh else " · map / localizer",
                }
                labels = [
                    f"{idx + 1}. {entry['description']}" + hints.get(entry.get("hint"), "")
                    + (f" · #{entry['number']}" if entry.get("number") else "")
                    + f" · {entry['frames']} " + ("帧" if zh else "frames")
                    + (f" · {entry['acquisition_time']}" if entry.get("acquisition_time") else "")
                    for idx, entry in enumerate(series)
                ]
                picked = qt.QInputDialog.getItem(
                    self.parent, "DICOM", "选择原始扩散序列" if zh else "Select the original diffusion series", labels, 0, False,
                )
                label = (picked[0] if picked[1] else "") if isinstance(picked, tuple) else picked
                if not label:
                    reset_import_controls()
                    status_label.hide()
                    set_run_state(self, "idle")
                    return
                index = labels.index(str(label))
            selected_entry = dict(series[index])
            if use_qprocess:
                selected_entry["paths"] = [Path(p).as_posix() for p in (selected_entry.get("paths") or ())]
                start_subprocess_job("dicom", {"series_entry": selected_entry}, finish_with_result)
            else:
                from shared.prepare_inputs_cli import execute_import
                selected_entry["paths"] = [Path(str(p)) for p in (selected_entry.get("paths") or ())]
                start_thread_job(lambda: execute_import(config, {
                    "mode": "dicom", "series_entry": selected_entry, "subject_choice": subject_choice,
                }, log=None), finish_future)

        if use_qprocess:
            set_live_stage_text(
                self,
                "正在扫描 DICOM 序列…" if zh else "Scanning DICOM series…",
            )
            start_subprocess_job(
                "scan_dicom",
                {},
                lambda payload, exc: choose_series_from_list(
                    (payload or {}).get("series") if payload is not None else None,
                    exc,
                ),
            )
        else:
            from shared.dicom_input import scan_series
            start_thread_job(
                lambda: scan_series(config.source),
                lambda future: choose_series_from_list(
                    future.result() if not future.exception() else None,
                    future.exception(),
                ),
            )

    def _initialize_run_status_panel(self) -> None:
        install_run_status_panel(self)

    def _initialize_product_selection_summary(self) -> None:
        if getattr(self, "_selectedProductsSummaryLabel", None) is not None:
            return
        targets_layout = getattr(self.ui, "targetsLayout", None)
        configuration_layout = getattr(self.ui, "configurationLayout", None)
        if targets_layout is not None:
            configuration_layout = None
        elif configuration_layout is None:
            return
        summary = qt.QLabel("Selected products will appear here after the parameter node is ready.")
        summary.wordWrap = True
        summary.setObjectName("selectedProductsSummaryLabel")
        try:
            summary.setTextInteractionFlags(qt.Qt.TextSelectableByMouse | qt.Qt.TextSelectableByKeyboard)
        except Exception:
            pass
        summary.visible = False
        self._selectedProductsSummaryLabel = summary
        (targets_layout if targets_layout is not None else configuration_layout).addWidget(summary)
        # C4: one line under the target checkboxes naming the prerequisites that run automatically.
        from shared.ui_styles import is_dark_mode

        also_runs = qt.QLabel("")
        also_runs.wordWrap = True
        also_runs.setObjectName("alsoRunsAutomaticallyLabel")
        also_color = "#7CC4EA" if is_dark_mode(getattr(self, "_uiWidget", None)) else "#335B70"
        also_runs.setStyleSheet(f"QLabel#alsoRunsAutomaticallyLabel {{ color: {also_color}; }}")
        also_runs.visible = False
        self._alsoRunsLabel = also_runs
        (targets_layout if targets_layout is not None else configuration_layout).addWidget(also_runs)

    def _refresh_selected_products_summary(self) -> None:
        label = getattr(self, "_selectedProductsSummaryLabel", None)
        if not label:
            return
        if not self._parameterNode:
            label.setText("Selected products will appear here after the parameter node is ready.")
            return
        self._refresh_also_runs_note()
        run_closure = self._run_closure()  # R21: the request Run sends, as the "Also runs" note above
        text, target_text = selected_products_summary(
            run_closure.targets if run_closure is not None else (),
            BackendSelection(
                tractography=self._tractography_backend_text(),
                bundles=self._bundle_backend_text(),
                microstructure_stages=self._microstructure_stages_text(),
                connectome=(self._parameterNode.connectomeBackend or "auto").strip() or "auto",
            ),
        )
        if label.text != text:
            label.setText(text)
        run_button = getattr(self.ui, "runSelectedButton", None)
        if run_button:
            tip = "Run selected products after environment preflight. Current selection: " + target_text
            if run_button.toolTip != tip:
                run_button.setToolTip(tip)

    def _refresh_also_runs_note(self) -> None:
        """The "Also runs automatically" line, from the data-filtered request that Run sends (FC3).

        ``refresh_compact_algorithms`` also calls it, so the note follows a tile edit and the Refresh click like the
        family summary above it.
        """
        notice = getattr(self, "_alsoRunsLabel", None)
        if notice is None or not self._parameterNode:
            return
        notice_text = self._closure_notice_text(data_filtered=True)
        if notice.text != notice_text:
            notice.setText(notice_text)
        target_visible = bool(notice_text)
        if notice.visible != target_visible:
            notice.visible = target_visible

    def _configure_log_widget(self) -> None:
        configure_log_widget(getattr(self.ui, "logPlainTextEdit", None), line_limit=int(self._logLineLimit))
        clear_button = getattr(self.ui, "clearLogButton", None)
        if clear_button is not None:
            clear_button.setSizePolicy(qt.QSizePolicy.Fixed, qt.QSizePolicy.Fixed)

    def _apply_slicerddsurfer_ui_style(self) -> None:
        apply_widget_styles(self)

    def _set_run_progress_message(self, message: str) -> None:
        self._runProgressMessageSource = str(message or "")
        set_run_progress_message(
            self,
            translated_ui_message(getattr(self, "_onboardingLanguage", "en"), self._runProgressMessageSource),
        )

    def _set_run_summary_message(self, message: str, state: str = "") -> None:
        self._runSummaryMessageSource = str(message or "")
        set_run_summary_message(
            self,
            translated_ui_message(getattr(self, "_onboardingLanguage", "en"), self._runSummaryMessageSource),
            state,
        )

    def _run_summary_from_manifest(self, manifest: dict[str, Any]) -> tuple[str, str]:
        return run_summary_from_manifest(manifest)

    def _set_run_summary_from_manifest(self, manifest: dict[str, Any], fallback: str = "") -> None:
        message, status = self._run_summary_from_manifest(manifest)
        if message:
            self._set_run_summary_message(message, status)
        elif fallback:
            self._set_run_summary_message(fallback, "unknown")

    def _set_latest_report_path(self, report_path: str | Path | None) -> None:
        set_existing_report_path(self, "_latestReportPath", "_runReportButton", report_path)

    def _set_latest_output_tree_path(self, report_path: str | Path | None) -> None:
        set_existing_report_path(self, "_latestOutputTreePath", "_runOutputTreeButton", report_path)

    def _on_open_latest_report_clicked(self) -> None:
        report_path = getattr(self, "_latestReportPath", None)
        if not report_path:
            slicer.util.infoDisplay("No generated report is available yet.", parent=self.parent)
            return
        try:
            opened = qt.QDesktopServices.openUrl(qt.QUrl.fromLocalFile(Path(report_path).as_posix()))
        except Exception as exc:
            slicer.util.errorDisplay(f"Failed to open report:\n{exc}", parent=self.parent)
            return
        if not opened:
            slicer.util.infoDisplay(f"Report path: {report_path}", parent=self.parent)

    def _on_open_output_tree_report_clicked(self) -> None:
        report_path = getattr(self, "_latestOutputTreePath", None)
        if not report_path:
            slicer.util.infoDisplay("No generated output-tree report is available yet.", parent=self.parent)
            return
        try:
            opened = qt.QDesktopServices.openUrl(qt.QUrl.fromLocalFile(Path(report_path).as_posix()))
        except Exception as exc:
            slicer.util.errorDisplay(f"Failed to open output-tree report:\n{exc}", parent=self.parent)
            return
        if not opened:
            slicer.util.infoDisplay(f"Output-tree report path: {report_path}", parent=self.parent)

    def _table_item(self, text: str, state: str = ""):
        return table_item(text, state)

    def _set_run_status_table_rows(self, rows: list[dict[str, str]]) -> None:
        set_run_status_table_rows(self, rows)

    def _update_run_status_table_item(self, key_candidates: tuple[str, ...], status: str, reason: str = "") -> None:
        update_run_status_table_item(self, key_candidates, status, reason)

    def _task_keys_for_running_line(self, line: str) -> tuple[str, ...]:
        return task_keys_for_running_line(line)

    def _update_run_plan_table(self, plan) -> None:
        rows, summary, plan_state = rows_from_plan(plan)
        self._set_run_status_table_rows(rows)
        self._set_run_summary_message(
            f"Plan: {summary['will_run']} will run, {summary['skipped']} skipped/reused, {summary['blocked']} blocked.",
            plan_state,
        )
        self._set_run_progress_message(
            f"Run plan ready: {summary['will_run']} will run, "
            f"{summary['skipped']} skipped, {summary['blocked']} blocked."
        )

    def _update_run_result_table(self, result) -> None:
        manifest_data = {}
        try:
            manifest_data = json.loads(result.run_manifest_path.read_text(encoding="utf-8"))
        except Exception:
            manifest_data = {}
        rows = rows_from_result(result, manifest_data)
        self._set_run_status_table_rows(rows)
        if manifest_data:
            self._set_run_summary_from_manifest(manifest_data, fallback=f"Run finished. Manifest: {result.run_manifest_path}")
        self._set_run_progress_message(f"Run finished. Manifest: {result.run_manifest_path}")
        self._refresh_run_history(select_path=Path(result.run_manifest_path))

    def _on_run_status_table_double_clicked(self, row: int, column: int) -> None:
        table = getattr(self, "_runStatusTable", None)
        if not table:
            return
        path = row_open_path(table, row)
        if path is not None:
            qt.QDesktopServices.openUrl(qt.QUrl.fromLocalFile(path.as_posix()))

    def _browse_environment_dependency_path(self, item: dict[str, str], line_edit) -> None:
        current = self._line_edit_text(line_edit)
        start_dir = current if current else os.path.expanduser("~")
        language = getattr(self, "_onboardingLanguage", "en")
        localized_label = dependency_ui_text(language, item["id"], "label") or item["label"]
        dialog_title = f"{onboarding_text(language, 'select_path')} {localized_label}"
        if item.get("mode") == "file":
            selected = qt.QFileDialog.getOpenFileName(
                slicer.util.mainWindow(),
                dialog_title,
                start_dir,
            )
        else:
            selected = qt.QFileDialog.getExistingDirectory(
                slicer.util.mainWindow(),
                dialog_title,
                start_dir,
            )
        selected_text = selected[0] if isinstance(selected, tuple) else selected
        selected_text = str(selected_text or "").strip()
        if not selected_text:
            return
        line_edit.setText(selected_text)
        self._save_environment_path_setting(item["id"], selected_text)
        status_label = (getattr(self, "_environmentPathStatusLabels", {}) or {}).get(item["id"])
        if status_label:
            self._set_environment_path_status_label(status_label, "check pending", "pending")

    def _clear_environment_dependency_path(self, dependency_id: str, line_edit) -> None:
        line_edit.setText("")
        self._save_environment_path_setting(dependency_id, "")
        status_label = (getattr(self, "_environmentPathStatusLabels", {}) or {}).get(dependency_id)
        if status_label:
            self._set_environment_path_status_label(status_label, "check pending", "pending")

    def _on_environment_dependency_path_edited(self, dependency_id: str, line_edit) -> None:
        self._save_environment_path_setting(dependency_id, self._line_edit_text(line_edit))
        status_label = (getattr(self, "_environmentPathStatusLabels", {}) or {}).get(dependency_id)
        if status_label:
            self._set_environment_path_status_label(status_label, "check pending", "pending")

    def _environment_dependency_path_kwargs(self) -> dict[str, Any]:
        widgets = getattr(self, "_environmentPathLineEdits", {}) or {}
        kwargs: dict[str, Any] = {}
        for item in ENVIRONMENT_DEPENDENCY_PATHS:
            dependency_id = item["id"]
            widget = widgets.get(dependency_id)
            value = self._line_edit_text(widget) if widget else self._read_environment_path_setting(dependency_id)
            kwargs[dependency_id] = value if item.get("value_type") == "text" else (Path(value).expanduser() if value else None)
        selected_atlas = getattr(getattr(self, "_parameterNode", None), "wmaAtlas", "org") or "org"
        from shared.optional_assets import inherited_wma_atlas_directory
        kwargs["wma_atlas_dir"] = inherited_wma_atlas_directory(
            kwargs.get("wma_atlas_dir"), selected_atlas, kwargs.get("model_assets_dir"))
        return kwargs

    def _batch_mask_state(self, batch_root_text: str, output_root_text: str = "") -> tuple[int, bool]:
        """U3: ``(subjects found, every subject has a user mask)``. A filesystem scan only; no image is read.

        Subjects come from the batch script's own discovery, without arranging inputs, so the GUI and the
        batch run see the same subjects. Any error counts as no subject found.
        """
        if not batch_root_text:
            return 0, False
        try:
            import importlib.util

            from shared.pipeline import inspect_subject_directory

            module = sys.modules.get("_sdds_batch_discovery")
            if module is None:
                script = Path(__file__).resolve().parents[1] / "scripts" / "run_batch_pipeline.py"
                spec = importlib.util.spec_from_file_location("_sdds_batch_discovery", script)
                module = importlib.util.module_from_spec(spec)
                sys.modules["_sdds_batch_discovery"] = module  # dataclasses look their module up here
                try:
                    spec.loader.exec_module(module)
                except BaseException:
                    sys.modules.pop("_sdds_batch_discovery", None)
                    raise
            subjects, _skipped = module.discover_subjects(
                Path(batch_root_text).expanduser(), arrange_inputs="none",
                output_root=Path(output_root_text).expanduser() if output_root_text else None)
            masked = 0
            for subject in subjects:
                mask_file = Path(subject.subject_root) / "input" / "nodif_brain_mask.nii.gz"
                has_mask = (mask_file.is_file()
                            and not mask_file.with_name("nodif_brain_mask.manifest.json").is_file())
                if not has_mask and not str(subject.mode).startswith("subject_root"):
                    has_mask = bool(inspect_subject_directory(subject.subject_root, subject.subject_id).get("has_mask"))
                masked += bool(has_mask)
            return len(subjects), masked == len(subjects)
        except Exception:
            return 0, False

    def _environment_check_kwargs(
        self,
        *,
        subject_root_text: str = "",
        output_root_text: str = "",
        external_paths: Optional[dict[str, Optional[Path]]] = None,
    ) -> dict[str, Any]:
        node = self._parameterNode
        if not node:
            return {}
        external_paths = external_paths if external_paths is not None else self._environment_dependency_path_kwargs()
        batch_mode = bool(getattr(node, "batchMode", False))
        # U3: in batch mode the single-subject field is not an input; the subjects come from the batch root.
        subject_root_text = "" if batch_mode else (subject_root_text or (node.inputDirectory or "")).strip()
        output_root_text = self._effective_output_root_text(output_root_text)
        # R15: the check follows the request that Run sends (the data-filtered one), so the Run click, the
        # Check button and the cached signature all see the same targets, tracking algorithms and stage flags.
        run_request = self._filtered_run_request()
        if run_request is None:
            targets = self._selected_environment_targets()
            tractography_backend = self._closure_tractography_backend_text()
            run_free_water, run_noddi = self._microstructure_stage_flags()
            run_dki = self._microstructure_dki_enabled()
        else:
            closure = self._data_filtered_closure(run_request)
            targets = selected_environment_targets(closure.targets)
            tractography_backend = run_request.tractography_backend or self._tractography_backend_text()
            if "tractography" in closure.targets:
                from shared.algorithm_selection import choice_value
                tractography_backend = choice_value(closure.algorithms_text)
            run_free_water, run_noddi, run_dki = run_request.freewater, run_request.noddi, run_request.dki
        mask_backend = (getattr(node, "brainMaskBackend", "pnl_cnn") or "pnl_cnn").strip()
        preprocessing_stages = (getattr(node, "orchestrationPreprocessingStages", "") or "").strip()
        inspected = inspect_input_directory(self, subject_root_text, effective_subject_id(node.subjectId, subject_root_text)) if subject_root_text else {}
        raw_inputs_known = inspected.get("mode") in {"subject_root", "dicom", "nifti", "nrrd"}
        input_root = inspected.get("subject_root") or subject_root_text
        input_dir = Path(input_root).expanduser() / "input" if input_root else None
        mask_file = input_dir / "nodif_brain_mask.nii.gz" if input_dir else None
        user_mask_exists = bool(
            (mask_file and mask_file.is_file() and not mask_file.with_name("nodif_brain_mask.manifest.json").is_file())
            or inspected.get("has_mask")
        )
        if batch_mode:
            # U3: a mask runtime is required only when a discovered subject lacks a mask. With no discoverable
            # subject nothing is demanded here: each subject CLI run checks its own inputs.
            subjects_found, every_subject_has_mask = self._batch_mask_state(
                str(getattr(node, "batchRoot", "") or "").strip(), output_root_text)
            brain_mask_required = bool(subjects_found) and gui_brain_mask_required(
                targets,
                input_known=True,
                input_mask_exists=every_subject_has_mask,
                preprocessing_on=bool(node.targetPreprocessing),
                mask_backend=mask_backend,
                preprocessing_stages=preprocessing_stages,
            )
        else:
            brain_mask_required = gui_brain_mask_required(
                targets,
                input_known=raw_inputs_known,
                input_mask_exists=user_mask_exists,
                preprocessing_on=bool(node.targetPreprocessing),
                mask_backend=mask_backend,
                preprocessing_stages=preprocessing_stages,
            )
        configured_py = external_paths.get("python_executable")
        if not configured_py:
            try:
                from shared.macos_python_runtime import resolve_macos_arm64_python

                arm64_py = resolve_macos_arm64_python(module_root=Path(__file__).resolve().parents[1])
                if arm64_py is not None:
                    configured_py = arm64_py
            except Exception:
                pass
        same_interpreter = True
        if configured_py:
            try:
                from shared.external_process import interpreter_path

                same_interpreter = interpreter_path(Path(configured_py)).resolve() == interpreter_path(Path(sys.executable)).resolve()
            except Exception:
                same_interpreter = False
        python_path_entries = (
            tuple(
                Path(entry).expanduser().resolve()
                for entry in sys.path
                if entry and Path(entry).expanduser().exists()
            )
            if same_interpreter
            else (Path(__file__).resolve().parents[1],)
        )
        return {
            "targets": targets,
            "subject_root": Path(subject_root_text).expanduser() if subject_root_text else None,
            "output_root": Path(output_root_text).expanduser() if output_root_text else None,
            "brain_mask_backend": mask_backend,
            "wma_atlas": getattr(node, "wmaAtlas", "org") or "org",
            "brain_mask_device": getattr(node, "brainMaskDevice", "auto") or "auto",
            "pnl_mask_route": getattr(node, "pnlMaskRoute", "auto") or "auto",
            "tractcloud_device": (node.ddsegDevice or "auto").strip() or "auto",
            "brain_mask_required": bool(brain_mask_required),
            "tractography_backend": tractography_backend,
            "connectome_backend": (node.connectomeBackend or "auto").strip(),
            "ddseg_device": (node.ddsegDevice or "auto").strip() or "auto",
            "surface_device": (node.device or "auto").strip() or "auto",
            "python_path_entries": python_path_entries,
            "microstructure_run_free_water": run_free_water,
            "microstructure_run_noddi": run_noddi,
            "microstructure_run_dki": run_dki,
            "dki_fit_method": getattr(node, "orchestrationDkiFitMethod", "MKCURVE") or "MKCURVE",
            "preprocessing_execution_backend": os.environ.get("SLICERDSPACE_PREPROCESSING_EXECUTION_BACKEND")
            or ("native" if sys.platform == "win32" else None),
            "preprocessing_stages": preprocessing_stages or None,
            **external_paths,
        }

    def _environment_check_signature(self, kwargs: dict[str, Any]) -> tuple:
        normalized = []
        for key, value in sorted(kwargs.items()):
            if isinstance(value, Path):
                normalized.append((key, value.expanduser().as_posix()))
            elif isinstance(value, tuple):
                normalized.append((key, tuple(str(item) for item in value)))
            else:
                normalized.append((key, value))
        return tuple(normalized)

    def _cache_environment_result(self, result, signature: tuple) -> None:
        self._lastEnvironmentResult = result
        self._lastEnvironmentSignature = signature
        self._lastEnvironmentCheckedAt = monotonic()
        try:
            payload = {
                "checked_at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
                "signature": signature,
                "summary": result.to_dict() if hasattr(result, "to_dict") else {},
            }
            slicer.app.userSettings().setValue(
                self._user_settings_key("lastEnvironmentCheck"),
                json.dumps(payload, ensure_ascii=False),
            )
        except Exception:
            pass

    def _cached_environment_result(self, signature: tuple):
        result = getattr(self, "_lastEnvironmentResult", None)
        if result is None or getattr(self, "_lastEnvironmentSignature", None) != signature:
            return None
        age = monotonic() - float(getattr(self, "_lastEnvironmentCheckedAt", 0.0) or 0.0)
        if age > float(getattr(self, "_environmentCacheTtlSeconds", 300.0) or 300.0):
            return None
        return result

    def _set_environment_path_status_label(self, label, text: str, state: str) -> None:
        from shared.ui_styles import is_dark_mode

        for dependency_id, candidate in (getattr(self, "_environmentPathStatusLabels", {}) or {}).items():
            if candidate is label:
                sources = getattr(self, "_environmentPathStatusSources", None)
                if sources is not None:
                    sources[dependency_id] = str(text or "")
                states = getattr(self, "_environmentPathStatusStates", None)
                if states is not None:
                    states[dependency_id] = str(state or "")
                break
        label.setText(translated_ui_message(getattr(self, "_onboardingLanguage", "en"), text))
        label.setStyleSheet(environment_path_status_style(state, dark=is_dark_mode(getattr(self, "_uiWidget", None))))

    def _path_status_dependencies(self, result, dependency_id: str) -> list:
        return path_status_dependencies(result, dependency_id)

    def _format_detected_source(self, source: str) -> str:
        return format_detected_source(source)

    def _update_environment_path_status_labels(self, result=None) -> None:
        labels = getattr(self, "_environmentPathStatusLabels", {}) or {}
        if not labels:
            return
        for item in ENVIRONMENT_DEPENDENCY_PATHS:
            dependency_id = item["id"]
            label = labels.get(dependency_id)
            if not label:
                continue
            if result is None:
                self._set_environment_path_status_label(label, "not checked", "unchecked")
                continue
            dependencies = self._path_status_dependencies(result, dependency_id)
            text, state = environment_path_status_from_dependencies(dependencies)
            self._set_environment_path_status_label(label, text, state)

    def _find_slicer_module_panel(self):
        try:
            mw = slicer.util.mainWindow() if hasattr(slicer, "util") else None
            if mw is not None:
                if hasattr(mw, "modulePanel"):
                    panel = mw.modulePanel() if callable(mw.modulePanel) else mw.modulePanel
                    if panel is not None:
                        return panel
                if hasattr(slicer.util, "findChild"):
                    panel = slicer.util.findChild(mw, "ModulePanel")
                    if panel is not None:
                        return panel
        except Exception:
            pass
        curr = getattr(self, "parent", None)
        while curr is not None:
            if hasattr(curr, "setHelpAndAcknowledgmentVisible") or (
                hasattr(curr, "inherits") and curr.inherits("qSlicerModulePanel")
            ):
                return curr
            parent_fn = getattr(curr, "parentWidget", None)
            curr = parent_fn() if callable(parent_fn) else None
        return None

    def _set_module_help_section_hidden(self, hidden: bool, *, _retry: bool = True) -> None:
        """Hide Slicer's outer Help & Acknowledgement collapsible bar while SlicerDSpace is active."""

        panel = self._find_slicer_module_panel()
        if panel is None:
            if hidden and _retry:
                try:
                    qt.QTimer.singleShot(
                        0,
                        lambda: (
                            not getattr(self, "_cleanedUp", False)
                            and self._set_module_help_section_hidden(True, _retry=False)
                        ),
                    )
                except Exception:
                    pass
            return
        try:
            if hidden:
                if getattr(self, "_savedModulePanelHelpVisible", None) is None:
                    if hasattr(panel, "isHelpAndAcknowledgmentVisible"):
                        vis_attr = panel.isHelpAndAcknowledgmentVisible
                        prev = bool(vis_attr() if callable(vis_attr) else vis_attr)
                    elif hasattr(panel, "helpAndAcknowledgmentVisible"):
                        prev = bool(panel.helpAndAcknowledgmentVisible)
                    else:
                        prev = True
                    self._savedModulePanelHelpVisible = prev
                if hasattr(panel, "setHelpAndAcknowledgmentVisible"):
                    panel.setHelpAndAcknowledgmentVisible(False)
                elif hasattr(panel, "helpAndAcknowledgmentVisible"):
                    panel.helpAndAcknowledgmentVisible = False
            else:
                saved = getattr(self, "_savedModulePanelHelpVisible", None)
                if saved is not None:
                    if hasattr(panel, "setHelpAndAcknowledgmentVisible"):
                        panel.setHelpAndAcknowledgmentVisible(bool(saved))
                    elif hasattr(panel, "helpAndAcknowledgmentVisible"):
                        panel.helpAndAcknowledgmentVisible = bool(saved)
                    self._savedModulePanelHelpVisible = None
        except Exception:
            pass

    def cleanup(self) -> None:
        if getattr(self, "_cleanedUp", False):
            return
        self._cleanedUp = True
        close_input_format_help_popovers(self, destroy=True)
        close_help_popup(self, destroy=True)
        _close_algorithm_picker(self)
        try:
            from shared.ui_roi_tracking import cancel_roi_tracking_job, deactivate_roi_eyedropper

            deactivate_roi_eyedropper(self)
            cancel_roi_tracking_job(self)
        except Exception:
            pass
        try:
            from shared.ui_update_panel import cleanup_update_panel

            cleanup_update_panel(self)
        except Exception:
            pass
        uninstall_theme_change_listener(self)
        self._set_module_help_section_hidden(False, _retry=False)
        try:
            slicer.app.disconnect("aboutToQuit()", self.cleanup)
        except Exception:
            pass
        try:
            uninstall_close_guard(self)
        except Exception:
            pass
        job = getattr(self, "_setupJob", None)
        if job:
            job.shutdown()
        self._inputPreviewPending = False
        self._cleanup_input_preview_process(terminate=True)
        try:
            from shared.ui_compact import stop_input_preview_loading_animation

            stop_input_preview_loading_animation(self)
        except Exception:
            pass
        self._inputImportPending = False
        self._cleanup_import_process_resources(terminate=True)
        process = getattr(self, "_backgroundProcess", None)
        if process is not None and qprocess_is_running(process):
            # Teardown cannot rely on timers or callbacks into deleted widgets.
            for signal_name, callback in (
                ("readyReadStandardOutput()", self._onBackgroundProcessReadyRead),
                ("finished(int,QProcess::ExitStatus)", self._onBackgroundProcessFinished),
                ("errorOccurred(QProcess::ProcessError)", self._onBackgroundProcessError),
            ):
                try:
                    process.disconnect(signal_name, callback)
                except Exception:
                    pass
            self._backgroundCancelRequested = True
            self._signal_background_process(process, force=False)
            if not process.waitForFinished(15000):
                self._signal_background_process(process, force=True)
                process.waitForFinished(3000)
            pgid = getattr(self, "_backgroundProcessGroupId", None)
            if getattr(self, "_backgroundProcessGrouped", False) and pgid:
                finish_process_group(pgid, grace_seconds=15)
            self._write_cancelled_manifest_safe()
        # Cancelled launchers can exit before their children. The event loop
        # may stop before the delayed force-kill callback gets its turn.
        for pgid in list(getattr(self, "_pendingCancelledProcessGroups", set())):
            finish_process_group(pgid, grace_seconds=15)
        self._pendingCancelledProcessGroups = set()
        stop_progress_polling(self)
        stop_run_animation(self)
        self._end_worker_tracking()
        try:
            dock_results_body(self)  # a Results window must not keep the tree when the panel goes away
        except Exception:
            pass
        timer = getattr(self, "_runHistoryRefreshTimer", None)
        if timer is not None:
            timer.stop()
        timer = getattr(self, "_commonUserSettingsSaveTimer", None)
        if timer is not None:
            timer.stop()
        self.removeObservers()

    def enter(self) -> None:
        self._set_module_help_section_hidden(True)
        try:
            from shared.ui_styles import theme_signature

            if theme_signature(getattr(self, "_uiWidget", None)) != getattr(self, "_activeAppearanceSignature", None):
                self._apply_slicerddsurfer_ui_style()
        except Exception:
            pass
        self.initializeParameterNode()
        from shared.setup_resume import refresh_setup_button
        refresh_setup_button(self)
        # Runs may have been produced from the command line or another session.
        self._refresh_run_history()
        fit = getattr(self, "_queueCompactFit", None)
        if callable(fit):
            fit()
        try:
            from shared.ui_update_panel import maybe_prompt_pending_companion_updates

            qt.QTimer.singleShot(450, lambda: maybe_prompt_pending_companion_updates(self))
        except Exception:
            pass

    def exit(self) -> None:
        close_input_format_help_popovers(self, destroy=False)
        close_help_popup(self)
        _close_algorithm_picker(self)
        self._set_module_help_section_hidden(False, _retry=False)
        if self._parameterNode:
            if self._parameterNodeGuiTag is not None:
                self._parameterNode.disconnectGui(self._parameterNodeGuiTag)
            self._parameterNodeGuiTag = None
            if self.hasObserver(self._parameterNode, vtk.vtkCommand.ModifiedEvent, self._checkCanApply):
                self.removeObserver(self._parameterNode, vtk.vtkCommand.ModifiedEvent, self._checkCanApply)

    def onSceneStartClose(self, caller, event) -> None:
        from shared.ui_algorithm_picker import close_algorithm_picker

        close_algorithm_picker(self)
        self.setParameterNode(None)

    def _queue_output_visibility_refresh(self, caller=None, event=None) -> None:
        if getattr(self, "_outputVisibilityRefreshPending", False):
            return
        self._outputVisibilityRefreshPending = True

        def refresh():
            self._outputVisibilityRefreshPending = False
            if not getattr(self, "_cleanedUp", False):
                from shared.ui_run_history import _refresh_output_visibility
                _refresh_output_visibility(self)

        qt.QTimer.singleShot(0, refresh)

    def onSceneEndClose(self, caller, event) -> None:
        self._observe_slice_composite_nodes()
        self._queue_output_visibility_refresh()
        self._queue_input_preview_stepper_refresh()
        if self.parent.isEntered:
            self.initializeParameterNode()

    def initializeParameterNode(self) -> None:
        self.setParameterNode(self.logic.getParameterNode())
        if not self._parameterNode:
            return

        if not (self._parameterNode.ddparcelAtlasPath or "").strip():
            module_root = Path(__file__).resolve().parent.parent
            atlas_path, atlas_error = model_asset_path_or_none(
                "Resources/Data/100HCP-population-mean-T2.nii.gz", repo_root=module_root
            )
            if atlas_error is not None:
                # A tampered/corrupt asset must not abort module
                # initialization (that would leave the user unable to reach
                # the environment-check/redownload UI at all); log it and
                # leave the field for the user to fill in after redownloading.
                self.appendLog(f"[Model assets] DDParcel atlas failed integrity check: {atlas_error}")
            elif atlas_path is not None and atlas_path.is_file():
                self._parameterNode.ddparcelAtlasPath = atlas_path.as_posix()

        ddseg_weights_dir, ddseg_weights_error = model_asset_path_or_none(
            "segmentation/weights", repo_root=Path(__file__).resolve().parent.parent
        )
        if ddseg_weights_error is not None:
            self.appendLog(f"[Model assets] DDSeg weights failed integrity check: {ddseg_weights_error}")
        elif (
            not (self._parameterNode.ddsegWeightsDir or "").strip()
            and ddseg_weights_dir is not None
            and ddseg_weights_dir.is_dir()
        ):
            self._parameterNode.ddsegWeightsDir = ddseg_weights_dir.as_posix()

        slicer_base = self._default_slicer_base_dir()
        if not (self._parameterNode.ddsegSlicerBase or "").strip() and slicer_base is not None:
            self._parameterNode.ddsegSlicerBase = slicer_base.as_posix()

        slicer_dmri = self._default_slicerdmri_dir()
        if not (self._parameterNode.ddsegSlicerExt or "").strip() and slicer_dmri is not None:
            self._parameterNode.ddsegSlicerExt = slicer_dmri.as_posix()

    def _default_slicer_base_dir(self) -> Optional[Path]:
        app = getattr(slicer, "app", None)
        if app is None:
            return None
        try:
            return Path(str(app.slicerHome)).resolve()
        except Exception:
            return None

    def _default_slicerdmri_dir(self) -> Optional[Path]:
        slicer_base = self._default_slicer_base_dir()
        if slicer_base is None:
            return None
        extensions_root = slicer_base / "slicer.org"
        if not extensions_root.is_dir():
            return None
        for candidate in sorted(extensions_root.glob("Extensions-*/*")):
            if candidate.is_dir() and candidate.name == "SlicerDMRI":
                return candidate.resolve()
        return None

    def _jump_to_module(self, target: str) -> None:
        """Handle navigation button clicks."""
        if target == "DDSeg":
            try:
                slicer.util.selectModule("SlicerDSpace")
                panel = getattr(self.ui, "ddsegCollapsibleButton", None)
                if panel:
                    panel.collapsed = False
                    panel.raise_()
            except Exception:
                pass
            slicer.util.showStatusMessage("DDSeg pipeline is available in this module", 3000)
            return
        if target == "LOCAL_DDSURFER":
            try:
                slicer.util.selectModule("SlicerDSpace")
            except Exception:
                pass
            slicer.util.showStatusMessage("Jumped to DDSurfer configuration", 3000)
            return

        if target == "LOCAL_MICROSTRUCTURE":
            try:
                slicer.util.selectModule("SlicerDSpace")
                panel = getattr(self.ui, "microstructureCollapsibleButton", None)
                if panel:
                    panel.collapsed = False
                    panel.raise_()
            except Exception:
                pass
            slicer.util.showStatusMessage("Jumped to microstructure workflow", 3000)
            return

        try:
            slicer.util.selectModule(target)
            slicer.util.showStatusMessage(f"Jumped to {target}", 3000)
        except Exception:
            slicer.util.infoDisplay(f"Module {target} not installed or not yet implemented. Coming soon.")

    def setParameterNode(self, inputParameterNode) -> None:
        if self._parameterNode:
            if self._parameterNodeGuiTag is not None:
                self._parameterNode.disconnectGui(self._parameterNodeGuiTag)
            if self.hasObserver(self._parameterNode, vtk.vtkCommand.ModifiedEvent, self._checkCanApply):
                self.removeObserver(self._parameterNode, vtk.vtkCommand.ModifiedEvent, self._checkCanApply)
        self._parameterNode = inputParameterNode
        self._parameterNodeGuiTag = None
        if self._parameterNode:
            self._restore_common_user_settings_to_node()
            from shared.ui_advanced_layout import enforce_single_subject_gui
            enforce_single_subject_gui(self._parameterNode)
            self._parameterNodeGuiTag = self._parameterNode.connectGui(self.ui)
            self.addObserver(self._parameterNode, vtk.vtkCommand.ModifiedEvent, self._checkCanApply)
            self._checkCanApply()

    def _sync_path_widget(self, widget, desired: str) -> None:
        if not widget or widget.currentPath == desired:
            return
        blocker = QSignalBlocker(widget)
        widget.setCurrentPath(desired)
        del blocker

    def _sync_line_edit(self, widget, desired: str) -> None:
        if not widget:
            return
        current_text = widget.text() if callable(getattr(widget, "text", None)) else widget.text
        if current_text == desired:
            return
        blocker = QSignalBlocker(widget)
        widget.setText(desired)
        del blocker

    def _sync_combo_text(self, widget, desired: str, *, via_index: bool = True) -> None:
        if not widget or widget.currentText == desired:
            return
        blocker = QSignalBlocker(widget)
        if via_index:
            index = widget.findText(desired)
            if index >= 0:
                widget.setCurrentIndex(index)
        else:
            widget.setCurrentText(desired)
        del blocker

    def _sync_checkbox(self, widget, desired: bool) -> None:
        if not widget or widget.isChecked() == desired:
            return
        blocker = QSignalBlocker(widget)
        widget.setChecked(desired)
        del blocker

    def _sync_spinbox(self, widget, desired: int) -> None:
        if not widget or widget.value == desired:
            return
        blocker = QSignalBlocker(widget)
        widget.value = desired
        del blocker

    def _checkCanApply(self, caller=None, event=None) -> None:
        if getattr(self, "_syncingDetectedInputFormat", False):
            return
        sync_parameter_node_to_ui(self)
        self._refresh_selected_products_summary()
        self._refresh_advanced_run_settings()
        self.validateInputs(manual=False)
        self._refresh_run_button_state(self._refresh_topup_controls())
        self._schedule_run_history_refresh()
        self._schedule_common_user_settings_save()

    def _update_parameter_node(self, attribute: str, value: Any) -> bool:
        if not self._parameterNode:
            return False
        with slicer.util.NodeModify(self._parameterNode):
            setattr(self._parameterNode, attribute, value)
        return True

    def _onUnifiedTorchDeviceChanged(self, value_or_index: Any) -> None:
        if not self._parameterNode:
            return
        combo = getattr(self.ui, "unifiedTorchDeviceComboBox", None)
        if isinstance(value_or_index, int):
            if combo is None or value_or_index < 0:
                return
            raw = combo.itemData(value_or_index) if hasattr(combo, "itemData") else None
            if not raw:
                raw = getattr(combo, "currentText", "auto")
        else:
            raw = value_or_index
        device = str(raw or "auto").strip().lower() or "auto"
        if device.startswith("auto"):
            device = "auto"
        elif device.startswith("mps"):
            device = "mps"
        elif device.startswith("cuda"):
            device = device.split()[0]
        elif device != "cpu":
            device = "auto"
        with slicer.util.NodeModify(self._parameterNode):
            self._parameterNode.device = device
            self._parameterNode.ddsegDevice = device
            self._parameterNode.brainMaskDevice = "cuda" if device.startswith("cuda") else device
        self._lastEnvironmentResult = None
        self._lastEnvironmentSignature = None
        self._checkCanApply()

    def _onSelectStreamlinesChanged(self, value: int) -> None:
        node = getattr(self, "_parameterNode", None)
        if node is None:
            return
        from shared.ui_tractography_params import (
            CSD_ACT_DEFAULTS,
            get_node_parameter,
            parse_csd_act_overrides,
            set_node_parameter,
        )

        raw = str(get_node_parameter(node, "csdActParameters", "{}") or "{}").strip() or "{}"
        if raw == "{}":
            return
        try:
            overrides = parse_csd_act_overrides(raw)
        except Exception:
            return
        if "select_streamlines" not in overrides:
            return
        count = int(value)
        if count == CSD_ACT_DEFAULTS["select_streamlines"]:
            overrides.pop("select_streamlines", None)
        elif 1000 <= count <= 10_000_000:
            overrides["select_streamlines"] = count
        else:
            return
        updated = json.dumps(overrides, sort_keys=True) if overrides else "{}"
        if updated != raw:
            with slicer.util.NodeModify(node):
                set_node_parameter(node, "csdActParameters", updated)
            self._schedule_common_user_settings_save()

    def _onTractographyBackendChanged(self, value: str) -> None:
        self._refresh_advanced_run_settings(backend=(value or "").strip() or None)

    def _onBundleBackendChanged(self, value: str) -> None:
        self._refresh_bundle_backend_highlight(bundle_backend=(value or "").strip() or None)

    def _onBatchRootPathChanged(self, value: str) -> None:
        self._update_parameter_node("batchRoot", str(value or "").strip())

    def _onWmaInputTractographyPathChanged(self, value: str) -> None:
        self._update_parameter_node("wmaInputTractography", str(value or "").strip())

    def _default_run_name_for_backend(self, backend: str) -> str:
        return default_run_name_for_backend(backend)

    def _is_auto_generated_run_name(self, run_name: str) -> bool:
        return is_auto_generated_run_name(run_name)

    def _refresh_advanced_run_settings(self, *, backend: Optional[str] = None) -> None:
        node = self._parameterNode
        has_compact_categories = hasattr(self, "_advancedCategorySelector")
        if node:
            groups = (
                (not has_compact_categories and bool(node.targetMicrostructure), ("orchestrationMicrostructureStagesLabel", "orchestrationMicrostructureStageOptions")),
                (bool(node.targetMicrostructure), ('parallelModelsLabel','parallelModelsSpinBox')),
                (bool(node.targetMicrostructure) and self._microstructure_dki_enabled(),
                 ("orchestrationDkiFitMethodLabel", "orchestrationDkiFitMethodComboBox")),
                (bool(node.targetMicrostructure) and self._microstructure_ifw_enabled(),
                 ("orchestrationIfwEchoTimeLabel", "orchestrationIfwEchoTimeLineEdit",
                  "orchestrationIfwT2TissueLabel", "orchestrationIfwT2TissueLineEdit",
                  "orchestrationIfwT2CsfLabel", "orchestrationIfwT2CsfLineEdit")),
                (not has_compact_categories and bool(node.targetBundles), ("orchestrationBundleBackendLabel", "orchestrationBundleBackendComboBox")),
                (not has_compact_categories and bool(node.targetTractography or node.targetBundles or node.targetConnectome), ("orchestrationTractographyBackendLabel", "orchestrationTractographyBackendComboBox")),
                (False, ("batchModeLabel", "batchModeCheckBox", "batchRootLabel", "batchRootPath", "batchSizeLabel", "batchSizeSpinBox", "batchArrangeInputsLabel", "batchArrangeInputsComboBox")),
            )
            for visible, names in groups:
                for name in names:
                    control = getattr(self.ui, name, None)
                    if control and control.visible != visible:
                        control.visible = visible
            legacy_combo = getattr(self.ui, "orchestrationMicrostructureStagesComboBox", None)
            if legacy_combo is not None and legacy_combo.visible:
                legacy_combo.visible = False
        backend = (backend or self._tractography_backend_text() or "ukf").strip() or "ukf"
        run_name_edit = getattr(self.ui, "orchestrationRunNameLineEdit", None)
        current_run_name = self._line_edit_text(run_name_edit) if run_name_edit else ""
        desired_default = self._default_run_name_for_backend(backend)
        if run_name_edit and self._is_auto_generated_run_name(current_run_name) and current_run_name != desired_default:
            run_name_edit.setText(desired_default)
            self._update_parameter_node("orchestrationRunName", desired_default)

        streamline_label = getattr(self.ui, "orchestrationSelectStreamlinesLabel", None)
        streamline_spinbox = getattr(self.ui, "orchestrationSelectStreamlinesSpinBox", None)
        if not streamline_label or not streamline_spinbox:
            self._refresh_bundle_backend_highlight()
            return

        control_state = streamline_control_state(backend)
        if streamline_spinbox.enabled != control_state.enabled:
            streamline_spinbox.enabled = control_state.enabled
        streamlines_visible = control_state.enabled and (not node or bool(node.targetTractography or node.targetConnectome))
        if streamline_spinbox.visible != streamlines_visible:
            streamline_spinbox.visible = streamlines_visible
        if streamline_label.visible != streamlines_visible:
            streamline_label.visible = streamlines_visible
        if streamline_label.text != control_state.label:
            streamline_label.text = control_state.label
        if streamline_label.toolTip != control_state.tooltip:
            streamline_label.toolTip = control_state.tooltip
        if streamline_spinbox.toolTip != control_state.tooltip:
            streamline_spinbox.toolTip = control_state.tooltip
        self._refresh_bundle_backend_highlight()
        from shared.ui_advanced_layout import refresh_advanced_categories
        refresh_advanced_categories(self)

    def _refresh_bundle_backend_highlight(self, *, bundle_backend: Optional[str] = None) -> None:
        from shared.ui_styles import is_dark_mode, set_stylesheet_if_changed

        dark = is_dark_mode(getattr(self, "_uiWidget", None))
        active_sections = active_bundle_backend_sections(bundle_backend or self._bundle_backend_text())
        node = self._parameterNode
        for name in ("wmqlQueryPresetLabel", "wmqlQueryPresetComboBox", 'wmqlQuerySelectionLabel', 'wmqlQuerySelectionLineEdit'):
            control = getattr(self.ui, name, None)
            if control is not None:
                from shared.algorithm_selection import algorithms, BUNDLES
                target_vis = bool(node and node.targetBundles and "wmql" in algorithms(bundle_backend or self._bundle_backend_text(), BUNDLES, "tractcloud"))
                if control.visible != target_vis:
                    control.visible = target_vis

        wma_active = "wma" in active_sections
        wma_input_widgets = (
            getattr(self.ui, "wmaAtlasLabel", None),
            getattr(self.ui, "wmaAtlasComboBox", None),
            getattr(self.ui, "wmaInputTractographyLabel", None),
            getattr(self.ui, "wmaInputTractographyPath", None),
        )
        for widget in wma_input_widgets:
            if widget is not None:
                if widget.enabled != wma_active:
                    widget.enabled = wma_active
                if widget.visible != wma_active:
                    widget.visible = wma_active

        label_groups = getattr(self, "_environmentBackendSectionLabels", {}) or {}
        row_groups = getattr(self, "_environmentBackendSectionRows", {}) or {}
        for key in ("wma", "tractcloud"):
            title_label, description_label = label_groups.get(key, (None, None))
            active = key in active_sections
            title_style, description_style = optional_backend_label_styles(active, dark=dark)
            if title_label:
                set_stylesheet_if_changed(title_label, title_style)
            if description_label:
                set_stylesheet_if_changed(description_label, description_style)

            for widgets in row_groups.get(key, []):
                for widget in widgets:
                    if widget is None:
                        continue
                    if hasattr(widget, "setStyleSheet"):
                        style = optional_backend_widget_style(widget.__class__.__name__, active, dark=dark)
                        if style is not None:
                            set_stylesheet_if_changed(widget, style)

    def appendLog(self, text: str) -> None:
        append_log(self, text)

    def _trim_log_widget(self, log_widget) -> None:
        limit = int(getattr(self, "_logLineLimit", 4000) or 4000)
        if limit <= 0:
            return
        block_count = 0
        try:
            block_count = int(log_widget.document().blockCount())
        except Exception:
            pass
        if block_count and block_count <= limit + 200:
            return
        try:
            lines = str(log_widget.toPlainText()).splitlines()
        except Exception:
            return
        if len(lines) <= limit + 200:
            return
        log_widget.setPlainText("\n".join(lines[-limit:]))

    def _onClearLogClicked(self) -> None:
        if hasattr(self.ui, "logPlainTextEdit"):
            self.ui.logPlainTextEdit.clear()

    def _selected_workflows(self) -> list[str]:
        node = self._parameterNode
        if not node:
            return []
        return selected_workflows(self._product_target_flags())

    def _selected_orchestrator_targets(self) -> tuple[str, ...]:
        node = self._parameterNode
        if not node:
            return ()
        return selected_orchestrator_targets(self._product_target_flags())

    def _selected_closure(self):
        """Ticked targets plus every prerequisite (C1); ``None`` without a parameter node."""
        node = self._parameterNode
        if not node:
            return None
        from shared.ui_bundle_source import node_bundle_sources
        freewater, noddi = self._microstructure_stage_flags()
        return selected_closure(
            self._product_target_flags(),
            tractography_backend=self._tractography_backend_text(),
            bundle_backend=self._bundle_backend_text(),
            microstructure_dti=self._microstructure_dti_enabled() if hasattr(self, "_microstructure_dti_enabled") else True,
            microstructure_freewater=freewater,
            microstructure_noddi=noddi,
            microstructure_dki=self._microstructure_dki_enabled(),
            microstructure_ifw=self._microstructure_ifw_enabled(),
            provided_tractography=self._provided_tractography(),
            bundle_sources=node_bundle_sources(node),
        )

    def _data_filtered_run(self, batch_mode: bool, *, fresh: bool = True):
        """B3: the run request without the algorithms this data cannot run, or ``None`` when nothing is skipped.

        Returns ``(DataFilteredRun, blocks)``. The parameter node is never written: the stored selection stays, and
        the algorithm runs again when the data fits. Batch mode is not filtered for data (subjects can differ).
        ``fresh=False`` (the "Also runs automatically" note) reuses the per-event cache of the family summary.
        b2-os, decision 6 and fix F1: a Surface postprocess that this OS cannot run (remedy 'none') is skipped, with
        every ticked target whose closure requires it (SAF), also in batch mode (the OS is the same for every subject).
        """
        if not self._parameterNode:
            return None
        flags = self._product_target_flags()
        filtered, blocks = None, {}
        if not batch_mode:
            from shared.algorithm_availability import current_data_blocks

            blocks = current_data_blocks(self, fresh=fresh)  # F3: the click keeps fresh=True, never the per-event cache
            filtered = filter_run_for_data(flags, self._microstructure_stages_text(), set(blocks))
        os_skips = self._os_filtered_run(filtered)
        if os_skips is None:
            return None if filtered is None else (filtered, blocks)
        return os_skips[0], dict(blocks, **os_skips[1])

    def _os_filtered_run(self, filtered=None):
        """b2-os F1: ``(DataFilteredRun, blocks)`` without the OS-blocked Surface postprocess and what needs it, or None.

        ``filtered`` is the request after the data skip (``None``: the stored selection). Only the request changes.
        """
        from dataclasses import replace
        from shared.ui_run_controller import DataFilteredRun, filter_run_for_os_blocked_surface

        if filtered is None:
            flags = self._product_target_flags()
            freewater, noddi = self._microstructure_stage_flags()
            filtered = DataFilteredRun(
                flags=flags,
                stages=selected_microstructure_stages(self._microstructure_stages_text()) if flags.microstructure else (),
                skipped=(),
                dti=self._microstructure_dti_enabled() if hasattr(self, "_microstructure_dti_enabled") else True,
                freewater=freewater, noddi=noddi,
                dki=self._microstructure_dki_enabled(), ifw=self._microstructure_ifw_enabled(),
            )
        base = filtered

        def closure_of(flags, tracking):
            return self._data_filtered_closure(replace(base, flags=flags, tractography_backend=tracking))

        result = filter_run_for_os_blocked_surface(base, self._tractography_backend_text(), closure_of)
        if result is None:
            return None  # the request does not need Surface postprocess: no OS check is needed
        state = self._surface_postprocess_os_state()
        if not state:
            return None
        run, skipped = result
        return run, {name: _SurfaceOsBlock(state, name) for name in skipped}

    def _surface_postprocess_os_state(self):
        """b2-os: the runtime state when this OS cannot run Surface postprocess and nothing can fix it, else None."""
        try:
            from shared.surface_runtime import surface_postprocess_os_skip

            return surface_postprocess_os_skip(self._environment_dependency_path_kwargs()) or None
        except Exception:
            return None

    def _os_filtered_closure(self):
        """b2-os F6: the closure of the stored selection after the OS skip (the on-demand check uses it)."""
        try:
            skips = self._os_filtered_run()
        except Exception:
            skips = None
        return self._data_filtered_closure(skips[0]) if skips is not None else self._selected_closure()

    def _data_filtered_closure(self, filtered):
        """The prerequisite closure of the request after ``_data_filtered_run`` (same inputs as ``_selected_closure``)."""
        from shared.ui_bundle_source import node_bundle_sources
        return selected_closure(
            filtered.flags,
            # b2-os F1: the OS skip can remove SAF from the tracking algorithms of the request.
            tractography_backend=getattr(filtered, "tractography_backend", "") or self._tractography_backend_text(),
            bundle_backend=self._bundle_backend_text(),
            microstructure_dti=filtered.dti,
            microstructure_freewater=filtered.freewater,
            microstructure_noddi=filtered.noddi,
            microstructure_dki=filtered.dki,
            microstructure_ifw=filtered.ifw,
            provided_tractography=self._provided_tractography(),
            bundle_sources=node_bundle_sources(self._parameterNode),
        )

    def _filtered_run_request(self):
        """R15: the ``DataFilteredRun`` that the Run click sends (per-event cache), or ``None`` when nothing is skipped.

        Also ``None`` when the data check fails, so the callers fall back to the stored selection.
        """
        if not self._parameterNode:
            return None
        try:
            skips = self._data_filtered_run(bool(getattr(self._parameterNode, "batchMode", False)), fresh=False)
        except Exception:
            return None
        return skips[0] if skips is not None else None

    def _run_closure(self):
        """R15/R21: the prerequisite closure of the request that Run sends (data and OS filtered), else the stored one."""
        run_request = self._filtered_run_request()
        return self._data_filtered_closure(run_request) if run_request is not None else self._selected_closure()

    def _log_data_skips(self, filtered, blocks) -> None:
        from shared.algorithm_selection import LABELS

        lang = getattr(self, "_onboardingLanguage", "en") or "en"
        for algorithm in filtered.skipped:
            block = blocks[algorithm]
            if isinstance(block, _SurfaceOsBlock):  # b2-os F1/F8: the OS skip line follows the UI language
                self.appendLog(block.log_line(lang))
            else:
                self.appendLog(f"Skipped {LABELS.get(algorithm, algorithm)}: {block.text('en')}")

    def _os_skip_status_text(self, blocks) -> str:
        """b2-os F1: why nothing is left to run when the OS skip removed the whole request, else ""."""
        os_blocks = [block for block in (blocks or {}).values() if isinstance(block, _SurfaceOsBlock)]
        if not os_blocks:
            return ""
        lang = getattr(self, "_onboardingLanguage", "en") or "en"
        return os_blocks[0].nothing_to_run(lang, [block.label(lang) for block in os_blocks])

    def _provided_tractography(self) -> tuple[str, ...]:
        """K2: targets whose tractogram file the user supplied (same set the CLI builds).

        The GUI has one input-tractogram parameter, ``wmaInputTractography``; there is none for
        TractCloud or SAF.
        """
        node = self._parameterNode
        if node and str(getattr(node, "wmaInputTractography", "") or "").strip():
            return ("wma",)
        return ()

    def _selected_product_targets(self) -> tuple[str, ...]:
        closure = self._selected_closure()
        return closure.targets if closure is not None else ()

    def _closure_tractography_backend_text(self) -> str:
        """Tractography algorithms after the closure (WMA adds UKF); the node text if no tracking runs."""
        closure = self._selected_closure()
        if closure is None or "tractography" not in closure.targets:
            return self._tractography_backend_text()
        from shared.algorithm_selection import choice_value
        return choice_value(closure.algorithms_text)

    def _closure_notice_text(self, *, data_filtered: bool = False) -> str:
        """C4 one-line notice naming the targets that run automatically.

        ``data_filtered=True`` (FC3) words it for the request that the Run click sends: the closure of
        ``_data_filtered_run`` / ``_data_filtered_closure`` when the data blocks a stored algorithm. If the data check
        fails, the notice falls back to the stored selection.
        """
        closure = self._selected_closure()
        if closure is None:
            return ""
        if data_filtered:
            try:
                skips = self._data_filtered_run(bool(getattr(self._parameterNode, "batchMode", False)), fresh=False)
                if skips is not None:
                    closure = self._data_filtered_closure(skips[0])
            except Exception:
                pass
        from shared.target_closure import closure_notice
        return closure_notice(closure, language=getattr(self, "_onboardingLanguage", "en"))

    def _requested_product_targets(self) -> tuple[str, ...]:
        closure = self._selected_closure()
        return closure.requested if closure is not None else ()

    def _product_target_flags(self) -> ProductTargetFlags:
        node = self._parameterNode
        if not node:
            return ProductTargetFlags()
        return ProductTargetFlags(
            preprocessing=bool(node.targetPreprocessing),
            surface=bool(node.targetSurface),
            surface_postprocess=bool(node.targetSurfacePostprocess),
            parcellation=bool(node.targetParcellation),
            segmentation=bool(node.targetSegmentation),
            microstructure=bool(node.targetMicrostructure),
            tractography=bool(node.targetTractography),
            bundles=bool(node.targetBundles),
            connectome=bool(node.targetConnectome),
        )

    def _tractography_backend_text(self) -> str:
        node = self._parameterNode
        return ((node.orchestrationTractographyBackend if node else "") or "ukf").strip() or "ukf"

    def _bundle_sources(self) -> dict:
        """Batch 2 item 5: the explicit tractography source per bundle algorithm (``{}`` = every source ``auto``)."""
        from shared.ui_bundle_source import node_bundle_sources
        return node_bundle_sources(self._parameterNode)

    def _bundle_backend_text(self) -> str:
        node = self._parameterNode
        return ((getattr(node, "orchestrationBundleBackend", "") if node else "") or "tractcloud").strip() or "tractcloud"

    def _microstructure_stages_text(self) -> str:
        node = self._parameterNode
        if not node:
            return "dti"
        text = (getattr(node, "orchestrationMicrostructureStages", "") or "").strip().lower()
        if text:
            return ",".join(selected_microstructure_stages(text))
        stages = ["dti"]
        if bool(getattr(node, "orchestrationRunFreeWater", False)):
            stages.append("freewater")
        if bool(getattr(node, "orchestrationRunNoddi", False)):
            stages.append("noddi")
        if bool(getattr(node, "orchestrationRunDki", False)):
            stages.append("dki")
        if bool(getattr(node, "orchestrationRunIfw", False)):
            stages.append("ifw")
        return ",".join(stages)

    def _microstructure_dti_enabled(self) -> bool:
        node = self._parameterNode
        if not node:
            return True
        text = (getattr(node, "orchestrationMicrostructureStages", "") or "").strip().lower()
        return microstructure_dti_enabled(text if text else "dti")

    def _microstructure_stage_flags(self) -> tuple[bool, bool]:
        node = self._parameterNode
        return microstructure_stage_flags(
            self._microstructure_stages_text(),
            legacy_freewater=bool(getattr(node, "orchestrationRunFreeWater", False)) if node else False,
            legacy_noddi=bool(getattr(node, "orchestrationRunNoddi", False)) if node else False,
        )

    def _selected_environment_targets(self) -> tuple[str, ...]:
        node = self._parameterNode
        if not node:
            return ()
        return selected_environment_targets(self._selected_product_targets())

    def _microstructure_dki_enabled(self) -> bool:
        return microstructure_optional_stage_flags(self._microstructure_stages_text())[2]

    def _microstructure_ifw_enabled(self) -> bool:
        node = self._parameterNode
        return microstructure_ifw_enabled(
            self._microstructure_stages_text(),
            legacy_ifw=bool(getattr(node, "orchestrationRunIfw", False)) if node else False,
        )

    def _ifw_echo_time_ms(self) -> Optional[float]:
        """Echo time (ms) typed by the user; None when iFW is off or the field is empty. Raises ValueError if invalid."""
        node = self._parameterNode
        if not node or not self._microstructure_ifw_enabled():
            return None
        return parse_ifw_echo_time_ms(getattr(node, "orchestrationIfwEchoTimeMs", ""))

    def _apply_shared_inputs_to_workflow_fields(self) -> None:
        """Populate empty product-specific fields from the shared subject setup."""
        node = self._parameterNode
        if not node:
            return
        subject_id = self._effective_subject_id()
        subject_root = (node.inputDirectory or "").strip()
        with slicer.util.NodeModify(node):
            if subject_id:
                if not (node.ddparcelSubjectId or "").strip():
                    node.ddparcelSubjectId = subject_id
                if not (node.microstructureSubjectId or "").strip():
                    node.microstructureSubjectId = subject_id
            if subject_root:
                if not (node.ddparcelInputRoot or "").strip():
                    node.ddparcelInputRoot = subject_root
                if not (node.microstructureInputRoot or "").strip():
                    node.microstructureInputRoot = subject_root
                if not (node.ddsegDwiPath or "").strip():
                    node.ddsegDwiPath = subject_root

    def _slicer_launcher_program(self) -> str:
        launcher_path = getattr(slicer.app, "launcherExecutableFilePath", "")
        launcher_path = launcher_path() if callable(launcher_path) else launcher_path
        launcher_path = str(launcher_path or "").strip()
        if launcher_path and Path(launcher_path).name != "SlicerApp-real":
            return launcher_path
        app_path = getattr(slicer.app, "applicationFilePath", "")
        app_path = app_path() if callable(app_path) else app_path
        app_path = str(app_path or "").strip()
        if app_path:
            app_candidate = Path(app_path)
            if app_candidate.name == "SlicerApp-real":
                for candidate in (
                    app_candidate.parent.parent / "Slicer",
                    app_candidate.parent / "Slicer",
                ):
                    if candidate.is_file():
                        return candidate.as_posix()
            return app_path
        slicer_home = str(getattr(slicer.app, "slicerHome", "") or "").strip()
        if slicer_home:
            for candidate in (Path(slicer_home) / "Slicer", Path(slicer_home).parent / "Slicer"):
                if candidate.is_file():
                    return candidate.as_posix()
        return "Slicer"

    def _build_background_cli_args(self, common_run_kwargs: dict[str, Any], external_paths: dict[str, Optional[Path]]) -> list[str]:
        node = self._parameterNode
        repo_root = Path(__file__).resolve().parent.parent
        return build_background_cli_args(
            common_run_kwargs,
            external_paths,
            repo_root=repo_root,
        )

    def _build_batch_background_cli_args(
        self,
        common_run_kwargs: dict[str, Any],
        external_paths: dict[str, Optional[Path]],
        *,
        batch_root: Path,
        batch_size: int,
        arrange_inputs: str,
        progress_file: Optional[Path] = None,
    ) -> list[str]:
        node = self._parameterNode
        repo_root = Path(__file__).resolve().parent.parent
        return build_batch_background_cli_args(
            common_run_kwargs,
            external_paths,
            repo_root=repo_root,
            batch_root=batch_root,
            batch_size=batch_size,
            arrange_inputs=arrange_inputs,
            progress_file=progress_file,
        )

    def _reset_result_scene_actions(self) -> None:
        # The Results tree is kept: earlier results stay visible while a new run starts (D7.2).
        self._latestResultManifestPath = None
        for button in getattr(self, "_resultSceneButtons", []):
            button.enabled = False
        review = getattr(self, "_reviewStateLabel", None)
        if review:
            review.text = "Recorded QC: not available yet\nVisual review: pending"

    def _startBackgroundPipeline(
        self,
        common_run_kwargs: dict[str, Any],
        external_paths: dict[str, Optional[Path]],
        selected_workflows: list[str],
        *,
        launch_args: Optional[list[str]] = None,
        run_context: Optional[dict] = None,
    ) -> None:
        if getattr(self, "_backgroundProcess", None) is not None:
            process = self._backgroundProcess
            if qprocess_is_running(process):
                slicer.util.infoDisplay("A SlicerDSpace job is already running.", parent=self.parent)
                return

        program = self._slicer_launcher_program()
        args = launch_args if launch_args is not None else self._build_background_cli_args(common_run_kwargs, external_paths)
        from shared.macos_python_runtime import macos_arm64_worker_environment, resolve_macos_arm64_worker_launch

        orig_launcher = program
        explicit_user_python = bool(
            (external_paths or {}).get("python_executable")
            or str((external_paths or {}).get("python_environment") or "").strip()
        )
        used_macos_arm64 = False
        if not explicit_user_python:
            program, args, used_macos_arm64 = resolve_macos_arm64_worker_launch(
                program,
                args,
                module_root=Path(__file__).resolve().parents[1],
            )
        process = qt.QProcess(self.parent)
        process.setWorkingDirectory(Path(__file__).resolve().parent.parent.as_posix())
        process.setProcessChannelMode(qt.QProcess.MergedChannels)
        if used_macos_arm64:
            process_environment = qt.QProcessEnvironment()
            arm64_env = macos_arm64_worker_environment(
                background_process_env_overrides(),
                python_executable=program,
                slicer_home=str(getattr(slicer.app, "slicerHome", "") or "").strip() or None,
                slicer_executable=orig_launcher if Path(orig_launcher).is_file() else None,
            )
            for key, value in arm64_env.items():
                process_environment.insert(key, value)
        else:
            process_environment = qt.QProcessEnvironment.systemEnvironment()
            for key, value in background_process_env_overrides().items():
                process_environment.insert(key, value)
        process.setProcessEnvironment(process_environment)
        process.connect("readyReadStandardOutput()", self._onBackgroundProcessReadyRead)
        process.connect("finished(int,QProcess::ExitStatus)", self._onBackgroundProcessFinished)
        process.connect("errorOccurred(QProcess::ProcessError)", self._onBackgroundProcessError)

        # Run the CLI in its own process group so Cancel can kill the whole
        # descendant tree (MRtrix, FreeSurfer, dcm2niix, ...), not just the
        # launcher process. See shared/process_group.py.
        program, args, grouped = grouped_launch_command(program, args)
        self._reset_result_scene_actions()
        self._backgroundProcess = process
        self._backgroundProcessGrouped = grouped
        self._backgroundProcessGroupId = None
        self._backgroundOutputBuffer = ""
        self._backgroundManifestPath = None
        self._backgroundManifestCandidate = None
        self._backgroundExpectedManifestPath = None
        self._backgroundStartedWall = time.time() if "time" in globals() else datetime.now(timezone.utc).timestamp()
        self._backgroundCancelRequested = False
        # An experiment campaign (launch_args) prints a line only when a job starts or ends, so a quiet worker is normal.
        self._begin_worker_tracking(silence_check=launch_args is None)
        self._backgroundRunContext = build_background_run_context(common_run_kwargs, selected_workflows)
        self._backgroundRunContext.update(run_context or {})
        self.appendLog("[Background] Starting: " + program + " " + " ".join(args))
        self._setPipelineActive(True)
        self._set_run_progress_message("Background execution submitted.")
        manifest_path = getattr(self, "_pendingRunManifestPath", None)
        self._pendingRunManifestPath = None
        self._backgroundExpectedManifestPath = Path(manifest_path) if manifest_path else None
        start_progress_polling(self, manifest_path)
        set_run_state(self, "running")
        zh = getattr(self, "_onboardingLanguage", "en").startswith("zh")
        set_live_stage_text(self, "正在启动后台计算…" if zh else "Starting background pipeline…")
        process.start(program, args)
        if not process.waitForStarted(5000):
            self._end_worker_tracking()
            stop_progress_polling(self)
            self._setPipelineActive(False)
            set_run_state(self, "failed")
            self._setStatus("error", "Failed to start background job")
            self.appendLog("[Background] Failed to start process.")
        else:
            self._backgroundProcessGroupId = self._capture_background_process_group_id(process, grouped)

    def _startBackgroundBatchPipeline(
        self,
        common_run_kwargs: dict[str, Any],
        external_paths: dict[str, Optional[Path]],
        selected_workflows: list[str],
        *,
        batch_root: Path,
        batch_size: int,
        arrange_inputs: str,
    ) -> None:
        if getattr(self, "_backgroundProcess", None) is not None:
            process = self._backgroundProcess
            if qprocess_is_running(process):
                slicer.util.infoDisplay("A SlicerDSpace job is already running.", parent=self.parent)
                return

        program = self._slicer_launcher_program()
        # H3: the batch script writes its per-subject progress here; the GUI polls it. The file stays out of
        # the output tree because run history lists every .json in a 00_batch_metadata folder.
        progress_file = (
            Path(tempfile.gettempdir()) / "SlicerDSpace"
            / f"batch_progress_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{os.getpid()}.json"
        )
        args = self._build_batch_background_cli_args(
            common_run_kwargs,
            external_paths,
            batch_root=batch_root,
            batch_size=batch_size,
            arrange_inputs=arrange_inputs,
            progress_file=progress_file,
        )
        from shared.macos_python_runtime import macos_arm64_worker_environment, resolve_macos_arm64_worker_launch

        orig_launcher = program
        explicit_user_python = bool(
            (external_paths or {}).get("python_executable")
            or str((external_paths or {}).get("python_environment") or "").strip()
        )
        used_macos_arm64 = False
        if not explicit_user_python:
            program, args, used_macos_arm64 = resolve_macos_arm64_worker_launch(
                program,
                args,
                module_root=Path(__file__).resolve().parents[1],
            )
        process = qt.QProcess(self.parent)
        process.setWorkingDirectory(Path(__file__).resolve().parent.parent.as_posix())
        process.setProcessChannelMode(qt.QProcess.MergedChannels)
        if used_macos_arm64:
            process_environment = qt.QProcessEnvironment()
            arm64_env = macos_arm64_worker_environment(
                background_process_env_overrides(),
                python_executable=program,
                slicer_home=str(getattr(slicer.app, "slicerHome", "") or "").strip() or None,
                slicer_executable=orig_launcher if Path(orig_launcher).is_file() else None,
            )
            for key, value in arm64_env.items():
                process_environment.insert(key, value)
        else:
            process_environment = qt.QProcessEnvironment.systemEnvironment()
            for key, value in background_process_env_overrides().items():
                process_environment.insert(key, value)
        process.setProcessEnvironment(process_environment)
        process.connect("readyReadStandardOutput()", self._onBackgroundProcessReadyRead)
        process.connect("finished(int,QProcess::ExitStatus)", self._onBackgroundProcessFinished)
        process.connect("errorOccurred(QProcess::ProcessError)", self._onBackgroundProcessError)

        # Run the CLI in its own process group so Cancel can kill the whole
        # descendant tree, not just the launcher process.
        program, args, grouped = grouped_launch_command(program, args)
        self._reset_result_scene_actions()
        self._backgroundProcess = process
        self._backgroundProcessGrouped = grouped
        self._backgroundProcessGroupId = None
        self._backgroundOutputBuffer = ""
        self._backgroundManifestPath = None
        self._backgroundManifestCandidate = None
        self._backgroundExpectedManifestPath = None
        self._backgroundStartedWall = datetime.now(timezone.utc).timestamp()
        self._backgroundCancelRequested = False
        self._begin_worker_tracking()
        self._backgroundBatchProgressPath = progress_file
        self._backgroundRunContext = build_background_run_context(
            common_run_kwargs,
            selected_workflows,
            batch_root=batch_root,
            batch_size=batch_size,
        )
        self.appendLog("[Background] Starting batch: " + program + " " + " ".join(args))
        self._setPipelineActive(True)
        self._set_run_progress_message(f"Batch execution submitted for {batch_root}.")
        # Batch runs write their manifest only at the end; the progress file shows done/total per subject (H3).
        start_progress_polling(self, progress_file, batch_progress=True)
        set_run_state(self, "running")
        zh = getattr(self, "_onboardingLanguage", "en").startswith("zh")
        set_live_stage_text(self, "正在启动批量后台计算…" if zh else "Starting background batch pipeline…")
        process.start(program, args)
        if not process.waitForStarted(5000):
            self._end_worker_tracking()
            stop_progress_polling(self)
            self._setPipelineActive(False)
            set_run_state(self, "failed")
            self._setStatus("error", "Failed to start batch job")
            self.appendLog("[Background] Failed to start batch process.")
        else:
            self._backgroundProcessGroupId = self._capture_background_process_group_id(process, grouped)

    def _onBackgroundProcessReadyRead(self) -> None:
        process = getattr(self, "_backgroundProcess", None)
        if process is None:
            return
        raw = process.readAllStandardOutput()
        # X1: decode chunk by chunk with one incremental UTF-8 decoder, so a character split across two reads survives.
        decoder = getattr(self, "_backgroundOutputDecoder", None)
        data = decoder.decode(raw) if decoder is not None else self._qbytearray_to_text(raw)
        self._backgroundOutputBuffer += data
        while "\n" in self._backgroundOutputBuffer:
            line, self._backgroundOutputBuffer = self._backgroundOutputBuffer.split("\n", 1)
            self._handleBackgroundOutputLine(line.rstrip())

    def _qbytearray_to_text(self, value) -> str:
        return qbytearray_to_text(value)

    # ---- H2: worker liveness. Heartbeats go to the stage label, a stall is a visible warning, nothing is killed.
    def _begin_worker_tracking(self, silence_check: bool = True) -> None:
        self._workerLiveness = WorkerLiveness(monotonic())
        self._workerRecentLines = deque(maxlen=20)
        self._workerAbnormalExit = False
        self._workerWarningActive = False
        self._workerSilenceLogged = False
        self._backgroundOutputDecoder = Utf8StreamDecoder()
        timer = getattr(self, "_workerLivenessTimer", None)
        if not silence_check:
            if timer is not None:
                timer.stop()
            return
        try:
            if timer is None and hasattr(qt, "QTimer"):
                timer = qt.QTimer()
                timer.connect("timeout()", self._check_worker_silence)
                self._workerLivenessTimer = timer
            if timer is not None:
                timer.setInterval(max(1000, min(15000, int(self._workerLiveness.interval_seconds * 250))))
                timer.start()
        except Exception as exc:
            self.appendLog(f"[Background] Silence check unavailable: {exc}")

    def _end_worker_tracking(self) -> None:
        timer = getattr(self, "_workerLivenessTimer", None)
        if timer is not None:
            try:
                timer.stop()
            except Exception:
                pass
        self._workerWarningActive = False
        self._workerSilenceLogged = False

    def _check_worker_silence(self) -> None:
        """Warn when no line at all (not even a heartbeat) came for three heartbeat intervals while the worker lives."""
        liveness = getattr(self, "_workerLiveness", None)
        process = getattr(self, "_backgroundProcess", None)
        if liveness is None or process is None or getattr(self, "_backgroundCancelRequested", False):
            return
        if not qprocess_is_running(process):
            return
        silent = liveness.silence(monotonic())
        if silent is None:
            return
        message = worker_silence_message(silent)
        liveness.silent = True
        self._workerWarningActive = True
        self._setStatus("warning", message)
        if not getattr(self, "_workerSilenceLogged", False):
            self._workerSilenceLogged = True
            self.appendLog("[Background] " + message)

    def _clear_worker_warning(self) -> None:
        if not getattr(self, "_workerWarningActive", False):
            return
        self._workerWarningActive = False
        self._workerSilenceLogged = False
        if getattr(self, "_pipelineActive", False):
            self._setStatus("running", "Running pipeline...")
            self.appendLog("[Background] Output resumed; the step is making progress again.")

    def _show_worker_heartbeat(self, event: dict) -> None:
        if event.get("resumed"):
            self._clear_worker_warning()
        liveness = getattr(self, "_workerLiveness", None)
        age = liveness.last_output_age(monotonic()) if liveness is not None else None
        text = format_heartbeat_status(
            event["fields"],
            subject=event.get("subject"),
            cpu_active=event.get("cpu_active"),
            last_output_age=age,
            zh=str(getattr(self, "_onboardingLanguage", "en")).startswith("zh"),
        )
        set_live_stage_text(self, "", text)

    def _show_worker_stall(self, event: dict, line: str) -> None:
        from shared.ui_run_controller import split_relayed_subject

        subject, bare = split_relayed_subject(line)
        message = bare.replace("[Stall warning] ", "", 1)
        if subject:
            message = f"{subject}: {message}"
        self.appendLog(line.strip())
        self._workerWarningActive = True
        self._setStatus("warning", message)

    def _handleBackgroundOutputLine(self, line: str) -> None:
        if not line:
            return
        liveness = getattr(self, "_workerLiveness", None)
        if liveness is not None:
            event = liveness.observe(line, monotonic())
            if event["kind"] == "heartbeat":
                self._show_worker_heartbeat(event)
                return
            if event["kind"] == "stall":
                self._show_worker_stall(event, line)
                return
            if event.get("resumed"):
                self._clear_worker_warning()
        if line.startswith("error: [") and WORKER_ABNORMAL_EXIT_MARKER in line:
            self._workerAbnormalExit = True
        recent = getattr(self, "_workerRecentLines", None)
        if recent is not None:
            recent.append(line)
        self.appendLog(line)
        parsed_stage = parse_live_stage_from_log_line(
            line,
            getattr(self, "_onboardingLanguage", "en"),
        )
        if parsed_stage is not None:
            stage_label, detail = parsed_stage
            set_live_stage_text(self, stage_label, detail)
        if line.startswith("[Orchestrator] Running "):
            keys = self._task_keys_for_running_line(line)
            self._update_run_status_table_item(keys, "running", line.replace("[Orchestrator] ", "", 1))
        path_text = parse_manifest_line(line)
        if path_text:
            path = Path(path_text)
            self._backgroundManifestCandidate = path
            if path.is_file():
                self._backgroundManifestPath = path

    def _extract_background_manifest_path(self, *, allow_expected_fallback: bool = False) -> Optional[Path]:
        explicit = getattr(self, "_backgroundManifestPath", None)
        if explicit is not None and Path(explicit).is_file():
            return Path(explicit)
        candidate = getattr(self, "_backgroundManifestCandidate", None)
        if candidate is not None and Path(candidate).is_file():
            return Path(candidate)
        recent_text = "\n".join(str(item) for item in (getattr(self, "_workerRecentLines", ()) or ()))
        combined = "\n".join(part for part in (recent_text, getattr(self, "_backgroundOutputBuffer", "") or "") if part)
        found = extract_background_manifest_path(combined, explicit_path=None)
        if found is not None and found.is_file():
            return found
        if allow_expected_fallback:
            expected = getattr(self, "_backgroundExpectedManifestPath", None)
            if expected is not None:
                expected_path = Path(expected)
                if expected_path.is_file() and self._manifest_is_final(expected_path):
                    started = getattr(self, "_backgroundStartedWall", None)
                    try:
                        mtime = expected_path.stat().st_mtime
                    except OSError:
                        mtime = None
                    if started is None or mtime is None or mtime >= float(started) - 2.0:
                        return expected_path
        return None

    @staticmethod
    def _manifest_is_final(manifest_path: Optional[Path]) -> bool:
        """A checkpoint manifest says "running" while the worker lives; only a final one may override a kill (H4)."""
        try:
            status = str(json.loads(Path(manifest_path).read_text(encoding="utf-8")).get("status") or "")
        except Exception:
            return False
        return status not in ("", "running", "pending")

    def _write_cancelled_manifest_safe(self) -> Optional[Path]:
        """H1: a full or unmounted disk must not leave the UI stuck on Running after Cancel."""
        try:
            return self._write_cancelled_manifest()
        except OSError as exc:
            self.appendLog(f"[Background] Could not write the cancellation manifest: {exc}")
            return None

    def _show_background_failure(self, headline: str, tail_text: str) -> None:
        """H4: log the last output lines and show them with the failure message."""
        if tail_text:
            self.appendLog("[Background] Last output lines:\n" + tail_text)
        try:
            self._show_actionable_error(
                title="SlicerDSpace run failed",
                what=headline,
                why="The background worker ended before it could write a result.",
                next_step="Read the last output lines below, fix the cause, then run again.",
                auto_fix="Not available.",
                details=tail_text or "No output was received from the worker.",
            )
        except Exception as exc:
            self.appendLog(f"[Background] Could not show the failure dialog: {exc}")

    def _onBackgroundProcessFinished(self, exit_code: int, exit_status=None) -> None:
        # H1: whatever fails below, the run must end here: Run enabled, Cancel inert, no process handle kept.
        # P-e: the failure dialog is modal; show it only after the handle is released, not inside this callback.
        failure_notice = None
        try:
            # Drain any unread trailing stdout before flushing the incremental UTF-8 decoder:
            # on Windows, QProcess::finished can arrive before the final readyReadStandardOutput
            # signal delivers the manifest path printed right before worker exit.
            try:
                self._onBackgroundProcessReadyRead()
            except Exception:
                pass
            decoder = getattr(self, "_backgroundOutputDecoder", None)
            if decoder is not None:
                self._backgroundOutputBuffer = getattr(self, "_backgroundOutputBuffer", "") + decoder.flush()
            if getattr(self, "_backgroundOutputBuffer", ""):
                tail = self._backgroundOutputBuffer
                self._backgroundOutputBuffer = ""
                for line in tail.splitlines():
                    self._handleBackgroundOutputLine(line.rstrip())
            cancelled = bool(getattr(self, "_backgroundCancelRequested", False))
            self._poll_run_progress()
            stop_progress_polling(self)
            stop_run_animation(self)
            manifest_path = self._extract_background_manifest_path(allow_expected_fallback=(not cancelled))
            manifest_available = bool(manifest_path and manifest_path.is_file())
            abnormal_exit = bool(getattr(self, "_workerAbnormalExit", False))
            outcome = classify_background_run_outcome(
                exit_code=exit_code,
                cancelled=cancelled,
                manifest_available=manifest_available,
                exit_status=exit_status,
                manifest_final=self._manifest_is_final(manifest_path) if manifest_available else True,
                abnormal_exit_seen=abnormal_exit,
            )
            last_output = format_last_output(getattr(self, "_workerRecentLines", ()))
            if outcome == "cancelled":
                cancel_manifest = self._write_cancelled_manifest_safe()
                self._mark_unfinished_rows("cancelled", "User cancelled the background job.")
                if cancel_manifest is not None:
                    self.appendLog(f"[Background] Cancelled. Manifest: {cancel_manifest}")
                    self._set_run_progress_message(f"Pipeline cancelled. Manifest: {cancel_manifest}")
                else:
                    self._set_run_progress_message("Pipeline cancelled. The cancellation manifest could not be written.")
                self._setStatus("warning", "Pipeline cancelled")
                self._set_latest_report_path(None)
                self._set_latest_output_tree_path(None)
                self._set_run_summary_message("Status: cancelled | User cancelled the background job.", "cancelled")
                set_run_state(self, "cancelled")
                # Keep the live rows (completed stages + cancelled ones) visible.
                self._refresh_run_history(select_path=cancel_manifest)
                self._tableShowsLiveRun = False
            elif outcome == "manifest":
                # A manifest was written even though the process may have exited
                # non-zero (e.g. exit code 2 for "some tasks failed"): it is
                # authoritative, so load per-task status from it rather than
                # treating a non-zero exit as a blanket process failure.
                self._load_background_manifest_result(manifest_path)
            elif outcome == "worker_killed":
                message = worker_killed_message(
                    worker_kill_info(exit_code, exit_status, abnormal_exit_seen=abnormal_exit) or {},
                    exit_code=exit_code,
                )
                self._mark_unfinished_rows("failed", message)
                self._setStatus("error", "Pipeline failed: the worker was killed")
                set_run_state(self, "failed")
                self._refresh_run_history()  # FD4: rescan; the failure texts below stay on top
                self._set_latest_report_path(None)
                self._set_latest_output_tree_path(None)
                self._set_run_progress_message("Pipeline failed: the worker was killed.")
                self._set_run_summary_message("Status: failed | " + message, "failed")
                failure_notice = (message, last_output)
            elif outcome == "process_failed":
                self._mark_unfinished_rows("failed", f"Background process exited with code {exit_code}")
                self._setStatus("error", f"Pipeline failed: exit code {exit_code}")
                set_run_state(self, "failed")
                self._refresh_run_history()  # FD4: rescan; the failure texts below stay on top
                self._set_latest_report_path(None)
                self._set_latest_output_tree_path(None)
                self._set_run_progress_message(f"Pipeline failed: exit code {exit_code}")
                self._set_run_summary_message(f"Status: failed | Background process exited with code {exit_code}.", "failed")
                failure_notice = (f"The worker exited with code {exit_code}.", last_output)
            else:
                self._mark_unfinished_rows("failed", "Background process finished without a manifest path.")
                self._setStatus("error", "Pipeline failed: no manifest")
                set_run_state(self, "failed")
                self._refresh_run_history()  # FD4: rescan; the failure texts below stay on top
                self._set_latest_report_path(None)
                self._set_latest_output_tree_path(None)
                self._set_run_progress_message("Pipeline failed: no manifest path was reported.")
                self._set_run_summary_message("Status: failed | Background process finished without a manifest path.", "failed")
                failure_notice = ("The worker finished without reporting a manifest path.", last_output)
        except Exception as exc:
            self._report_run_finish_error(exc)
        finally:
            self._end_worker_tracking()
            stop_progress_polling(self)
            stop_run_animation(self)
            self._runProgressIsBatch = False
            self._discard_batch_progress_file()
            self._backgroundProcess = None
            self._backgroundCancelRequested = False
            # Loading volumes/fibers can process Qt events. Keep Run disabled until
            # the old callback has released its handle, so it cannot erase a new job.
            self._setPipelineActive(False, preserve_status=True)
            if failure_notice is not None:
                try:
                    qt.QTimer.singleShot(0, lambda: self._show_background_failure(*failure_notice))
                except Exception as exc:
                    self.appendLog(f"[Background] Could not schedule the failure dialog: {exc}")

    def _report_run_finish_error(self, exc: Exception) -> None:
        """H1: an error while finishing a run is shown, and the run state becomes failed unless it is already final."""
        try:
            self.appendLog(f"[Background] Error while finishing the run: {exc!r}")
            self._setStatus("error", f"Pipeline finished with an error: {exc}")
            if getattr(self, "_runState", None) not in ("cancelled", "completed", "completed_with_blocks", "failed"):
                set_run_state(self, "failed")
                self._refresh_run_history()  # FD4: a run end rescans the Results
        except Exception:
            pass

    def _discard_batch_progress_file(self) -> None:
        path = getattr(self, "_backgroundBatchProgressPath", None)
        self._backgroundBatchProgressPath = None
        if path:
            try:
                Path(path).unlink()
            except OSError:
                pass

    def _load_background_manifest_result(self, manifest_path: Path) -> None:
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception as exc:
            self._mark_unfinished_rows("failed", f"Unable to read manifest: {exc}")
            self._setStatus("error", "Pipeline failed: invalid manifest")
            set_run_state(self, "failed")  # R22: the state must not stay "running"
            return
        if manifest.get("kind") == "slicerdsurfer_batch_run":
            self._load_background_batch_manifest_result(manifest_path, manifest)
            self._tableShowsLiveRun = False
            set_run_state(self, "failed" if rows_from_batch_manifest(manifest_path, manifest)[1]["failed"] else "completed")
            self._refresh_run_history(select_path=manifest_path)
            return
        manifest_status = str(manifest.get("status") or "")
        if manifest_status in ("", "running", "pending"):
            # R25: the worker ended but the manifest is still a checkpoint; it is not a completed run.
            message = "worker ended without a final manifest"
            self._mark_unfinished_rows("failed", message)
            self._setStatus("error", f"Pipeline failed: {message}")
            set_run_state(self, "failed")
            self._tableShowsLiveRun = False
            self._refresh_run_history(select_path=manifest_path)
            return
        finished_state = run_state_from_manifest_status(manifest_status)
        set_run_state(self, finished_state if finished_state not in {"idle", "running"} else "completed")
        rows, counts = rows_from_single_subject_manifest(manifest)
        blocked = counts["blocked"]
        failed = counts["failed"]
        completed_like = counts["completed_like"]
        self._set_run_status_table_rows(rows)
        if failed:
            self._setStatus("error", f"Completed with {failed} failed task(s)")
        elif blocked and completed_like:
            self._setStatus("warning", f"Partial results: {blocked} blocked task(s)")
        elif blocked:
            self._setStatus("error", f"Completed with {blocked} blocked task(s)")
        else:
            self._setStatus("warning", "Execution completed; review QC and images")
        self._latestResultManifestPath = manifest_path
        for button in getattr(self, "_resultSceneButtons", []):
            button.enabled = True
        review = getattr(self, "_reviewStateLabel", None)
        if review:
            from shared.result_scene import recorded_qc_summary, review_state_text
            review.text = review_state_text(recorded_qc_summary(manifest), issues_found=bool(failed or blocked))
        report_path = ""
        report_paths = manifest.get("report_paths") or {}
        if isinstance(report_paths, dict):
            report_path = str(report_paths.get("report_html_latest") or report_paths.get("report_html") or "")
        self._set_latest_report_path(report_path)
        output_tree_path = ""
        output_tree_report_paths = manifest.get("output_tree_report_paths") or {}
        if isinstance(output_tree_report_paths, dict):
            output_tree_path = str(output_tree_report_paths.get("report_html_latest") or output_tree_report_paths.get("report_html") or "")
        self._set_latest_output_tree_path(output_tree_path)
        self._set_run_summary_from_manifest(manifest, fallback=f"Run finished. Manifest: {manifest_path}")
        message = f"Run finished. Manifest: {manifest_path}"
        if report_path:
            message += f" Report: {report_path}"
        if output_tree_path:
            message += f" Output tree: {output_tree_path}"
        self._set_run_progress_message(message)
        self._tableShowsLiveRun = False
        self._refresh_run_history(select_path=manifest_path)

    def _manage_result_scene(self, mode: str) -> None:
        if not self.logic:
            return
        manifest, error = validated_selected_manifest(self)
        if error or manifest is None:
            show_actionable_error_dialog(
                parent=self.parent,
                title="Cannot load this run",
                what="The selected run could not be loaded into the scene.",
                why=error,
                next_step=(
                    "Open Results again to rescan run folders, or choose “Add a run folder…” "
                    "in the Run list."
                ),
                auto_fix="Not available; no scene nodes were changed.",
                details=str(getattr(self, "_latestResultManifestPath", "") or "no run selected"),
                actions=(("Rescan", self._refresh_run_history), ("Add a run folder…", self._on_browse_run_directory_clicked)),
            )
            return
        if mode in {"replace", "clear"} and not slicer.util.confirmYesNoDisplay(
                "Remove scene nodes loaded for this run? Source files will be kept.", parent=self.parent):
            return
        def _manifest_family_paths(target_manifest: Path) -> list[Path]:
            resolved = target_manifest.expanduser().resolve()
            family: list[Path] = [resolved]
            seen = {str(resolved)}
            run_manifests = getattr(self, "_resultsRunManifests", None)
            if isinstance(run_manifests, dict):
                for paths in run_manifests.values():
                    resolved_group = []
                    for item in paths or ():
                        try:
                            resolved_group.append(Path(item).expanduser().resolve())
                        except OSError:
                            resolved_group.append(Path(item).expanduser())
                    if any(str(p) == str(resolved) for p in resolved_group):
                        for p in resolved_group:
                            if str(p) not in seen:
                                seen.add(str(p))
                                family.append(p)
            return family

        if mode == "edit_tissue":
            from shared.result_scene import owned_nodes
            from shared.segmentation_review import editable_tissue_copy
            sources = []
            seen_ids = set()
            for mpath in _manifest_family_paths(Path(manifest)):
                for node in owned_nodes(slicer, str(mpath)):
                    if (
                        node.GetID() not in seen_ids
                        and node.IsA("vtkMRMLLabelMapVolumeNode")
                        and str(node.GetAttribute("SlicerDDSurfer.Product") or "").startswith("segmentation.")
                    ):
                        seen_ids.add(node.GetID())
                        sources.append(node)
            if not sources:
                slicer.util.infoDisplay("Load this run's DDSeg tissue labels first.", parent=self.parent)
                return
            try:
                copy = editable_tissue_copy(slicer, sources[-1])
                slicer.util.selectModule("SegmentEditor")
                editor = slicer.modules.segmenteditor.widgetRepresentation().self().editor
                editor.setSegmentationNode(copy)
                self.appendLog("[Review] Opened a separate tissue edit copy; original files and QC are unchanged.")
            except Exception as exc:
                slicer.util.errorDisplay(str(exc), parent=self.parent)
            return
        if mode == "clear":
            count = sum(self.logic.clearResultsFromManifest(mpath) for mpath in _manifest_family_paths(Path(manifest)))
            self.appendLog(f"[Scene] Removed {count} owned node(s); files unchanged.")
            return
        if mode == "replace":
            family_paths = _manifest_family_paths(Path(manifest))
            for archived_path in family_paths[1:]:
                self.logic.clearResultsFromManifest(archived_path)
        result = self.logic.loadKeyResultsFromManifest(Path(manifest), mode=mode)
        self._set_run_progress_message(
            f"Loaded {len(result['loaded'])}; reused {len(result['reused'])}; "
            f"not loaded {len(result['skipped'])}; deferred {len(result['deferred'])}. See log for details.")
        for item in result["skipped"]:
            self.appendLog("[Scene] " + str(item))

    def _load_background_batch_manifest_result(self, manifest_path: Path, manifest: dict[str, Any]) -> None:
        rows, counts = rows_from_batch_manifest(manifest_path, manifest)
        failed = counts["failed"]
        completed = counts["completed"]
        skipped = counts["skipped"]
        total = counts["total"]
        unit = 'experiment job(s)' if manifest.get('experiment') else 'subject(s)'
        self._set_run_status_table_rows(rows)
        if failed:
            self._setStatus("error", f"Batch failed: {failed} {unit}")
        else:
            self._setStatus("warning", "Execution completed; review individual runs and QC")
        self._set_latest_report_path(None)
        self._set_latest_output_tree_path(None)
        self._set_run_progress_message(f"Batch finished. Manifest: {manifest_path}")
        self._set_run_summary_message(
            f"Status: batch completed | Subjects: {total} | Completed: {completed} | "
            f"Failed: {failed} | Skipped: {skipped} | Manifest: {manifest_path}",
            "failed" if failed else "completed",
        )

    def _onBackgroundProcessError(self, error) -> None:
        self.appendLog(f"[Background] QProcess error: {error}")

    def _mark_unfinished_rows(self, status: str, reason: str) -> None:
        mark_unfinished_rows(self, status, reason)

    def _write_cancelled_manifest(self) -> Path:
        context = getattr(self, "_backgroundRunContext", {}) or {}
        experiment_path = context.get('experiment_manifest_path')
        if experiment_path and Path(experiment_path).is_file():
            try:
                path = Path(experiment_path)
                payload = json.loads(path.read_text(encoding='utf-8'))
                if payload.get('experiment') and payload.get('kind') == 'slicerdsurfer_batch_run':
                    from scripts.run_experiments import write_record
                    payload.update(status='cancelled', ended_at=datetime.now(timezone.utc).isoformat())
                    write_record(path, payload)
                    return path
            except (OSError, ValueError) as exc:
                self.appendLog('[Experiments] Could not update cancellation record: ' + str(exc))
        manifest_path, payload = cancelled_manifest_path_and_payload(
            context,
            cancelled_at=datetime.utcnow().isoformat(timespec="seconds") + "Z",
        )
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        existing_orch_path = manifest_path.with_name(f"{payload['run_name']}_orchestration_manifest.json")
        if existing_orch_path.is_file():
            try:
                existing_payload = json.loads(existing_orch_path.read_text(encoding="utf-8"))
                if isinstance(existing_payload, dict):
                    for key in (
                        "tasks",
                        "report_paths",
                        "output_tree_report_paths",
                        "previous_run_records",
                        "run_plan_path",
                        "started_at",
                        "completed_at",
                    ):
                        if key in existing_payload and existing_payload[key]:
                            payload[key] = existing_payload[key]
                    existing_payload["status"] = "cancelled"
                    existing_payload["cancelled_at"] = payload["cancelled_at"]
                    existing_payload.setdefault("reason", payload["reason"])
                    existing_orch_path.write_text(
                        json.dumps(existing_payload, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8",
                    )
            except (OSError, ValueError):
                pass
        manifest_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return manifest_path

    def _onCancelRunClicked(self) -> None:
        if getattr(self, "_inputImportPending", False) or getattr(self, "_importProcess", None) is not None:
            self._cancel_input_import()
            return
        job = getattr(self, "_setupJob", None)
        if job:
            job.cancel()
            return
        try:
            from shared.ui_roi_tracking import cancel_roi_tracking_job

            if cancel_roi_tracking_job(self):
                return
        except Exception:
            pass
        process = getattr(self, "_backgroundProcess", None)
        if process is None:
            return
        try:
            if process.state() == qt.QProcess.NotRunning:
                return
        except Exception:
            return
        self._backgroundCancelRequested = True
        grouped = bool(getattr(self, "_backgroundProcessGrouped", False))
        pgid = getattr(self, "_backgroundProcessGroupId", None)
        if grouped and pgid:
            groups = getattr(self, "_pendingCancelledProcessGroups", set())
            groups.add(pgid)
            self._pendingCancelledProcessGroups = groups
        self.appendLog("[Background] Cancellation requested by user.")
        self._set_run_progress_message("Cancelling background job...")
        self._signal_background_process(process, force=False)
        # Capture grouped/pgid now, not inside the lambda: if a new
        # background run were started during the grace period (replacing
        # self._backgroundProcessGrouped/self._backgroundProcessGroupId),
        # reading them fresh when the timer fires would kill the *new*
        # run's process group instead of the one actually being cancelled.
        grouped = bool(getattr(self, "_backgroundProcessGrouped", False))
        pgid = getattr(self, "_backgroundProcessGroupId", None)
        # Allow DDSurfer's 10-second stage-tree cleanup to finish before SIGKILL.
        qt.QTimer.singleShot(
            15000, lambda: self._kill_background_process_if_running(process, grouped=grouped, pgid=pgid)
        )

    def _capture_background_process_group_id(self, process, grouped: bool) -> Optional[int]:
        # Capture the pgid once, right here, at launch time, and reuse it for
        # every later kill attempt -- see capture_process_group_id()'s own
        # docstring in shared/process_group.py for why it deliberately does
        # not query os.getpgid() at kill time (or here: getpgid would race
        # the launched process's own setsid()/setpgrp() call).
        if not grouped:
            return None
        try:
            pid = int(process.processId())
        except Exception:
            return None
        return capture_process_group_id(pid)

    def _signal_background_process(self, process, *, force: bool) -> None:
        # Signal the whole process group/tree (see shared/process_group.py),
        # not just the top-level QProcess: that process is typically a
        # launcher whose actual pipeline work happens in child subprocesses
        # (MRtrix, FreeSurfer, dcm2niix, ...) that QProcess.terminate()/.kill()
        # never reach on their own.
        try:
            pid = int(process.processId())
        except Exception:
            pid = 0
        grouped = bool(getattr(self, "_backgroundProcessGrouped", False))
        pgid = getattr(self, "_backgroundProcessGroupId", None)
        if pid > 0 or (grouped and pgid):
            try:
                kill_process_tree(pid, grouped=grouped, force=force, pgid=pgid)
            except OSError as exc:
                # A Qt slot must not propagate e.g. PermissionError; the
                # forced follow-up timer still gets its chance to kill.
                self.appendLog(f"[Run] Could not signal the background process group: {exc}")
        elif process:
            process.kill() if force else process.terminate()

    def _kill_background_process_if_running(self, process, *, grouped: bool, pgid: Optional[int]) -> None:
        if grouped and pgid:
            # The launcher process itself may have already exited by the
            # time this forced follow-up fires -- routine, since launchers
            # exit well before the descendants they spawned (MRtrix,
            # FreeSurfer, ...) finish -- so this must not gate on
            # process.state(): killpg() targets the recorded process group
            # directly (which also reaches the launcher itself, if it is
            # still alive) and shared/process_group.py already ignores
            # ESRCH on its own. Still guard the call itself: a Qt timer
            # callback must not propagate an unexpected exception (e.g.
            # PermissionError, if the pgid were somehow reused by another
            # user's process in the meantime).
            try:
                kill_process_tree(0, grouped=True, force=True, pgid=pgid)
            except Exception:
                pass
            getattr(self, "_pendingCancelledProcessGroups", set()).discard(pgid)
            return
        try:
            if process and process.state() != qt.QProcess.NotRunning:
                self._signal_background_process(process, force=True)
        except Exception:
            pass

    def _environment_doctor_result_for_run(self, doctor_kwargs: dict, doctor_signature: tuple):
        doctor_result = self._cached_environment_result(doctor_signature)
        try:
            if doctor_result is None:
                doctor_result = self.logic.runEnvironmentDoctor(**doctor_kwargs)
                self._cache_environment_result(doctor_result, doctor_signature)
            else:
                self.appendLog("[Environment] Reusing recent dependency check; inputs and selected targets are unchanged.")
        except Exception as exc:
            self.appendLog(f"Environment check failed: {exc}")
            self._show_actionable_error(
                title="Environment Check Failed",
                what="SlicerDSpace could not complete the dependency preflight scan.",
                why="A configured path, Python executable, environment variable, or external probe raised an exception.",
                next_step="Check the External Runtime Paths values, clear stale paths, then run Check environment dependencies again.",
                auto_fix="Python packages can be installed on demand after a successful scan; external tools are never changed silently.",
                details=exc,
            )
            self._setStatus("error", "Environment check failed")
            return None
        self._update_environment_result_label(doctor_result)
        self._update_environment_path_status_labels(doctor_result)
        self._latestEnvironmentReportDir = self._environment_report_dir_from_kwargs(doctor_kwargs)
        return doctor_result

    def _environment_report_dir_from_kwargs(self, doctor_kwargs: dict) -> Optional[Path]:
        try:
            subject_root = doctor_kwargs.get("subject_root")
            output_root = doctor_kwargs.get("output_root")
            if subject_root is not None and Path(subject_root).expanduser().exists():
                from shared.io_layout import subject_layout

                return subject_layout(Path(subject_root).expanduser().resolve(), output_root=output_root).run_metadata / "environment"
            if output_root is not None:
                return Path(output_root).expanduser().resolve() / "00_run_metadata" / "environment"
            return Path(str(slicer.app.temporaryPath)) / "SlicerDSpace" / "00_run_metadata" / "environment"
        except Exception:
            return None

    def _install_missing_python_before_run(self, doctor_result, doctor_kwargs: dict, doctor_signature: tuple):
        self._install_python_packages_from_environment_dialog(tuple(doctor_result.missing_python_packages))
        self.appendLog("[Setup] After installation, review dependencies and click Run SlicerDSpace again.")
        return None

    def _onRunSelectedClicked(self) -> None:
        if (not self._parameterNode or not self.logic or self._pipelineActive
                or getattr(self, "_selectedSetupActive", False)
                or getattr(self, "_inputImportPending", False)):
            return
        batch_mode = bool(getattr(self._parameterNode, "batchMode", False))
        if not batch_mode and self._prepare_inputs_widget_text("source"):
            prepared = getattr(self, "_preparedInputSelection", None)
            if prepared != self._input_import_selection():
                self._on_prepare_inputs_clicked(run_after=True)
                return
        if getattr(self, "_setupRestartRequired", False):
            self._setStatus("warning", onboarding_text(getattr(self, "_onboardingLanguage", "en"), "setup_restart_required"))
            return
        from shared.setup_resume import functional_failure_matches, pending_setup
        previous = pending_setup()
        if (getattr(self, '_setupFunctionalFailure', False) or
                (previous and previous.get('status') == 'functional_failed' and functional_failure_matches(
                    self._environment_check_signature(self._environment_check_kwargs())))):
            from shared.ui_environment_check import request_prepare_environment
            request_prepare_environment(self)
            return
        # Validate before saving settings, checking dependencies or starting a job.
        if not self.validateInputs(manual=True):
            return
        raw_input_text = (self._parameterNode.inputDirectory or "").strip()
        if raw_input_text and not batch_mode:
            from shared.ui_compact import sync_detected_input_format
            from shared.ui_input_inspection import inspect_input_directory

            eff_sid = self._effective_subject_id()
            inspected = inspect_input_directory(self, Path(raw_input_text).expanduser(), eff_sid, refresh=False)
            sync_detected_input_format(self, inspected.get("mode"), signature=(raw_input_text, eff_sid), force=True)
        selected = self._selected_workflows()
        if not selected:
            self._setStatus("error", self._summarise_missing(["Target products"]))
            return
        # B3: leave out what the data cannot run. Only this request changes; the stored selection stays.
        data_skips = self._data_filtered_run(batch_mode)
        if data_skips is not None:
            selected = selected_workflows(data_skips[0].flags)
            if not selected:
                self._log_data_skips(*data_skips)
                # b2-os F1: when the OS skip left nothing, the status says why (not only "Target products").
                self._setStatus("error", self._os_skip_status_text(data_skips[1])
                                or self._summarise_missing(["Target products"]))
                return
        try:
            from tractography.wmql_protocol import canonical_wmql_selection
            canonical_wmql_selection(getattr(self._parameterNode, 'orchestrationWmqlSelection', ''),
                                     getattr(self._parameterNode, 'orchestrationWmqlPreset', 'official'))
        except ValueError as exc:
            self._setStatus('error', str(exc))
            return
        ifw_echo_time_ms = None
        if data_skips is None or data_skips[0].ifw:  # R16: a skipped iFW needs no valid echo time
            try:
                ifw_echo_time_ms = self._ifw_echo_time_ms()
            except ValueError as exc:
                self._setStatus("error", str(exc))
                return
        self._save_common_user_settings()

        self._apply_shared_inputs_to_workflow_fields()
        topup_validation = self._topup_validation(batch_mode=batch_mode)
        if topup_validation.errors:
            self._show_topup_error(topup_validation)
            return
        for warning in topup_validation.warnings:
            self.appendLog("[Preprocessing] WARNING: " + warning)
        subject_root_text = (self._parameterNode.inputDirectory or "").strip()
        subject_id = self._effective_subject_id()
        output_root_text = (self._parameterNode.outputDirectory or "").strip()
        surface_device = (self._parameterNode.device or "auto").strip() or "auto"
        ddseg_device = (self._parameterNode.ddsegDevice or "auto").strip() or "auto"
        run_free_water, run_noddi = self._microstructure_stage_flags()
        run_dki, run_ifw = self._microstructure_dki_enabled(), self._microstructure_ifw_enabled()
        selected_targets = self._selected_product_targets()
        requested_targets = self._requested_product_targets()
        closure_tractography_backend = self._closure_tractography_backend_text()
        run_tractography_backend = self._tractography_backend_text()
        if data_skips is not None:
            skip_run = data_skips[0]
            run_free_water, run_noddi, run_dki, run_ifw = skip_run.freewater, skip_run.noddi, skip_run.dki, skip_run.ifw
            # b2-os F1: the runner recomputes the closure from this text, so an OS-skipped SAF must leave it here.
            run_tractography_backend = skip_run.tractography_backend or run_tractography_backend
            closure = self._data_filtered_closure(skip_run)
            selected_targets, requested_targets = closure.targets, closure.requested
            if "tractography" in closure.targets:
                from shared.algorithm_selection import choice_value
                closure_tractography_backend = choice_value(closure.algorithms_text)
            else:
                closure_tractography_backend = run_tractography_backend
        auto_install_python = bool(self._parameterNode.autoInstallPythonDependencies)
        external_paths = self._environment_dependency_path_kwargs()
        run_name = (self._parameterNode.orchestrationRunName or "Test1").strip() or "Test1"
        from shared.ui_bundle_source import node_bundle_sources
        from shared.ui_tractography_params import get_node_bool_parameter, get_node_parameter
        selection = RunSelection(
            subject_id=subject_id,
            subject_root_text=subject_root_text,
            output_root_text=output_root_text,
            selected_targets=selected_targets,
            run_name=run_name,
            tractography_backend=run_tractography_backend,
            closure_tractography_backend=closure_tractography_backend,
            requested_targets=requested_targets,
            bundle_backend=self._bundle_backend_text(),
            microstructure_freewater=run_free_water,
            wmql_query_preset=getattr(self._parameterNode, "orchestrationWmqlPreset", "official") or "official",
            wma_atlas=getattr(self._parameterNode, "wmaAtlas", "org") or "org",
            wmql_query_selection=getattr(self._parameterNode, 'orchestrationWmqlSelection', '') or '',
            max_parallel_models=int(getattr(self._parameterNode, 'maxParallelModels', 1)),
            ukf_parameters_text=getattr(self._parameterNode, 'ukfParameters', '{}'),
            csd_act_parameters_text=str(get_node_parameter(self._parameterNode, 'csdActParameters', '{}') or '{}'),
            dti_parameters_text=str(get_node_parameter(self._parameterNode, 'dtiParameters', '{}') or '{}'),
            saf_parameters_text=str(get_node_parameter(self._parameterNode, 'safParameters', '{}') or '{}'),
            preprocessing_dipy_run_gibbs=get_node_bool_parameter(self._parameterNode, 'preprocessingRunGibbs', True),
            microstructure_fit_method=(
                str(get_node_parameter(self._parameterNode, 'microstructureFitMethod', 'wls') or 'wls').strip().lower()
                or 'wls'
            ),
            freewater_parameters_text=str(get_node_parameter(self._parameterNode, 'freeWaterParameters', '{}') or '{}'),
            ifw_parameters_text=str(get_node_parameter(self._parameterNode, 'ifwParameters', '{}') or '{}'),
            tractcloud_parameters_text=str(get_node_parameter(self._parameterNode, 'tractcloudParameters', '{}') or '{}'),
            microstructure_noddi=run_noddi,
            microstructure_dki=run_dki,
            microstructure_ifw=run_ifw,
            ifw_echo_time_ms=ifw_echo_time_ms,
            dki_fit_method=getattr(self._parameterNode, "orchestrationDkiFitMethod", "MKCURVE") or "MKCURVE",
            select_streamlines=max(1, int(self._parameterNode.orchestrationSelectStreamlines)),
            ddseg_device=ddseg_device,
            surface_device=surface_device,
            connectome_backend=(self._parameterNode.connectomeBackend or "auto").strip(),
            connectome_compress_mrtrix_dense=compress_mrtrix_dense_value(
                getattr(self._parameterNode, "connectomeCompressMrtrixDenseState", "unset")),
            brain_mask_backend=(getattr(self._parameterNode, "brainMaskBackend", "pnl_cnn") or "pnl_cnn").strip(),
            brain_mask_device=(getattr(self._parameterNode, "brainMaskDevice", "auto") or "auto").strip(),
            pnl_mask_route=(getattr(self._parameterNode, "pnlMaskRoute", "auto") or "auto").strip(),
            wma_input_tractography_text=(
                getattr(self._parameterNode, "wmaInputTractography", "") or ""
            ).strip(),
            topup=topup_validation.parameters,
            preprocessing_stages=(getattr(self._parameterNode, "orchestrationPreprocessingStages", "") or "").strip(),
            connectome_metrics=(getattr(self._parameterNode, "orchestrationConnectomeMetrics", "") or "").strip(),
            bundle_sources=node_bundle_sources(self._parameterNode),
        )

        batch_options = None
        if batch_mode:
            batch_root_text = (getattr(self._parameterNode, "batchRoot", "") or "").strip()
            batch_options, error = validate_batch_run_options(
                batch_root_text,
                fallback_subject_root_text="",
                batch_size=int(getattr(self._parameterNode, "batchSize", 1) or 1),
                arrange_inputs=getattr(self._parameterNode, "batchArrangeInputs", "none") or "none",
                output_root_text=self._effective_output_root_text(output_root_text),
            )
            if error or batch_options is None:
                slicer.util.errorDisplay(error, parent=self.parent)
                return
        else:
            input_error = validate_single_subject_inputs(subject_root_text, subject_id)
            if input_error:
                slicer.util.errorDisplay(input_error, parent=self.parent)
                return
        # LE-5: a batch gets the same dependency check and preflight as one subject, before any worker starts.
        # The check uses the shared settings (the same kwargs and signature as start_environment_check), so the
        # re-entry below finds the cached result. Each subject is still checked by its own CLI run.
        doctor_kwargs = self._environment_check_kwargs(
            subject_root_text=subject_root_text,
            output_root_text=output_root_text,
            external_paths=external_paths,
        )
        doctor_signature = self._environment_check_signature(doctor_kwargs)
        if self._cached_environment_result(doctor_signature) is None:
            from shared.ui_environment_check import start_environment_check
            start_environment_check(self, lambda _report: self._onRunSelectedClicked())
            return
        doctor_result = self._environment_doctor_result_for_run(doctor_kwargs, doctor_signature)
        if doctor_result is None:
            return
        preflight_blockers = preflight_blockers_for_targets(doctor_result, selected_targets)
        if preflight_blockers:
            if auto_install_python:
                from shared.ui_selected_setup import prepare_selected_environment
                prepare_selected_environment(self, doctor_result, auto_run_after=True)
                return
            self.ui.environmentCollapsibleButton.collapsed = False
            self._update_environment_result_label(doctor_result)
            self._update_environment_status(doctor_result)
            self.appendLog("Selected analysis needs dependencies. Use Environment > Prepare selected analysis environment.")
            self._show_environment_results_dialog(doctor_result)
            return
        if batch_mode:
            common_run_kwargs = build_batch_run_kwargs(selection, batch_root=batch_options.batch_root)
            if data_skips is not None:
                self._log_data_skips(*data_skips)  # b2-os F8: batch mode names the skip too
            self.appendLog(
                f"Submitting batch products to background runner: root={batch_options.batch_root}, "
                f"batch_size={batch_options.batch_size}, targets={', '.join(selected)}"
            )
            self._startBackgroundBatchPipeline(
                common_run_kwargs,
                external_paths,
                selected,
                batch_root=batch_options.batch_root,
                batch_size=batch_options.batch_size,
                arrange_inputs=batch_options.arrange_inputs,
            )
            return

        common_run_kwargs = build_single_subject_run_kwargs(
            selection,
            external_paths,
            preflight_blocked_targets=preflight_blockers,
        )
        try:
            plan = self.logic.planSelectedProductOrchestration(**common_run_kwargs)
            self._update_run_plan_table(plan)
            blocked_items = blocked_plan_items(plan)
            if blocked_items:
                self.appendLog("Run plan blocked target(s): " + blocked_plan_log_text(blocked_items))
            # LE hooks: show the blocked reasons the user can act on (LE-1 NODDI shells, LE-2 incomplete
            # weights, LE-3 GPU memory) and plan.warnings (LE-4 low disk space) before the run starts.
            plan_blockers = actionable_plan_blockers(plan)
            plan_warnings = plan_warning_lines(plan)
            for warning_text in plan_warnings:
                self.appendLog("[Plan] WARNING: " + warning_text)
            modal_warnings = plan_warnings if plan_blockers else modal_plan_warnings(plan_warnings)
            if plan_blockers or modal_warnings:
                self._show_partial_run_notice(plan_blockers, runnable_targets_from_plan(plan), modal_warnings)
        except Exception as exc:
            self.appendLog(f"Run planning failed: {exc}")
            self._show_actionable_error(
                title="Run Planning Failed",
                what="SlicerDSpace could not build the selected product run plan.",
                why="The selected targets, backend choices, or input/output paths are inconsistent.",
                next_step="Review Subject Setup, selected products, backend choices, and the output directory, then run the plan again.",
                auto_fix="Not available for invalid run configuration.",
                details=exc,
            )
            self._setStatus("error", "Run planning failed")
            return

        if data_skips is not None:
            self._log_data_skips(*data_skips)
        self.appendLog("Submitting selected products to background runner: " + ", ".join(selected))
        self._pendingRunManifestPath = manifest_path_for_plan(plan.run_plan_path, plan.run_name)
        self._startBackgroundPipeline(common_run_kwargs, external_paths, selected)

    def _show_topup_error(self, validation: TopupValidation) -> None:
        from shared.algorithm_selection import PREPROCESSING, algorithms

        node = getattr(self, "_parameterNode", None)
        raw_stages = str(getattr(node, "orchestrationPreprocessingStages", "") or "").strip() if node is not None else ""
        try:
            chosen = algorithms(raw_stages, PREPROCESSING, "denoise,eddy")
        except ValueError:
            chosen = ("denoise", "eddy")
        has_eddy = "eddy" in chosen
        has_topup = "topup" in chosen
        if has_eddy and not has_topup:
            title = "Eddy / distortion-correction settings need attention"
            what = "The run was not started because an Eddy preprocessing setting is missing or invalid."
            next_step = (
                "Open 2. Analysis > Preprocessing > … > Eddy > Settings, "
                "and set or correct the invalid value (for example Phase-encoding direction)."
            )
            details = "dwifslpreproc options: -pe_dir, -readout_time, -rpe_none"
        else:
            title = "Distortion-correction settings need attention"
            what = "The run was not started because an Eddy / Topup preprocessing setting is missing or invalid."
            next_step = (
                "Open 2. Analysis > Preprocessing > … and check the Eddy / Topup settings "
                "(Phase-encoding direction, Total readout time, and Reverse-PE b=0 image)."
            )
            details = "dwifslpreproc options: -pe_dir, -readout_time, -rpe_pair -se_epi"
        show_actionable_error_dialog(
            parent=self.parent,
            title=title,
            what=what,
            why="\n".join(validation.errors),
            next_step=next_step,
            auto_fix="Not available; nothing was written.",
            details=details,
        )

    def _show_partial_run_notice(
        self,
        blockers: dict[str, str],
        runnable_targets: tuple[str, ...],
        warnings: Optional[list[str]] = None,
    ) -> None:
        message = plan_notice_text(blockers, runnable_targets, list(warnings or []))
        title = "SlicerDSpace partial run" if blockers else "SlicerDSpace notice"
        slicer.util.infoDisplay(message, windowTitle=title, parent=self.parent)

    def _setStatus(self, kind: str, message: str) -> None:
        self._statusMessageSource = str(message or "")
        set_status(
            self,
            kind,
            translated_ui_message(getattr(self, "_onboardingLanguage", "en"), self._statusMessageSource),
        )

    def _summarise_missing(self, missing: List[str]) -> str:
        if not missing:
            return "Ready to run."
        preview = "; ".join(missing[:3])
        if len(missing) > 3:
            preview += " ..."
        return "Waiting: " + preview

    def _setWidgetError(self, widget, has_error: bool) -> None:
        if not widget:
            return
        from shared.ui_styles import is_dark_mode, set_stylesheet_if_changed

        if not has_error:
            set_stylesheet_if_changed(widget, "")
            return
        border_color = "#FF7B72" if is_dark_mode(widget) else "#C62828"
        border_style = f"border: 1px solid {border_color};"
        class_name = widget.metaObject().className() if hasattr(widget, "metaObject") else ""
        if class_name == "ctkPathLineEdit":
            set_stylesheet_if_changed(widget, f"ctkPathLineEdit {{ {border_style} }}")
        else:
            set_stylesheet_if_changed(widget, border_style)

    def _populateDeviceCombo(self) -> None:
        combo = getattr(self.ui, "deviceComboBox", None)
        if not combo:
            return
        current = combo.currentText if combo.count else "auto"
        combo.clear()
        combo.addItem("auto")
        combo.addItem("cpu")
        combo.addItem("mps")
        combo.addItem("cuda:0")
        index = combo.findText(current)
        if index >= 0:
            combo.setCurrentIndex(index)

    def _onValidateClicked(self):
        self._lastProcessEventsAt = monotonic()
        self._save_common_user_settings()
        return start_environment_check(self)

    def _run_environment_dependency_check(self):
        node = self._parameterNode
        if not node or not self.logic:
            self.appendLog("Environment check failed. Parameter node or logic is unavailable.")
            self._setStatus("error", "Environment check failed")
            self._update_environment_result_label(None, error="Parameter node or logic is unavailable.")
            return None

        output_dir = (node.outputDirectory or "").strip()
        subject_root_text = (node.inputDirectory or "").strip()
        subject_root = Path(subject_root_text).expanduser() if subject_root_text else None
        if subject_root is not None and not subject_root.exists():
            self.appendLog(
                "[Environment] Subject root is not available yet; dependency report will be written outside the subject tree."
            )

        self.appendLog("Starting environment dependency check...")
        external_paths = self._environment_dependency_path_kwargs()
        kwargs = self._environment_check_kwargs(
            subject_root_text=subject_root_text,
            output_root_text=output_dir,
            external_paths=external_paths,
        )
        signature = self._environment_check_signature(kwargs)
        try:
            result = self.logic.runEnvironmentDependencyCheck(**kwargs)
        except Exception as exc:
            self.appendLog(f"Environment check failed: {exc}")
            self._setStatus("error", "Environment check failed")
            self._update_environment_result_label(None, error=str(exc))
            return None

        self._cache_environment_result(result, signature)
        self._remember_environment_report_dir(subject_root_text, output_dir)
        return result

    def _update_environment_status(self, result) -> None:
        self._update_onboarding_dashboard(result)
        blockers = readiness_blocker_count(result)  # R39: not the rows that no setup step can fix
        if blockers:
            self._setStatus("error", f"Environment: {blockers} missing required item(s)")
        else:
            ok, missing = self._evaluateInputs()
            if not ok:
                kind = "error" if getattr(self, '_inputValidationAttempted', False) else "waiting"
                self._setStatus(kind, self._summarise_missing(missing))
            elif not self._selected_workflows():
                self._setStatus("waiting", self._summarise_missing(["Target products"]))
            else:
                self._setStatus("ready", "Environment ready")

    def _missing_environment_items(self, result) -> list:
        return environment_missing_items(result)

    def _environment_summary_text(self, result) -> str:
        return environment_summary_text(result)

    def _environment_detail_lines(self, result) -> list[str]:
        return environment_detail_lines(result)

    def _update_environment_result_label(self, result, *, error: Optional[str] = None) -> None:
        self._lastEnvironmentError = error
        label = getattr(self.ui, "environmentResultLabel", None)
        if not label:
            return
        from shared.ui_styles import is_dark_mode

        dark = is_dark_mode(label)
        lang = getattr(self, "_onboardingLanguage", "en")
        card_bg = "#20262D" if dark else "#F4F7FA"
        card_border = "#343E48" if dark else "#D6DFE7"
        err_color = "#FF7B72" if dark else "#C62828"
        neutral_color = "#B8C5D0" if dark else "#546E7A"
        ok_color = "#66BB6A" if dark else "#2E7D32"
        base = (
            f"background: {card_bg}; border: 1px solid {card_border}; "
            "border-radius: 4px; padding: 5px 8px;"
        )
        if error:
            label.setText(f"Environment check failed: {error}")
            label.setStyleSheet(f"QLabel#environmentResultLabel {{ {base} color: {err_color}; }}")
            return
        if result is None:
            label.setText(onboarding_text(lang, "environment_not_checked"))
            label.setStyleSheet(f"QLabel#environmentResultLabel {{ {base} color: {neutral_color}; }}")
            return
        color = err_color if readiness_blocker_count(result) else ok_color
        label.setText(self._environment_summary_text(result))
        label.setStyleSheet(f"QLabel#environmentResultLabel {{ {base} color: {color}; }}")

    def _show_environment_results_dialog(self, result) -> None:
        show_environment_results_dialog(
            owner=self,
            result=result,
            python_install_target=self._python_install_target_text(),
            on_install_all=self._onInstallAllEnvironmentItemsClicked,
            on_show_notes=lambda: self._show_environment_install_notes(result),
            on_install_item=self._onInstallEnvironmentItemClicked,
        )

    def _build_environment_item_row(self, item):
        from shared.ui_environment_dialog import build_environment_item_row

        return build_environment_item_row(item, on_install_item=self._onInstallEnvironmentItemClicked,
                                          zh=self._environment_text_zh())

    def _environment_text_zh(self) -> bool:
        return str(getattr(self, "_onboardingLanguage", "en") or "en").startswith("zh")

    def _environment_item_text(self, item) -> str:
        return environment_item_text(item, zh=self._environment_text_zh())

    def _onInstallAllEnvironmentItemsClicked(self) -> None:
        result = getattr(self, "_lastEnvironmentResult", None)
        if result is None:
            slicer.util.infoDisplay("Run the environment check first.", parent=self.parent)
            return
        from shared.ui_environment_panel import should_route_prepare_all_to_cuda_setup

        if should_route_prepare_all_to_cuda_setup(result):
            from shared.ui_cuda_setup import show_cuda_pytorch_setup_dialog

            show_cuda_pytorch_setup_dialog(self)
            return
        from shared.ui_selected_setup import prepare_selected_environment
        prepare_selected_environment(self, result)

    def _onInstallEnvironmentItemClicked(self, item) -> None:
        from shared.ui_environment_panel import should_route_environment_item_to_cuda_setup

        if should_route_environment_item_to_cuda_setup(item):
            from shared.ui_cuda_setup import show_cuda_pytorch_setup_dialog

            show_cuda_pytorch_setup_dialog(self)
            return
        group = str(getattr(item, "install_group", "") or "")
        if group in {"mrtrix", "fsl"}:
            from shared.managed_runtimes import cuda_candidate, supported_platform
            if supported_platform():
                from shared.ui_managed_runtimes import install_selected_runtimes
                install_selected_runtimes(self, ("mrtrix",) if group == "mrtrix" else
                                          ("fsl_cuda" if cuda_candidate() else "fsl_cpu",))
                return
        package = (item.details or {}).get("package")
        if item.kind == "python" and package:
            self._install_python_packages_from_environment_dialog((package,))
            return
        if self._is_model_resource_item(item):
            from shared.ui_managed_runtimes import asset_profiles_for_items
            self._install_model_assets_from_environment_dialog(profile=asset_profiles_for_items((item,)))
            return
        if self._configure_path_for_environment_item(item):
            return
        self._show_environment_install_notes_for_item(item)

    def _setup_python_command(self, python_override=None):
        result = getattr(self, "_lastEnvironmentResult", None)
        python = str(python_override or getattr(result, "python_executable", "") or "")
        from shared.python_environment import setup_python_command
        return setup_python_command(python, slicer_home=str(slicer.app.slicerHome),
                                    launcher=self._slicer_launcher_program())

    def _install_python_packages_from_environment_dialog(self, packages: tuple[str, ...], on_complete=None, *, requests=None) -> None:
        from shared.ui_setup_jobs import start_setup_job
        from shared.ui_selected_setup import python_setup_commands
        packages = tuple(dict.fromkeys(p.strip() for p in packages if p.strip()))
        if not packages:
            return
        commands, receipts = python_setup_commands(self, packages, requests=requests)

        def done(status, details, log_path):
            if status == "completed":
                for receipt in receipts:
                    try:
                        record = json.loads(receipt.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        record = {}
                    if record.get("status") != "completed":
                        status = "failed"
                    if record.get("restart_required"):
                        self._setupRestartRequired = True
            self._save_python_install_status(packages, status, str(log_path))
            self._lastEnvironmentResult = None
            self._lastEnvironmentSignature = None
            self._setStatus("warning" if status != "completed" or getattr(self, "_setupRestartRequired", False) else "ready",
                            "Setup " + status + "; check dependencies before running")
            if status == "failed":
                self._show_actionable_error(
                    title="Python dependency installation failed",
                    what="The background installer stopped.",
                    why="See the recorded pip output and exact command.",
                    next_step="Open install logs, correct the reported problem, then check dependencies again.",
                    auto_fix="No external software was installed.", details=details + "\\nLog: " + str(log_path))
            elif status == "cancelled":
                slicer.util.infoDisplay(
                    "Installation stopped. Packages already installed were not rolled back. "
                    "Check dependencies before retrying.", parent=self.parent)
            else:
                if not on_complete:
                    slicer.util.infoDisplay(
                        "Installation finished. Check dependencies again; a Slicer restart may be needed "
                        "for packages already imported.", parent=self.parent)
            if on_complete:
                on_complete(status == "completed")
            if (
                getattr(self, "_runState", None) == "setup"
                and not self._pipelineActive
                and getattr(self, "_setupJob", None) is None
            ):
                set_run_state(
                    self,
                    "idle" if status == "completed" else ("cancelled" if status == "cancelled" else "failed"),
                )
        zh = getattr(self, "_onboardingLanguage", "en").startswith("zh")
        set_run_state(self, "setup")
        set_live_stage_text(self, "正在安装 Python 依赖…" if zh else "Installing Python dependencies…")
        started = start_setup_job(self, "Install Python dependencies", commands, done)
        if not started and getattr(self, "_runState", None) == "setup" and not self._pipelineActive:
            set_run_state(self, "idle")

    def _show_environment_install_notes(self, result) -> None:
        missing = [item for item in self._missing_environment_items(result) if item.kind != "python"]
        if not missing:
            slicer.util.infoDisplay("No manual setup items are missing.", parent=self.parent)
            return
        message = "\n\n".join(self._environment_item_text(item) for item in missing)
        slicer.util.infoDisplay(message, windowTitle="SlicerDSpace manual setup notes", parent=self.parent)

    def _show_environment_install_notes_for_item(self, item) -> None:
        slicer.util.infoDisplay(
            self._environment_item_text(item),
            windowTitle=f"Install / setup: {item.label}",
            parent=self.parent,
        )

    def _is_model_resource_item(self, item) -> bool:
        return str(getattr(item, "install_group", "") or "") == "model-resources" or str(getattr(item, "key", "")).startswith(
            "path:dd"
        )

    def _missing_model_resource_items(self, result) -> list:
        return [item for item in self._missing_environment_items(result) if self._is_model_resource_item(item)]

    def _environment_setting_for_item(self, item) -> tuple[str | None, str]:
        key = str(getattr(item, "key", "") or "")
        group = str(getattr(item, "install_group", "") or "")
        if self._is_model_resource_item(item):
            return "model_assets_dir", "dir"
        if key == "env:freesurfer_home" or group == "freesurfer":
            return "postprocess_freesurfer_home", "dir"
        from shared.ui_environment_panel import os_blocked_any
        if os_blocked_any(item):  # b2-os, decision 5 / R40: "Choose FreeSurfer folder"
            return "postprocess_freesurfer_home", "dir"
        if group == "mrtrix":
            return "mrtrix_bin_dir", "dir"
        if group == "fsl":
            return "preprocessing_fsl_bin_dir", "dir"
        if group == "wma":
            return "wma_root", "dir"
        if group == "tractcloud":
            if "data" in key:
                return "tractcloud_data_dir", "dir"
            if "python" in key:
                return "tractcloud_python_executable", "file"
            return "tractcloud_root", "dir"
        if group == "slicer":
            return "slicer_executable", "file"
        if group == "slicer-dmri":
            return "fiber_tract_measurements_cli", "file"
        if key == "path:wmql_python":
            return "wmql_python_executable", "file"
        if "tract_querier" in key:
            return "tract_querier_root", "dir"
        return None, "dir"

    def _configure_path_for_environment_item(self, item) -> bool:
        setting_key, mode = self._environment_setting_for_item(item)
        if not setting_key:
            return False
        start = self._read_environment_path_setting(setting_key) or str(Path.home())
        if mode == "file":
            selected = qt.QFileDialog.getOpenFileName(
                slicer.util.mainWindow(),
                f"Choose {item.label}",
                start,
            )
            selected_text = selected[0] if isinstance(selected, tuple) else selected
        else:
            selected_text = qt.QFileDialog.getExistingDirectory(
                slicer.util.mainWindow(),
                f"Choose {item.label}",
                start,
            )
        selected_text = str(selected_text or "").strip()
        if not selected_text:
            return True
        self._save_environment_path_setting(setting_key, selected_text)
        line_edits = getattr(self, "_environmentPathLineEdits", {}) or {}
        line_edit = line_edits.get(setting_key)
        if line_edit:
            line_edit.setText(selected_text)
        self.appendLog(f"[Environment] Saved {setting_key}: {selected_text}")
        from shared.ui_environment_panel import os_blocked_any
        if setting_key == "postprocess_freesurfer_home" and os_blocked_any(item):  # R40: also a 'download' row
            # b2-os F7: the resolver prefers postprocess_runtime, so a blocked override would hide the chosen folder.
            # Clear it in the settings and in its line edit before the re-check reads the widgets. Clear it whatever the
            # reader shows: after a restart the reader hides an OS-blocked override, but the raw value is still stored.
            runtime_edit = line_edits.get("postprocess_runtime")
            override = (self._line_edit_text(runtime_edit) if runtime_edit else ""
                        ) or self._read_environment_path_setting("postprocess_runtime")
            if not override:
                try:
                    override = str(slicer.app.userSettings().value(
                        self._environment_settings_key("postprocess_runtime"), "") or "").strip()
                except Exception:
                    override = ""
            if not override:
                try:
                    override = str((load_user_config().get("external_dependencies") or {}).get("postprocess_runtime")
                                   or "").strip()
                except Exception:
                    override = ""
            self._save_environment_path_setting("postprocess_runtime", "")
            if runtime_edit:
                runtime_edit.setText("")
            if override:
                if str(getattr(self, "_onboardingLanguage", "en")).startswith("zh"):  # R36
                    self.appendLog(f"[Environment] 已清除 postprocess_runtime（本机无法运行它）：{override}")
                else:
                    self.appendLog(f"[Environment] Cleared postprocess_runtime (this macOS cannot run it): {override}")
        result = self._run_environment_dependency_check()
        if result is not None:
            self._show_environment_results_dialog(result)
        return True

    def _choose_model_assets_root(self) -> Optional[Path]:
        module = self._load_model_assets_module()
        configured = self._environment_dependency_path_kwargs().get("model_assets_dir")
        default_root = configured if isinstance(configured, Path) and str(configured) else module.configured_model_assets_root()
        selected = qt.QFileDialog.getExistingDirectory(
            slicer.util.mainWindow(),
            "Choose SlicerDSpace model asset root",
            default_root.expanduser().as_posix(),
        )
        selected_text = str(selected or "").strip()
        if not selected_text:
            return None
        asset_root = Path(selected_text).expanduser().resolve()
        self._save_environment_path_setting("model_assets_dir", asset_root.as_posix())
        line_edit = (getattr(self, "_environmentPathLineEdits", {}) or {}).get("model_assets_dir")
        if line_edit:
            line_edit.setText(asset_root.as_posix())
        self._set_model_assets_status_text(f"Model asset root selected: {asset_root}")
        return asset_root

    def _install_model_assets_from_environment_dialog(
        self, *, profile: str | tuple[str, ...] = "core", prompt_for_root: bool = False, on_complete=None,
    ) -> bool:
        from shared.ui_setup_jobs import start_setup_job
        if getattr(self, "_setupJob", None) or getattr(self, "_pipelineActive", False):
            slicer.util.infoDisplay("Wait for the current job or cancel it before changing setup.", parent=self.parent)
            return False
        if prompt_for_root:
            asset_root = self._choose_model_assets_root()
            if asset_root is None:
                return False
        else:
            module = self._load_model_assets_module()
            configured = self._environment_dependency_path_kwargs().get("model_assets_dir")
            asset_root = Path(configured or module.configured_model_assets_root()).expanduser().resolve()
        script = Path(__file__).resolve().parents[1] / "scripts" / "download_model_assets.py"
        program, prefix = self._slicer_launcher_program(), ["--launch", "PythonSlicer"]
        profiles = (profile,) if isinstance(profile, str) else tuple(dict.fromkeys(profile))
        commands = [(program, [*prefix, "-u", str(script), "--profile", selected,
                              "--asset-root", str(asset_root), "--source", "url",
                              "--source-id", "slicerdsurfer_models_release"], {}) for selected in profiles]

        def done(status, details, log_path):
            if status == "completed":
                self._save_environment_path_setting("model_assets_dir", str(asset_root))
                edit = (getattr(self, "_environmentPathLineEdits", {}) or {}).get("model_assets_dir")
                if edit is not None:
                    edit.setText(str(asset_root))
            message = ("Model assets downloaded and checksum-verified." if status == "completed" else
                       "Download stopped; partial files are retained for retry." if status == "cancelled" else
                       "Download or checksum verification failed.")
            self._set_model_assets_status_text(message + " " + str(asset_root))
            self._setStatus("ready" if status == "completed" else "warning", message)
            self._lastEnvironmentResult = None
            self._lastEnvironmentSignature = None
            if status == "failed":
                self._show_actionable_error(
                    title="Model asset setup failed", what=message,
                    why="Network, file permissions or checksum validation may have failed.",
                    next_step="Inspect the install log and retry using the same asset directory.",
                    auto_fix="Partial downloads are retained; no scientific outputs were modified.",
                    details=details + "\\nLog: " + str(log_path))
            if on_complete:
                on_complete(status == "completed", message)
            if (
                getattr(self, "_runState", None) == "setup"
                and not self._pipelineActive
                and getattr(self, "_setupJob", None) is None
            ):
                set_run_state(
                    self,
                    "idle" if status == "completed" else ("cancelled" if status == "cancelled" else "failed"),
                )
        zh = getattr(self, "_onboardingLanguage", "en").startswith("zh")
        set_run_state(self, "setup")
        set_live_stage_text(self, "正在下载并校验模型资源…" if zh else "Downloading and verifying model assets…")
        started = start_setup_job(self, "Download and verify model assets", commands, done)
        if not started and getattr(self, "_runState", None) == "setup" and not self._pipelineActive:
            set_run_state(self, "idle")
        return started

    def _set_selection_controls_enabled(self, enabled: bool) -> None:
        checkbox_names = (
            "targetPreprocessingCheckBox",
            "targetSegmentationCheckBox",
            "targetParcellationCheckBox",
            "targetSurfaceCheckBox",
            "targetSurfacePostprocessCheckBox",
            "targetMicrostructureCheckBox",
            "targetTractographyCheckBox",
            "targetBundlesCheckBox",
            "targetConnectomeCheckBox",
        )
        for name in checkbox_names:
            cb = getattr(self.ui, name, None)
            if cb is not None:
                cb.enabled = enabled
        for button in getattr(self, "_algorithmButtons", {}).values():
            button.enabled = enabled
        anatomical_row = getattr(self, "_anatomicalPriorsRow", None)
        if isinstance(anatomical_row, tuple) and len(anatomical_row) == 5:
            for control in (anatomical_row[2], anatomical_row[4]):
                control.enabled = enabled
        device_combo = getattr(self.ui, "unifiedTorchDeviceComboBox", None) or getattr(self, "_computeDeviceComboBox", None)
        if device_combo is not None:
            device_combo.enabled = enabled

    def _setPipelineActive(self, active: bool, *, preserve_status: bool = False) -> None:
        self._pipelineActive = active
        if getattr(self, '_experimentWidgets', None):
            for key in ('enabled', 'scope', 'root', 'jobs', 'options', 'variants', 'preview', 'export'):
                self._experimentWidgets[key].enabled = not active
        controls_enabled = (
            not active
            and not getattr(self, "_selectedSetupActive", False)
            and not getattr(self, "_inputImportPending", False)
        )
        self._set_selection_controls_enabled(controls_enabled)
        self._refresh_run_button_state()
        if (
            not active
            and getattr(self, "_setupJob", None) is None
            and not getattr(self, "_selectedSetupActive", False)
            and not getattr(self, "_inputImportPending", False)
            and getattr(self, "_runState", None) in ("preflight", "setup")
        ):
            set_run_state(self, "idle")
        if active:
            if hasattr(self.ui, "applyButton"):
                self.ui.applyButton.enabled = False
            if hasattr(self.ui, "runSelectedButton"):
                self.ui.runSelectedButton.enabled = False
            if hasattr(self.ui, "validateButton"):
                self.ui.validateButton.enabled = False
            if getattr(self, "_cancelRunButton", None):
                self._cancelRunButton.enabled = True
                self._cancelRunButton.visible = True
            self._setStatus("running", "Running pipeline...")
            self._lastStatusMessage = "Running pipeline..."
        else:
            self._refresh_run_button_state()
            self.validateInputs(manual=False, update_status=not preserve_status)
            if getattr(self, "_cancelRunButton", None):
                self._cancelRunButton.enabled = False
                self._cancelRunButton.visible = False
        queue_fit = getattr(self, "_queueCompactFit", None)
        if callable(queue_fit):
            queue_fit()
