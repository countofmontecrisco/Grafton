"""Embedded managed MLX runner. Fail closed on unreviewed scheduler versions."""
import contextvars
import hmac
import os
import re
import sys
from importlib.metadata import version
from pathlib import Path

if version("mlx-lm") != "0.32.2":
    sys.exit("Scoped cache requires mlx-lm 0.32.2")

os.environ["HF_HUB_OFFLINE"] = "1"
import mlx.core as mx
import mlx_lm.server as server

if sys.argv[1] == "check":
    sys.exit(0)

key = Path(sys.argv.pop(1)).read_bytes()
if len(key) != 32:
    sys.exit("Invalid service key")
budget = int(sys.argv.pop(1)) << 20
memory = int(sys.argv.pop(1)) << 20
if memory:
    mx.set_memory_limit(memory)
    mx.set_cache_limit(min(memory // 8, 512 << 20))

scope = contextvars.ContextVar("scope")
post = server.APIHandler.do_POST
description = server.ModelDescription


def authenticated_post(self):
    value = self.headers.get("X-Grafton-Scope", "")
    mac = self.headers.get("X-Grafton-MAC", "")
    if (
        self.path != "/v1/chat/completions"
        or not re.fullmatch("[0-9a-f]{64}", value)
        or not re.fullmatch("[0-9a-f]{64}", mac)
        or not hmac.compare_digest(hmac.digest(key, value.encode(), "sha256").hex(), mac)
    ):
        self.send_error(403)
        return
    token = scope.set(value)
    try:
        post(self)
    finally:
        scope.reset(token)


def scoped_description(model, draft, adapter):
    # Only internal scheduler identity changes. Responses keep the public alias.
    return description(model=scope.get(), draft=None, adapter=None)


class Provider(server.ModelProvider):
    def load_default(self):
        super().load("default_model", None, "default_model")

    def load(self, model_path, adapter_path=None, draft_model_path=None):
        # 0.32.2 drains the active batch before switching ModelDescription.
        # Both batched and sequential cache operations use this model_key.
        if self.model is None or not re.fullmatch("[0-9a-f]{64}", model_path):
            raise ValueError("Missing workspace scope")
        self.model_key = (self.cli_args.model, model_path, None)
        return self.model, self.tokenizer


class BoundedCache(server.LRUPromptCache):
    def __init__(self, max_size):
        super().__init__(max_size=max_size, max_bytes=budget)


server.APIHandler.do_POST = authenticated_post
server.ModelDescription = scoped_description
server.ModelProvider = Provider
server.LRUPromptCache = BoundedCache
sys.exit(server.main())
