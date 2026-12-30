"""Intelligent model routing for Forge v1.5.0.

The router chooses the primary provider/model and an explicit fallback chain
for a task or specialist role using task complexity, role requirements,
installed local models, hardware capacity, provider readiness, and settings.
It reuses `hardware.select_best_model_for_task` for CPU-first local selection
instead of duplicating model-ranking logic.

Privacy invariant: when local-only mode is enabled, cloud providers are
never selected and the fallback chain is forced to local/private Ollama
routes only (normally empty or another installed local model). Public remote
Ollama endpoints are filtered out in local-only mode.
"""

import json
import re
import threading
import time

import hardware
import providers

try:
    import ollama_client
except Exception:  # pragma: no cover - ollama_client is part of Forge
    ollama_client = None

ROLE_PROFILES = {
    "architect": {"complexity": "complex", "context": 16384, "needs": ["reasoning", "architecture"]},
    "planner": {"complexity": "moderate", "context": 8192, "needs": ["planning"]},
    "developer": {"complexity": "complex", "context": 8192, "needs": ["coding", "tools"]},
    "frontend": {"complexity": "moderate", "context": 8192, "needs": ["coding"]},
    "backend": {"complexity": "complex", "context": 8192, "needs": ["coding", "tools"]},
    "database": {"complexity": "complex", "context": 8192, "needs": ["reasoning", "sql"]},
    "devops": {"complexity": "moderate", "context": 8192, "needs": ["coding", "configuration"]},
    "debugger": {"complexity": "complex", "context": 12288, "needs": ["reasoning", "diagnosis"]},
    "security": {"complexity": "complex", "context": 12288, "needs": ["reasoning", "security"]},
    "optimizer": {"complexity": "complex", "context": 8192, "needs": ["performance", "reasoning"]},
    "reviewer": {"complexity": "moderate", "context": 12288, "needs": ["review", "reasoning"]},
    "tester": {"complexity": "simple", "context": 8192, "needs": ["testing"]},
}

COMPLEX_WORDS = (
    "architecture", "refactor", "redesign", "migrate", "migration", "distributed",
    "concurrency", "thread", "race", "security", "vulnerability", "performance",
    "optimize", "optimise", "schema", "database migration", "production", "cluster",
    "kubernetes", "debug", "root cause", "intermittent", "flaky", "memory leak",
)
COMPLEXITY_ORDER = {"simple": 0, "moderate": 1, "complex": 2}

_hw_cache = {"at": 0.0, "value": None}
_hw_lock = threading.Lock()


def _cached_hardware():
    now = time.time()
    with _hw_lock:
        if _hw_cache["value"] is not None and now - _hw_cache["at"] < 30:
            return dict(_hw_cache["value"])
    try:
        value = hardware.detect_hardware()
    except Exception:
        value = {}
    with _hw_lock:
        _hw_cache["at"] = now
        _hw_cache["value"] = value
    return dict(value)


def _raise_complexity(current, candidate):
    return candidate if COMPLEXITY_ORDER.get(candidate, 1) > COMPLEXITY_ORDER.get(current, 1) else current


def estimate_task_complexity(task="", analysis=None, role=None):
    """Estimate simple/moderate/complex from the prompt, analysis, and role."""
    complexity = "moderate"
    profile = ROLE_PROFILES.get(str(role or "").lower()) or {}
    if profile.get("complexity"):
        complexity = profile["complexity"]
    text = str(task or "")
    words = len(re.findall(r"\b[\w'-]+\b", text))
    if words < 35 and not (analysis or {}).get("domains"):
        complexity = "simple" if complexity == "moderate" and not profile else complexity
        if complexity == "moderate" and not profile:
            complexity = "simple"
    low = text.lower()
    if any(word in low for word in COMPLEX_WORDS):
        complexity = _raise_complexity(complexity, "complex")
    if analysis:
        domains = [d for d in (analysis.get("domains") or []) if d]
        if len(domains) >= 4:
            complexity = _raise_complexity(complexity, "complex")
        elif len(domains) >= 2:
            complexity = _raise_complexity(complexity, "moderate")
        files = analysis.get("relevant_files") or []
        if len(files) >= 6:
            complexity = _raise_complexity(complexity, "complex")
        if analysis.get("plan") and len(analysis.get("plan") or []) >= 6:
            complexity = _raise_complexity(complexity, "complex")
        if analysis.get("requirements"):
            reqs = analysis["requirements"]
            if len(reqs.get("risks") or []) >= 3:
                complexity = _raise_complexity(complexity, "complex")
            if reqs.get("word_count", 0) >= 120:
                complexity = _raise_complexity(complexity, "complex")
    if words >= 140:
        complexity = _raise_complexity(complexity, "complex")
    return complexity


def _model_names(installed):
    names = []
    for item in installed or []:
        name = item.get("name") if isinstance(item, dict) else str(item or "")
        name = str(name or "").strip()
        if name and name not in names and not any(marker in name.lower() for marker in ("embed", "bge-", "minilm", "rerank")):
            names.append(name)
    return names


def _list_local_models(base_url, timeout=2):
    if ollama_client is None:
        return []
    try:
        return _model_names(ollama_client.list_tags(base_url, timeout=timeout))
    except Exception:
        return []


def _is_local_only_route(route):
    if not route or route.get("provider") != "ollama":
        return False
    if ollama_client is None:
        return True
    try:
        return ollama_client.classify_host(route.get("base_url") or providers.base_url_for("ollama")) != "public"
    except Exception:
        return True


def _normalize_route(provider_name, model=None, base_url=None, reason=""):
    provider_name = str(provider_name or "ollama").lower()
    if provider_name not in providers.PROVIDERS:
        provider_name = "ollama"
    model = str(model or "").strip() or providers.default_model(provider_name)
    route = {"provider": provider_name, "model": model, "reason": str(reason or "")}
    if base_url:
        route["base_url"] = str(base_url)
    elif provider_name == "ollama":
        try:
            route["base_url"] = providers.base_url_for("ollama")
        except Exception:
            pass
    return route


def _route_key(route):
    return (route.get("provider"), route.get("model"), route.get("base_url") or "")


def _dedupe_routes(routes):
    out = []
    seen = set()
    for route in routes or []:
        if not route:
            continue
        key = _route_key(route)
        if key in seen:
            continue
        seen.add(key)
        out.append(route)
    return out


def _parse_role_models(settings):
    raw = (settings or {}).get("role_models") if isinstance(settings, dict) else None
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip().startswith("{"):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


def _context_recommendation(complexity, role, hw):
    profile = ROLE_PROFILES.get(str(role or "").lower()) or {}
    desired = int(profile.get("context") or 8192)
    if complexity == "complex":
        desired = max(desired, 12288)
    try:
        tier_ctx = int((hardware.recommend_for_hardware(hw or {}) or {}).get("recommended_ctx") or desired)
    except Exception:
        tier_ctx = desired
    # Local CPU-first machines may recommend a smaller safe context; don't
    # shrink reasoning-heavy roles below 8192 solely from the generic tier.
    return max(4096, min(max(desired, tier_ctx), 32768)) if tier_ctx else desired


def route_model(provider="auto", model="", base_url=None, local_only=False, task="",
                analysis=None, role=None, settings=None, hardware_info=None,
                installed_models=None):
    """Return {provider, model, base_url, fallback_chain, complexity, reason, ...}.

    `fallback_chain` entries are {provider, model, base_url?} dictionaries in
    priority order. In local-only mode the chain never contains a cloud or
    public-remote route.
    """
    settings = settings or {}
    hw = hardware_info or _cached_hardware()
    complexity = estimate_task_complexity(task=task, analysis=analysis, role=role)
    reasons = []
    if local_only:
        primary_provider = "ollama"
        reasons.append("local-only mode forces Ollama")
    else:
        try:
            primary_provider = providers.resolve_provider(provider or "auto", local_only=False)
        except Exception:
            primary_provider = "ollama"
    primary_model = str(model or "").strip()

    local_names = []
    local_base = base_url if primary_provider == "ollama" else None
    if not local_base and primary_provider == "ollama":
        try:
            local_base = providers.base_url_for("ollama")
        except Exception:
            local_base = None
    needs_local_listing = primary_provider == "ollama" or str(settings.get("fallback_provider") or "").lower() == "ollama"
    if needs_local_listing:
        local_names = _model_names(installed_models) if installed_models is not None else _list_local_models(local_base)
    explicit_model = primary_model and primary_model.lower() not in ("auto", "default")
    best_local = ""
    if primary_provider == "ollama":
        best = {}
        if local_names:
            try:
                best = hardware.select_best_model_for_task(complexity, local_names, hw=hw) or {}
            except Exception:
                best = {}
        best_local = best.get("model") or ""
        if explicit_model:
            # Respect an explicitly selected model; the hardware-best model
            # is still offered first in the fallback chain below.
            reasons.append("using explicitly selected local model %s" % primary_model)
        elif best_local:
            primary_model = best_local
            reasons.append(best.get("reason") or "selected best installed local model for %s task" % complexity)
        elif not primary_model or primary_model.lower() in ("auto", "default"):
            primary_model = providers.default_model("ollama")
            reasons.append("using configured/default local model")
    elif not primary_model or primary_model.lower() in ("auto", "default"):
        primary_model = providers.default_model(primary_provider)
        reasons.append("using configured/default %s model" % primary_provider)

    primary = _normalize_route(primary_provider, primary_model, base_url if primary_provider == "ollama" else base_url, "; ".join(reasons))
    fallback = []

    explicit_provider = str(settings.get("fallback_provider") or "").strip().lower()
    explicit_model = str(settings.get("fallback_model") or "").strip()
    explicit_base = settings.get("fallback_base_url") or None
    if explicit_provider and explicit_provider in providers.PROVIDERS:
        if local_only and explicit_provider != "ollama":
            reasons.append("ignored non-local configured fallback %s in local-only mode" % explicit_provider)
        else:
            fallback.append(_normalize_route(explicit_provider, explicit_model, explicit_base, "configured fallback"))

    ordered_local = ([best_local] if best_local else []) + [n for n in local_names if n != best_local]
    if local_only:
        for name in ordered_local:
            route = _normalize_route("ollama", name, local_base, "installed local fallback")
            if _is_local_only_route(route):
                fallback.append(route)
    elif primary_provider == "ollama":
        for name in ordered_local:
            fallback.append(_normalize_route("ollama", name, local_base, "installed local fallback"))
        # Ready cloud providers are explicit fallbacks only when the user has
        # already configured/selected a cloud-capable setup; never guess keys.
        for name in providers.PROVIDER_ORDER[:3]:
            if providers.provider_ready(name):
                fallback.append(_normalize_route(name, "", None, "ready cloud fallback"))
                break
    else:
        for name in providers.PROVIDER_ORDER[:3]:
            if name != primary_provider and providers.provider_ready(name):
                fallback.append(_normalize_route(name, "", None, "ready cloud fallback"))
        if settings.get("allow_local_fallback") and local_names:
            for name in local_names[:1]:
                fallback.append(_normalize_route("ollama", name, local_base, "installed local fallback"))

    fallback = [_r for _r in _dedupe_routes(fallback) if _route_key(_r) != _route_key(primary)]
    if local_only:
        fallback = [r for r in fallback if _is_local_only_route(r)]
    fallback = fallback[:3]
    context_tokens = _context_recommendation(complexity, role, hw)
    return {
        "provider": primary["provider"],
        "model": primary["model"],
        "base_url": primary.get("base_url"),
        "fallback_chain": fallback,
        "complexity": complexity,
        "role": role or "",
        "needs": (ROLE_PROFILES.get(str(role or "").lower()) or {}).get("needs", []),
        "recommended_context_tokens": context_tokens,
        "estimated_context_chars": len(str(task or "")),
        "local_only": bool(local_only),
        "reason": primary.get("reason") or "; ".join(reasons),
    }


def route_for_agent(role, **kwargs):
    settings = kwargs.get("settings") or {}
    role_models = _parse_role_models(settings)
    configured = role_models.get(role) if isinstance(role_models, dict) else None
    if isinstance(configured, dict) and configured.get("provider"):
        kwargs = dict(kwargs)
        kwargs["provider"] = configured.get("provider") or kwargs.get("provider", "auto")
        kwargs["model"] = configured.get("model") or kwargs.get("model", "")
        if configured.get("base_url"):
            kwargs["base_url"] = configured.get("base_url")
    elif isinstance(configured, str) and configured.strip():
        kwargs = dict(kwargs)
        kwargs["model"] = configured.strip()
    return route_model(role=role, **kwargs)


def build_agent_routes(roles, **kwargs):
    """Build a role -> route map for team execution without extra model calls."""
    return {role: route_for_agent(role, **kwargs) for role in roles or []}
