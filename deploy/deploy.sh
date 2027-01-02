#!/usr/bin/env bash
# Ships origin/main: builds an image, tests it, then points telegram-ai-digest:prod at it.
# Run by telegram-ai-digest-deploy.timer. See deploy/README.md.
#
#   deploy.sh                     one pass (does nothing if origin/main is already live)
#   deploy.sh --step-done <name>  record a manual step as done, so the next pass continues
set -uo pipefail
STATE="$HOME/.telegram-ai-digest"
REPO="$STATE/repo"                 # a clone used only for deploying
APP_DIR="${DIGEST_APP_DIR:-/opt/telegram-news-digest}"
LOG="$STATE/deploy.log"            # dev-poller reports every line here, so only one-line outcomes
OUT="$STATE/build.log"             # full output of the last pass
FAILED="$STATE/deploy.failed"      # "<sha> <epoch> <attempts>"
DEPLOYED="$STATE/deployed"
STEPS_DONE="$STATE/steps.done"
IMAGE=telegram-ai-digest
BUILD_TIMEOUT="${BUILD_TIMEOUT:-25m}"
FAIL_COOLDOWN_SECS="${FAIL_COOLDOWN_SECS:-1800}"
MAX_DEPLOY_ATTEMPTS="${MAX_DEPLOY_ATTEMPTS:-3}"

log() { echo "$(date -Is) $*" >> "$LOG"; }

# fail <message> [attempts]: keep the old image live and remember the failure.
fail() {
  log "$1; still running $was"
  echo "$remote $(date +%s) ${2:-$((prev_attempts + 1))}" > "$FAILED"
  exit 1
}

in_image() { timeout -k 30 10m docker run --rm --network none "$@" >> "$OUT" 2>&1; }

check_image() {
  # Only the tests are mounted: a module missing from the image must fail here.
  in_image -v "$REPO/test_digest.py:/app/test_digest.py:ro" -v "$REPO/tests:/app/tests:ro" "$1" \
    python -m pytest test_digest.py -q -p no:cacheprovider || fail "tests failed in $1 (see $OUT)"
  # No network, no secrets, no mounted folders: this cannot publish or send.
  in_image -v "$REPO/tests:/app/tests:ro" \
    -e API_ID=0 -e API_HASH=0 -e PHONE_NUMBER=0 -e CHANNEL_USERNAMES=x -e TARGET_CHANNEL=0 \
    -e CLAUDE_API_KEY=x -e HTML_OUTPUT_DIR=/tmp -e PUBLIC_BASE_URL=http://localhost "$1" \
    sh -c 'python digest.py --fixture tests/fixtures/sample_digest.json --dry-run --output /tmp/out.html && test -s /tmp/out.html' \
    || fail "dry run failed in $1 (see $OUT)"
  # A release that needs a new setting must stop here, not at 07:00.
  in_image -v "$APP_DIR/.env:/app/.env:ro" "$1" python -c 'import digest; digest.load_config()' \
    || fail "production .env is not valid for $1 (see $OUT)"
  in_image -w /app/scripts/wa "$1" sh -c \
    'node --check send.js && node --input-type=module -e "import \"@whiskeysockets/baileys\"; import \"qrcode-terminal\""' \
    || fail "WhatsApp script check failed in $1 (see $OUT)"
}

# Steps run in name order, once each. <name>.sh runs here; <name>.manual.md stops the deploy.
run_steps() {
  local f name
  for f in deploy/steps/*.sh deploy/steps/*.manual.md; do echo "$f"; done | sort | while read -r f; do
    [ -f "$f" ] || continue
    name=$(basename "$f")
    grep -qxF "$name" "$STEPS_DONE" && continue
    if [[ "$name" == *.manual.md ]]; then
      fail "manual step needed before $1 can go live: do deploy/steps/$name, then run deploy.sh --step-done $name" "$MAX_DEPLOY_ATTEMPTS"
    fi
    IMAGE="$1" APP_DIR="$APP_DIR" timeout -k 30 5m bash "$f" < /dev/null >> "$OUT" 2>&1 || fail "step $name failed (see $OUT)"
    echo "$name" >> "$STEPS_DONE"
  done
}

main() {
  touch "$STEPS_DONE"
  if [ "${1:-}" = --step-done ]; then
    [ -f "$REPO/deploy/steps/${2:-}" ] || { echo "no such step: ${2:-}" >&2; exit 1; }
    echo "$2" >> "$STEPS_DONE"
    rm -f "$FAILED"
    echo "recorded; the next deploy pass continues"
    exit 0
  fi

  cd "$REPO" || exit 1
  local err
  err=$(git fetch -q origin 2>&1) || { log "fetch failed: ${err//[$'\r\n']/ }"; exit 1; }
  remote=$(git rev-parse origin/main)
  was=$(cat "$DEPLOYED" 2>/dev/null || echo none)
  [ "$remote" = "$was" ] && exit 0
  was=${was:0:7}

  prev_attempts=0
  if [ -f "$FAILED" ]; then
    read -r f_sha f_ts f_n < "$FAILED"
    if [ "$f_sha" = "$remote" ]; then
      prev_attempts=$f_n
      [ "$prev_attempts" -ge "$MAX_DEPLOY_ATTEMPTS" ] && exit 0  # given up; a newer commit retries
      [ $(($(date +%s) - f_ts)) -lt "$FAIL_COOLDOWN_SECS" ] && exit 0
    fi
  fi

  local short=${remote:0:7} rc
  local new="$IMAGE:$short"
  log "deploying $short (was $was)"
  git checkout -q --detach "$remote" > "$OUT" 2>&1 || fail "checkout of $short failed (see $OUT)"
  timeout -k 30 "$BUILD_TIMEOUT" docker build --build-arg IMAGE_TAG="$short" --build-arg GIT_BRANCH=main \
    --build-arg GIT_COMMIT="$short" -t "$new" . >> "$OUT" 2>&1
  rc=$?
  [ $rc -eq 0 ] || fail "build of $short failed (exit $rc, see $OUT)"
  check_image "$new"

  # run.sh holds this lock during a digest run: steps may edit the pages a run is writing.
  exec 9> "$STATE/run.lock"
  flock -w 1800 9 || fail "a digest run has held the lock for 30 minutes"
  run_steps "$new" || exit 1

  if docker image inspect "$IMAGE:prod" > /dev/null 2>&1; then
    docker tag "$IMAGE:prod" "$IMAGE:prod-previous" || fail "could not tag prod-previous"
  fi
  install -m 755 deploy/run.sh "$APP_DIR/run.sh.new" && mv "$APP_DIR/run.sh.new" "$APP_DIR/run.sh" \
    || fail "could not install run.sh"
  docker tag "$new" "$IMAGE:prod" || fail "could not tag prod"
  echo "$remote" > "$DEPLOYED"
  rm -f "$FAILED"
  log "deployed $short ok"
}

# In a function so bash has read the whole file before the checkout above replaces it.
main "$@"; exit
