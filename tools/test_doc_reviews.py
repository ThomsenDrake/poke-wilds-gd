from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import check_repo_contracts
import generate_legibility_report


class DocReviewTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        (self.root / "docs").mkdir()
        (self.root / "source.txt").touch()

    def write_doc(self, *, status="current", verified="2000-01-01", cadence="14",
                  source="source.txt", body=""):
        doc = self.root / "docs/guide.md"
        doc.write_text(
            f"Status: {status}\nLast verified: {verified}\nReview cadence days: {cadence}\n"
            f"Source paths: {source}\n\n# Guide\n\n{body}\n",
            encoding="utf-8",
        )
        return doc

    def test_overdue_review_and_structural_errors_are_separate(self):
        self.write_doc(source="missing.txt", body="[Missing](missing.md)")
        issues, overdue = check_repo_contracts.documentation_findings(self.root)
        self.assertEqual(overdue, ["Doc review overdue: docs/guide.md"])
        self.assertEqual(issues, [
            "Doc docs/guide.md references a missing source path: missing.txt",
            "Broken internal link in docs/guide.md: missing.md",
        ])

    def test_invalid_or_missing_review_metadata_is_gated(self):
        for kwargs in ({"verified": "not-a-date"}, {"cadence": "not-a-number"}):
            with self.subTest(**kwargs):
                self.write_doc(**kwargs)
                issues, overdue = check_repo_contracts.documentation_findings(self.root)
                self.assertEqual(overdue, [])
                self.assertEqual(len(issues), 1)
                self.assertTrue(issues[0].startswith("Doc metadata is invalid for docs/guide.md:"))
        doc = self.write_doc()
        doc.write_text("Status: current\n", encoding="utf-8")
        issues, overdue = check_repo_contracts.documentation_findings(self.root)
        self.assertEqual(overdue, [])
        self.assertEqual(issues, [
            "Doc metadata missing for docs/guide.md: Last verified, Review cadence days, Source paths",
        ])

    def test_generated_doc_does_not_age_out(self):
        self.write_doc(status="generated")
        self.assertEqual(check_repo_contracts.documentation_findings(self.root), ([], []))

    def test_legibility_gate_and_weekly_total_use_separate_counts(self):
        output = self.root / "report.md"

        def repo_findings(*, overdue_reviews):
            issues, overdue = check_repo_contracts.documentation_findings(self.root)
            overdue_reviews.extend(overdue)
            return issues

        module = generate_legibility_report
        with (
            patch.object(check_repo_contracts, "run", side_effect=repo_findings),
            patch.object(module.check_architecture, "run", return_value=[]),
            patch.object(module.check_quality_docs, "run", return_value=[]),
            patch.multiple(
                module,
                contrast_section=lambda: ([], 0),
                cvd_section=lambda: ([], 0),
                rubric_coverage_section=lambda: ([], 0, 0),
                graduation_section=list,
                ssim_section=list,
            ),
            patch("sys.argv", ["legibility", "--output", str(output), "--fail-on-findings"]),
        ):
            for gated, body in ((0, ""), (1, "[Missing](missing.md)")):
                with self.subTest(gated=gated):
                    self.write_doc(body=body)
                    self.assertEqual(module.main(), gated)
                    report = output.read_text(encoding="utf-8")
                    self.assertIn(f"- Gated findings: {gated}\n", report)
                    self.assertIn(f"- Total findings: {gated + 1}\n", report)
                    self.assertIn("- Doc review overdue: docs/guide.md\n", report)


if __name__ == "__main__":
    unittest.main()
