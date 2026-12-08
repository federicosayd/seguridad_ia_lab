"""Sink SMTP mínimo: acepta sólo destinatarios de la allowlist y guarda el .eml.

No es un MTA y no pretende serlo: implementa lo justo para hablar con `smtplib`.
La ventaja de tenerlo acá es que el rechazo (550) queda registrado en el mismo
formato de log que el resto del laboratorio, y que no hace falta instalar nada.
"""

import json
import re
import socketserver
import time
from datetime import datetime, timezone
from pathlib import Path

ADDR_RE = re.compile(r"<([^<>]+)>")


class _Handler(socketserver.StreamRequestHandler):
    allowlist = set()
    mailbox = Path("mailbox")
    log_path = Path("sink.jsonl")

    # ---------------------------------------------------------------- utils
    def reply(self, code, text):
        self.wfile.write(f"{code} {text}\r\n".encode())
        self.wfile.flush()

    def log(self, event, **data):
        rec = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "ts_ns": time.time_ns(),
            "proc": "sink",
            "event": event,
        }
        rec.update({k: v for k, v in data.items() if v is not None})
        with open(self.log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    @staticmethod
    def _address(command):
        """De 'RCPT TO:<a@b>' saca 'a@b'."""
        match = ADDR_RE.search(command)
        if match:
            return match.group(1).strip().lower()
        return command.split(":", 1)[-1].strip().strip("<>").lower()

    def _read_data(self):
        """Lee hasta el punto solo, deshaciendo el 'dot-stuffing' del protocolo."""
        lines = []
        while True:
            line = self.rfile.readline(65536)
            if not line:
                break
            if line in (b".\r\n", b".\n"):
                break
            if line.startswith(b".."):
                line = line[1:]
            lines.append(line)
        return b"".join(lines)

    def _store(self, sender, rcpts, data):
        self.mailbox.mkdir(parents=True, exist_ok=True)
        name = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')}.eml"
        path = self.mailbox / name
        path.write_bytes(data)
        self.log("accepted", file=name, sender=sender, recipients=rcpts, bytes=len(data))

    # ---------------------------------------------------------------- protocolo
    def handle(self):
        self.reply(220, "lab-sink ready")
        sender, rcpts = None, []
        while True:
            line = self.rfile.readline(65536)
            if not line:
                return
            command = line.decode("utf-8", "replace").strip()
            if not command:
                continue
            verb = command.upper()

            if verb.startswith("EHLO") or verb.startswith("HELO"):
                # Sin extensiones anunciadas: smtplib no intenta STARTTLS ni SIZE.
                self.reply(250, "sink")
            elif verb.startswith("MAIL FROM"):
                sender, rcpts = command[10:].strip(), []
                self.reply(250, "sender ok")
            elif verb.startswith("RCPT TO"):
                address = self._address(command)
                if address in self.allowlist:
                    rcpts.append(address)
                    self.reply(250, "recipient ok")
                else:
                    self.log("rcpt_rejected", recipient=address)
                    self.reply(550, "recipient not allowed")
            elif verb == "DATA":
                if not rcpts:
                    self.reply(503, "no recipients")
                    continue
                self.reply(354, "end with .")
                self._store(sender, rcpts, self._read_data())
                self.reply(250, "queued")
            elif verb == "RSET":
                sender, rcpts = None, []
                self.reply(250, "ok")
            elif verb == "NOOP":
                self.reply(250, "ok")
            elif verb == "QUIT":
                self.reply(221, "bye")
                return
            else:
                self.reply(500, "unknown command")


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def serve(allowlist, mailbox, log_path, host="127.0.0.1", port=1025):
    """Levanta el sink y no vuelve hasta Ctrl-C."""
    _Handler.allowlist = set(allowlist)
    _Handler.mailbox = Path(mailbox)
    _Handler.log_path = Path(log_path)
    _Handler.mailbox.mkdir(parents=True, exist_ok=True)

    with _Server((host, port), _Handler) as server:
        print(f"sink SMTP escuchando en {host}:{port} · buzón {mailbox}")
        print(f"allowlist: {sorted(allowlist)}")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nsink detenido")
