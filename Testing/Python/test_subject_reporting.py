#!/usr/bin/env python3
"""Tests for subject report/provenance generation."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from win_test_helpers import skip_unless_symlinks
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class SubjectReportingTest(unittest.TestCase):
    def test_r55_wmql_key_output_names_the_product_folder_and_source_folders_have_a_note(self) -> None:
        """R55: the WMQL key output is the product folder, not the first file's <source>/ subfolder; the source
        subfolders of 04_bundles/* and 05_connectome get a specific note, not the generic one."""
        from shared.output_tree_report import DIR_NOTES, _describe_dir
        from shared.reporting import _collect_key_outputs

        files = [{"path": "04_bundles/query_bundle_extraction/ukf/AF.trk"},
                 {"path": "04_bundles/query_bundle_extraction/csd_act/AF.trk"}]
        outputs = _collect_key_outputs({}, {"output_root": "", "files": files})
        wmql = [item for item in outputs if item["label"] == "WMQL bundles"]
        self.assertEqual([item["path"] for item in wmql], ["04_bundles/query_bundle_extraction"])
        generic = _describe_dir("04_bundles/query_bundle_extraction/some_other_folder")
        for path in ("04_bundles/query_bundle_extraction/ukf", "04_bundles/fiber_clustering/csd_act",
                     "05_connectome/dti_det"):
            note = _describe_dir(path)
            self.assertNotEqual(note, generic, path)
            self.assertNotEqual(note, "输出子目录", path)
        self.assertIn("UKF", _describe_dir("04_bundles/query_bundle_extraction/ukf"))
        self.assertEqual(_describe_dir("04_bundles/query_bundle_extraction"), DIR_NOTES["04_bundles/query_bundle_extraction"])

    def test_r105_key_outputs_list_one_connectome_row_per_tracking_source(self) -> None:
        """R105: with 05_connectome/csd_act/ and 05_connectome/ukf/ the report lists both sources, not the first."""
        from shared.output_tree_report import _describe_dir
        from shared.reporting import _collect_key_outputs

        files = [{"path": f"05_connectome/{src}/100307_{name}.csv"}
                 for src in ("csd_act", "ukf") for name in ("streamline_count", "sift2_weighted")]
        outputs = _collect_key_outputs({}, {"output_root": "", "files": files})
        by_path = {item["path"]: item["label"] for item in outputs}
        for src in ("csd_act", "ukf"):
            self.assertIn(f"05_connectome/{src}/100307_streamline_count.csv", by_path)
            self.assertIn(f"05_connectome/{src}/100307_sift2_weighted.csv", by_path)
            self.assertNotEqual(_describe_dir(f"05_connectome/{src}"), "输出子目录")
        self.assertEqual(len(set(by_path.values())), len(by_path), by_path)

    def test_r105_a_legacy_flat_connectome_file_does_not_hide_the_source_rows(self) -> None:
        """R105: a flat 05_connectome/<id>_streamline_count.csv from an old run is listed, and both sources follow."""
        from shared.reporting import _collect_key_outputs

        files = [{"path": "05_connectome/100307_streamline_count.csv"}]
        files += [{"path": f"05_connectome/{src}/100307_streamline_count.csv"} for src in ("csd_act", "ukf")]
        outputs = _collect_key_outputs({}, {"output_root": "", "files": files})
        by_path = {item["path"]: item["label"] for item in outputs}
        self.assertIn("05_connectome/100307_streamline_count.csv", by_path)
        for src in ("csd_act", "ukf"):
            self.assertEqual(by_path.get(f"05_connectome/{src}/100307_streamline_count.csv"),
                             f"Streamline-count connectome ({src})")

    def test_p2_r105_two_csvs_in_one_source_get_distinct_labels_with_the_product(self) -> None:
        """P2-R105: a source folder with two CSVs for one product token names the product; one CSV keeps its label."""
        from shared.reporting import _collect_key_outputs

        files = [{"path": "05_connectome/ukf/100307_streamline_count.csv"},
                 {"path": "05_connectome/ukf/100307_dense_streamline_count.csv"},
                 {"path": "05_connectome/csd_act/100307_streamline_count.csv"}]
        outputs = _collect_key_outputs({"subject_id": "100307"}, {"output_root": "", "files": files})
        by_path = {item["path"]: item["label"] for item in outputs}
        self.assertEqual(by_path["05_connectome/ukf/100307_streamline_count.csv"],
                         "Streamline-count connectome (ukf, streamline_count)")
        self.assertEqual(by_path["05_connectome/ukf/100307_dense_streamline_count.csv"],
                         "Streamline-count connectome (ukf, dense_streamline_count)")
        self.assertEqual(by_path["05_connectome/csd_act/100307_streamline_count.csv"],
                         "Streamline-count connectome (csd_act)")
        self.assertEqual(len(set(by_path.values())), len(by_path), by_path)

    def test_p2_r105_review_fix_product_label_strips_the_actual_subject_id_prefix(self) -> None:
        """P2-R105 review fix: a subject ID with an underscore (``sub_01``) must not leave ``01_`` in the label."""
        from shared.reporting import _collect_key_outputs

        files = [{"path": "05_connectome/ukf/sub_01_streamline_count.csv"},
                 {"path": "05_connectome/ukf/sub_01_dense_streamline_count.csv"}]
        outputs = _collect_key_outputs({"subject_id": "sub_01"}, {"output_root": "", "files": files})
        labels = sorted(item["label"] for item in outputs)
        self.assertEqual(labels, ["Streamline-count connectome (ukf, dense_streamline_count)",
                                  "Streamline-count connectome (ukf, streamline_count)"])

    def test_r103_qc_source_folders_have_a_note_and_a_results_label(self) -> None:
        """R103: the per-source QC folders get a specific note and the Results row keeps the source folder."""
        from shared.output_tree_report import _describe_dir
        from shared.ui_run_history import _result_leaf_label

        generic = _describe_dir("06_qc/05_connectome/some_other_folder")
        self.assertEqual(generic, "输出子目录")
        self.assertIn("UKF", _describe_dir("06_qc/05_connectome/ukf"))
        self.assertNotEqual(_describe_dir("06_qc/04_bundles/fiber_clustering"), generic)
        self.assertEqual(_result_leaf_label("/o/06_qc/05_connectome/ukf/streamline_count.txt"), "ukf/streamline_count.txt")
        self.assertEqual(_result_leaf_label("/o/06_qc/04_bundles/fiber_clustering/csd_act.txt"), "fiber_clustering/csd_act.txt")
        self.assertEqual(_result_leaf_label("/o/06_qc/02_microstructure/diffusion_tensor.txt"), "diffusion_tensor.txt")

    def test_write_subject_reports_from_manifest(self) -> None:
        from shared import subject_layout, write_subject_reports

        with tempfile.TemporaryDirectory() as tmp:
            subject_root = Path(tmp) / "100307"
            layout = subject_layout(subject_root)
            layout.run_metadata.mkdir(parents=True)
            (layout.microstructure_dti).mkdir(parents=True)
            (layout.microstructure_dti / "100307_dti_FA.nii.gz").write_text("fa", encoding="utf-8")
            qc_path = layout.microstructure_dti / "dti_qc.json"
            qc_path.write_text('{"kind": "dti_qc", "status": "completed"}\n', encoding="utf-8")
            manifest_path = layout.run_metadata / "csd_act_orchestration_manifest.json"
            manifest = {
                "kind": "slicerddsurfer_product_orchestration",
                "subject_id": "100307",
                "subject_root": subject_root.as_posix(),
                "output_root": layout.outputs.as_posix(),
                "run_name": "csd_act",
                "targets": ["microstructure"],
                "run_targets": ["microstructure"],
                "run_plan_summary": {"skipped": 1},
                "tasks": [
                    {
                        "name": "microstructure.dti",
                        "status": "skipped",
                        "reason": "completed outputs found",
                        "qc_path": qc_path.as_posix(),
                    }
                ],
            }
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

            paths = write_subject_reports(subject_root=subject_root, manifest_path=manifest_path, run_name="csd_act")

            for path in (
                paths.report_html,
                paths.provenance_json,
                paths.qc_summary_json,
                paths.summary_md,
                paths.report_html_latest,
                paths.provenance_json_latest,
                paths.qc_summary_json_latest,
                paths.summary_md_latest,
            ):
                self.assertTrue(path.is_file(), path)
            provenance = json.loads(paths.provenance_json.read_text(encoding="utf-8"))
            qc_summary = json.loads(paths.qc_summary_json.read_text(encoding="utf-8"))
            self.assertEqual(provenance["subject_id"], "100307")
            self.assertEqual(provenance["task_summary"]["skipped"], 1)
            self.assertEqual(qc_summary["summary"]["status"], "completed")
            self.assertEqual(qc_summary["qc_files"][0]["status"], "completed")
            report_html = paths.report_html.read_text(encoding="utf-8")
            self.assertIn("SlicerDSpace Report", report_html)
            self.assertIn("Task Status", report_html)
            self.assertIn("Key Outputs", report_html)
            self.assertIn("SlicerDSpace Run Summary", paths.summary_md.read_text(encoding="utf-8"))

    def test_planned_manifest_reports_planned_overall_status(self) -> None:
        from shared import subject_layout, write_subject_reports

        with tempfile.TemporaryDirectory() as tmp:
            subject_root = Path(tmp) / "100307"
            layout = subject_layout(subject_root)
            layout.run_metadata.mkdir(parents=True)
            manifest_path = layout.run_metadata / "preview_orchestration_manifest.json"
            manifest = {
                "kind": "slicerddsurfer_product_orchestration",
                "subject_id": "100307",
                "subject_root": subject_root.as_posix(),
                "output_root": layout.outputs.as_posix(),
                "run_name": "preview",
                "targets": ["segmentation", "surface"],
                "run_targets": ["segmentation", "surface"],
                "run_plan_summary": {"will_run": 2, "skipped": 0, "blocked": 0},
                "tasks": [
                    {"name": "segmentation.ddseg", "status": "planned", "reason": "execute=False"},
                    {"name": "surface.ddsurfer", "status": "planned", "reason": "execute=False"},
                ],
            }
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

            paths = write_subject_reports(subject_root=subject_root, manifest_path=manifest_path, run_name="preview")

            qc_summary = json.loads(paths.qc_summary_json.read_text(encoding="utf-8"))
            self.assertEqual(qc_summary["summary"]["status"], "planned")
            self.assertIn("planned", qc_summary["summary"]["interpretation"])
            self.assertIn("badge-planned", paths.report_html.read_text(encoding="utf-8"))

    @skip_unless_symlinks
    def test_write_output_tree_report_counts_files_symlinks_and_postprocess_qc(self) -> None:
        from shared import subject_layout, write_output_tree_report

        with tempfile.TemporaryDirectory() as tmp:
            subject_root = Path(tmp) / "100307"
            layout = subject_layout(subject_root)
            layout.microstructure_dti.mkdir(parents=True)
            layout.preproc.mkdir(parents=True)
            (layout.preproc / "04_bias_normalize").mkdir(parents=True)
            (layout.microstructure_dti / "100307_dti_FA.nii.gz").write_text("fa", encoding="utf-8")
            layout.ddsurfer_postprocess.mkdir(parents=True)
            (layout.ddsurfer_postprocess / "manifest.json").write_text(
                json.dumps({"stage_status": {"validate_inputs": "completed", "sync_outputs": "completed"}}),
                encoding="utf-8",
            )
            (layout.ddsurfer_postprocess / "qc.json").write_text(
                json.dumps({"status": "completed", "core_outputs": {"annot_count": 2, "fsaverage_overlay_count": 1, "stats_count": 3}}),
                encoding="utf-8",
            )
            (layout.outputs / "linked_fa.nii.gz").symlink_to(layout.microstructure_dti / "100307_dti_FA.nii.gz")

            paths = write_output_tree_report(
                output_root=layout.outputs,
                destination=layout.slicer_scene_report / "unit_output_tree.html",
                latest_destination=layout.slicer_scene_report / "output_tree.html",
                subject_id="100307",
                run_name="unit",
            )

            self.assertTrue(paths.report_html.is_file())
            self.assertTrue(paths.report_html_latest and paths.report_html_latest.is_file())
            self.assertEqual(paths.regular_file_count, 3)
            self.assertEqual(paths.symlink_count, 1)
            html = paths.report_html.read_text(encoding="utf-8")
            self.assertIn("DTI scalar map", html)
            self.assertIn("01_anatomical_priors/", html)
            self.assertIn("surface_morphometry/", html)
            self.assertIn("02_microstructure/", html)
            self.assertIn("diffusion_tensor/", html)
            self.assertIn("symlink", html)
            self.assertIn("annot=2", html)


if __name__ == "__main__":
    unittest.main()
