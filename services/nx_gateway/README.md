# NX Edge Gateway

Servicio que corre en la Jetson Orin NX.

## Funciones

- controlar GoPro por USB usando serial
- grabar/configurar/consultar estado
- publicar telemetría de batería por WebSocket
- recibir preview de GoPro y reenviarlo por RTSP a MediaMTX en la AGX
- actuar como bridge hacia la Raspberry conectada al segundo RJ45
- gestionar el media de las GoPro (listado, metadata, borrado por archivo)
- transferir media a la AGX en streaming, sin almacenar copia local

## API de media y configuración

```text
GET    /api/v1/cameras/{camera_id}/settings/video
PUT    /api/v1/cameras/{camera_id}/settings/video
POST   /api/v1/cameras/{camera_id}/presets/stream
POST   /api/v1/cameras/{camera_id}/presets/recording
POST   /api/v1/cameras/{camera_id}/presets/recording/4k120
GET    /api/v1/cameras/{camera_id}/media
GET    /api/v1/cameras/{camera_id}/media/latest
GET    /api/v1/cameras/{camera_id}/media/info?path=...
DELETE /api/v1/cameras/{camera_id}/media?path=...
POST   /api/v1/cameras/{camera_id}/media/transfer
```

Notas de uso:

- `PUT` de settings acepta campos parciales; los ausentes se heredan del
  estado real de la cámara y el resultado devuelve los valores que la
  GoPro aplicó de verdad.
- Los presets no aceptan cuerpo JSON: `stream` solicita 1080p/30,
  `recording` solicita 2.7K/120 y `recording/4k120` solicita 4K/120.
  Validan el modelo real informado por la GoPro y nunca reducen resolución
  o FPS si la cámara rechaza la combinación; el error conserva las opciones
  soportadas devueltas por la cámara cuando están disponibles.
- Los presets conservan el HyperSmooth y GPS actuales. Solicitan lente Wide
  solo mediante el mapeo `VideoLens.WIDE` ya soportado por este servicio.
- El preset `stream` cambia el modo de video/grabación, no la resolución del
  preview USB ni de MediaMTX, que actualmente sigue siendo 720p.
- `DELETE` borra **un** archivo. Nunca existe un delete-all en esta API.
- `media/transfer` reenvía `GoPro -> NX -> AGX` en streaming: la NX no
  escribe el MP4 en disco y el archivo original no se borra.
- Con `STREAM` activo las operaciones de media devuelven `409`: entrar
  en modo MEDIA cierra el control USB de esa GoPro.

## Ejecutar

Desde la raíz del repositorio:

```bash
uvicorn services.nx_gateway.app:app --host 0.0.0.0 --port 8001
```

## Variables

Copiar los valores necesarios desde `config/system.example.env`.

`AGX_CORE_BASE` es la API Core de la AGX donde la NX deposita el media
transmitido (`http://10.42.0.1:8000` en el enlace privado).

## Nota

La NX no es el servidor final del sistema. No debe almacenar permanentemente los videos descargados ni ejecutar la fusión final de sensores/video.

## Sobre temporal hacia la AGX

El bridge de sensores añade a cada muestra, sin tocar el timestamp original:

- `source_utc_ns`: UTC del sensor (se conserva).
- `utc_ns`: igual a `source_utc_ns`; nunca la hora de llegada.
- `nx_received_utc_ns`: instante de recepción en la NX.
- `monotonic_ns` y `timestamp_source`: se copian del bloque `timestamp`.
- `sample_id` y `delivery_mode`: se conservan tal cual.

La AGX añade `agx_received_utc_ns` y persiste con timestamp
`source_utc_ns`. `nx_received_utc_ns` y `agx_received_utc_ns` solo se usan
para medir latencias.
