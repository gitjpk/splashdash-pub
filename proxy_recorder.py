"""Proxy-enregistreur local pour Splash (127.0.0.1:8071 -> 127.0.0.1:8070).

Relais transparent (streaming SSE chunk par chunk, copie des en-têtes, les deux
dialectes Anthropic Messages et OpenAI Chat + /v1/completions et /v1/responses)
qui enregistre par requête d'inférence : ts_start/ts_end, endpoint, modèle,
prompt_tokens/completion_tokens (usage du protocole), ttft (temps au premier
chunk SSE), durée totale, tokens/s, stop_reason, prompt/réponse tronqués
(200 Ko max), user-agent. Les lignes sont écrites dans la table `requests` de
~/.splashdash/history.db et fusionnées avec celles reconstruites depuis
~/Library/Logs/Splash/server.log (voir store.record_request).

Le proxy est optionnel : les clients pointent simplement leur base_url sur
http://127.0.0.1:8071 (la clé API Splash transite inchangée). Sans proxy,
l'historique continue d'être alimenté par le log (sans prompt/réponse ni
stop_reason réel).

Variables d'environnement : SPLASHDASH_PROXY_HOST (127.0.0.1),
SPLASHDASH_PROXY_PORT (8071), SPLASHDASH_UPSTREAM_HOST (127.0.0.1),
SPLASHDASH_UPSTREAM_PORT (8070), SPLASHDASH_PROXY_MAX_CONCURRENT (16,
borne de connexions simultanées, 1–64, au-delà → 503).
"""

import http.client
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import store

LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = 8071
UPSTREAM_HOST = "127.0.0.1"
UPSTREAM_PORT = 8070
UPSTREAM_HEADER_TIMEOUT = 120.0   # connect + en-têtes de réponse
UPSTREAM_CHUNK_TIMEOUT = 120.0    # inactivité max entre deux chunks (pas global)
UPSTREAM_TIMEOUT = UPSTREAM_HEADER_TIMEOUT  # alias rétro-compat
MAX_CONCURRENT = 16               # connexions simultanées max (→ 503 au-delà)

MAX_TEXT_BYTES = 200 * 1024        # prompt / réponse stockés : 200 Ko max chacun
# Corps entrant : lu en entier puis relayé (pas de relais par flux). 32 Mo couvre
# de très gros contextes ; au-delà, 413 avant tout relais vers Splash.
MAX_REQUEST_BODY = 32 * 1024 * 1024
# Réponses non-stream mémorisées pour parsing : au-delà de 8 Mo, relais
# transparent sans accumulation (l'enregistrement garde le statut, pas l'usage).
MAX_JSON_PARSE = 8 * 1024 * 1024

RECORD_PATHS = {
    "/v1/messages": "anthropic_messages",
    "/v1/chat/completions": "openai_chat",
    "/v1/completions": "openai_completions",
    "/v1/responses": "openai_responses",
}

_HOP_BY_HOP = frozenset((
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade",
))

_STATS_LOCK = threading.Lock()
_STATS = {
    "recorded": 0,
    "errors": 0,
    "last_error": None,
    "last_record_ts": None,
    "started_at": None,
    "port": LISTEN_PORT,
    "upstream": "http://%s:%d" % (UPSTREAM_HOST, UPSTREAM_PORT),
}
_SERVER = None


# ---------- troncature / formatage des textes ----------

def truncate_text(text, max_bytes=MAX_TEXT_BYTES):
    """Tronque un texte pour que sa taille UTF-8 stockée ne dépasse pas max_bytes."""
    if not text:
        return ""
    data = text.encode("utf-8", "replace")
    if len(data) <= max_bytes:
        return text
    marker = "\n[... tronqué à %d Ko]" % (max_bytes // 1024)
    budget = max_bytes - len(marker.encode("utf-8"))
    if budget <= 0:
        return ""
    return data[:budget].decode("utf-8", "ignore") + marker


def _content_to_text(content):
    """Texte lisible d'un champ content (str, liste de blocs Anthropic/OpenAI)."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
                continue
            if not isinstance(block, dict):
                parts.append(str(block))
                continue
            btype = block.get("type")
            if btype in (None, "text", "input_text", "output_text") and "text" in block:
                parts.append(str(block.get("text") or ""))
            elif btype == "thinking":
                parts.append(str(block.get("thinking") or ""))
            elif btype == "image" or btype == "image_url":
                parts.append("[image]")
            elif btype == "tool_use":
                parts.append("[tool_use %s %s]" % (
                    block.get("name"), json.dumps(block.get("input"), ensure_ascii=False)))
            elif btype == "tool_result":
                parts.append("[tool_result] " + _content_to_text(block.get("content")))
            else:
                parts.append(json.dumps(block, ensure_ascii=False))
        return "\n".join(p for p in parts if p)
    if isinstance(content, dict):
        return json.dumps(content, ensure_ascii=False)
    return str(content)


def _format_anthropic_prompt(data):
    lines = []
    system = data.get("system")
    if system:
        lines.append("system: " + _content_to_text(system))
    for msg in data.get("messages") or []:
        if isinstance(msg, dict):
            lines.append("%s: %s" % (msg.get("role", "?"), _content_to_text(msg.get("content"))))
    return "\n".join(lines)


def _format_openai_messages(messages):
    lines = []
    for msg in messages or []:
        if isinstance(msg, dict):
            lines.append("%s: %s" % (msg.get("role", "?"), _content_to_text(msg.get("content"))))
    return "\n".join(lines)


def _format_responses_input(data):
    lines = []
    instructions = data.get("instructions")
    if instructions:
        lines.append("system: " + _content_to_text(instructions))
    inp = data.get("input")
    if isinstance(inp, str):
        lines.append("user: " + inp)
    elif isinstance(inp, list):
        for item in inp:
            if isinstance(item, str):
                lines.append(item)
            elif isinstance(item, dict):
                itype = item.get("type")
                if itype in (None, "message"):
                    lines.append("%s: %s" % (item.get("role", "user"),
                                             _content_to_text(item.get("content"))))
                elif itype == "function_call_output":
                    lines.append("[tool_result] " + _content_to_text(item.get("output")))
                else:
                    lines.append(json.dumps(item, ensure_ascii=False))
    return "\n".join(lines)


# ---------- enregistrement d'une requête ----------

class Record:
    """État parsé d'une requête relayée (requête + réponse, SSE ou JSON)."""

    def __init__(self, dialect, endpoint, user_agent):
        self.dialect = dialect
        self.endpoint = endpoint
        self.user_agent = user_agent
        self.ts_start = time.time()
        self.ts_end = None
        self.status = None
        self.model = None
        self.streamed = False
        self.prompt = ""
        self.prompt_tokens = None
        self.cached_tokens = None
        self.completion_tokens = None
        self.thinking_tokens = None
        self.thinking = None
        self.stop_reason = None
        self.error_code = None
        self.timings = {}
        self.first_token_ts = None
        self.client_gone = False
        self._text_parts = []
        self._reason_parts = []
        self._tool_parts = []
        self._text_chars = 0
        self._reason_chars = 0
        self._tool_chars = 0
        self._text_cap = MAX_TEXT_BYTES * 2   # chars (UTF-8 ≤ 4 octets) avant troncature finale
        self._sse_buf = b""
        self._sse_data = []
        self._sse_event = None
        self._error_raw = ""

    # ----- requête -----

    def prepare_from_request(self, body):
        try:
            data = json.loads(body.decode("utf-8"))
        except Exception:
            return
        if not isinstance(data, dict):
            return
        self.model = data.get("model") or self.model
        self.streamed = bool(data.get("stream"))
        if self.dialect == "anthropic_messages":
            self.prompt = _format_anthropic_prompt(data)
        elif self.dialect == "openai_chat":
            self.prompt = _format_openai_messages(data.get("messages"))
        elif self.dialect == "openai_completions":
            prompt = data.get("prompt")
            if isinstance(prompt, list):
                self.prompt = "\n".join(_content_to_text(p) for p in prompt)
            else:
                self.prompt = _content_to_text(prompt)
        elif self.dialect == "openai_responses":
            self.prompt = _format_responses_input(data)

    # ----- accumulation bornée du texte de réponse -----

    def _add_text(self, text):
        if not text:
            return
        room = self._text_cap - self._text_chars
        if room <= 0:
            return
        piece = text[:room]
        self._text_parts.append(piece)
        self._text_chars += len(piece)

    def _add_reason(self, text):
        if not text:
            return
        room = self._text_cap - self._reason_chars
        if room <= 0:
            return
        piece = text[:room]
        self._reason_parts.append(piece)
        self._reason_chars += len(piece)
        if not self.thinking:
            self.thinking = 1

    def _add_tool(self, text):
        if not text:
            return
        room = self._text_cap - self._tool_chars
        if room <= 0:
            return
        piece = text[:room]
        self._tool_parts.append(piece)
        self._tool_chars += len(piece)

    # ----- usage -----

    def _apply_anthropic_usage(self, usage):
        if not isinstance(usage, dict):
            return
        # Anthropic : input_tokens exclut les tokens lus/écrits dans le cache ;
        # le log Splash (`input`) et les autres lignes comptent le total.
        if "input_tokens" in usage or "cache_read_input_tokens" in usage \
                or "cache_creation_input_tokens" in usage:
            inp = usage.get("input_tokens") or 0
            cache_read = usage.get("cache_read_input_tokens") or 0
            cache_create = usage.get("cache_creation_input_tokens") or 0
            try:
                self.prompt_tokens = int(inp + cache_read + cache_create)
                self.cached_tokens = int(cache_read)
            except (TypeError, ValueError):
                pass
        out = usage.get("output_tokens")
        if out is not None:
            try:
                self.completion_tokens = int(out)
            except (TypeError, ValueError):
                pass
        details = usage.get("output_tokens_details")
        if isinstance(details, dict) and details.get("thinking_tokens") is not None:
            try:
                tk = int(details.get("thinking_tokens") or 0)
            except (TypeError, ValueError):
                tk = 0
            self.thinking_tokens = tk
            if tk > 0:
                self.thinking = 1

    def _apply_openai_usage(self, usage):
        if not isinstance(usage, dict):
            return
        for src, attr in (("prompt_tokens", "prompt_tokens"),
                          ("completion_tokens", "completion_tokens")):
            val = usage.get(src)
            if val is not None:
                try:
                    setattr(self, attr, int(val))
                except (TypeError, ValueError):
                    pass
        pdet = usage.get("prompt_tokens_details")
        if isinstance(pdet, dict) and pdet.get("cached_tokens") is not None:
            try:
                self.cached_tokens = int(pdet.get("cached_tokens") or 0)
            except (TypeError, ValueError):
                pass
        cdet = usage.get("completion_tokens_details")
        if isinstance(cdet, dict) and cdet.get("reasoning_tokens") is not None:
            try:
                rt = int(cdet.get("reasoning_tokens") or 0)
            except (TypeError, ValueError):
                rt = 0
            self.thinking_tokens = rt
            if rt > 0:
                self.thinking = 1

    def _apply_timings(self, timings):
        if not isinstance(timings, dict):
            return
        for key in ("prompt_n", "predicted_n", "cache_n", "prompt_ms",
                    "predicted_ms", "predicted_per_second", "prompt_per_second"):
            val = timings.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                self.timings[key] = val

    # ----- SSE incrémental -----

    def feed_stream_bytes(self, chunk):
        self._sse_buf += chunk
        if len(self._sse_buf) > 1024 * 1024:
            # Ligne SSE sans \n borne : on abandonne le fragment (jamais d'explosion memoire).
            self._sse_buf = b""
            self._sse_data = []
        while True:
            idx = self._sse_buf.find(b"\n")
            if idx < 0:
                break
            line = self._sse_buf[:idx]
            self._sse_buf = self._sse_buf[idx + 1:]
            if line.endswith(b"\r"):
                line = line[:-1]
            self._on_sse_line(line.decode("utf-8", "replace"))

    def _on_sse_line(self, line):
        if line == "":
            self._flush_sse_event()
            return
        if line.startswith(":"):
            return
        if line.startswith("event:"):
            self._sse_event = line[len("event:"):].strip()
        elif line.startswith("data:"):
            val = line[len("data:"):]
            if val.startswith(" "):
                val = val[1:]
            self._sse_data.append(val)

    def _flush_sse_event(self):
        if not self._sse_data:
            self._sse_event = None
            return
        payload = "\n".join(self._sse_data)
        self._sse_data = []
        self._sse_event = None
        if payload.strip() == "[DONE]":
            return
        try:
            obj = json.loads(payload)
        except Exception:
            return
        if isinstance(obj, dict):
            self._dispatch_event(obj)

    def finish_stream(self):
        if self._sse_buf:
            line = self._sse_buf.decode("utf-8", "replace").rstrip("\r")
            self._sse_buf = b""
            self._on_sse_line(line)
        self._flush_sse_event()

    def _dispatch_event(self, obj):
        if self.dialect == "anthropic_messages":
            self._on_anthropic_event(obj)
        elif self.dialect in ("openai_chat", "openai_completions"):
            self._on_openai_chunk(obj)
        elif self.dialect == "openai_responses":
            self._on_responses_event(obj)

    # ----- Anthropic Messages -----

    def _on_anthropic_event(self, obj):
        etype = obj.get("type")
        if etype == "message_start":
            msg = obj.get("message") or {}
            if not self.model:
                self.model = msg.get("model")
            self._apply_anthropic_usage(msg.get("usage"))
        elif etype == "content_block_start":
            block = obj.get("content_block") or {}
            if block.get("type") == "text" and block.get("text"):
                self._add_text(block.get("text"))
            elif block.get("type") == "thinking" and block.get("thinking"):
                self._add_reason(block.get("thinking"))
            elif block.get("type") == "tool_use":
                self._add_text("[tool_use %s " % (block.get("name") or "?"))
        elif etype == "content_block_delta":
            delta = obj.get("delta") or {}
            dtype = delta.get("type")
            if dtype == "text_delta":
                self._add_text(delta.get("text") or "")
            elif dtype == "thinking_delta":
                self._add_reason(delta.get("thinking") or "")
            elif dtype == "input_json_delta":
                self._add_tool(delta.get("partial_json") or "")
        elif etype == "message_delta":
            delta = obj.get("delta") or {}
            if delta.get("stop_reason"):
                self.stop_reason = delta.get("stop_reason")
            self._apply_anthropic_usage(obj.get("usage"))
            self._apply_timings(obj.get("timings"))
        elif etype == "error":
            err = obj.get("error") or {}
            self.error_code = err.get("type") or err.get("code") or "error"
            self.stop_reason = "error"

    # ----- OpenAI Chat / Completions -----

    def _on_openai_chunk(self, obj):
        if obj.get("error"):
            err = obj.get("error") or {}
            self.error_code = err.get("code") or err.get("type") or "error"
            self.stop_reason = "error"
        if not self.model and obj.get("model"):
            self.model = obj.get("model")
        if obj.get("usage"):
            self._apply_openai_usage(obj.get("usage"))
        self._apply_timings(obj.get("timings"))
        for choice in obj.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            if self.dialect == "openai_chat":
                delta = choice.get("delta") or {}
                content = delta.get("content")
                if content:
                    self._add_text(_content_to_text(content))
                reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                if reasoning:
                    self._add_reason(str(reasoning))
                for call in delta.get("tool_calls") or []:
                    try:
                        self._add_tool(json.dumps(call, ensure_ascii=False))
                    except Exception:
                        pass
            else:
                text = choice.get("text")
                if text:
                    self._add_text(str(text))
            if choice.get("finish_reason"):
                self.stop_reason = choice.get("finish_reason")

    # ----- OpenAI Responses -----

    def _on_responses_event(self, obj):
        etype = obj.get("type")
        if etype in ("response.output_text.delta", "response.text.delta"):
            delta = obj.get("delta")
            if isinstance(delta, str):
                self._add_text(delta)
        elif etype in ("response.reasoning_summary_text.delta", "response.reasoning.delta"):
            delta = obj.get("delta")
            if isinstance(delta, str):
                self._add_reason(delta)
        elif etype in ("response.completed", "response.incomplete"):
            resp = obj.get("response") or {}
            self._on_responses_object(resp, include_output=False)
            if etype == "response.incomplete" and not self.stop_reason:
                self.stop_reason = "incomplete"
        elif etype == "response.failed":
            resp = obj.get("response") or {}
            err = resp.get("error") or obj.get("error") or {}
            if isinstance(err, dict):
                self.error_code = err.get("code") or err.get("type") or "response_failed"
            self.stop_reason = "error"
        elif etype == "error":
            err = obj.get("error") or {}
            if isinstance(err, dict):
                self.error_code = err.get("code") or err.get("type") or "error"
            self.stop_reason = "error"

    def _on_responses_object(self, resp, include_output):
        if not isinstance(resp, dict):
            return
        if not self.model:
            self.model = resp.get("model")
        usage = resp.get("usage")
        if isinstance(usage, dict):
            if usage.get("input_tokens") is not None:
                try:
                    self.prompt_tokens = int(usage["input_tokens"])
                except (TypeError, ValueError):
                    pass
            if usage.get("output_tokens") is not None:
                try:
                    self.completion_tokens = int(usage["output_tokens"])
                except (TypeError, ValueError):
                    pass
            idet = usage.get("input_tokens_details")
            if isinstance(idet, dict) and idet.get("cached_tokens") is not None:
                try:
                    self.cached_tokens = int(idet.get("cached_tokens") or 0)
                except (TypeError, ValueError):
                    pass
            odet = usage.get("output_tokens_details")
            if isinstance(odet, dict) and odet.get("reasoning_tokens") is not None:
                try:
                    rt = int(odet.get("reasoning_tokens") or 0)
                except (TypeError, ValueError):
                    rt = 0
                self.thinking_tokens = rt
                if rt > 0:
                    self.thinking = 1
        status = resp.get("status")
        if status == "incomplete":
            details = resp.get("incomplete_details") or {}
            self.stop_reason = details.get("reason") or "incomplete"
        elif status == "failed":
            err = resp.get("error") or {}
            if isinstance(err, dict):
                self.error_code = err.get("code") or err.get("type") or "error"
            self.stop_reason = "error"
        elif status and not self.stop_reason:
            self.stop_reason = "stop" if status == "completed" else status
        if include_output:
            for item in resp.get("output") or []:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "message":
                    for part in item.get("content") or []:
                        if isinstance(part, dict) and part.get("type") in ("output_text", "text"):
                            self._add_text(part.get("text") or "")
                elif item.get("type") == "reasoning":
                    for summary in item.get("summary") or []:
                        if isinstance(summary, dict) and summary.get("text"):
                            self._add_reason(summary.get("text"))

    # ----- réponse non-stream (JSON) / erreurs -----

    def finish_json(self, status, raw_bytes):
        self.status = status
        text = raw_bytes.decode("utf-8", "replace") if raw_bytes else ""
        if status >= 400:
            self.stop_reason = "error"
            self._error_raw = text
            self._parse_error_payload(text, status)
            return
        if not text:
            return
        try:
            obj = json.loads(text)
        except Exception:
            return
        if not isinstance(obj, dict):
            return
        self._apply_timings(obj.get("timings"))
        if obj.get("error") and not obj.get("choices") and obj.get("type") != "message":
            err = obj.get("error")
            if isinstance(err, dict):
                self.error_code = err.get("code") or err.get("type") or "error"
            self.stop_reason = "error"
            return
        if self.dialect == "anthropic_messages":
            if not self.model:
                self.model = obj.get("model")
            self.stop_reason = obj.get("stop_reason") or self.stop_reason
            self._apply_anthropic_usage(obj.get("usage"))
            for block in obj.get("content") or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text":
                    self._add_text(block.get("text") or "")
                elif block.get("type") == "thinking":
                    self._add_reason(block.get("thinking") or "")
                elif block.get("type") == "tool_use":
                    self._add_text("[tool_use %s %s]" % (
                        block.get("name"),
                        json.dumps(block.get("input"), ensure_ascii=False)))
        elif self.dialect == "openai_chat":
            if not self.model:
                self.model = obj.get("model")
            self._apply_openai_usage(obj.get("usage") or {})
            for choice in obj.get("choices") or []:
                if not isinstance(choice, dict):
                    continue
                msg = choice.get("message") or {}
                if msg.get("content"):
                    self._add_text(_content_to_text(msg.get("content")))
                reasoning = msg.get("reasoning_content") or msg.get("reasoning")
                if reasoning:
                    self._add_reason(str(reasoning))
                for call in msg.get("tool_calls") or []:
                    try:
                        self._add_tool(json.dumps(call, ensure_ascii=False))
                    except Exception:
                        pass
                if choice.get("finish_reason"):
                    self.stop_reason = choice.get("finish_reason")
        elif self.dialect == "openai_completions":
            if not self.model:
                self.model = obj.get("model")
            self._apply_openai_usage(obj.get("usage") or {})
            for choice in obj.get("choices") or []:
                if not isinstance(choice, dict):
                    continue
                if choice.get("text"):
                    self._add_text(str(choice.get("text")))
                if choice.get("finish_reason"):
                    self.stop_reason = choice.get("finish_reason")
        elif self.dialect == "openai_responses":
            self._on_responses_object(obj, include_output=True)

    def _parse_error_payload(self, text, status):
        try:
            obj = json.loads(text)
        except Exception:
            self.error_code = "http_%d" % status
            return
        if not isinstance(obj, dict):
            self.error_code = "http_%d" % status
            return
        err = obj.get("error")
        if isinstance(err, dict):
            self.error_code = err.get("code") or err.get("type") or ("http_%d" % status)
        elif isinstance(err, str):
            self.error_code = err
        else:
            self.error_code = obj.get("type") or ("http_%d" % status)

    # ----- finalisation -----

    def finalize(self, ts_end=None):
        self.ts_end = ts_end or time.time()
        # Usages manquants (ex. stream OpenAI sans stream_options.include_usage) :
        # Splash place prompt_n/predicted_n/cache_n dans `timings`.
        if self.prompt_tokens is None and self.timings.get("prompt_n") is not None:
            self.prompt_tokens = int(self.timings["prompt_n"])
        if self.completion_tokens is None and self.timings.get("predicted_n") is not None:
            self.completion_tokens = int(self.timings["predicted_n"])
        if self.cached_tokens is None and self.timings.get("cache_n") is not None:
            self.cached_tokens = int(self.timings["cache_n"])
        if self.thinking_tokens is None:
            self.thinking_tokens = None

    def to_row(self):
        total = max(0.0, (self.ts_end or time.time()) - self.ts_start)
        ttft = None
        if self.first_token_ts is not None:
            ttft = max(0.0, self.first_token_ts - self.ts_start)
        elif self.timings.get("prompt_ms") is not None:
            ttft = max(0.0, float(self.timings["prompt_ms"]) / 1000.0)

        tps = None
        if self.completion_tokens and self.completion_tokens > 0:
            if self.first_token_ts is not None:
                decode = max(1e-6, (self.ts_end or time.time()) - self.first_token_ts)
            elif ttft is not None:
                decode = max(1e-6, total - ttft)
            else:
                decode = max(1e-6, total)
            tps = self.completion_tokens / decode
        elif self.timings.get("predicted_per_second") is not None:
            tps = float(self.timings["predicted_per_second"])

        text = "".join(self._text_parts)
        reasoning = "".join(self._reason_parts)
        tool = "".join(self._tool_parts)
        if tool:
            text = (text + "\n" if text else "") + "[tool_use] " + tool
        if reasoning:
            response = "[thinking]\n" + reasoning + ("\n\n" + text if text else "")
        else:
            response = text
        if self.status is not None and self.status >= 400 and self._error_raw:
            response = self._error_raw

        stop_reason = self.stop_reason
        if stop_reason is None:
            if self.status is not None and self.status >= 400:
                stop_reason = "error"
            elif self.client_gone:
                stop_reason = "cancelled"

        total_tokens = None
        if self.prompt_tokens is not None and self.completion_tokens is not None:
            total_tokens = int(self.prompt_tokens + self.completion_tokens)

        return {
            "line_no": None,
            "gen": None,
            "request_id": None,
            "ts_start": round(self.ts_start, 3),
            "ts_end": round(self.ts_end or self.ts_start, 3),
            "model": self.model,
            "prompt": truncate_text(self.prompt),
            "response": truncate_text(response),
            "prompt_tokens": self.prompt_tokens,
            "cached_tokens": self.cached_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": total_tokens,
            "ttft_sec": round(ttft, 4) if ttft is not None else None,
            "ttft_ms": round(ttft * 1000.0, 3) if ttft is not None else None,
            "ttft_parts": None,
            "total_time_sec": round(total, 4),
            "tokens_per_second": round(tps, 2) if tps is not None else None,
            "tokens_per_cycle": None,
            "stop_reason": stop_reason,
            "error_code": self.error_code,
            "effort": None,
            "thinking": self.thinking,
            "reuse_reason": None,
            "tools_count": None,
            "tools_sig": None,
            "dialect": self.dialect,
            "source": "proxy",
            "endpoint": self.endpoint,
            "user_agent": self.user_agent,
            "http_status": self.status,
            "streamed": 1 if self.streamed else 0,
            "thinking_tokens": self.thinking_tokens,
        }


def _record(rec, error=None):
    """Écrit la requête dans SQLite (jamais d'exception vers le chemin HTTP)."""
    try:
        row = rec.to_row()
        if error:
            row["stop_reason"] = "error"
            row["error_code"] = error
            row["response"] = ""
        store.record_request(row)
        with _STATS_LOCK:
            _STATS["recorded"] += 1
            _STATS["last_record_ts"] = round(time.time(), 3)
    except Exception as exc:
        with _STATS_LOCK:
            _STATS["errors"] += 1
            _STATS["last_error"] = "record: %s" % exc


class _TooLarge(Exception):
    pass


def _read_chunked(rfile):
    chunks = []
    total = 0
    while True:
        line = rfile.readline(65536)
        if not line:
            break
        try:
            size = int(line.split(b";", 1)[0].strip(), 16)
        except ValueError:
            break
        if size < 0:
            break  # chunk-size malforme : ne pas lire jusqu'a EOF (read(-1))
        if size == 0:
            while True:
                trailer = rfile.readline(65536)
                if not trailer or trailer in (b"\r\n", b"\n"):
                    break
            break
        total += size
        if total > MAX_REQUEST_BODY:
            raise _TooLarge()
        chunks.append(rfile.read(size))
        rfile.read(2)  # CRLF de fin de chunk
    return b"".join(chunks)


class _ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "splashdash-proxy/1.0"

    def log_message(self, fmt, *args):
        pass  # pas de bruit dans /tmp/splashdash.log

    def do_GET(self):
        self._proxy()

    def do_POST(self):
        self._proxy()

    def do_PUT(self):
        self._proxy()

    def do_PATCH(self):
        self._proxy()

    def do_DELETE(self):
        self._proxy()

    def do_OPTIONS(self):
        self._proxy()

    def do_HEAD(self):
        self._proxy()

    # ---------- helpers ----------

    def _send_json(self, code, data):
        body = json.dumps(data).encode("utf-8")
        self.send_response_only(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            self.wfile.write(body)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _read_request_body(self):
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            return _read_chunked(self.rfile)
        cl = self.headers.get("Content-Length")
        if not cl:
            return b""
        try:
            length = int(cl)
        except ValueError:
            return b""
        if length <= 0:
            return b""
        if length > MAX_REQUEST_BODY:
            raise _TooLarge()
        return self.rfile.read(length)

    # ---------- relais ----------

    def _proxy(self):
        sem = getattr(self.server, "concurrency_sem", None)
        if sem is not None and not sem.acquire(blocking=False):
            self._send_json(503, {"error": {
                "message": "splashdash proxy: too many concurrent connections",
                "type": "proxy_error"}})
            return
        try:
            self._proxy_inner()
        finally:
            if sem is not None:
                sem.release()

    def _proxy_inner(self):
        parsed = urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        dialect = RECORD_PATHS.get(path)
        rec = Record(dialect, path, self.headers.get("User-Agent")) if dialect else None
        upstream_host = getattr(self.server, "upstream_host", UPSTREAM_HOST)
        upstream_port = getattr(self.server, "upstream_port", UPSTREAM_PORT)

        try:
            body = self._read_request_body()
        except _TooLarge:
            return self._send_json(413, {"error": {
                "message": "request body too large for splashdash proxy", "type": "proxy_error"}})
        except Exception:
            return self._send_json(400, {"error": {
                "message": "bad request body", "type": "proxy_error"}})

        if rec is not None:
            rec.prepare_from_request(body)

        headers = {}
        for name, value in self.headers.items():
            lname = name.lower()
            if lname in _HOP_BY_HOP or lname in ("host", "accept-encoding", "content-length"):
                continue
            headers[name] = value
        headers["Host"] = "%s:%d" % (upstream_host, upstream_port)
        headers["Accept-Encoding"] = "identity"

        conn = None
        try:
            conn = http.client.HTTPConnection(upstream_host, upstream_port,
                                              timeout=UPSTREAM_HEADER_TIMEOUT)
            send_body = body if body else (b"" if self.command in ("POST", "PUT", "PATCH") else None)
            conn.request(self.command, self.path, body=send_body, headers=headers)
            resp = conn.getresponse()
            # Au-delà des en-têtes : inactivité par chunk, pas de borne globale
            # (une génération longue mais régulière ne doit pas être coupée).
            conn.timeout = UPSTREAM_CHUNK_TIMEOUT
        except Exception as exc:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            if rec is not None:
                rec.ts_end = time.time()
                rec.finalize(rec.ts_end)
                _record(rec, error="upstream_unreachable")
            return self._send_json(502, {"error": {
                "message": "splashdash proxy: upstream unavailable (%s)" % exc,
                "type": "proxy_error"}})

        status = resp.status
        if rec is not None:
            rec.status = status

        content_type = (resp.getheader("Content-Type") or "").lower()
        sse_mode = bool(rec is not None and status < 400
                        and (rec.streamed or "text/event-stream" in content_type))

        # En-têtes de la réponse (copie, hop-by-hop filtrés).
        try:
            self.send_response_only(status, resp.reason)
            has_length = False
            for name, value in resp.getheaders():
                lname = name.lower()
                if lname in _HOP_BY_HOP:
                    continue
                if lname == "content-length":
                    has_length = True
                self.send_header(name, value)
            chunked_out = False
            if not has_length and self.command != "HEAD":
                self.send_header("Transfer-Encoding", "chunked")
                chunked_out = True
            self.send_header("Connection", "close")
            self.end_headers()
        except Exception:
            try:
                resp.close()
                conn.close()
            except Exception:
                pass
            if rec is not None:
                rec.ts_end = time.time()
                rec.finalize(rec.ts_end)
                _record(rec, error="client_write_failed")
            self.close_connection = True
            return
        self.close_connection = True

        nonstream_chunks = []
        nonstream_len = 0
        nonstream_dropped = False  # > MAX_JSON_PARSE : relais sans accumulation
        client_gone = False
        try:
            if self.command != "HEAD":
                while True:
                    chunk = resp.read1(65536)
                    if not chunk:
                        break
                    if rec is not None:
                        if sse_mode:
                            if rec.first_token_ts is None and chunk.strip():
                                rec.first_token_ts = time.time()
                            rec.feed_stream_bytes(chunk)
                        elif not nonstream_dropped:
                            if nonstream_len + len(chunk) <= MAX_JSON_PARSE:
                                nonstream_chunks.append(chunk)
                                nonstream_len += len(chunk)
                            else:
                                # Borne dépassée : jeter l'accumulation, relayer
                                # sans mémoriser (jamais > MAX_JSON_PARSE en RAM).
                                nonstream_chunks = []
                                nonstream_dropped = True
                    try:
                        if chunked_out:
                            self.wfile.write(b"%x\r\n" % len(chunk))
                            self.wfile.write(chunk)
                            self.wfile.write(b"\r\n")
                        else:
                            self.wfile.write(chunk)
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        client_gone = True
                        break
                if chunked_out and not client_gone:
                    try:
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        client_gone = True
        except Exception:
            client_gone = True
        finally:
            try:
                resp.close()
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass

        if rec is not None:
            rec.ts_end = time.time()
            rec.client_gone = client_gone
            raw = b"" if nonstream_dropped else b"".join(nonstream_chunks)
            if sse_mode:
                rec.finish_stream()
                if status >= 400:
                    rec.finish_json(status, raw)
            else:
                rec.finish_json(status, raw)
            rec.finalize(rec.ts_end)
            _record(rec)


class ProxyServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, upstream_host=UPSTREAM_HOST, upstream_port=UPSTREAM_PORT,
                 max_concurrent=None):
        ThreadingHTTPServer.__init__(self, addr, handler)
        self.upstream_host = upstream_host
        self.upstream_port = upstream_port
        if max_concurrent is None:
            try:
                max_concurrent = int(os.environ.get("SPLASHDASH_PROXY_MAX_CONCURRENT", MAX_CONCURRENT))
            except ValueError:
                max_concurrent = MAX_CONCURRENT
        self.max_concurrent = max(1, min(64, max_concurrent))
        self.concurrency_sem = threading.BoundedSemaphore(self.max_concurrent)


def start_proxy(host=None, port=None, upstream_host=None, upstream_port=None):
    """Démarre le proxy-enregistreur dans un thread daemon.

    Renvoie l'instance ProxyServer (None si le port est occupé ou erreur).
    """
    global _SERVER
    host = host or os.environ.get("SPLASHDASH_PROXY_HOST", LISTEN_HOST)
    port = int(port or os.environ.get("SPLASHDASH_PROXY_PORT", LISTEN_PORT))
    upstream_host = upstream_host or os.environ.get("SPLASHDASH_UPSTREAM_HOST", UPSTREAM_HOST)
    upstream_port = int(upstream_port or os.environ.get("SPLASHDASH_UPSTREAM_PORT", UPSTREAM_PORT))
    try:
        server = ProxyServer((host, port), _ProxyHandler,
                             upstream_host=upstream_host, upstream_port=upstream_port)
    except OSError as exc:
        with _STATS_LOCK:
            _STATS["errors"] += 1
            _STATS["last_error"] = "bind %s:%d: %s" % (host, port, exc)
        print("Warning: proxy-enregistreur non démarré sur %s:%d : %s" % (host, port, exc))
        return None
    thread = threading.Thread(target=server.serve_forever, daemon=True,
                              name="splashdash-proxy")
    thread.start()
    _SERVER = server
    with _STATS_LOCK:
        _STATS["started_at"] = round(time.time(), 3)
        _STATS["port"] = port
        _STATS["upstream"] = "http://%s:%d" % (upstream_host, upstream_port)
        _STATS["last_error"] = None
    return server


def stop_proxy():
    global _SERVER
    server = _SERVER
    _SERVER = None
    if server is not None:
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass


def state():
    """État du proxy (exposé dans /api/summary sous `proxy`)."""
    with _STATS_LOCK:
        data = dict(_STATS)
    data["listening"] = _SERVER is not None
    data["max_concurrent"] = getattr(_SERVER, "max_concurrent", MAX_CONCURRENT) if _SERVER else MAX_CONCURRENT
    data["max_request_body"] = MAX_REQUEST_BODY
    data["max_json_parse"] = MAX_JSON_PARSE
    data["upstream_header_timeout"] = UPSTREAM_HEADER_TIMEOUT
    data["upstream_chunk_timeout"] = UPSTREAM_CHUNK_TIMEOUT
    return data
