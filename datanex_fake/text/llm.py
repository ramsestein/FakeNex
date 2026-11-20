"""LLM backends used by pipeline.run: ``DeepSeek`` and ``OpenAICompatible`` (network) and ``Mock`` (offline).

``OpenAICompatible`` talks to any server that implements the OpenAI chat-completions API: OpenAI itself, Azure or
other cloud gateways, and local servers such as vLLM, Ollama, llama.cpp or LM Studio (``--backend openai --base-url
<url> --model <name>``). A local server keeps the prompts on the machine or the hospital network.

All backends expose the duck-typed interface that pipeline._work relies on:

  * ``name``   class attribute, written as ``backend`` to every audit record and to run_manifest.json;
  * ``model``  attribute, written as ``model`` to the same places;
  * ``deterministic``  class attribute: True when the same prompt always gets the same reply.  pipeline.main makes
    extra --passes only for a backend that is not deterministic (retrying a deterministic one cannot change a result);
  * ``complete(messages) -> (raw_text, usage)`` where ``messages`` is the [system, user] list produced by
    prompts.build_messages, ``raw_text`` is the model's reply (expected to be a JSON object keyed by section_id;
    pipeline parses and validates it; a reply that is not a str, such as None, counts as unparsable) and ``usage`` is
    a token-usage dict ({} when unknown; pipeline adds up the usage of every call of a job).

Privacy role: this is the only module that sends data off the machine.  ``complete`` posts exactly the
``messages`` it is given (plus the model parameters) to the backend's URL and nothing else; it performs no checks of
its own.
The messages have already been through audit.audit_prompt in pipeline._work before complete() is called.

API key: taken from the DEEPSEEK_API_KEY environment variable (``OpenAICompatible``: the variable named by
``--api-key-env``, default LLM_API_KEY; optional for local servers) or, if that is unset, from the ``--env`` file.
It is loaded once, when the backend is constructed in pipeline.run (before any job starts), kept in the instance
attribute ``_key`` for the rest of the run and used only in the Authorization header.  No code in this package prints
it or writes it to an output file.
"""
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

# DeepSeek's OpenAI-compatible chat-completions endpoint; with the default backend, the only URL contacted.
URL = "https://api.deepseek.com/chat/completions"


def load_key(env_path=".env", name="DEEPSEEK_API_KEY"):
    """Return the API key called ``name``.

    Lookup order:
      1. the environment variable ``name``, if it is set and non-empty;
      2. the first line of ``env_path`` that starts with exactly ``name + "="`` (no leading spaces, no ``export``
         prefix, no spaces around ``=``; a UTF-8 byte-order mark at the start of the file would hide a key on the first
         line).  The value is everything after the first ``=``, with surrounding whitespace removed and then any
         leading/trailing single or double quote characters stripped.

    Raises FileNotFoundError when the variable is unset and ``env_path`` does not exist, RuntimeError when the file
    has no matching line.  Only called by DeepSeek.__init__; the key is returned, never printed.
    """
    if os.environ.get(name):
        return os.environ[name]
    for line in Path(env_path).read_text(encoding="utf-8").splitlines():
        if line.startswith(name + "="):
            return line.split("=", 1)[1].strip().strip("\"'")
    raise RuntimeError("%s not found" % name)


class _ChatCompletions:
    """Shared HTTPS client for OpenAI-style chat-completions endpoints (subclasses set ``name``, ``url`` and
    ``_extra``).

    pipeline.run creates one instance per run and shares it between all worker threads; ``complete`` keeps no
    per-call state on the instance, so concurrent calls do not interfere.  The request carries no sampling seed, so
    LLM output is not reproducible between runs even with the same --seed.
    """
    name = "chat"
    # Sampling at temperature 0.7 without a seed: a retry can give a different reply.
    deterministic = False
    url = URL
    _key = ""

    def _extra(self, payload):
        """Backend-specific additions to the request payload (none by default)."""

    def complete(self, messages):
        """POST ``messages`` to ``self.url`` and return ``(content, usage)``.

        PRIVACY BOUNDARY: ``messages`` (system prompt + user prompt with the synthetic facts and the style sentence) is
        the payload that crosses to the LLM here.

        The request asks for ``response_format = {"type": "json_object"}`` (unless ``json_mode`` is False) so the model
        answers with a JSON object; ``content`` is returned unparsed (pipeline._work strips code fences, parses and
        validates it).  ``content`` can be None when the API returns ``"content": null``; it is passed through as is and
        pipeline._work treats it like any unparsable reply (another call, up to 3 per job; response hash None).
        ``usage`` is the API's usage dict, or {} if absent.

        Retries: at most 7 attempts.  HTTP 429/500/502/503/504 and network-level failures (URLError, TimeoutError,
        ConnectionError) are retried after sleeping 2, 4, 8, 16, 32 and 60 s (``min(60, 2 ** attempt * 2)``, about
        2 min in total, plus up to 180 s of timeout per attempt); the 7th failure is raised.  Any other HTTP status
        (e.g. 400, 401, 402) raises RuntimeError("<Backend> HTTP <code>") at once; ``from None`` drops the original
        exception, so the response body is neither chained nor printed.  Other errors are not retried and propagate
        to pipeline.work, which records status "error": a body that is not JSON (json.JSONDecodeError), a JSON body
        without ``choices`` (KeyError/IndexError), a truncated body (http.client.IncompleteRead), etc.
        The response object returned by urlopen is not closed explicitly; it is released when garbage-collected.
        """
        payload = {"model": self.model, "messages": messages, "temperature": self.temperature, "max_tokens": self.max_tokens}
        if getattr(self, "json_mode", True):
            payload["response_format"] = {"type": "json_object"}
        self._extra(payload)
        # Serialised once with json.dumps' default ensure_ascii=True (non-ASCII text is sent as \u escapes); the same
        # bytes are re-sent on every retry.
        body = json.dumps(payload).encode()
        headers = {"Content-Type": "application/json"}
        if self._key:  # the key only ever appears in this header (local servers may need none)
            headers["Authorization"] = "Bearer " + self._key
        label = type(self).__name__
        for attempt in range(7):
            req = urllib.request.Request(self.url, body, headers)  # a new Request per attempt
            try:
                # 180 s socket timeout, applied to the connection and to each blocking read.
                data = json.load(urllib.request.urlopen(req, timeout=180))
                return data["choices"][0]["message"]["content"], data.get("usage", {})
            # HTTPError is a subclass of URLError, so it must be caught first to get the status-code handling.
            except urllib.error.HTTPError as e:
                # Rate limit and transient server errors: back off and retry, except on the last attempt.
                if e.code in (429, 500, 502, 503, 504) and attempt < 6:
                    time.sleep(min(60, 2 ** attempt * 2))
                    continue
                raise RuntimeError("%s HTTP %s" % (label, e.code)) from None
            # DNS/connection failures (URLError), read timeouts (TimeoutError, which socket.timeout aliases) and
            # dropped connections (ConnectionError, e.g. http.client.RemoteDisconnected).
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                if attempt < 6:
                    time.sleep(min(60, 2 ** attempt * 2))
                    continue
                raise


class DeepSeek(_ChatCompletions):
    """HTTPS client for the DeepSeek chat-completions API (the backend used for the versioned reports).

    temperature, max_tokens and thinking are not exposed on the command line, so the defaults below are what every
    run uses.  The request is the same as in release 1.0.0: model, messages, temperature, max_tokens,
    response_format and, unless ``thinking``, ``"thinking": {"type": "disabled"}``.
    """
    name = "deepseek"

    def __init__(self, model="deepseek-flash", env_path=".env", temperature=0.7, max_tokens=3000, thinking=False):
        """Store the request parameters and load the API key immediately (a missing key aborts the run before any
        job is planned)."""
        self.model, self.temperature, self.max_tokens, self.thinking = model, temperature, max_tokens, thinking
        self.url = URL
        self._key = load_key(env_path)

    def _extra(self, payload):
        if not self.thinking:  # reasoning is unnecessary here and can exhaust max_tokens, returning empty content
            payload["thinking"] = {"type": "disabled"}


class OpenAICompatible(_ChatCompletions):
    """Any OpenAI-compatible chat-completions server: OpenAI, a cloud gateway or a local vLLM / Ollama / llama.cpp /
    LM Studio server.

    base_url: the API root, e.g. ``https://api.openai.com/v1`` or ``http://localhost:11434/v1`` (``/chat/completions``
    is appended unless the URL already ends with it).  key_env: name of the variable holding the key (looked up in the
    environment, then in ``env_path``); when it is not found and ``key_required`` is False the request is sent
    without an Authorization header, which is what local servers expect.  json_mode: send ``response_format`` (turn
    it off for servers that reject it; the prompt already asks for a JSON object).
    """
    name = "openai"

    def __init__(self, model, base_url, env_path=".env", key_env="LLM_API_KEY", key_required=False, json_mode=True,
                 temperature=0.7, max_tokens=3000):
        if not model:
            raise ValueError("--backend openai needs --model")
        if not base_url:
            raise ValueError("--backend openai needs --base-url")
        base = base_url.rstrip("/")
        self.url = base if base.endswith("/chat/completions") else base + "/chat/completions"
        self.model, self.temperature, self.max_tokens, self.json_mode = model, temperature, max_tokens, json_mode
        try:
            self._key = load_key(env_path, key_env)
        except (FileNotFoundError, RuntimeError):
            if key_required:
                raise
            self._key = ""


class Mock:
    """Offline backend for tests/dry runs: deterministic text built from the facts only.

    No network access and no randomness: the same prompt always gives the same reply, so mock runs are reproducible
    and an audit rejection would be reproduced by every retry (hence ``deterministic`` and no extra --passes).  The
    reply is shaped like a real one (a JSON object keyed by section_id), so the whole pipeline, audit included, runs
    unchanged.
    """
    name = "mock"
    model = "mock"
    deterministic = True

    def complete(self, messages):
        """Return ``(json_text, {})`` with one identical body per section key.

        The user message from prompts.build_messages is parsed back by its literal markers: the fact sheet is the JSON
        after "Hechos (JSON):\\n" (it runs to the end of the message), and the section keys are taken from the lines
        that start with "- " and contain ":" (the "- KEY: description" list; the one-line facts JSON starts with "{",
        so it is never picked up).  The body is "<codigo> <descripcion>." of diagnostico_principal, or of
        diagnostico_clinico for IR_IMAGE / IA_INTR.  IA_VAL_INI names its diagnosis diagnostico_orientacion, which is
        not looked up, so its body is " sin diagnóstico.".  " Exitus durante el ingreso." is appended when
        episodio.exitus is true (only IA_ALTA facts carry it), which satisfies the audit's death rule.
        """
        user = messages[-1]["content"]
        # Everything after the marker is the facts JSON (prompts.build_messages puts it last).
        facts = json.loads(user[user.index("Hechos (JSON):\n") + len("Hechos (JSON):\n"):])
        # "- MOTIV_CONS: motivo de ingreso" -> "MOTIV_CONS" (text before the first colon).
        keys = [ln[2:].split(":")[0] for ln in user.splitlines() if ln.startswith("- ") and ":" in ln]
        dx = facts.get("diagnostico_principal") or facts.get("diagnostico_clinico") or {}
        body = "%s %s." % (dx.get("codigo", ""), dx.get("descripcion", "sin diagnóstico"))
        if facts.get("episodio", {}).get("exitus"):
            body += " Exitus durante el ingreso."
        return json.dumps({k: body for k in keys}, ensure_ascii=False), {}
