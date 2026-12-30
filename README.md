# Houdini CLI

Control a running Houdini instance from the terminal. No MCP, no Python venv, no JSON parsing. Just curl. Let your agent use it (`hctl help` lists the commands) or mess with active Houdini session yourself from command line.

## How It Works

```
hctl.sh ←→ HTTP ←→ RPC Service ←→ Houdini
 (curl)   :9876   (inside Houdini)
```

## Install

### 1. Copy shelf tool to Houdini

```sh
cp houdini_rpc.shelf ~/Library/Preferences/houdini/21.0/toolbar/
```

In the copy, change `/path/to/houdini-rpc-server` (two places) to the folder of this repo.

### 2. Add `hctl.sh` to your PATH

```sh
ln -s /path/to/houdini-rpc-server/hctl.sh ~/.local/bin/hctl
```

## Usage

**Start Houdini** and click the **Start RPC** shelf button.

```sh
# Execute Python in Houdini
hctl exec "hou.hipFile.path()"
hctl exec "hou.node('/obj').createNode('box')"
hctl exec "[n.path() for n in hou.selectedNodes()]"

# Run a Python file, or read code from stdin
hctl run script.py
echo "hou.frame()" | hctl exec -

# Scene info, including which Houdini process answers
hctl scene

# Save a picture of the viewport, prints the file path
hctl look
hctl look -f 24 -c /obj/cam1 -o view.png

# One node: connections, flags, errors, changed parameters, keyframes, code
hctl node /obj/geo1

# Network as Graphviz DOT graph
hctl dot /obj/geo1
hctl dot /obj/geo1 | dot -Tpng -o graph.png

# Node errors
hctl errors /obj
```

`exec` and `run` show everything the code prints, then the value of the last line.
If the code fails, the traceback goes to stderr and `hctl` exits with 1.
Each `exec` or `run` is one step in Houdini's undo history, named `hctl: ...`.

New nodes never cover each other or the nodes that were already there: after each `exec` or `run`, new nodes that overlap are moved to a free place. Older nodes stay where they are, and so do new ones you placed without overlap.

`look` takes the first visible Scene View (objects or Solaris) and puts your frame and view back afterwards. In Solaris the camera is a prim path, like `/cameras/camera1`.

Commands run one at a time on Houdini's main thread. If Houdini is busy or shows a dialog, `hctl` gives up after 20 seconds and nothing is run.

### In the background

`-b` talks to a second Houdini without a window (hython). It has its own scene, so the open Houdini is not touched and nothing comes to the front.

```sh
hctl -b start scene.hip      # or without a file, for an empty scene
hctl -b exec "hou.node('/obj').createNode('geo')"
hctl -b look -o view.png
hctl -b exec "hou.hipFile.save('/path/to/result.hip')"
hctl -b stop                 # -f drops unsaved changes
```

There is no viewport here, so `look` renders a Karma preview of up to 10 seconds. Without `-c` it shows everything from a temporary camera. If `/obj` has visible geometry it is used, otherwise `/stage`.

In the Houdini app, `look` brings the Houdini window to the front.

### Raw curl

```sh
curl http://localhost:9876/scene
curl -X POST http://localhost:9876/exec --data-binary "hou.hipFile.path()"
curl http://localhost:9876/dot?path=/obj/geo1
curl http://localhost:9876/errors?path=/obj
```

### Environment

- `HOUDINI_URL` — RPC endpoint (default: `http://localhost:9876`)
- `HOUDINI_TIMEOUT` — seconds to wait for a command to finish (default: 600). The command itself is not stopped.
- `HYTHON` — the hython for `-b start`. Default: the version of the open Houdini, otherwise the current one.
- `HOUDINI_RPC_HEADLESS=1` — let hython sessions start the server too. By default `start()` skips them, so a background render cannot take the port from the open Houdini.

Requests from web pages (with an `Origin` header) are refused.

## Requirements

- Houdini 20.5+
- `curl`

## Files

- **`hctl.sh`** — CLI wrapper, plain curl
- **`houdini_rpc_service.py`** — runs inside Houdini, executes code with `hou` module access
- **`houdini_rpc.shelf`** — shelf tool, copy to `~/Library/Preferences/houdini/<version>/toolbar/`

## Resources

Inspired by https://github.com/OleksandrChekhovskyi/hax/blob/master/docs/philosophy.md

## License

MIT
