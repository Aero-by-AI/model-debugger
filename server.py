#!/usr/bin/env python3
"""model-debugger server: one page and a few JSON routes, only for this computer.

  python server.py                                          finds the engine by itself (Linux)  -> http://127.0.0.1:8767
  python server.py --control control --url http://127.0.0.1:8091
"""
import argparse
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import model_debugger as md

HERE = os.path.dirname(os.path.abspath(__file__))
D = None                                     # the Debugger, created in main

COMMANDS = {'resume': lambda q, s: D.resume(s), 'step': lambda q, s: D.step(s), 'copy': lambda q, s: D.copy(s), 'paste': lambda q, s: D.paste(s), 'undo': lambda q, s: D.undo(s),
            'scale': lambda q, s: D.scale(q.get('factor'), q.get('stream'), s), 'value': lambda q, s: D.set_value(q.get('index'), q.get('value'), s)}


def r_command(q):
    if q.get('do') not in COMMANDS or not isinstance(q.get('stop'), int):
        raise md.Problem('Unknown command.')
    COMMANDS[q['do']](q, q['stop'])


ROUTES = {'news': lambda q: D.news(q.get('mark'), q.get('log_n')), 'run': lambda q: D.run(q.get('question'), q.get('breakpoints')),
          'breakpoints': lambda q: D.set_breakpoints(q.get('breakpoints')), 'pause': lambda q: D.pause(), 'end': lambda q: D.end(), 'command': r_command}


class Request(BaseHTTPRequestHandler):
    def answer(self, code, body, kind='application/json; charset=utf-8'):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def from_here(self):
        """Another site open in the same browser carries another name in Host."""
        return (self.headers.get('Host') or '').rsplit(':', 1)[0].strip('[]').lower() in ('127.0.0.1', 'localhost')

    def do_GET(self):
        if not self.from_here() or self.path.split('?')[0] != '/':
            return self.answer(404, b'not found', 'text/plain')
        with open(os.path.join(HERE, 'page.html'), 'rb') as f:
            self.answer(200, f.read(), 'text/html; charset=utf-8')

    def do_POST(self):
        size = int(self.headers.get('Content-Length') or 0)
        if size > 1 << 20:
            self.close_connection = True
            return self.answer(413, {'error': 'request too large'})
        body = self.rfile.read(size)                     # read before any refusal: closing with unread data resets the connection
        name = self.path.removeprefix('/api/')
        if not self.from_here():
            return self.answer(403, {'error': 'Open the page as http://127.0.0.1.'})
        if name not in ROUTES:
            return self.answer(404, {'error': 'unknown route'})
        if (self.headers.get('Content-Type') or '').split(';')[0].strip() != 'application/json':
            return self.answer(415, {'error': 'send JSON'})      # a page of another site cannot send this without asking the browser first
        try:
            q = json.loads(body or b'{}')
            self.answer(200, ROUTES[name](q if isinstance(q, dict) else {}) or {'ok': True})
        except (md.Problem, ValueError) as e:
            self.answer(400, {'error': str(e)})
        except ConnectionError:
            pass                                         # the page was closed while waiting
        except Exception as e:
            self.answer(500, {'error': f'{type(e).__name__}: {e}'})

    def log_message(self, *a):
        pass


def main():
    global D
    p = argparse.ArgumentParser(description='model-debugger: breakpoints for a language model that is already running')
    p.add_argument('--control', help='the directory in GUFO_TAP_DIR (default: found through the engine\'s process, on Linux)')
    p.add_argument('--url', help='the address of the engine (default: found the same way, or http://127.0.0.1:8091)')
    p.add_argument('--port', type=int, default=8767, help='of this page')
    p.add_argument('--max-tokens', type=int, default=200, help='length limit of an answer')
    a = p.parse_args()
    D = md.Debugger(a.control, a.url, max_tokens=a.max_tokens)
    server = ThreadingHTTPServer(('127.0.0.1', a.port), Request)
    D.recover()
    e = D.engine()
    print(f'engine at {e["url"]}, {e["layers"]} layers' if e else 'no engine that can stop yet: the page finds it when it starts')
    print(f'model-debugger on http://127.0.0.1:{a.port}', flush=True)
    server.serve_forever()


if __name__ == '__main__':
    main()
