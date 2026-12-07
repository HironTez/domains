#!/bin/sh
# User-level tools shared by every project of the domain. Runs with $TOOLS=/d/scopes/base
# writable; $TOOLS/bin is on PATH in sessions. Pin versions.
set -eu
npm install --prefix "$TOOLS" --global --no-fund --no-audit typescript@5.9.3
