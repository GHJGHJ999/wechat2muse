#!/usr/bin/env python3
"""The repository keeps LF line endings everywhere (see .gitattributes).

One carriage return in a shell script is enough to break the hook
("$'\\r': command not found"), and a Windows clone with core.autocrlf=true --
or a `git archive` taken there -- used to produce exactly that. These tests
pin the attribute file that prevents it and look for a CR in every file that
must never contain one.

Run from the repo root:

    python3 -m unittest discover -s tests -v
"""
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Text that bash, Python, Docker or the service manager reads: a CR here is
# always a mistake.
TEXT_SUFFIXES = (".py", ".sh", ".md", ".yml", ".yaml", ".txt", ".service")
TEXT_NAMES = ("Dockerfile", ".dockerignore", ".gitignore", ".gitattributes", "LICENSE")
# Local state and tooling directories that are not part of the repository.
SKIPPED_DIRS = {".git", "data", "media", "__pycache__", ".venv", "node_modules"}

FIX = ("run `git add --renormalize .` (or re-checkout the file with "
       "core.autocrlf=false) so the working tree matches .gitattributes")


def _attribute_lines():
    path = os.path.join(ROOT, ".gitattributes")
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if line and not line.startswith("#"):
                yield line.split()


def _text_files():
    for base, dirs, files in os.walk(ROOT):
        dirs[:] = sorted(d for d in dirs if d not in SKIPPED_DIRS)
        for name in sorted(files):
            if name.endswith(TEXT_SUFFIXES) or name in TEXT_NAMES:
                yield os.path.join(base, name)


class LineEndingsTest(unittest.TestCase):
    def test_gitattributes_pins_lf_for_every_text_file(self):
        rules = {tokens[0]: tokens[1:] for tokens in _attribute_lines()}
        self.assertIn("*", rules, ".gitattributes has no catch-all rule")
        self.assertIn("eol=lf", rules["*"])
        self.assertTrue({"text", "text=auto"} & set(rules["*"]), rules["*"])

    def test_pictures_are_marked_binary(self):
        rules = {tokens[0]: tokens[1:] for tokens in _attribute_lines()}
        tracked = [name for name in os.listdir(os.path.join(ROOT, "docs"))
                   if name.lower().endswith((".jpg", ".jpeg", ".png", ".gif"))]
        self.assertTrue(tracked, "expected the demo pictures under docs/")
        for suffix in {os.path.splitext(name)[1].lower() for name in tracked}:
            self.assertIn("binary", rules.get("*" + suffix, []),
                          f"*{suffix} is not marked binary in .gitattributes")

    def test_no_carriage_returns_in_text_files(self):
        offenders = []
        checked = 0
        for path in _text_files():
            checked += 1
            with open(path, "rb") as fh:
                data = fh.read()
            count = data.count(b"\r")
            if count:
                offenders.append(f"{os.path.relpath(path, ROOT)} ({count} CR)")
        self.assertGreater(checked, 50, "the walk found suspiciously few files")
        self.assertEqual(offenders, [], "carriage returns found; " + FIX)

    def test_every_shell_script_starts_with_a_shebang_without_a_cr(self):
        scripts = [p for p in _text_files() if p.endswith(".sh")]
        self.assertGreaterEqual(len(scripts), 5)
        for path in scripts:
            with open(path, "rb") as fh:
                first = fh.readline()
            self.assertTrue(first.startswith(b"#!"), path)
            self.assertFalse(first.endswith(b"\r\n"), path)


if __name__ == "__main__":
    unittest.main()
