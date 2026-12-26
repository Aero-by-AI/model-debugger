#!/usr/bin/env python3
"""model-debugger: breakpoints for a language model that is already running.

  import model_debugger
  d = model_debugger.Debugger()              # finds the engine by itself (Linux), or Debugger(control='control', url='http://127.0.0.1:8091')
  d.run('What is the capital of France?', [20])
  stop = d.wait()                            # {'layer': 20, 'position': ..., 'phase': 'prompt', ...}
  d.state()                                  # the numbers going through layer 20
  d.scale(0.5); d.step(); d.resume()

The engine does the stopping (Gufo with engine/gufo-debugger.patch, started with GUFO_TAP_DIR): it writes `event` and `stop.bin` in the control
directory and waits for `command`. Here: the question, the breakpoints, the reading of the state and the commands. engine/PROTOCOL.md has the files.

Every event of the engine and every request made from here goes to the log with its time. A mark in `proven` only comes from an event of the
engine or from a number read back, never from a click. While somebody is looking (`wait` or the page) the engine's time limit is renewed; if this
program goes down, the engine releases itself, and the next start picks up from there."""
import json
import os
import struct
import threading
import time
import urllib.error
import urllib.request

import numpy as np

HEADER = struct.calcsize('<8sIIQQQqIIIIiIIIIiIIfI')
PROC = '/proc'
HERE = os.path.dirname(os.path.abspath(__file__))
WAIT = 60                                    # seconds the engine waits for a command before it releases itself
LOOKING = 30                                 # the page asks at least every 20 s: silent for longer than this, nobody is looking


class Problem(Exception):
    """Something to tell the user, not a bug."""


def patient(do):
    """Windows refuses to open or replace a file for the instant another program has it open."""
    for i in range(100):
        try:
            return do()
        except PermissionError:
            if os.name != 'nt' or i == 99:
                raise
            time.sleep(.002)


def read(path):
    def do():
        with open(path, 'rb') as f:
            return f.read()
    return patient(do)


def write(path, data):
    with open(path + '.new', 'wb') as f:
        f.write(data if isinstance(data, bytes) else data.encode())
    patient(lambda: os.replace(path + '.new', path))


def fields(path):
    """A file of `key value` lines."""
    try:
        return dict(line.partition(' ')[::2] for line in read(path).decode('utf-8', 'replace').splitlines())
    except OSError:
        return {}


def engine_at(control):
    s = fields(os.path.join(control, 'status'))
    if s.get('enabled') == '1' and 'stops' in s:
        return {'control': control, 'layers': int(s['layers']), 'streams': int(s['streams']), 'dim': int(s['hc_dim'])}


def since(pid):
    """When a process started, as a time."""
    with open(f'{PROC}/{pid}/stat') as f:
        ticks = int(f.read().rsplit(')', 1)[1].split()[19])
    with open(PROC + '/stat') as f:
        return next(int(l.split()[1]) for l in f if l.startswith('btime')) + ticks / os.sysconf('SC_CLK_TCK')


def find_engines():
    """The running engines that can stop, found through their processes (Linux). Needs the same user as the engine, or root."""
    found = []
    for pid in filter(str.isdigit, os.listdir(PROC) if os.path.isdir(PROC) else []):
        try:
            env = dict(v.partition(b'=')[::2] for v in read(f'{PROC}/{pid}/environ').split(b'\0'))
            if not env.get(b'GUFO_TAP_DIR'):
                continue
            arg = read(f'{PROC}/{pid}/cmdline').decode('utf-8', 'replace').split('\0')
            e = engine_at(f'{PROC}/{pid}/root' + env[b'GUFO_TAP_DIR'].decode()) if 'serve' in arg else None
            if e:
                after = lambda k, d: arg[arg.index(k) + 1] if k in arg[:-1] else d
                found.append({**e, 'pid': int(pid), 'since': since(pid), 'url': 'http://127.0.0.1:' + after('--port', '8091'), 'mtp': after('--speculative', '') == 'mtp',
                              'cut': any(k.startswith(b'GUFO_') and k.endswith(b'_REDUCED') and v == b'1' for k, v in env.items())})
        except (OSError, ValueError):
            continue
    return found


class Debugger:
    def __init__(self, control=None, url=None, folder=None, max_tokens=200):
        self.control, self.url, self.max_tokens = control, url and url.rstrip('/'), max_tokens
        self.folder = folder or os.path.join(HERE, 'session')
        self.lock = threading.RLock()
        self.running, self.finished, self.doing, self.error = False, False, '', ''
        self.question, self.text, self.breakpoints, self.changes = '', '', [], []
        self.base, self.base_ready = '', False                 # the same question answered without stopping
        self.proven, self.log, self.log_n, self.recovered = {}, [], 0, False
        self.who, self.last = None, None                       # the engine the log is about, and its last event there
        self.event = self.view = self.original = self.stop_key = self.copied = self.rows = None
        self.pausing = self.closing = self.alone = False
        self.first = self.offset = self.start = self.seq = self.seen = 0
        self.walk = {}
        self._engine, self._looked = None, 0

    # ---------------------------------------------------------------- the engine

    def engine(self):
        """The engine in use: {control, url, layers, streams, dim, cut, mtp, pid, since}, or None."""
        e = self._engine
        if e and time.time() - self._looked < 3 and os.path.exists(os.path.join(e['control'], 'status')):
            return e
        found = find_engines()
        if self.control:
            here = engine_at(self.control)
            same = next((x for x in found if os.path.samefile(x['control'], self.control)), {}) if here else {}
            e = here and {'pid': None, 'since': None, 'cut': False, 'mtp': False, 'url': 'http://127.0.0.1:8091', **same, **here}
        else:
            e = next((x for x in found if self.url in (None, x['url'])), None)
        if e and self.url:
            e['url'] = self.url
        self._engine, self._looked = e, time.time()
        return e

    def _need(self):
        e = self.engine()
        if not e:
            raise Problem('No running engine that can stop was found. It needs the patch in engine/ and GUFO_TAP_DIR.')
        return e

    def _path(self, name):
        return os.path.join(self._engine['control'], name)

    def _arm(self, layers):
        self.seq = max(int(fields(self._path('status')).get('seq') or 0), self.seq) + 1
        write(self._path('control'), f'seq {self.seq}\nop off\n' + (f'stop {",".join(map(str, layers))}\nwait {WAIT}\n' if layers else ''))

    def _layers(self, layers):
        try:
            v = sorted({int(x) for x in (layers.replace(' ', '').split(',') if isinstance(layers, str) else layers or []) if x != ''})
        except (TypeError, ValueError):
            raise Problem('Layers are numbers, separated by commas: 3,20.')
        n = self._need()['layers']
        if any(not 0 <= x < n for x in v):
            raise Problem(f'This model has layers 0 to {n - 1}.')
        return v

    # ---------------------------------------------------------------- the log and what it proves

    def _note(self, who, kind, t=None, **more):
        """One line of the log. who: 'engine' (an event, with the engine's clock) or 'debugger' (what was asked from here)."""
        e = {'who': who, 'kind': kind, 't': t or time.time(), **more}
        with self.lock:
            self.log.append(e)
            del self.log[:-400]
            self.log_n += 1
            os.makedirs(self.folder, exist_ok=True)
            with open(os.path.join(self.folder, 'log.jsonl'), 'a', encoding='utf-8') as f:
                f.write(json.dumps(e, ensure_ascii=False) + '\n')
        return e

    def _save(self, running=None):
        """What is needed to come back in the middle of a stop."""
        with self.lock:
            os.makedirs(self.folder, exist_ok=True)
            write(os.path.join(self.folder, 'state.json'), json.dumps({
                'running': self.running if running is None else running, 'question': self.question, 'breakpoints': self.breakpoints, 'changes': self.changes, 'base': self.base,
                'base_ready': self.base_ready, 'proven': self.proven, 'who': self.who, 'last': self.last, 'first': self.first, 'start': self.start, 'stop_key': self.stop_key}))

    def _prove(self, name, t):
        with self.lock:
            if name not in self.proven:
                self.proven[name] = t
                self.log_n += 1
                self._save()

    def _same_engine(self, who, last):
        """The engine keeps every event since it started: if the last one seen is not there, it is another run."""
        e = self._engine
        if who is None or [e['pid'], e['since'], e['control']] != who:
            return False
        if not last:
            return True
        try:
            return any([x.get('id'), x.get('time_ms')] == last for x in self._parse(read(self._path('events.log'))))
        except OSError:
            return False

    def _attach(self, e):
        """Another engine starts the log and the proofs from zero; the same one as before keeps both."""
        if not self._same_engine(self.who, self.last):
            self.who, self.last, self.log, self.proven = [e['pid'], e['since'], e['control']], None, [], {}
            self._prove('attached', self._note('debugger', 'attached', pid=e['pid'], since=e['since'], url=e['url'])['t'])

    @staticmethod
    def _parse(data):
        return [dict(c.partition(' ')[::2] for c in line.split('\t')) for line in data.decode('utf-8', 'replace').splitlines()]

    def _happened(self, e, new=True):
        """One event of the engine: it goes to the log and marks what it proves."""
        w, at, layer, t = self.walk, int(e['pass']), int(e['layer']), int(e['time_ms']) / 1000
        self.last = [e['id'], e['time_ms']]
        if new:
            self._note('engine', e['kind'], t, id=int(e['id']), reason=e['reason'], layer=layer, position=int(e['position']), phase=e['phase'], error=e.get('error', ''), **{'pass': at})
        if e['kind'] == 'stop':
            if e['reason'] != 'refused':
                self._prove('stopped', t)
            a, went = w.get('step'), w.get('went')
            if went and at > went[0]:
                self._prove('resumed', t)                                 # the released pass ended and a later one stopped
            if e['reason'] == 'step' and a and ((at, layer) == (a[0], a[1] + 1) or (layer == 0 and a[1] == self._engine['layers'] - 1 and at > a[0])):
                self._prove('stepped', t)
            w.update(stopped=True, held=at)
        elif e['kind'] == 'run':
            w['step'] = (at, layer) if e['reason'] == 'step' else None
            w['went'] = (at, len(self.text)) if e['reason'] == 'continue' and w.get('held') == at else None    # the released pass is the one that was held
        elif e['kind'] == 'timeout':
            self._prove('released', t)

    def _events(self, known=0):
        """The new events of the engine, in order. known: the last number already in the log."""
        def do():
            with open(self._path('events.log'), 'rb') as f:
                f.seek(self.offset)
                return f.read()
        try:
            data = patient(do)
        except OSError:
            return
        data = data[:data.rfind(b'\n') + 1]
        self.offset += len(data)
        for e in self._parse(data):
            self._happened(e, int(e['id']) > known)

    # ---------------------------------------------------------------- following a question

    def _look(self):
        """The current event; at a new stop, reads the state. The state as it was when the stop began is kept for undo."""
        with self.lock:
            m = self._engine
            if not m or not self.running:
                return self.event
            e = fields(self._path('event'))
            if not e.get('time_ms') or int(e['id']) <= self.first or (self.event and self.event['id'] == int(e['id'])):
                return self.event
            ev = {'id': int(e['id']), 'kind': e['kind'], 'reason': e['reason'], 'error': e.get('error', ''), 'layer': int(e['layer']), 'position': int(e['position']), 'phase': e['phase']}
            if ev['kind'] == 'stop':
                rows = np.frombuffer(read(self._path('stop.bin')), '<f4', m['layers'] * m['dim'], HEADER).reshape(m['layers'], m['dim'])[:ev['layer'] + 1].copy()
                now, key = rows[-1], [e['pass'], ev['layer']]
                if self.stop_key != key:
                    self.stop_key, self.original = key, now.copy()
                elif e['reason'] == 'edited' and self.rows is not None and (now != self.rows[-1]).any():
                    self._prove('changed', time.time())                   # what counts is what is read back, not what was asked
                self.rows, wide = rows, rows.astype(np.float64)
                size, one = np.linalg.norm(wide, axis=1), m['dim'] // m['streams']
                self.view = {'moved': [None] + [round(float(np.linalg.norm(wide[i] - wide[i - 1]) / max(size[i - 1], 1e-9)), 4) for i in range(1, len(wide))],
                             'altered': bool((now != self.original).any()),
                             'streams': [round(float(np.linalg.norm(wide[-1][i * one:(i + 1) * one])), 3) for i in range(m['streams'])],
                             'largest': [[int(i), int(i // one), int(i % one), round(float(now[i]), 4)] for i in np.argsort(-np.abs(now))[:12]]}
                if self.pausing:
                    self.pausing = False
                    self._arm(self.breakpoints)
            self.event = ev
            return ev

    def _listen(self, over):
        """While the question runs: reads the engine's events and, with somebody looking, renews its time limit."""
        t = 0
        while True:
            last = over.is_set()
            try:
                self._look()
                with self.lock:
                    self._events()
                    went = self.walk.get('went')
                    if went and len(self.text) > went[1]:
                        self._prove('resumed', time.time())
                if time.time() - t > 5 and time.time() - self.seen < LOOKING:
                    t = time.time()
                    with open(self._path('alive'), 'a'):
                        os.utime(self._path('alive'))
            except (OSError, ValueError, KeyError):
                pass                                                      # the engine leaving: the next turn reads again
            if last:
                return
            over.wait(.02)

    def _ask(self, target):
        """One whole answer of the model, added to self.text or self.base as it comes."""
        m = self._engine
        try:
            with urllib.request.urlopen(m['url'] + '/v1/models', timeout=20) as r:
                name = json.load(r)['data'][0]['id']
            body = {'model': name, 'stream': True, 'max_tokens': self.max_tokens, 'temperature': 0, 'seed': 1, 'cache_prompt': False,
                    **({'prompt': self.question} if m['cut'] else {'messages': [{'role': 'user', 'content': self.question}], 'chat_template_kwargs': {'enable_thinking': False}})}
            q = urllib.request.Request(m['url'] + ('/v1/completions' if m['cut'] else '/v1/chat/completions'), json.dumps(body).encode(), {'Content-Type': 'application/json'})
            with urllib.request.urlopen(q, timeout=4 * 3600) as r:        # held with somebody looking, the engine is silent for as long as they want
                for line in r:
                    if self.closing and not (self.event and self.event['kind'] == 'stop'):
                        break
                    if not line.startswith(b'data: ') or line.strip() == b'data: [DONE]':
                        continue
                    c = json.loads(line[6:])
                    if 'error' in c:
                        raise Problem(str(c['error'])[:200])
                    for x in c.get('choices') or []:
                        piece = (x.get('text') if m['cut'] else (x.get('delta') or {}).get('content')) or ''
                        setattr(self, target, getattr(self, target) + piece)
        except urllib.error.HTTPError as e:
            raise Problem(f'The engine refused the question: {e.read()[:200].decode("utf-8", "replace")}')
        except OSError as e:
            raise Problem(f'The engine at {m["url"]} did not answer: {getattr(e, "reason", e)}')
        error = fields(self._path('status')).get('error')
        if error:
            raise Problem(error)

    def _without_stopping(self):
        """The same question with no stop at all: the answer with stops is compared with it."""
        self.alone = True
        try:
            self._arm([])
            self.doing = 'answering without stopping'
            self._note('debugger', 'without stopping')
            self._ask('base')
            self.base_ready = not self.closing
        finally:
            self.alone = False

    def _answer(self):
        log = self._path('events.log')
        self.first = int(fields(self._path('event')).get('id') or 0)
        self.offset = self.start = os.path.getsize(log) if os.path.exists(log) else 0
        self.walk, over = {}, threading.Event()
        ear = threading.Thread(target=self._listen, args=(over,), daemon=True)
        ear.start()
        try:
            if self.breakpoints:
                self._without_stopping()
            if not self.closing:
                self._save()
                self._arm(self.breakpoints)
                self.doing = 'running'
                self._note('debugger', 'question', breakpoints=self.breakpoints)
                self._ask('text')
            if not self.closing and self.event and not self.base_ready:   # stopped by Pause: the comparison comes later
                self._without_stopping()
        finally:
            over.set()
            ear.join(5)
        if self.walk.get('went') and self.text and not self.closing:
            self._prove('resumed', time.time())                           # it was let go and the answer got to its end
        if self.walk.get('stopped') and self.base_ready and not self.changes and self.text and self.text == self.base:
            self._prove('same', time.time())                              # without this, a difference after an edit means nothing

    def _begin(self, work, prepare):
        with self.lock:
            if self.running:
                raise Problem('A question is already running.')
            self.running, self.finished, self.error, self.doing = True, False, '', ''
            self.event = self.view = self.original = self.stop_key = self.rows = None
            self.pausing = self.closing = False
            self.seen = time.time()
            try:
                prepare()
            except BaseException:
                self.running = False
                raise

        def run():
            try:
                work()
            except Exception as e:
                self.error = str(e) if isinstance(e, Problem) else f'{type(e).__name__}: {e}'
            finally:
                try:
                    self._arm([])
                    self._save(running=False)
                except OSError as e:
                    self.error = self.error or str(e)
                self.doing, self.finished, self.running = '', True, False
        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()

    def recover(self):
        """This program is back. Same engine: recovers the log and the proofs; if it went down in the middle of a stop, follows on from there."""
        try:
            g = json.loads(read(os.path.join(self.folder, 'state.json')))
            if not self.engine() or not self._same_engine(g['who'], g['last']):
                return False
            log = []
            for line in read(os.path.join(self.folder, 'log.jsonl')).decode('utf-8', 'replace').splitlines():
                e = json.loads(line)
                log = [e] if e['kind'] == 'attached' else log + [e]
        except (OSError, ValueError, KeyError):
            return False
        known = max((e['id'] for e in log if e['who'] == 'engine'), default=0)
        with self.lock:
            self.who, self.last, self.log, self.proven = g['who'], g['last'], log[-400:], g['proven']
            self.log_n += 1
        if not g['running']:
            return False

        def prepare():
            self.question, self.breakpoints, self.changes, self.base, self.base_ready = (g[k] for k in ('question', 'breakpoints', 'changes', 'base', 'base_ready'))
            self.text, self.recovered, self.first, self.offset, self.start, self.walk = '', True, g['first'], g['start'], g['start'], {}
            if g['stop_key'] and g['changes']:
                try:
                    self.original, self.stop_key = np.load(os.path.join(self.folder, 'original.npy')), g['stop_key']
                except (OSError, ValueError):
                    pass
            self._note('debugger', 'back')

        def follow():
            with self.lock:
                self._events(known)
            self.doing, over = 'following the engine', threading.Event()
            ear = threading.Thread(target=self._listen, args=(over,), daemon=True)
            ear.start()
            t = time.time()
            while time.time() - t < 2:                                    # released 2 s ago and no new stop: the engine cancelled the request that went down with us
                if self.event and self.event['kind'] == 'stop':
                    t = time.time()
                time.sleep(.05)
            over.set()
            ear.join(5)
        self._begin(follow, prepare)
        return True

    # ---------------------------------------------------------------- what the user does

    def run(self, question, breakpoints=()):
        """Asks the question, first without stopping and then with the breakpoints. Returns at once; `wait` tells what happens."""
        question = str(question or '').strip()
        if not question:
            raise Problem('Write the question.')
        if len(question) > 1500:
            raise Problem('Question too long: up to 1,500 characters.')
        m, layers = self._need(), self._layers(breakpoints)
        if m['mtp']:
            raise Problem('Stopping does not work with MTP drafting on.')

        def prepare():
            self._attach(m)
            self.question, self.text, self.breakpoints, self.changes, self.base, self.base_ready, self.recovered = question, '', layers, [], '', False, False
        self._begin(self._answer, prepare)

    def wait(self, seconds=None, after=None):
        """Waits for the next stop and returns it, or None when the answer is over. after: ignore stops up to this id."""
        end = None if seconds is None else time.time() + seconds
        while self.running:
            self.seen = time.time()
            e = self._look()
            if e and e['kind'] == 'stop' and e['id'] > (after or 0):
                return e
            if end and time.time() > end:
                raise TimeoutError('no stop yet')
            time.sleep(.01)
        if self.error:
            raise Problem(self.error)

    def state(self, layer=None):
        """The state after a layer (default: the one it stopped at), as an array of streams x numbers. Only layers already run."""
        with self.lock:
            e = self._stopped()
            layer = e['layer'] if layer is None else layer
            if not 0 <= layer < len(self.rows):
                raise Problem('That layer has not run yet.')
            return self.rows[layer].reshape(self._engine['streams'], -1).copy()

    def set_breakpoints(self, layers):
        """From the next word on."""
        self.breakpoints = self._layers(layers)
        if self.running and not self.pausing and not self.alone:
            self._arm(self.breakpoints)

    def pause(self):
        if self.alone:
            raise Problem('Wait for the answer without stopping to finish.')
        with self.lock:
            e = self._look()
            if self.running and not (e and e['kind'] == 'stop'):
                self._note('debugger', 'pause')
                self.pausing = True
                self._arm([0])

    def end(self):
        """No more stops, and the answer is dropped."""
        with self.lock:
            e = self._look()
            if self.running:
                self.closing = True
                self._arm([])
                if e and e['kind'] == 'stop':
                    self._send(e, do='detach')
                    self._leave(e)

    def _stopped(self, stop=None):
        e = self._look()
        if not self.running or not e or e['kind'] != 'stop':
            raise Problem('The model is not stopped now.')
        if stop is not None and stop != e['id']:
            raise Problem('The stop has changed; look again.')
        return e

    def _send(self, e, **command):
        self._note('debugger', 'command', do=command['do'], op=command.get('op'), alpha=command.get('alpha'), stop=e['id'], layer=e['layer'], position=e['position'])
        if command['do'] == 'edit':
            np.save(os.path.join(self.folder, 'original.npy'), self.original)     # if this program goes down after the edit, undo still works
        write(self._path('command'), f'id {e["id"]}\n' + ''.join(f'{k} {v}\n' for k, v in command.items()))

    def _go(self, do, stop):
        with self.lock:
            e = self._stopped(stop)
            self._send(e, do=do)
        self._leave(e)

    def _leave(self, e):
        """Until the engine confirms: the next `wait` must not see this same stop again."""
        end = time.time() + 10
        while self.running and time.time() < end and self._look()['id'] == e['id']:
            time.sleep(.002)

    def resume(self, stop=None):
        self._go('continue', stop)

    def step(self, stop=None):
        self._go('step', stop)

    def _edit(self, stop, change, make):
        with self.lock:
            e = self._stopped(stop)
            command = make(self.rows[-1])
            if 'op' not in command:
                write(self._path('inject.bin'), command.pop('state').astype('<f4').tobytes())
                command['op'] = 'replace'
            self._send(e, do='edit', **command)
            self.changes.append({'layer': e['layer'], 'position': e['position'], **change})
            self._save()
        end = time.time() + 10                                            # the engine answers with a new event: only then does the edit count
        while time.time() < end:
            now = self._look()
            if now['id'] != e['id']:
                if now['error']:
                    self.changes.pop()
                    raise Problem('The engine refused: ' + now['error'])
                return
            time.sleep(.005)
        raise Problem('The engine did not answer the change.')

    def scale(self, factor, stream=None, stop=None):
        """Multiplies the whole state, or only one of its streams."""
        try:
            factor, stream = float(factor), None if stream in (None, '') else int(stream)
            assert np.isfinite(factor)
        except (TypeError, ValueError, AssertionError):
            raise Problem('Write the multiplier, for example 0.5.')
        if stream is not None and not 0 <= stream < self._need()['streams']:
            raise Problem('That stream does not exist.')
        self._edit(stop, {'what': 'scale', 'factor': factor, 'stream': stream},
                   lambda now: {'op': 'scale', 'alpha': repr(factor), **({} if stream is None else {'streams': 1 << stream})})

    def set_state(self, state, stop=None, what='state', **more):
        """Puts a whole state in place of the current one."""
        try:
            state = np.asarray(state, '<f4').reshape(-1)
        except (TypeError, ValueError):
            raise Problem('The state is an array of numbers.')
        if len(state) != self._need()['dim'] or not np.isfinite(state).all():
            raise Problem(f'The state must have {self._need()["dim"]} finite numbers.')
        self._edit(stop, {'what': what, **more}, lambda now: {'state': state})

    def set_value(self, index, value, stop=None):
        """Changes one number of the state."""
        try:
            index, value = int(index), float(value)
            with np.errstate(over='ignore'):
                assert 0 <= index < self._need()['dim'] and np.isfinite(np.float32(value))
        except (TypeError, ValueError, AssertionError):
            raise Problem('Write a number that fits.')
        with self.lock:
            self._stopped(stop)
            new = self.rows[-1].copy()
            new[index] = value
            self.set_state(new, stop, 'value', index=index, value=value)

    def copy(self, stop=None):
        with self.lock:
            self._stopped(stop)
            self.copied = self.rows[-1].copy()

    def paste(self, stop=None):
        if self.copied is None:
            raise Problem('Nothing copied yet.')
        self.set_state(self.copied, stop, 'paste')

    def undo(self, stop=None):
        with self.lock:
            self._stopped(stop)
            self.set_state(self.original, stop, 'undo')

    # ---------------------------------------------------------------- for the page

    def snapshot(self):
        e, m = self._look(), self.engine()
        stopped = bool(self.running and e and e['kind'] == 'stop')
        return {**{k: getattr(self, k) for k in ('running', 'finished', 'doing', 'error', 'question', 'text', 'breakpoints', 'changes', 'base', 'base_ready', 'proven', 'log', 'log_n',
                                                 'recovered', 'event', 'pausing', 'alone', 'closing')},
                'engine': m and {k: m[k] for k in ('url', 'layers', 'streams', 'cut', 'mtp')}, 'stopped': stopped, 'copied': self.copied is not None, 'view': self.view if stopped else None}

    def news(self, mark='', log_n=None):
        """Waits until something changes, or 20 s: the page learns of a stop at once."""
        start = self.seen = time.time()
        while True:
            e = self._look()
            now = '/'.join(map(str, (e['id'] if e else 0, len(self.text), len(self.base), self.running, self.doing, self.error, self.pausing, self.breakpoints, self.log_n)))
            if now != mark or time.time() - start > 20:
                s = {**self.snapshot(), 'mark': now}
                if s['log_n'] == log_n:
                    del s['log']                                          # the page already has these lines
                return s
            time.sleep(.02)
