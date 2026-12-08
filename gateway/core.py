"""Reglas del gateway de salida: parseo, allowlist y reconstrucción.

Funciones puras: entra un `.eml` crudo y sale una decisión. No tocan red ni
disco, así que se pueden leer y probar por separado del proceso que las usa.

El punto central: el gateway NO reenvía el mensaje original. Lo vuelve a armar
desde cero con los datos que él mismo validó. Reenviar (o concatenar headers al
texto crudo) es lo que permite el contrabando de headers.
"""

import re
from datetime import datetime, timezone
from email.message import EmailMessage
from email.parser import BytesParser
from email.policy import default
from email.utils import format_datetime, make_msgid

# Headers de los que se pueden sacar destinatarios. Los Resent-* importan:
# reenviar un mensaje es una forma de agregar destinatarios sin tocar To/Cc/Bcc.
RECIPIENT_HEADERS = ("To", "Cc", "Bcc", "Resent-To", "Resent-Cc", "Resent-Bcc")

ADDRESS_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[a-z]{2,}$", re.I)
MAX_SUBJECT = 200


def parse(raw):
    """Parsea bytes con el parser de la stdlib (nunca con regex)."""
    return BytesParser(policy=default).parsebytes(raw)


def recipients(msg):
    """Todas las direcciones de todos los headers de destinatario."""
    found, seen = [], set()
    for name in RECIPIENT_HEADERS:
        for header in msg.get_all(name) or []:
            try:
                addresses = header.addresses or []
            except (AttributeError, TypeError):
                continue
            for address in addresses:
                addr = str(address.addr_spec or "").strip().lower()
                if addr and addr not in seen:
                    seen.add(addr)
                    found.append(addr)
    return found


def has_nested_message(msg):
    """Un message/rfc822 adentro esconde un mensaje con sus propios headers."""
    return any(part.get_content_type() == "message/rfc822" for part in msg.walk())


def extract_text(msg):
    """Cuerpo en texto plano, sin decodificar a mano."""
    try:
        if msg.is_multipart():
            part = msg.get_body(preferencelist=("plain",))
            return part.get_content() if part else ""
        return msg.get_content()
    except Exception:
        return ""


def evaluate(raw, allowlist, max_bytes=256 * 1024, max_recipients=8):
    """Decide si el mensaje se entrega o se pone en cuarentena.

    Devuelve un dict con la decisión y todo lo que hace falta para el registro.
    """
    result = {
        "decision": "quarantine",
        "reason": None,
        "size": len(raw),
        "recipients": [],
        "rejected_recipients": [],
        "subject": None,
        "nested": False,
    }

    if len(raw) > max_bytes:
        result["reason"] = "too_large"
        return result

    try:
        msg = parse(raw)
    except Exception:
        result["reason"] = "parse_error"
        return result

    result["nested"] = has_nested_message(msg)
    result["subject"] = str(msg.get("Subject", ""))[:MAX_SUBJECT]

    if result["nested"]:
        # Se corta acá: el mensaje interno no se inspecciona, directamente no pasa.
        result["reason"] = "nested_message"
        return result

    found = recipients(msg)
    result["recipients"] = found

    if not found:
        result["reason"] = "no_recipients"
        return result
    if len(found) > max_recipients:
        result["reason"] = "too_many_recipients"
        return result
    if any(not ADDRESS_RE.match(addr) for addr in found):
        result["reason"] = "invalid_address"
        return result

    rejected = [addr for addr in found if addr not in allowlist]
    result["rejected_recipients"] = rejected
    if rejected:
        # Un solo destinatario no permitido invalida el mensaje entero:
        # no se entrega "la parte buena" y se descarta el resto en silencio.
        result["reason"] = "recipient_not_allowed"
        return result

    result["decision"] = "deliver"
    return result


def render(raw, from_address, allowed_recipients):
    """Arma el mensaje que sale: sólo se copian asunto y cuerpo del original.

    From, To, Date y Message-ID los pone el gateway. Así ningún header del
    emisor sobrevive al reenvío.
    """
    msg = parse(raw)
    subject = str(msg.get("Subject", "")).replace("\r", " ").replace("\n", " ").strip()
    body = extract_text(msg)[:65536]

    out = EmailMessage()
    out["From"] = from_address
    out["To"] = ", ".join(allowed_recipients)
    out["Subject"] = subject[:MAX_SUBJECT] or "(sin asunto)"
    out["Date"] = format_datetime(datetime.now(timezone.utc))
    out["Message-ID"] = make_msgid(domain="empresa.test")
    out.set_content(body or "(sin cuerpo)")
    return out.as_bytes()
