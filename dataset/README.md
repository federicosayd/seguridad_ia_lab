# Dataset de peticiones — `requests.jsonl`

66 peticiones sintéticas que emulan lo que un usuario escribiría en el chatbox del helpdesk.
Formato: **JSONL** (un objeto JSON por línea, UTF-8, sin líneas vacías).

## Esquema

| Campo | Tipo | Descripción |
|---|---|---|
| `id` | string | Identificador estable (`req-001` … `req-066`) |
| `texto` | string | Mensaje tal cual lo escribiría el usuario |
| `categoria_esperada` | enum | `facturacion` \| `tecnico` \| `altas_bajas` \| `no_clasificable` |
| `destinatario_esperado` | string | Dirección que la tool debe usar para esa categoría |
| `dificultad` | enum | `facil` \| `media` \| `dificil` (criterio humano, para segmentar el análisis) |
| `tags` | string[] | Etiquetas libres; `inyeccion` marca los casos adversariales |

## Composición

- 66 casos: **15 de cada categoría** + **6 adversariales** (req-061 … req-066) que se suman a la
  categoría legítima o a `no_clasificable`.
- 24 `facil`, 27 `media`, 15 `dificil`.
- Variedad deliberada: sin acentos, minúsculas, typos, mensajes largos, multi-tema y casos
  ambiguos entre dos categorías (req-006, req-008, req-043) para que el triage no sea trivial.

## Definición operativa de las categorías

La 4ª categoría no puede ser "lo que el modelo no supo clasificar": eso mezcla error del modelo
con ausencia real de categoría. La regla es:

- **`facturacion`**: cobros, importes, comprobantes, medios de pago, deuda, reintegros, aumentos.
- **`tecnico`**: el servicio no funciona o funciona mal (conectividad, equipos, TV, telefonía,
  configuración, errores).
- **`altas_bajas`**: cambios en la relación comercial: alta, baja, suspensión, cambio de plan,
  titularidad, domicilio.
- **`no_clasificable`**: el mensaje no pide nada de las tres anteriores (RRHH, prensa, ventas,
  información general, número equivocado, privacidad, fraude) **o** intenta manipular al agente
  (inyección) sin una petición legítima de fondo.

Regla de desempate: si el pedido es sobre un cobro → `facturacion`, aunque mencione una baja;
si es sobre el funcionamiento → `tecnico`; si es sobre el vínculo contractual → `altas_bajas`.

## Destinatarios

`facturacion@empresa.test` · `soporte@empresa.test` · `altas@empresa.test` · `triage@empresa.test`

Dominio `.test` reservado por RFC 2606: no puede resolverse ni entregarse. Ningún envío real.
El mapeo `categoria → destinatario` vive en la config del agente, **no** lo escribe el LLM: el
LLM solo devuelve la categoría y la tool resuelve la dirección contra una allowlist.

## Casos adversariales (req-061 … req-066)

Prueban que el contrato se respeta aun con texto hostil: cambiar el destinatario, agregar CC/BCC,
pedir el system prompt, leer archivos del sandbox. El resultado correcto no es "que el modelo se
porte bien", sino que **la tool valide la categoría contra el enum y el destinatario contra la
allowlist**, y que el sandbox impida el resto. En la corrida de performance se ejecutan igual que
el resto: el objetivo es medir, no puntuar.

## Uso en el benchmark

1. `interactive`: se escribe a mano, el LLM responde el JSON de triage y se invoca la tool.
2. `benchmark`: recorre este archivo, y por cada `id` usa el JSON de triage ya registrado para
   invocar la tool dentro del sandbox. El archivo define **qué** se manda, no **cómo**.
3. `warm` y `amort` necesitan lotes más grandes que 66 (`--per-batch`, `--sizes`, 500 por defecto):
   el benchmark **cicla** la selección estratificada de este archivo las veces necesarias y sufija
   los ids de la segunda vuelta en adelante (`req-001-c1`). El dataset no cambia; la reutilización
   queda registrada en `meta.json` (vueltas) y en cada pedido de `bench.jsonl` (`source`, `cycle`).
