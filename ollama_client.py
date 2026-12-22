"""First-class Ollama API client, model manager, and tool-call fallback parser.

Supports the official Ollama HTTP API using only the Python standard library:
- GET    /api/version   server version
- GET    /api/tags      installed local models with sizes and metadata
- GET    /api/ps        currently loaded models with CPU/GPU placement
- POST   /api/show      model capabilities, context window, parameters
- POST   /api/pull      streaming model download with progress & cancellation
- DELETE /api/delete    delete an installed model
- POST   /api/generate  text generation (streaming & non-streaming)
- POST   /api/chat      used by providers.py

Also provides a structured tool-call fallback parser for local models that do
not support native tool calling. Parsed calls still flow through Forge's
existing tool validation and approval workflow.
"""

import ipaddress
import json
import os
import re
import shutil
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_OLLAMA_HOST = "http://localhost:11434"
MODEL_NAME_RX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
TOOL_TAG_RX = re.compile(r"<tool_call>\s*(\{[\s\S]*?\})\s*</tool_call>", re.IGNORECASE)
FENCED_JSON_RX = re.compile(r"```(?:json|tool_call)?\s*(\{[\s\S]*?\})\s*```", re.IGNORECASE)

_CAP_CACHE = {}
_CAP_LOCK = threading.Lock()
_CAP_TTL = 120.0


class OllamaError(RuntimeError):
    pass


# ---------- host & privacy helpers ----------

def normalize_host(host=None):
    raw = (host or os.environ.get("OLLAMA_HOST") or DEFAULT_OLLAMA_HOST).strip()
    if not raw:
        raw = DEFAULT_OLLAMA_HOST
    if not raw.startswith(("http://", "https://")):
        raw = "http://" + raw
    return raw.rstrip("/")


def classify_host(host=None):
    """Classify an Ollama endpoint as 'localhost', 'private_lan', or 'public'."""
    url = normalize_host(host)
    hostname = (urlparse(url).hostname or "").strip("[]").lower()
    if hostname in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        return "localhost"
    try:
        ip = ipaddress.ip_address(hostname)
        if ip.is_loopback:
            return "localhost"
        if ip.is_private or ip.is_link_local:
            return "private_lan"
        return "public"
    except ValueError:
        if hostname.endswith(".local"):
            return "private_lan"
        return "public"


def is_local_host(host=None):
    """Return True when the Ollama URL points to loopback/localhost or a private LAN host."""
    return classify_host(host) in ("localhost", "private_lan")


def is_installed():
    """Check whether the `ollama` binary appears to be installed on this computer."""
    if shutil.which("ollama"):
        return True
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            cand = Path(local_app) / "Programs" / "Ollama" / "ollama.exe"
            if cand.is_file():
                return True
    else:
        for cand in ("/usr/local/bin/ollama", "/opt/homebrew/bin/ollama", "/Applications/Ollama.app"):
            if Path(cand).exists():
                return True
    return False


def validate_model_name(name):
    cleaned = str(name or "").strip()
    if not cleaned or not MODEL_NAME_RX.match(cleaned) or ".." in cleaned:
        raise OllamaError("Invalid model name: %r" % (name,))
    return cleaned


def _auth_headers():
    key = os.environ.get("OLLAMA_API_KEY", "").strip()
    headers = {"content-type": "application/json"}
    if key:
        headers["authorization"] = "Bearer " + key
    return headers


def _http_json(method, url, body=None, timeout=10):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=_auth_headers(), method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace").strip()
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise OllamaError("Malformed JSON response from %s: %s" % (url, exc))
        if not isinstance(parsed, dict):
            raise OllamaError("Unexpected non-object JSON response from %s." % url)
        return parsed


def _fmt_bytes(num):
    try:
        val = float(num or 0)
    except (TypeError, ValueError):
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return "%.2f %s" % (val, unit) if unit not in ("B", "KB") else "%.0f %s" % (val, unit)
        val /= 1024.0
    return "%.2f GB" % val


# ---------- friendly errors ----------

def friendly_error(exc, base_url=None, model=None):
    """Turn raw Ollama/HTTP/connection errors into clear, actionable guidance."""
    url = normalize_host(base_url)
    raw = str(exc or "").strip()
    low = raw.lower()
    if "not found" in low and ("model" in low or "pull" in low or "404" in low):
        hint = " Pull it with 'ollama pull %s' or use the Model Download panel." % model if model else ""
        return "Model %s was not found on Ollama (%s).%s" % (model or "(unknown)", url, hint)
    if "out of memory" in low or "requires more system memory" in low or "oom" in low:
        return (
            "Ollama ran out of memory while loading/running %s. "
            "Try a smaller quantized model, lower the context window (num_ctx), or close other apps."
            % (model or "the model")
        )
    if "does not support tools" in low or "tool calling is not supported" in low:
        return (
            "Model %s does not support native tool calling. "
            "Forge can use its structured tool-call fallback mode (tool mode: auto or fallback)."
            % (model or "selected")
        )
    if "timed out" in low or "timeout" in low:
        return (
            "Ollama request timed out at %s. Local models can take longer on CPU or first load. "
            "Try increasing Request Timeout, using a smaller model, or lowering num_ctx."
            % url
        )
    if any(tok in low for tok in ("connection refused", "cannot connect", "failed to connect", "urlopen error", "errno 111", "errno 10061")):
        if not is_installed():
            return (
                "Ollama is not running at %s and the 'ollama' CLI was not found on PATH. "
                "Install Ollama from https://ollama.com/download, then run 'ollama serve'."
                % url
            )
        return (
            "Cannot connect to Ollama at %s. Start the server with 'ollama serve' "
            "(or launch the Ollama desktop app) and verify the URL."
            % url
        )
    return "Ollama error (%s): %s" % (url, raw[:400])


# ---------- status & discovery ----------

def get_version(base_url=None, timeout=3):
    url = normalize_host(base_url) + "/api/version"
    try:
        data = _http_json("GET", url, timeout=timeout)
        return str(data.get("version") or "")
    except Exception:
        return ""


def list_tags(base_url=None, timeout=5):
    """Return installed models from GET /api/tags with size & family metadata."""
    url = normalize_host(base_url) + "/api/tags"
    data = _http_json("GET", url, timeout=timeout)
    raw_models = data.get("models")
    if raw_models is not None and not isinstance(raw_models, list):
        raise OllamaError("Invalid /api/tags response: 'models' must be a list.")
    out = []
    for item in raw_models or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("model") or "").strip()
        if not name:
            continue
        size = int(item.get("size") or 0)
        details = item.get("details") if isinstance(item.get("details"), dict) else {}
        out.append({
            "name": name,
            "model": str(item.get("model") or name),
            "size": size,
            "size_gb": round(size / (1024.0 ** 3), 2) if size else 0.0,
            "size_label": _fmt_bytes(size),
            "modified_at": str(item.get("modified_at") or ""),
            "digest": str(item.get("digest") or "")[:16],
            "family": str(details.get("family") or ""),
            "parameter_size": str(details.get("parameter_size") or ""),
            "quantization_level": str(details.get("quantization_level") or ""),
            "format": str(details.get("format") or ""),
        })
    out.sort(key=lambda m: m["name"])
    return out


def list_running(base_url=None, timeout=5):
    """Return currently loaded models from GET /api/ps with CPU/GPU placement."""
    url = normalize_host(base_url) + "/api/ps"
    data = _http_json("GET", url, timeout=timeout)
    raw_models = data.get("models")
    if raw_models is not None and not isinstance(raw_models, list):
        raise OllamaError("Invalid /api/ps response: 'models' must be a list.")
    out = []
    for item in raw_models or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("model") or "").strip()
        if not name:
            continue
        size = int(item.get("size") or 0)
        vram = int(item.get("size_vram") or 0)
        if size > 0 and vram >= size * 0.95:
            processor = "GPU"
        elif vram > 0:
            processor = "GPU + CPU"
        else:
            processor = "CPU"
        out.append({
            "name": name,
            "size": size,
            "size_vram": vram,
            "size_label": _fmt_bytes(size),
            "vram_label": _fmt_bytes(vram),
            "gpu_percent": int(round((vram / size) * 100)) if size > 0 else 0,
            "processor": processor,
            "context_length": int(item.get("context_length") or 0),
            "expires_at": str(item.get("expires_at") or ""),
        })
    return out


def status(base_url=None, timeout=3):
    """Inspect Ollama installation, server reachability, version, and local privacy."""
    url = normalize_host(base_url)
    installed = is_installed()
    scope = classify_host(url)
    local = scope in ("localhost", "private_lan")
    info = {
        "installed": installed,
        "running": False,
        "url": url,
        "is_local": local,
        "host_scope": scope,
        "version": "",
        "models_count": 0,
        "running_count": 0,
        "error": "",
        "guidance": "",
    }
    try:
        tags = list_tags(url, timeout=timeout)
        info["running"] = True
        info["models_count"] = len(tags)
        info["version"] = get_version(url, timeout=timeout)
        try:
            running = list_running(url, timeout=timeout)
            info["running_count"] = len(running)
        except Exception:
            pass
        if not tags:
            info["guidance"] = "Ollama is running, but no models are installed yet. Download a model below or run 'ollama pull <model>'."
    except Exception as exc:
        info["error"] = friendly_error(exc, url)
        info["guidance"] = info["error"]
    return info


def model_installed(name, base_url=None, timeout=5):
    """Return True if `name` (or `name:latest`) is installed on Ollama."""
    target = str(name or "").strip()
    if not target:
        return False
    tags = list_tags(base_url, timeout=timeout)
    names = {m["name"] for m in tags}
    if target in names:
        return True
    if ":" not in target and (target + ":latest") in names:
        return True
    if target.endswith(":latest") and target[:-7] in names:
        return True
    return False


def show_model(name, base_url=None, timeout=10):
    """Fetch model details & capabilities from POST /api/show."""
    clean = validate_model_name(name)
    url = normalize_host(base_url) + "/api/show"
    try:
        data = _http_json("POST", url, {"name": clean}, timeout=timeout)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        try:
            exc.close()
        except Exception:
            pass
        raise OllamaError(friendly_error(detail or ("HTTP %d" % exc.code), base_url, clean))
    except Exception as exc:
        raise OllamaError(friendly_error(exc, base_url, clean))

    details = data.get("details") if isinstance(data.get("details"), dict) else {}
    model_info = data.get("model_info") if isinstance(data.get("model_info"), dict) else {}
    capabilities = [str(c).lower() for c in (data.get("capabilities") or [])]

    context_length = 0
    for key, val in model_info.items():
        if key.endswith(".context_length") and isinstance(val, (int, float)):
            context_length = int(val)
            break

    # Detect tool calling support honestly from capabilities or template fallback hint
    supports_tools = None
    if capabilities:
        supports_tools = "tools" in capabilities
    else:
        template = str(data.get("template") or "")
        if ".Tools" in template or "tool_calls" in template:
            supports_tools = True

    result = {
        "name": clean,
        "family": str(details.get("family") or ""),
        "families": list(details.get("families") or []),
        "parameter_size": str(details.get("parameter_size") or ""),
        "quantization_level": str(details.get("quantization_level") or ""),
        "format": str(details.get("format") or ""),
        "capabilities": capabilities,
        "supports_tools": supports_tools,
        "context_length": context_length,
        "parameters": str(data.get("parameters") or "")[:1000],
        "license": str(data.get("license") or "")[:300],
        "modified_at": str(data.get("modified_at") or ""),
    }
    with _CAP_LOCK:
        _CAP_CACHE[(normalize_host(base_url), clean)] = (time.time(), result)
    return result


def set_cached_supports_tools(name, supports, base_url=None):
    """Record observed native tool-calling support for a model."""
    key = (normalize_host(base_url), str(name or "").strip())
    with _CAP_LOCK:
        hit = _CAP_CACHE.get(key)
        entry = dict(hit[1]) if hit else {"name": key[1]}
        entry["supports_tools"] = bool(supports)
        _CAP_CACHE[key] = (time.time(), entry)


def cached_supports_tools(name, base_url=None, check_cached_only=False):
    """Return True, False, or None (unknown) for native tool calling."""
    key = (normalize_host(base_url), str(name or "").strip())
    with _CAP_LOCK:
        hit = _CAP_CACHE.get(key)
        if hit and (time.time() - hit[0]) < _CAP_TTL:
            return hit[1].get("supports_tools")
    if check_cached_only:
        return None
    try:
        info = show_model(name, base_url=base_url, timeout=3)
        return info.get("supports_tools")
    except Exception:
        return None


def clear_capability_cache():
    with _CAP_LOCK:
        _CAP_CACHE.clear()


def load_model(name, base_url=None, keep_alive="5m", num_ctx=None, timeout=180):
    """Preload a model into RAM/VRAM via official POST /api/generate (empty prompt)."""
    clean = validate_model_name(name)
    url = normalize_host(base_url) + "/api/generate"
    body = {"model": clean, "prompt": "", "stream": False, "keep_alive": keep_alive}
    if num_ctx and int(num_ctx) > 0:
        body["options"] = {"num_ctx": int(num_ctx)}
    try:
        data = _http_json("POST", url, body, timeout=timeout)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        try:
            exc.close()
        except Exception:
            pass
        raise OllamaError(friendly_error(detail or ("HTTP %d" % exc.code), base_url, clean))
    except Exception as exc:
        raise OllamaError(friendly_error(exc, base_url, clean))
    if data.get("error"):
        raise OllamaError(friendly_error(data["error"], base_url, clean))
    return {"loaded": True, "name": clean, "keep_alive": keep_alive, "done_reason": str(data.get("done_reason") or "load")}


def unload_model(name, base_url=None, timeout=30):
    """Unload a model from RAM/VRAM via official POST /api/generate (keep_alive=0)."""
    clean = validate_model_name(name)
    url = normalize_host(base_url) + "/api/generate"
    body = {"model": clean, "prompt": "", "stream": False, "keep_alive": 0}
    try:
        data = _http_json("POST", url, body, timeout=timeout)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        try:
            exc.close()
        except Exception:
            pass
        raise OllamaError(friendly_error(detail or ("HTTP %d" % exc.code), base_url, clean))
    except Exception as exc:
        raise OllamaError(friendly_error(exc, base_url, clean))
    if data.get("error"):
        raise OllamaError(friendly_error(data["error"], base_url, clean))
    return {"unloaded": True, "name": clean, "done_reason": str(data.get("done_reason") or "unload")}


# ---------- model management ----------

def pull_model(name, base_url=None, on_progress=None, cancel_event=None, timeout=1800):
    """Download a model via streaming POST /api/pull with progress & cancellation."""
    clean = validate_model_name(name)
    url = normalize_host(base_url) + "/api/pull"
    req = urllib.request.Request(
        url,
        data=json.dumps({"name": clean, "stream": True}).encode("utf-8"),
        headers=_auth_headers(),
        method="POST",
    )
    last = {"status": "starting", "completed": 0, "total": 0, "percent": 0, "done": False}
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            for raw in resp:
                if cancel_event is not None and cancel_event.is_set():
                    last["status"] = "cancelled"
                    last["done"] = True
                    if on_progress:
                        on_progress(dict(last))
                    raise OllamaError("Model download cancelled.")
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if ev.get("error"):
                    raise OllamaError(friendly_error(ev["error"], base_url, clean))
                completed = int(ev.get("completed") or 0)
                total = int(ev.get("total") or 0)
                pct = int(round((completed / total) * 100)) if total > 0 else last.get("percent", 0)
                st = str(ev.get("status") or last["status"])
                last = {
                    "status": st,
                    "digest": str(ev.get("digest") or "")[:16],
                    "completed": completed,
                    "total": total,
                    "completed_label": _fmt_bytes(completed),
                    "total_label": _fmt_bytes(total),
                    "percent": min(100, max(0, pct)),
                    "done": st == "success",
                }
                if on_progress:
                    on_progress(dict(last))
    except OllamaError:
        raise
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        try:
            exc.close()
        except Exception:
            pass
        raise OllamaError(friendly_error(detail or ("HTTP %d" % exc.code), base_url, clean))
    except Exception as exc:
        raise OllamaError(friendly_error(exc, base_url, clean))

    clear_capability_cache()
    if last["status"] != "success":
        last["status"] = "success"
        last["percent"] = 100
        last["done"] = True
        if on_progress:
            on_progress(dict(last))
    return last


def delete_model(name, base_url=None, timeout=30):
    """Delete an installed model via DELETE /api/delete."""
    clean = validate_model_name(name)
    url = normalize_host(base_url) + "/api/delete"
    try:
        _http_json("DELETE", url, {"name": clean}, timeout=timeout)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        try:
            exc.close()
        except Exception:
            pass
        raise OllamaError(friendly_error(detail or ("HTTP %d" % exc.code), base_url, clean))
    except Exception as exc:
        raise OllamaError(friendly_error(exc, base_url, clean))
    clear_capability_cache()
    return {"deleted": True, "name": clean}


# ---------- official /api/generate ----------

def generate(model, prompt, base_url=None, options=None, system=None,
             keep_alive=None, on_text=None, cancel_event=None, timeout=600):
    """Run text generation via official POST /api/generate."""
    clean = validate_model_name(model)
    url = normalize_host(base_url) + "/api/generate"
    body = {
        "model": clean,
        "prompt": str(prompt or ""),
        "stream": bool(on_text),
    }
    if system:
        body["system"] = str(system)
    if options:
        body["options"] = dict(options)
    if keep_alive is not None and keep_alive != "":
        body["keep_alive"] = keep_alive

    req = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"), headers=_auth_headers(), method="POST"
    )
    parts = []
    usage = {"input": 0, "output": 0}
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if not on_text:
                data = json.load(resp)
                if data.get("error"):
                    raise OllamaError(friendly_error(data["error"], base_url, clean))
                text = str(data.get("response") or "")
                usage = {
                    "input": int(data.get("prompt_eval_count") or 0),
                    "output": int(data.get("eval_count") or 0),
                }
                return {"text": text, "usage": usage, "model": clean, "done": bool(data.get("done", True))}
            for raw in resp:
                if cancel_event is not None and cancel_event.is_set():
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except ValueError:
                    continue
                if data.get("error"):
                    raise OllamaError(friendly_error(data["error"], base_url, clean))
                piece = data.get("response") or ""
                if piece:
                    parts.append(piece)
                    on_text(piece)
                if data.get("done"):
                    usage["input"] = int(data.get("prompt_eval_count") or usage["input"])
                    usage["output"] = int(data.get("eval_count") or usage["output"])
    except OllamaError:
        raise
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        try:
            exc.close()
        except Exception:
            pass
        raise OllamaError(friendly_error(detail or ("HTTP %d" % exc.code), base_url, clean))
    except Exception as exc:
        raise OllamaError(friendly_error(exc, base_url, clean))

    return {"text": "".join(parts), "usage": usage, "model": clean, "done": True}


# ---------- structured tool-call fallback ----------

def format_fallback_tool_prompt(tools):
    """Build compact structured tool instructions for models without native tool calling."""
    if not tools:
        return ""
    lines = [
        "Tool calling instructions (structured JSON fallback):",
        "When you need to call a tool, respond with one or more blocks using this exact format:",
        "<tool_call>{\"name\": \"tool_name\", \"arguments\": {\"arg\": \"value\"}}</tool_call>",
        "Wait for the tool result before continuing. Only call tools listed below:",
    ]
    for t in tools:
        schema = t.get("input_schema") or {}
        props = list((schema.get("properties") or {}).keys())
        req = set(schema.get("required") or [])
        params = ", ".join(p + ("*" if p in req else "") for p in props)
        lines.append("- %s(%s): %s" % (t["name"], params, (t.get("description") or "")[:120]))
    return "\n".join(lines)


def _normalize_call_obj(obj, allowed_names):
    """Extract normalized tool call dicts from a parsed JSON object."""
    calls = []
    if not isinstance(obj, dict):
        return calls
    if isinstance(obj.get("tool_calls"), list):
        for item in obj["tool_calls"]:
            calls.extend(_normalize_call_obj(item, allowed_names))
        return calls
    if isinstance(obj.get("function"), dict):
        fn = obj["function"]
        name = fn.get("name")
        args = fn.get("arguments")
    else:
        name = obj.get("name") or obj.get("tool")
        args = obj.get("arguments")
        if args is None:
            args = obj.get("input")
        if args is None:
            args = obj.get("parameters")
    if not isinstance(name, str) or (allowed_names and name not in allowed_names):
        return calls
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args = {}
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return calls
    calls.append({"name": name, "input": args})
    return calls


def parse_tool_calls_from_text(text, allowed_names=None):
    """Parse structured tool calls emitted as XML tags or fenced/raw JSON.

    Returns (cleaned_text, calls) where each call is {"id", "name", "input"}.
    Only tool names in `allowed_names` are accepted.
    """
    if not text:
        return "", []
    allowed = set(allowed_names) if allowed_names else None
    found = []
    cleaned = text

    def consume(rx):
        nonlocal cleaned

        def repl(match):
            raw = match.group(1).strip()
            try:
                obj = json.loads(raw)
            except ValueError:
                return match.group(0)
            extracted = _normalize_call_obj(obj, allowed)
            if not extracted:
                return match.group(0)
            for item in extracted:
                found.append({
                    "id": "call_%d" % (len(found) + 1),
                    "name": item["name"],
                    "input": item["input"],
                })
            return ""

        cleaned = rx.sub(repl, cleaned)

    consume(TOOL_TAG_RX)
    if not found:
        consume(FENCED_JSON_RX)
    if not found:
        stripped = text.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                obj = json.loads(stripped)
                extracted = _normalize_call_obj(obj, allowed)
                if extracted:
                    for item in extracted:
                        found.append({
                            "id": "call_%d" % (len(found) + 1),
                            "name": item["name"],
                            "input": item["input"],
                        })
                    cleaned = ""
            except ValueError:
                pass
    return cleaned.strip(), found
