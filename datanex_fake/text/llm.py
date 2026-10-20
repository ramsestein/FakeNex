"""LLM backends. The DeepSeek key is read from .env at call time and never logged or stored."""
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

URL = "https://api.deepseek.com/chat/completions"


def load_key(env_path=".env", name="DEEPSEEK_API_KEY"):
    if os.environ.get(name):
        return os.environ[name]
    for line in Path(env_path).read_text(encoding="utf-8").splitlines():
        if line.startswith(name + "="):
            return line.split("=", 1)[1].strip().strip("\"'")
    raise RuntimeError("%s not found" % name)


class DeepSeek:
    name = "deepseek"

    def __init__(self, model="deepseek-flash", env_path=".env", temperature=0.7, max_tokens=3000, thinking=False):
        self.model, self.temperature, self.max_tokens, self.thinking = model, temperature, max_tokens, thinking
        self._key = load_key(env_path)

    def complete(self, messages):
        payload = {"model": self.model, "messages": messages, "temperature": self.temperature, "max_tokens": self.max_tokens,
                   "response_format": {"type": "json_object"}}
        if not self.thinking:  # reasoning is unnecessary here and can exhaust max_tokens, returning empty content
            payload["thinking"] = {"type": "disabled"}
        body = json.dumps(payload).encode()
        for attempt in range(7):
            req = urllib.request.Request(URL, body, {"Authorization": "Bearer " + self._key, "Content-Type": "application/json"})
            try:
                data = json.load(urllib.request.urlopen(req, timeout=180))
                return data["choices"][0]["message"]["content"], data.get("usage", {})
            except urllib.error.HTTPError as e:
                if e.code in (429, 500, 502, 503, 504) and attempt < 6:
                    time.sleep(min(60, 2 ** attempt * 2))
                    continue
                raise RuntimeError("DeepSeek HTTP %s" % e.code) from None
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                if attempt < 6:
                    time.sleep(min(60, 2 ** attempt * 2))
                    continue
                raise


class Mock:
    """Offline backend for tests/dry runs: deterministic text built from the facts only."""
    name = "mock"
    model = "mock"

    def complete(self, messages):
        user = messages[-1]["content"]
        facts = json.loads(user[user.index("Hechos (JSON):\n") + len("Hechos (JSON):\n"):])
        keys = [ln[2:].split(":")[0] for ln in user.splitlines() if ln.startswith("- ") and ":" in ln]
        dx = facts.get("diagnostico_principal") or facts.get("diagnostico_clinico") or {}
        body = "%s %s." % (dx.get("codigo", ""), dx.get("descripcion", "sin diagnóstico"))
        if facts.get("episodio", {}).get("exitus"):
            body += " Exitus durante el ingreso."
        return json.dumps({k: body for k in keys}, ensure_ascii=False), {}
