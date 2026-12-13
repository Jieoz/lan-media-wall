#!/usr/bin/env bash
# Real independent ELF32/ARM fixtures: no compiler/static-libc dependent SKIPs.
# PT_TLS and following STACK deliberately have different alignments.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
python3 -m pytest -q "$HERE/test_ota_release_regressions.py" -k ota01
