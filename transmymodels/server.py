"""Local OpenAI-compatible proxy that routes to configured upstreams.

Key lifecycle:
  - Each request picks an enabled upstream key (weighted random).
  - If the upstream answers 401/403 for a key, that key is marked disabled and
    the request is retried on another enabled key (immediate failover).
  - A background task re-enables all disabled keys every hour so they get
    retried automatically.
"""
from __future__ import annotations

import asyncio
import datetime as _dt
import json
import random
import sys
import time
from threading import Lock
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from .config import ApiKey, Config, ModelMapping, Upstream, load_config, CONFIG_DIR


app = FastAPI(title="transmymodels", docs_url=None, redoc_url=None, openapi_url=None)

HTTP_TIMEOUT = httpx.Timeout(connect=6.0, read=300.0, write=60.0, pool=10.0)

# Shared keep-alive pool per upstream base_url. Reusing one AsyncClient across
# requests avoids a fresh TCP+TLS handshake on every call (the edge resets a
# small share of brand-new handshakes, which previously showed up as intermittent
# ConnectError / SSL-EOF and ultimately 502s after key rotation was exhausted).
CLIENT_LIMITS = httpx.Limits(
    max_connections=32, max_keepalive_connections=16, keepalive_expiry=30.0
)

# Status codes that mean "this key is bad" (not upstream outage, not rate limit).
# 402 = Payment Required: key is out of balance / quota.
KEY_BAD_STATUS = {401, 402, 403}

# Some upstream resources behind the same model slug intermittently claim that
# function calling is unsupported. Retry that exact capability-shaped 400 on
# another configured key before returning it to the client.
FUNCTION_CALLING_UNSUPPORTED = b"does not support function calling"

# ---------- usage metering & pricing ----------
# Rates are CNY per 1,000,000 tokens.
# Peak: Mon-Fri 09:00-12:00 and 14:00-18:00. Every other window (weekends,
# weekday nights, midday 12:00-14:00) is off-peak at half the peak price.
RATES_PEAK = {"input": 2.0, "output": 8.0, "cached": 0.04}
RATES_OFFPEAK = {"input": 1.0, "output": 4.0, "cached": 0.02}
USAGE_PATH = CONFIG_DIR / "usage.json"
DIAG_PATH = CONFIG_DIR / "usage_diag.jsonl"

_usage_lock = Lock()

# ANSI palette for the console usage block; colors are stripped when output
# is redirected to a file or otherwise not a TTY.
_ANSI = {
    "reset": "\033[0m", "cyan": "\033[36m", "gray": "\033[90m",
    "white": "\033[97m", "bold": "\033[1m", "yellow": "\033[33m",
    "green": "\033[32m", "red": "\033[31m",
}
_WINDOW_LABEL = {"peak": "峰值时段", "offpeak": "半价时段"}


def _c(name: str, text: str) -> str:
    if not sys.stdout.isatty():
        return text
    return f"{_ANSI[name]}{text}{_ANSI['reset']}"


def _usage_block(
    model: str,
    window: str,
    tok: dict,
    cost: dict,
    cum: dict,
    ch: dict,
    *,
    source: Optional[str] = None,
    upstream_model: Optional[str] = None,
    model_history: Optional[float] = None,
    timing: Optional[dict] = None,
) -> str:
    """Human-readable Chinese, colorized, multi-line usage block."""
    label = _WINDOW_LABEL.get(window, window)
    win_color = "red" if window == "peak" else "green"
    model_text = model
    if upstream_model and upstream_model != model:
        model_text = f"{model}  (<= {upstream_model})"
    lines = [
        _c("cyan", "[transmymodels]") + " " + _c("bold", "用量统计"),
        "  " + _c("gray", "模型") + ": " + _c("white", model_text),
    ]
    if source:
        lines.append("  " + _c("gray", "来源") + ": " + _c("cyan", source))
    lines.append("  " + _c("gray", "时段") + ": " + _c(win_color, f"{label}（{window}）"))
    if timing:
        ttfb = timing.get("ttfb")
        elapsed = timing.get("elapsed")
        ttfb_text = f"{ttfb:.2f}s" if ttfb is not None else "-"
        elapsed_text = f"{elapsed:.2f}s" if elapsed is not None else "-"
        lines.append(
            "  " + _c("gray", "耗时") + ": " + _c(
                "yellow", f"首字 {ttfb_text} · 总耗时 {elapsed_text}"
            )
        )
    lines += [
        "  " + _c("gray", "本次 Token") + ": " + _c(
            "yellow", f"输入 {tok['input']} · 输出 {tok['output']} · 缓存 {tok['cached']}"
        ),
        "  " + _c("gray", "本次消耗") + ": " + _c("green", f"¥{cost['total']:.6f}"),
    ]
    if model_history is not None:
        lines.append(
            "  " + _c("gray", "本模型历史消耗") + ": " + _c("yellow", f"¥{model_history:.6f}")
        )
    lines += [
        "  " + _c("gray", "全局历史累计") + ": " + _c("yellow", f"¥{ch['total']:.6f}"),
        "  " + _c("gray", "累计用量") + ": " + _c(
            "gray", f"入 {cum['input']} · 出 {cum['output']} · 缓 {cum['cached']} · 请求 {cum['requests']}"
        ),
    ]
    return "\n".join(lines)


def _price_window(now: _dt.datetime) -> Tuple[str, Dict[str, float]]:
    if now.weekday() >= 5:
        return "offpeak", RATES_OFFPEAK
    t = now.hour + now.minute / 60
    if (9 <= t < 12) or (14 <= t < 18):
        return "peak", RATES_PEAK
    return "offpeak", RATES_OFFPEAK


def _extract_tokens(usage: dict) -> Dict[str, int]:
    """Normalize the upstream usage object into input / output / cached buckets."""
    prompt = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    completion = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    details = usage.get("prompt_tokens_details") or {}
    input_details = usage.get("input_tokens_details") or {}
    cached = int(
        details.get("cached_tokens")
        or usage.get("prompt_cache_hit_tokens")
        or input_details.get("cached_tokens")
        or 0
    )
    cached = min(cached, prompt)
    reasoning = int(
        (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
        or (usage.get("output_tokens_details") or {}).get("reasoning_tokens")
        or 0
    )
    return {
        "input": prompt - cached,
        "output": completion,
        "cached": cached,
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "reasoning_tokens": reasoning,
    }


def _load_usage() -> dict:
    if USAGE_PATH.exists():
        try:
            return json.loads(USAGE_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {
        "cumulative": {"input": 0, "output": 0, "cached": 0, "requests": 0},
        "cost": {"input": 0.0, "output": 0.0, "cached": 0.0, "total": 0.0},
        "by_model": {},
    }


def _save_usage(data: dict) -> None:
    USAGE_PATH.parent.mkdir(parents=True, exist_ok=True)
    USAGE_PATH.write_text(
        json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8"
    )


def _record_usage(
    usage_obj: Optional[dict],
    upstream_model: str,
    routed_name: Optional[str] = None,
    source: Optional[str] = None,
    price_factor: float = 1.0,
    timing: Optional[dict] = None,
    meta: Optional[dict] = None,
    error: Optional[str] = None,
    fixed_rates: Optional[dict] = None,
) -> dict:
    """Persist this request's tokens and return the record attached to the response.

    ``price_factor`` multiplies the SophNet baseline rates (1.0 = baseline).
    ``fixed_rates``, when present, overrides the schedule with absolute
    input/output/cached rates per 1M tokens (fixed price, no peak/off-peak halving).
    ``timing`` may carry ``ttfb`` (seconds to first byte) and ``elapsed`` (seconds total).
    """
    now = _dt.datetime.now()
    if fixed_rates:
        window = "fixed"
        factor = 1.0
        rates = {
            "input": round(float(fixed_rates.get("input", 0.0)), 6),
            "output": round(float(fixed_rates.get("output", 0.0)), 6),
            "cached": round(float(fixed_rates.get("cached", 0.0)), 6),
        }
        price_note = "fixed absolute rate per 1M tokens"
    else:
        window, base = _price_window(now)
        factor = float(price_factor or 1.0)
        rates = {k: round(v * factor, 6) for k, v in base.items()}
        price_note = "off-peak: half price; factor multiplies baseline"
    label = routed_name or upstream_model
    record: Dict[str, Any] = {
        "model": label,
        "upstream_model": upstream_model,
        "source": source,
        "window": window,
        "timing": timing,
        "rates": {
            "input": rates["input"],
            "output": rates["output"],
            "cached": rates["cached"],
            "factor": factor,
            "unit": "CNY per 1M tokens",
            "note": price_note,
        },
        "this_request": None,
        "cumulative": None,
        "cost": {"this_request": None, "history": None, "model_history": None},
    }
    zero_tok = {"input": 0, "output": 0, "cached": 0, "prompt_tokens": 0,
                "completion_tokens": 0, "reasoning_tokens": 0}
    tok = zero_tok
    # Defaults for zero-usage turns (upstream sent no usage object); the block
    # below reassigns these when usage_obj is present.
    cost = {"input": 0.0, "output": 0.0, "cached": 0.0, "total": 0.0}
    cum = {"input": 0, "output": 0, "cached": 0, "requests": 0}
    ch = {"input": 0.0, "output": 0.0, "cached": 0.0, "total": 0.0}
    model_history = 0.0

    with _usage_lock:
        data = _load_usage()
        cum = data["cumulative"]
        ch = data["cost"]
        by_model = data.setdefault("by_model", {})
        mentry = by_model.setdefault(
            label,
            {"requests": 0, "input": 0, "output": 0, "cached": 0,
             "cost": {"input": 0.0, "output": 0.0, "cached": 0.0, "total": 0.0}},
        )
        model_history = mentry["cost"]["total"]

    if usage_obj:
        tok = _extract_tokens(usage_obj)
        cost = {
            "input": tok["input"] / 1e6 * rates["input"],
            "output": tok["output"] / 1e6 * rates["output"],
            "cached": tok["cached"] / 1e6 * rates["cached"],
        }
        cost["total"] = cost["input"] + cost["output"] + cost["cached"]

        with _usage_lock:
            cum["input"] += tok["input"]
            cum["output"] += tok["output"]
            cum["cached"] += tok["cached"]
            cum["requests"] += 1
            ch["input"] += cost["input"]
            ch["output"] += cost["output"]
            ch["cached"] += cost["cached"]
            ch["total"] += cost["total"]

            mentry["requests"] += 1
            mentry["input"] += tok["input"]
            mentry["output"] += tok["output"]
            mentry["cached"] += tok["cached"]
            mch = mentry["cost"]
            mch["input"] += cost["input"]
            mch["output"] += cost["output"]
            mch["cached"] += cost["cached"]
            mch["total"] += cost["total"]
            model_history = mch["total"]
            _save_usage(data)

        record["this_request"] = tok
        record["cumulative"] = dict(cum)
        record["cost"]["this_request"] = {k: round(v, 6) for k, v in cost.items()}
        record["cost"]["history"] = {k: round(v, 6) for k, v in ch.items()}
        record["cost"]["model_history"] = round(model_history, 6)

    try:
        with _usage_lock:
            with DIAG_PATH.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "ts": now.isoformat(),
                    "model": label,
                    "source": source,
                    "finish": (meta or {}).get("finish"),
                    "tool_call": (meta or {}).get("tool_call"),
                    "error": error,
                    "tokens": tok,
                    "timing": timing,
                }, ensure_ascii=False) + "\n")
    except Exception:
        pass

    ttfb = timing.get("ttfb") if timing else None
    elapsed = timing.get("elapsed") if timing else None
    ttfb_text = f"{ttfb:.2f}" if ttfb is not None else "-"
    elapsed_text = f"{elapsed:.2f}" if elapsed is not None else "-"
    finish = (meta or {}).get("finish") or "-"
    tc = (meta or {}).get("tool_call")
    tc_text = "yes" if tc else ("no" if tc is False else "-")
    # Structured single line (kept for log parsing / automation).
    print(
        f"[transmymodels] usage model={label} upstream={upstream_model} "
        f"source={source or '-'} window={window} factor={factor} "
        f"ttfb={ttfb_text}s elapsed={elapsed_text}s finish={finish} toolcall={tc_text} "
        f"tokens(in={tok['input']},out={tok['output']},cached={tok['cached']}) "
        f"cost(this={cost['total']:.6f}, model={model_history:.6f}, history={ch['total']:.6f}) "
        f"cumulative(in={cum['input']},out={cum['output']},cached={cum['cached']},"
        f"req={cum['requests']})",
        flush=True,
    )
    # Chinese colorized multi-line block.
    print(
        _usage_block(
            label, window, tok, cost, cum, ch,
            source=source, upstream_model=upstream_model,
            model_history=model_history, timing=timing,
        ),
        flush=True,
    )
    return record

# Moonshot/Kimi uses a strict pre-2019 JSON Schema reader: a node containing
# `$ref` plus any sibling keyword is rejected. Codex tool definitions contain
# this shape in generated `$defs.__schemaN` entries. The draft-07-compatible
# equivalent moves `$ref` into `allOf` and leaves the siblings in place.
_SCHEMA_MAP_KEYS = frozenset({
    "properties",
    "patternProperties",
    "$defs",
    "definitions",
    "dependentSchemas",
    "dependencies",
})
_SCHEMA_ARRAY_KEYS = frozenset({"allOf", "anyOf", "oneOf", "prefixItems"})
_SCHEMA_SINGLE_KEYS = frozenset({
    "items",
    "additionalItems",
    "unevaluatedItems",
    "then",
    "else",
    "if",
    "contains",
    "not",
    "additionalProperties",
    "unevaluatedProperties",
    "propertyNames",
    "contentSchema",
})

# How long to wait before re-enabling disabled keys automatically.
RETRY_INTERVAL_SEC = 3600


# ---------- in-memory key circuit state ----------

_state_lock = Lock()
# api_key_string -> {"enabled": bool, "disabled_at": float}
_key_state: Dict[str, dict] = {}


def _is_enabled(key: str) -> bool:
    with _state_lock:
        return _key_state.get(key, {}).get("enabled", True)


def _disable_key(key: str) -> None:
    with _state_lock:
        _key_state[key] = {"enabled": False, "disabled_at": time.time()}


def _reenable_all() -> int:
    with _state_lock:
        n = 0
        for k, st in _key_state.items():
            if not st["enabled"]:
                st["enabled"] = True
                n += 1
        return n


def _disabled_count() -> int:
    with _state_lock:
        return sum(1 for st in _key_state.values() if not st["enabled"])


# ---------- model-level circuit state (failover chain) ----------
# After a model fails it is held down for MODEL_COOLDOWN_SEC, then becomes
# eligible for one half-open probe. A failed probe puts it back down for another
# cooldown; a successful probe clears the breaker.
MODEL_COOLDOWN_SEC = 600  # 10 minutes

# Status codes that mean "this model/upstream is unhealthy right now" and
# should move the request to the next model in the failover chain.
FAILOVER_STATUS = {408, 409, 429, 500, 502, 503, 504}

_model_state: Dict[str, dict] = {}
_model_state_lock = Lock()


def _model_eligible(name: str) -> bool:
    with _model_state_lock:
        st = _model_state.get(name)
        if not st or st["enabled"]:
            return True
        return time.time() - st["disabled_at"] >= MODEL_COOLDOWN_SEC


def _model_down(name: str) -> None:
    with _model_state_lock:
        _model_state[name] = {"enabled": False, "disabled_at": time.time()}


def _model_up(name: str) -> None:
    with _model_state_lock:
        _model_state.pop(name, None)


def _model_down_count() -> int:
    with _model_state_lock:
        return sum(1 for st in _model_state.values() if not st["enabled"])


# base_url -> shared AsyncClient (keep-alive pool). Auth headers are passed
# per request, so one client safely serves all rotated keys.
_clients: Dict[str, httpx.AsyncClient] = {}
_client_lock = Lock()


def _get_client(base_url: str) -> httpx.AsyncClient:
    with _client_lock:
        client = _clients.get(base_url)
        if client is None or client.is_closed:
            client = httpx.AsyncClient(timeout=HTTP_TIMEOUT, limits=CLIENT_LIMITS)
            _clients[base_url] = client
        return client


async def _close_clients() -> None:
    with _client_lock:
        clients = list(_clients.values())
        _clients.clear()
    for client in clients:
        await client.aclose()


def _choose_keys(upstream: Upstream) -> List[ApiKey]:
    """Return enabled keys; if all are disabled, return all (probe the oldest)."""
    enabled = [k for k in upstream.api_keys if _is_enabled(k.key)]
    return enabled or list(upstream.api_keys)


def _should_retry_with_other_key(status_code: int, body: bytes) -> bool:
    if status_code in KEY_BAD_STATUS:
        return True
    return (
        status_code == 400
        and FUNCTION_CALLING_UNSUPPORTED in body.lower()
    )


# Appended to a stalled turn to push the model back onto the tool-call loop.
STALL_NUDGE = (
    "Continue the unfinished task: call the next available tool now. "
    "Do not reply with a plan or a prose summary."
)


def _is_responses(body: dict) -> bool:
    return "input" in body or "output" in body


def _steer_already(body: dict, marker: str) -> bool:
    if marker in str(body.get("instructions") or ""):
        return True
    for key in ("messages", "input"):
        seq = body.get(key)
        if isinstance(seq, list):
            for m in seq:
                if isinstance(m, dict) and marker in str(m.get("content") or ""):
                    return True
    return False


def _apply_steer(body: dict, steer: Optional[str]) -> None:
    """Append the mapping's agentic-discipline system message (once per call).

    Handles both the Chat shape (``messages``) and the Responses shape
    (``instructions`` / ``input``) so Codex's responses wire API is covered.
    """
    if not steer:
        return
    marker = "autonomous coding agent loop"
    if _steer_already(body, marker):
        return
    if _is_responses(body):
        instr = body.get("instructions")
        if isinstance(instr, str) and instr.strip():
            body["instructions"] = instr.rstrip() + "\n" + steer
        else:
            inp = body.get("input")
            if isinstance(inp, list):
                inp.append({"role": "system", "content": steer})
    else:
        msgs = body.get("messages")
        if isinstance(msgs, list):
            msgs.append({"role": "system", "content": steer})


def _append_nudge(body: dict) -> None:
    if _is_responses(body):
        inp = body.get("input")
        if isinstance(inp, list):
            inp.append({"role": "system", "content": STALL_NUDGE})
    else:
        msgs = body.get("messages")
        if isinstance(msgs, list):
            msgs.append({"role": "system", "content": STALL_NUDGE})


def _responses_text(output: list) -> str:
    parts: list[str] = []
    for it in output:
        if not isinstance(it, dict) or it.get("type") != "message":
            continue
        c = it.get("content")
        if isinstance(c, list):
            for seg in c:
                if isinstance(seg, dict) and seg.get("text"):
                    parts.append(seg["text"])
        elif isinstance(c, str):
            parts.append(c)
    return " ".join(parts).strip()


def _is_stalled(body_out: dict, body_in: dict) -> bool:
    """A tool-bearing turn that came back as a short, reasoning-free plain text.

    The agent loop stops when the assistant output carries no function_call;
    this detects that "plan narration" signature so the non-stream path can
    retry once. Covers both Chat and Responses response shapes.
    """
    if not body_in.get("tools"):
        return False
    if _is_responses(body_out):
        output = body_out.get("output") or []
        if any(isinstance(it, dict) and it.get("type") == "function_call" for it in output):
            return False
        if body_out.get("status") not in ("completed", None):
            return False
        usage = body_out.get("usage") or {}
        completion = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
        reasoning = int((usage.get("output_tokens_details") or {}).get(
            "reasoning_tokens") or (usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)
        return reasoning == 0 and completion <= 120 and bool(_responses_text(output))
    choices = body_out.get("choices") or []
    if not choices:
        return False
    ch0 = choices[0]
    msg = ch0.get("message") or {}
    if msg.get("tool_calls"):
        return False
    if ch0.get("finish_reason") not in ("stop", None):
        return False
    usage = body_out.get("usage") or {}
    completion = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    reasoning = int((usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)
    content = str(msg.get("content") or "").strip()
    return reasoning == 0 and completion <= 120 and bool(content)


def _wrap_ref_siblings(schema: Any) -> int:
    """Move every `$ref` with siblings into an `allOf` branch.

    The walk is deliberately limited to JSON Schema-valued keywords so a
    literal `$ref` inside `default`, `examples`, `enum`, or `const` is left
    untouched.
    """
    rewritten = 0

    if isinstance(schema, list):
        for item in schema:
            rewritten += _wrap_ref_siblings(item)
        return rewritten

    if not isinstance(schema, dict):
        return 0

    ref = schema.get("$ref")
    if isinstance(ref, str) and len(schema) > 1:
        del schema["$ref"]
        branch = {"$ref": ref}
        existing = schema.get("allOf")
        if isinstance(existing, list):
            existing.append(branch)
        else:
            schema["allOf"] = [branch]
        rewritten += 1

    for key, value in list(schema.items()):
        if key in {"default", "examples", "enum", "const"} or key.startswith("x-"):
            continue
        if key in _SCHEMA_MAP_KEYS and isinstance(value, dict):
            rewritten += _wrap_ref_siblings(list(value.values()))
        elif key in _SCHEMA_ARRAY_KEYS and isinstance(value, list):
            rewritten += _wrap_ref_siblings(value)
        elif key in _SCHEMA_SINGLE_KEYS:
            rewritten += _wrap_ref_siblings(value)

    return rewritten


def _sanitize_moonshot_chat_tools(body: dict) -> int:
    """Normalize function schemas before sending Kimi/Moonshot requests."""
    model = str(body.get("model") or "").lower()
    if "kimi" not in model and "moonshot" not in model:
        return 0

    tools = body.get("tools")
    if not isinstance(tools, list):
        return 0

    rewritten = 0
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function")
        if isinstance(function, dict) and "parameters" in function:
            rewritten += _wrap_ref_siblings(function["parameters"])
        if "parameters" in tool:
            rewritten += _wrap_ref_siblings(tool["parameters"])
    return rewritten


# ---------- auth + routing ----------

def _check_auth(request: Request, cfg: Config) -> bool:
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        return False
    return auth.split(" ", 1)[1].strip() == cfg.local.api_key


def _resolve(cfg: Config, routed_name: str) -> Optional[Tuple[Upstream, ModelMapping]]:
    for u in cfg.upstreams:
        for m in u.models:
            if m.routed_name == routed_name:
                return u, m
    return None


async def _proxy_one(
    cfg: Config,
    upstream: Upstream,
    mapping: ModelMapping,
    path: str,
    body: dict,
    request: Request,
) -> Tuple[Response, Optional[str]]:
    """Forward to one upstream model, with key-level failover inside.

    Returns ``(response, failure)``. ``failure`` is ``None`` on a healthy
    response; otherwise it is a short reason string the caller uses to move to
    the next model in the failover chain.

    Non-streaming: short-lived httpx client per attempt.
    Streaming: the httpx client and upstream response are owned by the
    StreamingResponse generator and closed when the stream ends or the client
    disconnects. ReadError / RemoteProtocolError / CancelledError are normal
    (client went away or upstream dropped mid-stream) and are swallowed.
    """
    candidates = _choose_keys(upstream)
    keys = [k.key for k in candidates]
    weights = [max(1, k.weight) for k in candidates]
    want_stream = bool(body.get("stream"))
    t0 = time.perf_counter()

    body["model"] = mapping.upstream_model
    _apply_steer(body, mapping.steer)
    if want_stream:
        # Ask the upstream to emit a final usage chunk so we can meter it.
        body.setdefault("stream_options", {})
        body["stream_options"]["include_usage"] = True
    normalized = _sanitize_moonshot_chat_tools(body)
    if normalized:
        print(
            f"[transmymodels] normalized {normalized} Kimi/Moonshot schema node(s)",
            flush=True,
        )
    url = upstream.base_url.rstrip("/") + path
    accept = request.headers.get("accept", "application/json")

    last_response: Optional[Response] = None
    last_status: Optional[int] = None
    last_error: Optional[str] = None
    tried = set()
    stall_retried = False
    client = _get_client(upstream.base_url)

    for _ in range(len(candidates)):
        pool = [k for k in keys if k not in tried]
        if not pool:
            break
        pool_weights = [weights[keys.index(k)] for k in pool]
        chosen = random.choices(pool, weights=pool_weights, k=1)[0]
        tried.add(chosen)

        headers = {
            "Authorization": f"Bearer {chosen}",
            "Content-Type": "application/json",
            "Accept": accept,
        }

        if not want_stream:
            try:
                r = await client.post(url, json=body, headers=headers)
            except httpx.HTTPError as e:
                # transient network/upstream issue for this key; try another one
                last_error = f"{type(e).__name__}: {str(e)[:80]}"
                last_status = 0
                print(
                    f"[transmymodels] key ...{chosen[-6:]} model={mapping.upstream_model} "
                    f"NET {last_error}", flush=True,
                )
                continue
            last_response = Response(
                content=r.content,
                status_code=r.status_code,
                media_type=r.headers.get("content-type", "application/json"),
            )
            last_status = r.status_code
            if r.status_code in KEY_BAD_STATUS:
                _disable_key(chosen)
                last_error = f"HTTP {r.status_code}"
                print(
                    f"[transmymodels] key ...{chosen[-6:]} model={mapping.upstream_model} "
                    f"disabled HTTP {r.status_code}", flush=True,
                )
                continue
            if r.status_code in FAILOVER_STATUS:
                last_error = f"HTTP {r.status_code}"
                print(
                    f"[transmymodels] key ...{chosen[-6:]} model={mapping.upstream_model} "
                    f"HTTP {r.status_code} upstream unhealthy, retry other key", flush=True,
                )
                continue
            # capability-shaped 400: retry another key, but stay terminal for the model
            if _should_retry_with_other_key(r.status_code, r.content):
                continue
            media_type = r.headers.get("content-type", "application/json")
            elapsed = time.perf_counter() - t0
            timing = {"ttfb": round(elapsed, 3), "elapsed": round(elapsed, 3)}
            body_out: Optional[dict] = None
            try:
                body_out = r.json()
            except Exception:
                body_out = None
            # Stall retry (non-stream only): a tool-bearing turn that came back as a
            # short reasoning-free plain text. Re-send once with a nudge to push the
            # model back onto the tool loop. Streamed turns cannot un-send chunks, so
            # they are only recorded in the diag line.
            if (mapping.stall_retry and not stall_retried and isinstance(body_out, dict)
                    and _is_stalled(body_out, body)):
                stall_retried = True
                _append_nudge(body)
                print(
                    f"[transmymodels] stall turn model={mapping.routed_name} retry once",
                    flush=True,
                )
                try:
                    r = await client.post(url, json=body, headers=headers)
                    body_out = r.json()
                    last_response = Response(
                        content=r.content, status_code=r.status_code, media_type=media_type,
                    )
                    last_status = r.status_code
                    media_type = r.headers.get("content-type", media_type)
                    elapsed = time.perf_counter() - t0
                    timing = {"ttfb": round(elapsed, 3), "elapsed": round(elapsed, 3)}
                except Exception:
                    body_out = None
                    last_status = 0
                # A failed stall-retry still counts as an upstream/key failure.
                if last_status in KEY_BAD_STATUS:
                    _disable_key(chosen)
                    last_error = f"HTTP {last_status}"
                    continue
                if last_status in FAILOVER_STATUS:
                    last_error = f"HTTP {last_status}"
                    continue
            # Account for this request's tokens locally; the upstream response
            # body is forwarded unchanged so no extra fields leak into the context.
            if isinstance(body_out, dict):
                meta = None
                if _is_responses(body_out):
                    out = body_out.get("output") or []
                    meta = {
                        "finish": body_out.get("status"),
                        "tool_call": any(
                            isinstance(it, dict) and it.get("type") == "function_call"
                            for it in out
                        ),
                    }
                else:
                    choices = body_out.get("choices") or []
                    if choices:
                        ch0 = choices[0]
                        msg = ch0.get("message") or {}
                        meta = {
                            "finish": ch0.get("finish_reason"),
                            "tool_call": bool(msg.get("tool_calls")),
                        }
                _record_usage(
                    body_out.get("usage"), mapping.upstream_model,
                    routed_name=mapping.routed_name, source=upstream.name,
                    price_factor=mapping.price_factor, timing=timing, meta=meta,
                    fixed_rates=mapping.rates,
                )
            return last_response, None

        # Streaming: reuse the shared pool; the response (not the client) is
        # released back to the pool when the stream ends or the client disconnects.
        try:
            req = client.build_request("POST", url, json=body, headers=headers)
            resp = await client.send(req, stream=True)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout,
                httpx.ReadError, httpx.RemoteProtocolError, httpx.WriteTimeout,
                httpx.PoolTimeout) as e:
            # upstream hung / dropped before response headers; try another key
            last_error = f"{type(e).__name__}: {str(e)[:80]}"
            last_status = 0
            print(
                f"[transmymodels] key ...{chosen[-6:]} model={mapping.upstream_model} "
                f"STREAM NET {last_error}", flush=True,
            )
            continue

        response_body: Optional[bytes] = None
        if resp.status_code in KEY_BAD_STATUS or resp.status_code in FAILOVER_STATUS or resp.status_code == 400:
            response_body = await resp.aread()
            media_type = resp.headers.get("content-type", "application/json")
            last_response = Response(
                content=response_body, status_code=resp.status_code, media_type=media_type,
            )
            last_status = resp.status_code
            if resp.status_code in KEY_BAD_STATUS:
                _disable_key(chosen)
                last_error = f"HTTP {resp.status_code}"
                await resp.aclose()
                continue
            if resp.status_code in FAILOVER_STATUS:
                last_error = f"HTTP {resp.status_code}"
                print(
                    f"[transmymodels] key ...{chosen[-6:]} model={mapping.upstream_model} "
                    f"STREAM HTTP {resp.status_code} unhealthy, retry other key", flush=True,
                )
                await resp.aclose()
                continue
            # capability-shaped 400: retry another key; other 400s are terminal
            if _should_retry_with_other_key(resp.status_code, response_body):
                await resp.aclose()
                continue
            if resp.status_code == 400:
                await resp.aclose()
                return last_response, None
            await resp.aclose()
            continue

        media_type = resp.headers.get("content-type", "text/event-stream")
        status = resp.status_code

        async def gen(resp=resp) -> AsyncGenerator[bytes, None]:
            captured: dict = {}
            saw_tool_call = False
            finish_reason: Optional[str] = None
            upstream_error: Optional[str] = None
            buf = b""
            t_first: Optional[float] = None
            try:
                async for chunk in resp.aiter_raw():
                    if t_first is None:
                        t_first = time.perf_counter() - t0
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        line = line.strip()
                        if not line.startswith(b"data:"):
                            continue
                        payload = line[5:].strip()
                        if not payload or payload == b"[DONE]":
                            continue
                        try:
                            obj = json.loads(payload)
                            if isinstance(obj, dict) and obj.get("usage"):
                                captured = obj["usage"]
                            if isinstance(obj, dict) and obj.get("error"):
                                e = obj["error"]
                                upstream_error = f"{e.get('code') or e.get('type') or 'error'}: {e.get('message') or ''}"
                            if isinstance(obj, dict):
                                for ch0 in obj.get("choices") or []:
                                    if ch0.get("finish_reason"):
                                        finish_reason = ch0["finish_reason"]
                                    delta = ch0.get("delta") or {}
                                    if delta.get("tool_calls"):
                                        saw_tool_call = True
                        except Exception:
                            pass
                    yield chunk
            except (httpx.ReadError, httpx.RemoteProtocolError,
                    httpx.ReadTimeout, asyncio.CancelledError) as e:
                # client disconnected or upstream dropped mid-stream
                upstream_error = f"{type(e).__name__}: {str(e)[:80]}"
            finally:
                await resp.aclose()
                # shared client stays open; its connection returns to the pool
                elapsed = time.perf_counter() - t0
                timing = {"ttfb": round(t_first, 3) if t_first is not None else None,
                          "elapsed": round(elapsed, 3)}
                meta = {"finish": finish_reason, "tool_call": saw_tool_call}
                # Account locally only; do not append an extra chunk to the stream.
                _record_usage(
                    captured or None, mapping.upstream_model,
                    routed_name=mapping.routed_name, source=upstream.name,
                    price_factor=mapping.price_factor, timing=timing, meta=meta,
                    error=upstream_error, fixed_rates=mapping.rates,
                )

        return StreamingResponse(gen(), status_code=status, media_type=media_type), None

    if last_response is not None:
        if last_status in KEY_BAD_STATUS or last_status in FAILOVER_STATUS:
            return last_response, last_error or f"HTTP {last_status}"
        return last_response, None
    return JSONResponse(
        {"error": {"message": "all upstream keys failed",
                   "detail": last_error or "see server log"}},
        status_code=502,
    ), last_error or "all upstream keys failed"


async def _proxy_chain(
    cfg: Config,
    chain: List[Tuple[str, Upstream, ModelMapping]],
    path: str,
    body: dict,
    request: Request,
) -> Response:
    """Walk a model-level failover chain, honoring per-model circuit breakers.

    Each entry is ``(routed_name, upstream, mapping)``. A model that failed
    recently is skipped until its cooldown elapses (half-open probe). On a
    healthy response the breaker for that model is cleared; on failure it is
    held down for another cooldown window and the next entry is tried.
    """
    last: Optional[Response] = None
    last_failure: Optional[str] = None
    for name, upstream, mapping in chain:
        if not _model_eligible(name):
            print(
                f"[transmymodels] failover: model {name} in cooldown "
                f"({MODEL_COOLDOWN_SEC}s), skipping", flush=True,
            )
            continue
        resp, failure = await _proxy_one(cfg, upstream, mapping, path, body, request)
        if failure is None:
            _model_up(name)
            return resp
        _model_down(name)
        last = resp
        last_failure = failure
        print(
            f"[transmymodels] failover: {name} failed ({failure}); "
            f"moving to next model in chain", flush=True,
        )

    if last is not None:
        return last
    return JSONResponse(
        {"error": {"message": "all models in failover chain failed",
                   "detail": last_failure or "see server log"}},
        status_code=503,
    )


# ---------- hourly retry task ----------

@app.on_event("startup")
async def _startup_retry_loop():
    async def loop():
        while True:
            await asyncio.sleep(RETRY_INTERVAL_SEC)
            n = _reenable_all()
            if n:
                print(f"[transmymodels] retry: re-enabled {n} disabled key(s)", flush=True)

    asyncio.create_task(loop())


@app.on_event("shutdown")
async def _shutdown_clients():
    await _close_clients()


# ---------- routes ----------

@app.get("/v1/models")
async def list_models(request: Request):
    cfg = load_config()
    if not _check_auth(request, cfg):
        return JSONResponse({"error": {"message": "invalid local api key"}}, status_code=401)

    data = []
    for u in cfg.upstreams:
        for m in u.models:
            data.append(
                {
                    "id": m.routed_name,
                    "object": "model",
                    "created": 0,
                    "owned_by": u.name,
                    "_upstream": u.name,
                    "_upstream_model": m.upstream_model,
                }
            )
    return {"object": "list", "data": data}


@app.get("/health")
async def health(request: Request):
    cfg = load_config()
    return {
        "ok": True,
        "upstreams": len(cfg.upstreams),
        "disabled_keys": _disabled_count(),
        "disabled_models": _model_down_count(),
    }


async def _handle_chat(request: Request, path: str):
    cfg = load_config()
    if not _check_auth(request, cfg):
        return JSONResponse({"error": {"message": "invalid local api key"}}, status_code=401)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": {"message": "request body must be JSON"}}, status_code=400)

    routed = body.get("model")
    if not isinstance(routed, str) or not routed:
        return JSONResponse({"error": {"message": "missing 'model' field"}}, status_code=400)

    resolved = _resolve(cfg, routed)
    if resolved is None:
        return JSONResponse(
            {"error": {"message": f"unknown model '{routed}' - see GET /v1/models"}},
            status_code=404,
        )

    _, mapping = resolved
    chain: List[Tuple[str, Upstream, ModelMapping]] = []
    seen: set = set()
    for name in [routed, *mapping.failover]:
        if name in seen:
            continue
        entry = _resolve(cfg, name)
        if entry is not None:
            chain.append((name, entry[0], entry[1]))
            seen.add(name)
    return await _proxy_chain(cfg, chain, path, body, request)


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    return await _handle_chat(request, "/chat/completions")


@app.post("/v1/completions")
async def completions(request: Request):
    return await _handle_chat(request, "/completions")


@app.post("/v1/embeddings")
async def embeddings(request: Request):
    return await _handle_chat(request, "/embeddings")


@app.post("/v1/responses")
async def responses_api(request: Request):
    return await _handle_chat(request, "/responses")


def serve(host: str, port: int) -> None:
    import uvicorn

    uvicorn.run(app, host=host, port=port, log_level="info")
