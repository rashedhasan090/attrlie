import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout

from attrlie.core import Rule, analyze, compile_rule, rule_matches, wildmatch_to_regex
from attrlie.cli import main

HAVE_GIT = shutil.which("git") is not None


def make_repo(files, commit_first=None, git=True):
    d = tempfile.mkdtemp(prefix="attrlie-test-")
    def write(items):
        for p, data in items.items():
            full = os.path.join(d, p)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "wb") as fh:
                fh.write(data if isinstance(data, bytes) else data.encode())
    if git:
        subprocess.run(["git", "init", "-q", d], check=True)
        subprocess.run(["git", "-C", d, "config", "core.autocrlf", "false"], check=True)
    if commit_first:
        write(commit_first)
        if git:
            subprocess.run(["git", "-C", d, "add", "-A"], check=True, capture_output=True)
            subprocess.run(["git", "-C", d, "-c", "user.name=t", "-c", "user.email=t@example.com",
                            "commit", "-qm", "raw"], check=True, capture_output=True)
    write(files)
    if git:
        subprocess.run(["git", "-C", d, "add", "--", *files], check=True, capture_output=True)
    return d


def codes(rep):
    return [(f.code, f.where) for f in rep["findings"]]


class MatcherTests(unittest.TestCase):
    def m(self, pat, path, base=""):
        r = Rule("x", base, 1, "", pat, [])
        r.regex = compile_rule(r)
        return rule_matches(r, path)

    def test_basename_any_depth(self):
        self.assertTrue(self.m("*.sh", "a/b/c.sh"))
        self.assertFalse(self.m("*.sh", "a/b/c.shx"))

    def test_anchored_path(self):
        self.assertTrue(self.m("/docs/*.md", "docs/a.md"))
        self.assertFalse(self.m("/docs/*.md", "docs/x/a.md"))
        self.assertFalse(self.m("docs/*.md", "x/docs/a.md"))

    def test_double_star(self):
        self.assertTrue(self.m("docs/**", "docs/x/y/z.md"))
        self.assertTrue(self.m("**/gen/*.py", "gen/a.py"))
        self.assertTrue(self.m("**/gen/*.py", "a/b/gen/a.py"))
        self.assertTrue(self.m("a/**/b", "a/b"))
        self.assertTrue(self.m("a/**/b", "a/x/y/b"))

    def test_class_and_question(self):
        self.assertTrue(self.m("file?.[ch]", "file1.c"))
        self.assertFalse(self.m("file?.[!ch]", "file1.c"))

    def test_subdir_base(self):
        self.assertTrue(self.m("*.md", "docs/x/a.md", base="docs"))
        self.assertFalse(self.m("*.md", "a.md", base="docs"))

    def test_regex_escapes(self):
        self.assertEqual(wildmatch_to_regex("a.b"), r"a\.b")


@unittest.skipUnless(HAVE_GIT, "git required")
class FindingTests(unittest.TestCase):
    def tearDown(self):
        for d in getattr(self, "dirs", []):
            shutil.rmtree(d, ignore_errors=True)

    def repo(self, *a, **k):
        d = make_repo(*a, **k)
        self.dirs = getattr(self, "dirs", []) + [d]
        return d

    def test_negative_and_dir_pattern(self):
        d = self.repo({".gitattributes": "!*.md export-ignore\nvendor/ linguist-vendored\n",
                       "a.md": "x\n", "vendor/x.js": "x\n"})
        c = [x[0] for x in codes(analyze(d))]
        self.assertIn("NEGATIVE_PATTERN", c)
        self.assertIn("DIR_PATTERN", c)

    def test_shadowed_and_redundant(self):
        d = self.repo({".gitattributes": "*.sh eol=lf\nscripts/*.sh eol=crlf\n*.txt text\n*.txt text\n",
                       "scripts/a.sh": "x\n", "b.txt": "x\n"})
        rep = analyze(d)
        self.assertIn(("SHADOWED", ".gitattributes:1"), codes(rep))
        self.assertIn(("REDUNDANT", ".gitattributes:3"), codes(rep))

    def test_partial_override_is_not_shadowed(self):
        d = self.repo({".gitattributes": "*.sh eol=lf\nscripts/*.sh eol=crlf\n",
                       "scripts/a.sh": "x\n", "top.sh": "x\n"})
        self.assertNotIn("SHADOWED", [x[0] for x in codes(analyze(d))])

    def test_deeper_file_wins(self):
        d = self.repo({".gitattributes": "*.md diff=markdown\n", "docs/.gitattributes": "*.md -diff\n",
                       "docs/a.md": "x\n"})
        self.assertIn(("SHADOWED", ".gitattributes:1"), codes(analyze(d)))

    def test_case_miss_and_dead(self):
        d = self.repo({".gitattributes": "*.PNG binary\n*.bin binary\n", "a.png": b"\x89PNG\0"})
        c = codes(analyze(d))
        self.assertIn(("CASE_MISS", ".gitattributes:1"), c)
        self.assertIn(("DEAD_RULE", ".gitattributes:2"), c)
        self.assertNotIn("DEAD_RULE", [x[0] for x in codes(analyze(d, check_dead=False))])

    def test_macro_outside_top(self):
        d = self.repo({".gitattributes": "[attr]ok text\n", "sub/.gitattributes": "[attr]bad -text\n",
                       "sub/a": "x\n"})
        c = codes(analyze(d))
        self.assertIn(("MACRO_IGNORED", "sub/.gitattributes:1"), c)
        self.assertNotIn(("MACRO_IGNORED", ".gitattributes:1"), c)

    def test_macro_expansion_shadow(self):
        d = self.repo({".gitattributes": "*.dat text\n*.dat binary\n", "a.dat": b"\0\1"})
        c = codes(analyze(d))
        self.assertIn(("SHADOWED", ".gitattributes:1"), c)
        self.assertNotIn("TEXT_ON_BINARY", [x[0] for x in c])

    def test_typo_and_bad_value(self):
        d = self.repo({".gitattributes": "*.md lingusit-generated\n*.ps1 eol=native\n*.x eol\n",
                       "a.md": "x\n", "a.ps1": "x\n", "a.x": "y\n"})
        c = [x[0] for x in codes(analyze(d))]
        self.assertIn("UNKNOWN_ATTR", c)
        self.assertEqual(c.count("BAD_VALUE"), 2)

    def test_lfs_not_pointer_and_partial(self):
        pointer = "version https://git-lfs.github.com/spec/v1\noid sha256:abc\nsize 3\n"
        d = self.repo({".gitattributes": "*.psd filter=lfs\n*.bin filter=lfs diff=lfs merge=lfs -text\n",
                       "a.psd": b"8BPS\0", "ok.bin": pointer})
        c = codes(analyze(d))
        self.assertIn(("LFS_NOT_POINTER", "a.psd"), c)
        self.assertNotIn(("LFS_NOT_POINTER", "ok.bin"), c)
        self.assertIn(("LFS_PARTIAL", ".gitattributes:1"), c)
        self.assertNotIn(("LFS_PARTIAL", ".gitattributes:2"), c)

    def test_text_on_binary_and_crlf(self):
        d = self.repo({".gitattributes": "*.dat text\n*.bat eol=crlf\n*.txt text=auto\n"},
                      commit_first={"a.dat": b"a\0b", "b.bat": b"x\r\n", "c.txt": b"y\r\n"})
        c = codes(analyze(d))
        self.assertIn(("TEXT_ON_BINARY", "a.dat"), c)
        self.assertIn(("CRLF_IN_INDEX", "b.bat"), c)
        self.assertIn(("CRLF_IN_INDEX", "c.txt"), c)

    def test_clean_repo_has_no_warnings(self):
        d = self.repo({".gitattributes": "* text=auto\n*.sh text eol=lf\n*.png binary\n",
                       "a.sh": "x\n", "b.png": b"\x89PNG\0", "c.md": "x\n"})
        self.assertEqual([f for f in analyze(d)["findings"] if f.severity != "info"], [])

    def test_untracked_top_level(self):
        d = self.repo({"a.txt": "x\n"})
        with open(os.path.join(d, ".gitattributes"), "w") as fh:
            fh.write("*.txt text\n")
        self.assertIn("UNTRACKED_ATTRS", [x[0] for x in codes(analyze(d))])

    def test_info_attributes_wins(self):
        d = self.repo({".gitattributes": "*.txt diff=foo\n", "a.txt": "x\n"})
        with open(os.path.join(d, ".git", "info", "attributes"), "w") as fh:
            fh.write("*.txt -diff\n")
        self.assertIn(("SHADOWED", ".gitattributes:1"), codes(analyze(d)))

    def test_agrees_with_git_check_attr(self):
        ga = ("* text=auto\n*.sh text eol=lf\nscripts/** -text\n/docs/*.md diff=markdown\n"
              "**/gen/*.py linguist-generated\n*.[ch] whitespace=tab\nfile?.c -diff\n")
        files = {".gitattributes": ga, "docs/.gitattributes": "*.md -diff\n",
                 "a.sh": "x\n", "scripts/b.sh": "x\n", "docs/a.md": "x\n", "docs/x/b.md": "x\n",
                 "gen/a.py": "x\n", "p/gen/b.py": "x\n", "file1.c": "x\n", "k.h": "x\n"}
        d = self.repo(files)
        from attrlie.core import Repo, parse_file, expand, BUILTIN_MACROS
        rules = []
        for src in (".gitattributes", "docs/.gitattributes"):
            base = src.rsplit("/", 1)[0] if "/" in src else ""
            rules += parse_file(files[src], src, base, [], dict(BUILTIN_MACROS), src == ".gitattributes")
        for r in rules:
            r.regex = compile_rule(r)
        for path in files:
            mine = {}
            for r in rules:
                if rule_matches(r, path):
                    for n, s in expand(r.attrs, BUILTIN_MACROS):
                        mine[n] = "set" if s is True else "unset" if s is False else s
            out = subprocess.run(["git", "-C", d, "check-attr", "-a", "--", path],
                                 capture_output=True, text=True).stdout
            theirs = dict(re.match(r".*?: (\S+): (.*)$", l).groups() for l in out.splitlines())
            self.assertEqual(mine, theirs, path)


@unittest.skipUnless(HAVE_GIT, "git required")
class CliTests(unittest.TestCase):
    def setUp(self):
        self.d = make_repo({".gitattributes": "!*.md text\n*.dat text\n"}, commit_first={"a.dat": b"\0"})

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def run_cli(self, *args):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main([self.d, *args])
        return rc, buf.getvalue()

    def test_json_and_fail_on(self):
        rc, out = self.run_cli("--format", "json")
        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertIn("TEXT_ON_BINARY", [f["code"] for f in data["findings"]])
        self.assertEqual(self.run_cli("--fail-on", "never")[0], 0)

    def test_md_and_min_severity(self):
        rc, out = self.run_cli("--format", "md", "--min-severity", "error")
        self.assertIn("| error | TEXT_ON_BINARY |", out)
        self.assertNotIn("NEGATIVE_PATTERN", out)

    def test_no_git_mode(self):
        d = make_repo({".gitattributes": "vendor/ linguist-vendored\n", "vendor/a": "x"}, git=False)
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main([d, "--fail-on", "warn"])
            self.assertEqual(rc, 1)
            self.assertIn("working tree mode", buf.getvalue())
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
