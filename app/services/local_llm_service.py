"""
Local LLM Client Service (Ollama HTTP API)
==========================================
Lightweight standard-library client for calling a local Ollama server.
Used ONLY for generating a single short follow-up question during live interviews.

Principles:
  - Standard library only (urllib.request, json): no extra third-party HTTP dependencies.
  - Non-streaming, strict JSON mode, low temperature, capped output tokens, hard timeout.
  - Fault-tolerant: NEVER raises exceptions into the Flask request flow; always returns
    a structured result dictionary so the interview falls back cleanly to Stage 13 behavior.
  - Never produces interview scores (Gemini remains the sole final evaluator).
"""

import json
import logging
import socket
import threading
import time
import urllib.error
import urllib.request

from config import Config

logger = logging.getLogger(__name__)

_health_cache_lock = threading.Lock()
_health_cache = {}  # (url, model) -> (monotonic_ts, result_dict)
_warmup_lock = threading.Lock()
_last_warmup_ts = {}  # (url, model) -> monotonic_ts


def clear_health_cache():
    """Clears the cached Ollama health check and warmup timestamps (useful in tests)."""
    with _health_cache_lock:
        _health_cache.clear()
    with _warmup_lock:
        _last_warmup_ts.clear()


def _resolve_config_value(explicit_value, config_key, default_attr):
    """Helper to read explicit argument -> Flask current_app.config -> Config class default."""
    if explicit_value is not None:
        return explicit_value
    try:
        from flask import current_app
        if current_app:
            val = current_app.config.get(config_key)
            if val is not None:
                return val
    except RuntimeError:
        pass
    return getattr(Config, default_attr)


def _model_matches(requested_model, installed_models):
    """
    Checks whether requested_model exists in Ollama's installed model list.
    Handles Ollama's ':latest' tag convention when no explicit tag is specified.
    """
    if not requested_model:
        return True
    target = requested_model.strip().lower()
    for name in installed_models:
        candidate = str(name).strip().lower()
        if candidate == target:
            return True
        if ":" not in target and candidate == f"{target}:latest":
            return True
    return False


def is_available(
    base_url=None,
    model_name=None,
    timeout_seconds=None,
    urlopen_override=None,
    use_cache=True,
    cache_ttl_seconds=None,
):
    """
    Health check against Ollama's GET /api/tags endpoint with TTL caching (default 45s).
    Never raises exceptions.
    """
    t_start = time.monotonic()
    url = str(_resolve_config_value(base_url, "LOCAL_LLM_URL", "LOCAL_LLM_URL")).rstrip("/")
    model = _resolve_config_value(model_name, "LOCAL_LLM_MODEL", "LOCAL_LLM_MODEL")
    timeout = float(
        _resolve_config_value(
            timeout_seconds,
            "FOLLOWUP_HEALTHCHECK_TIMEOUT_SECONDS",
            "FOLLOWUP_HEALTHCHECK_TIMEOUT_SECONDS",
        )
    )
    ttl = float(
        _resolve_config_value(
            cache_ttl_seconds,
            "OLLAMA_HEALTH_CACHE_TTL_SECONDS",
            "OLLAMA_HEALTH_CACHE_TTL_SECONDS",
        )
    )

    cache_key = (url, str(model or ""))
    if use_cache and urlopen_override is None and ttl > 0:
        with _health_cache_lock:
            cached = _health_cache.get(cache_key)
            if cached and (time.monotonic() - cached[0]) < ttl:
                logger.debug("Ollama health check cache hit (%.1fms)", (time.monotonic() - t_start) * 1000)
                return dict(cached[1])

    opener = urlopen_override or urllib.request.urlopen

    def _store_and_return(res_dict):
        elapsed_ms = (time.monotonic() - t_start) * 1000
        logger.info("Ollama health check available=%s in %.1fms", res_dict.get("available"), elapsed_ms)
        if use_cache and urlopen_override is None and ttl > 0:
            with _health_cache_lock:
                _health_cache[cache_key] = (time.monotonic(), dict(res_dict))
        return res_dict

    req = urllib.request.Request(f"{url}/api/tags", method="GET")
    try:
        with opener(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                return _store_and_return({
                    "available": False,
                    "reachable": False,
                    "model_installed": False,
                    "models": [],
                    "error": f"Ollama returned HTTP {status}.",
                })
            raw = resp.read().decode("utf-8", errors="replace")
            payload = json.loads(raw)
            models = [m.get("name", "") for m in payload.get("models", []) if isinstance(m, dict)]
            installed = _model_matches(model, models)
            if not installed:
                return _store_and_return({
                    "available": False,
                    "reachable": True,
                    "model_installed": False,
                    "models": models,
                    "error": f"Model '{model}' is not pulled in Ollama.",
                })
            return _store_and_return({
                "available": True,
                "reachable": True,
                "model_installed": True,
                "models": models,
                "error": None,
            })
    except (TimeoutError, socket.timeout) as exc:
        logger.debug("Ollama health check timed out: %s", exc)
        return _store_and_return({
            "available": False,
            "reachable": False,
            "model_installed": False,
            "models": [],
            "error": "Ollama health check timed out.",
        })
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError) as exc:
        logger.debug("Ollama health check failed: %s", exc)
        return _store_and_return({
            "available": False,
            "reachable": False,
            "model_installed": False,
            "models": [],
            "error": f"Ollama unavailable: {exc}",
        })
    except Exception as exc:
        logger.warning("Unexpected error during Ollama health check: %s", exc)
        return _store_and_return({
            "available": False,
            "reachable": False,
            "model_installed": False,
            "models": [],
            "error": f"Unexpected health check error: {exc}",
        })


def generate_json(
    prompt,
    base_url=None,
    model_name=None,
    timeout_seconds=None,
    max_tokens=None,
    temperature=None,
    keep_alive=None,
    urlopen_override=None,
):
    """
    Calls Ollama POST /api/generate with stream=False and format='json'.
    Enforces hard timeout, low temperature, keep_alive, and capped output tokens.
    Never raises exceptions into the caller.
    """
    t_start = time.monotonic()
    url = str(_resolve_config_value(base_url, "LOCAL_LLM_URL", "LOCAL_LLM_URL")).rstrip("/")
    model = _resolve_config_value(model_name, "LOCAL_LLM_MODEL", "LOCAL_LLM_MODEL")
    timeout = float(
        _resolve_config_value(timeout_seconds, "FOLLOWUP_TIMEOUT_SECONDS", "FOLLOWUP_TIMEOUT_SECONDS")
    )
    num_predict = int(
        _resolve_config_value(max_tokens, "FOLLOWUP_MAX_TOKENS", "FOLLOWUP_MAX_TOKENS")
    )
    temp = float(
        _resolve_config_value(temperature, "FOLLOWUP_TEMPERATURE", "FOLLOWUP_TEMPERATURE")
    )
    ka = str(_resolve_config_value(keep_alive, "OLLAMA_KEEP_ALIVE", "OLLAMA_KEEP_ALIVE"))
    opener = urlopen_override or urllib.request.urlopen

    body = json.dumps({
        "model": model,
        "prompt": prompt,
        "stream": False,
        "format": "json",
        "keep_alive": ka,
        "options": {
            "temperature": temp,
            "num_predict": num_predict,
        },
    }).encode("utf-8")

    req = urllib.request.Request(
        f"{url}/api/generate",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with opener(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                return {
                    "success": False,
                    "timed_out": False,
                    "error": f"Ollama returned HTTP {status}.",
                }
            raw_http = resp.read().decode("utf-8", errors="replace")
            outer = json.loads(raw_http)
            if not isinstance(outer, dict) or "response" not in outer:
                return {
                    "success": False,
                    "timed_out": False,
                    "error": "Ollama response missing 'response' field.",
                }
            raw_text = str(outer.get("response") or "").strip()
            parsed = json.loads(raw_text)
            if not isinstance(parsed, dict):
                return {
                    "success": False,
                    "timed_out": False,
                    "error": "Local LLM JSON output was not an object.",
                }
            return {
                "success": True,
                "data": parsed,
                "raw_text": raw_text,
            }
    except (TimeoutError, socket.timeout) as exc:
        logger.info("Local LLM request timed out after %.1fs: %s", timeout, exc)
        return {
            "success": False,
            "timed_out": True,
            "error": f"Local LLM timed out after {timeout}s.",
        }
    except urllib.error.URLError as exc:
        is_timeout = isinstance(getattr(exc, "reason", None), (TimeoutError, socket.timeout))
        logger.info("Local LLM URL error (timeout=%s): %s", is_timeout, exc)
        return {
            "success": False,
            "timed_out": is_timeout,
            "error": f"Local LLM request failed: {exc}",
        }
    except (json.JSONDecodeError, ValueError) as exc:
        logger.info("Local LLM returned invalid JSON: %s", exc)
        return {
            "success": False,
            "timed_out": False,
            "error": f"Invalid JSON from local LLM: {exc}",
        }
    except Exception as exc:
        logger.warning("Unexpected local LLM error: %s", exc)
        return {
            "success": False,
            "timed_out": False,
            "error": f"Unexpected local LLM error: {exc}",
        }


def warm_model(base_url=None, model_name=None, keep_alive=None, min_interval_seconds=120.0):
    """
    Preloads Ollama's model into GPU/RAM and warms the health-check cache in a
    background daemon thread when an interview starts or Q1 loads.
    Never blocks or raises.
    """
    url = str(_resolve_config_value(base_url, "LOCAL_LLM_URL", "LOCAL_LLM_URL")).rstrip("/")
    model = str(_resolve_config_value(model_name, "LOCAL_LLM_MODEL", "LOCAL_LLM_MODEL") or "")
    ka = str(_resolve_config_value(keep_alive, "OLLAMA_KEEP_ALIVE", "OLLAMA_KEEP_ALIVE"))
    if not url or not model:
        return False

    cache_key = (url, model)
    now = time.monotonic()
    with _warmup_lock:
        last_ts = _last_warmup_ts.get(cache_key)
        if last_ts is not None and (now - last_ts) < min_interval_seconds:
            return False
        _last_warmup_ts[cache_key] = now

    def _run_warmup():
        t0 = time.monotonic()
        try:
            avail = is_available(base_url=url, model_name=model, use_cache=True)
            if not avail.get("available"):
                return
            body = json.dumps({
                "model": model,
                "prompt": "Respond with ok.",
                "stream": False,
                "keep_alive": ka,
                "options": {"num_predict": 4, "temperature": 0.0},
            }).encode("utf-8")
            req = urllib.request.Request(
                f"{url}/api/generate",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15.0) as resp:
                resp.read()
            logger.info("Ollama model '%s' warmed in %.1fms", model, (time.monotonic() - t0) * 1000)
        except Exception as exc:
            logger.debug("Ollama warmup skipped/failed safely: %s", exc)

    threading.Thread(target=_run_warmup, daemon=True, name="ollama-warmup").start()
    return True
