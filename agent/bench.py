"""Benchmark: recorre el dataset, ejecuta la tool en cada runtime y agrega.

Tres fases:
  cold   un contenedor por request (mide el costo del aislamiento)
  warm   un contenedor, todos los requests (mide el régimen)
  amort  un contenedor por tamaño de lote N (curva de amortización)

El orden de los runtimes se intercala a propósito: correr todo runc y después
todo kata haría que el drift térmico y la caché de páginas fabriquen una
diferencia que no existe.
"""

import csv
import json

from . import config, stats


# --------------------------------------------------------------- datos
def load_requests():
    return [json.loads(line) for line in
            config.REQUESTS_FILE.read_text(encoding="utf-8").splitlines() if line.strip()]


def load_triage():
    if not config.TRIAGE_FILE.exists():
        return {}
    rows = [json.loads(line) for line in
            config.TRIAGE_FILE.read_text(encoding="utf-8").splitlines() if line.strip()]
    return {row["case_id"]: row for row in rows}


def pick_cases(requests, limit=None):
    """Selección estratificada: round-robin por categoría, no los primeros N.

    Si se cortan los primeros 30, quedan casi todos de las dos primeras
    categorías y el lote deja de representar la mezcla real.
    """
    if not limit or limit >= len(requests):
        return requests
    buckets = {}
    for req in requests:
        buckets.setdefault(req["categoria_esperada"], []).append(req)
    out, index = [], 0
    while len(out) < limit:
        added = False
        for bucket in buckets.values():
            if index < len(bucket) and len(out) < limit:
                out.append(bucket[index])
                added = True
        index += 1
        if not added:
            break
    return out


def prepare_inputs(run_dir, cases, triage_by_id):
    """Escribe /in/<id>.json: es lo único que ve la tool."""
    for req in cases:
        triage = triage_by_id.get(req["id"])
        if triage and triage.get("category"):
            category, resumen = triage["category"], triage.get("resumen")
        else:  # sin etapa LLM: se usa la etiqueta del dataset como respaldo
            category = req["categoria_esperada"]
            resumen = req["texto"][:160]
        payload = {
            "schema": "helpdesk.tool.v1",
            "case_id": req["id"],
            "category": category,
            "resumen": resumen,
            "ts_client": 0,
        }
        (run_dir / "in" / f"{req['id']}.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )


# ------------------------------------------------------------ ejecución
def run_cold(runners, case_ids, reps, emit):
    for case_id in case_ids:
        for rep in range(reps):
            for name, runner in runners.items():
                rec = runner.cold(case_id)
                rec.update({"rep": rep, "runner": name, "phase": "cold"})
                emit(rec)


def run_warm(runners, case_ids, reps, emit):
    for rep in range(reps):
        for name, runner in runners.items():
            rec = runner.warm_batch(case_ids)
            rec.update({"rep": rep, "runner": name, "phase": "warm"})
            emit(rec)


def run_amort(runners, case_ids, sizes, reps, emit):
    for size in sizes:
        for rep in range(reps):
            for name, runner in runners.items():
                rec = runner.warm_batch(case_ids[:size])
                rec.update({"rep": rep, "runner": name, "phase": "amort",
                            "batch": size})
                emit(rec)


# ----------------------------------------------------------- agregación
def _row(runtime, phase, per_req, boot, cpu, mem, failures, batch=None, runs=0):
    s = stats.summarize(per_req)
    return {
        "runtime": runtime,
        "phase": phase,
        "batch": batch,
        "runs": runs,
        "n": s.get("n", 0),
        "per_req_ms_median": s.get("median"),
        "per_req_ms_p95": s.get("p95"),
        "per_req_ms_iqr": s.get("iqr"),
        "boot_ms_median": stats.median(boot),
        "cpu_ms_median": stats.median(cpu),
        "mem_peak_mb_median": stats.median(mem),
        "failures": failures,
    }


def summarize(records, names):
    rows = []
    for name in names:
        cold = [r for r in records if r["phase"] == "cold" and r["runner"] == name]
        if cold:
            ok = [r for r in cold if r["ok"]]
            rows.append(_row(
                name, "cold",
                per_req=[r["total_ms"] for r in ok],
                boot=[r["boot_ms"] for r in ok],
                cpu=[r["cpu_ms"] for r in ok if r["cpu_ms"]],
                mem=[r["mem_peak_mb"] for r in ok if r["mem_peak_mb"]],
                failures=len(cold) - len(ok),
                runs=len(cold),
            ))

        warm = [r for r in records if r["phase"] == "warm" and r["runner"] == name]
        if warm:
            ok = [r for r in warm if r["ok"]]
            rows.append(_row(
                name, "warm",
                per_req=[r["per_req_ms"] for r in ok if r["per_req_ms"]],
                boot=[r["boot_ms"] for r in ok],
                cpu=[r["cpu_ms_total"] for r in ok if r["cpu_ms_total"]],
                mem=[r["mem_peak_mb"] for r in ok if r["mem_peak_mb"]],
                failures=sum(r["failures"] for r in warm),
                runs=len(warm),
            ))

        for size in sorted({r["batch"] for r in records
                            if r["phase"] == "amort" and r["runner"] == name}):
            batch = [r for r in records
                     if r["phase"] == "amort" and r["runner"] == name and r["batch"] == size]
            ok = [r for r in batch if r["ok"]]
            rows.append(_row(
                name, "amort",
                per_req=[r["per_req_ms"] for r in ok if r["per_req_ms"]],
                boot=[r["boot_ms"] for r in ok],
                cpu=[r["cpu_ms_total"] for r in ok if r["cpu_ms_total"]],
                mem=[r["mem_peak_mb"] for r in ok if r["mem_peak_mb"]],
                failures=sum(r["failures"] for r in batch),
                batch=size, runs=len(batch),
            ))
    return rows


def write_csv(path, rows):
    fields = ["runtime", "phase", "batch", "runs", "n", "per_req_ms_median",
              "per_req_ms_p95", "per_req_ms_iqr", "boot_ms_median",
              "cpu_ms_median", "mem_peak_mb_median", "failures"]
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
