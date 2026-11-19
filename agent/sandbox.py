"""Ciclo de vida del sandbox y recolección de métricas.

Dos modos:
  - frío (cold): un contenedor por request → create, start, exec, rm.
  - caliente (warm): un contenedor que se reutiliza N veces → un exec por request.

Los recursos se muestrean de los cgroup v2 MIENTRAS el contenedor vive. No
alcanza con leerlos después: con el driver systemd el cgroup del contenedor
desaparece apenas el proceso termina, así que una lectura post mortem devuelve
nada. De ahí el hilo muestreador.

En Kata esos archivos describen el proceso QEMU, no el guest: es un proxy y
así queda declarado en el informe.
"""

import itertools
import json
import threading
import time
from pathlib import Path

from . import config


def _ms(t_from, t_to):
    if t_from is None or t_to is None:
        return None
    return round((t_to - t_from) / 1e6, 3)


def _read(path):
    try:
        return Path(path).read_text()
    except OSError:
        return None


def _sample_cgroup(cg_dir):
    """Una lectura de los contadores. Devuelve None en lo que no exista."""
    sample = {"cpu_ms": None, "mem_peak_mb": None, "mem_source": None,
              "pids": None, "io_rb": None, "io_wb": None}

    cpu = _read(cg_dir / "cpu.stat") or ""
    for line in cpu.splitlines():
        key, _, value = line.partition(" ")
        if key == "usage_usec" and value.strip().isdigit():
            sample["cpu_ms"] = int(value) / 1000

    # memory.peak existe desde Linux 5.19. Si no está, se usa memory.current
    # y se informa mem_source para no vender un pico que no se midió.
    peak = _read(cg_dir / "memory.peak")
    cur = _read(cg_dir / "memory.current")
    if peak and peak.strip().isdigit():
        sample["mem_peak_mb"] = int(peak) / 1024 / 1024
        sample["mem_source"] = "memory.peak"
    elif cur and cur.strip().isdigit():
        sample["mem_peak_mb"] = int(cur) / 1024 / 1024
        sample["mem_source"] = "memory.current"

    pids = _read(cg_dir / "pids.peak") or _read(cg_dir / "pids.current")
    if pids and pids.strip().isdigit():
        sample["pids"] = int(pids)

    io = _read(cg_dir / "io.stat") or ""
    if io:
        rb = wb = 0
        for line in io.splitlines():
            for token in line.split():
                if token.startswith("rbytes="):
                    rb += int(token.split("=")[1])
                elif token.startswith("wbytes="):
                    wb += int(token.split("=")[1])
        sample["io_rb"], sample["io_wb"] = rb, wb
    return sample


class _Poller(threading.Thread):
    """Muestrea el cgroup cada `interval` segundos y se queda con el máximo.

    cpu.stat es acumulativo: la última lectura es el total. memory es un
    instante: por eso se guarda el máximo de todas las muestras.
    """

    def __init__(self, cg_dir, interval=0.01):
        super().__init__(daemon=True)
        self.cg_dir = Path(cg_dir)
        self.interval = interval
        self._halt = threading.Event()
        self.result = {"cpu_ms": 0.0, "mem_peak_mb": 0.0, "mem_source": None,
                       "pids": 0, "io_rb": 0, "io_wb": 0, "samples": 0}

    def run(self):
        while not self._halt.is_set():
            self.sample()
            self._halt.wait(self.interval)

    def sample(self):
        s = _sample_cgroup(self.cg_dir)
        r = self.result
        r["samples"] += 1
        if s["cpu_ms"] is not None:
            r["cpu_ms"] = max(r["cpu_ms"], s["cpu_ms"])
        if s["mem_peak_mb"] is not None and s["mem_peak_mb"] > r["mem_peak_mb"]:
            r["mem_peak_mb"] = s["mem_peak_mb"]
            r["mem_source"] = s["mem_source"]
        if s["pids"]:
            r["pids"] = max(r["pids"], s["pids"])
        if s["io_rb"] is not None:
            r["io_rb"] = max(r["io_rb"], s["io_rb"])
            r["io_wb"] = max(r["io_wb"], s["io_wb"])

    def stop(self):
        self._halt.set()
        self.join(timeout=2)
        return self.result


class SandboxRunner:
    def __init__(self, docker, runtime, run_dir, run_id):
        self.docker = docker
        self.runtime = runtime  # nombre real, tal como lo conoce el daemon
        self.run_dir = Path(run_dir).resolve()  # Docker exige rutas absolutas en los binds
        self.run_id = run_id
        self._seq = itertools.count(1)  # evita choques de nombre si un contenedor queda

    # ------------------------------------------------------------- container
    def _spec(self, cmd, entrypoint=None):
        cfg = config.SANDBOX
        cpuset, nano_cpus = config.cpu_limits()
        host = self.run_dir
        host_config = {
            "Runtime": self.runtime,
            "Binds": [
                f"{host / 'in'}:/in:ro,z",
                f"{host / 'out'}:/out:rw,z",
                f"{host / 'logs'}:/logs:rw,z",
            ],
            "NetworkMode": cfg["network_mode"],
            "ReadonlyRootfs": cfg["readonly_rootfs"],
            "CapDrop": cfg["cap_drop"],
            "SecurityOpt": cfg["security_opt"],
            "Memory": cfg["mem_bytes"],
            "NanoCpus": nano_cpus,
            "CpusetCpus": cpuset,
            "PidsLimit": cfg["pids_limit"],
            "Tmpfs": cfg["tmpfs"],
            "AutoRemove": False,
        }
        spec = {
            "Image": config.TOOL_IMAGE,
            "Cmd": cmd,
            "User": cfg["user"],
            "Env": ["PYTHONUNBUFFERED=1", "PYTHONDONTWRITEBYTECODE=1"],
            "HostConfig": host_config,
        }
        if entrypoint:
            spec["Entrypoint"] = entrypoint
        return spec

    # --------------------------------------------------------------- métricas
    def _cgroup_dir(self, cid):
        """Directorio cgroup del contenedor.

        Primero por /proc del proceso (funciona en un host normal); si no,
        por las dos rutas convencionales de Docker según el driver.
        """
        try:
            pid = (self.docker.inspect(cid) or {}).get("State", {}).get("Pid")
            if pid:
                line = _read(f"/proc/{pid}/cgroup")
                if line:
                    rel = line.strip().splitlines()[-1].split("::", 1)[-1].lstrip("/")
                    candidate = Path("/sys/fs/cgroup") / rel
                    if candidate.is_dir():
                        return candidate
        except Exception:
            pass
        for candidate in (
            Path("/sys/fs/cgroup/docker") / cid,
            Path("/sys/fs/cgroup/system.slice") / f"docker-{cid}.scope",
        ):
            if candidate.is_dir():
                return candidate
        return None

    def _resolve_cgroup(self, cid, tries=40, delay=0.005):
        """El cgroup tarda unos milisegundos en aparecer después del start."""
        for _ in range(tries):
            found = self._cgroup_dir(cid)
            if found:
                return found
            time.sleep(delay)
        return None

    def _metrics_from_stats(self, cid, base):
        """Respaldo por API si no hubo forma de leer el cgroup."""
        try:
            s = self.docker.stats(cid) or {}
        except Exception:
            return base
        cpu_ns = (s.get("cpu_stats") or {}).get("cpu_usage", {}).get("total_usage")
        mem = s.get("memory_stats") or {}
        if not base.get("cpu_ms") and cpu_ns:
            base["cpu_ms"] = round(cpu_ns / 1e6, 3)
        if not base.get("mem_peak_mb"):
            usage = mem.get("max_usage") or mem.get("usage")
            if usage:
                base["mem_peak_mb"] = round(usage / 1024 / 1024, 2)
                base["mem_source"] = "docker stats"
        if not base.get("pids"):
            base["pids"] = (s.get("pids_stats") or {}).get("current")
        return base

    def _clear_outputs(self, case_id):
        """Borra la salida previa del mismo caso.

        Sin esto, si un contenedor falla, el `ok` se lee de la respuesta que
        dejó la repetición anterior y el fallo pasa desapercibido.
        """
        for suffix in (".json", ".eml"):
            try:
                (self.run_dir / "out" / f"{case_id}{suffix}").unlink()
            except OSError:
                pass

    def _response(self, case_id):
        text = _read(self.run_dir / "out" / f"{case_id}.json")
        if not text:
            return None
        try:
            return json.loads(text)
        except ValueError:
            return None

    # ------------------------------------------------------------------ frío
    def cold(self, case_id):
        """Un contenedor por request: create → start → exec → rm."""
        rec = {"runtime": self.runtime, "phase": "cold", "case_id": case_id,
               "ok": False, "error": None}
        cid = None
        cg_dir = None
        poller = None
        status = None
        t_create = t_start = t_exit = None
        self._clear_outputs(case_id)
        t0 = time.monotonic_ns()

        try:
            cid = self.docker.create(
                self._spec(["python", config.TOOL_MAIN, f"/in/{case_id}.json"]),
                name=f"lab-{self.run_id}-{next(self._seq)}",
            )
            t_create = time.monotonic_ns()
            self.docker.start(cid)
            t_start = time.monotonic_ns()
            cg_dir = self._resolve_cgroup(cid)
            if cg_dir:
                poller = _Poller(cg_dir)
                poller.start()
            status = int(self.docker.wait(cid, config.SANDBOX["timeout_s"])["StatusCode"])
            t_exit = time.monotonic_ns()
        except Exception as exc:  # runtime roto, timeout, OOM: se registra y se sigue
            rec["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
            if cid:
                self.docker.kill(cid)
                try:
                    self.docker.wait(cid, 10)
                except Exception:
                    pass

        metrics = poller.stop() if poller else {}
        if cid and not metrics.get("cpu_ms"):
            metrics = self._metrics_from_stats(cid, metrics or {})
        resp = self._response(case_id)

        t_rm0 = time.monotonic_ns()
        if cid:
            try:
                self.docker.remove(cid)
            except Exception:
                pass
        t_rm1 = time.monotonic_ns()

        rec.update({
            "ok": bool(resp and resp.get("ok")),
            "exit_code": status,
            "create_ms": _ms(t0, t_create),
            "boot_ms": _ms(t_create, t_start),
            "service_ms": _ms(t_start, t_exit),
            "teardown_ms": _ms(t_rm0, t_rm1),
            "total_ms": _ms(t0, t_rm1),
            "tool_ms": None,
            "cpu_ms": round(metrics["cpu_ms"], 3) if metrics.get("cpu_ms") else None,
            "mem_peak_mb": round(metrics["mem_peak_mb"], 2) if metrics.get("mem_peak_mb") else None,
            "mem_source": metrics.get("mem_source"),
            "pids": metrics.get("pids") or None,
            "io_rb": metrics.get("io_rb") or None,
            "io_wb": metrics.get("io_wb") or None,
            "samples": metrics.get("samples"),
            "recipient": (resp or {}).get("recipient_used"),
            "tool_error": (resp or {}).get("error"),
        })
        if resp and resp.get("ts_tool_end") and resp.get("ts_tool_start"):
            rec["tool_ms"] = round((resp["ts_tool_end"] - resp["ts_tool_start"]) / 1e6, 3)
        return rec

    # ------------------------------------------------------------- caliente
    def warm_batch(self, slots):
        """Un contenedor, N execs.

        `slots` es la secuencia concreta a ejecutar: dicts con `case_id` (el
        archivo de /in y el de salida), `source` (caso del dataset del que
        salió) y `cycle` (cuántas veces se repitió el dataset). Un string
        suelto se acepta como un caso simple, sin proveniencia.

        El arranque se paga una vez: `total / N` es el costo por request
        amortizado, o sea lo que dibuja la curva de amortización.
        """
        slots = [{"case_id": s} if isinstance(s, str) else s for s in slots]
        rec = {"runtime": self.runtime, "phase": "warm", "n": len(slots),
               "ok": False, "error": None, "per_request": []}
        if not slots:
            rec.update({"error": "empty_batch", "failures": 0, "requests": 0})
            return rec

        cid = None
        cg_dir = None
        poller = None
        t0 = time.monotonic_ns()
        t_boot0 = t_boot1 = t_end = None

        try:
            cid = self.docker.create(
                self._spec(["infinity"], entrypoint=["/bin/sleep"]),
                name=f"lab-{self.run_id}-w{next(self._seq)}",
            )
            t_boot0 = time.monotonic_ns()
            self.docker.start(cid)
            t_boot1 = time.monotonic_ns()
            cg_dir = self._resolve_cgroup(cid)
            if cg_dir:
                poller = _Poller(cg_dir, interval=0.02)
                poller.start()

            for slot in slots:
                case_id = slot["case_id"]
                self._clear_outputs(case_id)
                cpu_before = poller.result["cpu_ms"] if poller else None
                t_a = time.monotonic_ns()
                exec_id = self.docker.exec_create(
                    cid, ["python", config.TOOL_MAIN, f"/in/{case_id}.json"]
                )
                # Bloquea hasta que la tool termina. El timeout corta un
                # sandbox colgado: con lotes de cientos de execs, uno que no
                # vuelve no puede quedarse con la corrida entera.
                self.docker.exec_start(
                    exec_id, timeout=config.SANDBOX["timeout_s"]
                )
                t_b = time.monotonic_ns()
                info = self.docker.exec_inspect(exec_id) or {}
                cpu_after = poller.result["cpu_ms"] if poller else None
                resp = self._response(case_id)
                rec["per_request"].append({
                    "case_id": case_id,
                    "source": slot.get("source"),
                    "cycle": slot.get("cycle"),
                    "exec_ms": _ms(t_a, t_b),
                    "exit_code": info.get("ExitCode"),
                    "ok": bool(resp and resp.get("ok")),
                    "cpu_ms": round(cpu_after - cpu_before, 3)
                    if cpu_after is not None and cpu_before is not None else None,
                })
            t_end = time.monotonic_ns()
        except Exception as exc:
            rec["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
            t_end = time.monotonic_ns()
            if cid:
                self.docker.kill(cid)

        metrics = poller.stop() if poller else {}
        if cid and not metrics.get("cpu_ms"):
            metrics = self._metrics_from_stats(cid, metrics or {})

        t_rm0 = time.monotonic_ns()
        if cid:
            try:
                self.docker.remove(cid)
            except Exception:
                pass
        t_rm1 = time.monotonic_ns()

        done = len(rec["per_request"])
        total = _ms(t0, t_rm1)
        rec.update({
            "ok": done == len(slots) and bool(slots) and rec["error"] is None,
            "requests": len(slots),
            "boot_ms": _ms(t_boot0, t_boot1),
            "service_ms": _ms(t_boot1, t_end),
            "teardown_ms": _ms(t_rm0, t_rm1),
            "total_ms": total,
            "per_req_ms": round(total / len(slots), 3) if total else None,
            "cpu_ms_total": round(metrics["cpu_ms"], 3) if metrics.get("cpu_ms") else None,
            "mem_peak_mb": round(metrics["mem_peak_mb"], 2) if metrics.get("mem_peak_mb") else None,
            "mem_source": metrics.get("mem_source"),
            # los pedidos que no llegaron a ejecutarse también son fallos
            "failures": sum(1 for r in rec["per_request"] if not r["ok"])
            + (len(slots) - done),
        })
        return rec
