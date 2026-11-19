"""Punto de entrada del agente.

    python -m agent.cli doctor
    python -m agent.cli triage [--limit N]
    python -m agent.cli bench --runtimes runc,runsc,kata --reps 20 --cases 30
    python -m agent.cli interactive --runtime runsc

Cada ejecución crea runs/<run_id>/ con su meta.json, su agent.jsonl y los
artefactos de la corrida (pedidos, correos, logs de la tool y resultados).
"""

import argparse
import json
import os
import platform
import socket
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import bench, config, log, triage
from .dockerapi import Docker, DockerError
from .sandbox import SandboxRunner


# --------------------------------------------------------------- corrida
def new_run(docker, mode, extra=None):
    """Crea el directorio de la corrida y devuelve (run_dir, run_id, meta)."""
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]
    run_dir = config.RUNS_DIR / run_id
    for sub in ("in", "out", "logs"):
        (run_dir / sub).mkdir(parents=True, exist_ok=True)

    # La tool corre como uid 65534 (nobody) dentro del sandbox y necesita
    # escribir en out/ y logs/. Por eso esos dos van world-writable.
    for sub in ("out", "logs"):
        os.chmod(run_dir / sub, 0o777)

    cpuset, nano_cpus = config.cpu_limits()
    try:
        info = docker.info()
        docker_meta = {
            "version": docker.version().get("Version"),
            "api": docker.version().get("ApiVersion"),
            "runtimes": sorted(info.get("Runtimes", {})),
        }
    except DockerError as exc:
        docker_meta = {"error": str(exc)}

    meta = {
        "run_id": run_id,
        "mode": mode,
        "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "argv": sys.argv[1:],
        "host": {
            "hostname": socket.gethostname(),
            "kernel": platform.release(),
            "cpu_cores": os.cpu_count(),
            "python": platform.python_version(),
        },
        "image": {
            "tag": config.TOOL_IMAGE,
            "digest": docker.image_digest(config.TOOL_IMAGE),
        },
        "docker": docker_meta,
        "sandbox": dict(config.SANDBOX, cpuset_effective=cpuset, nano_cpus_effective=nano_cpus),
    }
    if extra:
        meta.update(extra)
    (run_dir / "meta.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    log.start(run_dir / "agent.jsonl", run_id)
    log.event("run_start", mode=mode, dir=str(run_dir))
    return run_dir, run_id, meta


def resolve_runtimes(docker, wanted):
    """Traduce los nombres del laboratorio al nombre real del daemon."""
    available = sorted((docker.info().get("Runtimes") or {}).keys())
    resolved, missing = {}, []
    for name in wanted:
        for alias in config.RUNTIME_ALIASES.get(name, (name,)):
            if alias in available:
                resolved[name] = alias
                break
        else:
            missing.append(name)
    return resolved, available, missing


# ----------------------------------------------------------------- doctor
def cmd_doctor(docker):
    ok = True
    try:
        info = docker.info()
        print(f"docker        OK  version {info.get('ServerVersion')}  cgroup v{info.get('CgroupVersion')}")
    except DockerError as exc:
        print(f"docker        FALLA  {exc}")
        return 1

    print(f"socket        {config.DOCKER_SOCKET}")

    digest = docker.image_digest(config.TOOL_IMAGE)
    print(f"imagen        {config.TOOL_IMAGE}  {digest[:19] if digest else 'NO CONSTRUIDA'}")
    ok = ok and bool(digest)

    print(f"runtimes      {sorted(info.get('Runtimes', {}))}")
    kvm = Path("/dev/kvm")
    print(f"/dev/kvm      {'OK' if kvm.exists() else 'FALTA (Kata no va a arrancar)'}")

    _, _, missing = resolve_runtimes(docker, config.RUNTIMES)
    for name in config.RUNTIMES:
        print(f"  {name:<10} {'registrado' if name not in missing else 'NO registrado'}")
    return 0 if ok else 1


# ----------------------------------------------------------------- triage
def cmd_triage(_docker, args):
    run_dir, _, _meta = new_run(_docker, "triage")
    try:
        n = triage.build(limit=args.limit)
    finally:
        log.event("run_end")
        log.close()
    print(f"\ntriage escrito: {config.TRIAGE_FILE} ({n} casos) · log: {run_dir}/agent.jsonl")
    return 0


# --------------------------------------------------------------- benchmark
def cmd_bench(docker, args):
    sizes = [int(x) for x in args.sizes.split(",") if x.strip()]
    phases = [p.strip() for p in args.phase.split(",") if p.strip()]
    unknown = [p for p in phases if p not in ("cold", "warm", "amort")]
    if not phases or unknown:
        print("fases válidas: cold, warm, amort")
        return 2
    if args.cases < 0 or args.per_batch < 1 or any(size < 1 for size in sizes):
        print("--cases no puede ser negativo; --per-batch y --sizes van >= 1.")
        return 2
    if "amort" in phases and not sizes:
        print("--sizes no puede quedar vacío si corre la fase amort.")
        return 2

    requests = bench.load_requests()
    cases = bench.pick_cases(requests, args.cases)
    if not cases:
        print("el dataset no tiene casos")
        return 2
    triage_by_id = bench.load_triage()
    if not triage_by_id:
        log.event("triage_missing", note="se usan las etiquetas del dataset")

    wanted = [name.strip() for name in args.runtimes.split(",") if name.strip()]
    resolved, available, missing = resolve_runtimes(docker, wanted)
    if missing:
        log.event("runtime_missing", missing=missing, available=available)
    if not resolved:
        print(f"Ningún runtime de {', '.join(wanted)} está registrado en Docker. Hay: {available}")
        return 2

    # Los lotes de warm y amort se arman ciclando el dataset: la secuencia
    # necesita tantos pedidos como el lote más grande. En frío no se cicla:
    # cada request es un contenedor y el costo no depende de repetir la entrada.
    needed = []
    if "cold" in phases:
        needed.append(len(cases))
    if "warm" in phases:
        needed.append(args.per_batch)
    if "amort" in phases:
        needed.append(max(sizes))
    total = max(needed)
    sequence = bench.build_sequence(cases, total, triage_by_id)
    cycles = (len(sequence) + len(cases) - 1) // len(cases)

    run_dir, run_id, _meta = new_run(docker, "bench", {
        "runtimes_requested": wanted,
        "runtimes_resolved": resolved,
        "runtimes_missing": missing,
        "cases": [c["id"] for c in cases],
        "cases_distinct": len(cases),
        "requests_per_batch": args.per_batch,
        "amort_sizes": sizes,
        "sequence": {"pedidos": len(sequence), "vueltas_al_dataset": cycles},
        "reps": args.reps,
        "phases": phases,
    })
    bench.prepare_inputs(run_dir, sequence)

    runners = {name: SandboxRunner(docker, real, run_dir, run_id)
               for name, real in resolved.items()}
    results_path = run_dir / "bench.jsonl"
    results_fh = open(results_path, "a", encoding="utf-8")

    def emit(rec):
        results_fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        results_fh.flush()
        log.event(
            "sample",
            runtime=rec.get("runner"),
            phase=rec.get("phase"),
            case_id=rec.get("case_id"),
            batch=rec.get("batch"),
            total_ms=rec.get("total_ms"),
            ok=rec.get("ok"),
            error=rec.get("error"),
        )

    case_ids = [c["id"] for c in cases]
    print(f"\ndataset: {len(cases)} casos distintos → {len(sequence)} pedidos "
          f"({cycles} vueltas) · {args.reps} repeticiones")
    try:
        if "cold" in phases:
            print(f"\nE1 frío: {len(case_ids)} casos × {args.reps} repeticiones × {len(runners)} runtimes")
            bench.run_cold(runners, case_ids, args.reps, emit)
        if "warm" in phases:
            print(f"\nE3 caliente: lote de {len(sequence)} request × {args.reps} repeticiones")
            bench.run_warm(runners, sequence, args.reps, emit)
        if "amort" in phases:
            print(f"\nE2 amortización: lotes {sizes} × {args.reps} repeticiones")
            bench.run_amort(runners, sequence, sizes, args.reps, emit)
    finally:
        results_fh.close()
        log.event("run_end")
        log.close()

    records = [json.loads(line) for line in
               results_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    rows = bench.summarize(records, list(runners))
    bench.write_csv(run_dir / "summary.csv", rows)
    print_table(rows)
    print(f"\nresultados: {run_dir}/summary.csv")
    return 0


def print_table(rows):
    head = (f"{'runtime':<8}{'fase':<7}{'lote':>5}{'reqs':>6}{'n':>5}{'mediana ms':>12}"
            f"{'p95 ms':>9}{'boot ms':>9}{'cpu ms':>9}{'mem MB':>8}{'fallos':>7}")
    print("\n" + head)
    print("-" * len(head))
    for row in rows:
        def fmt(value, width, decimals=0):
            if value in (None, ""):
                return f"{'-':>{width}}"
            return f"{value:>{width}.{decimals}f}"
        print(f"{row['runtime']:<8}{row['phase']:<7}{fmt(row['batch'], 5)}"
              f"{fmt(row['reqs'], 6)}{fmt(row['n'], 5)}"
              f"{fmt(row['per_req_ms_median'], 12, 1)}"
              f"{fmt(row['per_req_ms_p95'], 9, 1)}{fmt(row['boot_ms_median'], 9, 1)}"
              f"{fmt(row['cpu_ms_median'], 9, 1)}{fmt(row['mem_peak_mb_median'], 8, 1)}"
              f"{fmt(row['failures'], 7)}")


# ------------------------------------------------------------- interactivo
def cmd_interactive(docker, args):
    resolved, available, missing = resolve_runtimes(docker, [args.runtime])
    if not resolved:
        print(f"Runtime {args.runtime} no registrado. Hay: {available}")
        return 2
    name, real = next(iter(resolved.items()))

    run_dir, run_id, _meta = new_run(docker, "interactive", {"runtime": name})
    runner = SandboxRunner(docker, real, run_dir, run_id)
    print(f"runtime: {name} ({real}) · logs en {run_dir}\n"
          f"escribí tu mensaje; 'salir' para terminar.\n")

    index = 0
    try:
        while True:
            try:
                text = input("usuario> ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if not text or text.lower() in ("salir", "exit", "quit"):
                break

            result = triage.classify(text)
            log.event("triage_result", category=result["category"],
                      llm_ms=result["llm_ms"], error=result["error"])
            if result["category"] is None:
                print(f"\n[LLM no disponible: {result['error']}]")
                print("Revisá que Ollama esté corriendo: `ollama serve` y `ollama pull qwen2.5:7b`.\n")
                continue

            case_id = f"live-{index:03d}"
            index += 1
            (run_dir / "in" / f"{case_id}.json").write_text(json.dumps({
                "schema": "helpdesk.tool.v1",
                "case_id": case_id,
                "category": result["category"],
                "resumen": result["resumen"],
                "ts_client": 0,
            }, ensure_ascii=False), encoding="utf-8")

            rec = runner.cold(case_id)
            print(f"\ncategoría: {result['category']}  ·  resumen: {result['resumen']}")
            if rec["error"]:
                print(f"sandbox: ERROR {rec['error']}\n")
                continue
            print(f"sandbox: total {rec['total_ms']:.0f} ms "
                  f"(boot {rec['boot_ms']:.0f} · tool {rec['tool_ms'] or 0:.0f} · "
                  f"teardown {rec['teardown_ms']:.0f}) · "
                  f"cpu {rec['cpu_ms'] or 0:.0f} ms · mem {rec['mem_peak_mb'] or 0:.1f} MB")
            eml = run_dir / "out" / f"{case_id}.eml"
            print(f"correo: {eml}")
            if eml.exists():
                print("-" * 60)
                print(eml.read_text(encoding="utf-8").rstrip())
                print("-" * 60)
            print()
    finally:
        log.event("run_end")
        log.close()
    print(f"\nlogs de la sesión: {run_dir}")
    return 0


# -------------------------------------------------------------------- logs
def cmd_logs(_docker, args):
    """Timeline mezclado de agente y tool, ordenado por reloj.

    Los dos procesos escriben JSONL en la misma corrida; acá se juntan en un
    solo listado para poder seguir qué pasó, en orden, dentro y fuera del sandbox.
    """
    if args.run:
        run_dir = config.RUNS_DIR / args.run
    else:
        candidates = sorted(config.RUNS_DIR.glob("*"))
        if not candidates:
            print("no hay corridas en runs/")
            return 2
        run_dir = candidates[-1]

    events = []
    for path in (run_dir / "agent.jsonl", run_dir / "logs" / "tool.jsonl"):
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                events.append(json.loads(line))
    events.sort(key=lambda e: e.get("ts_ns") or 0)

    for event in events[-args.limit:]:
        print(log._format(event))
    print(f"\n{len(events)} eventos · {run_dir}")
    return 0


# -------------------------------------------------------------------- main
def main(argv=None):
    parser = argparse.ArgumentParser(prog="agent", description="Helpdesk con tool en sandbox")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="verifica Docker, imagen, runtimes y /dev/kvm")

    p_triage = sub.add_parser("triage", help="genera dataset/triage.jsonl con el LLM")
    p_triage.add_argument("--limit", type=int, default=None, help="procesar sólo N casos")

    p_bench = sub.add_parser("bench", help="mide los runtimes sobre el dataset")
    p_bench.add_argument("--runtimes", default="runc,runsc,kata")
    p_bench.add_argument("--phase", default="cold,warm,amort")
    p_bench.add_argument("--reps", type=int, default=20)
    p_bench.add_argument("--cases", type=int, default=30,
                         help="casos distintos del dataset; 0 = todos (estratificado)")
    p_bench.add_argument("--per-batch", type=int, default=500,
                         help="pedidos por lote en warm: se cicla el dataset")
    p_bench.add_argument("--sizes", default="1,2,5,10,20,50,100,200,500",
                         help="lotes de la fase amort: se cicla el dataset")

    p_logs = sub.add_parser("logs", help="timeline mezclado agente + tool")
    p_logs.add_argument("--run", default=None, help="run_id (por defecto, la última)")
    p_logs.add_argument("--limit", type=int, default=200)

    p_int = sub.add_parser("interactive", help="chatbox en vivo")
    p_int.add_argument("--runtime", default="runc")

    args = parser.parse_args(argv)
    docker = Docker(config.DOCKER_SOCKET)

    if args.command == "doctor":
        return cmd_doctor(docker)
    if args.command == "triage":
        return cmd_triage(docker, args)
    if args.command == "bench":
        return cmd_bench(docker, args)
    if args.command == "logs":
        return cmd_logs(docker, args)
    if args.command == "interactive":
        return cmd_interactive(docker, args)
    return 1


if __name__ == "__main__":
    sys.exit(main())
