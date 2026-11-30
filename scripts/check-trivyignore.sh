#!/usr/bin/env bash
# Validate .github/.trivyignore expiry dates before P4 Docker scanning runs.
# Fails fast in P1 (~2s) on expired or undated suppressions and warns when any
# active suppression is within WARN_DAYS (default: 7) of expiry.
set -euo pipefail

TRIVYIGNORE_FILE="${TRIVYIGNORE_FILE:-.github/.trivyignore}"
TODAY_UTC="${TODAY_UTC:-$(date -u +%Y-%m-%d)}"
WARN_DAYS="${WARN_DAYS:-7}"

if [ ! -f "$TRIVYIGNORE_FILE" ]; then
  echo "::error::Missing Trivy ignore file: $TRIVYIGNORE_FILE" >&2
  exit 1
fi

PY_BIN=""
for candidate in python3 python3.12 python3.11 /opt/homebrew/bin/python3; do
  if command -v "$candidate" >/dev/null 2>&1; then
    PY_BIN="$candidate"
    break
  fi
done
if [ -z "$PY_BIN" ]; then
  echo "::error::python3 is required to validate $TRIVYIGNORE_FILE" >&2
  exit 1
fi

exec "$PY_BIN" - "$TRIVYIGNORE_FILE" "$TODAY_UTC" "$WARN_DAYS" <<'PY'
import datetime
import re
import sys

path, today_str, warn_str = sys.argv[1], sys.argv[2], sys.argv[3]
today = datetime.date.fromisoformat(today_str)
warn_days = int(warn_str)

active = 0
min_remaining = None
errors = []

with open(path, encoding="utf-8") as fh:
    for lineno, raw in enumerate(fh, 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        cve_id = parts[0]
        exp_match = re.search(r"(?:^|\s)exp:(\S+)", line)
        if not exp_match:
            errors.append(f"::error::{path}:{lineno}: {cve_id} is missing required exp:YYYY-MM-DD expiry date")
            continue
        exp_raw = exp_match.group(1)
        try:
            exp_date = datetime.date.fromisoformat(exp_raw)
        except ValueError:
            errors.append(f"::error::{path}:{lineno}: {cve_id} has invalid exp:{exp_raw} (expected YYYY-MM-DD)")
            continue

        days_left = (exp_date - today).days
        # Trivy drops exp:YYYY-MM-DD at 00:00 UTC on YYYY-MM-DD itself (days_left == 0).
        if days_left <= 0:
            errors.append(
                f"::error::{path}:{lineno}: {cve_id} expired at {exp_raw} UTC "
                f"(today={today_str}); verify upstream fix status and drop or renew exp:"
            )
            continue

        active += 1
        if min_remaining is None or days_left < min_remaining:
            min_remaining = days_left
        if days_left <= warn_days:
            print(
                f"::warning::{path}:{lineno}: {cve_id} expires in {days_left} day(s) "
                f"(exp:{exp_raw}) — re-verify upstream fix status before expiry"
            )

for err in errors:
    print(err, file=sys.stderr)

if errors:
    sys.exit(1)

min_txt = f"{min_remaining}d" if min_remaining is not None else "n/a"
print(f"trivyignore-check: {active} active suppression(s) valid as of {today_str} (min remaining: {min_txt})")
PY
