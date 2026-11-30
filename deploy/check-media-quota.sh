#!/bin/sh
set -eu
exec sh "$(dirname -- "$0")/run-media-sandbox.sh" probe
