"""Opt-in two-VM check against an operator-selected local inference server."""
import argparse
import json
import os
from pathlib import Path
import secrets
import select
import signal
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager

CLI = str(Path(__file__).resolve().parents[1] / "grafton")
GUEST = """
import http.client, json, sys
model, key, other, expected = sys.argv[1:]
def request(method, path, body=None):
    c = http.client.HTTPConnection('127.0.0.1', 8765, timeout=130)
    c.request(method, path, body)
    r = c.getresponse()
    return r.status, r.read()

assert request('GET', '/files/' + key) == (200, expected.encode())
assert request('GET', '/files/' + other)[0] == 403
def chat(name):
    body = dict(model=name, max_tokens=32, messages=[
        dict(role='user', content='Reply with only this word: ' + key)])
    return request('POST', '/v1/chat/completions', json.dumps(body))

assert chat(model + '-denied')[0] == 403
status, data = chat(model)
assert status == 200, status
reply = json.loads(data)
text = reply['choices'][0]['message']['content']
assert key.lower() in text.lower(), 'unexpected completion'
print(json.dumps(dict(workspace=key, completion_tokens=reply.get('usage', {}).get('completion_tokens'))))
"""


CACHE_PROBE = """
import http.client, json, sys
c = http.client.HTTPConnection('127.0.0.1', 8765, timeout=130)
body = dict(model=sys.argv[1], max_tokens=4, messages=[
    dict(role='user', content='Repeat exactly the following word and nothing else: forest')])
c.request('POST', '/v1/chat/completions', json.dumps(body))
r = c.getresponse()
assert r.status == 200, r.status
print(json.load(r)['usage']['prompt_tokens_details']['cached_tokens'])
"""


def run(*args):
    return subprocess.run([CLI, *args], check=True, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, timeout=150).stdout


@contextmanager
def workspace(key, directory, args):
    name = 'live-' + secrets.token_hex(6)
    secret = secrets.token_hex(12)
    path = directory / key
    path.write_text(secret)
    run('create', name)
    try:
        p = subprocess.Popen([CLI, 'serve', name, '--grant', f'{key}={path}',
                              '--model', args.model, '--port', str(args.port)],
                             stderr=subprocess.PIPE, start_new_session=True)
        try:
            if not select.select([p.stderr], [], [], 15)[0] or not p.stderr.readline().startswith(b'Serving '):
                raise RuntimeError('Guest relay failed to start')
            yield name, secret
        finally:
            if p.poll() is None:
                os.killpg(p.pid, signal.SIGINT)
            p.wait(timeout=10)
            p.stderr.close()
    finally:
        run('stop', name)
        run('delete', name, '--yes')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', required=True)
    parser.add_argument('--port', type=int, required=True)
    parser.add_argument('--check-cache', action='store_true',
                        help='Require zero reported cached tokens for sequential identical prompts')
    args = parser.parse_args()
    with ExitStack() as stack:
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        keys = ['maple', 'cedar']
        guests = [stack.enter_context(workspace(key, directory, args)) for key in keys]
        if args.check_cache:
            counts = [int(run('exec', name, '--', 'python3', '-c', CACHE_PROBE, args.model))
                      for name, _ in guests]
            print('Sequential cached tokens:', counts)
            if counts != [0, 0]:
                raise RuntimeError('Prompt reuse detected')
        with ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(run, 'exec', name, '--', 'python3', '-c', GUEST,
                                args.model, keys[i], keys[1-i], secret)
                    for i, (name, secret) in enumerate(guests)]
            for job in jobs:
                print(json.loads(job.result()))


if __name__ == '__main__':
    main()
