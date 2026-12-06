"""Command line interface for attrlie."""
import argparse
import json
import sys

from . import __version__
from .core import SEVERITY_RANK, analyze


def render_text(rep):
    out = [f"attrlie: {rep['files']} files, {rep['rules']} rules from "
           f"{', '.join(rep['sources']) or 'no attribute files'}"
           + ("" if rep["git"] else " (no git: working tree mode, index checks skipped)")]
    for f in rep["findings"]:
        out.append(f"{f.severity.upper():5} {f.code:16} {f.where}  {f.message}")
    out.append(summary(rep))
    return "\n".join(out)


def render_md(rep):
    out = ["# attrlie report", "", summary(rep), ""]
    if rep["findings"]:
        out += ["| severity | code | where | message |", "|---|---|---|---|"]
        for f in rep["findings"]:
            msg = f.message.replace("|", "\\|")
            out.append(f"| {f.severity} | {f.code} | `{f.where}` | {msg} |")
    return "\n".join(out)


def summary(rep):
    c = {"error": 0, "warn": 0, "info": 0}
    for f in rep["findings"]:
        c[f.severity] += 1
    return f"{c['error']} error(s), {c['warn']} warning(s), {c['info']} info"


def main(argv=None):
    p = argparse.ArgumentParser(prog="attrlie",
        description="Find .gitattributes rules that silently do not apply.")
    p.add_argument("path", nargs="?", default=".", help="repository root (default .)")
    p.add_argument("--format", choices=["text", "json", "md"], default="text")
    p.add_argument("--fail-on", choices=["error", "warn", "info", "never"], default="error",
                   help="exit 1 if any finding at or above this severity (default error)")
    p.add_argument("--min-severity", choices=["info", "warn", "error"], default="info",
                   help="hide findings below this severity")
    p.add_argument("--no-git", action="store_true", help="ignore git; scan the working tree")
    p.add_argument("--no-dead", action="store_true", help="do not report rules that match nothing")
    p.add_argument("--version", action="version", version=f"attrlie {__version__}")
    a = p.parse_args(argv)

    rep = analyze(a.path, use_git=not a.no_git, check_dead=not a.no_dead)
    rep["findings"] = [f for f in rep["findings"]
                       if SEVERITY_RANK[f.severity] >= SEVERITY_RANK[a.min_severity]]
    if a.format == "json":
        d = dict(rep)
        d["findings"] = [f.as_dict() for f in rep["findings"]]
        print(json.dumps(d, indent=2))
    elif a.format == "md":
        print(render_md(rep))
    else:
        print(render_text(rep))
    if a.fail_on == "never":
        return 0
    lim = SEVERITY_RANK[a.fail_on]
    return 1 if any(SEVERITY_RANK[f.severity] >= lim for f in rep["findings"]) else 0


if __name__ == "__main__":
    sys.exit(main())
