"""Run inside a disposable Linux VM. Simulate Responses without any credentials."""
import http.server
import json
import os
import subprocess
import tempfile
import threading


class Responses(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        assert self.path == "/v1/responses"
        assert not self.headers.get("Authorization")
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert body["model"] == "gpt-5" and body["stream"]
        self.server.body = body
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        message = dict(id="msg_test", type="message", role="assistant", status="completed",
                       content=[dict(type="output_text", text="grafton-fixture", annotations=[])])
        for event in [
            dict(type="response.created", response=dict(id="resp_test")),
            dict(type="response.output_item.done", output_index=0, item=message),
            dict(type="response.completed", response=dict(id="resp_test", status="completed",
                                                          output=[message])),
        ]:
            self.wfile.write(("event: " + event["type"] + "\ndata: " + json.dumps(event) + "\n\n").encode())


with tempfile.TemporaryDirectory() as home, http.server.HTTPServer(("127.0.0.1", 0), Responses) as server:
    threading.Thread(target=server.serve_forever, daemon=True).start()
    provider = ('model_providers.grafton={name="Grafton",base_url="http://127.0.0.1:'
                + str(server.server_port) + '/v1",wire_api="responses",requires_openai_auth=false}')
    result = subprocess.run(
        ["codex", "exec", "--skip-git-repo-check", "--ephemeral", "--sandbox", "danger-full-access",
         "-c", 'web_search="disabled"', "-c", 'approval_policy="never"',
         "-c", 'model_provider="grafton"', "-c", provider, "-m", "gpt-5", "--", "Say OK"],
        env=dict(HOME=home, CODEX_HOME=home, PATH=os.environ["PATH"]),
        timeout=30, capture_output=True)
    assert not result.returncode and b"grafton-fixture" in result.stdout, result.stderr[-800:]
    print(json.dumps(server.body))
