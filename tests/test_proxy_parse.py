import json, sys, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import proxy_recorder as pr

ANTHRO_SSE = (
    'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_1","type":"message",'
    '"role":"assistant","model":"meta-models/Muse-Glimmer-1.5-30B-GGUF:INT4-Q4_K","content":[],'
    '"stop_reason":null,"usage":{"input_tokens":34,"cache_read_input_tokens":128,"output_tokens":0}}}\n\n'
    'event: content_block_start\ndata: {"type":"content_block_start","index":0,'
    '"content_block":{"type":"text","text":""}}\n\n'
    'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,'
    '"delta":{"type":"text_delta","text":"Bon"}}\n\n'
    'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,'
    '"delta":{"type":"text_delta","text":"jour"}}\n\n'
    'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
    'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn",'
    '"stop_sequence":null},"usage":{"output_tokens":3,"output_tokens_details":{"thinking_tokens":0}},'
    '"timings":{"prompt_n":162,"prompt_ms":57.715,"predicted_n":3,"predicted_ms":24.79,'
    '"predicted_per_second":80.68,"cache_n":128}}\n\n'
    'event: message_stop\ndata: {"type":"message_stop"}\n\n'
).encode()

OPENAI_SSE = (
    'data: {"id":"chatcmpl-1","object":"chat.completion.chunk","model":"meta-models/Muse-Glimmer-1.5-30B-GGUF:INT4-Q4_K",'
    '"choices":[{"index":0,"delta":{"role":"assistant","content":""},"finish_reason":null}]}\n\n'
    'data: {"id":"chatcmpl-1","object":"chat.completion.chunk","model":"meta-models/Muse-Glimmer-1.5-30B-GGUF:INT4-Q4_K",'
    '"choices":[{"index":0,"delta":{"reasoning_content":"Dis"},"finish_reason":null}]}\n\n'
    'data: {"id":"chatcmpl-1","object":"chat.completion.chunk","model":"meta-models/Muse-Glimmer-1.5-30B-GGUF:INT4-Q4_K",'
    '"choices":[{"index":0,"delta":{"reasoning_content":" bonjour"},"finish_reason":null}]}\n\n'
    'data: {"id":"chatcmpl-1","object":"chat.completion.chunk","model":"meta-models/Muse-Glimmer-1.5-30B-GGUF:INT4-Q4_K",'
    '"choices":[{"index":0,"delta":{"content":"Salut"},"finish_reason":null}]}\n\n'
    'data: {"id":"chatcmpl-1","object":"chat.completion.chunk","model":"meta-models/Muse-Glimmer-1.5-30B-GGUF:INT4-Q4_K",'
    '"choices":[{"index":0,"delta":{},"finish_reason":"stop"}],'
    '"timings":{"prompt_n":159,"prompt_ms":27.76,"predicted_n":16,"predicted_ms":70.817,'
    '"predicted_per_second":211.81,"cache_n":128}}\n\n'
    'data: {"id":"chatcmpl-1","object":"chat.completion.chunk","choices":[],'
    '"usage":{"prompt_tokens":159,"completion_tokens":16,"total_tokens":175,'
    '"prompt_tokens_details":{"cached_tokens":128},"completion_tokens_details":{"reasoning_tokens":13}}}\n\n'
    'data: [DONE]\n\n'
).encode()

ANTHRO_JSON = json.dumps({
    "id": "msg_2", "type": "message", "role": "assistant",
    "model": "meta-models/Muse-Glimmer-1.5-30B-GGUF:INT4-Q4_K",
    "content": [{"type": "text", "text": "Salut"}], "stop_reason": "end_turn",
    "usage": {"input_tokens": 34, "cache_read_input_tokens": 128, "output_tokens": 3,
              "output_tokens_details": {"thinking_tokens": 0}},
    "timings": {"prompt_n": 162, "prompt_ms": 60.6, "predicted_n": 3, "predicted_ms": 25.0,
                "predicted_per_second": 79.82, "cache_n": 128},
}).encode()

OPENAI_JSON = json.dumps({
    "id": "chatcmpl-2", "object": "chat.completion",
    "model": "meta-models/Muse-Glimmer-1.5-30B-GGUF:INT4-Q4_K",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": None,
                                         "reasoning_content": "We need to answer."},
                 "finish_reason": "length"}],
    "usage": {"prompt_tokens": 159, "completion_tokens": 16, "total_tokens": 175,
              "prompt_tokens_details": {"cached_tokens": 128},
              "completion_tokens_details": {"reasoning_tokens": 13}},
    "timings": {"prompt_n": 159, "prompt_ms": 27.907, "predicted_n": 16, "predicted_ms": 71.235,
                "predicted_per_second": 210.57, "cache_n": 128},
}).encode()


def feed(rec, data, chunk_size=37):
    """Alimente le flux par morceaux arbitraires (coupe les lignes SSE)."""
    for i in range(0, len(data), chunk_size):
        rec.feed_stream_bytes(data[i:i + chunk_size])
    rec.finish_stream()


def check(cond, msg, row=None):
    if not cond:
        print("FAIL:", msg)
        if row:
            print(json.dumps(row, indent=2, ensure_ascii=False))
        sys.exit(1)


# --- 1) Anthropic Messages, stream SSE ---
rec = pr.Record("anthropic_messages", "/v1/messages", "test-ua/1.0")
rec.prepare_from_request(json.dumps({"model": "meta-models/Muse-Glimmer-1.5-30B-GGUF:INT4-Q4_K",
                                     "stream": True, "max_tokens": 16,
                                     "messages": [{"role": "user", "content": "Dis bonjour"}]}).encode())
time.sleep(0.01)
rec.first_token_ts = rec.ts_start + 0.0577
feed(rec, ANTHRO_SSE)
rec.status = 200
rec.finalize(rec.ts_start + 0.085)
r = rec.to_row()
check(r["dialect"] == "anthropic_messages" and r["endpoint"] == "/v1/messages", "dialect", r)
check(r["model"] == "meta-models/Muse-Glimmer-1.5-30B-GGUF:INT4-Q4_K", "model", r)
check(r["prompt"] == "user: Dis bonjour", "prompt: %r" % r["prompt"], r)
check(r["response"] == "Bonjour", "response: %r" % r["response"], r)
check(r["prompt_tokens"] == 162, "prompt_tokens=%s" % r["prompt_tokens"], r)  # 34 + 128 cache
check(r["cached_tokens"] == 128, "cached_tokens=%s" % r["cached_tokens"], r)
check(r["completion_tokens"] == 3, "completion_tokens=%s" % r["completion_tokens"], r)
check(r["total_tokens"] == 165, "total_tokens=%s" % r["total_tokens"], r)
check(r["stop_reason"] == "end_turn", "stop_reason=%s" % r["stop_reason"], r)
check(abs(r["ttft_sec"] - 0.0577) < 1e-3, "ttft=%s" % r["ttft_sec"], r)
check(abs(r["total_time_sec"] - 0.085) < 1e-3, "total=%s" % r["total_time_sec"], r)
check(r["tokens_per_second"] and r["tokens_per_second"] > 0, "tps=%s" % r["tokens_per_second"], r)
check(r["source"] == "proxy" and r["user_agent"] == "test-ua/1.0", "source/ua", r)
check(r["streamed"] == 1 and r["http_status"] == 200, "streamed/status", r)
print("OK 1 Anthropic stream:", r["prompt_tokens"], r["completion_tokens"], r["ttft_sec"],
      r["tokens_per_second"], r["stop_reason"], repr(r["response"]))

# --- 2) OpenAI Chat, stream SSE (usage + timings) ---
rec = pr.Record("openai_chat", "/v1/chat/completions", "openai-python/1.0")
rec.prepare_from_request(json.dumps({"model": "meta-models/Muse-Glimmer-1.5-30B-GGUF:INT4-Q4_K",
                                     "stream": True, "messages": [
                                         {"role": "system", "content": "Sois bref."},
                                         {"role": "user", "content": "Dis bonjour"}]}).encode())
rec.first_token_ts = rec.ts_start + 0.028
feed(rec, OPENAI_SSE, chunk_size=53)
rec.status = 200
rec.finalize(rec.ts_start + 0.099)
r = rec.to_row()
check(r["dialect"] == "openai_chat" and r["endpoint"] == "/v1/chat/completions", "dialect", r)
check(r["prompt"] == "system: Sois bref.\nuser: Dis bonjour", "prompt: %r" % r["prompt"], r)
check(r["response"].startswith("[thinking]\nDis bonjour") and r["response"].endswith("Salut"),
      "response: %r" % r["response"], r)
check(r["prompt_tokens"] == 159 and r["cached_tokens"] == 128, "prompt tokens", r)
check(r["completion_tokens"] == 16 and r["total_tokens"] == 175, "completion tokens", r)
check(r["stop_reason"] == "stop", "stop_reason=%s" % r["stop_reason"], r)
check(r["thinking"] == 1 and r["thinking_tokens"] == 13, "thinking=%s/%s" % (r["thinking"], r["thinking_tokens"]), r)
check(abs(r["ttft_sec"] - 0.028) < 1e-3, "ttft=%s" % r["ttft_sec"], r)
print("OK 2 OpenAI stream:", r["prompt_tokens"], r["completion_tokens"], r["ttft_sec"],
      r["tokens_per_second"], r["stop_reason"])

# --- 2b) OpenAI Chat stream SANS usage (fallback timings) ---
sse_no_usage = b"\n\n".join(line for line in OPENAI_SSE.split(b"\n\n") if b'"usage"' not in line)
rec = pr.Record("openai_chat", "/v1/chat/completions", "ua")
rec.prepare_from_request(b'{"model":"m","stream":true,"messages":[{"role":"user","content":"hi"}]}')
rec.first_token_ts = rec.ts_start + 0.03
feed(rec, sse_no_usage)
rec.status = 200
rec.finalize(rec.ts_start + 0.1)
r = rec.to_row()
check(r["prompt_tokens"] == 159 and r["completion_tokens"] == 16 and r["cached_tokens"] == 128,
      "fallback timings usage", r)
check(r["stop_reason"] == "stop", "stop_reason", r)
print("OK 2b OpenAI stream sans usage (fallback timings):", r["prompt_tokens"], r["completion_tokens"])

# --- 3) Anthropic Messages non-stream JSON ---
rec = pr.Record("anthropic_messages", "/v1/messages", "ua")
rec.prepare_from_request(b'{"model":"meta-models/Muse-Glimmer-1.5-30B-GGUF:INT4-Q4_K","messages":[{"role":"user","content":"Dis bonjour"}]}')
rec.finish_json(200, ANTHRO_JSON)
rec.finalize(rec.ts_start + 0.09)
r = rec.to_row()
check(r["prompt"] == "user: Dis bonjour" and r["response"] == "Salut", "texts", r)
check(r["prompt_tokens"] == 162 and r["completion_tokens"] == 3 and r["stop_reason"] == "end_turn", "usage", r)
check(abs(r["ttft_sec"] - 0.0606) < 1e-3, "ttft from timings.prompt_ms: %s" % r["ttft_sec"], r)
check(r["streamed"] == 0, "streamed", r)
print("OK 3 Anthropic non-stream:", r["prompt_tokens"], r["completion_tokens"], r["ttft_sec"], r["stop_reason"])

# --- 4) OpenAI Chat non-stream JSON ---
rec = pr.Record("openai_chat", "/v1/chat/completions", "ua")
rec.prepare_from_request(b'{"model":"meta-models/Muse-Glimmer-1.5-30B-GGUF:INT4-Q4_K","messages":[{"role":"user","content":"Dis bonjour"}]}')
rec.finish_json(200, OPENAI_JSON)
rec.finalize(rec.ts_start + 0.1)
r = rec.to_row()
check(r["response"].startswith("[thinking]\nWe need to answer."), "response: %r" % r["response"], r)
check(r["prompt_tokens"] == 159 and r["completion_tokens"] == 16, "usage", r)
check(r["stop_reason"] == "length", "stop_reason", r)
check(r["thinking_tokens"] == 13 and r["thinking"] == 1, "thinking", r)
check(abs(r["ttft_sec"] - 0.027907) < 1e-3, "ttft", r)
print("OK 4 OpenAI non-stream:", r["prompt_tokens"], r["completion_tokens"], r["ttft_sec"], r["stop_reason"])

# --- 5) erreurs HTTP (401 Anthropic / 404 OpenAI) ---
rec = pr.Record("anthropic_messages", "/v1/messages", "ua")
rec.prepare_from_request(b'{"model":"x","messages":[{"role":"user","content":"hi"}]}')
rec.finish_json(401, b'{"error":{"message":"invalid or missing API key","type":"invalid_request_error","code":"authentication_error"}}')
rec.finalize()
r = rec.to_row()
check(r["stop_reason"] == "error" and r["error_code"] == "authentication_error", "err", r)
check(r["http_status"] == 401 and r["response"].startswith('{"error"'), "err body", r)
print("OK 5 erreur 401:", r["stop_reason"], r["error_code"], r["http_status"])

rec = pr.Record("openai_chat", "/v1/chat/completions", "ua")
rec.prepare_from_request(b'{"model":"x","messages":[{"role":"user","content":"hi"}]}')
rec.finish_json(404, b'{"error":{"message":"model x not found","type":"invalid_request_error","code":"model_not_found"}}')
rec.finalize()
r = rec.to_row()
check(r["stop_reason"] == "error" and r["error_code"] == "model_not_found" and r["http_status"] == 404, "err404", r)
print("OK 5b erreur 404:", r["stop_reason"], r["error_code"], r["http_status"])

# --- 6) troncature 200 Ko ---
big = "x" * (300 * 1024)
rec = pr.Record("anthropic_messages", "/v1/messages", "ua")
rec.prepare_from_request(json.dumps({"model": "m", "messages": [{"role": "user", "content": big}]}).encode())
rec.finish_json(200, json.dumps({"model": "m", "stop_reason": "end_turn",
                                 "content": [{"type": "text", "text": big}],
                                 "usage": {"input_tokens": 10, "output_tokens": 20}}).encode())
rec.finalize()
r = rec.to_row()
check(len(r["prompt"].encode()) <= 200 * 1024 and len(r["response"].encode()) <= 200 * 1024,
      "taille tronquée: %d/%d" % (len(r["prompt"].encode()), len(r["response"].encode())))
check(r["prompt"].endswith("tronqué à 200 Ko]"), "marqueur troncature", r)
print("OK 6 troncature 200 Ko:", len(r["prompt"].encode()), len(r["response"].encode()))

# --- 7) annulation client (flux interrompu avant la fin) ---
rec = pr.Record("anthropic_messages", "/v1/messages", "ua")
rec.prepare_from_request(b'{"model":"m","stream":true,"messages":[{"role":"user","content":"hi"}]}')
feed(rec, ANTHRO_SSE[:300])
rec.status = 200
rec.client_gone = True
rec.finalize()
r = rec.to_row()
check(r["stop_reason"] == "cancelled", "cancelled: %s" % r["stop_reason"], r)
print("OK 7 annulation client:", r["stop_reason"], repr(r["response"]))

print("ALL PROXY PARSE TESTS PASSED")
