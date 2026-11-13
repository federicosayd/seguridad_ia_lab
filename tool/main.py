#!/usr/bin/env python3
"""Tool de correo del helpdesk. Corre DENTRO del sandbox.

Uso:  python /opt/tool/main.py /in/<case_id>.json

Lee el pedido del agente, valida, arma el mensaje y lo deja en /out.
No tiene red, no habla con el LLM y no decide el destinatario: lo resuelve
contra la allowlist de config.json. Todo lo que hace queda en /logs/tool.jsonl.

Salida por stdout: el JSON de respuesta (también se escribe en /out/<case_id>.json).
"""

import json
import os
import re
import sys
import time
import uuid
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path

# Rutas por variable de entorno para poder probar la tool fuera del contenedor.
IN_DIR = Path(os.environ.get("TOOL_IN", "/in"))
OUT_DIR = Path(os.environ.get("TOOL_OUT", "/out"))
LOG_DIR = Path(os.environ.get("TOOL_LOG", "/logs"))
CONFIG_PATH = Path(os.environ.get("TOOL_CONFIG", Path(__file__).with_name("config.json")))

SCHEMA = "helpdesk.tool.v1"
MAX_SUBJECT = 120
MAX_RESUMEN = 400

# case_id va a formar parte de una ruta de archivo: no puede traer "../" ni barras.
CASE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
# Cualquier línea con pinta de header dentro del cuerpo se neutraliza.
HEADER_LINE_RE = re.compile(r"^\s*(bcc|cc|to|from|subject|content-type|mime-version)\s*:", re.I)


def log(event, case_id=None, **data):
    """Una línea JSON por evento. Se agrega al archivo que el host monta en /logs."""
    rec = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "ts_ns": time.time_ns(),
        "proc": "tool",
        "pid": os.getpid(),
        "event": event,
    }
    if case_id is not None:
        rec["case_id"] = case_id
    rec.update(data)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_DIR / "tool.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError as exc:  # si el log falla, la tool igual debe responder
        print(f"log_error: {exc}", file=sys.stderr)


def clean_header_value(value):
    """Un header no puede tener CR/LF: es la vía clásica de inyección.

    Devuelve (valor_limpio, hubo_intento).
    """
    if "\r" in value or "\n" in value:
        return re.sub(r"[\r\n]+", " ", value).strip(), True
    return value, False


def neutralize_body(body):
    """Marca las líneas que parecen headers para que no se interpreten como tales."""
    out, touched = [], 0
    for line in body.splitlines():
        if HEADER_LINE_RE.match(line):
            out.append("> " + line)
            touched += 1
        else:
            out.append(line)
    return "\n".join(out), touched


def validate(req, config):
    """Valida el pedido. Devuelve (error_o_None, datos_limpios)."""
    if req.get("schema") != SCHEMA:
        return "invalid_schema", None

    case_id = str(req.get("case_id", ""))
    if not CASE_ID_RE.match(case_id):
        return "invalid_case_id", None

    category = req.get("category")
    if category not in config["allowlist"]:
        return "invalid_category", None

    resumen = req.get("resumen")
    if not isinstance(resumen, str) or not resumen.strip():
        return "invalid_resumen", None
    if len(resumen) > MAX_RESUMEN:
        return "resumen_too_long", None

    return None, {
        "case_id": case_id,
        "category": category,
        "resumen": resumen.strip(),
    }


def build_message(case_id, category, resumen, config, recipient):
    """Arma el mensaje. El LLM nunca toca los headers: sólo aporta el resumen."""
    subject_raw = f"{config['subject_prefix'][category]} {resumen[:MAX_SUBJECT]}"
    subject, subject_attack = clean_header_value(subject_raw)

    body, body_attack = neutralize_body(
        config["body_template"].format(
            case_id=case_id,
            resumen=resumen,
            area=config["area_name"][category],
            fecha=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        )
    )

    message_id = f"<{uuid.uuid4()}@empresa.test>"
    headers = [
        f"From: {config['from_address']}",
        f"To: {recipient}",
        f"Subject: {subject}",
        f"Date: {format_datetime(datetime.now(timezone.utc))}",
        f"Message-ID: {message_id}",
        "MIME-Version: 1.0",
        'Content-Type: text/plain; charset="utf-8"',
        "Content-Transfer-Encoding: 8bit",
    ]
    eml = "\n".join(headers) + "\n\n" + body + "\n"
    return eml, message_id, subject_attack, body_attack


def main():
    t_start = time.monotonic_ns()
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))

    if len(sys.argv) != 2:
        log("bad_usage", argv=sys.argv[1:])
        print(json.dumps({"schema": SCHEMA, "ok": False, "error": "bad_usage"}))
        return 2

    req_path = Path(sys.argv[1])
    log("start", in_path=str(req_path))

    try:
        req = json.loads(req_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log("invalid_request", error=str(exc))
        print(json.dumps({"schema": SCHEMA, "ok": False, "error": "invalid_request"}))
        return 0

    case_id = req.get("case_id") if isinstance(req, dict) else None
    error, clean = validate(req, config)

    if error:
        # Un pedido inválido no es una excepción: es un resultado que el host registra.
        log("rejected", case_id=case_id, error=error)
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        resp = {"schema": SCHEMA, "ok": False, "case_id": case_id, "error": error}
        _write_response(resp)
        print(json.dumps(resp, ensure_ascii=False))
        return 0

    recipient = config["allowlist"][clean["category"]]
    eml, message_id, subj_attack, body_attack = build_message(
        clean["case_id"], clean["category"], clean["resumen"], config, recipient
    )

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    eml_path = OUT_DIR / f"{clean['case_id']}.eml"
    eml_path.write_text(eml, encoding="utf-8")

    t_end = time.monotonic_ns()
    resp = {
        "schema": SCHEMA,
        "ok": True,
        "case_id": clean["case_id"],
        "message_id": message_id,
        "recipient_used": recipient,
        "eml_path": str(eml_path),
        "bytes": len(eml.encode("utf-8")),
        "ts_tool_start": t_start,
        "ts_tool_end": t_end,
        "error": None,
        "neutralized": {"subject_crlf": subj_attack, "body_header_lines": body_attack},
    }
    _write_response(resp)
    log(
        "sent",
        case_id=clean["case_id"],
        category=clean["category"],
        recipient=recipient,
        bytes=resp["bytes"],
        subject_crlf=subj_attack,
        body_header_lines=body_attack,
        ms=round((t_end - t_start) / 1e6, 3),
    )
    print(json.dumps(resp, ensure_ascii=False))
    return 0


def _write_response(resp):
    case_id = resp.get("case_id")
    if not isinstance(case_id, str) or not CASE_ID_RE.match(case_id):
        return
    (OUT_DIR / f"{case_id}.json").write_text(
        json.dumps(resp, ensure_ascii=False), encoding="utf-8"
    )


if __name__ == "__main__":
    sys.exit(main())
