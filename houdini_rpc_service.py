"""
Houdini HTTP RPC Service
Runs INSIDE Houdini and provides an HTTP API for executing Python code.
This runs in the Houdini GUI's Python environment.

Endpoints:
  POST /exec         - body is raw Python code, returns stdout
                       and the value of the last line; errors return a traceback (HTTP 500)
  GET  /scene        - scene info as plain text
  GET  /node?path    - one node in full as plain text
  GET  /look         - save a viewport picture, returns its path
                       (optional: frame, camera, output)
  POST /stop         - end a background session (force=1 drops unsaved changes)
  GET  /dot?path    - network as Graphviz DOT graph
  GET  /errors?path  - node errors as plain text
  GET  /             - this help text

Requests run one at a time on Houdini's main thread. If Houdini is busy the
reply is HTTP 503 and nothing was run; if a command takes too long it is 504.
"""

import ast
import contextlib
import math
import os
import queue
import shutil
import sys
import tempfile
import threading
import time
import traceback
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from io import StringIO
from urllib.parse import urlparse, parse_qs

import hou

START_TIMEOUT = 20   # seconds to wait for Houdini to pick up a request
RUN_TIMEOUT = 600    # seconds to wait for it to finish (header X-Hctl-Timeout)


# --- running requests on the main thread ---
#
# HTTP threads put jobs in a queue, Houdini's event loop takes them out.
# hdefereval does the same but waits forever when Houdini is busy.

class Job:
    def __init__(self, func, label):
        self.func = func
        self.label = label
        self.reply = None
        self.started = None
        self.done = threading.Event()
        self._claim = threading.Lock()

    def claim(self):
        """True for the first caller only: either Houdini runs the job or the
        waiting request gives up on it, never both."""
        return self._claim.acquire(blocking=False)

    def run(self):
        global _current
        self.started = time.time()
        _current = self
        try:
            self.reply = self.func()
        except BaseException as e:
            self.reply = (500, f'{type(e).__name__}: {e}')
        finally:
            _current = None
            self.done.set()


_jobs = queue.Queue()
_current = None  # the job that is running now


def _run_next_job():
    """Event loop callback: runs on the main thread about every 50 ms."""
    if _current:  # a dialog opened by a job keeps the event loop going
        return
    try:
        job = _jobs.get_nowait()
    except queue.Empty:
        return
    if job and job.claim():
        job.run()


def _run_jobs_forever():
    """hython has no event loop, so a worker thread runs the jobs."""
    while True:
        job = _jobs.get()
        if job is None:
            return
        if job.claim():
            job.run()


def _call(func, label, run_timeout=RUN_TIMEOUT):
    """Run func in Houdini and return its (status, text)."""
    job = Job(func, label)
    _jobs.put(job)
    start_timeout = min(START_TIMEOUT, run_timeout)
    if not job.done.wait(start_timeout):
        if job.claim():
            current = _current
            if current:
                why = f'it is still running "{current.label}" ({time.time() - current.started:.0f} s)'
            else:
                why = 'it is probably cooking, rendering or showing a dialog'
            return 503, f'Houdini is busy: {why}. Nothing was run, try again later.'
        if not job.done.wait(run_timeout - start_timeout):
            return 504, (f'No result after {run_timeout:g} s. "{job.label}" is still running in Houdini, '
                         'or it opened a dialog there. It was not stopped, its output will be lost.')
    return job.reply


def _short(text, size=60):
    lines = text.strip().splitlines() or ['']
    text = lines[0]
    return text if len(lines) == 1 and len(text) <= size else text[:size - 3] + '...'


class HoudiniHandler(BaseHTTPRequestHandler):

    def log_message(self, format, *args):
        pass

    def _from_browser(self):
        # web pages send an Origin header; do not let them run code in Houdini
        if self.headers.get('Origin'):
            self._text(403, 'Requests from web pages are not allowed')
            return True
        return False

    def do_GET(self):
        if self._from_browser():
            return
        parsed = urlparse(self.path)
        path = parsed.path.rstrip('/')
        qs = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        ctx = qs.get('path', '/obj')

        if path == '':
            self._text(200, __doc__.strip())
        elif path == '/scene':
            self._reply(scene_info, 'scene')
        elif path == '/node':
            self._reply(lambda: node_info(ctx), f'node {ctx}')
        elif path == '/look':
            self._reply(lambda: look(qs.get('frame'), qs.get('camera'), qs.get('output')), 'look')
        elif path == '/dot':
            self._reply(lambda: dot_graph(ctx), f'dot {ctx}')
        elif path == '/errors':
            self._reply(lambda: node_errors(ctx), f'errors {ctx}')
        else:
            self._text(404, f'Not found: {path}')

    def do_POST(self):
        if self._from_browser():
            return
        parsed = urlparse(self.path)
        path = parsed.path.rstrip('/')

        if path == '/exec':
            length = int(self.headers.get('Content-Length', 0))
            code = self.rfile.read(length).decode('utf-8')
            # headers arrive as latin-1, file names can be anything
            label = self.headers.get('X-Hctl-Label', '').encode('latin-1').decode('utf-8', 'replace')
            label = _short(label or code)
            self._reply(lambda: run_code(code, label), label)
        elif path == '/stop':
            force = parse_qs(parsed.query).get('force') == ['1']
            self._reply(lambda: quit_background(force), 'stop')
        else:
            self._text(404, f'Not found: {path}')

    # --- helpers ---

    def _reply(self, func, label):
        try:
            timeout = float(self.headers.get('X-Hctl-Timeout') or RUN_TIMEOUT)
        except ValueError:
            self._text(400, 'The timeout must be a number of seconds')
            return
        self._text(*_call(func, label, timeout))

    def _text(self, code, body):
        try:
            self.send_response(code)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.end_headers()
            self.wfile.write(body.encode('utf-8', 'replace'))
        except ConnectionError:
            pass  # the caller did not wait for the reply


# --- commands, each returns (HTTP status, text) ---

def run_code(code, label):
    global _code_was_run
    _code_was_run = True
    old_stdout = sys.stdout
    sys.stdout = captured = StringIO()
    status = 200
    try:
        env = {"hou": hou, "__name__": "__hctl__"}
        tree = ast.parse(code, '<hctl>')
        # like a Python prompt: if the last line is an expression, show its value
        last = None
        if tree.body and isinstance(tree.body[-1], ast.Expr):
            last = ast.Expression(tree.body.pop().value)
        with _one_undo_step(code, label), _new_nodes_apart():
            exec(compile(tree, '<hctl>', 'exec'), env)
            if last is not None:
                result = eval(compile(last, '<hctl>', 'eval'), env)
                if result is not None:
                    print(result)
    except BaseException:  # also SystemExit, which would end Houdini
        status = 500
        print(traceback.format_exc())
    finally:
        sys.stdout = old_stdout
    return status, captured.getvalue().rstrip('\n')


def _one_undo_step(code, label):
    # Houdini refuses to undo inside an undo group. A group without changes
    # leaves no undo step.
    if 'performUndo' in code or 'performRedo' in code:
        return contextlib.nullcontext()
    return hou.undos.group(f'hctl: {label}')


# --- keep new nodes from overlapping ---
#
# createNode puts every node at 0,0. After each exec or run, new nodes that
# overlap something are moved. Nodes that were there before never move.

NODE_GAP = 0.3  # free space around a node, in network editor units


@contextlib.contextmanager
def _new_nodes_apart():
    known = _node_ids()

    def scene_changed(event_type):
        # nodes that come from a file keep their places
        if event_type in (hou.hipFileEventType.AfterLoad, hou.hipFileEventType.AfterClear,
                          hou.hipFileEventType.AfterMerge):
            known.update(_node_ids())

    hou.hipFile.addEventCallback(scene_changed)
    try:
        yield
    finally:  # also after an error: the nodes made before it stay
        hou.hipFile.removeEventCallback(scene_changed)
        by_parent = {}
        for node in _all_nodes():
            if node.sessionId() not in known:
                by_parent.setdefault(node.parent(), []).append(node)
        for parent, nodes in by_parent.items():
            try:
                _spread(parent, nodes)
            except hou.Error as e:  # for example a locked asset
                print(f'Could not arrange the new nodes in {parent.path()}: {e.instanceMessage()}')


def _all_nodes():
    return hou.root().allSubChildren(recurse_in_locked_nodes=False)


def _node_ids():
    return {node.sessionId() for node in _all_nodes()}


def _rect(node, label=False):
    """left, bottom, right, top; with label also the name to the right of it."""
    (x, y), (width, height) = node.position(), node.size()
    if label:
        width += 0.2 + 0.13 * len(node.name())
    return x, y, x + width, y + height


def _overlap(a, b, gap=0.0):
    return (a[0] < b[2] + gap and b[0] < a[2] + gap and
            a[1] < b[3] + gap and b[1] < a[3] + gap)


def _any_overlap(nodes):
    """Compare neighbors from left to right, so big networks stay fast."""
    active = []
    for rect in sorted(_rect(n) for n in nodes):
        active = [other for other in active if other[2] > rect[0]]
        if any(_overlap(rect, other) for other in active):
            return True
        active.append(rect)
    return False


def _spread(parent, new):
    ids = {n.sessionId() for n in new}
    old = [n for n in parent.children() if n.sessionId() not in ids]
    if _any_overlap(new):
        widest = max(len(n.name()) for n in new)
        parent.layoutChildren(items=new, horizontal_spacing=0.5 + 0.13 * widest)
    old_rects = [_rect(n, label=True) for n in old]
    new_rects = [_rect(n) for n in new]
    if not any(_overlap(a, b) for a in new_rects for b in old_rects):
        return

    # move the new nodes together: below the old node they are connected to,
    # else next to where they are, then to the right until the place is free
    left, top = min(a[0] for a in new_rects), max(a[3] for a in new_rects)
    dx = dy = 0.0
    sources = [i for n in new for i in n.inputs() if i is not None and i.sessionId() not in ids]
    if sources:
        source = _rect(min(sources, key=lambda n: n.position()[1]))
        dx, dy = source[0] - left, source[1] - 3 * NODE_GAP - top
    new_rects = [_rect(n, label=True) for n in new]
    while True:
        moved = [(a[0] + dx, a[1] + dy, a[2] + dx, a[3] + dy) for a in new_rects]
        steps = [b[2] + NODE_GAP - a[0] for a in moved for b in old_rects if _overlap(a, b, NODE_GAP * 0.99)]
        if not steps:
            break
        dx += max(steps)
    for node in new:
        node.move((dx, dy))


def scene_info():
    try:
        info = hou.hipFile.path()
        saved = 'saved' if not hou.hipFile.hasUnsavedChanges() else 'unsaved'
        rng = hou.playbar.playbackRange()
        selected = ', '.join(n.path() for n in hou.selectedNodes()) or '(none)'
        pwd = hou.pwd().path() if hou.pwd() else '/'

        lines = [
            f'hip:       {info} ({saved})',
            f'process:   {"Houdini" if hou.isUIAvailable() else "hython (no UI)"}, pid {os.getpid()}',
            f'version:   {hou.applicationVersionString()}',
            f'frame:     {hou.frame()} / {rng[0]}-{rng[1]}',
            f'fps:       {hou.fps()}',
            f'context:   {pwd}',
            f'selected:  {selected}',
        ]
        return 200, '\n'.join(lines)
    except Exception as e:
        return 500, str(e)


def dot_graph(context_path):
    try:
        context = hou.node(context_path)
        if not context:
            return 404, f'Node not found: {context_path}'

        children = context.children()
        if not children:
            return 200, f'digraph "{context_path}" {{}}'

        def q(name):
            return '"' + name.replace('"', '\\"') + '"'

        lines = [f'digraph "{context_path}" {{']
        for node in children:
            lines.append(f'  {q(node.name())} [label="{node.name()}\\n{node.type().name()}"];')
        for node in children:
            for inp in node.inputs():
                if inp:
                    lines.append(f'  {q(inp.name())} -> {q(node.name())};')

        lines.append('}')
        return 200, '\n'.join(lines)
    except Exception as e:
        return 500, str(e)


def node_errors(context_path):
    try:
        context = hou.node(context_path)
        if not context:
            return 404, f'Node not found: {context_path}'

        lines = []
        total_err = 0
        total_warn = 0

        def walk(node):
            nonlocal total_err, total_warn
            try:
                errs = node.errors()
                if errs:
                    total_err += 1
                    lines.append(f'ERROR  {node.path()} ({node.type().name()})')
                    for e in errs:
                        lines.append(f'  {e}')
            except Exception:
                pass
            try:
                warns = node.warnings()
                if warns:
                    total_warn += 1
                    lines.append(f'WARN   {node.path()} ({node.type().name()})')
                    for w in warns:
                        lines.append(f'  {w}')
            except Exception:
                pass
            try:
                for child in node.children():
                    walk(child)
            except Exception:
                pass

        walk(context)

        if not lines:
            return 200, f'{context_path}: no errors or warnings'
        else:
            header = f'{context_path}: {total_err} errors, {total_warn} warnings\n\n'
            return 200, header + '\n'.join(lines)
    except Exception as e:
        return 500, f'Error: {e}'


MAX_KEYS = 40        # keyframes shown per parameter
MAX_RAMP_KEYS = 8
MAX_LINE = 300       # characters of a one-line value
MAX_CODE_LINES = 400

_SKIP_PARMS = {hou.parmTemplateType.Folder, hou.parmTemplateType.FolderSet,
               hou.parmTemplateType.Button, hou.parmTemplateType.Label,
               hou.parmTemplateType.Separator}

_FLAGS = (('isDisplayFlagSet', 'display'), ('isRenderFlagSet', 'render'),
          ('isBypassed', 'bypass'), ('isTemplateFlagSet', 'template'),
          ('isHardLocked', 'locked'), ('isSoftLocked', 'soft locked'),
          ('isUnloadFlagSet', 'unload'))


def node_info(path):
    node = hou.node(path)
    if not node:
        return 404, f'Node not found: {path}'

    kind = node.type()
    lines = [node.path(), f'type:      {kind.name()} ({kind.category().name()}, "{kind.description()}")']
    definition = kind.definition()
    if definition and not definition.libraryFilePath().startswith(hou.getenv('HFS', '')):
        lines.append(f'asset:     {definition.libraryFilePath()}')

    for c in node.inputConnections():
        source = c.inputNode()
        name = source.path() if source else f'input {c.subnetIndirectInput().number() + 1} of the parent'
        port = f' (output {c.outputIndex()})' if c.outputIndex() else ''
        lines.append(f'input {c.inputIndex()}:   {name}{port}')
    outputs = [c.outputNode().path() for c in node.outputConnections() if c.outputNode()]
    if outputs:
        lines.append(f'outputs:   {_limited(outputs, 20)}')
    if node.children():
        lines.append(f'children:  {len(node.children())}')

    flags = [label for method, label in _FLAGS if _flag(node, method)]
    lines.append(f'flags:     {", ".join(flags) or "(none)"}')
    if node.comment():
        lines.append('comment:   ' + node.comment().strip().replace('\n', '\n           '))
    for title, messages in (('ERROR', node.errors()), ('WARN', node.warnings())):
        lines += [f'{title}:'.ljust(11) + m.strip().replace('\n', '\n           ') for m in messages]

    parms, hidden = _changed_parms(node)
    lines.append('')
    lines.append(f'parameters changed from default (frame {hou.frame():g}):' if parms
                 else 'all parameters at default')
    lines += parms
    if hidden:
        lines.append(f'  ({hidden} hidden parameters also changed)')
    return 200, '\n'.join(lines)


def _flag(node, method):
    try:
        return getattr(node, method)()
    except (AttributeError, hou.Error):  # not every node type has every flag
        return False


def _limited(items, count):
    more = f' ... ({len(items)} in total)' if len(items) > count else ''
    return ', '.join(items[:count]) + more


def _is_changed(parm):
    # also compare expressions: one that gives the default value is still a change
    return not parm.isAtDefault(compare_temporary_defaults=False, compare_expressions=True)


def _changed_parms(node):
    lines = []
    hidden = 0
    for pt in node.parmTuples():
        template = pt.parmTemplate()
        if template.type() in _SKIP_PARMS or _in_ramp(pt):
            continue
        is_ramp = template.type() == hou.parmTemplateType.Ramp
        watched = list(pt) + (list(pt[0].multiParmInstances()) if is_ramp else [])
        if not any(_is_changed(p) for p in watched):
            continue
        if template.isHidden():
            hidden += 1
        elif is_ramp:
            lines.append(f'  {pt.name()} = {_ramp(pt[0])}')
        elif len(pt) > 1 and not any(p.keyframes() for p in pt):
            locked = ' (locked)' if any(p.isLocked() for p in pt) else ''
            lines.append(f'  {pt.name()} = ({", ".join(_value(p) for p in pt)}){locked}')
        else:
            for p in pt:
                if _is_changed(p):
                    locked = ' (locked)' if p.isLocked() else ''
                    lines.append(f'  {p.name()} {_parm(p)}{locked}')
    return lines, hidden


def _in_ramp(pt):
    if not pt.isMultiParmInstance():
        return False
    parent = pt.parentMultiParm()
    return parent is not None and parent.parmTemplate().type() == hou.parmTemplateType.Ramp


def _parm(p):
    keys = p.keyframes()
    if not keys:
        return f'= {_value(p)}'.replace('= \n', '=\n', 1)
    if len(keys) == 1 and keys[0].isExpressionSet() and not _is_curve(keys[0].expression()):
        return f'= {_block(keys[0].expression())}  [{_language(p)}, now {_evaluated(p)}]'
    shown = [_key(k) for k in keys]
    return f'keyframes: {_limited(shown, MAX_KEYS)}  [now {_evaluated(p)}]'


def _is_curve(expression):
    """True for bezier(), linear() and so on: plain animation between keys."""
    return expression.endswith('()') and expression[:-2] in (
        'bezier', 'linear', 'constant', 'cubic', 'ease', 'easein', 'easeout', 'spline',
        'qlinear', 'quintic', 'match', 'matchin', 'matchout', 'vmatch', 'vmatchin', 'vmatchout')


def _key(k):
    text = f'{k.frame():g}:'
    if isinstance(k, hou.Keyframe) and k.isValueSet():
        text += f' {k.value():.6g}'
    if k.isExpressionSet() and k.expression() != 'bezier()':
        text += f' {_short(k.expression())}'
    return text


def _language(p):
    return 'python' if p.expressionLanguage() == hou.exprLanguage.Python else 'hscript'


def _evaluated(p):
    try:
        value = p.eval()
    except hou.Error as e:
        return f'error: {_short(str(e))}'
    return f'{value:.6g}' if isinstance(value, float) else _short(str(value))


def _value(p):
    kind = p.parmTemplate().type()
    if kind == hou.parmTemplateType.Data:
        return '(data)'
    if kind == hou.parmTemplateType.Float:
        return f'{p.eval():.6g}'
    if kind != hou.parmTemplateType.String:
        return p.rawValue()
    raw = p.rawValue()
    if '\n' in raw.strip():
        return _block(raw)
    text = f'"{raw}"' if len(raw) <= MAX_LINE else f'"{raw[:MAX_LINE]}" ... ({len(raw)} characters)'
    if ('$' in raw or '`' in raw) and _evaluated(p) != _short(raw):
        text += f'  [now {_evaluated(p)}]'
    return text


def _block(text):
    """Code with several lines goes below its name, indented."""
    rows = text.strip('\n').splitlines()
    if len(rows) < 2:
        return text.strip()
    more = [f'    ... ({len(rows)} lines in total)'] if len(rows) > MAX_CODE_LINES else []
    return '\n' + '\n'.join(['    ' + r for r in rows[:MAX_CODE_LINES]] + more)


def _ramp(p):
    ramp = p.evalAsRamp()
    points = []
    for key, value in zip(ramp.keys(), ramp.values()):
        value = f'({", ".join(f"{v:.3g}" for v in value)})' if ramp.isColor() else f'{value:.3g}'
        points.append(f'{key:.3g}: {value}')
    return f'ramp {_limited(points, MAX_RAMP_KEYS)}'


def _save_on_background(picture, output, scheme=None):
    """Houdini leaves the viewport background transparent, which image viewers
    show as white. Put a solid color behind it, close to the viewport's own."""
    from hutil.Qt import QtGui
    color = {'Light': '#c8d2dc', 'Grey': '#808080', 'DarkGrey': '#303030'}.get(scheme.name() if scheme else '', '#000000')
    image = QtGui.QImage(picture)
    solid = QtGui.QImage(image.size(), QtGui.QImage.Format_RGB32)
    solid.fill(QtGui.QColor(color))
    painter = QtGui.QPainter(solid)
    painter.drawImage(0, 0, image)
    painter.end()
    return solid.save(output)


def _settle(viewer):
    """Karma draws in the background. The first picture after it started
    would show the view from before the camera change, so give it a moment."""
    if not viewer.isViewingSceneGraph() or viewer.currentHydraRenderer().startswith('Houdini'):
        return
    viewer.restartRenderer()
    end = time.time() + 1.5
    hou.ui.waitUntil(lambda: time.time() > end)


def look(frame=None, camera=None, output=None):
    """Save a picture of the scene."""
    if not output:
        output = os.path.join(tempfile.gettempdir(), time.strftime('hctl_look_%Y%m%d_%H%M%S.png'))
    if not os.path.splitext(output)[1]:
        output += '.png'
    if os.path.splitext(output)[1].lower() not in ('.png', '.jpg', '.jpeg'):
        return 400, 'The picture must be a .png or .jpg file'
    if not os.path.isdir(os.path.dirname(output)):
        return 400, f'Folder not found: {os.path.dirname(output)}'
    try:
        frame = hou.frame() if frame is None else float(frame)
    except ValueError:
        return 400, f'Not a frame number: {frame}'
    return (_look_viewport if _has_ui else _look_render)(frame, camera, output)


def _look_viewport(frame, camera, output):
    """Picture of the viewport the user sees, then put everything back."""
    viewers = [p for p in hou.ui.paneTabs()
               if p.type() == hou.paneTabType.SceneViewer and p.isCurrentTab()]
    if not viewers:
        return 404, 'No visible viewport. Is the Scene View tab behind another tab?'
    viewer = viewers[0]
    view = viewer.curViewport()

    old_frame = hou.frame()
    if camera:
        if viewer.isViewingSceneGraph():
            stage = viewer.stage()
            if not (camera.startswith('/') and stage and stage.GetPrimAtPath(camera)):
                return 404, f'Camera not found on the stage: {camera}'
            new_camera = camera
        else:
            new_camera = hou.node(camera)
            if not isinstance(new_camera, hou.ObjNode):
                return 404, f'Camera object not found: {camera}'

    # write to a simple path of our own, then save it from there: Houdini expands $ in
    # names, and a leftover file must not look like a new picture
    folder = tempfile.mkdtemp(prefix='hctl_')
    picture = os.path.join(folder, 'look.png')
    settings = viewer.flipbookSettings().stash()
    settings.output(picture)
    settings.outputToMPlay(False)
    settings.frameRange((frame, frame))
    settings.useResolution(False)
    settings.outputZoom(100)
    settings.useSheetSize(False)
    settings.cropOutMaskOverlay(False)
    settings.renderAllViewports(False)
    settings.beautyPassOnly(False)
    settings.initializeSimulations(False)
    settings.leaveFrameAtEnd(False)
    settings.setUseFrameTimeLimit(True)  # Karma in the viewport: do not wait for the last sample
    settings.setFrameTimeLimit(15)

    old_camera = view.cameraPath()
    old_lock = view.isCameraLockedToView()
    old_view = view.defaultCamera().stash()
    old_type = view.type()
    try:
        with hou.undos.disabler():
            try:
                if frame != old_frame:
                    hou.setFrame(frame)
                if camera:
                    # unlock first, or moving the view would move the user's camera
                    view.lockCameraToView(False)
                    view.setCamera(new_camera)
                used_camera = view.cameraPath()
                if camera or frame != old_frame:
                    _settle(viewer)
                viewer.flipbook(view, settings)
            finally:
                if camera:
                    if view.type() != old_type:
                        view.changeType(old_type)
                    if old_camera:
                        view.setCamera(old_camera if viewer.isViewingSceneGraph() else hou.node(old_camera))
                    else:
                        view.useDefaultCamera()
                        view.setDefaultCamera(old_view)
                    view.lockCameraToView(old_lock)
                if hou.frame() != old_frame:
                    hou.setFrame(old_frame)
        if not os.path.isfile(picture):
            return 500, 'Houdini did not write a picture'
        if not _save_on_background(picture, output, view.settings().colorScheme()):
            return 500, f'Could not write {output}'
    finally:
        shutil.rmtree(folder, ignore_errors=True)

    lines = [output,
             f'viewport:  {viewer.pwd().path()} ({viewer.name()}, {view.name()})',
             f'camera:    {used_camera or "(free view)"}',
             f'frame:     {frame:g}']
    if len(viewers) > 1:
        lines.append(f'note:      {len(viewers)} viewports are visible, this is the first')
    return 200, '\n'.join(lines)


# hython has no viewport, so there look renders with Karma; objects are imported
# to a temporary stage. The OpenGL ROP is no option: without a window it can
# show an error box and end the process. Without a camera look uses a temporary
# one that shows everything.

LOOK_SIZE = 1280  # width of a rendered picture


def _look_render(frame, camera, output):
    old_frame = hou.frame()
    folder = tempfile.mkdtemp(prefix='hctl_')
    picture = os.path.join(folder, 'look.png')
    temporary = []
    try:
        with hou.undos.disabler():
            try:
                if frame != old_frame:
                    hou.setFrame(frame)
                where, problem = _render_stage(camera, picture, temporary)
            finally:
                for node in reversed(temporary):
                    node.destroy()
                if hou.frame() != old_frame:
                    hou.setFrame(old_frame)
        if problem:
            return problem
        if not os.path.isfile(picture):
            return 500, 'Houdini did not render a picture'
        if not _save_on_background(picture, output):
            return 500, f'Could not write {output}'
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    return 200, '\n'.join([output, f'rendered:  {where}',
                           f'camera:    {camera or "(temporary, shows everything)"}',
                           f'frame:     {frame:g}'])


def _render_stage(camera, picture, temporary):
    """Returns (what was rendered, error reply or None)."""
    network = hou.node('/stage')
    cam_node = hou.node(camera) if camera else None
    node = None
    if isinstance(cam_node, hou.ObjNode) or not camera:
        node = network.createNode('sceneimport', 'hctl_look')
        temporary.append(node)
        node.parm('objects').set('*')
        where = '/obj'
        if cam_node:
            camera = cam_node.path()[len('/obj'):]  # objects land at the top of the stage
    if node is None or not (camera or _stage_box(node.stage())):
        node = network.displayNode()
        if node in temporary:
            node = None
        where = node.path() if node else '/stage'
    stage = node.stage() if node else None

    if camera:
        prim = stage.GetPrimAtPath(camera) if stage and camera.startswith('/') else None
        if not prim or prim.GetTypeName() != 'Camera':
            return where, (404, f'Camera not found in {where}: {camera}')
        width = prim.GetAttribute('horizontalAperture').Get(hou.frame())
        height = prim.GetAttribute('verticalAperture').Get(hou.frame())
        size = _size(width / height)
    else:
        box = _stage_box(stage) if stage else None
        if box is None:
            return where, (404, 'Nothing to show: no visible geometry in /obj or /stage')
        cam = network.createNode('camera', 'hctl_look_cam')
        temporary.append(cam)
        cam.setInput(0, node)
        cam.parm('primpath').set('/hctl_look')
        node, camera, size = cam, '/hctl_look', _size(16 / 9)
        lens = cam.stage().GetPrimAtPath(camera)
        half_height = lens.GetAttribute('horizontalAperture').Get() * 9 / 16 / 2
        _aim(cam, box, math.atan(half_height / lens.GetAttribute('focalLength').Get()))
    rop = network.createNode('usdrender_rop', 'hctl_look_rop')
    temporary.append(rop)
    rop.setInput(0, node)
    rop.parm('override_camera').set(camera)
    rop.parm('override_res').set('specific')
    rop.parmTuple('res_user').set(size)
    rop.parm('outputimage').set(picture)
    rop.parm('husk_dotimelimit').set(True)  # a quick preview, not a final render
    rop.parm('husk_timelimit').set(10)
    try:
        rop.render(frame_range=(hou.frame(), hou.frame()))
    except hou.Error as e:
        return where, (500, f'Render failed: {e.instanceMessage()}')
    return where, None


def _size(aspect):
    if aspect >= 1:
        return LOOK_SIZE, max(2, round(LOOK_SIZE / aspect))
    return max(2, round(LOOK_SIZE * aspect)), LOOK_SIZE


def _stage_box(stage):
    """Bounding box of the visible geometry (not lights), None if there is none."""
    from pxr import Usd, UsdGeom
    cache = UsdGeom.BBoxCache(Usd.TimeCode(hou.frame()), [UsdGeom.Tokens.default_, UsdGeom.Tokens.render])
    total = None
    for prim in stage.Traverse(Usd.TraverseInstanceProxies()):
        if not (prim.IsA(UsdGeom.Gprim) or prim.IsA(UsdGeom.PointInstancer)):
            continue
        bounds = cache.ComputeWorldBound(prim).ComputeAlignedRange()
        if bounds.IsEmpty():
            continue
        box = hou.BoundingBox(*bounds.GetMin(), *bounds.GetMax())
        if total is None:
            total = box
        else:
            total.enlargeToContain(box)
    return total


def _aim(cam, box, half_angle):
    """Place a camera so that it sees the whole box, from the front right and above."""
    radius = max(box.sizevec().length() / 2, 0.001)
    distance = radius / math.sin(half_angle) * 1.05
    center = box.center()
    position = center + hou.Vector3(0.5, 0.4, 1).normalized() * distance
    rotate = hou.hmath.buildRotateLookAt(position, center, hou.Vector3(0, 1, 0)).extractRotates()
    cam.parmTuple('t').set(position)
    cam.parmTuple('r').set(rotate)
    cam.parmTuple('clippingRange').set((distance / 100, distance * 10))


# --- background session ---

_background = False
_quit = False
_code_was_run = False


def run_background(port, hip=None):
    """Serve a hython session until `hctl -b stop`. Jobs run on the main thread."""
    global _background
    _background = True
    if hip:
        try:
            hou.hipFile.load(hip, suppress_save_prompt=True)
        except hou.LoadWarning as e:
            print(e.instanceMessage())
    if not start(port, headless=True):
        sys.exit(1)
    while not _quit:
        _run_next_job()
        time.sleep(0.02)
    time.sleep(0.5)  # let the last reply go out
    stop()


def quit_background(force):
    global _quit
    if not _background:
        return 400, 'This is not a background session, close Houdini itself'
    # look also marks the scene as changed, so only care when code was run
    if _code_was_run and hou.hipFile.hasUnsavedChanges() and not force:
        return 409, (f'{hou.hipFile.path()} may have unsaved changes. Save with '
                     'hctl -b exec "hou.hipFile.save()", or drop them with hctl -b stop -f')
    _quit = True
    return 200, 'Background Houdini stopped'


# --- server ---

_server = None
_has_ui = False


def start(port=9876, headless=False):
    """Start the server once per session. Call it from the main thread.

    Background hython sessions are skipped, so they cannot take the port from
    the open Houdini. Use headless=True or HOUDINI_RPC_HEADLESS=1 to allow it.
    Returns True if the server is running.
    """
    global _server, _has_ui
    if not (headless or hou.isUIAvailable() or os.environ.get('HOUDINI_RPC_HEADLESS') == '1'):
        return False
    if _server:
        print(f'RPC Service already running on port {_server.server_port}')
        return True
    try:
        server = ThreadingHTTPServer(('localhost', port), HoudiniHandler)
    except OSError as e:
        print(f'RPC Service not started, port {port} is not available: {e}')
        return False
    server.daemon_threads = True

    _has_ui = hou.isUIAvailable()
    if _has_ui:
        hou.ui.addEventLoopCallback(_run_next_job)
    elif not _background:
        threading.Thread(target=_run_jobs_forever, daemon=True).start()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _server = server
    print(f'Houdini RPC started on http://localhost:{port}')
    return True


def stop():
    global _server
    if not _server:
        print('RPC Service not running')
        return
    _server.shutdown()
    _server.server_close()
    _server = None
    if _has_ui:
        hou.ui.removeEventLoopCallback(_run_next_job)
    elif not _background:
        _jobs.put(None)
    print('Houdini RPC stopped')


if __name__ == '__main__':
    if len(sys.argv) > 1:  # hython houdini_rpc_service.py <port> [scene.hip]
        import houdini_rpc_service  # the same module that executed code imports
        houdini_rpc_service.run_background(int(sys.argv[1]), *sys.argv[2:3])
    else:
        start()
        print('RPC server running. Keep this Houdini session open.')
