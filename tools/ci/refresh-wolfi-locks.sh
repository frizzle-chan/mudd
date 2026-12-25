#!/usr/bin/env bash
# Re-lock every apko.lock.json to the newest Wolfi packages that are at least 24
# hours old, and print what moved. apko has no cooldown of its own, so: lock,
# look up each package's upload time (check-cooldown.py), and lock again with
# the too-new versions ruled out, until none is left.
# Changes only apko.lock.json files; exits 0 whether or not anything changed.
# Run weekly by .github/workflows/wolfi-locks.yaml, or by hand:
#
#   tools/ci/refresh-wolfi-locks.sh
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

configs=$(git ls-files --cached --others --exclude-standard '*apko.yaml')
[[ -n $configs ]] || { echo "no apko.yaml files found" >&2; exit 1; }

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
locks=()
for config in $configs; do
    lock=${config%.yaml}.lock.json
    locks+=("$lock")
    echo "locking $config"
    : > "$work/ruled-out"
    for ((try = 1; ; try++)); do
        # The config plus a "name<version" package for each version ruled out.
        awk 'FILENAME == ARGV[1] { ruled[++n] = $0; next }
             { print }
             /^  packages:$/ { for (i = 1; i <= n; i++) print "    - \"" ruled[i] "\"" }' \
            "$work/ruled-out" "$config" > "$work/apko.yaml"
        bazel run --ui_event_filters=-info --noshow_progress \
            @rules_apko//apko -- lock "$work/apko.yaml" --output="$work/apko.lock.json"
        tools/ci/check-cooldown.py --young "$work/apko.lock.json" | sort -u > "$work/young"
        [[ -s $work/young ]] || break
        ((try < 10)) || { echo "$config: still too new after $try tries:" >&2; cat "$work/young" >&2; exit 1; }
        sed 's/^/  too new, ruling out: /' "$work/young"
        cat "$work/young" >> "$work/ruled-out"
    done
    # The lock names its config and its checksum: put the real one back.
    sum=sha256-$(openssl dgst -sha256 -binary "$config" | base64)
    jq --arg name "$config" --arg sum "$sum" '.config.name = $name | .config.checksum = $sum' \
        "$work/apko.lock.json" > "$lock"
done
tools/ci/check-cooldown.py "${locks[@]}"

# <package> <old version> -> <new version>, once per package and lock.
versions() { jq -r '.contents.packages[] | "\(.name) \(.version)"' | sort -u; }
for lock in "${locks[@]}"; do
    git diff --quiet -- "$lock" && continue
    echo "$lock:"
    join -a1 -a2 -e - -o 0,1.2,2.2 <(git show "HEAD:$lock" | versions) <(versions < "$lock") |
        awk '$2 != $3 { print "  " $1 " " $2 " -> " $3 }'
done
