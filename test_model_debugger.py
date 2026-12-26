"""python test_model_debugger.py : the debugger and its server against engine/fake_engine.py. No GPU, no model."""
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import patch

import numpy as np

import model_debugger as md
import server

HERE = os.path.dirname(os.path.abspath(__file__))
QUESTION = 'Once upon a time a king'


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(t.cleanup)
        self.dir, self.port = t.name, free_port()
        self.control, self.url = os.path.join(self.dir, 'control'), f'http://127.0.0.1:{self.port}'
        self.start_engine()
        self.d = self.debugger()

    def start_engine(self):
        p = subprocess.Popen([sys.executable, os.path.join(HERE, 'engine', 'fake_engine.py'), 'serve', '--port', str(self.port), '--control', self.control, '--dim', '256'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.engine = p
        for _ in range(500):
            try:
                return urllib.request.urlopen(self.url + '/v1/models', timeout=2).read()
            except OSError:
                time.sleep(.02)
        self.fail('the fake engine did not start')

    def debugger(self):
        return md.Debugger(self.control, self.url, os.path.join(self.dir, 'session'), max_tokens=12)

    def finish(self, d=None, e=None):
        """Runs to the end, continuing at every stop."""
        d = d or self.d
        while True:
            e = d.wait(20)
            if not e:
                return
            d.resume()


class Stopping(Base):
    def test_stops_and_nothing_changes(self):
        self.d.run(QUESTION, '2')
        e = self.d.wait(20)
        self.assertEqual((e['layer'], e['phase'], e['reason']), (2, 'prompt', 'breakpoint'))
        self.assertEqual(self.d.state().shape, (4, 64))
        self.assertTrue(self.d.state(0).any())
        with self.assertRaisesRegex(md.Problem, 'has not run'):
            self.d.state(3)                                   # the pass is unfinished
        self.finish()
        self.assertTrue(self.d.text)
        self.assertEqual(self.d.text, self.d.base)
        self.assertLessEqual({'attached', 'stopped', 'resumed', 'same'}, set(self.d.proven))
        self.assertNotIn('changed', self.d.proven)

    def test_steps_into_the_next_word(self):
        self.d.run(QUESTION, [2])
        e, seen = self.d.wait(20), []
        for _ in range(4):
            seen.append((e['position'], e['layer']))
            self.d.step()
            e = self.d.wait(20)
        p = seen[0][0]
        self.assertEqual(seen, [(p, 2), (p, 3), (p + 1, 0), (p + 1, 1)])
        self.assertIn('stepped', self.d.proven)
        self.d.set_breakpoints([])
        self.finish()
        self.assertEqual(self.d.text, self.d.base)

    def test_pause_then_end(self):
        self.d.max_tokens = 2000
        self.d.run(QUESTION)
        while not self.d.text:
            time.sleep(.01)
        self.d.pause()
        self.assertEqual(self.d.wait(20)['layer'], 0)
        self.assertFalse(self.d.pausing)
        self.d.end()
        self.assertIsNone(self.d.wait(20))
        self.assertEqual(self.d.changes, [])

    def test_the_engine_releases_itself(self):
        with patch.object(md, 'WAIT', 1), patch.object(md, 'LOOKING', 0):
            self.d.run(QUESTION, [1])
            self.d.wait(20)
            while 'released' not in self.d.proven:
                time.sleep(.02)
            self.d._thread.join(20)
        self.assertEqual(self.d.text, self.d.base)

    def test_wrong_requests(self):
        for question, layers, message in (('', [1], 'Write the question'), ('a' * 1501, [1], 'too long'), ('hi', [4], 'layers 0 to 3'), ('hi', [-1], 'layers 0 to 3'), ('hi', 'x', 'numbers')):
            with self.assertRaisesRegex(md.Problem, message):
                self.d.run(question, layers)
        self.assertFalse(self.d.running)
        for do in (self.d.step, self.d.resume, self.d.undo, self.d.copy, self.d.state, lambda: self.d.scale(2)):
            with self.assertRaisesRegex(md.Problem, 'not stopped'):
                do()

    def test_no_engine(self):
        d = md.Debugger(os.path.join(self.dir, 'nothing'), folder=self.dir)
        self.assertIsNone(d.engine())
        with self.assertRaisesRegex(md.Problem, 'No running engine'):
            d.run(QUESTION, [1])
        self.engine.kill()
        self.engine.wait()
        self.d.run(QUESTION, [1])                             # its files are still there, but nobody answers
        with self.assertRaisesRegex(md.Problem, 'did not answer'):
            self.d.wait(20)


class Changing(Base):
    def test_edits(self):
        self.d.run(QUESTION, [1])
        e, start = self.d.wait(20), self.d.state()
        self.d.scale(.5)
        np.testing.assert_array_equal(self.d.state(), start * np.float32(.5))
        with self.assertRaisesRegex(md.Problem, 'stop has changed'):
            self.d.scale(2, stop=e['id'])                     # an old screen cannot act on a new stop
        self.d.scale(0, stream=2)
        self.assertFalse(self.d.state()[2].any())
        self.d.set_value(70, 3.25)
        self.assertEqual(self.d.state()[1, 6], 3.25)
        self.d.copy()
        self.d.undo()
        np.testing.assert_array_equal(self.d.state(), start)
        self.assertFalse(self.d.view['altered'])
        self.d.paste()
        self.assertEqual(self.d.state()[1, 6], 3.25)
        self.assertEqual([c['what'] for c in self.d.changes], ['scale', 'scale', 'value', 'undo', 'paste'])
        self.finish()
        self.assertNotEqual(self.d.text, self.d.base)
        self.assertIn('changed', self.d.proven)
        self.assertNotIn('same', self.d.proven)

    def test_refused(self):
        self.d.run(QUESTION, [1])
        self.d.wait(20)
        start = self.d.state()
        with self.assertRaisesRegex(md.Problem, 'Nothing copied'):
            self.d.paste()
        for do in (lambda: self.d.scale('x'), lambda: self.d.scale('inf'), lambda: self.d.scale(1, stream=4), lambda: self.d.set_value(256, 1), lambda: self.d.set_value(0, 1e40),
                   lambda: self.d.set_state([1, 2]), lambda: self.d.set_state('abc')):
            with self.assertRaises(md.Problem):
                do()
        with self.assertRaisesRegex(md.Problem, 'engine refused.*not finite'):
            self.d.scale(3e38), self.d.scale(3e38)
        self.assertLessEqual(len(self.d.changes), 1)
        self.d.undo()
        np.testing.assert_array_equal(self.d.state(), start)
        self.d.end()


class ComingBack(Base):
    def test_follows_on_after_going_down(self):
        code = ('import sys, model_debugger as md\nd = md.Debugger(*sys.argv[1:4], max_tokens=12)\nd.run(sys.argv[4], [1])\nd.wait(20)\nd.scale(.5)\nprint("held", flush=True)\nsys.stdin.read()')
        p = subprocess.Popen([sys.executable, '-c', code, self.control, self.url, self.d.folder, QUESTION], cwd=HERE, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.assertEqual(p.stdout.readline().strip(), b'held')
        p.kill()
        p.communicate()
        self.assertTrue(self.d.recover())
        self.d.wait(20)
        self.assertTrue(self.d.recovered)
        self.assertEqual((self.d.question, len(self.d.changes)), (QUESTION, 1))
        half = self.d.state()
        self.d.undo()                                         # the state from before the edit survived
        np.testing.assert_array_equal(self.d.state() * np.float32(.5), half)
        self.assertEqual([x['id'] for x in self.d.log if x['who'] == 'engine'], sorted({x['id'] for x in self.d.log if x['who'] == 'engine'}))
        self.d.end()
        self.assertIsNone(self.d.wait(20))
        self.d.run(QUESTION, [1])                             # and the engine takes new questions
        self.finish()
        self.assertEqual(self.d.text, self.d.base)

    def test_another_engine_starts_from_zero(self):
        self.d.run(QUESTION, [1])
        self.finish()
        self.engine.kill()
        self.engine.wait()
        self.start_engine()
        d = self.debugger()
        self.assertFalse(d.recover())
        self.assertEqual((d.log, d.proven), ([], {}))
        self.d.run(QUESTION, [])
        self.finish()
        self.assertEqual(set(self.d.proven), {'attached'})


class Finding(unittest.TestCase):
    """The search through the processes, on a made-up /proc: one engine that can stop, one that cannot, and another program."""

    def test_find(self):
        with tempfile.TemporaryDirectory() as t:
            def put(name, data):
                os.makedirs(os.path.dirname(os.path.join(t, name)), exist_ok=True)
                with open(os.path.join(t, name), 'wb') as f:
                    f.write(data)
            put('stat', b'cpu 1 2\nbtime 1000\n')
            for pid, env, arg in ((7, b'A=1\0GUFO_TAP_DIR=/c\0GUFO_QWEN4EXP_REDUCED=1\0', b'gufo\0serve\0--port\x008193\0--speculative\0mtp\0'), (8, b'A=1\0', b'gufo\0serve\0'), (9, b'GUFO_TAP_DIR=/c\0', b'bash\0')):
                put(f'{pid}/environ', env)
                put(f'{pid}/cmdline', arg)
                put(f'{pid}/stat', f'{pid} (a (b) c) S '.encode() + b' '.join(b'%d' % i for i in range(4, 23)) + b'\n')
                put(f'{pid}/root/c/status', b'enabled 1\nlayers 4\nstreams 4\nhc_dim 256\nstops 0\n')
            with patch.object(md, 'PROC', t), patch.object(os, 'sysconf', lambda k: 2, create=True):
                e, = md.find_engines()
                self.assertEqual((e['pid'], e['url'], e['since'], e['cut'], e['mtp'], e['layers']), (7, 'http://127.0.0.1:8193', 1011, True, True, 4))
                self.assertEqual(md.Debugger().engine()['pid'], 7)
                self.assertEqual(md.Debugger(os.path.join(t, '7', 'root', 'c')).engine()['url'], 'http://127.0.0.1:8193')
                self.assertIsNone(md.Debugger(url='http://127.0.0.1:1').engine())
                with self.assertRaisesRegex(md.Problem, 'MTP'):
                    md.Debugger().run('hi', [1])


class Server(Base):
    def setUp(self):
        super().setUp()
        s = ThreadingHTTPServer(('127.0.0.1', 0), server.Request)
        s.daemon_threads = True
        self.page = s.server_port
        threading.Thread(target=s.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (s.shutdown(), s.server_close()))
        p = patch.object(server, 'D', self.d)
        p.start()
        self.addCleanup(p.stop)

    def ask(self, route, body=None, method='POST', **headers):
        c = http.client.HTTPConnection('127.0.0.1', self.page, timeout=30)
        c.request(method, route, json.dumps(body or {}) if method == 'POST' else None, {'Content-Type': 'application/json', **headers})
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, json.loads(data) if r.headers['Content-Type'].startswith('application/json') else data

    def test_whole_question(self):
        self.assertIn(b'<title>model-debugger</title>', self.ask('/', method='GET')[1])
        self.assertEqual(self.ask('/api/run', {'question': QUESTION, 'breakpoints': [1]})[0], 200)
        s = {'mark': '', 'log_n': -1}
        until = lambda ok: next(x for x in iter(lambda: s.update(self.ask('/api/news', {'mark': s['mark'], 'log_n': s['log_n']})[1]) or dict(s), None) if ok(x))
        x = until(lambda x: x['stopped'])
        self.assertEqual((x['event']['layer'], len(x['view']['moved']), len(x['view']['largest'])), (1, 2, 12))
        stop = x['event']['id']
        self.assertEqual(self.ask('/api/command', {'do': 'scale', 'factor': '0.5', 'stream': '', 'stop': stop}), (200, {'ok': True}))
        self.assertEqual(self.ask('/api/command', {'do': 'undo', 'stop': stop})[0], 400)
        for bad in ({'do': 'xyz', 'stop': 1}, {'do': 'step'}, {}):
            self.assertEqual(self.ask('/api/command', bad)[0], 400)
        self.assertEqual(self.ask('/api/end')[0], 200)
        x = until(lambda x: not x['running'])
        self.assertTrue(x['finished'] and x['closing'])               # the page must not call a dropped answer a changed one

    def test_only_this_computer(self):
        self.assertEqual(self.ask('/api/run', {'question': 'hi'}, Host='evil.example')[0], 403)
        self.assertEqual(self.ask('/', method='GET', Host='evil.example')[0], 404)
        self.assertEqual(self.ask('/api/run', {'question': 'hi'}, **{'Content-Type': 'text/plain'})[0], 415)
        self.assertEqual(self.ask('/server.py', method='GET')[0], 404)
        self.assertEqual(self.ask('/api/nothing')[0], 404)
        self.assertFalse(self.d.running)


if __name__ == '__main__':
    unittest.main()
