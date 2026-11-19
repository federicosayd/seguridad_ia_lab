# Laboratorio: helpdesk con triage y tool en sandbox

Comparación de tres tecnologías de sandboxing — **runc**, **gVisor (runsc)** y **Kata Containers** —
ejecutando la misma tool de correo, con un agente que hace de triage sobre un helpdesk.

Dos programas, dos procesos, un contrato JSON:

- `agent/` — corre en el host. Habla con Ollama, decide la categoría, invoca la tool y mide.
- `tool/` — corre **dentro del sandbox**. Valida, arma el correo y lo deja en un volumen.
  Sin red, sin privilegios, rootfs read-only.

---

## Puesta en marcha

```bash
# 1. imagen de la tool (una sola vez, o después de tocar tool/)
docker build -t helpdesk-tool:dev tool/

# 2. verificar entorno: docker, imagen, runtimes registrados, /dev/kvm
python -m agent.cli doctor

# 3. correr el benchmark sobre runc (el resto se agrega cuando esté instalado)
python -m agent.cli bench --runtimes runc --cases 5 --reps 2 --phase cold
```

Para el modo interactivo hace falta Ollama con el modelo:

```bash
ollama serve & ollama pull qwen2.5:7b
python -m agent.cli interactive --runtime runc
```

Requisitos: Docker CE (usuario en el grupo `docker`), Python 3.9+, y para el modo interactivo
Ollama. **No hay dependencias de Python**: la API de Docker se usa por el socket Unix.

---

## Comandos

| Comando | Qué hace |
|---|---|
| `doctor` | Verifica daemon, imagen, runtimes y `/dev/kvm` |
| `triage [--limit N]` | Corre el LLM sobre el dataset y escribe `dataset/triage.jsonl` |
| `bench` | Mide los runtimes (fases `cold`, `warm`, `amort`) |
| `interactive` | Chatbox en vivo contra un runtime |
| `logs [--run ID]` | Timeline mezclado del agente y de la tool |

Opciones de `bench`: `--runtimes runc,runsc,kata`, `--phase cold,warm,amort`, `--reps 20`,
`--cases 30` (casos distintos, estratificado; `0` = los 66), `--per-batch 500` (pedidos por
lote en `warm`) y `--sizes 1,2,5,10,20,50,100,200,500` (lotes de `amort`).

Los lotes de `warm` y `amort` **no están limitados por el tamaño del dataset**: la selección se
cicla las veces necesarias (500 pedidos sobre 30 casos = 17 vueltas; sobre los 66, ~8) y cada
pedido guarda `source` (caso del dataset) y `cycle` (vuelta) en `bench.jsonl`. Los ids de la
segunda vuelta en adelante se sufijan (`req-001-c1`) para que no colisionen en `/in` y `/out`.
En `cold` no se cicla: es un contenedor por request y el costo unitario no depende de repetir la
entrada; para más muestras frías se sube `--reps`.

Si un runtime pedido no está registrado en Docker, se avisa y se saltea; los demás corren igual.

---

## Cómo se organizan los registros

**Un subdirectorio por corrida, con un JSONL por proceso.**

```
runs/20261113T134956Z-f9ba77/
├── meta.json          # versiones, imagen, límites efectivos, parámetros
├── agent.jsonl        # eventos del agente (host)
├── logs/tool.jsonl    # eventos de la tool (dentro del sandbox, volumen montado)
├── in/req-001.json    # lo que el agente le manda a la tool
├── out/req-001.json   # respuesta de la tool
├── out/req-001.eml    # correo generado
├── bench.jsonl        # una línea por muestra (todas las fases y métricas)
└── summary.csv        # agregados: mediana, p95, IQR, CPU, memoria, fallos, pedidos por lote
```

Por qué así:

1. **Todo lo de una corrida queda junto** (entradas, salidas, correos, mediciones y logs), y
   comparar dos corridas es `ls runs/`.
2. **Un archivo por proceso**: el agente escribe desde el host y la tool desde adentro del
   contenedor. Si ambos escribieran el mismo archivo, habría líneas mezcladas o cortadas.
3. **`run_id` en cada línea** y **`ts_ns` monotónico común**: permiten filtrar por corrida y
   ordenar los dos logs en una sola línea de tiempo (`python -m agent.cli logs`).
4. **No se rota ni se borra nada**: una corrida es inmutable, con fecha en el nombre, así que
   sirve como evidencia para el informe.

Formato de cada línea de log: `ts` (UTC ISO), `ts_ns`, `proc` (`agent`/`tool`), `event`, `run_id`
y los campos del evento. La tool agrega `case_id`, `category`, `recipient` y los `ms` internos.

---

## Qué mide cada fase

| Fase | Diseño | Para qué |
|---|---|---|
| `cold` | un contenedor por request | costo del aislamiento por request (donde los runtimes difieren) |
| `warm` | un contenedor, un `exec` por request (500 por defecto, ciclando el dataset) | costo en régimen |
| `amort` | un contenedor por lote N (hasta 500) | punto de cruce: cuándo conviene reusar el sandbox |

Fases cronometradas por request: `create`, `boot`, `service`, `tool`, `teardown`, `total`.
Recursos: `cpu.stat`, `memory.peak`, `pids.peak` e `io.stat` del cgroup, muestreados **mientras el
contenedor vive** (con el driver systemd el cgroup desaparece al terminar).

Los runtimes se intercalan (runc, runsc, kata, runc, …) para que el drift térmico no fabrique
diferencias. `runs/.../summary.csv` trae mediana, p95 e IQR: con n=20 el promedio miente.

---

## Limitaciones (van al informe)

- Un solo host y un solo kernel: los números no generalizan.
- Los lotes grandes (`warm 500`, `amort 500`) reutilizan el dataset en ciclos: miden costo con las
  mismas entradas repetidas y con los archivos de `/in` ya calientes en caché, no variedad de
  tráfico. El mix por categoría se conserva porque se cicla la selección estratificada, y
  `meta.json` registra cuántas vueltas se dieron.
- `memory.peak` existe desde Linux 5.19. Si el kernel no lo tiene, la memoria se estima con
  `memory.current` y la columna `mem_source` lo dice. En el informe no se puede llamar "pico".
- En Kata los contadores del cgroup describen el proceso QEMU, no el guest: es un proxy.
- La etapa LLM queda fuera del cronómetro del sandbox (el JSON se precomputa). El benchmark
  funciona igual sin GPU.
- Sin concurrencia: todo corre en serie.

---

## Estructura

```
agent/
  cli.py         # comandos: doctor, triage, bench, interactive, logs
  triage.py      # etapa LLM (Ollama) → JSON determinista
  sandbox.py     # ciclo de vida del contenedor + métricas
  dockerapi.py   # cliente mínimo de la API de Docker por socket Unix
  bench.py       # recorrido del dataset, fases y agregación
  stats.py       # mediana, p95, IQR
  log.py         # JSONL + resumen en consola
tool/
  main.py        # la tool: valida, arma el .eml, registra
  config.json    # allowlist categoría → destinatario y plantillas
  Dockerfile
dataset/
  requests.jsonl # 66 peticiones (60 base + 6 adversariales)
  README.md      # esquema y regla de clasificación
  triage.jsonl   # generado por `triage`
docs/diseno.md   # diseño y método de medición
runs/            # una carpeta por corrida
```
