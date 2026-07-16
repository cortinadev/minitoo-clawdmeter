#!/bin/bash
# Compiles the macOS native Bluetooth sender and installs it into the package.
set -euo pipefail
cd "$(dirname "$0")/.."
swiftc -O -framework IOBluetooth -o ditoo_clawdmeter/bin/ditoo_send tools/ditoo_send.swift
echo "built ditoo_clawdmeter/bin/ditoo_send"
