"""Cliente HTTP mínimo para la API de Docker, hablando por el socket Unix.

Por qué no `docker run` por CLI ni el SDK:
  - el CLI agrega ~100-200 ms de arranque por invocación, que es del mismo
    orden que las diferencias que este laboratorio quiere medir;
  - así el laboratorio no necesita instalar nada: alcanza con el daemon.

Sólo se usan los endpoints imprescindibles, a propósito.
"""

import http.client
import json
import socket


class DockerError(RuntimeError):
    def __init__(self, method, path, status, body):
        super().__init__(f"{method} {path} -> HTTP {status}: {body[:300]}")
        self.status = status
        self.body = body


class _UnixHTTPConnection(http.client.HTTPConnection):
    """HTTP sobre AF_UNIX: es todo lo que hace falta para el daemon."""

    def __init__(self, socket_path, timeout):
        super().__init__("localhost", timeout=timeout)
        self.socket_path = socket_path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self.socket_path)
        self.sock = sock


class Docker:
    def __init__(self, socket_path, timeout=30.0):
        self.socket_path = socket_path
        self.timeout = timeout

    # ------------------------------------------------------------------ HTTP
    def _call(self, method, path, body=None, timeout=None, raw=False):
        conn = _UnixHTTPConnection(self.socket_path, timeout or self.timeout)
        payload = None
        headers = {"Host": "docker"}
        if body is not None:
            payload = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"

        try:
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            status = resp.status
        finally:
            conn.close()

        if status >= 400:
            raise DockerError(method, path, status, data.decode(errors="replace"))
        if raw:
            return data
        if not data:
            return None
        try:
            return json.loads(data)
        except json.JSONDecodeError:
            return data.decode(errors="replace")

    # ------------------------------------------------------------- endpoints
    def version(self):
        return self._call("GET", "/version")

    def info(self):
        return self._call("GET", "/info")

    def image_digest(self, name):
        try:
            return self._call("GET", f"/images/{name}/json").get("Id")
        except DockerError:
            return None

    def create(self, spec, name=None):
        path = "/containers/create"
        if name:
            path += f"?name={name}"
        return self._call("POST", path, spec)["Id"]

    def start(self, cid):
        return self._call("POST", f"/containers/{cid}/start")

    def wait(self, cid, timeout_s):
        # El daemon bloquea hasta que el contenedor sale; el timeout del socket
        # es el que corta si el sandbox se cuelga.
        return self._call(
            "POST",
            f"/containers/{cid}/wait?condition=not-running",
            timeout=timeout_s + 30,
        )

    def stats(self, cid):
        return self._call("GET", f"/containers/{cid}/stats?stream=false")

    def inspect(self, cid):
        return self._call("GET", f"/containers/{cid}/json")

    def remove(self, cid, force=True):
        return self._call("DELETE", f"/containers/{cid}?force={'1' if force else '0'}")

    def kill(self, cid):
        try:
            return self._call("POST", f"/containers/{cid}/kill")
        except DockerError:
            return None

    # ----------------------------------------------------------------- exec
    def exec_create(self, cid, cmd):
        return self._call(
            "POST",
            f"/containers/{cid}/exec",
            {
                "AttachStdout": True,
                "AttachStderr": True,
                "Tty": False,
                "Cmd": cmd,
            },
        )["Id"]

    def exec_start(self, exec_id, timeout=None):
        """Arranca el exec y espera a que termine (el stream cierra al salir).

        `timeout` es el del socket: si la tool no vuelve, la llamada corta y el
        runner mata el contenedor. Sin timeout, un exec colgado se queda con la
        corrida entera.
        """
        return self._call(
            "POST",
            f"/exec/{exec_id}/start",
            {"Detach": False, "Tty": False},
            raw=True,
            timeout=timeout,
        )

    def exec_inspect(self, exec_id):
        return self._call("GET", f"/exec/{exec_id}/json")
