#!/bin/sh
set -eu

mode=$1
file=$2
name=$3
directory=$4
if ! printf '%s\n' "$name" | grep -Eq '^[0-9A-F]{24}([.][0-9A-F]{8}[.]backup)?$|^[0-9A-F]{8}[.]history$'; then
    printf '%s\n' 'Invalid PostgreSQL archive filename' >&2
    exit 1
fi
target="$directory/$name"

case "$mode" in
    restore)
        cp -- "$target" "$file"
        ;;
    archive)
        if [ -e "$directory/.drill-blocked" ]; then
            printf '%s\n' 'PITR drill injected archive write failure' >&2
            exit 1
        fi
        temporary=$(mktemp "$directory/.wal-XXXXXXXX")
        trap 'rm -f -- "$temporary"' EXIT
        cp -- "$file" "$temporary"
        cmp -s -- "$file" "$temporary"
        sync -f "$temporary"
        # A hard link publishes atomically without replacing an existing archive entry.
        if ! ln -- "$temporary" "$target" 2>/dev/null && ! cmp -s -- "$temporary" "$target"; then
            printf 'WAL archive conflict: %s\n' "$name" >&2
            exit 1
        fi
        sync -f "$directory"
        ;;
    *)
        exit 1
        ;;
esac
