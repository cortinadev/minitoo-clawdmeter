#!/bin/bash
# Compiles the macOS native Bluetooth helper: same as
# `minitoo-clawdmeter build-helper --force` (`minitoo-clawdmeter setup` does it too).
# Source: minitoo_clawdmeter/minitoo_send.swift. Output:
# ~/.config/minitoo-clawdmeter/bin/minitoo_send ($MINITOO_CONFIG_DIR/bin).
set -euo pipefail
cd "$(dirname "$0")/.."
exec "${PYTHON:-python3}" ./minitoo-clawdmeter build-helper --force "$@"
