#!/bin/sh
set -eu

env_file="${1:-.env.production}"
backup_dir="${2:-./backups}"
timestamp="$(date -u +%Y%m%dT%H%M%SZ)"
backup_file="${backup_dir}/aihub-${timestamp}.dump"
temporary_file="${backup_file}.tmp"

umask 077
mkdir -p "$backup_dir"
trap 'rm -f "$temporary_file"' EXIT HUP INT TERM

docker compose --env-file "$env_file" exec -T db \
  sh -c 'pg_dump --format=custom --username="$POSTGRES_USER" "$POSTGRES_DB"' \
  > "$temporary_file"
test -s "$temporary_file"
mv "$temporary_file" "$backup_file"
printf 'Created backup: %s\n' "$backup_file"
