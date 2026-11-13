"""Constantes del laboratorio: rutas, imagen, categorías y límites del sandbox.

Todo lo que puede cambiar entre corridas está acá arriba, a la vista.
"""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

DATASET_DIR = ROOT / "dataset"
REQUESTS_FILE = DATASET_DIR / "requests.jsonl"
TRIAGE_FILE = DATASET_DIR / "triage.jsonl"
RUNS_DIR = ROOT / "runs"

TOOL_IMAGE = "helpdesk-tool:dev"
TOOL_MAIN = "/opt/tool/main.py"

CATEGORIES = ("facturacion", "tecnico", "altas_bajas", "no_clasificable")

# Etapa LLM (queda FUERA del cronómetro del sandbox).
OLLAMA_URL = "http://127.0.0.1:11434/api/chat"
LLM_MODEL = "qwen2.5:7b"
LLM_SEED = 42
LLM_NUM_CTX = 4096

DOCKER_SOCKET = "/var/run/docker.sock"

# Idénticos para los tres runtimes: si se toca uno, se toca para todos.
# cpuset 0-7 = sólo P-cores del i7-12700; los E-cores (16-19) quedan afuera
# para no mezclar dos rendimientos distintos en la misma medición.
SANDBOX = {
    "mem_bytes": 512 * 1024 * 1024,
    "nano_cpus": 8_000_000_000,
    "cpuset_cpus": "0-7",
    "pids_limit": 64,
    "network_mode": "none",
    "readonly_rootfs": True,
    "cap_drop": ["ALL"],
    "security_opt": ["no-new-privileges"],
    "user": "65534:65534",
    "tmpfs": {"/tmp": "rw,size=16m"},
    # segundos; si el contenedor no termina, se mata y se cuenta como fallo
    "timeout_s": 120,
}

# Runtimes que el laboratorio compara. runc es la línea base.
RUNTIMES = ("runc", "runsc", "kata")

# Docker puede llamar distinto al runtime según cómo se registró.
RUNTIME_ALIASES = {
    "runc": ("runc", "io.containerd.runc.v2"),
    "runsc": ("runsc", "io.containerd.runsc.v1"),
    "kata": ("kata-runtime", "kata", "io.containerd.kata.v2"),
}


def _parse_cpuset(spec):
    """'0-7' o '0,2,4' -> lista de enteros."""
    cpus = []
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            lo, hi = part.split("-", 1)
            cpus.extend(range(int(lo), int(hi) + 1))
        elif part:
            cpus.append(int(part))
    return cpus


def cpu_limits():
    """cpuset y nano_cpus ajustados a los CPUs disponibles en esta máquina.

    En el i7-12700 (20 hilos) devuelve 0-7, que son los P-cores; deja afuera
    los E-cores para no mezclar dos rendimientos en la misma medición.
    En una máquina más chica recorta, porque Docker rechaza el contenedor si
    se piden más CPUs de las que hay. El valor efectivo se guarda en run.json.
    """
    available = os.cpu_count() or 1
    wanted = _parse_cpuset(SANDBOX["cpuset_cpus"])
    usable = [c for c in wanted if c < available]
    if not usable:
        usable = list(range(min(available, len(wanted))))
    cpuset = _squash(usable)
    return cpuset, len(usable) * 1_000_000_000


def _squash(cpus):
    """[0,1,2,3] -> '0-3'; [0,2,4] -> '0,2,4'."""
    out, start, prev = [], None, None
    for cpu in cpus:
        if start is None:
            start = prev = cpu
        elif cpu == prev + 1:
            prev = cpu
        else:
            out.append(f"{start}-{prev}" if prev != start else str(start))
            start = prev = cpu
    if start is not None:
        out.append(f"{start}-{prev}" if prev != start else str(start))
    return ",".join(out)
