#!/usr/bin/env bash
# Standard library unittest. No network, no token, nothing installed.
set -euo pipefail
cd "$(dirname "$0")/.."
exec python3 -m unittest discover -s tests -v
