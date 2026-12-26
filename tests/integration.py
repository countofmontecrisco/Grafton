"""Live, offline black-box tests. Only own this run's randomly named VM."""
import hashlib
import http.server
import json
import os
import pathlib
import pty
import secrets
import select
import signal
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest

CLI = os.environ.get('GRAFTON_BIN', str(pathlib.Path(__file__).resolve().parents[1] / 'grafton'))


def run(*args, data=b'', code=0):
    p = subprocess.run([CLI, *args], input=data, capture_output=True, timeout=30)
    assert p.returncode == code, (args, p.returncode, p.stdout[:300], p.stderr[:300])
    return p.stdout


class Model(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.calls.append((self.path, body))
        if body['messages'][0]['content'] == 'redirect':
            self.send_response(307)
            self.send_header('Location', '/denied')
        else:
            self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"reply":"hello"}')


class Grafton(unittest.TestCase):
    def test_exact_peer(self):
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen()
            port = server.getsockname()[1]
            with socket.create_connection(server.getsockname()) as client:
                fd = client.fileno()

                def verify(pid, number):
                    return subprocess.run(
                        [CLI, "_peer", str(pid), str(fd), str(number)],
                        pass_fds=(fd,), capture_output=True, timeout=5,
                    )

                # A listener and a client in the same PID are insufficient.
                self.assertNotEqual(verify(os.getpid(), port).returncode, 0)
                with server.accept()[0]:
                    self.assertEqual(verify(os.getpid(), port).stdout, b"verified\n")
                    self.assertNotEqual(verify(os.getpid(), port - 1).returncode, 0)
                    self.assertNotEqual(verify(os.getppid(), port).returncode, 0)

    def test_validation(self):
        for args in [('create', '../bad'), ('create', 'bad', '--memory', '0'),
                     ('exec', 'bad', 'ls'), ('create', 'bad', '--image', '--ssh'),
                     ('ls', '--yes'), ('get', 'a', '--wait', '--wait')]:
            run(*args, code=1)
        self.assertIsInstance(json.loads(run('images', '--json')), list)
        self.assertEqual(json.loads(run('doctor', '--json'))['service'], 'running')

    def test_mlx_launcher(self):
        with tempfile.TemporaryDirectory() as tmp:
            model = pathlib.Path(tmp) / "model with spaces"
            model.mkdir()
            server = pathlib.Path(tmp) / "mlx_lm.server"
            server.write_text('#!/bin/sh\nprintf "%s\\n" "$HF_HUB_OFFLINE" "$@"\n')
            server.chmod(0o700)
            def launch(*args):
                return subprocess.run([CLI, 'mlx', str(model), *args], capture_output=True,
                                      env=dict(os.environ, PATH=tmp), timeout=5, text=True)
            for options, port, batch in [((), '8080', '1'),
                                         (('--port', '9150', '--concurrency', '2'), '9150', '2')]:
                result = launch(*options)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(),
                                 ['1', '--host', '127.0.0.1', '--port', port,
                                  '--model', str(model.resolve()), '--prompt-cache-size', '0',
                                  '--prompt-concurrency', batch, '--decode-concurrency', batch,
                                  '--log-level', 'INFO'])
            (pathlib.Path(tmp) / "python3").symlink_to(server)
            limited = launch('--gpu-memory-mib', '4096')
            self.assertEqual(limited.returncode, 0, limited.stderr)
            self.assertIn('mx.set_memory_limit(size)', limited.stdout)
            self.assertIn('mx.set_cache_limit(', limited.stdout)
            self.assertIn('4096\n--host\n127.0.0.1', limited.stdout)
            for options in [('--gpu-memory-mib','0'), ('--gpu-memory-mib','1048577'), ('--host','0.0.0.0'), ('--port','0'), ('--concurrency','33'),
                            ('--prompt-cache-size','1'), ('--port','1','--port','2')]:
                self.assertEqual(launch(*options).returncode, 1)

    def test_ownership(self):
        name = "foreign-" + secrets.token_hex(6)
        ident = "grafton-" + name
        runtime = shutil.which("container", path="/opt/homebrew/bin:/usr/local/bin")
        self.assertIsNotNone(runtime)
        subprocess.run([runtime, "run", "--network", "none", "-d", "--name", ident, "--progress", "none",
                        "python:3.12-slim", "sleep", "infinity"], check=True, timeout=30)
        self.addCleanup(subprocess.run, [runtime, "delete", ident], check=True, timeout=30)
        self.addCleanup(subprocess.run, [runtime, "stop", "--time", "1", ident], check=True, timeout=30)
        run("exec", name, "--", "true", code=1)
        run("stop", name, code=1)
        self.assertNotIn(name, [v["name"] for v in json.loads(run("ls", "--json"))])

    def test_upload(self):
        name = 'test-' + secrets.token_hex(6)
        run('create', name)
        self.addCleanup(run, 'delete', name, '--yes')
        self.addCleanup(run, 'stop', name)

        def guest(*args):
            return run('exec', name, '--', *args)

        # Exercise the actual guest receiver with deliberately broken frames.
        script = (pathlib.Path(__file__).resolve().parents[1] / 'guest' / 'put.sh').read_text()
        receiver = [CLI, 'exec', name, '--', 'sh', '-c', script, 'put', 'target']
        end = b'0\n' + hashlib.sha256(b'abc').hexdigest().encode() + b'\n'
        for body in (b'3\nab', b'3\nabc', b'3\nabc' + end[:-1], b'3\nabd' + end,
                     b'1048577\n', b'bad\n'):
            result = subprocess.run(receiver, input=body, capture_output=True, timeout=15)
            self.assertNotEqual(result.returncode, 0, body)
            self.assertEqual(result.stdout, b'R')
            self.assertEqual(guest('ls', '-A'), b'')

        # Terminate only the disposable guest receiver, after it creates its stage.
        guest('python3', '-c', """
import subprocess, sys
with subprocess.Popen(['sh', '-c', sys.argv[1], 'put', 'target'],
                      stdin=subprocess.PIPE, stdout=subprocess.PIPE) as receiver:
    assert receiver.stdout.read(1) == b'R'
    receiver.terminate()
    assert receiver.wait(timeout=5) != 0
""", script)
        self.assertEqual(guest('ls', '-A'), b'')

        # Keep the first upload open after it has passed the existence check.
        # The second writer publishes first. The first must fail without a K.
        with subprocess.Popen([CLI, 'put', name, 'target'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as pending:
            pending.stdin.write(b'x' * 2097152)
            pending.stdin.flush()
            run('put', name, 'target', data=b'winner')
            out, err = pending.communicate(timeout=15)
            self.assertEqual(pending.returncode, 1)
            self.assertIn(b'failed before confirmation', err)
            self.assertEqual(out, b'')
        self.assertEqual(guest('ls', '-A'), b'target\n')
        self.assertEqual(run('pull', name, 'target'), b'winner')
        self.assertEqual(guest('stat', '-c', '%a', 'target'), b'600\n')
        guest('ln', '-s', 'absent', 'link')
        run('put', name, 'link', data=b'blocked', code=2)
        guest('test', '!', '-e', 'absent')
        for size in (0, 1048576, 2097155):
            filename = 'data-' + str(size)
            blob = os.urandom(size)
            self.assertEqual(run('put', name, filename, data=blob), b'')
            self.assertEqual(run('pull', name, filename), blob)

    def test_workspace(self):
        name = 'test-' + secrets.token_hex(6)
        created = run('vm', 'create', name, '--json')
        self.addCleanup(run, 'delete', name, '--yes')
        self.addCleanup(run, 'stop', name)
        self.assertTrue(json.loads(created)['ready'])
        self.assertTrue(json.loads(run('get', name, '--wait', '--json'))['vm']['isolated'])
        self.assertIn(name, [v['name'] for v in json.loads(run('ls', '--json'))])
        run('delete', name, '--yes', code=1)
        run('exec', name, '--', 'sh', '-c', 'exit 37', code=37)
        self.assertEqual(run('shell', name, data=b'pwd\n'), b'/workspace\n')
        self.assertEqual(run('exec', name, '--', 'ls', '/sys/class/net'), b'lo\n')
        unsafe = "café\x1b[2J\x9b\u202e".encode() + b"\xff\r"
        command = ['exec', name, '--', 'python3', '-c',
                   f'import os; os.write(1,{unsafe!r}); os.write(2,b"\\x1b]52;")']
        self.assertEqual(run(*command), unsafe)
        master, slave = pty.openpty()
        try:
            subprocess.run([CLI, *command], stdin=subprocess.DEVNULL, stdout=slave,
                           stderr=slave, check=True, timeout=15)
            rendered = os.read(master, 4096)
            self.assertIn("café".encode(), rendered)
            for control in [b"\x1b", b"\x9b", b"\xff", b"\r", "\u202e".encode()]:
                self.assertNotIn(control, rendered)
            self.assertIn(b"]52;", rendered)
        finally:
            os.close(master)
            os.close(slave)
        blob = os.urandom(300000)
        run('put', name, 'blob', data=blob)
        run('put', name, 'blob', data=b'overwrite', code=2)
        run('pull', name, '../blob', code=1)
        self.assertEqual(json.loads(run('stop', name, '--json'))['vm']['state'], 'stopped')
        run('get', name, '--wait', code=1)
        run('delete', name, code=1)
        self.assertTrue(json.loads(run('start', name, '--json'))['ready'])
        self.assertEqual(run('pull', name, 'blob'), blob)
        with tempfile.TemporaryDirectory() as d, http.server.HTTPServer(('127.0.0.1', 0), Model) as server:
            server.calls = []
            threading.Thread(target=server.serve_forever, daemon=True).start()
            spec = pathlib.Path(d)/'spec'
            spec.write_bytes(blob)
            link = pathlib.Path(d)/'link'
            link.symlink_to(spec)
            run('serve', name, '--grant', 'bad='+str(link), code=1)
            run('serve', name, '--fetch', 'bad=http://localhost', code=1)
            before = run("exec", name, "--", "ls", "-a", "/tmp")
            fetch = ['--fetch', 'reference=https://example.com/'] if os.getenv('GRAFTON_TEST_FETCH') else []
            p = subprocess.Popen([CLI, 'serve', name, '--grant', 'spec='+str(spec), *fetch,
                                  '--model', 'fixture', '--port', str(server.server_port)],
                                 stderr=subprocess.PIPE, start_new_session=True)
            try:
                self.assertTrue(select.select([p.stderr], [], [], 10)[0], 'bridge startup timeout')
                self.assertIn(b'Serving', p.stderr.readline())
                spec.write_bytes(b'changed')
                def guest(script):
                    return run('exec', name, '--', 'python3', '-c',
                               "import http.client,json\nc=http.client.HTTPConnection('127.0.0.1',8765,timeout=5)\n"+script)
                self.assertEqual(guest("c.request('GET','/files/spec');print(c.getresponse().read().hex())").strip(), blob.hex().encode())
                if fetch:
                    self.assertIn(b'Example Domain', guest("c.request('GET','/files/reference');print(c.getresponse().read())"))
                self.assertEqual(guest("c.request('GET','/files/unknown');print(c.getresponse().status)"), b'403\n')
                for invalid in ('{}', '[]', 'not-json', '{"model":"fixture","messages":[1]}',
                                '{"model":"fixture","messages":[{"role":"user","content":"hi"}],"stream":true}'):
                    self.assertEqual(guest(f"c.request('POST','/v1/chat/completions',{invalid!r});print(c.getresponse().status)"), b'403\n')
                def chat(model, text):
                    body = json.dumps(dict(model=model, messages=[dict(role='user',content=text)], extra='ignored'))
                    return guest(f"c.request('POST','/v1/chat/completions',{body!r}); r=c.getresponse();print(r.status,r.read().decode())")
                self.assertEqual(chat('wrong','hi'), b'403 Denied\n')
                self.assertEqual(chat('fixture','hi'), b'200 {"reply":"hello"}\n')
                self.assertEqual(chat('fixture','redirect'), b'502 Upstream unavailable\n')
                self.assertEqual(len(server.calls), 2)
                self.assertEqual(server.calls[0][0], '/v1/chat/completions')
                self.assertNotIn('extra', server.calls[0][1])
            finally:
                if p.poll() is None:
                    os.killpg(p.pid, signal.SIGINT)
                self.assertEqual(p.wait(timeout=10), 0)
                p.stderr.close()
                server.shutdown()
            self.assertEqual(run("exec", name, "--", "ls", "-a", "/tmp"), before)
            run("exec", name, "--", "python3", "-c",
                "import socket; assert socket.socket().connect_ex(('127.0.0.1',8765)) != 0")


if __name__ == '__main__':
    unittest.main(verbosity=2)
