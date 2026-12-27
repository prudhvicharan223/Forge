"""Hardware detection and resource-aware local model recommendations.

Detects OS, CPU, system RAM, disk space, and GPU/VRAM where available using
only the Python standard library (POSIX + macOS + Windows compatible).
"""

import ctypes
import os
import platform
import re
import shutil
import subprocess
from pathlib import Path


def _run_cmd(argv, timeout=4):
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, check=False
        )
        if proc.returncode == 0:
            return (proc.stdout or "").strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ""


def _detect_ram_gb():
    """Return (total_gb, available_gb). Values are 0.0 when unavailable."""
    system = platform.system().lower()
    if system == "linux":
        try:
            info = {}
            with open("/proc/meminfo", "r", encoding="utf-8") as handle:
                for line in handle:
                    if ":" not in line:
                        continue
                    key, val = line.split(":", 1)
                    parts = val.strip().split()
                    if parts and parts[0].isdigit():
                        info[key.strip()] = int(parts[0])  # kB
            total = info.get("MemTotal", 0) / (1024.0 * 1024.0)
            avail = info.get("MemAvailable", info.get("MemFree", 0)) / (1024.0 * 1024.0)
            return round(total, 1), round(avail, 1)
        except OSError:
            return 0.0, 0.0
    if system == "darwin":
        total = 0.0
        avail = 0.0
        raw_total = _run_cmd(["sysctl", "-n", "hw.memsize"])
        if raw_total.isdigit():
            total = int(raw_total) / (1024.0 ** 3)
        vm = _run_cmd(["vm_stat"])
        if vm:
            page_size = 4096
            for line in vm.splitlines():
                if "page size of" in line:
                    digits = "".join(ch for ch in line if ch.isdigit())
                    if digits:
                        page_size = int(digits)
            free_pages = 0
            for key in ("Pages free:", "Pages inactive:", "Pages speculative:"):
                for line in vm.splitlines():
                    if line.startswith(key):
                        digits = "".join(ch for ch in line.split(":", 1)[1] if ch.isdigit())
                        if digits:
                            free_pages += int(digits)
            avail = (free_pages * page_size) / (1024.0 ** 3)
        return round(total, 1), round(avail, 1)
    if system == "windows":
        try:
            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return (
                    round(stat.ullTotalPhys / (1024.0 ** 3), 1),
                    round(stat.ullAvailPhys / (1024.0 ** 3), 1),
                )
        except Exception:
            pass
    return 0.0, 0.0


def _detect_cpu_model():
    system = platform.system().lower()
    if system == "linux":
        try:
            with open("/proc/cpuinfo", "r", encoding="utf-8") as handle:
                for line in handle:
                    if line.lower().startswith("model name"):
                        return line.split(":", 1)[1].strip()
        except OSError:
            pass
    elif system == "darwin":
        name = _run_cmd(["sysctl", "-n", "machdep.cpu.brand_string"])
        if name:
            return name
    proc = platform.processor()
    if proc:
        return proc
    return platform.machine() or "unknown"


def _detect_gpu():
    """Detect GPU vendor/name/VRAM without assuming GPU acceleration exists."""
    # NVIDIA via nvidia-smi
    if shutil.which("nvidia-smi"):
        out = _run_cmd([
            "nvidia-smi",
            "--query-gpu=name,memory.total",
            "--format=csv,noheader,nounits",
        ])
        if out:
            first = out.splitlines()[0]
            parts = [p.strip() for p in first.split(",")]
            name = parts[0] if parts else "NVIDIA GPU"
            vram_gb = 0.0
            if len(parts) > 1:
                try:
                    vram_gb = round(float(parts[1]) / 1024.0, 1)
                except ValueError:
                    pass
            return {
                "available": True,
                "vendor": "nvidia",
                "name": name,
                "vram_gb": vram_gb,
                "backend": "CUDA",
                "gpu_confirmed_for_inference": False,
            }

    # AMD ROCm via rocm-smi
    if shutil.which("rocm-smi"):
        out = _run_cmd(["rocm-smi", "--showproductname"])
        if out:
            name = "AMD GPU"
            for line in out.splitlines():
                if "card series" in line.lower() and ":" in line:
                    name = line.split(":", 1)[1].strip()
                    break
            return {
                "available": True,
                "vendor": "amd",
                "name": name,
                "vram_gb": 0.0,
                "backend": "ROCm",
                "gpu_confirmed_for_inference": False,
            }

    # Apple Silicon unified memory
    if platform.system().lower() == "darwin" and platform.machine().lower() in ("arm64", "aarch64"):
        chip = _run_cmd(["sysctl", "-n", "machdep.cpu.brand_string"]) or "Apple Silicon"
        return {
            "available": True,
            "vendor": "apple",
            "name": chip,
            "vram_gb": 0.0,
            "backend": "Metal (unified memory)",
            "gpu_confirmed_for_inference": False,
        }

    # Intel integrated / discrete GPU detection (Linux lspci / Windows CIM)
    if platform.system().lower() == "linux" and shutil.which("lspci"):
        out = _run_cmd(["lspci"])
        for line in (out or "").splitlines():
            low = line.lower()
            if ("vga" in low or "display" in low or "3d" in low) and "intel" in low:
                name = line.split(":", 2)[-1].strip() if ":" in line else "Intel GPU"
                return {
                    "available": True,
                    "vendor": "intel",
                    "name": name,
                    "vram_gb": 0.0,
                    "backend": "Intel (verify Ollama GPU support via /api/ps)",
                    "gpu_confirmed_for_inference": False,
                }
    elif os.name == "nt":
        out = _run_cmd(["powershell", "-NoProfile", "-Command",
                        "(Get-CimInstance Win32_VideoController | Select-Object -ExpandProperty Name) -join '`n'"])
        for line in (out or "").splitlines():
            low = line.lower()
            if "intel" in low:
                return {
                    "available": True,
                    "vendor": "intel",
                    "name": line.strip(),
                    "vram_gb": 0.0,
                    "backend": "Intel (verify Ollama GPU support via /api/ps)",
                    "gpu_confirmed_for_inference": False,
                }

    return {
        "available": False,
        "vendor": "none",
        "name": "",
        "vram_gb": 0.0,
        "backend": "CPU",
        "gpu_confirmed_for_inference": False,
    }


def detect_hardware(disk_path=None):
    """Detect local machine hardware capabilities safely."""
    total_ram, avail_ram = _detect_ram_gb()
    target = Path(disk_path or Path.home())
    try:
        usage = shutil.disk_usage(str(target))
        disk_total = round(usage.total / (1024.0 ** 3), 1)
        disk_free = round(usage.free / (1024.0 ** 3), 1)
    except OSError:
        disk_total, disk_free = 0.0, 0.0
    gpu = _detect_gpu()
    return {
        "os": platform.system(),
        "os_release": platform.release(),
        "arch": platform.machine(),
        "cpu_count": os.cpu_count() or 1,
        "cpu_model": _detect_cpu_model(),
        "ram_total_gb": total_ram,
        "ram_available_gb": avail_ram,
        "disk_total_gb": disk_total,
        "disk_free_gb": disk_free,
        "gpu": gpu,
    }


MODEL_TIERS = {
    "light": [
        {"name": "qwen2.5-coder:1.5b", "size_label": "~1.0 GB", "ram_gb": 3, "note": "Very fast on CPU / low-RAM machines"},
        {"name": "qwen2.5-coder:3b", "size_label": "~1.9 GB", "ram_gb": 4, "note": "Balanced small coding assistant"},
        {"name": "llama3.2:3b", "size_label": "~2.0 GB", "ram_gb": 4, "note": "General lightweight local model"},
    ],
    "medium": [
        {"name": "qwen2.5-coder:7b", "size_label": "~4.7 GB", "ram_gb": 8, "note": "Strong coding & tool-calling model"},
        {"name": "codellama:7b", "size_label": "~3.8 GB", "ram_gb": 8, "note": "Code generation and explanation"},
        {"name": "deepseek-coder:6.7b", "size_label": "~3.8 GB", "ram_gb": 8, "note": "Solid multi-language coding model"},
    ],
    "large": [
        {"name": "qwen2.5-coder:14b", "size_label": "~9.0 GB", "ram_gb": 16, "note": "High accuracy coding on 16GB+ RAM/VRAM"},
        {"name": "qwen2.5-coder:32b", "size_label": "~19.0 GB", "ram_gb": 28, "note": "Near-frontier local coding (needs 28GB+)"},
        {"name": "codellama:13b", "size_label": "~7.4 GB", "ram_gb": 14, "note": "Strong mid-large coding model"},
    ],
}


def recommend_for_hardware(hw=None):
    """Return tier, recommended models, context window, parallel count, and CPU/GPU guidance."""
    hw = hw or detect_hardware()
    gpu = hw.get("gpu") or {}
    ram_total = float(hw.get("ram_total_gb") or 0.0)
    ram_avail = float(hw.get("ram_available_gb") or ram_total)
    vram = float(gpu.get("vram_gb") or 0.0)
    has_gpu = bool(gpu.get("available"))

    # Effective usable memory for model weights + KV cache
    effective = vram if (has_gpu and vram >= 4.0) else (ram_total or 8.0)

    if effective < 8.0:
        tier = "light"
        ctx = 4096
        parallel = 1
    elif effective < 20.0:
        tier = "medium"
        ctx = 8192 if has_gpu else 4096
        parallel = 2 if has_gpu else 1
    else:
        tier = "large"
        ctx = 16384 if (has_gpu and effective >= 24.0) else 8192
        parallel = 2 if not has_gpu else 3

    if has_gpu:
        if gpu.get("vendor") == "apple":
            guidance = (
                "Apple Silicon detected (%s, Metal unified memory). "
                "Ollama can accelerate models using shared system memory. Leave 4–6 GB free for macOS."
                % gpu.get("name", "Apple Silicon")
            )
        elif gpu.get("vendor") == "intel":
            guidance = (
                "Intel GPU detected (%s). Hardware detection does NOT guarantee Ollama GPU acceleration — "
                "check the Running Models panel (/api/ps) after loading a model to confirm GPU vs CPU execution."
                % gpu.get("name", "Intel GPU")
            )
        elif vram > 0:
            guidance = (
                "GPU detected: %s (%.1f GB VRAM, %s). Models smaller than ~%.1f GB fit fully on GPU "
                "for fast generation; larger models will spill onto CPU and run slower."
                % (gpu.get("name", "GPU"), vram, gpu.get("backend", "GPU"), max(1.0, vram - 1.5))
            )
        else:
            guidance = (
                "GPU detected: %s (%s). Exact VRAM could not be read; start with a medium model and "
                "check the Running Models panel to confirm GPU vs CPU placement."
                % (gpu.get("name", "GPU"), gpu.get("backend", "GPU"))
            )
    else:
        guidance = (
            "No supported GPU detected — Ollama will likely run on CPU (%.1f GB RAM total, %.1f GB available). "
            "Prefer smaller quantized models (1.5B–7B) and keep parallel requests at 1 for responsive speed."
            % (ram_total, ram_avail)
        )

    # Filter out models likely to exhaust available RAM/VRAM or disk space.
    mem_budget = vram if (has_gpu and vram >= 4.0) else (ram_avail if ram_avail > 0 else (ram_total or 8.0))
    disk_free = float(hw.get("disk_free_gb") or 0.0)
    recommended = []
    skipped = []
    for item in MODEL_TIERS[tier]:
        est_ram = float(item.get("ram_gb") or 0.0)
        # Allow a small slack when GPU + system RAM coexist, otherwise stay strictly under budget
        if est_ram > 0 and (ram_total > 0 or vram > 0) and est_ram > max(ram_total, vram, mem_budget) * 0.95:
            skipped.append({"name": item["name"], "reason": "needs ~%d GB RAM/VRAM" % int(est_ram)})
            continue
        if disk_free > 0 and est_ram > 0 and disk_free < (est_ram * 0.9):
            skipped.append({"name": item["name"], "reason": "low disk space (%.1f GB free)" % disk_free})
            continue
        recommended.append(dict(item))
    if not recommended and tier != "light":
        for item in MODEL_TIERS["light"]:
            est_ram = float(item.get("ram_gb") or 0.0)
            if not (disk_free > 0 and disk_free < est_ram):
                recommended.append(dict(item))
    if not recommended:
        recommended = [dict(MODEL_TIERS["light"][0])]

    if hw.get("disk_free_gb") and hw["disk_free_gb"] < 10.0:
        guidance += " Warning: low disk space (%.1f GB free) — check model size before pulling." % hw["disk_free_gb"]
    if skipped:
        guidance += " Skipped %d model(s) to avoid memory/disk exhaustion." % len(skipped)

    return {
        "tier": tier,
        "recommended_ctx": ctx,
        "recommended_parallel": parallel,
        "recommended_models": recommended,
        "skipped_models": skipped,
        "all_tiers": {k: list(v) for k, v in MODEL_TIERS.items()},
        "tier_guide": {
            "light": "Lightweight (1.5B–3B, ~3–4 GB RAM) — responsive on CPU or small GPUs.",
            "medium": "Balanced (6.7B–7B, ~8 GB RAM/VRAM) — strong coding and tool calling.",
            "large": "Advanced (13B–32B, ~14–28+ GB RAM/VRAM) — best quality when memory allows.",
        },
        "inference_backend_note": (
            "Detected hardware is separate from active inference backend. "
            "Load a model and inspect /api/ps to confirm actual GPU vs CPU placement."
        ),
        "execution_guidance": guidance,
    }


def select_best_model_for_task(complexity, installed_models, hw=None):
    """Select the best installed local Ollama model for a task's complexity & hardware.

    Honest about CPU-first systems (including 16 GB RAM + Intel integrated GPU):
    prefers compact 1.5B–3B models for simple tasks and 7B-class models for complex
    tasks when RAM allows, avoiding oversized models that risk OOM or slow swapping.
    """
    names = []
    embed_markers = ("embed", "bge-", "minilm", "rerank")
    for item in installed_models or []:
        name = item.get("name") if isinstance(item, dict) else str(item or "")
        clean = name.strip()
        if not clean:
            continue
        low = clean.lower()
        if any(m in low for m in embed_markers):
            continue
        names.append(clean)
    if not names:
        return {"model": None, "reason": "No suitable local Ollama chat/code models installed."}

    comp = str(complexity or "moderate").lower()
    hw_info = hw or {}
    ram_avail = float(hw_info.get("ram_available_gb") or hw_info.get("ram_total_gb") or 16.0)
    gpu = hw_info.get("gpu") or {}
    has_confirmed_vram = bool(gpu.get("available")) and float(gpu.get("vram_gb") or 0.0) >= 6.0 and gpu.get("vendor") != "intel"

    def param_billions(n):
        m = re.search(r"(\d+(?:\.\d+)?)\s*b\b", n.lower())
        return float(m.group(1)) if m else 7.0

    def is_coder(n):
        low = n.lower()
        return any(k in low for k in ("coder", "code", "codellama", "deepseek-coder", "starcoder", "qwen2.5-coder"))

    scored = []
    for n in names:
        pb = param_billions(n)
        score = 2.0 if is_coder(n) else 0.0
        if comp == "simple":
            # Prefer fast compact models (<=4B)
            score += 4.0 if pb <= 4.0 else (1.5 if pb <= 8.0 else -3.0)
        elif comp == "complex" and (has_confirmed_vram or ram_avail >= 8.0):
            # Prefer capable 6B–8B models on 16 GB RAM CPU-first systems; allow 13B–14B with >=14 GB free or GPU
            if 6.0 <= pb <= 8.5:
                score += 4.5
            elif 8.5 < pb <= 14.0 and (has_confirmed_vram or ram_avail >= 14.0):
                score += 4.0
            elif pb < 6.0:
                score += 1.5
            elif has_confirmed_vram:
                score += 3.0
            else:
                score -= 2.5
        else:
            # Balanced / CPU-first 16 GB RAM: sweet spot is 3B–8B
            score += 4.0 if 3.0 <= pb <= 8.0 else (1.0 if pb < 3.0 else -2.0)
        scored.append((score, pb, n))
    scored.sort(key=lambda x: (-x[0], x[1], x[2]))
    chosen = scored[0][2]
    reason = "Selected %s for %s task (CPU-first safe budget: %.1f GB RAM, confirmed dedicated GPU: %s)." % (
        chosen, comp, ram_avail, "yes" if has_confirmed_vram else "no",
    )
    return {"model": chosen, "reason": reason, "candidates": len(names)}
