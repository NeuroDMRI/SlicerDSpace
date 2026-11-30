"""Concise human-readable QC text summaries under ``outputs/06_qc/``."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import json
from pathlib import Path
from typing import Any, Optional


_SKIP_QC_STATUSES = frozenset({"planned", "will_run", "blocked"})
_NOISY_SCALAR_KEYS = frozenset(
    {
        "schema",
        "kind",
        "version",
        "created_at",
        "started_at",
        "ended_at",
        "subject_id",
        "run_name",
        "status",
        "reason",
        "reason_category",
        "task_name",
        "reused",
        "runtime_seconds",
        "elapsed_seconds",
        "human_review",
    }
)
_NESTED_SUMMARY_KEYS = (
    "output_summary",
    "scientific_output_summary",
    "eligibility",
    "five_tt_stats",
    "bundle_assessment",
    "anatomical_prior_status",
    "tract_sampling",
    "sampling_screen",
)

QC_TASK_SUBPATHS: dict[str, Path] = {
    "preprocessing.dwi": Path("00_preprocessing.txt"),
    "segmentation.ddseg": Path("01_anatomical_priors/tissue_segmentation.txt"),
    "parcellation.ddparcel": Path("01_anatomical_priors/brain_parcellation.txt"),
    "surface.ddsurfer": Path("01_anatomical_priors/cortical_surface.txt"),
    "surface.ddsurfer_postprocess": Path("01_anatomical_priors/surface_morphometry.txt"),
    "microstructure.dti": Path("02_microstructure/diffusion_tensor.txt"),
    "microstructure.freewater": Path("02_microstructure/free_water.txt"),
    "microstructure.ifw": Path("02_microstructure/interstitial_free_water.txt"),
    "microstructure.noddi": Path("02_microstructure/neurite_microstructure.txt"),
    "microstructure.dki": Path("02_microstructure/diffusion_kurtosis.txt"),
    "tractography.dti_det": Path("03_tractography/single_tensor_tractography.txt"),
    "tractography.ukf": Path("03_tractography/multi_tensor_tractography.txt"),
    "tractography.csd_act": Path("03_tractography/anatomically_constrained_tractography.txt"),
    "tractography.act": Path("03_tractography/anatomically_constrained_tractography.txt"),
    "tractography.saf": Path("03_tractography/short_association_fibers.txt"),
    "bundles.wmql": Path("04_bundles/query_bundle_extraction.txt"),
    "bundles.wma": Path("04_bundles/fiber_clustering.txt"),
    "bundles.tractcloud": Path("04_bundles/bundle_identification.txt"),
    "connectome.streamline_count": Path("05_connectome/streamline_count.txt"),
    "connectome.sift2_weighted": Path("05_connectome/sift2_weighted.txt"),
}

QC_TASK_TITLES: dict[str, str] = {
    "preprocessing.dwi": "00 Preprocessing (DWI Preprocessing)",
    "segmentation.ddseg": "01 Anatomical Priors — Tissue Segmentation",
    "parcellation.ddparcel": "01 Anatomical Priors — Brain Parcellation",
    "surface.ddsurfer": "01 Anatomical Priors — Cortical Surface",
    "surface.ddsurfer_postprocess": "01 Anatomical Priors — Surface Morphometry",
    "microstructure.dti": "02 Microstructure — Diffusion Tensor (DTI)",
    "microstructure.freewater": "02 Microstructure — Free-Water Elimination",
    "microstructure.ifw": "02 Microstructure — Interstitial Free Water",
    "microstructure.noddi": "02 Microstructure — Neurite Microstructure (NODDI)",
    "microstructure.dki": "02 Microstructure — Diffusion Kurtosis (DKI)",
    "tractography.dti_det": "03 Tractography — Single-Tensor Deterministic",
    "tractography.ukf": "03 Tractography — Multi-Tensor Unscented Kalman Filter",
    "tractography.csd_act": "03 Tractography — Anatomically Constrained (CSD-ACT)",
    "tractography.act": "03 Tractography — Anatomically Constrained (ACT)",
    "tractography.saf": "03 Tractography — Short Association Fibers",
    "bundles.wmql": "04 Bundles — Query Bundle Extraction (WMQL)",
    "bundles.wma": "04 Bundles — Fiber Clustering (WMA)",
    "bundles.tractcloud": "04 Bundles — Bundle Identification (TractCloud)",
    "connectome.streamline_count": "05 Connectome — Streamline Count",
    "connectome.sift2_weighted": "05 Connectome — SIFT2-Weighted",
}


def qc_summary_path_for_task(qc_root: Path, task_name: str, source: Optional[str] = None) -> Optional[Path]:
    """Return the canonical ``06_qc`` text file path for an orchestrator task.

    R103: a connectome or bundle product published under a tracking-source folder gets one text per source
    (``05_connectome/<source>/<product>.txt`` and ``04_bundles/<product>/<source>.txt``), mirroring the published
    tree, so a later tracking variant no longer replaces an earlier one. Without a source the old path is kept.
    """

    rel = QC_TASK_SUBPATHS.get(task_name)
    source = str(source or "").strip()
    if source:
        if task_name.startswith("connectome."):
            product = rel.stem if rel is not None else task_name.split(".", 1)[1].strip()
            if product:
                return qc_root / "05_connectome" / source / f"{product}.txt"
        elif task_name.startswith("bundles.") and rel is not None:
            return qc_root / "04_bundles" / rel.stem / f"{source}.txt"
    if rel is not None:
        return qc_root / rel
    if task_name.startswith("connectome."):
        suffix = task_name.split(".", 1)[1].strip()
        if suffix:
            return qc_root / "05_connectome" / f"{suffix}.txt"
    return None


def published_source_for_task(task_name: str, outputs: Any) -> Optional[str]:
    """Tracking-source folder a connectome/bundle task published into, read from its output paths.

    ``05_connectome/<source>/<file>`` or ``04_bundles/<product>/<source>[/...]``; ``None`` for a flat legacy path.
    """

    if not isinstance(outputs, Mapping):
        return None
    if task_name.startswith("connectome."):
        anchor, skip = "05_connectome", 0
    elif task_name.startswith("bundles.") and task_name in QC_TASK_SUBPATHS:
        anchor, skip = "04_bundles", 1
    else:
        return None
    values = list(outputs.values())
    if skip == 0:
        # R103: the published matrix names the source folder; read it before the other paths.
        values = [outputs.get(key) for key in ("matrix_path", "matrix")] + values
    for value in values:
        if value is None or not str(value).strip():
            continue
        parts = Path(str(value)).parts
        for idx in range(len(parts) - 1, -1, -1):
            if parts[idx] != anchor:
                continue
            # R103: ``cache/stages/05_connectome/<run_name>/...`` is the stage cache; its run name is no source.
            if idx > 0 and parts[idx - 1] == "stages":
                continue
            tail = parts[idx + 1:]
            if skip and (not tail or tail[0] != QC_TASK_SUBPATHS[task_name].stem):
                continue
            tail = tail[skip:]
            # A source folder, not a file of the old flat layout; a connectome file needs a name after the folder.
            if len(tail) >= (2 if skip == 0 else 1) and tail[0] and "." not in tail[0]:
                return tail[0]
    return None


def _task_attr(task: Any, key: str, default: Any = None) -> Any:
    if isinstance(task, Mapping):
        return task.get(key, default)
    return getattr(task, key, default)


def _format_scalar(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return f"{value:.4g}"
    if isinstance(value, str):
        text = value.strip()
        if not text or len(text) > 160:
            return None
        return text
    return None


def _read_qc_json(qc_path: Any) -> dict[str, Any]:
    if not qc_path:
        return {}
    path = Path(qc_path)
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _extract_qc_metrics(payload: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    metrics: list[str] = []
    warnings: list[str] = []

    checks = payload.get("checks")
    if isinstance(checks, Mapping) and checks:
        passed = sum(1 for val in checks.values() if val is True)
        failed_names = [str(name) for name, val in checks.items() if val is False]
        metrics.append(f"checks_passed: {passed}/{len(checks)}")
        if failed_names:
            metrics.append("failed_checks: " + ", ".join(failed_names[:10]))

    for key, value in payload.items():
        if key in _NOISY_SCALAR_KEYS or key in {"checks", "warnings", "scientific_warnings", "sampling_warnings", "error"}:
            continue
        formatted = _format_scalar(value)
        if formatted is not None:
            metrics.append(f"{key}: {formatted}")

    for section_key in _NESTED_SUMMARY_KEYS:
        section = payload.get(section_key)
        if not isinstance(section, Mapping):
            continue
        for sub_key, sub_val in section.items():
            formatted = _format_scalar(sub_val)
            if formatted is not None:
                metrics.append(f"{section_key}.{sub_key}: {formatted}")

    for warn_key in ("error", "warnings", "scientific_warnings", "sampling_warnings"):
        item = payload.get(warn_key)
        if isinstance(item, str) and item.strip():
            warnings.append(f"{warn_key}: {item.strip()}")
        elif isinstance(item, (list, tuple)):
            for entry in item[:10]:
                text = str(entry).strip()
                if text:
                    warnings.append(f"{warn_key}: {text}")

    return metrics[:24], warnings[:10]


def _is_inside_dir(candidate: Path, parent: Path) -> bool:
    try:
        candidate.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _display_path(raw: str, subject_root: Optional[Path]) -> str:
    candidate = Path(raw)
    if subject_root is not None:
        try:
            return candidate.relative_to(subject_root).as_posix()
        except ValueError:
            try:
                return candidate.resolve().relative_to(subject_root.resolve()).as_posix()
            except ValueError:
                pass
    return raw


def format_task_qc_text(
    task: Any,
    *,
    subject_id: str,
    run_name: Optional[str] = None,
    subject_root: Optional[Path] = None,
    cache_root: Optional[Path] = None,
) -> str:
    """Format a concise plain-text QC summary for one executed/reused task."""

    task_name = str(_task_attr(task, "name", "") or "").strip()
    status = str(_task_attr(task, "status", "") or "").strip()
    reason = str(_task_attr(task, "reason", "") or "").strip()
    runtime = _task_attr(task, "runtime_seconds")
    regional_stats = str(_task_attr(task, "regional_statistics", "") or "").strip()
    qc_path = _task_attr(task, "qc_path")
    outputs = _task_attr(task, "outputs") or {}

    title = QC_TASK_TITLES.get(task_name, task_name)
    lines = [
        f"Task: {title} ({task_name})",
        f"Subject: {subject_id}",
    ]
    if run_name:
        lines.append(f"Run: {run_name}")
    lines.append(f"Status: {status}")
    if reason:
        lines.append(f"Note: {reason}")
    if runtime is not None:
        try:
            lines.append(f"Runtime: {float(runtime):.2f} s")
        except (TypeError, ValueError):
            pass
    if regional_stats:
        lines.append(f"Regional statistics: {regional_stats}")

    qc_payload = _read_qc_json(qc_path)
    metrics, warnings = _extract_qc_metrics(qc_payload)
    if metrics:
        lines.append("")
        lines.append("QC metrics:")
        lines.extend(f"  - {item}" for item in metrics)
    if warnings:
        lines.append("")
        lines.append("Warnings / errors:")
        lines.extend(f"  - {item}" for item in warnings)

    if isinstance(outputs, Mapping):
        output_lines: list[str] = []
        for key, value in outputs.items():
            if value is None:
                continue
            text = str(value).strip()
            if not text:
                continue
            displayed = _display_path(text, subject_root)
            rel_parts = Path(displayed).parts
            in_cache = (rel_parts and rel_parts[0] == "cache") or (
                subject_root is not None and _is_inside_dir(Path(text), subject_root / "cache")
            ) or (
                cache_root is not None and _is_inside_dir(Path(text), cache_root)
            )
            if in_cache:
                continue
            output_lines.append(f"  - {key}: {displayed}")
        if output_lines:
            lines.append("")
            lines.append("Outputs:")
            lines.extend(output_lines)

    return "\n".join(lines).rstrip() + "\n"


def write_qc_text_summaries(
    qc_root: Path,
    tasks: Iterable[Any],
    *,
    subject_id: str,
    run_name: Optional[str] = None,
    subject_root: Optional[Path] = None,
    cache_root: Optional[Path] = None,
    all_paths: Optional[dict[str, list[Path]]] = None,
) -> dict[str, Path]:
    """Write concise ``.txt`` QC summaries for all executed or reused tasks.

    The returned map keeps one path per task name (the first one written). P2-R103a: a task that ran for several
    tracking sources writes one text per source; pass ``all_paths`` to receive every path per task name.
    """

    effective_cache_root = cache_root
    if effective_cache_root is None:
        for candidate in (qc_root.parent.parent / "cache", qc_root.parent / "cache"):
            if candidate.is_dir():
                effective_cache_root = candidate
                break

    written: dict[str, Path] = {}
    for task in tasks:
        task_name = str(_task_attr(task, "name", "") or "").strip()
        status = str(_task_attr(task, "status", "") or "").strip().lower()
        if not task_name or status in _SKIP_QC_STATUSES:
            continue
        target_path = qc_summary_path_for_task(
            qc_root, task_name, published_source_for_task(task_name, _task_attr(task, "outputs"))
        )
        if target_path is None:
            continue
        content = format_task_qc_text(
            task,
            subject_id=subject_id,
            run_name=run_name,
            subject_root=subject_root,
            cache_root=effective_cache_root,
        )
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_text(content, encoding="utf-8")
        written.setdefault(task_name, target_path)
        if all_paths is not None:
            paths = all_paths.setdefault(task_name, [])
            if target_path not in paths:
                paths.append(target_path)
    return written
