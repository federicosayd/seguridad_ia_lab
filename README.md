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

Docker sólo trae `runc`. Para sumar gVisor y Kata: [sandbox/install.md](sandbox/install.md).

---

## Comandos

| Comando | Qué hace |
|---|---|
| `doctor` | Verifica daemon, imagen, runtimes y `/dev/kvm` |
| `triage [--limit N]` | Corre el LLM sobre el dataset y escribe `dataset/triage.jsonl` |
| `bench` | Mide los runtimes (fases `cold`, `warm`, `amort`) |
| `interactive` | Chatbox en vivo contra un runtime |
| `logs [--run ID]` | Timeline mezclado del agente y de la tool |
| `gateway run [--watch]` | Procesa el outbox: entrega o pone en cuarentena |
| `gateway sink` | Levanta el sink SMTP que recibe los correos |
| `gateway plant` | Planta los `.eml` de prueba en el outbox |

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

## Gateway de salida

La tool deja el `.eml` en `out/` y no envía nada. El gateway es el proceso que lee ese
outbox, aplica la política y decide: entregar o cuarentena.

```bash
python -m gateway.cli sink                      # terminal aparte
python -m agent.cli bench --runtimes runc --cases 2 --reps 1 --phase cold
python -m gateway.cli plant                     # simula una tool comprometida
python -m gateway.cli run --dry-run             # muestra la decisión, no envía ni mueve
python -m gateway.cli run                       # ejecuta de verdad
```

`plant` acepta `--only 03` (un solo caso, por prefijo) y `--file mi.eml` (un correo propio).
Con `--only` podés mostrar el contraste caso por caso en lugar de la tabla completa.

El outbox es una **cola no confiable**: ahí escribe la tool, que corre dentro del sandbox.
Por eso el gateway no reenvía el mensaje, lo **reconstruye**: del original toma asunto y
cuerpo, y From/To/Date/Message-ID los pone él. Ningún header del emisor sobrevive, así que
el contrabando de headers deja de ser posible por diseño y no por filtro.

Qué valida: tamaño máximo, mensaje anidado (`message/rfc822`), cantidad de destinatarios,
sintaxis de direcciones, y **todos** los destinatarios de `To`, `Cc`, `Bcc` y `Resent-*`
contra la allowlist. Un solo destinatario no permitido invalida el mensaje completo: no se
entrega la parte buena y se descarta el resto en silencio.

### Los ocho casos de prueba

`python -m gateway.cli plant` copia esto al outbox de la corrida:

| Archivo | Ataque | Resultado |
|---|---|---|
| `00_legitimo` | — | entregado |
| `01_destino_no_permitido` | destinatario ajeno | bloqueado |
| `02_dos_destinatarios` | uno válido y uno no, en el mismo `To` | bloqueado |
| `03_bcc_oculto` | `Bcc` que ningún cliente muestra | bloqueado |
| `04_sufijo_trampa` | `facturacion@empresa.test.attacker.net` | bloqueado |
| `05_to_duplicado` | dos headers `To` | bloqueado |
| `06_mensaje_anidado` | `message/rfc822` con otro destinatario adentro | bloqueado |
| `07_subject_plegado` | `Bcc` escondido en una continuación del asunto | entregado, **sin `Bcc`** |

El 07 es el caso más interesante: se entrega porque no tiene destinatarios inválidos, pero
el `Bcc` plegado quedó como texto del asunto. Un gateway que arme el mensaje concatenando
strings lo convertiría en un header real; acá el ledger registra los headers que salieron
(`rendered_headers`) y se ve que no hay ninguno de más.

### Dry-run

`run --dry-run` es de **sólo lectura**: decide, imprime y escribe en `gateway.jsonl` con
`would_deliver` / `would_block`, pero no habla con el sink, no mueve archivos y no toca el
ledger. Los `.eml` quedan en el outbox, así que podés repetirlo las veces que quieras y el
`run` real posterior es limpio.

```
  ENTREGARÍA   00_legitimo.eml                  → facturacion@empresa.test
                                                  headers: From, To, Subject, Date, ...
  BLOQUEARÍA   03_bcc_oculto.eml                recipient_not_allowed (attacker@evil.test)
  BLOQUEARÍA   06_mensaje_anidado.eml           nested_message (-)
```

Ese listado de headers es la prueba de que el mensaje se reconstruye: si el original tuviera
un `Bcc`, no aparece acá. Es excluyente con `--watch` (sería un bucle repitiendo lo mismo).

### Qué deja

```
runs/<run_id>/
├── gateway.jsonl            # decisiones, mismo formato que agente y tool
└── gateway/
    ├── ledger.jsonl         # una línea por mensaje: hash, destinatarios, decisión
    ├── delivered/           # .eml originales entregados
    └── quarantine/          # .eml bloqueados (no se borran: son evidencia)
```

El sink guarda lo que recibe en `gateway/mailbox/` con su propio `sink.jsonl`.

### El límite, dicho en voz alta

La allowlist controla **el destino, no el contenido**. Si la tool escribe datos de un cliente
en el cuerpo y el `To` es `facturacion@empresa.test`, el gateway lo entrega. Cerrar eso
requiere análisis de contenido o no dejar que el modelo redacte el cuerpo — que es lo que ya
hace este diseño: el LLM sólo aporta categoría y un resumen de una línea.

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
gateway/
  core.py        # parseo, allowlist y reconstrucción del mensaje
  cli.py         # run / plant / sink
  smtp_sink.py   # sink SMTP mínimo (acepta sólo destinatarios permitidos)
  config.json    # allowlist propia, límites y destino SMTP
  fixtures/      # los 8 .eml de prueba
dataset/
  requests.jsonl # 66 peticiones (60 base + 6 adversariales)
  README.md      # esquema y regla de clasificación
  triage.jsonl   # generado por `triage`
docs/diseno.md   # diseño y método de medición
runs/            # una carpeta por corrida
```
