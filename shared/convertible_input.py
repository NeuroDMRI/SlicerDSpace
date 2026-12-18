"""Automatic detection and transactional staging for raw NIfTI and NRRD inputs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Optional

from shared.dicom_input import RECEIPT as DICOM_RECEIPT


REQUIRED = ("data.nii.gz", "bvals", "bvecs")
RECEIPT = "auto_convertible_import.json"


def _strip_nifti_stem(path: Path) -> str:
    name = path.name
    if name.lower().endswith(".nii.gz"):
        return name[:-7]
    return path.stem


def _matching_gradients(nifti_path: Path) -> tuple[Optional[Path], Optional[Path]]:
    folder = nifti_path.parent
    stem = _strip_nifti_stem(nifti_path)
    for bval_name, bvec_name in (
        (f"{stem}.bval", f"{stem}.bvec"),
        (f"{stem}.bvals", f"{stem}.bvecs"),
        ("bvals", "bvecs"),
    ):
        bval = folder / bval_name
        bvec = folder / bvec_name
        if bval.is_file() and bvec.is_file():
            return bval, bvec
    return None, None


def _matching_sidecars(nifti_path: Path) -> dict[str, Path]:
    folder = nifti_path.parent
    stem = _strip_nifti_stem(nifti_path)
    extra: dict[str, Path] = {}
    for json_name in (f"{stem}.json", "dwi.json", "data.json"):
        candidate = folder / json_name
        if candidate.is_file():
            extra["metadata_path"] = candidate
            break
    mask_candidates = [
        f"{stem}_mask.nii.gz",
        f"{stem}_brain_mask.nii.gz",
    ]
    if stem.lower().endswith("_dwi") and len(stem) > 4:
        prefix = stem[:-4]
        mask_candidates.extend([f"{prefix}_mask.nii.gz", f"{prefix}_brain_mask.nii.gz"])
    mask_candidates.append("nodif_brain_mask.nii.gz")
    for mask_name in mask_candidates:
        for name in (mask_name, mask_name.removesuffix(".gz")):
            candidate = folder / name
            if candidate.is_file() and candidate.resolve() != nifti_path.resolve():
                extra["mask_path"] = candidate
                return extra
    return extra


def find_convertible_input(path: Path) -> Optional[tuple[str, Path, Path, dict[str, Path]]]:
    """Return ``(kind, source_file, subject_root, extra_paths)`` if convertible."""

    resolved = Path(path).expanduser().resolve()
    if resolved.is_file():
        lower = resolved.name.lower()
        if lower.endswith((".nrrd", ".nhdr")):
            return ("nrrd", resolved, resolved.parent, _matching_sidecars(resolved))
        if lower.endswith((".nii", ".nii.gz")):
            if resolved.parent.name == "input" and all((resolved.parent / f).is_file() for f in REQUIRED):
                return None
            bval, bvec = _matching_gradients(resolved)
            if bval is not None and bvec is not None:
                extra = {"bval_path": bval, "bvec_path": bvec, **_matching_sidecars(resolved)}
                return ("nifti", resolved, resolved.parent, extra)
        return None

    if not resolved.is_dir():
        return None
    if (
        (resolved / "input").is_dir()
        and all((resolved / "input" / f).is_file() for f in REQUIRED)
        and not (resolved / "input" / RECEIPT).is_file()
    ):
        return None

    if all((resolved / f).is_file() for f in REQUIRED):
        source = resolved / "data.nii.gz"
        extra = {
            "bval_path": resolved / "bvals",
            "bvec_path": resolved / "bvecs",
            **_matching_sidecars(source),
        }
        return ("nifti", source, resolved, extra)

    nifti_candidates: list[tuple[Path, Path, Path]] = []
    try:
        entries = sorted(resolved.iterdir())
    except OSError:
        return None

    for child in entries:
        if not child.is_file() or child.is_symlink():
            continue
        lower = child.name.lower()
        if "mask" in lower:
            continue
        if lower.endswith((".nii", ".nii.gz")):
            bval, bvec = _matching_gradients(child)
            if bval is not None and bvec is not None:
                nifti_candidates.append((child, bval, bvec))
    if len(nifti_candidates) == 1:
        source, bval, bvec = nifti_candidates[0]
        extra = {"bval_path": bval, "bvec_path": bvec, **_matching_sidecars(source)}
        return ("nifti", source, resolved, extra)

    nrrd_candidates = [
        child
        for child in entries
        if child.is_file()
        and not child.is_symlink()
        and child.name.lower().endswith((".nrrd", ".nhdr"))
        and "mask" not in child.name.lower()
    ]
    if len(nrrd_candidates) == 1:
        return ("nrrd", nrrd_candidates[0], resolved, _matching_sidecars(nrrd_candidates[0]))
    return None


def _source_signature(source: Path, extra: dict[str, Path]) -> dict[str, Any]:
    tracked = {"source": source, **extra}
    records: dict[str, Any] = {}
    for key, item in tracked.items():
        stat = item.stat()
        records[key] = {
            "path": item.resolve().as_posix(),
            "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
        }
    from shared.input_import import _nhdr_data_file, _path_signature

    data_file = _nhdr_data_file(source)  # R29: an edited data file under the same NHDR header is another input state
    if data_file is not None and (raw := _path_signature(data_file)) is not None:
        records["raw"] = raw
    if source.suffix.lower() in (".nrrd", ".nhdr") and "metadata_path" in extra:
        records["metadata_path"] = _path_signature(extra["metadata_path"], hash_contents=True)
    return records


def _legacy_receipt_without_raw(saved: Any, current: dict[str, Any]) -> bool:
    """R29: a receipt made before NHDR data files were signed matches once (the header's own data file is the only
    one that ``_source_signature`` signs), and ``prepare_convertible_root`` then upgrades it."""
    return (isinstance(saved, dict) and "raw" in current and "raw" not in saved
            and {key: value for key, value in current.items() if key != "raw"} == saved)


def _receipt_matches(found: tuple[str, Path, Path, dict[str, Path]], dest_root: Path, *, upgrade: bool = False) -> bool:
    """True when ``<dest_root>/input`` holds the import of ``found`` that its receipt records (no re-import needed).

    ``upgrade`` rewrites an old receipt without the ``raw`` signature once it has matched."""

    kind, source_file, _, extra = found
    input_dir = dest_root / "input"
    receipt_path = input_dir / RECEIPT
    if not (
        input_dir.is_dir()
        and all((input_dir / f).is_file() for f in REQUIRED)
        and receipt_path.is_file()
    ):
        return False
    try:
        saved = json.loads(receipt_path.read_text(encoding="utf-8"))
        current = _source_signature(source_file, extra)
        legacy = _legacy_receipt_without_raw(saved.get("signature"), current)
        from shared.input_import import _cached_mask_matches, _readable_mask_header

        if saved.get("kind") == kind and (saved.get("signature") == current or legacy):
            if "mask_path" in extra:
                mask_ok = (_cached_mask_matches(input_dir, extra["mask_path"]) if upgrade
                           else _readable_mask_header(input_dir / "nodif_brain_mask.nii.gz"))
                if not mask_ok:
                    return False
            if kind == "nrrd":
                # Gradient frame (batch 2): bvecs imported before the fix from an oblique NRRD are imported again.
                from shared.input_import import _canonical_targets, _nrrd_import_gradients_current, _nrrd_metadata_current

                if not _nrrd_metadata_current(input_dir, current.get("metadata_path")):
                    return False
                if not _nrrd_import_gradients_current(source_file, _canonical_targets(dest_root)):
                    return False
            if legacy and upgrade:
                receipt_path.write_text(json.dumps({"kind": kind, "signature": current}, indent=2) + "\n",
                                        encoding="utf-8")
            return True
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return False


def convertible_receipt_is_current(path: Path, workspace: Optional[Path] = None) -> bool:
    """R17: True when ``path`` is a convertible source whose import in ``workspace`` (default: the source's own
    subject root) is current, i.e. ``prepare_convertible_root`` would return without converting again."""

    found = find_convertible_input(path)
    if found is None:
        return False
    dest_root = Path(workspace).expanduser().resolve() if workspace is not None else found[2]
    return _receipt_matches(found, dest_root)


def prepare_convertible_root(
    path: Path,
    subject_id: str,
    *,
    dwiconvert: Optional[Path] = None,
    mrconvert: Optional[Path] = None,
    log: Optional[Callable[[str], None]] = None,
    target_root: Optional[Path] = None,
) -> Path:
    """Normalize a raw NIfTI or NRRD file/folder into ``<subject_root>/input`` if needed."""

    resolved = Path(path).expanduser().resolve()
    found = find_convertible_input(resolved)
    if found is None:
        return resolved if resolved.is_dir() else resolved.parent

    kind, source_file, subject_root, extra = found
    dest_root = Path(target_root).expanduser().resolve() if target_root is not None else subject_root
    input_dir = dest_root / "input"
    if (input_dir / DICOM_RECEIPT).exists():
        raise FileExistsError("This workspace already contains a DICOM import; choose a different output workspace")
    receipt_path = input_dir / RECEIPT
    signature = _source_signature(source_file, extra)
    if _receipt_matches(found, dest_root, upgrade=True):
        return dest_root

    from shared.input_import import InputImportConfig, prepare_inputs

    if log:
        log(f"[Input] Preparing {kind.upper()} input '{source_file.name}' into {input_dir}")
    prepare_inputs(
        InputImportConfig(
            source=source_file,
            subject_root=dest_root,
            subject_id=subject_id,
            source_kind=kind,  # type: ignore[arg-type]
            dwiconvert_executable=dwiconvert,
            mrconvert_executable=mrconvert,
            force=True,
            **extra,
        )
    )
    receipt_path.write_text(
        json.dumps({"kind": kind, "signature": signature}, indent=2) + "\n",
        encoding="utf-8",
    )
    return dest_root
