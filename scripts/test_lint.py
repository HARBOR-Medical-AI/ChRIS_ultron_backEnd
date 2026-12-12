"""Tests of scripts/lint.py, run in the dev image by ``just scripts-test``.

A test that runs the tools works in a temporary folder of its own.
"""

import contextlib
import io
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import lint


def edit(
    row: int, col: int, end_row: int, end_col: int, content: str = ""
) -> lint.Edit:
    """Return an edit as Ruff's JSON gives it."""
    return {
        "location": {"row": row, "column": col},
        "end_location": {"row": end_row, "column": end_col},
        "content": content,
    }


class ApplyEditsTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "module.py"

    def apply(self, text: str, edits: list[lint.Edit]) -> str:
        self.path.write_bytes(text.encode())
        lint.apply_edits(self.path, edits)
        return self.path.read_bytes().decode()

    def test_crlf_line_ends_stay(self) -> None:
        text = "import os\r\nimport sys\r\nprint(sys)\r\n"

        self.assertEqual(
            self.apply(text, [edit(1, 1, 2, 1)]), "import sys\r\nprint(sys)\r\n"
        )

    def test_a_form_feed_or_a_line_separator_ends_no_row(self) -> None:
        text = 's = "a b"\x0c\nimport os\nx = 1\n'

        self.assertEqual(self.apply(text, [edit(2, 1, 3, 1)]), 's = "a b"\x0c\nx = 1\n')

    def test_a_byte_order_mark_stays_in_front_and_takes_no_column(self) -> None:
        # Ruff's fix for an unused os: "sys, os" (columns 8 to 15) becomes "sys"
        text = "﻿import sys, os\nprint(sys)\n"

        self.assertEqual(
            self.apply(text, [edit(1, 8, 1, 15, "sys")]), "﻿import sys\nprint(sys)\n"
        )

    def test_columns_count_code_points(self) -> None:
        text = 'name = "café"; import os\nprint(name)\n'

        self.assertEqual(
            self.apply(text, [edit(1, 14, 1, 25)]), 'name = "café"\nprint(name)\n'
        )

    def test_adjacent_edits_apply_from_the_end(self) -> None:
        text = "a = 1\nb = 2\nc = 3\n"
        edits = [edit(1, 1, 2, 1), edit(2, 1, 3, 1, "B = 2\n")]

        self.assertEqual(self.apply(text, edits), "B = 2\nc = 3\n")


class HelperTests(unittest.TestCase):
    def test_the_subject_of_flake8_and_ruff_messages(self) -> None:
        for message, line, expected in (
            ("'os' imported but unused", 3, "os"),
            ("`os` imported but unused", 3, "os"),
            ("'os.path as p' imported but unused", 3, "os.path"),
            ("local variable 'x' is assigned to but never used", 3, "x"),
            ("f-string is missing placeholders", 7, 7),
        ):
            with self.subTest(message=message):
                self.assertEqual(lint.subject(message, line), expected)

    def test_edits_overlap_when_they_share_some_text(self) -> None:
        self.assertTrue(lint.overlaps([edit(1, 1, 1, 9)], [edit(1, 5, 2, 1)]))
        self.assertFalse(lint.overlaps([edit(1, 1, 1, 5)], [edit(1, 5, 2, 1)]))


class ReportTests(unittest.TestCase):
    def report(self, issues: list[lint.Issue], files: int) -> str:
        out = io.StringIO()
        lint.report(issues, files, out)
        return out.getvalue()

    def test_the_issues_are_listed_by_file_then_counted(self) -> None:
        issues = [
            lint.Issue("a.py", 2, "pyflakes F401", "'os' imported but unused"),
            lint.Issue("a.py", 9, "Bandit B105", "Possible hardcoded password: 'x'"),
            lint.Issue("b.py", 1, "Pylint W0622", "Redefining built-in 'id'"),
        ]
        out = self.report(issues, 3)

        self.assertIn("\na.py\n      2  pyflakes F401  'os' imported but unused\n", out)
        self.assertIn("\nb.py\n      1  Pylint W0622   Redefining built-in 'id'\n", out)
        self.assertTrue(out.endswith("\n3 issues in 3 Python files\n"))

    def test_no_issue_says_so(self) -> None:
        self.assertEqual(self.report([], 2), "No issues in 2 Python files\n")


# the project's settings, so the tests check with the rules CUBE's files follow
PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"

# split in two, or Prospector's file-wide noqa would silence this file too
FILE_NOQA = "# flake8:" + " noqa\n"


class FolderTestCase(unittest.TestCase):
    """A temporary folder as the working directory, and lint.py's main run in it.

    The folder has a copy of the project's pyproject.toml.
    """

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(contextlib.chdir(directory.name))
        shutil.copy(PYPROJECT, "pyproject.toml")

    def write(self, files: dict[str, str]) -> None:
        for name, text in files.items():
            Path(name).parent.mkdir(parents=True, exist_ok=True)
            Path(name).write_text(text)

    def main(self, *argv: str, stdin: str = "") -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()

        with redirect_stdout(out), redirect_stderr(err):
            status = lint.main(list(argv), io.StringIO(stdin))
        return status, out.getvalue(), err.getvalue()


class CheckTests(FolderTestCase):
    def test_every_issue_is_listed(self) -> None:
        self.write({"a.py": "import os\n"})

        status, out, err = self.main("check", stdin="a.py\0")

        self.assertEqual(status, 1, out + err)
        self.assertIn("'os' imported but unused", out)
        self.assertIn("1 issues in 1 Python files", out)

    def test_a_clean_file_passes(self) -> None:
        self.write({"a.py": "x = 1\n"})

        status, out, err = self.main("check", "a.py")

        self.assertEqual(status, 0, out + err)
        self.assertIn("No issues in 1 Python files", out)

    def test_a_path_argument_that_is_no_file_is_a_failure(self) -> None:
        self.write({"a.py": "x = 1\n"})

        with mock.patch.object(lint, "check") as check:
            status, _, err = self.main("check", "a.py", "gone.py")

        self.assertEqual(status, 2)
        self.assertIn("Not a file: gone.py", err)
        check.assert_not_called()

    def test_a_listed_path_that_is_no_file_is_skipped(self) -> None:
        self.write({"a.py": "x = 1\n"})

        status, out, err = self.main("check", stdin="a.py\0gone.py\0")

        self.assertEqual(status, 0, out + err)
        self.assertIn("1 Python files", out)

    def test_an_empty_list_on_stdin_is_a_failure(self) -> None:
        with mock.patch.object(lint, "check") as check:
            status, _, err = self.main("check", stdin="")

        self.assertEqual(status, 2)
        self.assertIn("No file listed", err)
        check.assert_not_called()

    def test_a_list_that_names_no_file_here_is_a_failure(self) -> None:
        with mock.patch.object(lint, "check") as check:
            status, _, err = self.main("check", stdin="gone.py\0")

        self.assertEqual(status, 2)
        self.assertIn("No listed file is here", err)
        check.assert_not_called()

    def test_a_tool_that_cannot_run_is_a_failure(self) -> None:
        self.write({"tool": "#!/bin/sh\n"})  # not executable

        with self.assertRaisesRegex(lint.ToolError, "could not run"):
            lint.execute(["./tool"])
        with self.assertRaises(lint.ToolMissing):
            lint.execute(["./gone"])

    def test_a_tool_that_prints_no_json_is_a_failure(self) -> None:
        self.write({"a.py": "x = 1\n"})

        with mock.patch.object(
            lint.Pylint, "check", side_effect=ValueError("Expecting value")
        ):
            status, _, err = self.main("check", "a.py")

        self.assertEqual(status, 2)
        self.assertIn("error: Expecting value", err)

    def test_a_file_bandit_cannot_parse_is_a_failure(self) -> None:
        self.write({"a.py": "def (:\n"})

        status, _, err = self.main("check", "a.py")

        self.assertEqual(status, 2)
        self.assertIn("Bandit could not read a.py", err)

    def test_bandit_reads_its_settings_in_pyproject_toml(self) -> None:
        self.write(
            {
                "a.py": "def f(x):\n    assert x\n",
                "app/tests/test_a.py": "def test(x):\n    assert x\n",
            }
        )

        _, out, _ = self.main("check", "a.py", "app/tests/test_a.py")

        self.assertIn("\na.py\n      2  Bandit B101", out)
        self.assertNotIn("app/tests/test_a.py", out)

    def test_the_docstring_and_comment_rules_are_checked(self) -> None:
        long = " ".join(["word"] * 26)
        self.write(
            {"a.py": f'def f():\n    """Returns one."""\n    return 1\n\n\n# {long}.\n'}
        )

        status, out, err = self.main("check", "a.py")

        self.assertEqual(status, 1, out + err)
        self.assertIn("Ruff D401", out)
        self.assertIn("comments long-sentence", out)

    def test_a_noqa_does_not_silence_ruff_s_rules(self) -> None:
        self.write({"a.py": 'def f():\n    """Returns one."""  # noqa\n    return 1\n'})

        status, out, err = self.main("check", "a.py")

        self.assertEqual(status, 1, out + err)
        self.assertIn("Ruff D401", out)

    def test_dodgy_skips_what_prospector_s_noqa_silences(self) -> None:
        secret = 'DB_PASSWORD = "s3cr3t-value"'  # noqa  # nosec B105 nosemgrep - a sample
        self.write(
            {
                "a.py": f"{secret}\n",
                "b.py": f"{secret}  # noqa  # nosec B105 - a test value\n",
                "c.py": f"{secret}  # noqa: F401\n",
                "d.py": f"{FILE_NOQA}{secret}\n",
            }
        )

        issues = lint.Dodgy().check(["a.py", "b.py", "c.py", "d.py"])

        self.assertEqual(
            [(i.path, i.rule) for i in issues],
            [("a.py", "dodgy password"), ("c.py", "dodgy password")],
        )

    def test_pyflakes_skips_what_prospector_s_noqa_silences(self) -> None:
        self.write(
            {
                "a.py": "import os  # noqa\n",
                "b.py": "import os  # noqa: F401\n",
                "c.py": "import os  # noqa because it registers signals\n",
                "d.py": "import os  # noqa: E501\n",
                "e.py": "import os  # noqa:F401  # it registers signals\n",
                "f.py": "import os  # noqa: F401 E501\n",
                "g.py": "import os  # noqa: F4011\n",
                "h.py": f"{FILE_NOQA}import os\n",
            }
        )
        names = ["a.py", "b.py", "c.py", "d.py", "e.py", "f.py", "g.py", "h.py"]

        issues = lint.Pyflakes().check(names)

        # Prospector reads a code within each code the comment names
        self.assertEqual([i.path for i in issues], ["c.py", "d.py"])

    def test_a_file_wide_noqa_is_an_issue_even_in_a_string(self) -> None:
        self.write({"a.py": f"x = 1\nTEXT = {FILE_NOQA!r}\n", "b.py": "y = 2\n"})

        issues = lint.FileNoqa().check(["a.py", "b.py"])

        self.assertEqual(
            [(i.path, i.line, i.rule) for i in issues], [("a.py", 2, "noqa file-wide")]
        )

    def test_pylint_reports_with_codacy_s_rules(self) -> None:
        self.write({"a.py": "def f(id):\n    return id\n"})

        issues = lint.Pylint().check(["a.py"])

        self.assertEqual([(i.line, i.rule) for i in issues], [(1, "Pylint W0622")])


class FixTests(FolderTestCase):
    def test_an_unused_import_is_removed(self) -> None:
        self.write({"a.py": "import os\nimport sys\n\nprint(sys)\n"})

        status, out, err = self.main("fix", stdin="a.py\0")

        self.assertEqual(Path("a.py").read_text(), "import sys\n\nprint(sys)\n")
        self.assertIn("Applied 1 fixes", out)
        self.assertEqual(status, 0, out + err)

    def test_an_unsafe_fix_needs_the_option(self) -> None:
        unused = "def f():\n    x = 1\n    return 2\n"
        self.write({"a.py": unused})

        status, out, _ = self.main("fix", "a.py")

        self.assertEqual(Path("a.py").read_text(), unused)
        self.assertIn("No issue Ruff can fix", out)
        self.assertEqual(status, 1)

        status, out, err = self.main("fix", "--unsafe", "a.py")

        self.assertEqual(Path("a.py").read_text(), "def f():\n    return 2\n")
        self.assertEqual(status, 0, out + err)


class FormatTests(FolderTestCase):
    def test_check_prints_the_diff_and_fails(self) -> None:
        self.write({"a.py": "x=1\n"})

        status, out, _ = self.main("format", "--check", stdin="a.py\0")

        self.assertEqual(status, 1)
        self.assertIn("+x = 1", out)
        self.assertEqual(Path("a.py").read_text(), "x=1\n")

    def test_format_applies_ruff_s_default_style(self) -> None:
        self.write({"a.py": "x=1\n"})

        status, _, err = self.main("format", stdin="a.py\0")

        self.assertEqual(status, 0, err)
        self.assertEqual(Path("a.py").read_text(), "x = 1\n")


if __name__ == "__main__":
    unittest.main()
