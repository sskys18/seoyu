"""Contract tests for the public-safe local skill catalog."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from mac.skills import (
    CatalogError,
    UnsupportedOperation,
    execute,
    get_catalog,
    validate_inputs,
)


class CatalogTests(unittest.TestCase):
    def test_catalog_exposes_only_read_only_daily_and_vault_tasks(self) -> None:
        catalog = get_catalog()
        self.assertEqual(
            [(item.name, item.family, item.read_only) for item in catalog],
            [
                ("daily.date_coverage", "daily", True),
                ("vault.cleanup_candidates", "vault-cleanup", True),
            ],
        )

    def test_daily_coverage_reports_gaps_without_reading_file_contents(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "2025-02-01.md").write_bytes(b"\x00\xff")
            (root / "2025-02-02.md").write_bytes(b"\xff\x00")
            (root / "2025-02-30.md").write_bytes(b"")
            (root / "draft.md").write_bytes(b"\x00")
            (root / "2025-03-01.md").write_bytes(b"\xff")

            report = execute(
                "daily.date_coverage",
                {"root": root, "start": "2025-02-01", "end": "2025-02-03"},
            )

        self.assertEqual(report["present_dates"], ["2025-02-01", "2025-02-02"])
        self.assertEqual(report["missing_dates"], ["2025-02-03"])
        self.assertEqual(report["invalid_date_name_count"], 1)
        self.assertEqual(report["non_date_markdown_count"], 1)
        self.assertNotIn(b"\x00\xff", repr(report).encode())
        self.assertTrue(report["read_only"])

    def test_daily_coverage_skips_symlinked_notes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "notes"
            root.mkdir()
            target = Path(temporary) / "outside.md"
            target.write_bytes(b"\x00\xff")
            try:
                (root / "2025-02-01.md").symlink_to(target)
            except OSError as exc:
                self.skipTest(f"symlinks are unavailable: {exc}")

            report = execute(
                "daily.date_coverage",
                {"root": root, "start": "2025-02-01", "end": "2025-02-01"},
            )

        self.assertEqual(report["present_dates"], [])
        self.assertEqual(report["missing_dates"], ["2025-02-01"])
        self.assertEqual(report["skipped_symlink_count"], 1)

    def test_vault_report_finds_empty_and_exact_duplicates_without_mutation(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "vault"
            nested = root / "nested"
            nested.mkdir(parents=True)
            first = root / "first.bin"
            second = nested / "second.bin"
            empty = root / "empty.bin"
            first.write_bytes(b"\x01\x02\x03")
            second.write_bytes(b"\x01\x02\x03")
            empty.write_bytes(b"")
            before = {
                path: (path.read_bytes(), path.stat().st_mtime_ns)
                for path in (first, second, empty)
            }

            report = execute("vault.cleanup_candidates", {"root": root})

            after = {
                path: (path.read_bytes(), path.stat().st_mtime_ns)
                for path in (first, second, empty)
            }

        self.assertEqual(before, after)
        self.assertTrue(report["read_only"])
        self.assertFalse(report["deletion_performed"])
        self.assertEqual(
            report["candidates"],
            [
                {
                    "kind": "duplicate_content",
                    "paths": ["first.bin", "nested/second.bin"],
                    "review_only": True,
                },
                {"kind": "empty_file", "paths": ["empty.bin"], "review_only": True},
            ],
        )
        self.assertEqual(report["candidate_count"], 2)

    def test_vault_report_skips_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "vault"
            root.mkdir()
            target = Path(temporary) / "outside.bin"
            target.write_bytes(b"\x01")
            try:
                (root / "link.bin").symlink_to(target)
            except OSError as exc:
                self.skipTest(f"symlinks are unavailable: {exc}")

            report = execute("vault.cleanup_candidates", {"root": root})

        self.assertEqual(report["files_scanned"], 0)
        self.assertEqual(report["skipped_symlink_count"], 1)
        self.assertEqual(report["candidates"], [])

    def test_unknown_operations_and_unrecognized_fields_fail_closed(self) -> None:
        with self.assertRaises(UnsupportedOperation):
            execute("daily.summarize", {})

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with self.assertRaises(CatalogError):
                validate_inputs(
                    "vault.cleanup_candidates",
                    {"root": root, "delete": True},
                )
            with self.assertRaises(CatalogError):
                validate_inputs("vault.cleanup_candidates", {})

    def test_daily_dates_and_ranges_must_be_valid_and_bounded(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with self.assertRaises(CatalogError):
                validate_inputs(
                    "daily.date_coverage",
                    {"root": root, "start": "2025-02-30", "end": "2025-03-01"},
                )
            with self.assertRaises(CatalogError):
                validate_inputs(
                    "daily.date_coverage",
                    {"root": root, "start": "2025-01-01", "end": "2026-01-02"},
                )
            with self.assertRaises(CatalogError):
                validate_inputs(
                    "daily.date_coverage",
                    {"root": root, "start": "2025-02-02", "end": "2025-02-01"},
                )

    def test_selected_root_must_be_a_real_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            file_path = root / "not-a-directory"
            file_path.write_bytes(b"")
            with self.assertRaises(CatalogError):
                validate_inputs("vault.cleanup_candidates", {"root": file_path})

            alias = root / "directory-link"
            try:
                alias.symlink_to(root, target_is_directory=True)
            except OSError as exc:
                self.skipTest(f"symlinks are unavailable: {exc}")
            with self.assertRaises(CatalogError):
                validate_inputs("vault.cleanup_candidates", {"root": alias})


if __name__ == "__main__":
    unittest.main()
