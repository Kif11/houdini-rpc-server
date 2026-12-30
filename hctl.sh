#!/bin/sh
# hctl - CLI for Houdini RPC service
# Requires: curl
#
# Usage:
#   hctl exec "hou.node('/obj').createNode('box')"
#   hctl run script.py
#   hctl scene
#   hctl dot /obj/geo1
#   hctl errors /obj
#
# Environment:
#   HOUDINI_URL  - RPC endpoint (default: http://localhost:9876)

URL="${HOUDINI_URL:-http://localhost:9876}"

die() { echo "hctl: $*" >&2; exit 1; }

command -v curl >/dev/null 2>&1 || die "'curl' is required but not installed"

NL='
'

# Send a request. Prints the reply; on a Houdini error prints it to stderr and exits 1.
request() {
    out=$(curl -sS -w '\n%{http_code}' "$@")
    rc=$?
    if [ $rc -eq 7 ]; then
        die "no Houdini at $URL. Is it open, with the RPC service started (shelf: Start RPC)?"
    fi
    [ $rc -eq 0 ] || exit $rc
    code=${out##*"$NL"}
    body=${out%"$NL"*}
    if [ "$code" -ge 400 ]; then
        printf '%s\n' "$body" >&2
        exit 1
    fi
    [ -z "$body" ] || printf '%s\n' "$body"
}

case "${1:-}" in
    exec)
        [ -n "${2:-}" ] || die "usage: hctl exec <python-code>   (or '-' to read from stdin)"
        if [ "$2" = "-" ]; then
            request -X POST "$URL/exec" --data-binary @-
        else
            request -X POST "$URL/exec" --data-binary @- <<EOF
$2
EOF
        fi
        ;;
    run)
        [ -n "${2:-}" ] || die "usage: hctl run <file.py>"
        [ -r "$2" ] || die "cannot read file: $2"
        request -X POST "$URL/exec" --data-binary @- < "$2"
        ;;
    scene)
        request "$URL/scene"
        ;;
    dot|errors)
        request -G "$URL/$1" --data-urlencode "path=${2:-/obj}"
        ;;
    ''|help|-h|--help)
        cat <<EOF
hctl - control a running Houdini instance

Usage:
  hctl exec <code>    execute Python in Houdini (quote the string, or - for stdin)
  hctl run <file.py>  execute a Python file in Houdini
  hctl scene          show scene info (hip, process, frames, selection)
  hctl dot [path]     network as Graphviz DOT graph (default: /obj)
  hctl errors [path]  list node errors (default: /obj)

exec and run print the output and the value of the last line.
Errors go to stderr with exit code 1.

Raw curl:
  curl http://localhost:9876/scene
  curl -X POST http://localhost:9876/exec --data-binary "hou.hipFile.path()"

Environment:
  HOUDINI_URL  RPC endpoint (default: http://localhost:9876)
EOF
        ;;
    *)
        die "unknown command: $1 (try: hctl help)"
        ;;
esac
