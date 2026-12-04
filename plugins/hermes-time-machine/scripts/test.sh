#!/bin/sh
# Run the hermes-time-machine test suite.
#
# Two things about this directory break a plain `pytest` invocation, and both
# are harness artifacts rather than product bugs:
#
#   1. The plugin lives at plugins/hermes-time-machine/, and plugins/ is a
#      Python package. This directory's name contains a dash, so under pytest's
#      default "prepend" import mode pytest walks the parent chain, decides the
#      plugin root is a package, and imports __init__.py as if it were a test
#      module. The relative import inside it then fails:
#
#          ImportError: attempted relative import with no known parent package
#          __init__.py:8: from . import config as plugin_config
#
#      Every test errors before it runs, so a green report here would be
#      meaningless. `--import-mode=importlib` imports test modules by path and
#      skips that ancestor machinery.
#
#   2. `--import-mode` is parsed before pytest reads a config file, so it
#      cannot be set from `addopts` in a pytest.ini — and adding a pytest.ini
#      in this directory moves pytest's rootdir here, which puts this directory
#      back in the package chain and reproduces the failure anyway. It has to
#      be on the command line, which is why this script exists.
#
# The repository's venv is used when present so `hermes_cli` is importable and
# the end-to-end integration tests actually run instead of silently skipping.
set -e

HERE=$(cd "$(dirname "$0")/.." && pwd)
REPO=$(cd "$HERE/../.." && pwd)

if [ -x "$REPO/.venv/bin/python" ]; then
    PY="$REPO/.venv/bin/python"
else
    PY=python3
fi

# `hermes_cli` lives at the repository root; tests/test_hermes_integration.py
# drives the real PluginManager and tool registry.
PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}" \
    "$PY" -m pytest "$HERE/tests" -q --import-mode=importlib "$@"
