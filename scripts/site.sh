#!/bin/sh
# Dedicated root-owned public clone. Serialize refresh as well as activation.
set -eu
umask 077
cd "$(dirname "$0")/.."
exec 9>.git/site.lock
flock -n 9 || exit 1
case "${1-}" in
  deploy)
    test "$(git branch --show-current)" = main
    test -z "$(git status --porcelain)"
    git pull --quiet --ff-only origin main
    test "$(git rev-parse HEAD)" = "$(git rev-parse FETCH_HEAD)"
    ;;
  rollback) ;; # local recovery must work offline
  *) exit 2 ;;
esac
exec /usr/bin/python3 -B scripts/site_update.py "$@"
