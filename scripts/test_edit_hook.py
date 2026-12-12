"""Tests of scripts/edit_hook.py, run in the dev image by ``just scripts-test``."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

import edit_hook

LONG = " ".join(["word"] * 26)


class EditHookTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.project = Path(directory.name)
        patch = mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(self.project)})
        patch.start()
        self.addCleanup(patch.stop)

    def run_hook(self, path: Path) -> tuple[int, str]:
        event = {"tool_name": "Edit", "tool_input": {"file_path": str(path)}}
        err = io.StringIO()
        with redirect_stderr(err):
            status = edit_hook.main(json.dumps(event))
        return status, err.getvalue()

    def test_a_file_that_is_not_python_passes(self) -> None:
        path = self.project / "notes.md"
        path.write_text(f"{LONG}.\n")

        self.assertEqual(self.run_hook(path), (0, ""))

    def test_a_clean_file_passes(self) -> None:
        path = self.project / "a.py"
        path.write_text("x = 1  # short\n")

        self.assertEqual(self.run_hook(path), (0, ""))

    def test_a_finding_goes_back_to_claude_with_status_2(self) -> None:
        path = self.project / "a.py"
        path.write_text(f"# {LONG}.\nx = 1\n")

        status, err = self.run_hook(path)

        self.assertEqual(status, 2)
        self.assertIn(f"{path}:1: comments long-sentence", err)

    def test_ruff_s_findings_join_when_the_venv_has_ruff(self) -> None:
        path = self.project / "a b.py"
        path.write_text("x = 1\n")
        report = [
            {
                "filename": str(path.resolve()),
                "location": {"row": 1},
                "code": "D401",
                "message": "First line should be imperative",
            }
        ]
        (self.project / "report.json").write_text(json.dumps(report))
        ruff = self.project / ".venv" / "bin" / "ruff"
        ruff.parent.mkdir(parents=True)
        ruff.write_text(f'#!/bin/sh\ncat "{self.project}/report.json"\nexit 1\n')
        ruff.chmod(0o755)

        status, err = self.run_hook(path)

        self.assertEqual(status, 2)
        self.assertIn("a b.py:1: Ruff D401 First line should be imperative", err)

    def test_a_ruff_that_cannot_run_is_shown_to_the_user(self) -> None:
        ruff = self.project / ".venv" / "bin" / "ruff"
        ruff.parent.mkdir(parents=True)
        ruff.write_text("#!/bin/sh\n")  # not executable
        path = self.project / "a.py"
        path.write_text("x = 1  # short\n")

        status, err = self.run_hook(path)

        self.assertEqual(status, 1)
        self.assertIn("could not run", err)
        self.assertNotIn("just build", err)

    def test_a_ruff_that_fails_is_shown_to_the_user_apart(self) -> None:
        ruff = self.project / ".venv" / "bin" / "ruff"
        ruff.parent.mkdir(parents=True)
        ruff.write_text("#!/bin/sh\necho broken >&2\nexit 2\n")
        ruff.chmod(0o755)
        clean = self.project / "a.py"
        clean.write_text("x = 1  # short\n")
        flagged = self.project / "b.py"
        flagged.write_text(f"# {LONG}.\nx = 1\n")

        status, err = self.run_hook(clean)

        self.assertEqual(status, 1)
        self.assertIn("edit_hook: the .venv's Ruff checked nothing", err)
        self.assertIn("`uv sync` repairs it", err)
        self.assertNotIn("comment rules", err)

        status, err = self.run_hook(flagged)

        self.assertEqual(status, 2)
        self.assertIn("edit_hook: the .venv's Ruff checked nothing", err)
        self.assertIn(f"{flagged}:1: comments long-sentence", err)

    def test_a_file_that_does_not_parse_goes_back_to_claude(self) -> None:
        path = self.project / "a.py"
        path.write_text("def (:\n")

        status, err = self.run_hook(path)

        self.assertEqual(status, 2)
        self.assertIn("comments.py could not read", err)

    def test_a_file_of_another_project_passes(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "a.py"
        path.write_text(f"# {LONG}.\nx = 1\n")

        self.assertEqual(self.run_hook(path), (0, ""))

    def test_an_empty_event_passes(self) -> None:
        self.assertEqual(edit_hook.main("\n"), 0)

    def test_an_old_python_hands_over_to_the_venv_s_once(self) -> None:
        python = self.project / ".venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text("")
        done = mock.Mock(returncode=0)

        with mock.patch.object(edit_hook, "MIN_PYTHON", (99,)):
            with mock.patch.object(
                edit_hook.subprocess, "run", return_value=done
            ) as run:
                self.assertEqual(edit_hook.main("{}"), 0)
                self.assertEqual(run.call_args.kwargs["env"][edit_hook.CHILD], "1")

                with mock.patch.dict(os.environ, {edit_hook.CHILD: "1"}):
                    self.assertEqual(edit_hook.main("{}"), 0)
                run.assert_called_once()


if __name__ == "__main__":
    unittest.main()
