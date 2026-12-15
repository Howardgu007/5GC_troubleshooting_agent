#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
python3 -B -m unittest discover -s . -p test_retention.py -v
exec python3 -B pitr.py "$@"
