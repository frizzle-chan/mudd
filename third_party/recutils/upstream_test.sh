#!/usr/bin/env bash
# Run recutils' own test suite (torture/utils) on the tools built by Bazel.
set -euo pipefail

PATH=$PWD/third_party/recutils:$PATH
scripts=()
for file in "$@"; do
    [[ $file == */testutils.sh ]] || scripts+=("$PWD/$file")
done
((${#scripts[@]} == 9))

cd "$TEST_TMPDIR"
printf 'crypt_support=no\nuuid_support=no\nEXEEXT=\n' > config.sh
failed=0
for script in "${scripts[@]}"; do
    srcdir=$(dirname "$script") builddir=. bash "$script" || failed=1
done
exit $failed
