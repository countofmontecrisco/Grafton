"""Build one compact isolated-mode launcher for the portable Grafton CLI."""
import base64
import sys
import zlib
from pathlib import Path

resources = {
    "T3_NODE": Path("guest/t3-node.sh").read_text(),
    "BROWSE": Path("guest/browse.js").read_text(),
    "SCOPED_MLX": Path("control/scoped_mlx.py").read_text(),
    "MAC_CLIENT": Path("guest/mac.c").read_bytes(),
    "TOOLS_CLIENT": Path("image/coder.c").read_bytes(),
}
source = "".join(f"{name} = {value!r}\n" for name, value in resources.items())
source += Path("control/t3_node.py").read_text() + "\n"
source += Path("control/manager.py").read_text()
compile(source, "grafton-manager", "exec")
payload = base64.b64encode(zlib.compress(source.encode(), 9))
loader = b"import base64,zlib;exec(zlib.decompress(base64.b64decode(" + repr(payload).encode() + b")))\0"
sys.stdout.buffer.write(loader)
