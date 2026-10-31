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
