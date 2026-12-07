#!/bin/bash
# Run the tests in a container (Docker): builds the image once, then runs pytest on this checkout.
# Extra arguments go to pytest, e.g. scripts/test.sh tests/test_floors.py -k burst
set -e
cd "$(dirname "$0")/.."
scripts/check-paths.sh
scripts/check-private.sh --all
docker build -q -t air-control-test:py314 -f Dockerfile.test . >/dev/null
exec docker run --rm -v "$PWD":/src air-control-test:py314 python -m pytest -q -p no:cacheprovider "$@"
