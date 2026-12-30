#!/bin/sh
# hctl - CLI for Houdini RPC service
# Requires: curl
#
# Usage:
#   hctl exec "hou.node('/obj').createNode('box')"
#   hctl run script.py
#   hctl scene
#   hctl look -f 24 -o view.png
#   hctl node /obj/geo1
#   hctl dot /obj/geo1
#   hctl errors /obj
#   hctl -b start scene.hip   (Houdini without a window, then: hctl -b <command>)
#
# Environment:
#   HOUDINI_URL      - RPC endpoint (default: http://localhost:9876)
#   HOUDINI_TIMEOUT  - seconds to wait for a command to finish (default: 600)

URL="${HOUDINI_URL:-http://localhost:9876}"
BACKGROUND_PORT=9877
background=
if [ "${1:-}" = "-b" ]; then
    background=1
    URL="http://localhost:$BACKGROUND_PORT"
    shift
fi
TIMEOUT="${HOUDINI_TIMEOUT:-600}"

die() { echo "hctl: $*" >&2; exit 1; }

case "$TIMEOUT" in
    *[!0-9]*|0) die "HOUDINI_TIMEOUT must be a whole number of seconds" ;;
esac

command -v curl >/dev/null 2>&1 || die "'curl' is required but not installed"

NL='
'

# Send a request. Prints the reply; on a Houdini error prints it to stderr and exits 1.
request() {
    # Houdini answers in time by itself; --max-time is for when it is frozen
    out=$(curl -sS -w '\n%{http_code}' --max-time $((TIMEOUT + 30)) -H "X-Hctl-Timeout: $TIMEOUT" "$@")
    rc=$?
    if [ $rc -eq 7 ]; then
        [ -z "$background" ] || die "no background Houdini is running. Start one with: hctl -b start [scene.hip]"
        die "no Houdini at $URL. Is it open, with the RPC service started (shelf: Start RPC)?"
    fi
    if [ $rc -eq 28 ]; then
        die "Houdini is not answering, it may be frozen or very busy. The command may still run later."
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

# hython of the open Houdini, so that both use the same version; else the current one
find_hython() {
    if [ -n "${HYTHON:-}" ]; then echo "$HYTHON"; return; fi
    hfs=$(curl -s --max-time 25 -X POST "${HOUDINI_URL:-http://localhost:9876}/exec" \
        --data-binary "hou.getenv('HFS')" 2>/dev/null)
    for f in "$hfs/bin/hython" "$(command -v hython)" \
        /Applications/Houdini/Current/Frameworks/Houdini.framework/Versions/Current/Resources/bin/hython; do
        if [ -x "$f" ]; then echo "$f"; return; fi
    done
}

start_background() {
    if curl -s --max-time 5 "$URL/" >/dev/null; then
        die "a background Houdini is already running (hctl -b scene shows it)"
    fi
    hip=${1:-}
    if [ -n "$hip" ]; then
        [ -r "$hip" ] || die "cannot read file: $hip"
        case "$hip" in /*) ;; *) hip=$PWD/$hip ;; esac
    fi
    # this script may be a link, the service is next to the real file
    self=$0
    while [ -L "$self" ]; do
        link=$(readlink "$self")
        case "$link" in /*) self=$link ;; *) self=$(dirname "$self")/$link ;; esac
    done
    service=$(cd "$(dirname "$self")" && pwd)/houdini_rpc_service.py
    hython=$(find_hython)
    [ -n "$hython" ] || die "hython not found, set HYTHON to its path"
    log=${TMPDIR:-/tmp}/hctl_background.log
    nohup "$hython" "$service" "$BACKGROUND_PORT" ${hip:+"$hip"} >"$log" 2>&1 </dev/null &
    pid=$!
    waited=0
    until curl -s --max-time 5 "$URL/" >/dev/null; do
        if ! kill -0 $pid 2>/dev/null; then
            tail -5 "$log" >&2
            die "background Houdini did not start, log: $log"
        fi
        waited=$((waited + 1))
        [ $waited -lt "$TIMEOUT" ] || die "still loading after $TIMEOUT s (pid $pid), log: $log"
        sleep 1
    done
    request "$URL/scene"
}

case "${1:-}" in
    start)
        [ -n "$background" ] || die "usage: hctl -b start [scene.hip]"
        start_background "${2:-}"
        ;;
    stop)
        [ -n "$background" ] || die "usage: hctl -b stop [-f]"
        case "${2:-}" in
            '') request -X POST "$URL/stop" ;;
            -f) request -X POST "$URL/stop?force=1" ;;
            *) die "usage: hctl -b stop [-f]" ;;
        esac
        ;;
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
        request -X POST "$URL/exec" -H "X-Hctl-Label: run $(basename "$2")" --data-binary @- < "$2"
        ;;
    scene)
        request "$URL/scene"
        ;;
    look)
        shift
        frame= camera= output=
        while [ $# -gt 0 ]; do
            case "$1" in
                -f|-c|-o) [ -n "${2:-}" ] || die "look: $1 needs a value" ;;
                *) die "usage: hctl look [-f frame] [-c camera] [-o file.png]" ;;
            esac
            case "$1" in
                -f) frame=$2 ;;
                -c) camera=$2 ;;
                -o) case "$2" in /*) output=$2 ;; *) output=$PWD/$2 ;; esac ;;
            esac
            shift 2
        done
        set --
        [ -z "$frame" ] || set -- "$@" --data-urlencode "frame=$frame"
        [ -z "$camera" ] || set -- "$@" --data-urlencode "camera=$camera"
        [ -z "$output" ] || set -- "$@" --data-urlencode "output=$output"
        request -G "$URL/look" "$@"
        ;;
    node)
        [ -n "${2:-}" ] || die "usage: hctl node <path>"
        request -G "$URL/node" --data-urlencode "path=$2"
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
  hctl look           save a picture of the viewport and print its path
       [-f frame] [-c camera] [-o file.png]
  hctl node <path>    one node: connections, flags, errors, changed parameters
  hctl dot [path]     network as Graphviz DOT graph (default: /obj)
  hctl errors [path]  list node errors (default: /obj)

Background, without a window (its own scene, separate from the open Houdini):
  hctl -b start [scene.hip]  start it, optionally with a scene
  hctl -b <command>          any command above; look renders a picture
  hctl -b stop [-f]          stop it, -f drops unsaved changes

In the Houdini app, look brings its window to the front. With -b nothing does.

exec and run print the output and the value of the last line.
Errors go to stderr with exit code 1.
Each exec or run is one undo step in Houdini.
New nodes that overlap are moved apart; older nodes stay where they are.

Raw curl:
  curl http://localhost:9876/scene
  curl -X POST http://localhost:9876/exec --data-binary "hou.hipFile.path()"

Environment:
  HOUDINI_URL      RPC endpoint (default: http://localhost:9876)
  HOUDINI_TIMEOUT  seconds to wait for a command to finish (default: 600)
  HYTHON           hython to use for -b start (default: same version as the open Houdini)
EOF
        ;;
    *)
        die "unknown command: $1 (try: hctl help)"
        ;;
esac
