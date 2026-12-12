"""Check that comments and docstrings stay short: the rules Ruff does not have.

``just lint`` runs these rules, and so does the Claude Code hook (edit_hook.py).

- **small-docstring**: a function of 5 code lines or fewer gets a one-line docstring.
- **own-name**: such a docstring puts no name of the function's own code in backticks.
- **long-sentence**: a sentence has 25 words and 2 commas at most.
- **long-comment**: a block of comment lines has 3 lines at most.
- **override-summary**: a method's summary says what it does, not that it overrides.
  ``@override`` says that.

The code lines of a function are its lines after the docstring that hold code. A stub
keeps its docstring as a contract. That is an abstract method, or a body that only holds
``...``, ``pass`` or ``raise NotImplementedError``. A docstring alone is a stub too.
A name of its own code is a parameter or a name that its body uses. Such a name is a
variable, attribute, keyword or string. ``None``, ``True`` and ``False`` count too.
A backticked span counts when every name in it is one of those.

Sentences are read in docstrings and comment blocks. Backticked code, a URL and a dotted
name count as one word. A comma between digits does not count. Each list item stands
apart, and so does each item of a section such as ``Args:``. Code blocks, doctest lines,
section headers and pragmas are left out. A comment block is a run of full-line comments
at one indentation. Its lines are read as one text.

    python scripts/comments.py [paths]

With no path, the paths come on stdin, separated by NUL characters. Each finding prints
as ``path:line: rule message``. Exit status: 0 when clean, 1 on findings, 2 when a file
cannot be read or nothing would be checked.
"""

import ast
import bisect
import inspect
import itertools
import io
import re
import sys
import tokenize
from abc import ABC, abstractmethod
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import ClassVar, TextIO, override

MAX_WORDS = 25
MAX_COMMAS = 2
MAX_BLOCK_LINES = 3
SMALL_FUNCTION_LINES = 5

# A backticked span, with a role prefix such as :class: when there is one.
SPAN = re.compile(r"(?::[\w.]+:)?(``[^`]+``|`[^`]+`)")
# the end of a word, without its trailing punctuation
WORD_END = r"(?=[.,;:!?)\]]*(?:\s|$))"
URL = re.compile(r"https?://\S+?" + WORD_END)
# A word with an inner dot, such as core/models.py, 6.0.8 or e.g.
DOTTED = re.compile(r"\S*\w\.\w\S*?" + WORD_END)
IDENTIFIER = re.compile(r"[A-Za-z_]\w*")
# A sentence ends at a stop before a space and a capital, a digit, a mark or the end.
SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9`'\"(\[]|$)")
ABBREVIATIONS = ("e.g.", "i.e.", "etc.", "vs.", "cf.")
LIST_ITEM = re.compile(
    r"\s*([-*+•]\s|\d+[.)]\s|:(param|returns?|raises?|rtype|type)\b)"
)
BULLET = re.compile(r"([-*+•]|\d+[.)])\s+")
SECTION_HEADER = re.compile(r"\s*[A-Z][\w ]{0,30}:?\s*$")
UNDERLINE = re.compile(r"\s*([-=~^])\1{2,}\s*$")
FENCE = re.compile(r"\s*```")
PRAGMA = re.compile(r"#\s*(noqa|nosec|type:|pylint:|fmt:|ruff:|pragma|nosemgrep)")
OVERRIDE = re.compile(r"overrid", re.IGNORECASE)

Function = ast.FunctionDef | ast.AsyncFunctionDef
Documented = ast.Module | ast.ClassDef | Function


@dataclass(frozen=True, order=True)
class Finding:
    """A rule that a line of a file breaks."""

    path: str
    line: int
    rule: str
    message: str

    @override
    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.rule} {self.message}"


@dataclass(frozen=True)
class Sentence:
    """A sentence of prose, with the line it starts on."""

    line: int
    text: str

    @cached_property
    def masked(self) -> str:
        """Return the text with code, URLs and dotted names each as one word."""
        text = SPAN.sub(" CODE ", self.text)
        text = URL.sub(" URL ", text)
        return DOTTED.sub(" NAME ", text)

    @property
    def words(self) -> int:
        """Count the words: tokens with a letter or a digit."""
        return sum(1 for token in self.masked.split() if re.search(r"\w", token))

    @property
    def commas(self) -> int:
        """Count the commas, but not those between digits."""
        return len(re.findall(r"(?<!\d),|,(?!\d)", self.masked))


class Prose:
    """Text of a docstring or a comment block, read as sentences."""

    def __init__(self, lines: Sequence[str], first_line: int) -> None:
        self.lines = lines
        self.first_line = first_line

    def units(self) -> Iterator[tuple[int, list[str]]]:
        """Yield the paragraphs and list items: each one's first line and its lines."""
        unit: list[str] = []
        start = 0
        in_fence = in_literal = in_section = False
        literal_indent = 0
        item_indent: int | None = None

        for number, line in enumerate(self.lines, self.first_line):
            stripped = line.strip()
            indent = len(line) - len(line.lstrip())

            if FENCE.match(line):
                in_fence = not in_fence
                yield from self._flush(unit, start)
                unit = []
                continue
            if in_fence:
                continue
            if in_literal:
                if not stripped or indent > literal_indent:
                    continue
                in_literal = False
            if not stripped or stripped.startswith((">>>", "...")):
                yield from self._flush(unit, start)
                unit, in_section = [], False
                continue
            if in_section and indent > 0:
                # an item of a section such as Args:, deeper lines continue it
                if item_indent is None or indent <= item_indent:
                    yield from self._flush(unit, start)
                    unit, item_indent = [], indent
            elif in_section:
                yield from self._flush(unit, start)
                unit, in_section = [], False
            elif not unit and indent >= 4 and number > self.first_line:
                continue  # an indented block after a blank line is code
            if UNDERLINE.match(line) or (not unit and self._is_header(line)):
                yield from self._flush(unit, start)
                unit = []
                in_section, item_indent = stripped.endswith(":"), None
                continue
            if LIST_ITEM.match(line):
                yield from self._flush(unit, start)
                unit = []
                stripped = BULLET.sub("", stripped, count=1)
            if not unit:
                start = number
            unit.append(stripped)
            if stripped.endswith("::"):
                yield from self._flush(unit, start)
                unit = []
                in_literal, literal_indent = True, indent
        yield from self._flush(unit, start)

    def sentences(self) -> Iterator[Sentence]:
        """Yield the sentences of each unit, each with the line it starts on."""
        for start, lines in self.units():
            # the offset in the joined text where each line ends
            ends = list(itertools.accumulate(len(line) + 1 for line in lines))
            for offset, part in self._split(" ".join(lines)):
                yield Sentence(start + bisect.bisect_right(ends, offset), part)

    @staticmethod
    def _flush(unit: list[str], start: int) -> Iterator[tuple[int, list[str]]]:
        if unit:
            yield start, unit

    @staticmethod
    def _is_header(line: str) -> bool:
        """Tell whether a line alone is a section header, such as ``Notes``."""
        stripped = line.strip()
        return (
            bool(SECTION_HEADER.match(line))
            and len(stripped.split()) <= 3
            and (stripped.endswith(":") or stripped.istitle())
        )

    @staticmethod
    def _split(text: str) -> list[tuple[int, str]]:
        """Split a text into sentences, each with its offset in the text."""
        # the masks keep the abbreviations and backticked code whole, at their length
        masked = text
        for abbreviation in ABBREVIATIONS:
            masked = masked.replace(abbreviation, abbreviation.replace(".", "\0"))
        masked = SPAN.sub(lambda m: re.sub(r"\s", "\1", m[0]), masked)
        parts, begin = [], 0

        for end in SENTENCE_END.finditer(masked):
            parts.append((begin, text[begin : end.start()]))
            begin = end.end()
        parts.append((begin, text[begin:]))
        return [(offset, part) for offset, part in parts if part.strip()]


@dataclass(frozen=True)
class Docstring:
    """A docstring, its owner and the line its text starts on."""

    owner: ast.AST
    text: str
    line: int

    @property
    def prose(self) -> Prose:
        return Prose(self.text.split("\n"), self.line)


@dataclass(frozen=True)
class CommentBlock:
    """A run of comment lines, each with its number, without the leading marks."""

    lines: tuple[tuple[int, str], ...]

    @property
    def prose(self) -> Prose:
        return Prose([text for _, text in self.lines], self.lines[0][0])


def docstring_of(node: Documented) -> tuple[ast.Expr, str] | None:
    """Return the statement that holds a node's docstring, and its raw text."""
    raw = ast.get_docstring(node, clean=False)
    first = node.body[0] if node.body else None
    if raw is None or not isinstance(first, ast.Expr):
        return None
    return first, raw


def after_docstring(function: Function) -> list[ast.stmt]:
    """Return the statements of a function's body that follow its docstring."""
    return function.body[1:] if docstring_of(function) else function.body


class Module:
    """A parsed Python file: its docstrings, functions and comment blocks."""

    def __init__(self, path: str, text: str) -> None:
        self.path = path
        self.text = text
        self.lines = text.split("\n")
        self.tree = ast.parse(text, path)

    @classmethod
    def read(cls, path: str) -> "Module":
        return cls(path, Path(path).read_text(encoding="utf-8-sig"))

    @cached_property
    def docstrings(self) -> tuple[Docstring, ...]:
        """Return the docstrings of the module, its classes and its functions."""
        found = []
        for node in ast.walk(self.tree):
            if not isinstance(node, Documented):
                continue
            docstring = docstring_of(node)
            if docstring is None:
                continue
            statement, raw = docstring
            # the lines before the text: a summary under the opening quotes
            offset = len(raw) - len(raw.lstrip("\n"))
            found.append(
                Docstring(node, inspect.cleandoc(raw), statement.lineno + offset)
            )
        return tuple(found)

    @cached_property
    def methods(self) -> set[ast.AST]:
        """Return the functions defined right in a class body."""
        return {
            node
            for cls in ast.walk(self.tree)
            if isinstance(cls, ast.ClassDef)
            for node in cls.body
            if isinstance(node, Function)
        }

    def code_lines(self, function: Function) -> int:
        """Count a function's lines after its docstring that hold code."""
        docstring = docstring_of(function)
        start = (docstring[0].end_lineno or 0) if docstring else function.lineno
        end = function.end_lineno or start
        lines = self.lines[start:end]
        return sum(
            1 for line in lines if line.strip() and not line.strip().startswith("#")
        )

    @cached_property
    def comment_blocks(self) -> tuple[CommentBlock, ...]:
        """Return the runs of full-line comments, and each trailing comment alone."""
        return tuple(self._comment_blocks())

    def _comment_blocks(self) -> Iterator[CommentBlock]:
        run: list[tuple[int, str]] = []
        column = -1
        previous = 0

        for token in tokenize.generate_tokens(io.StringIO(self.text).readline):
            if token.type != tokenize.COMMENT:
                continue
            number, col = token.start
            text = token.string
            if (number == 1 and text.startswith("#!")) or (
                number <= 2 and re.search(r"coding[:=]", text)
            ):
                continue
            if PRAGMA.match(text):
                continue
            full_line = not self.lines[number - 1][:col].strip()
            # the indentation after the mark stays: an indented example reads as code
            body = re.sub(r"^#+ ?", "", text).rstrip()

            if not full_line:
                yield from self._close(run)
                run = []
                yield CommentBlock(((number, body),))
                continue
            if run and (number != previous + 1 or col != column):
                yield from self._close(run)
                run = []
            run.append((number, body))
            column, previous = col, number
        yield from self._close(run)

    @staticmethod
    def _close(run: list[tuple[int, str]]) -> Iterator[CommentBlock]:
        if run:
            yield CommentBlock(tuple(run))

    def own_names(self, function: Function) -> set[str]:
        """Return the parameters and the names the function's code uses."""
        arguments = function.args
        names = {
            a.arg
            for a in [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]
        }
        names |= {a.arg for a in (arguments.vararg, arguments.kwarg) if a}

        for statement in after_docstring(function):
            for node in ast.walk(statement):
                if isinstance(node, ast.Name):
                    names.add(node.id)
                elif isinstance(node, ast.Attribute):
                    names.add(node.attr)
                elif isinstance(node, ast.keyword) and node.arg:
                    names.add(node.arg)
                elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                    names.add(node.value)
                elif isinstance(node, ast.Constant) and node.value in (
                    None,
                    True,
                    False,
                ):
                    names.add(repr(node.value))
        return names


def is_placeholder(node: ast.stmt) -> bool:
    """Tell whether a statement only stands for code to write elsewhere."""
    if isinstance(node, ast.Raise) and node.exc is not None:
        error = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
        return isinstance(error, ast.Name) and error.id == "NotImplementedError"
    return isinstance(node, ast.Pass) or (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and node.value.value is Ellipsis
    )


def is_stub(function: Function) -> bool:
    """Tell whether a function is an interface to implement elsewhere."""
    abstract = any(
        (isinstance(d, ast.Name) and d.id == "abstractmethod")
        or (isinstance(d, ast.Attribute) and d.attr == "abstractmethod")
        for d in function.decorator_list
    )
    return abstract or all(map(is_placeholder, after_docstring(function)))


class Rule(ABC):
    """A rule that the comments and docstrings of a module must follow."""

    name: ClassVar[str]

    @abstractmethod
    def check(self, module: Module) -> Iterator[Finding]:
        """Yield the findings of the rule in a module."""

    def finding(self, module: Module, line: int, message: str) -> Finding:
        return Finding(module.path, line, self.name, message)


class SmallFunctionRule(Rule, ABC):
    """A rule about the docstrings of small functions."""

    @override
    def check(self, module: Module) -> Iterator[Finding]:
        for docstring in module.docstrings:
            function = docstring.owner
            if not isinstance(function, Function):
                continue
            lines = module.code_lines(function)
            # a stub has no code: its docstring is the contract of what implements it
            if lines <= SMALL_FUNCTION_LINES and not is_stub(function):
                yield from self.check_small(module, function, docstring, lines)

    @abstractmethod
    def check_small(
        self,
        module: Module,
        function: Function,
        docstring: Docstring,
        lines: int,
    ) -> Iterator[Finding]:
        """Yield the findings of a small function's docstring."""


class SmallFunctionDocstring(SmallFunctionRule):
    name = "small-docstring"

    @override
    def check_small(
        self,
        module: Module,
        function: Function,
        docstring: Docstring,
        lines: int,
    ) -> Iterator[Finding]:
        if "\n" in docstring.text:
            yield self.finding(
                module,
                docstring.line,
                f"{function.name} has {lines} code lines: its docstring takes one line",
            )


class OwnNameInBackticks(SmallFunctionRule):
    name = "own-name"

    @override
    def check_small(
        self,
        module: Module,
        function: Function,
        docstring: Docstring,
        lines: int,
    ) -> Iterator[Finding]:
        names = module.own_names(function)

        for match in SPAN.finditer(docstring.text):
            identifiers = IDENTIFIER.findall(match[1])
            if identifiers and all(i in names for i in identifiers):
                yield self.finding(
                    module,
                    docstring.line,
                    f"{match[0]} names the code of {function.name}, which is right "
                    "below: say what it is for instead",
                )
                return


class SentenceLength(Rule):
    name = "long-sentence"

    @override
    def check(self, module: Module) -> Iterator[Finding]:
        proses = [d.prose for d in module.docstrings]
        proses += [b.prose for b in module.comment_blocks]

        for prose in proses:
            for sentence in prose.sentences():
                words, commas = sentence.words, sentence.commas
                if words > MAX_WORDS or commas > MAX_COMMAS:
                    start = " ".join(sentence.text.split()[:6])
                    yield self.finding(
                        module,
                        sentence.line,
                        f"{words} words and {commas} commas ({MAX_WORDS} and "
                        f"{MAX_COMMAS} at most): {start} ...",
                    )


class CommentBlockLength(Rule):
    name = "long-comment"

    @override
    def check(self, module: Module) -> Iterator[Finding]:
        for block in module.comment_blocks:
            if len(block.lines) > MAX_BLOCK_LINES:
                yield self.finding(
                    module,
                    block.lines[0][0],
                    f"{len(block.lines)} comment lines ({MAX_BLOCK_LINES} at most): "
                    "a longer explanation goes in a docstring",
                )


class OverrideSummary(Rule):
    name = "override-summary"

    @override
    def check(self, module: Module) -> Iterator[Finding]:
        for docstring in module.docstrings:
            owner = docstring.owner
            if not isinstance(owner, Function) or owner not in module.methods:
                continue
            if OVERRIDE.match(docstring.text):
                yield self.finding(
                    module,
                    docstring.line,
                    f"the summary of {owner.name} says that it overrides: say what it "
                    "does, and mark it with @override",
                )


RULES: tuple[Rule, ...] = (
    SmallFunctionDocstring(),
    OwnNameInBackticks(),
    SentenceLength(),
    CommentBlockLength(),
    OverrideSummary(),
)


def check_module(module: Module, rules: Sequence[Rule] = RULES) -> list[Finding]:
    """Return the findings of every rule in a module, sorted by line."""
    return sorted(finding for rule in rules for finding in rule.check(module))


def check_file(path: str) -> list[Finding]:
    """Return the findings of every rule in a file."""
    return check_module(Module.read(path))


def listed_names(stream: TextIO) -> list[str]:
    """Return the names of a NUL-separated list."""
    return [name for name in stream.read().split("\0") if name]


class FileListError(ValueError):
    """The files given to check name nothing to check."""


def files_to_check(paths: Sequence[str], stdin: TextIO) -> list[str]:
    """Return the files named, or else those of the stdin list that are here.

    Raise FileListError when nothing would be checked. That is when a path is no file,
    when the stdin list is empty, or when it names no file here. Ruff and flake8, given
    no file, would check the current folder.
    """
    if paths:
        missing = [path for path in paths if not Path(path).is_file()]
        if missing:
            raise FileListError(f"Not a file: {', '.join(missing)}")
        return list(paths)
    names = listed_names(stdin)
    if not names:
        raise FileListError("No file listed on stdin: is this a git checkout?")
    files = sorted({name for name in names if Path(name).is_file()})
    if not files:
        raise FileListError("No listed file is here: is the checkout mounted?")
    return files


def main(argv: Sequence[str] | None = None, stdin: TextIO | None = None) -> int:
    """Check the files named, or listed on stdin, and return the exit status."""
    try:
        paths = files_to_check(
            sys.argv[1:] if argv is None else argv, stdin or sys.stdin
        )
    except FileListError as e:
        print(e, file=sys.stderr)
        return 2
    findings: list[Finding] = []
    failed = False

    for path in paths:
        try:
            findings += check_file(path)
        except (
            OSError,
            SyntaxError,
            UnicodeDecodeError,
            ValueError,
            tokenize.TokenError,
        ) as e:
            print(f"error: {path}: {e}", file=sys.stderr)
            failed = True
    for finding in findings:
        print(finding)
    return 2 if failed else 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
