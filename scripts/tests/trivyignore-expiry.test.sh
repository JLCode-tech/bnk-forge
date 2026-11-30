#!/usr/bin/env bash
# Self-tests for scripts/check-trivyignore.sh (UTC midnight rollover + 7d warn window).
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
SCRIPT="$ROOT/scripts/check-trivyignore.sh"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

fail=0
check() {  # label, actual-rc, want-rc
  if [ "$2" = "$3" ]; then
    printf 'PASS  %-50s -> rc=%s\n' "$1" "$2"
  else
    printf 'FAIL  %-50s -> got rc=%s want rc=%s\n' "$1" "$2" "$3"
    fail=1
  fi
}

# 1. Real repo .github/.trivyignore validates cleanly on current UTC date.
TRIVYIGNORE_FILE="$ROOT/.github/.trivyignore" bash "$SCRIPT" >/dev/null 2>&1 && rc=0 || rc=$?
check "repo .github/.trivyignore is valid" "$rc" 0

# 2. Boundary: exp == TODAY_UTC (midnight rollover) must fail.
printf 'CVE-2026-00001 exp:2026-11-30\n' > "$WORK/boundary.trivyignore"
TRIVYIGNORE_FILE="$WORK/boundary.trivyignore" TODAY_UTC=2026-11-30 bash "$SCRIPT" >/dev/null 2>&1 && rc=0 || rc=$?
check "exp == TODAY_UTC fails closed" "$rc" 1

# 3. Past expiry must fail.
printf 'CVE-2026-00002 exp:2026-11-29\n' > "$WORK/past.trivyignore"
TRIVYIGNORE_FILE="$WORK/past.trivyignore" TODAY_UTC=2026-11-30 bash "$SCRIPT" >/dev/null 2>&1 && rc=0 || rc=$?
check "past expiry fails closed" "$rc" 1

# 4. Undated entry must fail.
printf 'CVE-2026-00003\n' > "$WORK/undated.trivyignore"
TRIVYIGNORE_FILE="$WORK/undated.trivyignore" TODAY_UTC=2026-11-30 bash "$SCRIPT" >/dev/null 2>&1 && rc=0 || rc=$?
check "missing exp: date fails closed" "$rc" 1

# 5. Within WARN_DAYS (5d left vs WARN_DAYS=7) passes with warning annotation.
printf 'CVE-2026-00004 exp:2026-12-05\n' > "$WORK/warn.trivyignore"
out="$(TRIVYIGNORE_FILE="$WORK/warn.trivyignore" TODAY_UTC=2026-11-30 WARN_DAYS=7 bash "$SCRIPT" 2>&1)" && rc=0 || rc=$?
check "within WARN_DAYS passes" "$rc" 0
if printf '%s\n' "$out" | grep -q '::warning::'; then
  printf 'PASS  %-50s\n' "within WARN_DAYS emits ::warning::"
else
  printf 'FAIL  %-50s\n' "within WARN_DAYS missing ::warning::"
  fail=1
fi

# 6. Well past WARN_DAYS (20d left vs WARN_DAYS=7) passes without warning.
printf 'CVE-2026-00005 exp:2026-12-20\n' > "$WORK/ok.trivyignore"
out="$(TRIVYIGNORE_FILE="$WORK/ok.trivyignore" TODAY_UTC=2026-11-30 WARN_DAYS=7 bash "$SCRIPT" 2>&1)" && rc=0 || rc=$?
check "outside WARN_DAYS passes" "$rc" 0
if printf '%s\n' "$out" | grep -q '::warning::'; then
  printf 'FAIL  %-50s\n' "outside WARN_DAYS unexpectedly warned"
  fail=1
else
  printf 'PASS  %-50s\n' "outside WARN_DAYS stays quiet"
fi

echo "----"
if [ "$fail" = "0" ]; then
  echo "ALL PASS"
else
  echo "FAILURES"
  exit 1
fi
