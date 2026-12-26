"""Contract tests for adapters that need separate infrastructure for live use."""

import contextlib
import hashlib
import io
import json
import os
import plistlib
import runpy
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

project = Path(__file__).resolve().parents[1]


class Adapters(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        with (
            patch.dict(os.environ, HOME=tmp.name),
            patch.object(
                sys, "argv", ["-", str(project / "grafton"), "container", "node"]
            ),
        ):
            runtime = runpy.run_path(str(project / "control/t3_node.py"))
            module = runpy.run_path(str(project / "control/manager.py"), init_globals=runtime)
        self.g = module["main"].__globals__

    def test_t3_package_validation(self):
        release = self.g["linux_t3_release"]
        cache = self.g["ROOT"] / ".runtimes"
        cache.mkdir(mode=0o700)
        archive = cache / "t3-test-linux-arm64.tar.gz"
        payload = b"guest package"
        pin = (len(payload), hashlib.sha256(payload).hexdigest())
        with patch.dict(self.g["T3_RELEASES"], test=pin), patch.object(subprocess, "run") as http:
            def get(args, **kwargs):
                self.assertEqual(args[0], "/usr/bin/curl")
                self.assertIn("--disable", args)
                self.assertEqual(args[args.index("--proto-redir")+1], "=https")
                kwargs["stdout"].write(payload)
                kwargs["stdout"].flush()

            http.side_effect = get
            for _ in range(2):
                with release(self.g["ROOT"], "test") as handle:
                    self.assertEqual(handle.read(), payload)
            http.assert_called_once()
            for content in (b"", bytes(len(payload)), payload + b"x"):
                archive.write_bytes(content)
                with self.assertRaises(ValueError), release(self.g["ROOT"], "test"):
                    self.fail("unverified archive returned")
            archive.write_bytes(payload)
            archive.chmod(0o644)
            with self.assertRaises(ValueError), release(self.g["ROOT"], "test"):
                self.fail("public cache entry returned")
            archive.unlink()
            archive.symlink_to(self.home / "missing")
            with self.assertRaises(OSError), release(self.g["ROOT"], "test"):
                self.fail("symbolic link accepted")
            http.assert_called_once()
        with self.assertRaisesRegex(ValueError, "No pinned Linux release"):
            self.g["desktop_version"]("unsupported")

    def test_t3_incomplete_guest(self):
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 71)) as command:
            with self.assertRaisesRegex(ValueError, "Incomplete"):
                self.g["provision_t3"](self.g["ROOT"], "work", "0.1.18",
                                       lambda *args: args, "script", "test")
            command.assert_called_once()
            self.assertEqual(command.call_args.args[0][-3:], ("probe", "0.1.18", "work"))
            self.assertEqual(command.call_args.kwargs["stdout"], subprocess.DEVNULL)
            self.assertEqual(command.call_args.kwargs["stderr"], subprocess.DEVNULL)
            self.assertEqual(command.call_args.kwargs["env"]["GRAFTON_CLIENT_GENERATION"], "test")

    def test_t3_transfer_retry(self):
        cache = self.g["ROOT"] / ".runtimes"
        cache.mkdir(mode=0o700)
        payload = b"verified package"
        digest = hashlib.sha256(payload).hexdigest()
        archive = cache / "t3-test-linux-arm64.tar.gz"
        archive.write_bytes(payload)
        archive.chmod(0o600)

        def exercise(statuses, expected, error=None):
            actions = []
            results = iter(statuses)

            def execute(args, **kwargs):
                actions.append(args[4])
                if args[4] == "install":
                    self.assertEqual(args[-1], digest)
                    self.assertEqual(kwargs["stdin"].read(), payload)
                else:
                    self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
                return subprocess.CompletedProcess(args, next(results))

            with (patch.object(subprocess, "run", side_effect=execute),
                  self.assertRaisesRegex(ValueError, error) if error else contextlib.nullcontext()):
                self.g["provision_t3"](self.g["ROOT"], "work", "test", lambda *a: a, "script", "id")
            self.assertEqual(actions, expected.split())

        with patch.dict(self.g["T3_RELEASES"], test=(len(payload), digest)):
            exercise([72, 76, 72, 0, 0], "probe install probe install register")
            exercise([72, 76, 0, 0], "probe install probe register")
            exercise([72, 76, 71], "probe install probe", "Incomplete")
            exercise([72, 76, 72, 76], "probe install probe install", "checksum")
            exercise([72, 77], "probe install", "stage")
            exercise([72, 78], "probe install", "extract")
            exercise([72, 1], "probe install", "exit 1")
            exercise([0, 76], "probe register", "checksum")

    def test_origin_separation(self):
        reserve = self.g["bind_port"]
        reserve(3773, "a-t3")
        reserve(3773, "a-t3")
        for other in ("b-t3", "a-preview", "inference"):
            with self.assertRaises(ValueError):
                reserve(3773, other)
        reserve(8080, "inference")
        with self.assertRaises(ValueError):
            reserve(8080, "b-preview")
        reserve(9000, "node-studio-8080")
        reserve(9000, "inference")

    def test_ssh_conflicts(self):
        check = self.g["check_ssh_lines"]
        _, include = self.g["client_paths"]("demo")
        self.assertTrue(check(include + b"Host other\r\n  SendEnv ANY\r\n", "demo"))
        self.assertTrue(check(include + b"Host * !grafton-*\n  LocalForward 3000 localhost:3000", "demo"))
        for contents in (include * 2, b"Host example\n" + include, b"Host grafton-demo",
                         b"Host *\nSendEnv TOKEN", b"Host *\n  RemoteForward 5000 localhost:80",
                         b"SetEnv FOO=bar", b'Include "~/.grafton/demo/ssh.conf"'):
            with self.subTest(contents=contents), self.assertRaises(ValueError):
                check(contents, "demo")

    def test_ssh_write_rollback(self):
        root = self.g["ROOT"]
        profile, line = self.g["client_paths"]("demo")
        config = root.parent / ".ssh/config"
        data = {"generation": "12345678-1234-1234-1234-123456789abc"}
        save = self.g["durable_save"]
        def interrupted(path, contents):
            if path == config:
                raise OSError("fixture write failed")
            save(path, contents)

        with patch.dict(self.g, name="demo", folder=root / "demo", policy=data), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            config.parent.mkdir(mode=0o700)
            original = b"Host example\r\n  User demo"
            config.write_bytes(original)
            with patch.dict(self.g, durable_save=interrupted), self.assertRaises(OSError):
                self.g["set_client"](True)
            self.assertFalse(profile.exists())
            self.assertEqual(config.read_bytes(), original)
            self.g["set_client"](True)
            self.assertEqual(config.read_bytes(), line + original)
            self.g["set_client"](False)
            self.assertEqual(config.read_bytes(), original)

    def test_projects_damaged_record_and_runtime_timeout(self):
        root = self.g["ROOT"]
        for name, data in (("working", b'{"generation":"12345678-1234-1234-1234-123456789abc"}'),
                           ("damaged", b"{}"), ("invalid.name", b"broken")):
            (root / name).mkdir(mode=0o700)
            self.g["save"](root / name / "policy.json", data)
        with patch.dict(self.g, CMD="projects", ARGV=["--json"]), \
                patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("ls", 1)), \
                contextlib.redirect_stdout(io.StringIO()) as result:
            self.g["main"]()
        listing = json.loads(result.getvalue())
        self.assertFalse(listing["runtime_online"])
        self.assertEqual([(p["name"], p["state"]) for p in listing["projects"]],
                         [("damaged", "blocked"), ("working", "offline")])

    def test_revoke_requires_service_absence(self):
        folder = self.g["ROOT"] / "demo"
        folder.mkdir(mode=0o700)
        cfg = folder / "policy.json"
        cfg.write_bytes(b"{}")
        cfg.chmod(0o600)
        job = folder / "service.plist"
        job.write_bytes(plistlib.dumps({"Label": "dev.grafton.demo.test"}))
        absent = 'Could not find service "dev.grafton.demo.test" in domain for user gui: 501'
        with patch.dict(self.g, CMD="revoke", ARGV=["demo"]), patch.object(subprocess, "run") as launch:
            for code, message in ((1, "permission denied"), (113, "domain unavailable"),
                                  (113, absent.replace(".demo.", ".other."))):
                launch.return_value = subprocess.CompletedProcess([], code, "", message)
                with self.assertRaisesRegex(ValueError, "Could not confirm"):
                    self.g["main"]()
                self.assertTrue(cfg.exists() and job.exists())
            launch.return_value = subprocess.CompletedProcess([], 113, "", absent)
            with socket.socket(socket.AF_UNIX) as sock:
                sock.bind(str(folder / "gateway"))
                sock.listen()
                with self.assertRaisesRegex(ValueError, "still listening"):
                    self.g["main"]()
                self.assertTrue(cfg.exists() and job.exists())
            with contextlib.redirect_stdout(io.StringIO()):
                self.g["main"]()
            self.assertFalse(folder.exists())

    def test_job_environment(self):
        # Exercise only the guest settings parser. Never invoke host Xcode.
        job = (project / "native/job.sh").read_text()
        parser = job.split("/usr/bin/tar -xf -", 1)[1].split("action=$1", 1)[0]
        probe = 'set -euo pipefail\n' + parser + '\nprintf "%s" "$TEST_RUNNER_PATH|$TEST_RUNNER_MODE"'
        settings = self.home / ".grafton-test.env"
        settings.write_text("TEST_RUNNER_PATH=@workspace\nTEST_RUNNER_MODE=$(echo no)")
        result = subprocess.check_output(["/bin/bash", "-c", probe], cwd=self.home, text=True)
        self.assertEqual(result, str(self.home.resolve()) + "|$(echo no)")
        settings.write_text("PATH=/invalid\n")
        self.assertEqual(subprocess.run(["/bin/bash", "-c", probe], cwd=self.home).returncode, 2)

    def test_external_content(self):
        check = self.g["reject_external_references"]
        check({"input": [{"content": [{"type": "input_text", "text": "image_url"}]}]})
        check({"tools": [{"type": "function", "parameters": {"properties": {
            "image_url": {"type": "string"}}}}]})
        with self.assertRaises(ValueError):
            check({"tools": [{"type": "function", "image_url": "https://example.invalid"}]})
        for item in ({"image_url": "https://example.invalid"},
                     {"type": "input_image"}, {"type": "input_file"},
                     {"audio_url": "https://example.invalid"}, {"file_id": "private"}):
            with self.assertRaises(ValueError):
                check({"input": [{"content": [item]}]})

    def test_browser_options(self):
        self.g["policy"] = {"allow": ["example.com"]}
        options = self.g["browser_options"]
        options("https://example.com/start", '[["click","button"]]')
        options("http://localhost:8844", "[]")
        for url in ("https://example.com@localhost/", "https://example.com:444",
                    "https://example.org", "file:///etc/hosts", "http://127.0.0.1:8766"):
            with self.assertRaises(ValueError):
                options(url, "[]")
        for steps in ('[["eval","x"]]', '[["fill","input"]]', '["click"]', '{}'):
            with self.assertRaises(ValueError):
                options("https://example.com", steps)

    def test_export_risks(self):
        risks = self.g["export_risks"]
        for path in [b"AGENTS.md", b".gitmodules", b"sub/.github/job.yml",
                     b"App.xcodeproj/project.pbxproj", b".vscode/tasks.json",
                     b"sub/.gitattributes", b"test\nname", b"bad\xff", b".mcp.json", b"conftest.py",
                     b"vite.config.ts", b"tools/Justfile", b"nested/.pre-commit-config.yaml"]:
            self.assertIn("sensitive path", risks(path, "000000", "100644"))
        for mode in ["100755", "120000", "160000"]:
            self.assertTrue(risks(b"foo", mode, "100644"))
            self.assertTrue(risks(b"foo", "100644", mode))
        self.assertEqual(risks(b"src/main.c", "100644", "100644"), [])

    def test_local_inference_filter(self):
        self.g.update(folder=self.home, policy={"port": 9999, "model": "fixture"})
        handler = self.g["Handler"]
        gateway = self.enterContext(self.g["Gateway"]("", handler, False))
        prompt = dict(model="fixture", messages=[dict(role="user", content="hello")], max_tokens=4)

        def check(status, data=None, **headers):
            raw = b"" if data is None else json.dumps(data).encode()
            request = handler.__new__(handler)
            request.server, request.rfile, request.wfile = gateway, io.BytesIO(raw), io.BytesIO()
            request.command, request.path = (("GET", "/v1/models") if data is None else
                                             ("POST", "/v1/chat/completions"))
            request.request_version = "HTTP/1.1"
            request.headers = {"Content-Length": str(len(raw)), **headers}
            getattr(request, "do_" + request.command)()
            response = request.wfile.getvalue()
            self.assertEqual(int(response.split()[1]), status)
            self.assertNotIn(b"upstream-private", response)

        with patch("http.client.HTTPConnection") as local:
            check(200)
            for key in ("Origin", "Referer", "Sec-Fetch-Site"):
                check(403, **{key: "example.invalid"})
                check(403, prompt, **{key: "example.invalid"})
            for limit in (True, 0, 16385):
                check(403, dict(prompt, max_tokens=limit))
            for message in (dict(role="user", content=[{"type": "image_url"}]),
                            dict(role="user", content="hello", extra=True)):
                check(403, dict(prompt, messages=[message]))
            check(403, dict(prompt, tools=[dict(type="web_search")]))
            check(403, dict(prompt, model="other"))
            local.assert_not_called()
            upstream = local.return_value.getresponse.return_value
            upstream.status = 503
            upstream.read.return_value = b"upstream-private"
            upstream.read1.side_effect = [b"upstream-private", b""]
            check(502, prompt)
            local.assert_called_once_with("127.0.0.1", 9999, timeout=180)
            upstream.read.assert_not_called()
            upstream.read1.assert_not_called()

    def test_model_peer(self):
        from unittest.mock import Mock

        self.g["policy"] = {"port": 51279}
        client = Mock()
        client.sock.getsockname.return_value = ("127.0.0.1", 53000)
        with patch.dict(
            self.g,
            peer_checker=lambda: None,
            output=Mock(
                side_effect=[b"pid = 100", b"n127.0.0.1:51279->127.0.0.1:53001"]
            ),
        ):
            with self.assertRaises(ValueError):
                self.g["check_model_peer"](client)
            client.request.assert_not_called()

    def test_mac_dispatch(self):
        device = "11111111-2222-3333-4444-555555555555"
        runtime = "com.apple.CoreSimulator.SimRuntime.iOS-27-0"
        inventory = {
            "devices": {
                runtime: [
                    {
                        "udid": device,
                        "isAvailable": True,
                        "state": "Booted",
                        "name": "personal",
                        "dataPath": "/private/data",
                    },
                    {"udid": "other", "state": "Booted"},
                ]
            }
        }
        simctl = self.g["SIMCTL"]
        policy = {"simulator": device}
        calls = []

        def run(*args, **kw):
            calls.append(args)
            if args[1] == "list":
                return json.dumps(inventory).encode()
            if args[1] == "io":
                return b"\x89PNG\r\n\x1a\nimage"
            return b"host output"

        with patch.dict(self.g, policy=policy, mac_run=run, folder=self.home):
            dispatch = self.g["mac_result"]
            for op in (
                "boot",
                "shutdown",
                "launch",
                "terminate",
                "screen",
                "xcode",
                "spawn",
                "install",
            ):
                with self.assertRaises(ValueError):
                    dispatch(op)
            self.assertFalse(calls)
            result, kind = dispatch("devices")
            self.assertEqual(kind, "application/json")
            self.assertEqual(
                json.loads(result),
                {
                    "devices": {
                        runtime: [
                            {
                                "name": "assigned",
                                "udid": device,
                                "isAvailable": True,
                                "state": "Booted",
                            }
                        ]
                    }
                },
            )
            policy.update(sim_control=True, sim_screen=True)
            entry = inventory["devices"][runtime][0]
            with self.assertRaises(ValueError):
                dispatch("screen")
            entry["name"] = "Grafton-test"
            for op in ("launch", "terminate", "shutdown", "boot"):
                with self.assertRaises(ValueError):
                    dispatch(op)
            entry["state"] = "Shutdown"
            self.assertEqual(dispatch("boot"), (b"", "text/plain"))
            self.assertEqual(calls[-1], (simctl, "boot", device))
            entry["state"] = "Booted"
            self.assertEqual(dispatch("screen")[1], "image/png")
            self.assertEqual(
                calls[-1], (simctl, "io", device, "screenshot", "--type=png", "-")
            )
            dispatch("shutdown")
            self.assertEqual(calls[-1], (simctl, "shutdown", device))
            with self.assertRaises(ValueError):
                dispatch("shutdown")
            entry["isAvailable"] = False
            with self.assertRaises(ValueError):
                dispatch("screen")
            self.assertEqual(calls[-1], (simctl, "list", "devices", "-j"))

    def test_mac_retirement(self):
        with self.g["mac_child"](["/bin/sleep", "60"], start_new_session=True) as child:
            self.g["stop_mac_calls"]()
            self.assertLess(child.wait(timeout=3), 0)
        self.assertFalse(self.g["mac_children"])

    def test_mac_throttle(self):
        from email.message import Message
        from unittest.mock import Mock

        self.g["policy"] = {}
        gateway = self.g["Gateway"]("", self.g["Handler"], False)
        self.addCleanup(gateway.server_close)
        request = Mock(server=gateway, path="/mac/v1/os", headers=Message())
        for k, v in [
            ("Host", "127.0.0.1:8766"),
            ("X-Grafton-Mac", "1"),
            ("Content-Length", "0"),
        ]:
            request.headers[k] = v
        gateway.mac_tokens = 0
        gateway.versions = {"os": (b"1.2.3\n", "text/plain")}
        with (
            patch.dict(self.g, policy={"mac_tools": True, "simulator": "assigned"},
                       mac_run=Mock(side_effect=AssertionError("unexpected live tool"))),
            patch("time.monotonic", return_value=gateway.mac_time),
        ):
            with gateway.mac_lock:
                self.g["Handler"].mac_request(request)
            request.reply.assert_called_once_with(200, b"1.2.3\n", "text/plain")
            request.send_error.assert_not_called()
            self.assertEqual(gateway.mac_tokens, 0)
            request.path = "/mac/v1/xcode"
            self.g["Handler"].mac_request(request)
            request.send_error.assert_called_once_with(502)
            request.send_error.reset_mock()
            request.path = "/mac/v1/devices"
            self.g["Handler"].mac_request(request)
            request.send_error.assert_called_once_with(429)
            request.send_error.reset_mock()
            request.path = "/mac/v1/os"
            self.g["policy"]["mac_tools"] = False
            self.g["Handler"].mac_request(request)
            request.send_error.assert_called_once_with(403)
            self.assertEqual(request.reply.call_count, 1)

    def test_mac_output_limits(self):
        with self.assertRaises(ValueError):
            self.g["mac_run"]("/usr/bin/sw_vers", "-productVersion", cap=1)
        with patch.dict(
            self.g, policy={"mac_tools": True}, mac_run=lambda *_: b"private data"
        ):
            with self.assertRaises(ValueError):
                self.g["mac_result"]("os")

    def test_login_runtime(self):
        with patch.object(subprocess, "run") as run:
            run.return_value.returncode = 0
            self.g["ensure_runtime"]()
            self.assertEqual(run.call_count, 1)
            run.return_value.returncode = 1
            self.g["ensure_runtime"]()
            self.assertEqual(
                run.call_args.args[0],
                ("container", "system", "start", "--disable-kernel-install"),
            )
            self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)

    def test_gpu_capacity(self):
        self.g.update(folder=self.home, policy={"port": 9999})
        self.assertEqual(self.g["gpu_capacity"](), 2)
        self.g["set_gpu_capacity"](3)
        with contextlib.ExitStack() as held:
            gw = held.enter_context(self.g["Gateway"]("", self.g["Handler"], False))
            for _ in range(3):
                self.assertTrue(gw.reserve(held, 1))
            self.assertFalse(gw.reserve(held, 1))
            with self.assertRaises(ValueError):
                self.g["set_gpu_capacity"](2)
        self.g["set_gpu_capacity"](1)
        self.assertEqual(self.g["gpu_capacity"](), 1)

    def test_idle_ancestry(self):
        rows = [b"1 0 S init init", b"2 1 S sleep sleep infinity",
                b"3 1 S sshd sshd", b"4 3 S sshd-session sshd-session",
                b"5 4 S cat cat", b"6 0 R ps ps -eo pid=,ppid=,stat=,comm=,args=",
                b"7 0 S socat socat - TCP:127.0.0.1:22,retry=20,interval=0.25"]
        self.assertTrue(self.g["idle_tree"](rows))
        self.assertFalse(self.g["idle_tree"](rows + [b"9 0 S sleep sleep 5"]))
        self.assertFalse(self.g["idle_tree"](rows + [b"9 3 S sshd sshd"]))

    def test_mac_capacity(self):
        def probe(*args):
            if args[0] == "/usr/sbin/sysctl":
                return str(64 << 30).encode()
            return b'[{"status":{"state":"running"},"configuration":{"resources":{"cpus":2,"memoryInBytes":4294967296}}}]'
        with patch.dict(os.environ, HOME=str(self.home), GRAFTON_CPUS="6", GRAFTON_MIB="16384"), patch.dict(self.g, output=probe):
            self.g["admit_mac"]()
            for env in ({"GRAFTON_CPUS": "5"}, {"GRAFTON_MIB": "16383"}):
                with patch.dict(os.environ, **env), self.assertRaises(ValueError):
                    self.g["admit_mac"]()

    def test_quota_restart_and_rollover(self):
        self.g.update(folder=self.home, policy={"gpu_tokens_per_minute": 12})

        def request(tokens):
            with contextlib.ExitStack() as stack:
                # A fresh gateway cannot forget an earlier reservation.
                gateway = stack.enter_context(
                    self.g["Gateway"]("", self.g["Handler"], False)
                )
                return gateway.reserve(stack, tokens)

        with patch("time.time", return_value=120):
            self.assertTrue(request(8))
            self.assertFalse(request(5))
            self.assertTrue(request(4))
        with patch("time.time", return_value=180):
            self.assertTrue(request(12))

    def test_tools(self):
        allow = self.g["permitted_tool"]
        namespace = {
            "type": "namespace",
            "name": "message_user",
            "tools": [{"type": "function"}],
        }
        self.assertTrue(allow(namespace, True))
        self.assertFalse(allow(namespace, False))
        self.assertTrue(allow({"type": "custom", "name": "apply_patch"}, True))
        for tool in ["mcp", "web_search", "computer_use_preview", "code_interpreter"]:
            self.assertFalse(allow({"type": tool}, True))
            namespace["tools"] = [{"type": tool}]
            self.assertFalse(allow(namespace, True))

    def test_fleet(self):
        def dispatch(alias, *args, capture=False):
            if capture:
                return {
                    "version": "0.2.0",
                    "developer": True,
                    "free_mib": 8192 if alias == "local" else 12288,
                    "free_cpus": 4,
                    "disk_mib": 12000,
                }
            raise SystemExit((alias, args))

        with (
            patch.dict(
                self.g, remote=dispatch, capabilities=lambda: {"version": "0.2.0"}
            ),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.g["ARGV"] = ["add", "remote"]
            self.g["main"]()
            self.g["ARGV"] = ["place", "example"]
            with self.assertRaises(SystemExit) as err:
                self.g["main"]()
            self.assertEqual(err.exception.code, ("remote", ("up", "example")))
            self.g["ARGV"] = ["remove", "remote"]
            self.g["main"]()
            self.g["ARGV"] = ["run", "remote", "ls"]
            with self.assertRaises(ValueError):
                self.g["main"]()

    def test_archive_guard(self):
        receive = self.g["receive_archive"]
        for data, status in ((bytes(512), 0), (b"partialGRAFTON_ARCHIVE_COMPLETE", 0),
                             (bytes(512) + b"GRAFTON_ARCHIVE_COMPLETE", 1)):
            with patch.dict(self.g, bounded_copy=lambda *args: status):
                archive = io.BytesIO(data)
                archive.seek(0, os.SEEK_END)
                with self.assertRaises(ValueError):
                    receive(None, archive)

    def test_interrupted_fork(self):
        from unittest.mock import Mock

        launch = Mock()
        activate = Mock()
        args = self.g["workspace_parser"]("up").parse_args(["branch"])
        with patch.dict(self.g, CMD="fork", run=launch, activate=activate,
                        inspect=lambda: "running", provision=lambda: None), \
                patch.object(subprocess, "run", return_value=Mock(returncode=2)), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(ValueError, "restore failed"):
                self.g["start_workspace"](args, io.BytesIO(b"failed"), {"repo": "private"})
            activate.assert_not_called()
            self.assertEqual(launch.call_args.args[1:], ("stop", "branch"))
            cfg = self.g["load_policy"](self.g["ROOT"] / "branch" / "policy.json")
            self.assertTrue(cfg["fork_pending"])
            self.assertTrue(cfg["create_pending"])
            self.assertNotIn("repo", cfg)
            for cmd in ["resume", "configure", "export", "ssh", "_service"]:
                with patch.dict(self.g, CMD=cmd, ARGV=["branch"]):
                    with self.assertRaisesRegex(ValueError, "Incomplete workspace fork"):
                        self.g["main"]()

    def test_interrupted_creation(self):
        def launch(*argv, **kw):
            if argv[1] == "create":
                cfg = self.g["load_policy"](self.g["folder"] / "policy.json")
                self.assertEqual(cfg["generation"], kw["env"]["GRAFTON_PROVISION"])
                self.assertTrue(cfg["create_pending"])
                raise KeyboardInterrupt
            raise OSError("unavailable")
        args = self.g["workspace_parser"]("up").parse_args(["branch"])
        with patch.dict(self.g, CMD="up", run=launch,
                        capabilities=lambda: dict(developer=True, workspaces=[])), \
                contextlib.redirect_stderr(io.StringIO()) as message:
            with self.assertRaises(KeyboardInterrupt):
                self.g["start_workspace"](args)
        self.assertIn("Could not confirm", message.getvalue())
        self.assertTrue((self.g["ROOT"] / "branch" / "policy.json").exists())
        self.assertNotIn("GRAFTON_PROVISION", os.environ)

    def test_native_virtualization(self):
        with patch.dict(self.g, CLI=str(project / "grafton")):
            probe = subprocess.run([self.g["native_helper"](), "check"], capture_output=True)
            if (os.getenv("GITHUB_ACTIONS") == "true" and probe.returncode == 125
                    and probe.stderr.strip() == b"grafton-vz: Virtualization unavailable"):
                self.skipTest("Hosted runner has no nested virtualization")
            self.assertEqual(probe.returncode, 0, probe.stderr)

    def test_native_templates(self):
        with patch.dict(self.g, CLI=str(project / "grafton")):
            for label in ("../other", "foo/bar", "..", "-option", ""):
                with self.assertRaises(ValueError):
                    self.g["template_dir"](label)
            t = self.g["template_dir"]("clean")
            t.mkdir(parents=True, mode=0o700)
            for item in ("disk", "hardware", "identity"):
                (t / item).touch(mode=0o600)
            (t / "nvram").symlink_to(t / "disk")
            with self.assertRaises(ValueError):
                self.g["validate_template"]("clean")


if __name__ == "__main__":
    unittest.main()
