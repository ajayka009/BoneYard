#!/bin/sh
# Start one BONE-YARD Core_Engine in the hosted demo container.
set -eu
cd /opt/boneyard
exec .venv/bin/boneyard-core --host=0.0.0.0 --port=8000
