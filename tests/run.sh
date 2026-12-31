#!/bin/sh
# Run podwisp's unit tests (pure functions; no containers or network needed).
cd "$(dirname "$0")/.." || exit 1
exec python3 -m unittest discover -s tests -t . -v
