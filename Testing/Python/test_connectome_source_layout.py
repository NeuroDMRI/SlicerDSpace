"""Batch 2 (Results show every finished result): one published connectome folder per tractography source.

Before this change every tracking variant published ``outputs/05_connectome/<subject>_streamline_count.csv`` (and the
nodes, SIFT2 and node-parcellation files) at one fixed path, so a later variant replaced the earlier variant's files and
both task records pointed to the same file. Now each variant publishes into ``outputs/05_connectome/<source>/`` (also
with one tracking), with ``<source>`` the same id the bundle folders use. Old flat files stay where they are.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import test_product_orchestrator as T  # fixture helpers only (a module object; its tests do not run twice)

from shared.io_layout import (
    _migrate_qc_from_stage_caches,
    archive_development_outputs,
    materialize_canonical_output_tree,
    migrate_subject_output_tree,
    subject_layout,
)
from shared.orchestrator import (
    ProductOrchestratorConfig,
    _publish_connectome_outputs,
    _run_stage_dirs,
    run_subject_products,
)

SID = "100307"
CSD_LIKE = ("csd_act", "saf")  # the SAF child tracks with CSD/ACT in its own run folders


def _write_subject(root: Path) -> Path:
    """Raw subject plus a parcellation; returns the parcellation path."""

    T._write_valid_raw_subject(root, shape=(2, 2, 2), affine=T.UNAFFECTED_AFFINE)
    layout = subject_layout(root)
    parcel_dir = layout.stage_cache("01_anatomical_priors/brain_parcellation")
    parcel_dir.mkdir(parents=True, exist_ok=True)
    parcel = parcel_dir / f"{SID}-DDSurfer-wmparc.nii.gz"
    T._write_test_volume(parcel, affine=T.UNAFFECTED_AFFINE)
    return parcel


def _write_tracking(root: Path, run_name: str, backend: str) -> dict:
    """A finished tracking stage for ``backend`` in ``run_name``; returns the stage dirs plus tractogram and weights."""

    layout = subject_layout(root)
    dirs = dict(_run_stage_dirs(layout, run_name, root))
    if backend in CSD_LIKE:
        tract = dirs["tractogram_dir"] / f"{SID}_csd_act_ifod2.tck"
        for path in (tract, tract.with_suffix(".trk")):
            T._write_test_tractogram(path)
        tract.with_suffix(".vtk").write_text("# vtk\n", encoding="utf-8")
        weights = dirs["tractogram_dir"] / f"{SID}_csd_act_ifod2_sift2_weights.txt"
        weights.write_text("1.0\n", encoding="utf-8")
        dirs["csd_dir"].mkdir(parents=True, exist_ok=True)
        (dirs["csd_dir"] / "csd_act_manifest.json").write_text(
            json.dumps({
                "status": "completed",
                "parameters": {"use_sift2": True},
                "outputs": {"tractogram": tract.as_posix(), "sift2_weights": weights.as_posix()},
            }) + "\n",
            encoding="utf-8",
        )
        (dirs["csd_dir"] / "csd_act_qc.json").write_text(
            json.dumps({
                "status": "completed",
                "scientific_output_summary": {
                    "tck": {"file": T._file_record(tract), "streamline_count": 1},
                    "sift2": {
                        "file": T._file_record(weights),
                        "weight_count": 1,
                        "all_finite": True,
                        "all_nonnegative": True,
                    },
                },
            }) + "\n",
            encoding="utf-8",
        )
    else:
        tract = dirs["dti_tractogram_dir"] / f"{SID}-dti-deterministic.trk"
        T._write_test_tractogram(tract)
        weights = None
        (dirs["dti_tractogram_dir"] / f"{SID}-dti-deterministic_qc.json").write_text('{"status": "completed"}\n')
        (dirs["dti_tractogram_dir"] / f"{SID}-dti-deterministic_manifest.json").write_text("{}\n")
    dirs["tractogram"] = tract
    dirs["weights"] = weights
    return dirs


def _write_connectome_stage(dirs: dict, parcel: Path, backend: str) -> None:
    """Finished connectome stage files whose content names ``backend`` (as the resume check needs them)."""

    qc = '{"status": "completed", "node_count": 2, "edge_count": 1}\n'
    cdir = dirs["connectome_dir"]
    cdir.mkdir(parents=True, exist_ok=True)
    deps = {"tractography": T._file_record(dirs["tractogram"]), "ddparcel_parcellation": T._file_record(parcel)}
    (cdir / f"{SID}-connectome-streamline_count_qc.json").write_text(qc)
    (cdir / f"{SID}-connectome-streamline_count_manifest.json").write_text(json.dumps({"dependencies": deps}) + "\n")
    (cdir / f"{SID}-connectome-streamline_count.csv").write_text(
        f"source_node,target_node,streamline_count\n10,20,1\n#FROM_{backend}\n")
    (cdir / f"{SID}-connectome-nodes.tsv").write_text(f"node_id\tlabel\tname\n10\t10\tLeft_{backend}\n20\t20\tRight\n")
    (cdir / f"{SID}-connectome-node-parcellation.nii.gz").write_text(f"parcellation FROM {backend}\n")
    if backend in CSD_LIKE:
        sdir = dirs["sift2_connectome_dir"]
        sdir.mkdir(parents=True, exist_ok=True)
        stem = f"{SID}-connectome-sift2_weighted_streamline_count"
        (sdir / f"{stem}_qc.json").write_text(qc)
        (sdir / f"{stem}.csv").write_text(
            f"source_node,target_node,sift2_weighted_streamline_count\n10,20,1.5\n#FROM_{backend}_sift2\n")
        (sdir / f"{SID}-connectome-nodes.tsv").write_text(
            f"node_id\tlabel\tname\n10\t10\tLeft_{backend}_sift2\n20\t20\tRight\n")
        (sdir / f"{stem}_manifest.json").write_text(json.dumps({"dependencies": {
            **deps, "sift2_weights": T._file_record(dirs["weights"])}}) + "\n")


def _run(root: Path, run_name: str, tracking: str, *, run_connectome=None, **extra):
    """Run the orchestrator (resume, execute) with the tracking stages reported finished.

    ``run_connectome`` defaults to a function that fails the test: a finished connectome must not be computed again.
    """

    def must_not_run(*args, **kwargs):
        raise AssertionError("the connectome must not be computed again")

    config = ProductOrchestratorConfig(subject_id=SID, subject_root=root, targets=("tractography", "connectome"),
                                       run_name=run_name, tractography_backend=tracking, connectome_backend="python",
                                       execute=True, resume=True, **extra)
    with mock.patch("shared.orchestrator._csd_act_complete", return_value=True), \
            mock.patch("shared.orchestrator._dti_tracking_frame_current", return_value=True), \
            mock.patch("shared.orchestrator._segmentation_complete", return_value=True), \
            mock.patch("shared.orchestrator._publish_segmentation_outputs", return_value={}), \
            mock.patch("connectome.run_connectome", side_effect=run_connectome or must_not_run), \
            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        result = run_subject_products(config)
    return json.loads(Path(result.run_manifest_path).read_text(encoding="utf-8"))


def _connectome_tasks(manifest: dict) -> dict:
    return {task["name"]: task for task in manifest.get("tasks", []) if task["name"].startswith("connectome.")}


def _flat_files(layout) -> list[str]:
    """Files directly in ``outputs/05_connectome`` (the old flat layout)."""

    if not layout.connectome.is_dir():
        return []
    return sorted(p.name for p in layout.connectome.iterdir() if p.is_file())


class _SubjectCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / SID
        self.parcel = _write_subject(self.root)
        self.layout = subject_layout(self.root)

    def _variants(self, run_name: str, backends) -> None:
        for backend in backends:
            dirs = _write_tracking(self.root, f"{run_name}__{backend}", backend)
            _write_connectome_stage(dirs, self.parcel, backend)


class TwoVariantTests(_SubjectCase):
    def test_b2_conn_two_variants_publish_into_their_own_source_folder(self) -> None:
        """(a) Reproduction: DTI and CSD/ACT variants no longer share one published matrix or nodes file."""

        self._variants("cmp", ("dti_det", "csd_act"))
        tasks = _connectome_tasks(_run(self.root, "cmp", "dti_det,csd_act"))
        first, second = tasks["connectome.streamline_count@dti_det"], tasks["connectome.streamline_count@csd_act"]
        self.assertEqual((first["status"], second["status"]), ("skipped", "skipped"))
        self.assertNotEqual(first["outputs"]["matrix_path"], second["outputs"]["matrix_path"])
        self.assertNotEqual(first["outputs"]["nodes_path"], second["outputs"]["nodes_path"])
        for backend, task in (("dti_det", first), ("csd_act", second)):
            matrix = Path(task["outputs"]["matrix_path"])
            self.assertEqual(matrix, self.layout.connectome / backend / f"{SID}_streamline_count.csv")
            self.assertIn(f"#FROM_{backend}\n", matrix.read_text(encoding="utf-8"))
            self.assertEqual(Path(task["outputs"]["nodes_path"]), self.layout.connectome / backend / f"{SID}_nodes.tsv")
            self.assertEqual(Path(task["outputs"]["node_parcellation_path"]),
                             self.layout.connectome / backend / f"{SID}_node_parcellation.nii.gz")
        self.assertIn("Left_dti_det", Path(first["outputs"]["nodes_path"]).read_text(encoding="utf-8"))
        sift2 = tasks["connectome.sift2_weighted@csd_act"]
        self.assertEqual(Path(sift2["outputs"]["matrix_path"]),
                         self.layout.connectome / "csd_act" / f"{SID}_sift2_weighted.csv")
        self.assertIn("#FROM_csd_act_sift2", Path(sift2["outputs"]["matrix_path"]).read_text(encoding="utf-8"))
        self.assertFalse((self.layout.connectome / f"{SID}_streamline_count.csv").exists())
        self.assertEqual(_flat_files(self.layout), [])

    def test_b2_conn_next_run_start_and_run_end_keep_the_source_folders(self) -> None:
        """(b) Start-of-run migration and end-of-run archive leave both source folders alone and add no flat file."""

        self._variants("cmp", ("dti_det", "csd_act"))
        _run(self.root, "cmp", "dti_det,csd_act")
        before = {p.relative_to(self.layout.connectome).as_posix(): p.read_bytes()
                  for p in self.layout.connectome.rglob("*") if p.is_file()}
        self.assertTrue(before)
        materialize_canonical_output_tree(self.root, archive_legacy=False)
        archive_development_outputs(self.root, current_run_name="cmp__csd_act", current_tractography_backend="csd_act",
                                    archive_alternate_tractograms=False)
        after = {p.relative_to(self.layout.connectome).as_posix(): p.read_bytes()
                 for p in self.layout.connectome.rglob("*") if p.is_file()}
        self.assertEqual(after, before)
        self.assertEqual(sorted(p.name for p in self.layout.connectome.iterdir()), ["csd_act", "dti_det"])
        self.assertEqual(_flat_files(self.layout), [])

    def test_b2_conn_saf_child_publishes_into_saf_next_to_csd_act(self) -> None:
        """(e) Flow test: the SAF child (CSD/ACT tracking in its own run) publishes into ``saf/``, not ``csd_act/``."""

        self._variants("cmp", ("csd_act", "saf"))
        tasks = _connectome_tasks(_run(self.root, "cmp", "csd_act,saf"))
        for backend in ("csd_act", "saf"):
            with self.subTest(backend=backend):
                matrix = Path(tasks[f"connectome.streamline_count@{backend}"]["outputs"]["matrix_path"])
                self.assertEqual(matrix, self.layout.connectome / backend / f"{SID}_streamline_count.csv")
                self.assertIn(f"#FROM_{backend}\n", matrix.read_text(encoding="utf-8"))
                sift2 = Path(tasks[f"connectome.sift2_weighted@{backend}"]["outputs"]["matrix_path"])
                self.assertEqual(sift2, self.layout.connectome / backend / f"{SID}_sift2_weighted.csv")
                self.assertIn(f"#FROM_{backend}_sift2", sift2.read_text(encoding="utf-8"))


class SingleTrackingTests(_SubjectCase):
    def test_b2_conn_one_tracking_publishes_into_its_source_folder_and_resume_does_not_recompute(self) -> None:
        """(c) One tracking still gets ``<source>/``; a resumed finished run publishes there again, no recompute."""

        dirs = _write_tracking(self.root, "single", "dti_det")
        _write_connectome_stage(dirs, self.parcel, "dti_det")
        expected = self.layout.connectome / "dti_det" / f"{SID}_streamline_count.csv"
        for attempt in ("first run", "resumed run"):
            with self.subTest(attempt=attempt):
                task = _connectome_tasks(_run(self.root, "single", "dti_det"))["connectome.streamline_count"]
                self.assertEqual((task["status"], task["reason"]), ("skipped", "completed outputs found"))
                self.assertEqual(Path(task["outputs"]["matrix_path"]), expected)
                self.assertEqual(Path(task["outputs"]["nodes_path"]), expected.with_name(f"{SID}_nodes.tsv"))
                self.assertIn("#FROM_dti_det", expected.read_text(encoding="utf-8"))
                self.assertEqual(_flat_files(self.layout), [])
        # The folder alone never makes a finished run compute again: the reuse check reads the stage files.
        expected.unlink()
        task = _connectome_tasks(_run(self.root, "single", "dti_det"))["connectome.streamline_count"]
        self.assertEqual(task["status"], "skipped")
        self.assertTrue(expected.is_file())

    def test_b2_conn_fresh_run_records_the_source_folder_paths(self) -> None:
        """Fresh-run branches (fiber count + SIFT2, and SIFT2 alone) publish into ``csd_act/`` too."""

        computed = []

        def fake_run_connectome(config, log=None):
            out = Path(config.output_dir)
            out.mkdir(parents=True, exist_ok=True)
            matrix = out / f"{SID}-connectome-{config.metric}.csv"
            matrix.write_text(f"computed {config.metric}\n", encoding="utf-8")
            nodes = out / f"{SID}-connectome-nodes.tsv"
            nodes.write_text("node_id\tlabel\tname\n10\t10\tLeft\n", encoding="utf-8")
            node_parcel = out / f"{SID}-connectome-node-parcellation.nii.gz"
            node_parcel.write_text(f"parcel {config.metric}\n", encoding="utf-8")
            computed.append(config.metric)
            return SimpleNamespace(subject_id=SID, output_dir=out, matrix_path=matrix, nodes_path=nodes,
                                   manifest_path=out / "m.json", qc_path=out / "q.json")

        _write_tracking(self.root, "fresh", "csd_act")
        for metrics, expected in ((None, {"connectome.streamline_count": "streamline_count",
                                          "connectome.sift2_weighted": "sift2_weighted"}),
                                  ("sift2", {"connectome.sift2_weighted": "sift2_weighted"})):
            with self.subTest(metrics=metrics):
                computed.clear()
                extra = {} if metrics is None else {"connectome_metrics": metrics}
                tasks = _connectome_tasks(_run(self.root, "fresh", "csd_act", run_connectome=fake_run_connectome,
                                               **extra))
                self.assertTrue(computed)
                self.assertEqual(set(tasks), set(expected))
                for name, short in expected.items():
                    self.assertEqual(tasks[name]["status"], "completed")
                    self.assertEqual(Path(tasks[name]["outputs"]["matrix_path"]),
                                     self.layout.connectome / "csd_act" / f"{SID}_{short}.csv")
                    self.assertEqual(Path(tasks[name]["outputs"]["nodes_path"]),
                                     self.layout.connectome / "csd_act" / f"{SID}_nodes.tsv")
                    self.assertEqual(Path(tasks[name]["outputs"]["node_parcellation_path"]),
                                     self.layout.connectome / "csd_act" / f"{SID}_node_parcellation.nii.gz")
                self.assertEqual(_flat_files(self.layout), [])

    def test_b2_conn_old_flat_files_stay_byte_identical(self) -> None:
        """(d) Results from before this layout are left in place: not moved, not deleted, not rewritten."""

        dirs = _write_tracking(self.root, "single", "dti_det")
        _write_connectome_stage(dirs, self.parcel, "dti_det")
        self.layout.connectome.mkdir(parents=True, exist_ok=True)
        old = {f"{SID}_streamline_count.csv": b"OLD FLAT MATRIX\n", f"{SID}_nodes.tsv": b"OLD FLAT NODES\n",
               f"{SID}_sift2_weighted.csv": b"OLD FLAT SIFT2\n"}
        for name, data in old.items():
            (self.layout.connectome / name).write_bytes(data)
        _run(self.root, "single", "dti_det")
        for name, data in old.items():
            self.assertEqual((self.layout.connectome / name).read_bytes(), data, name)
        self.assertIn("#FROM_dti_det",
                      (self.layout.connectome / "dti_det" / f"{SID}_streamline_count.csv").read_text(encoding="utf-8"))


class PublishFunctionTests(unittest.TestCase):
    def test_b2_conn_publish_needs_a_source(self) -> None:
        """(f) No silent flat publish: the source is required and must not be empty."""

        with tempfile.TemporaryDirectory() as tmp:
            layout = subject_layout(Path(tmp) / "S1")
            stage = Path(tmp) / "stage"
            stage.mkdir()
            (stage / "m.csv").write_text("m\n", encoding="utf-8")
            outputs = {"matrix_path": stage / "m.csv"}
            with self.assertRaises(TypeError):
                _publish_connectome_outputs("streamline_count", outputs, layout, "S1")
            for empty in ("", "  ", None):
                with self.subTest(source=empty), self.assertRaises(ValueError):
                    _publish_connectome_outputs("streamline_count", outputs, layout, "S1", source=empty)
            self.assertFalse(layout.connectome.exists() and any(layout.connectome.rglob("*")))
            published = _publish_connectome_outputs("streamline_count", outputs, layout, "S1", source="ukf")
            self.assertEqual(Path(published["matrix_path"]), layout.connectome / "ukf" / "S1_streamline_count.csv")


class PublishedSourceReaderTests(unittest.TestCase):
    def _result_in_stage_cache(self, root: Path, layout, run_name: str):
        from connectome.pipeline import ConnectomeResult

        stage = layout.stage_cache(f"05_connectome/{run_name}")
        stage.mkdir(parents=True)
        files = {name: stage / f"{SID}-connectome-{name}" for name in
                 ("streamline_count.csv", "nodes.tsv", "streamline_count_manifest.json", "streamline_count_qc.json")}
        for path in files.values():
            path.write_text("x\n", encoding="utf-8")
        return ConnectomeResult(
            subject_id=SID, output_dir=stage, matrix_path=files["streamline_count.csv"],
            nodes_path=files["nodes.tsv"], manifest_path=files["streamline_count_manifest.json"],
            qc_path=files["streamline_count_qc.json"], backend_status={}, executed=True)

    def test_r103_the_stage_cache_run_name_is_not_the_published_source(self) -> None:
        """R103: a path in cache/stages/05_connectome/<run_name>/ is not a source folder; the published matrix is."""

        from shared.orchestrator import _task_from_result
        from shared.qc_text_summary import published_source_for_task

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / SID
            layout = subject_layout(root)
            task = _task_from_result("connectome.streamline_count",
                                     self._result_in_stage_cache(root, layout, "Test1"))
            published = _publish_connectome_outputs(
                "streamline_count", dict(task.outputs), layout, SID, source="csd_act")
            self.assertEqual(published_source_for_task("connectome.streamline_count", published), "csd_act")
            # Even with the stage-cache paths first, the published matrix decides.
            reordered = {"output_dir": task.outputs["output_dir"], "manifest_path": task.outputs["manifest_path"],
                         "matrix_path": published["matrix_path"]}
            self.assertEqual(published_source_for_task("connectome.streamline_count", reordered), "csd_act")
            # A failed task keeps every path in the stage cache: the old flat layout, no source.
            failed = _task_from_result("connectome.streamline_count",
                                       self._result_in_stage_cache(root / "x", layout, "Test2"), status="failed")
            self.assertIsNone(published_source_for_task("connectome.streamline_count", failed.outputs))


class ArchiveAndMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / SID
        self.layout = subject_layout(self.root)

    def test_b2_conn_archive_spares_source_folders_and_still_archives_the_rest(self) -> None:
        """(g) Run end: the four source folders stay; unknown folders and root QC/manifest JSON still go to cache."""

        conn = self.layout.connectome
        sources = ("ukf", "csd_act", "dti_det", "saf")
        for source in sources:
            (conn / source).mkdir(parents=True)
            (conn / source / f"{SID}_streamline_count.csv").write_text(source, encoding="utf-8")
        (conn / "csd_act_mean_fa_check").mkdir()
        (conn / "csd_act_mean_fa_check" / "marker.txt").write_text("x", encoding="utf-8")
        (conn / f"{SID}-connectome-streamline_count_qc.json").write_text("{}", encoding="utf-8")
        (conn / f"{SID}-connectome-streamline_count_manifest.json").write_text("{}", encoding="utf-8")
        (conn / f"{SID}_streamline_count.csv").write_text("old flat", encoding="utf-8")

        moved = archive_development_outputs(self.root)

        legacy = self.layout.cache / "legacy_outputs" / "05_connectome"
        for source in sources:
            self.assertEqual((conn / source / f"{SID}_streamline_count.csv").read_text(encoding="utf-8"), source)
            self.assertFalse((legacy / source).exists())
        self.assertTrue((legacy / "csd_act_mean_fa_check" / "marker.txt").is_file())
        self.assertTrue((legacy / f"{SID}-connectome-streamline_count_qc.json").is_file())
        self.assertTrue((legacy / f"{SID}-connectome-streamline_count_manifest.json").is_file())
        self.assertEqual((conn / f"{SID}_streamline_count.csv").read_text(encoding="utf-8"), "old flat")
        self.assertEqual(len(moved), 3)

    def test_b2_conn_migration_publishes_flat_only_from_a_legacy_tree(self) -> None:
        """Rule 6: current stage caches never become flat files; a legacy 04_tractography tree still does."""

        stage = self.layout.stage_cache("05_connectome")
        current = stage / "r__ukf"
        (current / "mean_fa").mkdir(parents=True)
        (current / f"{SID}-connectome-streamline_count.csv").write_text("CURRENT", encoding="utf-8")
        (current / f"{SID}-connectome-nodes.tsv").write_text("CURRENT NODES", encoding="utf-8")
        (current / "mean_fa" / f"{SID}-connectome-mean_fa.csv").write_text("CURRENT FA", encoding="utf-8")
        published_ukf = self.layout.connectome / "ukf"
        published_ukf.mkdir(parents=True)
        (published_ukf / f"{SID}_sift2_weighted.csv").write_text("PUBLISHED UKF", encoding="utf-8")

        materialize_canonical_output_tree(self.root, archive_legacy=False)
        self.assertEqual(_flat_files(self.layout), [])

        legacy = self.root / "outputs" / "04_tractography" / "connectome" / "csd_act"
        legacy.mkdir(parents=True)
        (legacy / f"{SID}-connectome-streamline_count.csv").write_text("LEGACY", encoding="utf-8")
        old = time.time() - 1000
        os.utime(legacy / f"{SID}-connectome-streamline_count.csv", (old, old))
        migrate_subject_output_tree(self.root, clean_legacy=False)
        self.assertEqual((self.layout.connectome / f"{SID}_streamline_count.csv").read_text(encoding="utf-8"), "LEGACY")
        self.assertEqual(_flat_files(self.layout), [f"{SID}_streamline_count.csv"])
        self.assertEqual((published_ukf / f"{SID}_sift2_weighted.csv").read_text(encoding="utf-8"), "PUBLISHED UKF")

    def test_b2_conn_fix_f1_legacy_flat_publish_never_replaces_an_existing_flat_file(self) -> None:
        """Review F1 (rule 7): a legacy tree stays after ``clean_legacy=False``; its old matrices must not replace the
        flat files that an earlier run already published, and a legacy tree without a flat file still gets one."""

        legacy_root = self.root / "outputs" / "04_tractography" / "connectome"
        legacy = legacy_root / "csd_act"
        legacy_fa = legacy_root / "csd_act_mean_fa"
        legacy.mkdir(parents=True)
        legacy_fa.mkdir(parents=True)
        legacy_files = {
            legacy / f"{SID}-connectome-streamline_count.csv": "LEGACY MATRIX",
            legacy / f"{SID}-connectome-sift2_weighted.csv": "LEGACY SIFT2",
            legacy / f"{SID}-connectome-nodes.tsv": "LEGACY NODES",
            legacy / f"{SID}-connectome-node-parcellation.nii.gz": "LEGACY PARCELLATION",
            legacy_fa / f"{SID}-connectome-mean_fa.csv": "LEGACY FA",
        }
        for path, text in legacy_files.items():
            path.write_text(text, encoding="utf-8")
        flat = self.layout.connectome
        flat.mkdir(parents=True)
        existing = {
            flat / f"{SID}_streamline_count.csv": "FLAT MATRIX",
            flat / f"{SID}_sift2_weighted.csv": "FLAT SIFT2",
            flat / f"{SID}_nodes.tsv": "FLAT NODES",
            flat / f"{SID}_node_parcellation.nii.gz": "FLAT PARCELLATION",
            flat / f"{SID}_mean_fa.csv": "FLAT FA",
        }
        for path, text in existing.items():
            path.write_text(text, encoding="utf-8")
        before = {path: path.read_bytes() for path in existing}

        for _ in range(2):
            migrate_subject_output_tree(self.root, clean_legacy=False)
            for path, data in before.items():
                self.assertEqual(path.read_bytes(), data, path.name)
        self.assertEqual(_flat_files(self.layout), sorted(p.name for p in existing))
        self.assertTrue((legacy / f"{SID}-connectome-streamline_count.csv").is_file())  # the legacy tree stays

        # A legacy tree with no flat file still gets its flat files.
        for path in existing:
            path.unlink()
        migrate_subject_output_tree(self.root, clean_legacy=False)
        self.assertEqual((flat / f"{SID}_streamline_count.csv").read_text(encoding="utf-8"), "LEGACY MATRIX")
        self.assertEqual((flat / f"{SID}_sift2_weighted.csv").read_text(encoding="utf-8"), "LEGACY SIFT2")
        self.assertEqual((flat / f"{SID}_nodes.tsv").read_text(encoding="utf-8"), "LEGACY NODES")
        self.assertEqual((flat / f"{SID}_node_parcellation.nii.gz").read_text(encoding="utf-8"), "LEGACY PARCELLATION")
        self.assertEqual((flat / f"{SID}_mean_fa.csv").read_text(encoding="utf-8"), "LEGACY FA")

    def test_b2_conn_fix_f2_flat_publish_uses_only_paths_this_call_wrote(self) -> None:
        """Review F2: with ``clean_legacy=True`` the child folder moves first, so the hypothetical per-folder target of
        the tree sync is never written; a current stage file there must not become the flat file."""

        legacy = self.root / "outputs" / "04_tractography" / "connectome" / "r_streamline_count"
        legacy.mkdir(parents=True)
        name = f"{SID}-connectome-streamline_count.csv"
        (legacy / name).write_text("LEGACY", encoding="utf-8")
        old = time.time() - 1000
        os.utime(legacy / name, (old, old))
        hypothetical = self.layout.stage_cache("05_connectome") / "r_streamline_count"
        hypothetical.mkdir(parents=True)
        (hypothetical / name).write_text("CURRENT RUN", encoding="utf-8")
        flat = self.layout.connectome / f"{SID}_streamline_count.csv"
        self.assertFalse(flat.exists())

        migrate_subject_output_tree(self.root, clean_legacy=True)

        self.assertEqual(flat.read_text(encoding="utf-8"), "LEGACY")
        self.assertEqual((hypothetical / name).read_text(encoding="utf-8"), "CURRENT RUN")

    def test_b2_conn_qc_text_migration_sees_source_folder_files(self) -> None:
        """(h) The migration-time QC text for the connectome also counts files in ``<source>/``."""

        stage = self.layout.stage_cache("05_connectome") / "r__csd_act"
        stage.mkdir(parents=True)
        (stage / f"{SID}-connectome-streamline_count_qc.json").write_text(
            '{"status": "completed", "node_count": 2, "edge_count": 1}\n', encoding="utf-8")
        published = self.layout.connectome / "csd_act"
        published.mkdir(parents=True)
        (published / f"{SID}_streamline_count.csv").write_text("source_node,target_node,streamline_count\n10,20,1\n",
                                                                 encoding="utf-8")
        written = _migrate_qc_from_stage_caches(self.layout, SID)
        self.assertIn("connectome.streamline_count", written)
        self.assertTrue(Path(written["connectome.streamline_count"]).is_file())

    def test_p2_r103b_qc_migration_writes_one_record_per_source_subfolder(self) -> None:
        """P2-R103b: an old run with two source subfolders migrates to two QC records, not one merged record."""

        for src in ("csd_act", "ukf"):
            stage = self.layout.stage_cache("05_connectome") / f"r__{src}"
            stage.mkdir(parents=True)
            (stage / f"{SID}-connectome-streamline_count_qc.json").write_text(
                f'{{"status": "completed", "node_count": 2, "edge_count": 1, "tag": "{src}"}}\n', encoding="utf-8")
            published = self.layout.connectome / src
            published.mkdir(parents=True)
            (published / f"{SID}_streamline_count.csv").write_text("source_node,target_node,streamline_count\n10,20,1\n",
                                                                     encoding="utf-8")
        all_paths: dict = {}
        _migrate_qc_from_stage_caches(self.layout, SID, all_paths=all_paths)
        qc_root = self.layout.qc / "05_connectome"
        for src in ("csd_act", "ukf"):
            text = qc_root / src / "streamline_count.txt"
            self.assertTrue(text.is_file(), text)
            self.assertIn(src, text.read_text(encoding="utf-8"))
        self.assertEqual(len(all_paths["connectome.streamline_count"]), 2)

    # ---- P2-R103b review fix: the migration runs at every run start, so it must not write wrong data ----

    def _publish_csv(self, source: str, product: str = "streamline_count") -> Path:
        published = self.layout.connectome / source
        published.mkdir(parents=True, exist_ok=True)
        csv = published / f"{SID}_{product}.csv"
        csv.write_text("source_node,target_node,value\n10,20,1\n", encoding="utf-8")
        return csv

    def _stage_qc(self, relative: str, name: str, **payload) -> None:
        folder = self.layout.stage_cache("05_connectome") / relative
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(json.dumps({"status": "completed", **payload}) + "\n", encoding="utf-8")

    def _qc_text(self, source: str, product: str = "streamline_count") -> str:
        return (self.layout.qc / "05_connectome" / source / f"{product}.txt").read_text(encoding="utf-8")

    def test_p2_r103b_fix_sift2_qc_in_the_metric_subfolder_matches_its_own_source(self) -> None:
        for src, edges in (("csd_act", 10), ("ukf", 11)):
            self._stage_qc(f"cmp__{src}/sift2_weighted_streamline_count",
                           f"{SID}-connectome-sift2_weighted_streamline_count_qc.json", edge_count=edges)
            self._publish_csv(src, "sift2_weighted")
        _migrate_qc_from_stage_caches(self.layout, SID)
        self.assertIn("edge_count: 10", self._qc_text("csd_act", "sift2_weighted"))
        self.assertIn("edge_count: 11", self._qc_text("ukf", "sift2_weighted"))

    def test_p2_r103b_fix_a_run_named_like_a_source_does_not_match_by_substring(self) -> None:
        for src in ("csd_act", "ukf"):
            self._stage_qc(f"ukf__{src}", f"{SID}-connectome-streamline_count_qc.json", tag=src)
            self._publish_csv(src)
        _migrate_qc_from_stage_caches(self.layout, SID)
        self.assertIn("tag: csd_act", self._qc_text("csd_act"))
        self.assertIn("tag: ukf", self._qc_text("ukf"))

    def test_p2_r103b_fix_a_shared_stage_folder_gives_no_borrowed_metrics(self) -> None:
        self._stage_qc("Test1", f"{SID}-connectome-streamline_count_qc.json", tag="csd_act")
        for src in ("csd_act", "ukf"):
            self._publish_csv(src)
        _migrate_qc_from_stage_caches(self.layout, SID)
        self.assertNotIn("tag:", self._qc_text("ukf"))

    def test_p2_r103b_fix_an_existing_per_source_text_is_not_rewritten(self) -> None:
        own = self.layout.qc / "05_connectome" / "ukf" / "streamline_count.txt"
        own.parent.mkdir(parents=True)
        own.write_text("OWN RUN TEXT\n", encoding="utf-8")
        for src in ("csd_act", "ukf"):
            self._publish_csv(src)
        _migrate_qc_from_stage_caches(self.layout, SID)
        self.assertEqual(own.read_text(encoding="utf-8"), "OWN RUN TEXT\n")
        self.assertTrue(self._qc_text("csd_act"))

    def test_p2_r103b_fix_status_comes_from_each_sources_own_task(self) -> None:
        self.layout.run_metadata.mkdir(parents=True, exist_ok=True)
        for run, src, status, mtime in (("r_ukf", "ukf", "completed", 1_000_000_000), ("r_csd", "csd_act", "skipped", 1_000_000_100)):
            csv = self._publish_csv(src)
            manifest = self.layout.run_metadata / f"{run}_orchestration_manifest.json"
            manifest.write_text(json.dumps({"run_name": run, "tasks": [
                {"name": "connectome.streamline_count", "status": status, "reason": f"own {src}",
                 "outputs": {"matrix_path": csv.as_posix()}}]}) + "\n", encoding="utf-8")
            os.utime(manifest, (mtime, mtime))
        _migrate_qc_from_stage_caches(self.layout, SID)
        self.assertIn("Status: completed", self._qc_text("ukf"))
        self.assertIn("own ukf", self._qc_text("ukf"))
        self.assertIn("Status: skipped", self._qc_text("csd_act"))

    def test_p3_qc_key_points_at_a_per_source_text_when_flat_files_also_exist(self) -> None:
        """P3-qc-key: ``published["qc:<task>"]`` and ``["qc"]`` prefer the first per-source text over the flat one."""

        task = "connectome.streamline_count"
        csv = f"source_node,target_node,value\n10,20,1\n"
        for folder in (self.layout.connectome, self.layout.connectome / "ukf", self.layout.connectome / "csd_act"):
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f"{SID}_streamline_count.csv").write_text(csv, encoding="utf-8")
        result = migrate_subject_output_tree(self.root, clean_legacy=False)
        qc_root = self.layout.qc / "05_connectome"
        self.assertTrue((qc_root / "streamline_count.txt").is_file())  # the flat legacy text exists too
        expected = qc_root / "csd_act" / "streamline_count.txt"  # first source in sorted order
        self.assertEqual(result["published"][f"qc:{task}"], expected)
        self.assertEqual(result["qc"][task], expected)
        self.assertEqual(len(result["qc_all"][task]), 3)

    def test_p3_qc_key_follow_up_counts_per_source_texts_already_on_disk(self) -> None:
        """P3-qc-key follow-up: the migration skips a source whose text exists, yet the key still points at it."""

        task = "connectome.streamline_count"
        qc_root = self.layout.qc / "05_connectome"
        for source in ("ukf", "csd_act"):
            (qc_root / source).mkdir(parents=True)
            (qc_root / source / "streamline_count.txt").write_text(f"OWN {source}\n", encoding="utf-8")
        (qc_root / "streamline_count.txt").write_text("OLD FLAT\n", encoding="utf-8")
        for folder in (self.layout.connectome, self.layout.connectome / "ukf"):  # a flat and a ukf matrix
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f"{SID}_streamline_count.csv").write_text("source_node,target_node,value\n10,20,1\n", encoding="utf-8")
        result = migrate_subject_output_tree(self.root, clean_legacy=False)
        expected = qc_root / "csd_act" / "streamline_count.txt"  # first source in sorted order, even without a matrix
        self.assertEqual(result["published"][f"qc:{task}"], expected)
        self.assertEqual(result["qc"][task], expected)
        self.assertEqual((qc_root / "ukf" / "streamline_count.txt").read_text(encoding="utf-8"), "OWN ukf\n")


if __name__ == "__main__":
    unittest.main()
