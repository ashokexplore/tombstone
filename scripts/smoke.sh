#!/usr/bin/env bash
# Example smoke test run after every apply. Replace with your own checks:
# health endpoints, a synthetic login, a key report, or your test suite against the environment.
set -euo pipefail
: "${APP_HEALTH_URL:?set APP_HEALTH_URL as an environment variable/secret}"
curl -fsS --max-time 20 "$APP_HEALTH_URL" > /dev/null
echo "health check ok"
