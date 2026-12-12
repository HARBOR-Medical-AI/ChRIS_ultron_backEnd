"""Run the Python checks of ``just lint``, and fix or format the files it lists.

Codacy fails a pull request on any new issue. This runs the tools behind nearly all its
Python findings. Bandit reads pyproject.toml, as Codacy's does. pyflakes and dodgy are
what Codacy's Prospector runs. Pylint runs with Codacy's plugin and rules. Ruff checks
the docstring and comment rules of pyproject.toml, and comments.py the rest. Every issue
is listed, whatever master has. A line that Prospector reads as a file-wide noqa, in a
string or not, is an issue too. It would hide every pyflakes and dodgy issue there.

    just lint
    just lint-fix [--unsafe]
    just format
    just format-check

The recipes list the files with git on the host. They pass the list on stdin, separated
by NUL characters. A listed path that is not a file is skipped. ``fix`` applies Ruff's
fixes for the pyflakes issues and its safe docstring-layout fixes, then checks. It
applies Ruff's unsafe pyflakes fixes too with ``--unsafe``. ``format`` applies Ruff's
default style, and ``format --check`` prints the diff instead.

Exit status: 0 when clean, 1 on any issue or file to format, 2 when a tool failed. It
is also 2 for a stdin list that names no file here, or a path argument that is no file:
nothing would be checked.
"""

import argparse
import json
import re
import subprocess  # nosec B404 - runs the tools with fixed argument lists
import sys
import tokenize
from abc import ABC, abstractmethod
from collections.abc import Collection, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, TextIO, override

import comments

# The Pylint rules of Codacy's coding standard for CUBE, as its API lists them.
PYLINT_RULES = """
    E0100 E0101 E0102 E0103 E0104 E0105 E0106 E0107 E0108 E0110 E0112 E0113 E0114 E0115
    E0117 E0202 E0203 E0211 E0236 E0238 E0239 E0240 E0241 E0301 E0302 E0601 E0603 E0604
    E0701 E0702 E0704 E0710 E0711 E0712 E1003 E1102 E1111 E1120 E1121 E1123 E1124 E1125
    E1126 E1127 E1132 E1200 E1201 E1205 E1206 E1300 E1301 E1302 E1303 E1304 E1305 E1306
    W0101 W0102 W0106 W0109 W0122 W0123 W0150 W0199 W0221 W0222 W0233 W0410 W0601 W0622
    W0702 W0705 W0711 W1300 W1301 W1302 W1303 W1305 W1306 W1307
""".split()

# A fix can leave another for the next pass: two names of one import statement.
FIX_PASSES = 10

# The width of the rule column in the report.
RULE_WIDTH = 14

# One edit of a Ruff fix, as its JSON gives it.
Edit = dict[str, Any]


@dataclass(frozen=True, order=True)
class Issue:
    """An issue a tool found on a line of a file."""

    path: str
    line: int
    rule: str
    message: str

    @override
    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.rule} {self.message}"


class ToolError(Exception):
    """A tool is missing, failed or printed something other than its report."""


class ToolMissing(ToolError):
    """A tool is not installed where the check runs."""


class Noqa:
    """The noqa comments of a file, read as Codacy's Prospector reads them."""

    # a bare noqa, maybe followed by a comment; a noqa naming codes; a file-wide one
    LINE = re.compile(r"#\s*noqa(\s*#.*)?$", re.IGNORECASE)
    CODES = re.compile(r"#\s*noqa:([^#]*[^# ])(\s*#.*)?$", re.IGNORECASE)
    FILE = re.compile(r"flake8[:=]\s*noqa", re.IGNORECASE)

    def __init__(self, path: str) -> None:
        self.lines = Path(path).read_text(errors="replace").split("\n")
        self.whole_file = any(self.FILE.search(line) for line in self.lines)

    def silences(self, line: int, code: str) -> bool:
        """Tell whether the comments silence an issue of this code on a line."""
        text = self.lines[line - 1] if 0 < line <= len(self.lines) else ""
        if self.whole_file or self.LINE.search(text):
            return True
        named = self.CODES.search(text)
        if named is None:
            return False
        # Prospector matches a code within each code the comment names
        return any(code in c.strip() for c in named[1].split(","))


def execute(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """Run a command and return the finished process, whatever its exit status."""
    try:
        return subprocess.run(  # nosec B603 nosemgrep - fixed argument lists, no shell
            cmd, capture_output=True, text=True, check=False
        )
    except FileNotFoundError:
        raise ToolMissing(f"{cmd[0]} is not installed") from None
    except OSError as e:  # not executable, or built for another platform
        raise ToolError(f"{cmd[0]} could not run: {e.strerror or e}") from None


def run(cmd: Sequence[str], ok: Collection[int] = (0, 1)) -> str:
    """Run a tool and return its output, failing on an unexpected exit status."""
    proc = execute(cmd)
    if proc.returncode not in ok:
        name = " ".join(cmd[:3])
        raise ToolError(
            f"{name} exited {proc.returncode}: {proc.stderr.strip()[-2000:]}"
        )
    return proc.stdout


class Tool(ABC):
    """A checker that reports the issues of Python files."""

    name: ClassVar[str]

    @abstractmethod
    def check(self, files: Sequence[str]) -> list[Issue]:
        """Return the issues the tool finds in these files."""

    def issue(self, path: str, line: int, code: str, message: str) -> Issue:
        """Make an issue of this tool."""
        return Issue(path, line, f"{self.name} {code}", message)


class Bandit(Tool):
    """Bandit with pyproject.toml as its settings, as Codacy runs it."""

    name = "Bandit"

    @override
    def check(self, files: Sequence[str]) -> list[Issue]:
        config = ["-c", "pyproject.toml"] if Path("pyproject.toml").is_file() else []
        report = json.loads(run(["bandit", "-q", *config, "-f", "json", *files]))

        if report["errors"]:
            error = report["errors"][0]
            path = error["filename"].removeprefix("./")
            raise ToolError(f"Bandit could not read {path}: {error['reason']}")
        return [
            self.issue(
                r["filename"].removeprefix("./"),
                r["line_number"],
                r["test_id"],
                r["issue_text"],
            )
            for r in report["results"]
        ]


class Pyflakes(Tool):
    """The pyflakes checks, run by flake8 and filtered as Prospector filters them."""

    name = "pyflakes"
    FORMAT = "%(path)s\t%(row)d\t%(code)s\t%(text)s"

    @override
    def check(self, files: Sequence[str]) -> list[Issue]:
        cmd = ["flake8", "--isolated", "--disable-noqa", "--select=F"]
        out = run([*cmd, f"--format={self.FORMAT}", *files])
        issues = []
        noqa: dict[str, Noqa] = {}

        for row in filter(None, out.splitlines()):
            path, number, code, message = row.split("\t", 3)
            if path not in noqa:
                noqa[path] = Noqa(path)
            if not noqa[path].silences(int(number), code):
                issues.append(self.issue(path, int(number), code, message))
        return issues


class Dodgy(Tool):
    """The dodgy checks for secrets, without the lines Prospector's noqa silences."""

    name = "dodgy"

    @override
    def check(self, files: Sequence[str]) -> list[Issue]:
        try:
            from dodgy.checks import check_file
        except ImportError:
            raise ToolMissing("dodgy is not installed") from None
        issues = []

        for path in files:
            noqa = Noqa(path)
            for number, key, message in check_file(path):
                if not noqa.silences(number, key):
                    issues.append(self.issue(path, number, key, message))
        return issues


class FileNoqa(Tool):
    """The lines that Prospector reads as a file-wide noqa, strings included."""

    name = "noqa"

    @override
    def check(self, files: Sequence[str]) -> list[Issue]:
        issues = []
        for path in files:
            lines = Path(path).read_text(errors="replace").split("\n")
            issues += [
                self.issue(
                    path,
                    number,
                    "file-wide",
                    "Prospector skips every pyflakes and dodgy issue of the file: reword",
                )
                for number, line in enumerate(lines, 1)
                if Noqa.FILE.search(line)
            ]
        return issues


class Pylint(Tool):
    """Pylint with Codacy's plugin and rules, and no settings file of ours."""

    name = "Pylint"

    @override
    def check(self, files: Sequence[str]) -> list[Issue]:
        cmd = [
            "pylint",
            "--persistent=n",
            "--score=n",
            "--jobs=0",
            "--output-format=json2",
            "--load-plugins=pylint_django",
            "--disable=django-installed-checker,django-model-checker",
            "--disable=all",
            f"--enable={','.join(PYLINT_RULES)}",
            *files,
        ]
        # status 32 is a usage error; the lower ones flag findings
        out = run(cmd, ok=range(32))
        return [
            self.issue(m["path"], m["line"], m["messageId"], m["message"])
            for m in json.loads(out)["messages"]
        ]


class Ruff(Tool):
    """Ruff with the settings of pyproject.toml: its docstring and comment rules."""

    name = "Ruff"

    def __init__(self, binary: str = "ruff") -> None:
        self.binary = binary

    @override
    def check(self, files: Sequence[str]) -> list[Issue]:
        # a noqa must not silence the comment rules: the text gets rewritten instead
        cmd = [self.binary, "check", "--no-cache", "--ignore-noqa"]
        cmd += ["--output-format=json", *files]
        out = run(cmd)
        return [
            self.issue(
                self.named(d["filename"]),
                d["location"]["row"],
                d["code"] or "syntax",
                d["message"],
            )
            for d in json.loads(out)
        ]

    @staticmethod
    def named(path: str) -> str:
        """Name a file Ruff reports from the current folder, or in full outside it."""
        try:
            return str(Path(path).relative_to(Path.cwd()))
        except ValueError:
            return path


class Comments(Tool):
    """The rules of comments.py, which Ruff does not have."""

    name = "comments"

    @override
    def check(self, files: Sequence[str]) -> list[Issue]:
        issues = []

        for path in files:
            try:
                found = comments.check_file(path)
            except (SyntaxError, UnicodeDecodeError, tokenize.TokenError) as e:
                raise ToolError(f"comments.py could not read {path}: {e}") from None
            issues += [self.issue(f.path, f.line, f.rule, f.message) for f in found]
        return issues


TOOLS: tuple[Tool, ...] = (
    Bandit(),
    Pyflakes(),
    Dodgy(),
    FileNoqa(),
    Pylint(),
    Ruff(),
    Comments(),
)


def check(files: Sequence[str], tools: Sequence[Tool] = TOOLS) -> list[Issue]:
    """Return the issues every tool finds, sorted by file and line."""
    with ThreadPoolExecutor(len(tools)) as pool:
        found = list(pool.map(lambda tool: tool.check(files), tools))
    return sorted(issue for issues in found for issue in issues)


def report(issues: Sequence[Issue], files: int, out: TextIO | None = None) -> None:
    """Print the issues by file, then how many there are."""
    out = out or sys.stdout
    width = max([RULE_WIDTH, *(len(i.rule) for i in issues)])
    path = None

    for issue in issues:
        if issue.path != path:
            path = issue.path
            print(f"\n{path}", file=out)
        print(f"  {issue.line:>5}  {issue.rule:<{width}} {issue.message}", file=out)

    where = f"{files} Python files"
    print(
        f"\n{len(issues)} issues in {where}" if issues else f"No issues in {where}",
        file=out,
    )


def subject(message: str, line: int) -> str | int:
    """Return what a pyflakes message is about: the name it quotes, else its line."""
    match = re.search(r"['`]([^'`]+)['`]", message)
    return match.group(1).split(" as ")[0] if match else line


def span(edit: Edit) -> tuple[tuple[int, int], tuple[int, int]]:
    """Return where an edit starts and ends, as (row, column) pairs."""
    start, end = edit["location"], edit["end_location"]
    return (start["row"], start["column"]), (end["row"], end["column"])


def overlaps(edits: Sequence[Edit], others: Sequence[Edit]) -> bool:
    """Tell whether two lists of edits change some text in common."""
    return any(
        s < e2 and s2 < e for s, e in map(span, edits) for s2, e2 in map(span, others)
    )


def apply_edits(path: str | Path, edits: Sequence[Edit]) -> None:
    """Apply Ruff's edits to a file.

    Rows and columns start at 1 and count code points, and an edit's end is exclusive.
    Rows end at any line end, as Ruff's do, and the line ends stay as they are. A byte
    order mark stays in front: Ruff's columns leave it out.
    """
    with open(path, encoding="utf-8", newline="") as f:
        text = f.read()

    bom = "﻿" if text.startswith("﻿") else ""
    text = text[len(bom) :]
    starts = [0, *(m.end() for m in re.finditer(r"\r\n|\r|\n", text))]

    for edit in sorted(edits, key=span, reverse=True):
        (row, col), (end_row, end_col) = span(edit)
        start, end = starts[row - 1] + col - 1, starts[end_row - 1] + end_col - 1
        text = text[:start] + (edit.get("content") or "") + text[end:]

    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(bom + text)


class Fixer:
    """Apply Ruff's fixes to the pyflakes issues flake8 reports, and to nothing else.

    Ruff's rules of the F family are not quite pyflakes. So each issue flake8 reports
    takes the fix Ruff gives for its file, rule and name, the one nearest its line.
    """

    def __init__(self, unsafe: bool) -> None:
        self.unsafe = unsafe

    def fix(self, files: Sequence[str]) -> int:
        """Apply fixes until none is left, and return how many were applied."""
        applied = 0

        for _ in range(FIX_PASSES):
            issues = Pyflakes().check(files)
            fixes = self.ruff_fixes(sorted({i.path for i in issues})) if issues else {}
            chosen: dict[str, list[Edit]] = {}

            for issue in issues:
                edits = self.nearest(fixes, issue)

                if edits is None or overlaps(chosen.get(issue.path, []), edits):
                    continue
                chosen.setdefault(issue.path, []).extend(edits)
                applied += 1

            if not chosen:
                break
            for path, edits in chosen.items():
                apply_edits(path, edits)
        return applied

    def ruff_fixes(
        self, files: Sequence[str]
    ) -> dict[tuple, list[tuple[int, list[Edit]]]]:
        """Return Ruff's fixes for the F rules, by file, rule and subject.

        Each fix is a pair of its row and its edits. An unsafe fixer keeps unsafe fixes
        too, else only safe ones are kept.
        """
        cmd = [
            "ruff",
            "check",
            "--isolated",
            "--no-cache",
            "--select=F",
            "--output-format=json",
        ]
        fixes: dict[tuple, list[tuple[int, list[Edit]]]] = {}

        for d in json.loads(run([*cmd, *files])):
            fix = d.get("fix")

            if fix and fix["edits"] and (self.unsafe or fix["applicability"] == "safe"):
                path = Ruff.named(d["filename"])
                row = d["location"]["row"]
                key = (path, d["code"], subject(d["message"], row))
                fixes.setdefault(key, []).append((row, fix["edits"]))
        return fixes

    @staticmethod
    def nearest(
        fixes: dict[tuple, list[tuple[int, list[Edit]]]], issue: Issue
    ) -> list[Edit] | None:
        """Take out the fix for the issue's name that is nearest its line, if any."""
        key = (issue.path, issue.rule.split()[1], subject(issue.message, issue.line))
        candidates = fixes.get(key, [])

        if not candidates:
            return None
        best = min(candidates, key=lambda c: abs(c[0] - issue.line))
        candidates.remove(best)
        return best[1]


def fix_docstring_layout(files: Sequence[str]) -> None:
    """Apply Ruff's safe fixes for the rules of pyproject.toml: docstring layout."""
    run(["ruff", "check", "--no-cache", "--fix", "--silent", *files])


def format_files(files: Sequence[str], check_only: bool) -> int:
    """Apply Ruff's default style, or print its diff, and return Ruff's exit status."""
    options = ["--check", "--diff"] if check_only else []
    proc = execute(["ruff", "format", "--isolated", "--no-cache", *options, *files])
    sys.stdout.write(proc.stdout)
    sys.stderr.write(proc.stderr)
    return proc.returncode


def command_line() -> argparse.ArgumentParser:
    """Return the parser of the command line."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="list every issue")
    fix = commands.add_parser(
        "fix", help="apply Ruff's fixes to pyflakes and layout issues, then check"
    )
    fix.add_argument(
        "--unsafe", action="store_true", help="apply Ruff's unsafe fixes too"
    )
    fmt = commands.add_parser("format", help="apply Ruff's default style")
    fmt.add_argument(
        "--check", action="store_true", help="print the diff instead, exit 1 if any"
    )

    for command in commands.choices.values():
        command.add_argument(
            "paths", nargs="*", help="files to check (default: a list on stdin)"
        )
    return parser


def main(argv: Sequence[str] | None = None, stdin: TextIO | None = None) -> int:
    """Run a command and return its exit status."""
    args = command_line().parse_args(argv)
    try:
        files = comments.files_to_check(args.paths, stdin or sys.stdin)
    except comments.FileListError as e:
        print(e, file=sys.stderr)
        return 2
    try:
        if args.command == "format":
            return format_files(files, args.check)
        if args.command == "fix":
            applied = Fixer(args.unsafe).fix(files)
            print(f"Applied {applied} fixes" if applied else "No issue Ruff can fix")
            fix_docstring_layout(files)

        issues = check(files)
        report(issues, len(files))
        return 1 if issues else 0
    except ToolMissing as e:
        print(f"error: {e}: `just build` makes a new dev image", file=sys.stderr)
        return 2
    except (ToolError, OSError, ValueError, KeyError) as e:
        # a tool that crashed or printed something other than its JSON
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
