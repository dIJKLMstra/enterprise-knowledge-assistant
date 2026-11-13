#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
: "${EKA_TEST_DATABASE_URL:?Set EKA_TEST_DATABASE_URL to a disposable PostgreSQL database; DB regressions must not skip}"
"${PYTHON:-python3}" -m unittest \
  tests.test_identity tests.test_api tests.test_service_db \
  tests.test_service_identity_adversarial tests.test_trace_ownership -v
