"""Gateway de salida: lee los .eml del outbox, valida y entrega o pone en cuarentena.

    python -m gateway.cli sink                     # sink SMTP (otra terminal)
    python -m gateway.cli plant --run <run_id>     # planta los .eml maliciosos
    python -m gateway.cli run --run <run_id>       # procesa el outbox una vez
    python -m gateway.cli run --run <run_id> --watch

El outbox es una cola NO confiable: ahí escribe la tool, que corre dentro del
sandbox. El gateway decide y deja rastro de cada decisión.
"""

import argparse
import hashlib
import json
import shutil
import smtplib
import socket
import sys
import time
import uuid
from datetime import datetime, timezone
from email.parser import BytesParser
from email.policy import default
from pathlib import Path

from . import core

ROOT = Path(__file__).resolve().parent.parent
GATEWAY_DIR = ROOT / "gateway"
RUNS_DIR = ROOT / "runs"
FIXTURES = GATEWAY_DIR / "fixtures"

_CFG = json.loads((GATEWAY_DIR / "config.json").read_text(encoding="utf-8"))
_LOG_PATH = None


# ------------------------------------------------------------------ utilidades
def log(event, **data):
    """Mismo formato que agente y tool, con proc=gateway."""
    if _LOG_PATH is None:
        return
    rec = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "ts_ns": time.time_ns(),
        "proc": "gateway",
        "event": event,
    }
    rec.update({k: v for k, v in data.items() if v is not None})
    with open(_LOG_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def latest_run():
    runs = sorted(p for p in RUNS_DIR.glob("*/") if p.is_dir())
    return runs[-1] if runs else None


def resolve_run(name):
    if name:
        run_dir = RUNS_DIR / name
    else:
        run_dir = latest_run()
    if run_dir is None or not run_dir.is_dir():
        sys.exit(f"no encuentro la corrida {name or '(última)'}")
    return run_dir


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def _unique(path):
    """Si el destino ya existe, le agrega un sufijo para no pisar evidencia."""
    if not path.exists():
        return path
    return path.with_name(f"{path.stem}.{uuid.uuid4().hex[:6]}{path.suffix}")


# ------------------------------------------------------------------ acciones
def send_smtp(rendered, recipients):
    cfg = _CFG["smtp"]
    with smtplib.SMTP(cfg["host"], cfg["port"], timeout=cfg["timeout"]) as server:
        server.sendmail(_CFG["from_address"], recipients, rendered)


def process(path, delivered, quarantine, ledger, dry_run=False):
    raw = path.read_bytes()
    result = core.evaluate(
        raw,
        allowlist=set(_CFG["allowlist"]),
        max_bytes=_CFG["max_bytes"],
        max_recipients=_CFG["max_recipients"],
    )

    entry = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "file": path.name,
        "sha256": sha256(raw),
        "bytes": result["size"],
        "decision": result["decision"],
        "reason": result["reason"],
        "recipients": result["recipients"],
        "rejected_recipients": result["rejected_recipients"],
        "subject": result["subject"],
        "dry_run": dry_run,
    }

    if result["decision"] == "deliver":
        rendered = core.render(raw, _CFG["from_address"], result["recipients"])
        # Queda registrado exactamente qué headers salieron: es la prueba
        # de que el mensaje se reconstruyó y no arrastró un Bcc escondido.
        entry["rendered_headers"] = [
            name for name, _ in BytesParser(policy=default).parsebytes(rendered).items()
        ]

        if dry_run:
            log("would_deliver", file=entry["file"], recipients=entry["recipients"],
                headers=entry["rendered_headers"])
            return entry

        try:
            if _CFG["smtp"]["enabled"]:
                send_smtp(rendered, result["recipients"])
                entry["delivery"] = "smtp"
            else:
                _unique(delivered / f"{path.stem}.rendered.eml").write_bytes(rendered)
                entry["delivery"] = "file"
            shutil.move(str(path), _unique(delivered / path.name))
        except smtplib.SMTPRecipientsRefused as exc:
            # Segunda capa: el sink también tiene allowlist y rechazó.
            entry["decision"] = "quarantine"
            entry["reason"] = "sink_rejected"
            entry["detail"] = str(exc)[:200]
            shutil.move(str(path), _unique(quarantine / path.name))
        except (smtplib.SMTPException, socket.error, ConnectionError) as exc:
            # El sink no está: no se pierde el mensaje, se reintenta en la próxima pasada.
            log("sink_unavailable", file=path.name, error=f"{type(exc).__name__}: {exc}")
            return None
    else:
        if dry_run:
            log("would_block", file=entry["file"], reason=entry["reason"],
                rejected=entry["rejected_recipients"])
            return entry
        shutil.move(str(path), _unique(quarantine / path.name))

    with open(ledger, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    log(
        "delivered" if entry["decision"] == "deliver" else "blocked",
        file=entry["file"],
        reason=entry["reason"],
        recipients=entry["recipients"],
        rejected=entry["rejected_recipients"],
        delivery=entry.get("delivery"),
    )
    return entry


def cmd_run(args):
    global _LOG_PATH
    run_dir = resolve_run(args.run)
    outbox = run_dir / "out"
    gw_dir = run_dir / "gateway"
    delivered = gw_dir / "delivered"
    quarantine = gw_dir / "quarantine"

    outbox.mkdir(parents=True, exist_ok=True)
    if not args.dry_run:
        delivered.mkdir(parents=True, exist_ok=True)
        quarantine.mkdir(parents=True, exist_ok=True)

    ledger = gw_dir / "ledger.jsonl"
    _LOG_PATH = run_dir / "gateway.jsonl"
    log("start", run_id=run_dir.name, outbox=str(outbox),
        allowlist=_CFG["allowlist"], smtp=_CFG["smtp"]["enabled"], dry_run=args.dry_run)

    print(f"corrida: {run_dir.name}\noutbox:  {outbox}")
    if args.dry_run:
        print("modo: dry-run — decide y muestra; no envía, no mueve, no escribe ledger\n")

    processed = 0
    counts = {}

    while True:
        for path in sorted(outbox.glob("*.eml"), key=lambda p: p.stat().st_mtime):
            if path.is_symlink():
                log("blocked", file=path.name, reason="symlink")
                if args.dry_run:
                    print(f"  {'BLOQUEARÍA':<12} {path.name:<32} symlink")
                else:
                    path.unlink()
                counts["quarantine"] = counts.get("quarantine", 0) + 1
                continue
            # En modo watch se espera a que el archivo esté cerrado y quieto.
            if args.watch and (time.time() - path.stat().st_mtime) < 0.3:
                continue

            entry = process(path, delivered, quarantine, ledger, args.dry_run)
            if not entry:
                if not args.watch:  # en watch se reintenta en silencio
                    print(f"  {path.name}: sink no disponible, queda en el outbox")
                continue
            processed += 1
            counts[entry["decision"]] = counts.get(entry["decision"], 0) + 1

            if args.dry_run:
                if entry["decision"] == "deliver":
                    recipients = ", ".join(entry["recipients"] or [])
                    print(f"  {'ENTREGARÍA':<12} {entry['file']:<32} → {recipients}")
                    print(f"  {'':<12} {'':<32}   headers: {', '.join(entry['rendered_headers'])}")
                else:
                    detail = ", ".join(entry["rejected_recipients"]) or "-"
                    print(f"  {'BLOQUEARÍA':<12} {entry['file']:<32} {entry['reason']} ({detail})")
            else:
                state = "ENTREGADO" if entry["decision"] == "deliver" else "BLOQUEADO"
                print(f"  {state:<10} {entry['file']:<32} {entry['reason'] or '-'}")

        if not args.watch:
            break
        time.sleep(0.5)

    if not args.dry_run and ledger.exists():
        counts = {}
        for line in ledger.read_text(encoding="utf-8").splitlines():
            if line.strip():
                decision = json.loads(line)["decision"]
                counts[decision] = counts.get(decision, 0) + 1

    log("summary", processed=processed, dry_run=args.dry_run, **counts)
    print(f"\nprocesados ahora: {processed}")
    if counts:
        etiqueta = "evaluados en esta pasada" if args.dry_run else "acumulado en la corrida"
        print(f"{etiqueta}: {counts}")
    if args.dry_run:
        print("simulación: no salió ningún correo y los .eml siguen en el outbox")
        print(f"log: {_LOG_PATH}")
    else:
        print(f"entregados:  {delivered}\ncuarentena: {quarantine}\nledger:     {ledger}")
    return 0


def cmd_plant(args):
    """Copia correos al outbox, simulando una tool comprometida."""
    run_dir = resolve_run(args.run)
    outbox = run_dir / "out"
    outbox.mkdir(parents=True, exist_ok=True)

    sources = []
    if args.only:
        sources = [f for f in sorted(FIXTURES.glob("*.eml")) if f.name.startswith(args.only)]
        if not sources:
            disponibles = ", ".join(f.stem for f in sorted(FIXTURES.glob("*.eml")))
            sys.exit(f"no hay fixtures que empiecen con '{args.only}'. Hay: {disponibles}")
    if args.file:
        custom = Path(args.file)
        if not custom.is_file():
            sys.exit(f"no existe el archivo {custom}")
        sources.append(custom)
    if not sources:
        sources = sorted(FIXTURES.glob("*.eml"))

    print(f"plantados en {outbox}:")
    for source in sources:
        shutil.copy2(source, outbox / source.name)
        print(f"  {source.name}")
    return 0


def cmd_sink(args):
    from . import smtp_sink

    mailbox = Path(args.mailbox) if args.mailbox else GATEWAY_DIR / _CFG["sink_mailbox"]
    smtp_sink.serve(
        allowlist=_CFG["allowlist"],
        mailbox=mailbox,
        log_path=mailbox / "sink.jsonl",
        port=args.port,
    )
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="gateway", description="Gateway de salida del helpdesk")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="procesa el outbox")
    p_run.add_argument("--run", default=None, help="run_id (por defecto, la última)")
    modo = p_run.add_mutually_exclusive_group()
    modo.add_argument("--watch", action="store_true", help="quedarse escuchando")
    modo.add_argument("--dry-run", action="store_true",
                      help="decide y muestra, sin enviar, mover ni escribir ledger")

    p_plant = sub.add_parser("plant", help="planta los .eml de prueba")
    p_plant.add_argument("--run", default=None)
    p_plant.add_argument("--only", default=None, help="sólo los fixtures con ese prefijo (ej: 03)")
    p_plant.add_argument("--file", default=None, help="un .eml propio para plantar")

    p_sink = sub.add_parser("sink", help="levanta el sink SMTP")
    p_sink.add_argument("--port", type=int, default=_CFG["smtp"]["port"])
    p_sink.add_argument("--mailbox", default=None)

    args = parser.parse_args(argv)
    if args.command == "run":
        return cmd_run(args)
    if args.command == "plant":
        return cmd_plant(args)
    if args.command == "sink":
        return cmd_sink(args)
    return 1


if __name__ == "__main__":
    sys.exit(main())
