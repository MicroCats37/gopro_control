# AGX Core API

Servicio que corre en la Jetson AGX Orin.

## Funciones actuales

- API pública para el frontend
- proxy/orquestación de comandos hacia la NX
- façade de cámaras: conexión, estado, batería, grabación, streaming,
  settings de video y media, sin exponer la IP privada de la NX
- `GET /api/v1/cameras` enriquecido con estado real, batería, streaming,
  `nx_online` y `webrtc_url`
- catálogo SQLite de videos y API de consulta/playback con HTTP Range
- retransmisión WebSocket de batería de cámaras
- retransmisión WebSocket de sensores Raspberry vía NX
- health check de NX, MediaMTX, InfluxDB, catálogo y raíz de media
- recepción de media en streaming desde la NX (`PUT /api/v1/storage/media/{camera_id}/{filename}`)
- telemetría por frame a partir del GPMF del MP4
  (`POST /api/v1/media/{camera_id}/{filename}/telemetry/process`,
  `GET /api/v1/media/{camera_id}/{filename}/telemetry/status`,
  `GET /api/v1/media/{camera_id}/{filename}/frames/{frame_index}/telemetry`)
- alineación temporal del media: vídeo ↔ GPMF ↔ UTC con anchor GNSS
  (`GET /api/v1/media/{camera_id}/{filename}/time-alignment`)
- sesiones, eventos, resumen y timeline por sesión
- asociación automática de videos y telemetría a la sesión activa
- fusión temporal frame ↔ GNSS/IMU/vibración/eventos
  (`GET /api/v1/videos/{video_id}/frames/{frame_index}/context`,
  `GET /api/v1/videos/{video_id}/frames/{frame_index}/time`,
  `GET /api/v1/videos/{video_id}/frame-at`,
  `GET /api/v1/fusion/context`)

## Contrato frontend

El frontend habla **solo** con la AGX. Nunca debe conocer `10.42.0.133`.

| uso | URL |
| --- | --- |
| REST | `http://<AGX>:8000/api/v1/...` |
| WebSocket sensores | `ws://<AGX>:8000/ws/sensors` |
| WebSocket cámaras | `ws://<AGX>:8000/ws/cameras` |
| WebSocket batería | `ws://<AGX>:8000/ws/cameras/{camera_id}/battery` |
| WebRTC | `http://<AGX>:8889` + el path relativo de `webrtc_url` |

`GET /api/v1/cameras` devuelve una lista con:

```json
{
  "camera_id": "cam1",
  "enabled": true,
  "model": "HERO10 Black",
  "serial": "678504",
  "connected": true,
  "recording": false,
  "streaming": true,
  "battery": {"battery_percent": 87, "charging": false},
  "battery_percent": 87,
  "nx_online": true,
  "webrtc_url": "/webrtc/gopro_cam1"
}
```

Si falla una consulta individual (estado, batería o streaming), el campo
correspondiente queda en `null` y el error se describe en `errors`; una
cámara desconectada no tumba la respuesta ni el backend.

### Ejemplos

```bash
BASE=http://<AGX>:8000/api/v1

curl "$BASE/cameras"
curl -X POST "$BASE/cameras/cam1/connect"
curl "$BASE/cameras/cam1/state"
curl "$BASE/cameras/cam1/battery"
curl -X POST "$BASE/cameras/cam1/record/start"
curl -X POST "$BASE/cameras/cam1/record/stop"
curl -X POST "$BASE/cameras/cam1/stream/start"
curl "$BASE/cameras/cam1/stream/status"
curl "$BASE/cameras/cam1/settings/video"
curl -X PUT "$BASE/cameras/cam1/settings/video" \
  -H 'Content-Type: application/json' -d '{"fps": 60}'
curl "$BASE/cameras/cam1/media?type=video"
curl -X POST "$BASE/cameras/cam1/media/transfer" \
  -H 'Content-Type: application/json' \
  -d '{"path": "100GOPRO/GX010673.MP4"}'

curl "$BASE/videos?camera_id=cam1&limit=20"
curl "$BASE/videos/<video_id>"
curl -OJ "$BASE/videos/<video_id>/stream"
curl -H 'Range: bytes=0-1048575' "$BASE/videos/<video_id>/stream" -o chunk.mp4
```

`playback_url` siempre es relativo (`/api/v1/videos/<video_id>/stream`).
La API de videos nunca devuelve rutas absolutas del disco.

## Catálogo de media

- Raíz física: `AGX_MEDIA_ROOT` (`/home/jetson/gopro_media` en esta AGX).
- Catálogo SQLite: `AGX_MEDIA_CATALOG_DB`, por defecto
  `<AGX_MEDIA_ROOT>/catalog.db`.
- El MP4 **no** se guarda en SQLite: solo metadatos y `relative_path`.
- `video_id` es estable (UUID5 derivado del SHA256 en la primera
  ingesta). Si se reemplaza el contenido de la misma ruta, la fila
  conserva su `video_id` y actualiza SHA/metadatos.
- Estructura por defecto: `camN/filename.MP4` para no romper la
  transferencia ni la telemetría ya validadas.
- Disposición opcional por fecha: `AGX_MEDIA_DATE_LAYOUT=1` escribe
  `camN/YYYY-MM-DD/filename.MP4`; los históricos no se migran.
- Transferencia: `.part` → SHA256 → `os.replace` atómico → `ffprobe` →
  upsert en `videos` → `video_id`. Un SHA ya existente no duplica fila.
- Recovery interno (no borra archivos):

```bash
python -m services.agx_core.media_recovery
python -m services.agx_core.media_recovery --root /home/jetson/gopro_media
```

## Sesiones y eventos

Una sesión agrupa los videos, eventos y telemetría de un recorrido o
prueba. Solo puede existir una sesión `active` a la vez: un segundo
`start` devuelve `409`. La sesión vive en el catálogo SQLite y sobrevive
reinicios de la AGX; al arrancar se recupera la sesión activa y se
registra un evento `system` con `metadata.event = "agx_restart"`.

Estados:

```text
created -> active -> stopped | completed
created | active -> aborted
```

| uso | endpoint |
| --- | --- |
| crear | `POST /api/v1/sessions` |
| listar | `GET /api/v1/sessions?status=&limit=` |
| activa | `GET /api/v1/sessions/active` |
| detalle | `GET /api/v1/sessions/{session_id}` |
| iniciar | `POST /api/v1/sessions/{session_id}/start` |
| detener | `POST /api/v1/sessions/{session_id}/stop` |
| abortar | `POST /api/v1/sessions/{session_id}/abort` |
| resumen | `GET /api/v1/sessions/{session_id}/summary` |
| timeline | `GET /api/v1/sessions/{session_id}/timeline?limit=1000` |

Crear sesión:

```bash
curl -X POST "$BASE/sessions" \
  -H 'Content-Type: application/json' \
  -d '{
    "name": "Recorrido 2026-11-02",
    "description": "Prueba de aceptación",
    "display_name": "Recorrido AM",
    "metadata": {"line": "L1"}
  }'
```

`stop` acepta un cuerpo opcional para elegir el estado final:

```bash
curl -X POST "$BASE/sessions/<session_id>/stop" \
  -H 'Content-Type: application/json' -d '{"status": "completed"}'
```

`abort` acepta `{"reason": "..."}`. El motivo queda como evento `system`.

### Asociación automática

- **Videos**: cualquier transferencia `PUT /api/v1/storage/media/...`
  mientras hay sesión activa se asocia a esa sesión. Sin sesión,
  `session_id` queda `null`. La transferencia nunca falla por un problema
  de sesión.
- **Telemetría**: con sesión activa, los measurements `gnss`, `imu`,
  `vibration` y `system_latency` incluyen el tag `session_id`. Sin sesión
  el tag no se escribe, por lo que los históricos no cambian.
- **Eventos**: si `POST /api/v1/events` no recibe `session_id` y hay una
  sesión activa, se asocia automáticamente.

Filtros:

```text
GET /api/v1/videos?session_id=<session_id>
GET /api/v1/history/gnss?session_id=<session_id>&from_ns=&to_ns=&limit=
GET /api/v1/history/imu?session_id=<session_id>
GET /api/v1/history/vibration?session_id=<session_id>
GET /api/v1/history/system_latency?session_id=<session_id>
GET /api/v1/events?session_id=<session_id>&event_type=&camera_id=&from_ns=&to_ns=&limit=
GET /api/v1/events/{event_id}
```

El filtro `session_id` del historial se aplica en Flux, dentro de
InfluxDB; nunca se descarga la serie completa para filtrar en Python.

### Eventos

Tipos iniciales: `manual`, `system`, `camera`, `spark_detection`. En esta
etapa no hay IA: `spark_detection` solo está reservado en el contrato.

```bash
curl -X POST "$BASE/events" \
  -H 'Content-Type: application/json' \
  -d '{
    "event_type": "manual",
    "camera_id": "cam1",
    "severity": "info",
    "latitude": -12.0794,
    "longitude": -77.0724,
    "metadata": {"note": "inicio de recorrido"}
  }'
```

Campos: `event_id`, `session_id`, `event_type`, `utc_ns`, `camera_id`,
`video_id`, `frame_index`, `severity`, `confidence`, `latitude`,
`longitude`, `metadata`, `created_at`.

### Resumen y timeline

`GET /api/v1/sessions/{session_id}/summary` devuelve la sesión, sus
videos, el conteo de eventos por tipo y el conteo/extremos de telemetría
por measurement. No incluye muestras crudas.

`GET /api/v1/sessions/{session_id}/timeline` devuelve una secuencia
ordenada por `utc_ns` con los tipos:

```text
session_start, video_start, event, video_end, session_stop
```

No incluye muestras IMU/GNSS: solo el recorrido de negocio. El límite de
eventos se controla con `?limit=` (1..5000).

### Flujo recomendado para el frontend

1. `POST /api/v1/sessions` → `created`
2. `POST /api/v1/sessions/{id}/start` → `active`
3. operar: cámaras, transferencias, telemetría, `POST /api/v1/events`
4. `POST /api/v1/sessions/{id}/stop` → `completed` o `stopped`
5. `GET /api/v1/sessions/{id}/summary` y `/timeline`

### Migración del catálogo

La migración es idempotente y no recrea tablas:

```bash
python -m services.agx_core.catalog_migrate
python -m services.agx_core.catalog_migrate --path /home/jetson/gopro_media/catalog.db
```

Añade `sessions`, `events`, `videos.session_id` y sus índices. Conserva
los videos, SHA, `video_id`, rutas y metadatos existentes.

## Health

`GET /health` comprueba de forma independiente:

- `nx_gateway` / `edge_gateway_reachable`
- `media_catalog`
- `media_root`
- `influx`
- `mediamtx`
- `session` (`active_session_id`, `status`, `started_at_utc_ns`)

El endpoint sigue respondiendo `200` con `ok: true` aunque una cámara, una
dependencia o la consulta de sesión no esté disponible; cada bloque informa
su propio estado. `ok` nunca depende de que exista una sesión activa.

## Funciones reservadas para siguientes etapas

- IA de detección de chispas
- eventos de negocio sobre el catálogo

## Ejecutar

Desde la raíz del repositorio:

```bash
uvicorn services.agx_core.app:app --host 0.0.0.0 --port 8000
```

El frontend debe consumir esta API, no la API de la NX.

## Almacenamiento de media

La NX reenvía en streaming los archivos de la GoPro; la AGX los recibe
chunk a chunk (nunca el MP4 completo en memoria), calcula su SHA256 y
los deja en disco con un renombrado atómico: el archivo final solo
aparece cuando está completo.

```text
PUT /api/v1/storage/media/{camera_id}/{filename}
```

La raíz de almacenamiento se define con `AGX_MEDIA_ROOT`:

| valor | uso |
| --- | --- |
| `/data/gopro` | valor por defecto del código |
| `/home/jetson/gopro_media` | valor real de esta AGX (`/data` es root-only, 0700) |

Cada archivo queda en `<AGX_MEDIA_ROOT>/<camera_id>/<filename>`.

El despliegue en esta AGX usa:

```bash
AGX_MEDIA_ROOT=/home/jetson/gopro_media \
uvicorn services.agx_core.app:app --host 0.0.0.0 --port 8000
```

## Telemetría persistente e InfluxDB

La AGX consume `WS /ws/sensors` de la NX con un writer de fondo y persiste
la telemetría en una instancia propia de InfluxDB 2.x en `127.0.0.1:8087`
(nunca en la instancia de monitorización de `8086`).

El sobre temporal que acompaña a cada muestra es:

| campo | significado |
| --- | --- |
| `source_utc_ns` | instante UTC del sensor; **único timestamp de escritura** |
| `utc_ns` | igual a `source_utc_ns` cuando hay timestamp válido |
| `nx_received_utc_ns` | llegada a la NX (solo latencia) |
| `agx_received_utc_ns` | llegada a la AGX (solo latencia) |
| `monotonic_ns` | reloj monótono del emisor |
| `timestamp_source` | `gnss` o `system` |

La hora de recepción nunca sustituye a `source_utc_ns`. El dedupe lógico usa
`measurement + tags + source_utc_ns`, de modo que un replay y el flujo vivo
no generan points duplicados.

Measurements y campos principales:

| measurement | tags | campos |
| --- | --- | --- |
| `gnss` | `source`, `method`, `timestamp_source` | `lat`, `lon`, `alt_m`, `speed_mps`, `heading_deg`, `valid`, `fix_type`, `num_sv`, `h_acc_m`, `v_acc_m`, `hdop` |
| `imu` | `sensor`, `timestamp_source` | `accel_x/y/z` (m/s²), `gyro_x/y/z` (°/s), `temperature_c`, `accel_z_g` |
| `vibration` | `sensor`, `axis`, `timestamp_source` | `accel_z_mean`, `accel_z_rms`, `accel_z_peak`, `accel_z_peak_to_peak`, `window_samples`, `window_s` |
| `system_latency` | `timestamp_source` | `source_to_nx_ns`, `nx_to_agx_ns`, `source_to_agx_ns`, `nx_received_utc_ns`, `agx_received_utc_ns`, `sample_id`, `delivery_mode` |

Variables (fichero de secretos fuera del repositorio):

| variable | valor |
| --- | --- |
| `INFLUX_URL` | `http://127.0.0.1:8087` |
| `INFLUX_ORG` | `gopro` |
| `INFLUX_BUCKET` | `train_telemetry` |
| `INFLUX_TOKEN` | token de la instancia propia (nunca en Git) |

API de consulta:

```text
GET /api/v1/history/gnss?from_ns=&to_ns=&limit=
GET /api/v1/history/imu?from_ns=&to_ns=&limit=
GET /api/v1/history/vibration?from_ns=&to_ns=&limit=
GET /api/v1/history/system_latency?from_ns=&to_ns=&limit=
GET /api/v1/storage/status
```

Los items se devuelven en orden cronológico (`source_utc_ns` ascendente).

## Fusión temporal frame ↔ telemetría

La fusión une el timeline del MP4 con GNSS, IMU, vibración y eventos. El
instante de unión es siempre `frame_utc_ns`; **nunca** la hora de recepción
de la NX o la AGX.

### Timeline de frames

El timeline se persiste en `<video>.frames.jsonl`, generado por
`POST /api/v1/media/{camera_id}/{filename}/telemetry/process`. Cada línea
conserva el PTS real del contenedor y el UTC derivado del anchor GNSS
`GPSU`:

```text
utc_ns(frame) = video_start_utc_ns + pts_time_exacto
video_start_utc_ns = mediana( GPSU_b - (STMP_b + offset_b) )
```

No se reconstruye si el sidecar ya existe:

- `< 8 MiB`: se carga completo en memoria y se cachea por `(ruta, mtime,
  tamaño)`.
- `>= 8 MiB`: se construye un índice de offsets en memoria y cada frame se
  lee a demanda. La búsqueda por UTC usa un array ordenado con `bisect`.
- Sin sidecar: fallback `fps_fallback` con `duration_s`/`fps` del catálogo o
  de ffprobe. Se marca `timestamp_source="fps_fallback"` y
  `timestamp_quality="low"`; nunca se presenta como GNSS.

Tamaño orientativo del sidecar: ~1.5 KB por frame (incluye posición y
muestras GPMF del frame). A 120 fps son ~180 KB/s (~648 MB/hora); a 30 fps
~162 MB/hora. El índice en memoria de un sidecar grande ocupa ~32 bytes por
frame, no el JSON completo.

### Endpoints

| uso | endpoint |
| --- | --- |
| tiempo de un frame | `GET /api/v1/videos/{video_id}/frames/{frame_index}/time` |
| UTC → frame | `GET /api/v1/videos/{video_id}/frame-at?utc_ns=` |
| contexto del frame | `GET /api/v1/videos/{video_id}/frames/{frame_index}/context` |
| contexto por UTC | `GET /api/v1/fusion/context?utc_ns=&session_id=&video_id=&camera_id=` |

`/time` devuelve `frame_index`, `utc_ns`, `time_s`, `timestamp_source`,
`confidence`, `frame_count` y el modelo de tiempo (`timing_model`,
`residual_p90_ms`, `drift_ppm`).

`/frame-at` devuelve el frame más cercano y `delta_ns = utc_ns -
frame_utc_ns`. Si el timeline no tiene UTC devuelve `frame_index=null` y
`confidence="unavailable"`; no inventa un instante.

`/context` devuelve:

```json
{
  "video_id": "...",
  "session_id": "...",
  "camera_id": "cam1",
  "frame_index": 228,
  "frame": {
    "frame_index": 228,
    "frame_pts": 7600760,
    "frame_time_s": 7.574233,
    "frame_utc_ns": 1793494378566148597,
    "timestamp_source": "gpmf_gpsu_anchor",
    "timestamp_quality": "high",
    "fps_nominal": 29.97002997002997,
    "fps_measured": 29.97,
    "raw_creation_time": "2026-10-31T19:51:50Z",
    "inferred_correction_s": 18060.99,
    "timezone_correction_s": 18000.0,
    "clock_residual_s": 60.99,
    "gnss_anchor_utc_ns": 1793494370991915264,
    "residual_p90_ms": 2.07,
    "drift_ppm": 744.8,
    "gopro_gpmf": {"position": {}, "accel": {}, "gyro": {}}
  },
  "gnss": {
    "available": true,
    "method": "interpolated",
    "source": "zed_f9r_gnss",
    "lat": -12.08,
    "lon": -77.07,
    "interpolation_fraction": 0.5,
    "before_utc_ns": 0,
    "after_utc_ns": 0,
    "age_before_ms": 50.0,
    "age_after_ms": 50.0,
    "gap_ms": 100.0,
    "quality": {
      "level": "good",
      "fix_type": 3,
      "gnss_fix_ok": true,
      "num_sv": 22,
      "h_acc_m": 3.5,
      "gap_ms": 100.0
    }
  },
  "imu": {"available": true, "nearest_sample": {}, "delta_ms": 0.0, "count": 1,
          "accel_rms": 9.8, "gyro_rms": 1.0, "samples": []},
  "vibration": {"available": true, "match": {}, "delta_ms": 0.0, "count": 1,
                "rms": 1.01, "peak": 1.04, "peak_to_peak": 0.08},
  "latency": {"available": true, "diagnostic_only": true,
              "source_to_agx_ms": 20.0},
  "events": {"items": [], "exact_count": 0, "temporal_count": 0,
             "tolerance_ms": 50, "session_scoped": true},
  "fusion": {
    "frame_to_gnss_delta_ms": 0.0,
    "frame_to_imu_delta_ms": 0.0,
    "frame_to_vibration_delta_ms": 0.0,
    "session_scoped": true,
    "session_scope": "video_session",
    "influx_windows": {"gnss_ms": 2000, "imu_ms": 50,
                       "vibration_ms": 500, "latency_ms": 50},
    "query_errors": {},
    "quality": {"level": "high", "components": {...}, "rule": "..."}
  }
}
```

### Reglas de fusión

- **Frame**: `frame_utc_ns` sale del PTS del contenedor + anchor GNSS. El
  `creation_time` del MP4 es hora local mal etiquetada como `Z`: solo se usa
  para inferir la zona horaria, nunca como UTC. No hay ningún `+5 h`
  hardcodeado; la corrección sale de `GPSU`.
- **GNSS**: se consulta Influx en ±2 s. Se interpola lat/lon/alt/velocidad/
  rumbo solo si hay muestras válidas antes y después, de la misma fuente y
  con hueco ≤ `GNSS_MAX_INTERPOLATION_GAP_MS` (2000 ms). Si no, se usa la
  muestra más cercana dentro de `GNSS_NEAREST_MAX_MS`; si no hay, el frame
  se devuelve con `gnss.available=false`. Un fix inválido (ZED-F9R en
  `INITIALIZING`) no se convierte en `dead_reckoning`: se conserva la fuente
  real y `quality.level="invalid"`.
- **IMU**: se consulta ±50 ms; `nearest_sample` y, si se pide
  `imu_window_ms=N`, agregado `count`, `accel_rms`, `gyro_rms` y como máximo
  8 muestras (nunca cientos).
- **Vibración**: se consulta ±500 ms; `match`, `delta_ms` y, si se pide
  `vibration_window_ms=N`, `rms`, `peak`, `peak_to_peak` y
  `window_start_utc_ns`/`window_end_utc_ns`.
- **Eventos**: exactos por `video_id == video_id AND frame_index ==
  frame_index`; además temporales por `|utc_ns - frame_utc_ns| <=
  EVENT_MATCH_TOLERANCE_MS` (50 ms). Cada item lleva
  `match_type="exact_frame_match"` o `"temporal_match"`.
- **Sesión**: si `videos.session_id` no es `null`, telemetría y eventos se
  filtran por ese `session_id` en Influx/SQLite (`session_scoped=true`). Si
  el vídeo no tiene sesión, se usa la ventana temporal global
  (`session_scope="global_temporal"`, `session_scoped=false`). No se mezcla
  una sesión con datos globales.
- **Latencia**: `nx_received_utc_ns`, `agx_received_utc_ns`,
  `source_to_nx_ms`, `nx_to_agx_ms` y `source_to_agx_ms` son solo
  diagnóstico. Nunca sustituyen a `frame_utc_ns`.

### Calidad

La calidad del frame y la del GNSS son campos separados:

| campo | valores | regla |
| --- | --- | --- |
| `frame.timestamp_quality` | `high` | `GPSU` + origen high + residual p90 ≤ 25 ms + deriva ≤ 5000 ppm |
| | `medium` | `GPSU` + origen high/medium + residual p90 ≤ 150 ms + deriva ≤ 5000 ppm |
| | `low` | `creation_time`, `fps_fallback` o peor residual/deriva |
| | `unavailable` | sin UTC |
| `gnss.quality.level` | `good` | fix válido, fix_type ≥ 3, h_acc ≤ 5 m y hueco dentro del máximo |
| | `degraded` | fix válido con peor precisión o ventana dudosa |
| | `invalid` | hay muestra pero no es un fix utilizable |
| | `unavailable` | sin muestras en la ventana |

Calidad global (`fusion.quality.level`), regla explícita:

```text
high        = frame high + GNSS good + IMU + vibración
medium      = frame high/medium + GNSS good/degraded
              (o frame high + IMU + vibración sin GNSS)
low         = parcial o degradado
unavailable = sin tiempo de frame y sin telemetría
```

### Variables de fusión

| variable | defecto | significado |
| --- | --- | --- |
| `GNSS_MAX_INTERPOLATION_GAP_MS` | `2000` | hueco máximo para interpolar |
| `GNSS_NEAREST_MAX_MS` | `2000` | distancia máxima para aceptar un fix aislado |
| `EVENT_MATCH_TOLERANCE_MS` | `50` | tolerancia de asociación temporal de eventos |

### Límites y errores

- `frame_index < 0` o `>= frame_count`: HTTP `416` con
  `Content-Range: frames */<frame_count>` y detalle
  `{"error":"frame_out_of_range", "frame_index", "frame_count"}`.
- `video_id` desconocido: HTTP `404`.
- Timeline inexistente o ruta de media inválida: HTTP `404`.
- Influx deshabilitado o con error: el contexto responde `200`, el bloque
  afectado queda `available=false` y el motivo aparece en
  `fusion.query_errors`. Un fallo de telemetría no tumba el frame.

Ejemplos:

```bash
BASE=http://<AGX>:8000/api/v1
curl "$BASE/videos/<video_id>/frames/0/time"
curl "$BASE/videos/<video_id>/frame-at?utc_ns=1793494378566148597"
curl "$BASE/videos/<video_id>/frames/0/context?imu_window_ms=20&vibration_window_ms=200"
curl "$BASE/fusion/context?utc_ns=1793494378566148597&camera_id=cam1"
```
