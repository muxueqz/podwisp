"""Tests for lib.build: variable expansion and Dockerfile parsing."""

import os
import tempfile
import unittest

from lib.build import expand_vars, parse_dockerfile


class TestExpandVars(unittest.TestCase):
    def test_plain_and_braced(self):
        self.assertEqual(expand_vars("$A/${A}", {"A": "x"}), "x/x")

    def test_undefined_expands_empty(self):
        self.assertEqual(expand_vars("[$NOPE]", {}), "[]")

    def test_default_when_unset_or_empty(self):
        self.assertEqual(expand_vars("${A:-def}", {}), "def")
        self.assertEqual(expand_vars("${A:-def}", {"A": ""}), "def")
        self.assertEqual(expand_vars("${A:-def}", {"A": "v"}), "v")

    def test_default_when_unset_only(self):
        self.assertEqual(expand_vars("${A-def}", {}), "def")
        self.assertEqual(expand_vars("${A-def}", {"A": ""}), "")
        self.assertEqual(expand_vars("${A-def}", {"A": "v"}), "v")

    def test_literal_text_preserved(self):
        self.assertEqual(expand_vars("echo $A-${B}!", {"A": "1", "B": "2"}),
                         "echo 1-2!")


class TestParseDockerfile(unittest.TestCase):
    def _write(self, text):
        fd, path = tempfile.mkstemp(suffix=".Dockerfile")
        with os.fdopen(fd, "w") as f:
            f.write(text)
        self.addCleanup(os.unlink, path)
        return path

    def test_basic_instructions(self):
        out = parse_dockerfile(self._write("FROM alpine\nRUN echo hi\n"))
        self.assertEqual([(i, a, h) for i, a, h in out],
                         [("FROM", "alpine", []), ("RUN", "echo hi", [])])

    def test_line_continuation(self):
        out = parse_dockerfile(self._write("RUN echo one \\\n  two\n"))
        # The backslash is dropped and the lines joined with a space
        self.assertEqual(out[0][1], "echo one    two")

    def test_comments_and_blanks_skipped(self):
        out = parse_dockerfile(self._write("# comment\n\nFROM alpine\n"))
        self.assertEqual(len(out), 1)

    def test_run_heredoc_consumed(self):
        out = parse_dockerfile(
            self._write("RUN <<EOF\necho a\necho b\nEOF\nFROM alpine\n"))
        self.assertEqual(out[0][0], "RUN")
        self.assertEqual(out[0][2], [("EOF", "echo a\necho b\n")])
        self.assertEqual(out[1][0], "FROM")  # the terminator is not swallowed

    def test_copy_heredoc_with_dest(self):
        # parse keeps the raw args (the <<DELIM marker is stripped by the
        # COPY handler, not the parser)
        out = parse_dockerfile(
            self._write("COPY <<EOF /app/conf.txt\nkey=value\nEOF\n"))
        self.assertEqual(out[0][1], "<<EOF /app/conf.txt")
        self.assertEqual(out[0][2], [("EOF", "key=value\n")])

    def test_heredoc_delimiter_needs_exact_match(self):
        # A line merely containing the delimiter text does not terminate
        out = parse_dockerfile(
            self._write("RUN <<EOF\necho EOF-not\nEOF\n"))
        self.assertEqual(out[0][2], [("EOF", "echo EOF-not\n")])


if __name__ == "__main__":
    unittest.main()
