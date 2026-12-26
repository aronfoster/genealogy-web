#!/bin/sh
# Dedicated root-owned public clone. Serialize refresh as well as activation.
set -eu
umask 077
fail() { echo "$1" >&2; exit 1; }
cd "$(dirname "$0")/.."
exec 9>.git/site.lock
flock -n 9 || fail "Another update is running"
case "${1-}" in
  deploy)
    test "$(git branch --show-current)" = main || fail "Public checkout must be on main"
    changes=$(git status --porcelain) || fail "Cannot inspect public checkout"
    test -z "$changes" || fail "Public checkout has local changes"
    git pull --quiet --ff-only origin main || fail "Cannot refresh public main"
    test "$(git rev-parse HEAD)" = "$(git rev-parse FETCH_HEAD)" || fail "Public checkout differs from fetched main"
    ;;
  adopt)
    test "$(git branch --show-current)" = main || fail "Public checkout must be on main"
    changes=$(git status --porcelain) || fail "Cannot inspect public checkout"
    test -z "$changes" || fail "Public checkout has local changes"
    ;;
  rollback) ;; # local recovery must work offline
  *) fail "Expected deploy, adopt or rollback" ;;
esac
exec /usr/bin/python3 -B -E -s scripts/site_update.py "$@"
