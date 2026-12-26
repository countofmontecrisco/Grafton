"""Run only in a disposable Linux guest or Linux CI runner."""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

with tempfile.TemporaryDirectory() as tmp:
    worker = Path(tmp) / "tools"
    subprocess.run(["cc", "-O3", "-Wall", "-Wextra", "-Werror", "-DTOOL_TIMEOUT_MS=150",
                    "-x", "c", "-", "-o", worker, "-lcurl", "-ljson-c"],
                   input=sys.stdin.buffer.read(), timeout=20, check=True)
    def run(command):
        return subprocess.check_output([worker, "--session"], timeout=8,
            input=(json.dumps({"command": command}) + "\n").encode())

    assert run("exec 1>&- 2>&-; sleep 15") == b"124 0 0\n"
    assert run("trap '' TERM; exec sleep 15") == b"124 0 0\n"
    assert run("exit 37") == b"37 0 0\n"
    assert run("sleep 1 & printf done") == b"0 4 1\ndone"
    print("Closed output, forced termination, nonzero exit and inherited pipe passed")
