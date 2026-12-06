"""Core logic: parse gitattributes files, replay git's matching, and flag lies."""
import difflib
import os
import re
import subprocess
from dataclasses import dataclass, field

SEVERITY_RANK = {"info": 1, "warn": 2, "error": 3}

KNOWN_ATTRS = {
    "text", "eol", "crlf", "binary", "diff", "merge", "filter", "ident",
    "export-ignore", "export-subst", "whitespace", "working-tree-encoding",
    "delta", "encoding", "conflict-marker-size", "lockable",
    "linguist-vendored", "linguist-generated", "linguist-documentation",
    "linguist-language", "linguist-detectable",
}
BUILTIN_MACROS = {"binary": [("diff", False), ("merge", False), ("text", False)]}
LFS_POINTER_PREFIX = b"version https://git-lfs.github.com/spec/v1"
UNSPEC = object()


@dataclass
class Rule:
    source: str          # e.g. ".gitattributes", "docs/.gitattributes"
    base: str            # directory the source lives in, "" for top level
    lineno: int
    raw: str
    pattern: str
    attrs: list          # list of (name, state) where state is True/False/str/UNSPEC
    order: int = 0
    regex: object = None
    matched: list = field(default_factory=list)


@dataclass
class Finding:
    code: str
    severity: str
    where: str
    message: str

    def as_dict(self):
        return {"code": self.code, "severity": self.severity,
                "where": self.where, "message": self.message}


def _unquote(tok):
    if len(tok) >= 2 and tok[0] == '"' and tok[-1] == '"':
        body = tok[1:-1]
        return bytes(body, "utf-8").decode("unicode_escape").encode("latin-1").decode("utf-8", "replace")
    return tok


def _split_line(line):
    line = line.strip()
    if line.startswith('"'):
        m = re.match(r'"((?:[^"\\]|\\.)*)"\s*(.*)$', line)
        if m:
            return _unquote('"' + m.group(1) + '"'), m.group(2).split()
    parts = line.split()
    return (parts[0], parts[1:]) if parts else ("", [])


def parse_state(tok):
    if tok.startswith("-"):
        return tok[1:], False
    if tok.startswith("!"):
        return tok[1:], UNSPEC
    if "=" in tok:
        name, val = tok.split("=", 1)
        return name, val
    return tok, True


def fmt_state(name, state):
    if state is True:
        return name
    if state is False:
        return "-" + name
    if state is UNSPEC:
        return "!" + name
    return f"{name}={state}"


def wildmatch_to_regex(pat):
    """Translate a gitattributes path pattern (FNM_PATHNAME) to a regex."""
    i, out, n = 0, [], len(pat)
    while i < n:
        c = pat[i]
        if pat.startswith("**/", i) and (i == 0 or pat[i - 1] == "/"):
            out.append("(?:.*/)?")
            i += 3
        elif pat.startswith("**", i) and i + 2 == n and (i == 0 or pat[i - 1] == "/"):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "[":
            j = pat.find("]", i + 2 if i + 1 < n and pat[i + 1] in "!^" else i + 1)
            if j == -1:
                out.append(re.escape(c))
                i += 1
            else:
                body = pat[i + 1:j]
                if body[:1] in "!^":
                    body = "^" + body[1:]
                out.append("[" + body.replace("\\", "\\\\") + "]")
                i = j + 1
        elif c == "\\" and i + 1 < n:
            out.append(re.escape(pat[i + 1]))
            i += 2
        else:
            out.append(re.escape(c))
            i += 1
    return "".join(out)


def compile_rule(rule, flags=0):
    pat = rule.pattern
    if "/" in pat.rstrip("/") or pat.startswith("/"):
        body = wildmatch_to_regex(pat.lstrip("/"))
        rx = r"^" + body + r"$"
        mode = "path"
    else:
        rx = r"^" + wildmatch_to_regex(pat) + r"$"
        mode = "base"
    return mode, re.compile(rx, flags)


def rule_matches(rule, path, mode_rx=None):
    mode, rx = mode_rx or rule.regex
    if rule.base:
        if not path.startswith(rule.base + "/"):
            return False
        rel = path[len(rule.base) + 1:]
    else:
        rel = path
    if mode == "base":
        return bool(rx.match(rel.rsplit("/", 1)[-1]))
    return bool(rx.match(rel))


# ---------------------------------------------------------------- repo access

class Repo:
    def __init__(self, root, use_git=True):
        self.root = os.path.abspath(root)
        self.git = use_git and self._is_git()

    def _run(self, *args, binary=False):
        r = subprocess.run(["git", "-C", self.root, *args], capture_output=True)
        if r.returncode != 0:
            return None
        return r.stdout if binary else r.stdout.decode("utf-8", "replace")

    def _is_git(self):
        try:
            out = self._run("rev-parse", "--show-toplevel")
        except FileNotFoundError:
            return False
        return out is not None and os.path.samefile(out.strip(), self.root)

    def files(self):
        if self.git:
            out = self._run("ls-files", "-z")
            return sorted(p for p in out.split("\0") if p)
        res = []
        for dp, dns, fns in os.walk(self.root):
            dns[:] = [d for d in dns if d != ".git"]
            for f in fns:
                res.append(os.path.relpath(os.path.join(dp, f), self.root).replace(os.sep, "/"))
        return sorted(res)

    def blob(self, path):
        """Content as stored in the repo (index blob if git, else working tree)."""
        if self.git:
            data = self._run("cat-file", "blob", ":" + path, binary=True)
            if data is not None:
                return data
        try:
            with open(os.path.join(self.root, path), "rb") as fh:
                return fh.read()
        except OSError:
            return None

    def info_attributes(self):
        if not self.git:
            return None
        gd = self._run("rev-parse", "--git-common-dir")
        if gd is None:
            return None
        p = os.path.join(self.root, gd.strip(), "info", "attributes")
        return p if os.path.isfile(p) else None


# ---------------------------------------------------------------- parsing

def parse_file(text, source, base, findings, macros, toplevel):
    rules = []
    for lineno, line in enumerate(text.splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        where = f"{source}:{lineno}"
        pattern, toks = _split_line(s)
        if pattern.startswith("[attr]"):
            name = pattern[6:]
            if not toplevel:
                findings.append(Finding("MACRO_IGNORED", "warn", where,
                    f"macro [attr]{name} is defined outside the top-level .gitattributes; git ignores it"))
                continue
            macros[name] = [parse_state(t) for t in toks]
            continue
        if pattern.startswith("!"):
            findings.append(Finding("NEGATIVE_PATTERN", "warn", where,
                f"negative pattern '{pattern}' is not supported in gitattributes; git ignores the whole line"))
            continue
        if pattern.endswith("/"):
            findings.append(Finding("DIR_PATTERN", "warn", where,
                f"'{pattern}' matches a directory, and attributes never apply recursively; use '{pattern}**'"))
            continue
        if not toks:
            findings.append(Finding("NO_ATTRS", "info", where, f"pattern '{pattern}' sets no attributes"))
            continue
        attrs = [parse_state(t) for t in toks]
        rules.append(Rule(source, base, lineno, s, pattern, attrs))
    return rules


def expand(attrs, macros):
    out = []
    for name, state in attrs:
        out.append((name, state))
        if state is True and name in macros:
            out.extend(macros[name])
    return out


# ---------------------------------------------------------------- analysis

def analyze(root, use_git=True, check_dead=True):
    repo = Repo(root, use_git)
    files = repo.files()
    findings = []
    macros = dict(BUILTIN_MACROS)
    sources = sorted((f for f in files if f == ".gitattributes" or f.endswith("/.gitattributes")),
                     key=lambda p: (p.count("/"), p))
    if ".gitattributes" not in sources and os.path.isfile(os.path.join(repo.root, ".gitattributes")):
        sources.insert(0, ".gitattributes")
        findings.append(Finding("UNTRACKED_ATTRS", "warn", ".gitattributes",
            "top-level .gitattributes is not tracked; clones and CI will not see any of these rules"))
    rules = []
    for src in sources:
        base = src.rsplit("/", 1)[0] if "/" in src else ""
        try:
            with open(os.path.join(repo.root, src), encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue
        rules += parse_file(text, src, base, findings, macros, toplevel=(src == ".gitattributes"))
    info = repo.info_attributes()
    if info:
        with open(info, encoding="utf-8", errors="replace") as fh:
            rules += parse_file(fh.read(), ".git/info/attributes", "", findings, macros, toplevel=True)
    # precedence: list order already shallow->deep->info; later wins
    for i, r in enumerate(rules):
        r.order = i
        r.regex = compile_rule(r)
        r.attrs = expand(r.attrs, macros)

    # unknown attribute names / bad values
    known = KNOWN_ATTRS | set(macros)
    for r in rules:
        where = f"{r.source}:{r.lineno}"
        for name, state in r.attrs:
            if name not in known and not name.startswith("linguist-"):
                close = difflib.get_close_matches(name, sorted(known), n=1, cutoff=0.75)
                if close:
                    findings.append(Finding("UNKNOWN_ATTR", "warn", where,
                        f"'{name}' is not an attribute git or common tools read; did you mean '{close[0]}'?"))
            if name == "eol" and isinstance(state, str) and state not in ("lf", "crlf"):
                findings.append(Finding("BAD_VALUE", "warn", where,
                    f"eol={state} is not valid (use lf or crlf); git ignores it"))
            if name == "eol" and state is True:
                findings.append(Finding("BAD_VALUE", "warn", where,
                    "bare 'eol' without a value does nothing; use eol=lf or eol=crlf"))
            if name == "working-tree-encoding" and isinstance(state, str) and \
                    state.replace("-", "").upper() == "UTF8":
                findings.append(Finding("BAD_VALUE", "info", where,
                    "working-tree-encoding=UTF-8 is a no-op, git already stores UTF-8"))

    # match rules against files and resolve final attributes
    final = {f: {} for f in files}
    for f in files:
        for r in rules:
            if rule_matches(r, f):
                r.matched.append(f)
                for name, state in r.attrs:
                    final[f][name] = (state, r)

    # dead rules and case misses
    for r in rules:
        if r.matched or not check_dead:
            continue
        where = f"{r.source}:{r.lineno}"
        ci = (r.regex[0], re.compile(r.regex[1].pattern, re.IGNORECASE))
        hits = [f for f in files if rule_matches(r, f, ci)]
        if hits:
            findings.append(Finding("CASE_MISS", "warn", where,
                f"'{r.pattern}' matches nothing, but would match {len(hits)} file(s) ignoring case "
                f"(e.g. {hits[0]}); git matches case-sensitively"))
        else:
            findings.append(Finding("DEAD_RULE", "info", where,
                f"'{r.pattern}' matches no tracked file"))

    # shadowed / redundant attribute settings
    for r in rules:
        if not r.matched:
            continue
        where = f"{r.source}:{r.lineno}"
        for name, state in r.attrs:
            winners = set()
            same = True
            lost_all = True
            for f in r.matched:
                wstate, wrule = final[f].get(name, (None, None))
                if wrule is r:
                    lost_all = False
                    break
                winners.add(f"{wrule.source}:{wrule.lineno}")
                if wstate is not state:
                    if not (isinstance(wstate, str) and wstate == state):
                        same = False
            if not lost_all:
                continue
            w = ", ".join(sorted(winners))
            if same:
                findings.append(Finding("REDUNDANT", "info", where,
                    f"'{fmt_state(name, state)}' on '{r.pattern}' is repeated by {w} for every matched file"))
            else:
                findings.append(Finding("SHADOWED", "warn", where,
                    f"'{fmt_state(name, state)}' on '{r.pattern}' never takes effect; "
                    f"overridden by {w} for all {len(r.matched)} matched file(s)"))

    # LFS rule completeness
    for r in rules:
        d = dict(r.attrs)
        if d.get("filter") == "lfs":
            missing = []
            if d.get("diff") != "lfs":
                missing.append("diff=lfs")
            if d.get("merge") != "lfs":
                missing.append("merge=lfs")
            if d.get("text", True) is not False:
                missing.append("-text")
            if missing:
                findings.append(Finding("LFS_PARTIAL", "info", f"{r.source}:{r.lineno}",
                    f"'{r.pattern}' uses filter=lfs without {' '.join(missing)} (git lfs track writes all four)"))

    # content checks against what the repo actually stores
    for f in files:
        attrs = final[f]
        if not attrs:
            continue
        need_blob = attrs.get("filter", (None,))[0] == "lfs" or \
            attrs.get("text", (None,))[0] not in (None, False, UNSPEC) or \
            isinstance(attrs.get("eol", (None,))[0], str)
        if not need_blob:
            continue
        data = repo.blob(f)
        if data is None:
            continue
        fstate, frule = attrs.get("filter", (None, None))
        if fstate == "lfs" and repo.git and not data.startswith(LFS_POINTER_PREFIX):
            findings.append(Finding("LFS_NOT_POINTER", "error", f,
                f"resolves to filter=lfs ({frule.source}:{frule.lineno}) but is committed as a "
                f"regular {len(data)}-byte blob, not an LFS pointer"))
            continue
        if fstate == "lfs":
            continue
        tstate, trule = attrs.get("text", (None, None))
        estate, erule = attrs.get("eol", (None, None))
        texty = tstate is True or tstate == "auto" or \
            (isinstance(estate, str) and tstate is not False and tstate is not UNSPEC)
        if not texty:
            continue
        src = trule if tstate in (True, "auto") else erule
        if b"\0" in data[:8000] and tstate != "auto":
            findings.append(Finding("TEXT_ON_BINARY", "error", f,
                f"contains NUL bytes but is forced to text by {src.source}:{src.lineno}; "
                f"line-ending conversion can corrupt it"))
        elif repo.git and b"\r\n" in data and b"\0" not in data[:8000]:
            findings.append(Finding("CRLF_IN_INDEX", "warn", f,
                f"is stored with CRLF although {src.source}:{src.lineno} normalizes it; "
                f"it will show as modified after checkout until 'git add --renormalize .'"))

    findings.sort(key=lambda x: (-SEVERITY_RANK[x.severity], x.where, x.code))
    return {"root": repo.root, "git": repo.git, "files": len(files),
            "sources": sources + ([".git/info/attributes"] if info else []),
            "rules": len(rules), "findings": findings}
