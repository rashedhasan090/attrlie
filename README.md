# attrlie

Find `.gitattributes` rules that silently do not apply.

`.gitattributes` fails quietly. A rule with a trailing slash never matches a file. A
negated pattern is dropped with a warning nobody reads. A macro defined in a
subdirectory is ignored. `*.PNG` misses `logo.png` on Linux CI. A later or deeper rule
overrides an earlier one for every file it touches. `filter=lfs` is added after the
big files were already committed as normal blobs. `text` is forced onto a file that
holds NUL bytes. None of this breaks a build, so it lives in repos for years.

attrlie replays git's attribute precedence offline (top-level file, then deeper
`.gitattributes` files, then `.git/info/attributes`, last match wins per attribute,
macros expanded) against the files git actually tracks, and then checks the bytes that
are really stored in the index.

## What is new here

Existing tools either lint one line at a time or ask git about one path at a time
(`git check-attr`). attrlie works in the other direction. For every rule it asks
"did this line ever win for any file, and does the stored content agree with what the
winning attributes promise?" That gives findings no per-line linter can produce:

* **rules that never take effect** because every matched file is overridden elsewhere
  (`SHADOWED`), or that only repeat another rule (`REDUNDANT`)
* **attributes that disagree with the stored bytes**: LFS-routed files committed as
  regular blobs (`LFS_NOT_POINTER`), binary files forced to text (`TEXT_ON_BINARY`),
  files still stored with CRLF although a rule normalizes them (`CRLF_IN_INDEX`)
* **case-only misses** where a pattern matches nothing but would match ignoring case
  (`CASE_MISS`)

The matcher is cross-checked against `git check-attr -a` in the test suite.

## Checks

| code | severity | meaning |
|---|---|---|
| `LFS_NOT_POINTER` | error | file resolves to `filter=lfs` but the index holds a regular blob |
| `TEXT_ON_BINARY` | error | file with NUL bytes forced to `text` (or `eol=`), conversion can corrupt it |
| `NEGATIVE_PATTERN` | warn | `!pattern` lines are ignored entirely by git |
| `DIR_PATTERN` | warn | `dir/` never applies to files inside, use `dir/**` |
| `MACRO_IGNORED` | warn | `[attr]name` outside the top-level `.gitattributes` is ignored |
| `SHADOWED` | warn | an attribute on this line loses for every file it matches |
| `CASE_MISS` | warn | pattern matches nothing case-sensitively, but would ignoring case |
| `CRLF_IN_INDEX` | warn | file is normalized by a rule but stored with CRLF, it will look modified |
| `UNKNOWN_ATTR` | warn | likely typo of a known attribute (`lingusit-generated`) |
| `BAD_VALUE` | warn/info | `eol=native`, bare `eol`, `working-tree-encoding=UTF-8` |
| `UNTRACKED_ATTRS` | warn | top-level `.gitattributes` exists but is not tracked |
| `LFS_PARTIAL` | info | `filter=lfs` without `diff=lfs merge=lfs -text` |
| `REDUNDANT` | info | the same setting is repeated later for every matched file |
| `DEAD_RULE` | info | pattern matches no tracked file |
| `NO_ATTRS` | info | pattern with no attributes |

## Install

Python 3.8 or newer, standard library only. git is used if present.

```sh
git clone https://github.com/rashedhasan090/attrlie
cd attrlie
pip install .          # optional, gives you the attrlie command
python3 -m attrlie .   # or run it in place
```

## Run

```sh
attrlie path/to/repo                       # text report
attrlie path/to/repo --format json         # machine readable
attrlie path/to/repo --format md           # for PR comments
attrlie path/to/repo --fail-on warn        # CI gate (default gate is error)
attrlie path/to/repo --min-severity warn --no-dead
attrlie path/to/dir --no-git               # plain directory, skips index checks
```

Exit code is 1 when a finding at or above `--fail-on` exists, else 0.

## Demo

`examples/demo-repo/` holds a small repo whose attribute files (stored as
`gitattributes.top` and `docs/gitattributes.docs` so they do not affect this repo) contain a set of
common mistakes. `examples/make_demo.sh` copies it to a temp dir, commits the files
first (the usual story when attributes are added late), commits the attribute files,
and runs attrlie:

```sh
sh examples/make_demo.sh
```

Output (also in `examples/expected-output.txt`):

```
attrlie: 13 files, 11 rules from .gitattributes, docs/.gitattributes
ERROR LFS_NOT_POINTER  assets/cover.psd  resolves to filter=lfs (.gitattributes:6) but is committed as a regular 13-byte blob, not an LFS pointer
ERROR TEXT_ON_BINARY   assets/table.dat  contains NUL bytes but is forced to text by .gitattributes:12; line-ending conversion can corrupt it
WARN  BAD_VALUE        .gitattributes:10  eol=native is not valid (use lf or crlf); git ignores it
WARN  UNKNOWN_ATTR     .gitattributes:11  'lingusit-documentation' is not an attribute git or common tools read; did you mean 'linguist-documentation'?
WARN  SHADOWED         .gitattributes:3  'text' on '*.sh' never takes effect; overridden by .gitattributes:13 for all 1 matched file(s)
WARN  CASE_MISS        .gitattributes:5  '*.PNG' matches nothing, but would match 1 file(s) ignoring case (e.g. assets/logo.png); git matches case-sensitively
WARN  DIR_PATTERN      .gitattributes:8  'vendor/' matches a directory, and attributes never apply recursively; use 'vendor/**'
WARN  NEGATIVE_PATTERN .gitattributes:9  negative pattern '!*.md' is not supported in gitattributes; git ignores the whole line
WARN  CRLF_IN_INDEX    build.bat  is stored with CRLF although .gitattributes:4 normalizes it; it will show as modified after checkout until 'git add --renormalize .'
WARN  MACRO_IGNORED    docs/.gitattributes:1  macro [attr]doc is defined outside the top-level .gitattributes; git ignores it
INFO  LFS_PARTIAL      .gitattributes:6  '*.psd' uses filter=lfs without diff=lfs merge=lfs -text (git lfs track writes all four)
INFO  DEAD_RULE        .gitattributes:7  '*.bin' matches no tracked file
2 error(s), 8 warning(s), 2 info
```

## Tests

```sh
python3 -m unittest discover -s tests -v
```

## Limits

* Content checks read the index, so run attrlie on a repo where the files are staged
  or committed.
* `SHADOWED` is reported only when a setting loses for every file it matches, so
  partial overrides (the normal, intended use) stay quiet.
* Global attribute files (`core.attributesFile`) are not read.

## License

MIT, Copyright (c) 2026 Rashed Hasan
