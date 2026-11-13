"""Registro del agente: una línea JSON por evento, más un resumen legible en consola.

Se usa un logger de módulo (estado global) porque hay un solo log por proceso.
Formato pensado para poder leer dos logs distintos (agente y tool) juntos:
todas las líneas traen `ts` (UTC, ISO), `ts_ns`, `proc`, `event` y `run_id`.
"""

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

_state = {"fh": None, "run_id": None, "silent": False}


def start(path, run_id, silent=False):
    """Abre el archivo de log de la corrida."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _state["fh"] = open(path, "a", encoding="utf-8")
    _state["run_id"] = run_id
    _state["silent"] = silent


def event(name, **data):
    """Registra un evento. Si el logger no se abrió, no hace nada."""
    rec = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "ts_ns": time.time_ns(),
        "proc": "agent",
        "event": name,
    }
    if _state["run_id"]:
        rec["run_id"] = _state["run_id"]
    rec.update({k: v for k, v in data.items() if v is not None})

    fh = _state["fh"]
    if fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        fh.flush()

    if not _state["silent"]:
        print(_format(rec), file=sys.stderr, flush=True)


def _format(rec):
    """Línea de consola corta y alineada: 12:34:56.789 agente evento k=v ..."""
    stamp = rec["ts"][11:23]
    parts = [f"{stamp} {rec['proc']:<5} {rec['event']:<18}"]
    for key, value in rec.items():
        if key in ("ts", "ts_ns", "proc", "event", "run_id"):
            continue
        if isinstance(value, float):
            value = f"{value:.1f}"
        parts.append(f"{key}={value}")
    return " ".join(parts)


def close():
    if _state["fh"]:
        _state["fh"].close()
        _state["fh"] = None
