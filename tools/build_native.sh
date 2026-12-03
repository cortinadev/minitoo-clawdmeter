#!/bin/bash
# Compiles the macOS native Bluetooth helper and installs it into the package.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p minitoo_clawdmeter/bin
swiftc -O -framework IOBluetooth -o minitoo_clawdmeter/bin/minitoo_send tools/minitoo_send.swift
echo "built minitoo_clawdmeter/bin/minitoo_send"
