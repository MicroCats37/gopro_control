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
