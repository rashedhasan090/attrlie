#!/bin/sh
# Copy demo-repo into a temp dir, commit it as-is (no conversion), run attrlie on it.
set -e
here=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d)
cp -R "$here/demo-repo/." "$tmp/"
cd "$tmp"
git init -q
git config core.autocrlf false
# commit raw bytes, the way a repo looks after attributes were added late
# attribute files are stored under other names so they do not affect the attrlie repo
mv gitattributes.top .ga.tmp; mv docs/gitattributes.docs docs/.ga.tmp
git add -A && git -c user.name=demo -c user.email=demo@example.com commit -qm raw
mv .ga.tmp .gitattributes; mv docs/.ga.tmp docs/.gitattributes
git add .gitattributes docs/.gitattributes
git -c user.name=demo -c user.email=demo@example.com commit -qm attrs
cd "$here/.."
python3 -m attrlie "$tmp" "$@" || status=$?
rm -rf "$tmp"
exit ${status:-0}
