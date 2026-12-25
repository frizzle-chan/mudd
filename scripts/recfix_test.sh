#!/usr/bin/env bash
# Check the record files against the schemas in them (bazel test //:recfix_test).
set -euo pipefail
worlds=0
for file in data/worlds/*.rec; do
    recfix --check "$file"
    worlds=$((worlds + 1))
done
((worlds > 0))
cat data/horses/*.rec | recfix --check
