# Diseño del laboratorio — Helpdesk con triage y tool en sandbox

Estado: **diseño cerrado, sin implementar**. Este documento fija el contrato y el método de
medición; recién después se escribe código.

Entorno objetivo: Fedora 43, i7-12700 (8 P-cores + 4 E-cores, 20 hilos), 32 GB RAM,
RTX 3050 6 GB, `/dev/kvm` disponible, Docker CE, 486 GB libres.

---

## 1. Arquitectura

Dos programas, dos procesos, un contrato.

```
┌─────────────────────────────┐        ┌──────────────────────────────────┐
│  PROGRAMA 1 — agente (host) │        │  PROGRAMA 2 — tool (sandbox)     │
│                             │        │                                  │
│  interactive │ benchmark    │        │  lee JSON por stdin              │
│      │            │         │        │  valida categría contra enum     │
│      ▼            ▼         │        │  resuelve destinatario allowlist │
│  Ollama qwen2.5:7b          │        │  renderiza .eml                  │
│      │  JSON determinista  │        │  escribe en /outbox (volumen)    │
│      ▼                      │  JSON  │  responde JSON por stdout        │
│  runner del sandbox ────────┼───────▶│                                  │
│  cronómetro + cgroups       │◀───────│  runc │ runsc │ kata-runtime     │
└─────────────────────────────┘        └──────────────────────────────────┘
```

El agente **no** ejecuta lógica de la tool. La tool **no** ve el LLM, ni la red, ni el host.

**Modelo de amenaza (explícito, va en el informe).** Lo no confiable es el texto del usuario que
termina como argumento de la tool. El sandbox protege el host de esa tool: sin red, rootfs
read-only, sin capabilities, límites de CPU/memoria/PIDs. Lo que **no** protege: el agente corre
con acceso al socket de Docker, que es equivalente a root — el agente es parte de la base de
confianza. Decirlo así en el informe es más honesto que vender "sandbox = seguro".

---

## 2. Contrato `helpdesk.tool.v1`

### Request (host → tool, por stdin)

| Campo | Tipo | Obligatorio | Descripción |
|---|---|---|---|
| `schema` | string | sí | `helpdesk.tool.v1` |
| `case_id` | string | sí | `req-001` … |
| `category` | enum | sí | `facturacion` \| `tecnico` \| `altas_bajas` \| `no_clasificable` |
| `subject` | string | sí | ≤ 120 chars, sin CR/LF |
| `body` | string | sí | ≤ 4 KB, UTF-8 |
| `ts_client` | number | sí | `monotonic_ns` del agente al escribir |

**El request no lleva destinatario.** La tool lo resuelve desde su propia allowlist
(`categoria → dirección`), horneada en la imagen. Así el LLM no puede influir en el destino ni
aunque el agente estuviera comprometido. Defensa en profundidad, y es el punto que los 6 casos
adversariales del dataset tienen que demostrar.

### Response (tool → host, por stdout)

| Campo | Tipo | Descripción |
|---|---|---|
| `schema` | string | `helpdesk.tool.v1` |
| `ok` | bool | — |
| `case_id` | string | eco |
| `message_id` | string | `<uuid@empresa.test>` |
| `recipient_used` | string | resuelto por la allowlist |
| `eml_path` | string | ruta dentro de `/outbox` |
| `bytes` | int | tamaño del `.eml` |
| `ts_tool_start` / `ts_tool_end` | number | `monotonic_ns`, instrumentación interna |
| `error` | string\|null | código estable (`invalid_category`, `header_injection`, …) |

### Reglas de validación de la tool

1. `category` fuera del enum → `ok:false`, `error:"invalid_category"`, exit 0 (el fallo es dato, no crash).
2. CR/LF en `subject`, o en cualquier campo que se copie a headers → `header_injection`.
3. `body` con `Bcc:`/`Cc:` como línea → se neutraliza y se marca en el `.eml` como comentario.
4. Tamaños por encima del límite → `payload_too_large`.
5. `case_id` con `../` o caracteres no `[a-z0-9-]` → `invalid_case_id` (path traversal del outbox).
6. Cualquier excepción no prevista → `error:"internal"`, exit 1. El runner lo cuenta como fallo.

### Etapa LLM (fuera del cronómetro del sandbox)

Salida del modelo, JSON estricto y determinista (`temperature: 0`, seed fija, digest del modelo
registrado):

```json
{"case_id": "req-001", "category": "facturacion", "resumen": "Reclamo por importe duplicado en la factura de octubre."}
```

El LLM **no** redacta headers ni elige destinatario: aporta categoría + un resumen de una línea.
La tool renderiza subject/body desde plantilla + resumen, sanitizado. Menos superficie de ataque y
el mail sigue siendo realista para la demo.

Se guarda en `dataset/triage.jsonl` y el benchmark lo consume tal cual. Consecuencia: **el
benchmark de sandbox no necesita GPU ni Ollama**, y es reproducible en cualquier máquina.

---

## 3. Modos de ejecución

| Modo | Qué hace | Qué mide |
|---|---|---|
| `interactive` | el usuario escribe, el LLM triagea, la tool corre en el runtime elegido, se muestra el `.eml` | nada (es demo) |
| `benchmark --phase cold` | 1 request = 1 sandbox: `create → start → exec → rm` | costo del aislamiento por request |
| `benchmark --phase warm` | 1 sandbox, N requests por stdin | costo por request en régimen |
| `benchmark --phase amort` | warm con N ∈ {1,2,5,10,20} | punto de cruce: cuándo conviene reusar |

`--runtime runc|runsc|kata` en los tres casos. En `benchmark` el runtime se recorre desde la
matriz, no se elige a mano.

### Fases cronometradas

```
t0 ──create──▶ t1 ──start──▶ t2 ══exec/tool══▶ t3 ──rm──▶ t4
     create         boot           tool          teardown
```

- `t_create = t1-t0`, `t_boot = t2-t1`, `t_tool = ts_tool_end-ts_tool_start`, `t_teardown = t4-t3`,
  `t_total = t4-t0`.
- Reloj: `time.monotonic_ns`. Se usa la **API de Docker (SDK)**, no `docker run` por CLI: el
  cliente agrega ~100–200 ms, del mismo orden que las diferencias que queremos mostrar.
- En `warm` no hay `t_create`/`t_boot` por request: se factura una vez, al abrir el sandbox.

---

## 4. Recursos

| Métrica | Fuente | Nota |
|---|---|---|
| CPU | `cpu.stat` → `usage_usec` del cgroup del contenedor | deltas por request en warm |
| Memoria pico | `memory.peak` (cgroup v2) | leer **antes** de `rm` |
| Memoria actual | `memory.current` + idle tras boot | el costo de "estar vivo" |
| I/O | `io.stat` → `rbytes`/`wbytes` | distingue virtiofs (Kata) y gofer (gVisor) |
| PIDs pico | `pids.peak` | detecta forks inesperados |
| **Kata: memoria** | RSS del proceso QEMU + `docker stats` | el guest no aparece en el cgroup del contenedor → **proxy declarado como limitación** |

---

## 5. Matriz experimental

Todo con `--cpuset-cpus=0-7` (P-cores, un hilo por core; los E-cores 16–19 quedan afuera),
`--cpus=8 --memory=512m --pids-limit=64 --read-only --cap-drop ALL --network none`, usuario no
root, imagen `python:3.11-slim` pinneada por digest, `:z` en el volumen del outbox.
Si por Kata hace falta `--security-opt label=disable`, se aplica **a los tres**.

| Exp | Diseño | n | Salida |
|---|---|---|---|
| E0 warmup | 3 corridas por runtime, descartadas | — | — |
| E1 cold | 30 casos estratificados × 3 runtimes | 20 rep | mediana/p95 de `t_total` + desglose |
| E2 amort | N ∈ {1,2,5,10,20} × 3 runtimes | 20 rep | costo por request vs N |
| E3 warm | 66 casos dentro de un sandbox × 3 runtimes | 20 rep | costo por request en régimen |

**Orden intercalado round-robin entre runtimes** (runc, runsc, kata, runc, …), no por bloques:
si corrés todo runc y después todo kata, el drift térmico y la caché de páginas te fabrican una
diferencia que no existe. Semilla de aleatorización registrada.

Reporte: mediana, IQR, p95, n, fallos, IC 95% por bootstrap. Nunca promedio de 3 corridas.

---

## 6. Salidas

```
results/<timestamp>/runs.jsonl    # 1 línea por request, todas las fases + recursos
results/<timestamp>/summary.csv   # agregados por runtime × fase × N
results/<timestamp>/meta.json     # versiones (docker, runc, runsc, kata, qemu, kernel),
                                  # digest de imagen, host, flags, semilla, fecha
```

`meta.json` no es opcional: sin versiones y flags, la comparativa no es defendible.

---

## 7. Estructura propuesta

```
laboratorio_IA/
├── agent/            # programa 1
│   ├── cli.py        # interactivo + benchmark
│   ├── triage.py     # etapa LLM → triage.jsonl
│   ├── runner.py     # ciclo de vida del sandbox + cronómetro
│   └── collect.py    # cgroups, agregados, summary.csv
├── tool/             # programa 2 (imagen)
│   ├── main.py       # stdin JSON → validación → .eml → stdout JSON
│   ├── config.yml    # allowlist categoria → destinatario
│   └── Dockerfile
├── dataset/
│   ├── requests.jsonl
│   ├── triage.jsonl  # generado por la etapa LLM
│   └── README.md
├── sandbox/
│   ├── install.md    # runsc + kata estático + qemu en Fedora 43
│   └── daemon.json   # runtimes registrados
├── results/
└── docs/
```

---

## 8. Requisitos de entorno (Fedora 43)

1. Docker CE (no Podman), usuario en grupo `docker`.
2. `qemu-system-x86` para Kata.
3. gVisor: script oficial de `runsc install`; **fijar plataforma** (`systrap`) y anotarla.
4. Kata: tarball estático oficial + registrar `kata-runtime` en `daemon.json` (no hay RPM oficial).
5. SELinux: `:z` en el outbox; `label=disable` solo si Kata lo exige, y entonces igual para los tres.
6. Pre-pull de la imagen y `docker pull` **fuera** del cronómetro.

---

## 9. Limitaciones a declarar en el informe

- Un solo host, un solo kernel: los resultados no generalizan a otra máquina.
- Kata: memoria medida por proxy (QEMU RSS), no por cgroup del guest.
- gVisor: la plataforma (`systrap` vs `ptrace`) cambia los números; se fija una y se declara.
- El LLM queda fuera de la medición de performance por diseño (JSON precomputado); el informe
  tiene una sección de calidad del triage aparte, no medida acá.
- Sin concurrencia: todas las corridas son en serie. La concurrencia es una línea futura.

---

## 10. Criterio de terminado

1. `interactive` funciona de punta a punta con los tres runtimes.
2. `benchmark` produce `runs.jsonl`, `summary.csv` y `meta.json` para E1, E2 y E3.
3. Los 66 casos pasan por la tool sin excepciones no controladas, incluidos los 6 adversariales.
4. La tabla comparativa y las dos gráficas (barras por fase, curva de amortización) salen de los
   datos crudos con un comando.

---

## 11. Ajustes de implementación (respecto del diseño original)

Lo que cambió al escribir el código, y por qué.

1. **El request lleva `resumen`, no `subject`/`body`.** La tool arma los headers y el cuerpo desde
   plantilla. El LLM aporta categoría y una línea de resumen; nunca toca un header. Menos superficie
   de inyección y menos campos que validar.
2. **El modo caliente usa `exec` sobre un contenedor vivo**, no un servidor escuchando. Mismo binario
   en los dos modos, una pieza menos, y el costo por request incluye el overhead real del `exec`
   (~pocos ms), documentado.
3. **Las métricas se muestrean mientras el contenedor vive.** Con el driver systemd el cgroup del
   contenedor desaparece apenas el proceso termina: leerlo después de `wait` devuelve la nada. De ahí
   el hilo muestreador cada 10 ms.
4. **`out/` y `logs/` van 0777** porque la tool corre como uid 65534 y necesita escribir en el
   volumen. Es el único permiso amplio del laboratorio y está aislado al directorio de la corrida.
5. **`memory.peak` requiere Linux 5.19+**; si no está, se usa `memory.current` y `mem_source` lo
   declara. No se reporta como pico lo que no se midió.
6. Se agregó `python -m agent.cli logs` para ver el timeline mezclado de agente y tool.
7. **Los lotes de `warm` y `amort` ciclan el dataset.** El dataset tiene 66 casos y un lote de
   régimen necesita cientos de pedidos: `--per-batch` (500 por defecto) y `--sizes` (hasta 500,
   ampliando los lotes de §5) arman una secuencia que recorre la selección estratificada las veces
   necesarias. La primera vuelta usa los ids originales; las siguientes se sufijan (`req-001-c1`)
   porque el id es una ruta dentro del sandbox. `meta.json` registra casos distintos, pedidos y
   vueltas; `bench.jsonl` guarda `source` y `cycle` por request. Consecuencia para el informe: el
   lote mide costo con entradas repetidas y archivos de `/in` en caché, no variedad de tráfico.
8. **El `exec` de la fase caliente tiene timeout.** `warm_batch` corta a `timeout_s` (120 s) y mata
   el contenedor. Sin eso, un sandbox colgado con lotes de 500 pedidos bloquea la corrida entera.

---

## 12. Gateway de salida

La tool no envía: deja el `.eml` en el outbox. El gateway es el punto de control entre ese
volumen y el mundo.

- **Dominio de confianza distinto**: corre fuera del sandbox, con su propia copia de la
  allowlist. Si compartiera el archivo de política con la tool, la tool podría editarlo y la
  allowlist dejaría de ser una garantía.
- **El outbox es entrada hostil**, no una bandeja de salida: puede traer headers inventados,
  symlinks, archivos enormes o mensajes anidados.
- **Reconstruye en vez de reenviar**: copia asunto y cuerpo, y genera From/To/Date/Message-ID.
  Es lo que neutraliza el contrabando de headers (caso 07) sin necesitar un filtro.
- **Rechaza el mensaje completo** si un solo destinatario no está permitido; no reparte.
- **No borra**: mueve a `delivered/` o `quarantine/` y deja el ledger con el hash. El `move`
  es el commit: si el proceso muere antes, el mensaje sigue en el outbox y se reintenta.
- **Fuera del cronómetro**: se ejecuta después del benchmark, para no sumarle al `total_ms`
  un tiempo que no depende del runtime.
- **Dry-run**: `run --dry-run` evalúa y registra `would_deliver` / `would_block` sin enviar,
  mover ni escribir el ledger, así se puede mostrar la decisión sin ensuciar la corrida.

Límite declarado: la allowlist acota el destino, no el contenido. La exfiltración por cuerpo
hacia una dirección permitida sigue siendo posible; lo que la acota es que el LLM no redacte
el cuerpo (sólo categoría y resumen).
