#!/usr/bin/env bash
set -euo pipefail
squid -s static -t template -m markdown -o output -v config.toml
python3 tools/standard_site.py sync