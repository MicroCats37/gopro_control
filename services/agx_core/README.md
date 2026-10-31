# AGX Core API

Servicio que corre en la Jetson AGX Orin.

## Funciones actuales

- API pública para el frontend
- proxy/orquestación de comandos hacia la NX
- retransmisión WebSocket de batería de cámaras
- retransmisión WebSocket de sensores Raspberry vía NX
- health check del Edge Gateway
- recepción de media en streaming desde la NX (`PUT /api/v1/storage/media/{camera_id}/{filename}`)
- telemetría por frame a partir del GPMF del MP4
  (`POST /api/v1/media/{camera_id}/{filename}/telemetry/process`,
  `GET /api/v1/media/{camera_id}/{filename}/telemetry/status`,
  `GET /api/v1/media/{camera_id}/{filename}/frames/{frame_index}/telemetry`)
- alineación temporal del media: vídeo ↔ GPMF ↔ UTC con anchor GNSS
  (`GET /api/v1/media/{camera_id}/{filename}/time-alignment`)

## Funciones reservadas para siguientes etapas

- Media API central
- fusión GPMF con los sensores de la Raspberry (ZED-F9R / NEO-M8P)
- IA de detección de chispas
- eventos y base de datos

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
