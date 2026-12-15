"""Tests of scripts/comments.py, run in the dev image by ``just scripts-test``."""

import io
import tempfile
import textwrap
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import comments


def findings(source: str) -> list[tuple[int, str]]:
    """Return the line and rule of each finding in a module's source."""
    module = comments.Module("m.py", textwrap.dedent(source))
    return [(f.line, f.rule) for f in comments.check_module(module)]


def sentences(text: str) -> list[str]:
    """Return the sentences of a docstring's text."""
    prose = comments.Prose(textwrap.dedent(text).strip("\n").split("\n"), 1)
    return [s.text for s in prose.sentences()]


LONG = " ".join(["word"] * 26)


class SmallFunctionDocstringTests(unittest.TestCase):
    def test_a_small_function_gets_a_one_line_docstring(self) -> None:
        source = '''
            def f(x):
                """Return twice x.

                It doubles.
                """
                return 2 * x
        '''
        self.assertEqual(findings(source), [(3, "small-docstring")])

    def test_a_function_of_six_code_lines_may_say_more(self) -> None:
        body = "\n".join(f"                y{i} = x" for i in range(6))
        source = f'''
            def f(x):
                """Return x.

                It copies.
                """
{body}
        '''
        self.assertEqual(findings(source), [])

    def test_blank_and_comment_lines_are_no_code(self) -> None:
        source = '''
            def f(x):
                """Return x.

                It copies.
                """
                # a comment

                return x
        '''
        self.assertEqual(findings(source), [(3, "small-docstring")])

    def test_a_stub_keeps_its_docstring_as_a_contract(self) -> None:
        source = '''
            import abc

            class Storage(abc.ABC):
                @abc.abstractmethod
                def ls(self, path):
                    """List ``path``.

                    Each backend lists it its own way.
                    """

                def walk(self, folder):
                    """Walk ``folder``.

                    The managers walk it.
                    """
                    ...

                def copy(self, path):
                    """Copy ``path``.

                    Each backend copies it its own way.
                    """
                    raise NotImplementedError("a backend copies")

                def move(self, path):
                    """Move ``path``.

                    Each backend moves it its own way.
                    """
        '''
        self.assertEqual(findings(source), [])


class OwnNameInBackticksTests(unittest.TestCase):
    def test_a_parameter_in_backticks_is_flagged(self) -> None:
        source = '''
            def f(path):
                """Return ``path`` without slashes."""
                return path.strip("/")
        '''
        self.assertEqual(findings(source), [(3, "own-name")])

    def test_a_name_of_the_body_in_backticks_is_flagged(self) -> None:
        source = '''
            def f(d):
                """Return the ``NanoCpus`` limit."""
                return d["NanoCpus"]
        '''
        self.assertEqual(findings(source), [(3, "own-name")])

    def test_a_constant_of_the_body_in_backticks_is_flagged(self) -> None:
        source = '''
            def f(x):
                """Return ``None`` for a missing x."""
                return None
        '''
        self.assertEqual(findings(source), [(3, "own-name")])

    def test_a_name_from_elsewhere_is_allowed(self) -> None:
        source = '''
            def f(x):
                """Return x as ``core.storage.StorageManager`` stores it."""
                return x
        '''
        self.assertEqual(findings(source), [])


class OverrideSummaryTests(unittest.TestCase):
    def test_a_summary_that_says_it_overrides_is_flagged(self) -> None:
        source = '''
            class A(B):
                def f(self):
                    """Overriden to append a template."""
                    return 1

                def g(self):
                    """Override the query to filter the rows."""
                    return 2

                def h(self):
                    """Append a template."""
                    return 3
        '''
        self.assertEqual(
            findings(source), [(4, "override-summary"), (8, "override-summary")]
        )

    def test_an_async_method_is_checked_and_a_function_is_not(self) -> None:
        source = '''
            def override_timeout(value):
                """Override the cache timeout of a test."""
                return value

            class A(B):
                async def f(self):
                    """overriden to wait for the reply."""
                    return 1
        '''
        self.assertEqual(findings(source), [(8, "override-summary")])

    def test_a_class_may_say_what_it_overrides(self) -> None:
        source = '''
            class A(B):
                """Overrides of B's hooks."""
        '''
        self.assertEqual(findings(source), [])


class SentenceTests(unittest.TestCase):
    def test_sentences_end_at_a_stop_before_a_capital(self) -> None:
        self.assertEqual(
            sentences("First one. Second one, e.g. this. Third"),
            ["First one.", "Second one, e.g. this.", "Third"],
        )

    def test_code_urls_and_dotted_names_count_as_one_word(self) -> None:
        sentence = comments.Sentence(
            1, "See ``a b, c d`` at https://x.org/a?b, in core/models.py, 6.0.8."
        )
        self.assertEqual((sentence.words, sentence.commas), (7, 2))

    def test_a_comma_between_digits_does_not_count(self) -> None:
        self.assertEqual(comments.Sentence(1, "It has 1,000 rows.").commas, 0)

    def test_list_items_stand_apart(self) -> None:
        text = """
            The rules:

            - one, two
              and three
            - four
        """
        self.assertEqual(sentences(text), ["one, two and three", "four"])

    def test_code_blocks_and_headers_are_left_out(self) -> None:
        text = """
            Run it::

                just lint, just check, just audit

            Notes
            -----
            >>> f(1, 2, 3)

            ```shell
            a, b, c, d
            ```

                indented, code, block, here
        """
        self.assertEqual(sentences(text), ["Run it::"])

    def test_a_long_or_comma_heavy_sentence_is_flagged(self) -> None:
        source = f'''
            def f():
                """{LONG}."""
                return 1


            def g():
                """One, two, three, four."""
                return 2
        '''
        rules = [rule for _, rule in findings(source)]
        self.assertEqual(rules, ["long-sentence", "long-sentence"])

    def test_a_long_sentence_is_reported_at_its_own_line(self) -> None:
        source = f'''
            """Do it.

            Short one.
            Then {LONG}.
            """
        '''
        self.assertEqual(findings(source), [(5, "long-sentence")])

    def test_each_item_of_a_section_is_prose(self) -> None:
        text = f"""
            Do it.

            Args:
                path: the file.
                text: {LONG},
                    and more.
            """
        self.assertEqual(
            sentences(text), ["Do it.", "path: the file.", f"text: {LONG}, and more."]
        )

    def test_an_indented_example_in_a_comment_is_code(self) -> None:
        source = """
            # Call it so:
            #
            #     f(a, b, c, d)
            x = 1
        """
        self.assertEqual(findings(source), [])

    def test_a_summary_under_the_opening_quotes_is_reported_at_its_line(self) -> None:
        source = f'''
            def f(x):
                """
                {LONG}.
                """
                return x
        '''
        self.assertEqual(findings(source), [(4, "long-sentence")])

    def test_a_comment_block_reads_as_one_text(self) -> None:
        words = LONG.split()
        source = f"""
            # {" ".join(words[:13])}
            # {" ".join(words[13:])}
            x = 1
        """
        self.assertEqual(findings(source), [(2, "long-sentence")])


class CommentBlockLengthTests(unittest.TestCase):
    def test_a_block_of_four_lines_is_flagged(self) -> None:
        source = """
            # one.
            # two.
            # three.
            # four.
            x = 1
        """
        self.assertEqual(findings(source), [(2, "long-comment")])

    def test_blocks_apart_count_apart(self) -> None:
        source = """
            # one.
            # two.

            # three.
            # four.
            x = 1  # a trailing comment
            # five.
        """
        self.assertEqual(findings(source), [])

    def test_lines_at_another_indentation_start_another_block(self) -> None:
        source = """
            def f():
                x = 1
                # one.
                # two.
            # three.
            # four.
            y = 2
        """
        self.assertEqual(findings(source), [])

    def test_pragmas_and_the_shebang_are_no_prose(self) -> None:
        source = """\
            #!/usr/bin/env python3
            # -*- coding: utf-8 -*-
            # one.
            # two.
            # three.
            # pylint: disable=redefined-builtin
            x = 1
            import os  # noqa: E501,F401,W291,E402
        """
        self.assertEqual(findings(source), [])


class MainTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def main(self, *argv: str, stdin: str = "") -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = comments.main(list(argv), io.StringIO(stdin))
        return status, out.getvalue(), err.getvalue()

    def test_findings_print_and_exit_1(self) -> None:
        path = self.root / "a.py"
        path.write_text(f"# {LONG}.\nx = 1\n")

        status, out, _ = self.main(str(path))

        self.assertEqual(status, 1)
        self.assertTrue(out.startswith(f"{path}:1: long-sentence 26 words"))

    def test_a_clean_list_on_stdin_exits_0(self) -> None:
        path = self.root / "a.py"
        path.write_text("x = 1  # short\n")

        status, out, _ = self.main(stdin=f"{path}\0{self.root / 'gone.py'}\0")

        self.assertEqual((status, out), (0, ""))

    def test_a_path_that_is_no_file_exits_2(self) -> None:
        status, out, err = self.main(str(self.root / "gone.py"))

        self.assertEqual((status, out), (2, ""))
        self.assertIn("Not a file", err)

    def test_a_list_that_names_no_file_here_exits_2(self) -> None:
        status, out, err = self.main(stdin=f"{self.root / 'gone.py'}\0")

        self.assertEqual((status, out), (2, ""))
        self.assertIn("No listed file is here", err)

    def test_an_empty_list_on_stdin_exits_2(self) -> None:
        status, out, err = self.main(stdin="")

        self.assertEqual((status, out), (2, ""))
        self.assertIn("No file listed", err)

    def test_a_file_that_does_not_parse_exits_2(self) -> None:
        path = self.root / "a.py"
        path.write_text("def (:\n")
        other = self.root / "b.py"
        other.write_text(f"# {LONG}.\nx = 1\n")

        status, out, err = self.main(str(path), str(other))

        self.assertEqual(status, 2)
        self.assertIn(f"error: {path}", err)
        self.assertIn(f"{other}:1: long-sentence", out)

    def test_a_byte_order_mark_is_read(self) -> None:
        path = self.root / "a.py"
        path.write_bytes("\ufeff# short.\nx = 1\n".encode())

        self.assertEqual(self.main(str(path))[0], 0)


if __name__ == "__main__":
    unittest.main()
