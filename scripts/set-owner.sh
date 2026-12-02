#!/bin/sh
set -eu

if [ "$#" -ne 1 ]; then
  echo "usage: scripts/set-owner.sh <email>" >&2
  exit 2
fi

repo_dir=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$repo_dir"
exec python -m app.set_owner "$1"
