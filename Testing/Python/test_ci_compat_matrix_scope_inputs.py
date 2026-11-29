"""Static checks for the dispatch inputs (os, variant, unit) that scope the compat matrix.

No Slicer, network or GitHub is needed. PyYAML is not used: the workflow text is parsed with regexes.
The defaults must give today's run: 12 jobs, both unit suites.
"""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = REPO / ".github" / "workflows" / "slicer-compat-matrix.yml"

UNIT_INSTALL = "Install the unit-test dependencies for PythonSlicer (own directory)"
UNIT_SUITE = "Unit test suite under the real PythonSlicer (report only)"
ALL_RUNNERS = ["ubuntu-22.04", "windows-2022", "macos-15"]
MATRIX_OS_LINE = r"(?m)^        os: (\$\{\{ fromJSON\(.*\) \}\})$"


def evaluate_os_expression(expr, os_input):
    """Evaluate `fromJSON(a && 'X' || b && 'Y' || ... || 'Z')` the way GitHub does, for one value of inputs.os."""
    body = re.fullmatch(r"\$\{\{ fromJSON\((.*)\) \}\}", expr).group(1)
    terms = [term.strip() for term in body.split(" || ")]
    for term in terms[:-1]:
        cond, value = re.fullmatch(r"inputs\.os == '(\w+)' && '(\[.*?\])'", term).groups()
        if os_input == cond:
            return json.loads(value)
    return json.loads(re.fullmatch(r"'(\[.*?\])'", terms[-1]).group(1))


class ScopeInputsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = WORKFLOW.read_text(encoding="utf-8")
        head, rest = cls.text.split("\n  repo-only:\n", 1)
        cls.head = head
        cls.repo_only, cls.full_install = rest.split("\n  full-install:\n", 1)

    def _input_block(self, name):
        inputs = self.head.split("    inputs:\n", 1)[1].split("\npermissions:", 1)[0]
        match = re.search(r"(?ms)^      " + name + r":\n(.*?)(?=^      \w+:\n|\Z)", inputs)
        self.assertIsNotNone(match, name)
        return match.group(1)

    def _step(self, block, name):
        match = re.search(r"(?ms)^      - name: " + re.escape(name) + r"\n(.*?)(?=^      - |\Z)", block)
        self.assertIsNotNone(match, name)
        return match.group(1)

    def test_scope_inputs_are_three_choices_with_the_default_that_keeps_today_run(self):
        self.assertRegex(self.head, r"(?m)^on:\n  workflow_dispatch:\n    inputs:\n")
        names = re.findall(r"(?m)^      (\w+):$", self.head.split("    inputs:\n", 1)[1].split("\npermissions:", 1)[0])
        self.assertEqual(names, ["os", "variant", "unit"])
        expected = {
            "os": ("all", ["all", "linux", "windows", "macos"]),
            "variant": ("both", ["both", "repo-only", "full-install"]),
            "unit": ("both", ["both", "repo-only", "full-install", "none"]),
        }
        for name, (default, options) in expected.items():
            block = self._input_block(name)
            self.assertRegex(block, r"(?m)^        description: .+$", name)
            self.assertRegex(block, r"(?m)^        type: choice$", name)
            self.assertRegex(block, r"(?m)^        required: false$", name)
            self.assertRegex(block, r"(?m)^        default: " + re.escape(default) + "$", name)
            self.assertEqual(re.findall(r"(?m)^          - (\S+)$", block), options, name)
            self.assertEqual(len(re.findall(r"(?m)^        description:", block)), 1, name)

    def test_scope_inputs_both_matrices_use_the_os_expression_and_keep_two_slicer_versions(self):
        for job, block in (("repo-only", self.repo_only), ("full-install", self.full_install)):
            lines = re.findall(MATRIX_OS_LINE, block)
            self.assertEqual(len(lines), 1, job)
            self.assertEqual(lines[0], re.findall(MATRIX_OS_LINE, self.repo_only)[0], job)  # same in both jobs
            expr = lines[0]
            self.assertEqual(re.findall(r"inputs\.os == '(\w+)' && '(\[.*?\])'", expr),
                             [("linux", '["ubuntu-22.04"]'), ("windows", '["windows-2022"]'), ("macos", '["macos-15"]')], job)
            self.assertTrue(expr.endswith("""|| '["ubuntu-22.04","windows-2022","macos-15"]') }}"""), job)  # all three: fallback
            self.assertIn("        slicer: ['5.10.0', '5.12.4']\n", block, job)

    def test_scope_inputs_os_expression_maps_every_value(self):
        expr = re.findall(MATRIX_OS_LINE, self.repo_only)[0]
        self.assertEqual(evaluate_os_expression(expr, ""), ALL_RUNNERS)  # empty input = today's run
        self.assertEqual(evaluate_os_expression(expr, "all"), ALL_RUNNERS)
        self.assertEqual(evaluate_os_expression(expr, "linux"), ["ubuntu-22.04"])
        self.assertEqual(evaluate_os_expression(expr, "windows"), ["windows-2022"])
        self.assertEqual(evaluate_os_expression(expr, "macos"), ["macos-15"])
        self.assertEqual(evaluate_os_expression(expr, "bogus"), ALL_RUNNERS)

    def test_scope_inputs_job_level_if_runs_the_other_variant_and_an_empty_input(self):
        self.assertRegex(self.repo_only, r"(?m)\A    if: \$\{\{ inputs\.variant != 'full-install' \}\}\n")
        self.assertRegex(self.full_install, r"(?m)\A    if: \$\{\{ inputs\.variant != 'repo-only' \}\}\n")
        # The job if: sits at job level, not in a step.
        self.assertEqual(len(re.findall(r"(?m)^    if: ", self.repo_only)), 1)
        self.assertEqual(len(re.findall(r"(?m)^    if: ", self.full_install)), 1)

    def test_scope_inputs_repo_only_unit_steps_are_gated_and_keep_not_cancelled(self):
        for name in (UNIT_INSTALL, UNIT_SUITE):
            step = self._step(self.repo_only, name)
            self.assertIn("        if: ${{ !cancelled() && inputs.unit != 'none' && inputs.unit != 'full-install' }}\n", step, name)

    def test_scope_inputs_full_install_unit_suite_is_gated_and_keeps_the_macos_skip(self):
        step = self._step(self.full_install, UNIT_SUITE)
        self.assertIn("        if: ${{ runner.os != 'macOS' && !cancelled() && inputs.unit != 'none' && inputs.unit != 'repo-only' }}\n", step)
        # full-install has no separate unit-test dependency install step.
        self.assertNotIn(UNIT_INSTALL, self.full_install)

    def test_scope_inputs_unit_input_is_only_used_by_the_three_unit_steps(self):
        self.assertEqual(len(re.findall(r"inputs\.unit", self.text)), 6)
        self.assertEqual(len(re.findall(r"inputs\.variant", self.text)), 2)
        self.assertEqual(len(re.findall(r"inputs\.os", self.text.split("\njobs:\n", 1)[1])), 6)

    def test_scope_inputs_header_comment_shows_a_scoped_run(self):
        self.assertRegex(self.head, r"(?m)^#\s+gh workflow run slicer-compat-matrix\.yml --ref <branch> -f os=windows -f variant=repo-only -f unit=none$")


if __name__ == "__main__":
    unittest.main()
