#!/usr/bin/env bash
# Build and test the exact candidate image. Publish is a separate workflow step.
set -euo pipefail
cd "$(dirname "$0")/.."
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
python3 -m backend.prepare_container --output "$work/context"
docker build --platform linux/amd64 --provenance=false --sbom=false \
  --tag argulex:ci "$work/context"
# Test without any network, credentials, or hosted-mode environment defaults.
# Mount only the source and deploy templates from the reviewed private checkout.
docker run --rm --platform linux/amd64 --network none \
  --mount "type=bind,source=$PWD/backend,target=/ci/backend,readonly" \
  --mount "type=bind,source=$PWD/deploy,target=/ci/deploy,readonly" \
  --mount "type=bind,source=$PWD/.github,target=/ci/.github,readonly" \
  --workdir /ci --entrypoint /usr/bin/env argulex:ci \
  -i PATH=/usr/local/bin:/usr/bin:/bin HOME=/tmp NLTK_DATA=/opt/nltk_data PYTHONDONTWRITEBYTECODE=1 \
  python -c 'import unittest; from pathlib import Path; from backend.prepare_ci_repo import TESTS; from backend.prepare_container import RUNTIME; assert all((Path("/app/backend") / name).read_bytes() == (Path("/ci/backend") / name).read_bytes() for name in RUNTIME), "Image runtime differs from tested source"; suite=unittest.defaultTestLoader.loadTestsFromNames(["backend."+name for name in TESTS]); result=unittest.TextTestRunner(verbosity=2).run(suite); raise SystemExit(not result.wasSuccessful())'
