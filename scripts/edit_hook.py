"""Check the comments of a Python file that Claude Code edited: a PostToolUse hook.

Claude Code passes the event as JSON on stdin. The hook runs the rules of comments.py,
and Ruff's docstring rules when the project's .venv has Ruff. Exit status 2 shows the
findings to Claude right after the edit, so it fixes them at once. Exit status 1 shows
the user that the .venv's Ruff failed. Exit status 0 lets the edit pass. A file outside
the project passes: another project has rules of its own.

The hook runs on the host, with whatever ``python3`` is there. Parsing CUBE's code takes
Python 3.12: an older one hands over to the .venv's Python, or else checks nothing. This
file keeps to syntax that older ones read.
"""

from __future__ import annotations

import json
import os
import subprocess  # nosec B404 - runs this hook again with a fixed argument list
import sys
from pathlib import Path

MIN_PYTHON = (3, 12)

# set on the hook that the .venv's Python runs, so that one never hands over again
CHILD = "CUBE_EDIT_HOOK_CHILD"


def project_dir() -> Path:
    """Return the top of the project, as Claude Code gives it."""
    return Path(os.environ.get("CLAUDE_PROJECT_DIR") or Path(__file__).parent.parent)


def edited_file(event: dict, project: Path) -> Path | None:
    """Return the project's Python file that an edit wrote, if there is one."""
    path = Path((event.get("tool_input") or {}).get("file_path") or "")
    if path.suffix != ".py" or not path.is_file():
        return None
    try:
        path.resolve().relative_to(project.resolve())
    except ValueError:
        return None
    return path


def check(path: Path, project: Path) -> tuple[list[str], str | None]:
    """Return the findings of the comment rules in a file, and Ruff's if it is there.

    Also return why the .venv's Ruff checked nothing, when it failed.
    """
    import lint  # only here: it takes Python 3.12

    findings = []
    try:
        findings += [str(issue) for issue in lint.Comments().check([str(path)])]
    except lint.ToolError as e:  # a file that does not parse
        findings.append(f"{path}: {e}")

    ruff = project / ".venv" / "bin" / "ruff"
    if not ruff.is_file():
        return findings, None
    try:
        findings += [str(issue) for issue in lint.Ruff(str(ruff)).check([str(path)])]
    except lint.ToolError as e:
        return findings, f"the .venv's Ruff checked nothing ({e}): `uv sync` repairs it"
    return findings, None


def main(raw: str) -> int:
    """Check the file of an edit event and return the hook's exit status."""
    project = project_dir()

    if sys.version_info < MIN_PYTHON:
        python = project / ".venv" / "bin" / "python"
        if os.environ.get(CHILD) or not python.is_file():
            return 0
        proc = subprocess.run(  # nosec B603 nosemgrep - this hook, run again
            [str(python), __file__],  # nosemgrep - this hook, with the project's Python
            input=raw,
            text=True,
            check=False,
            env={**os.environ, CHILD: "1"},
        )
        return proc.returncode

    path = edited_file(json.loads(raw.strip() or "{}"), project)
    if path is None:
        return 0
    findings, ruff_failure = check(path, project)
    if ruff_failure:
        print(f"edit_hook: {ruff_failure}", file=sys.stderr)
    if not findings:
        return 1 if ruff_failure else 0

    print(
        "The comment rules (CLAUDE.md, Comments and docstrings) flag this edit:",
        *findings,
        sep="\n",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.stdin.read()))
