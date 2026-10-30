# Arquitectura modular Multi-GoPro

## 1. Objetivo

Esta rama introduce una nueva versión de la API capaz de manejar varias GoPro conectadas por USB a una misma NVIDIA Jetson.

La API anterior (`app.py` + `GoProManager`) fue diseñada alrededor de una sola cámara. Esta versión **no elimina todavía la API anterior**: agrega una aplicación nueva (`app_multi.py`) y una capa modular (`gopro_api/`) para poder probar la migración sin romper el sistema ya validado.

Objetivos principales:

- identificar cada cámara por un `camera_id` lógico (`cam1`, `cam2`, `cam3`, ...),
- mantener una sesión `WiredGoPro` independiente por cámara,
- enviar comandos a una cámara específica,
- ejecutar operaciones grupales sobre todas las cámaras habilitadas,
- permitir streaming independiente de cualquier cámara,
- asignar un puerto UDP y un path MediaMTX distintos por cámara,
- publicar telemetría de batería por WebSocket,
- permitir agregar futuras cámaras modificando principalmente configuración, no la API,
- reservar `cam3` para la GoPro MAX hasta que su control USB sea validado.

---

## 2. Estructura

```text
gopro_control/
├── app.py                         # API histórica de una sola GoPro
├── app_multi.py                   # NUEVA API modular multi-GoPro
├── gopro_manager.py               # Implementación base ya validada
├── gopro_api/
│   ├── __init__.py
│   ├── controller.py              # Un controlador por cámara
│   └── registry.py                # Registro/orquestador de cámaras
├── config/
│   └── cameras.json               # Inventario y recursos de cada cámara
├── streaming/
│   ├── mediamtx.yml               # Paths independientes por cámara
│   └── compose.yaml
└── docs/
    └── MULTI_GOPRO_ARCHITECTURE.md
```

---

## 3. Flujo lógico

```text
                         FastAPI app_multi.py
                                │
                                ▼
                         CameraRegistry
                ┌───────────────┼───────────────┐
                ▼               ▼               ▼
              cam1            cam2            cam3
       CameraController CameraController CameraController
                │               │               │
        WiredGoPro(serial) WiredGoPro(serial)  disabled
                │               │
                ▼               ▼
             HERO10          HERO10

Streaming por cámara:

cam1 -> UDP 8554 -> FFmpeg -> RTSP /gopro_cam1 -> MediaMTX -> WebRTC
cam2 -> UDP 8555 -> FFmpeg -> RTSP /gopro_cam2 -> MediaMTX -> WebRTC
cam3 -> UDP 8556 -> FFmpeg -> RTSP /gopro_cam3 -> MediaMTX -> WebRTC
```

Cada `CameraController` tiene su propio:

- `asyncio.Lock`,
- objeto `WiredGoPro`,
- serial,
- IP USB detectada,
- estado de grabación,
- proceso FFmpeg,
- estado de streaming,
- puerto UDP,
- path MediaMTX.

Por tanto, una operación lenta o un cambio de estado de `cam1` no comparte el lock con `cam2`.

---

## 4. Configuración de cámaras

El archivo principal es:

```text
config/cameras.json
```

Ejemplo:

```json
{
  "cam1": {
    "enabled": true,
    "model": "HERO10 Black",
    "driver": "open_gopro",
    "serial": "678504",
    "full_serial": "C3461324678504",
    "firmware": "01.62",
    "role": "stream_record",
    "stream": {
      "udp_port": 8554,
      "mediamtx_path": "gopro_cam1"
    }
  }
}
```

### Campos

- `enabled`: determina si la cámara participa en operaciones grupales.
- `model`: descripción humana del modelo.
- `driver`: backend de control. Actualmente `open_gopro`.
- `serial`: sufijo del serial que se pasa a `WiredGoPro(serial=...)`.
- `full_serial`: serial completo para documentación/inventario.
- `firmware`: versión conocida. No se usa para conectar, pero es importante para diagnóstico.
- `role`: etiqueta descriptiva del uso esperado.
- `stream.udp_port`: puerto UDP local exclusivo para el preview MPEG-TS de esa cámara.
- `stream.mediamtx_path`: path RTSP/WebRTC exclusivo en MediaMTX.

**No almacenar contraseñas Wi-Fi, tokens ni secretos en este archivo.**

---

## 5. Cómo agregar una nueva GoPro

### Paso 1 - validar la cámara aislada

Antes de agregarla a producción:

1. conectar la cámara por USB,
2. comprobar que Linux crea su enlace USB/NCM,
3. probar `WiredGoPro(serial=...)`,
4. consultar `get_camera_state()`,
5. probar grabación START/STOP,
6. verificar que el firmware sea compatible/actual.

Para HERO10 se detectó experimentalmente que una cámara con firmware antiguo podía aceptar comandos de estado pero quedar en modo Webcam y rechazar `shutter`. Por eso firmware forma parte del checklist de alta.

### Paso 2 - agregar entrada a `config/cameras.json`

Ejemplo para una futura `cam4`:

```json
"cam4": {
  "enabled": true,
  "model": "HERO10 Black",
  "driver": "open_gopro",
  "serial": "123456",
  "full_serial": "SERIAL_COMPLETO",
  "firmware": "01.62",
  "role": "stream_record",
  "stream": {
    "udp_port": 8557,
    "mediamtx_path": "gopro_cam4"
  }
}
```

Reglas:

- `camera_id` debe ser único,
- `serial` debe identificar una sola cámara,
- `udp_port` debe ser único,
- `mediamtx_path` debe ser único.

### Paso 3 - agregar path MediaMTX

En `streaming/mediamtx.yml`:

```yaml
paths:
  gopro_cam4:
    source: publisher
```

### Paso 4 - reiniciar API/MediaMTX

La configuración se lee al construir `CameraRegistry`, por lo que hay que reiniciar la aplicación después de modificar `cameras.json`.

No debería ser necesario crear nuevas rutas FastAPI para `cam4`; las rutas usan `{camera_id}`.

---

## 6. GoPro MAX / cam3

`cam3` está registrada pero tiene:

```json
"enabled": false
```

Esto es intencional. La GoPro MAX debe permanecer deshabilitada hasta validar que su modo USB y la versión de Open GoPro utilizada ofrecen las operaciones necesarias para este proyecto.

Una cámara deshabilitada:

- aparece en `GET /cameras`,
- no participa en `connect_all`, grabación grupal ni telemetría grupal,
- rechaza una conexión directa hasta habilitarse.

Cuando la MAX sea validada, completar serial/firmware y cambiar `enabled` a `true`.

---

## 7. Endpoints principales

### Inventario

```text
GET /health
GET /cameras
GET /cameras/{camera_id}
```

### Conexión

```text
POST /cameras/connect
POST /cameras/disconnect
POST /cameras/{camera_id}/connect
POST /cameras/{camera_id}/disconnect
```

### Estado

```text
GET /cameras/state
GET /cameras/{camera_id}/state
GET /cameras/{camera_id}/battery
```

### Grabación

```text
POST /cameras/record/start
POST /cameras/record/stop
POST /cameras/{camera_id}/record/start
POST /cameras/{camera_id}/record/stop
```

### Configuración de video

```text
GET  /cameras/{camera_id}/config/video
POST /cameras/{camera_id}/config/video
```

### Streaming

```text
POST /cameras/{camera_id}/stream/start
POST /cameras/{camera_id}/stream/stop
GET  /cameras/{camera_id}/stream/status
```

Ejemplo cam1:

```text
POST /cameras/cam1/stream/start
```

Cam1 publica en:

```text
RTSP:   rtsp://127.0.0.1:8554/gopro_cam1
WebRTC: /gopro_cam1/
WHEP:   /gopro_cam1/whep
```

Cam2 usa `gopro_cam2`, etc.

### Media

```text
GET  /cameras/{camera_id}/media
GET  /cameras/{camera_id}/media/latest
POST /cameras/{camera_id}/media/download
POST /cameras/{camera_id}/media/download/latest
POST /cameras/{camera_id}/gpmf/download
```

---

## 8. WebSocket de batería

La telemetría de batería se obtiene mediante `get_camera_state()` de Open GoPro.

### Una cámara

```text
WS /ws/cameras/{camera_id}/battery
```

Ejemplo:

```text
ws://JETSON:8000/ws/cameras/cam1/battery
```

También acepta intervalo en segundos:

```text
ws://JETSON:8000/ws/cameras/cam1/battery?interval=1
```

El backend limita el intervalo a un mínimo de 0.5 s y máximo de 30 s.

Payload aproximado:

```json
{
  "ok": true,
  "data": {
    "camera_id": "cam1",
    "serial": "678504",
    "connected": true,
    "battery_present": true,
    "battery_percent": 87,
    "battery_bars": {
      "name": "CHARGING",
      "value": 4
    },
    "overheating": false,
    "recording": false,
    "ready": true,
    "usb_connected": true,
    "timestamp": {
      "utc": "..."
    }
  }
}
```

### Todas las cámaras habilitadas

```text
WS /ws/batteries
```

Este WebSocket publica un snapshot agregado de todas las cámaras habilitadas.

### Importante sobre energía

La API **no mide watts/amperios reales**. `battery_percent`, `charging`, barras y estados relacionados provienen de la cámara. Para potencia eléctrica real se necesita instrumentación USB/alimentación dedicada o telemetría del hardware si está disponible.

La gestión de ahorro energético (idle, pantalla/wireless/GPS, power off, wake por USB/BLE/hardware) queda fuera de esta primera migración y debe implementarse después de validarla experimentalmente.

---

## 9. Ejecutar la nueva API

Mantener el entorno virtual del proyecto:

```bash
cd ~/gopro_control
source .venv/bin/activate
```

Arrancar la versión multi-cámara:

```bash
uvicorn app_multi:app --host 0.0.0.0 --port 8000
```

Documentación Swagger:

```text
http://JETSON:8000/docs
```

La API antigua sigue disponible en `app.py`; no sustituirla hasta finalizar las pruebas multi-cámara.

---

## 10. Secuencia de prueba recomendada

1. Arrancar MediaMTX.
2. Arrancar `app_multi.py`.
3. `GET /health`.
4. `GET /cameras`.
5. `POST /cameras/connect`.
6. `GET /cameras/state`.
7. abrir `WS /ws/batteries`.
8. probar grabación individual cam1.
9. probar grabación individual cam2.
10. probar grabación grupal.
11. probar streaming cam1.
12. detener cam1.
13. probar streaming cam2.
14. probar streams simultáneos únicamente después de validar los anteriores.

---

## 11. Principios para futuros agentes/desarrolladores

1. **No volver a introducir un `gopro_manager` global único.** Toda operación debe resolver primero un `camera_id` mediante `CameraRegistry`.
2. **No usar `WiredGoPro()` sin serial en código multi-cámara.** Siempre abrir la cámara física indicada por su configuración.
3. **No compartir puerto UDP entre cámaras.**
4. **No compartir path MediaMTX entre cámaras.**
5. **Mantener un lock por cámara**, no un lock global para todo el sistema.
6. Las operaciones grupales deben ejecutarse de manera concurrente con `asyncio.gather(..., return_exceptions=True)` para que una cámara con error no derribe las demás.
7. Una cámara nueva se añade primero en configuración; evitar crear código específico `if cam4`, `if cam5`, etc.
8. No habilitar un nuevo modelo hasta validar físicamente conexión, estado, shutter y streaming.
9. No guardar contraseñas/tokens en Git.
10. Mantener `app.py` estable hasta que `app_multi.py` complete la validación funcional.

---

## 12. Estado actual

Validado físicamente antes de esta migración:

- dos HERO10 conectadas simultáneamente a la Jetson,
- selección independiente por serial,
- lectura de estado de ambas,
- grabación simultánea de ambas,
- firmware HERO10 actualizado a 01.62.

Pendiente de validar con esta nueva API:

- endpoints REST multi-cámara,
- WebSocket de batería,
- streaming de cam1 mediante path nuevo `gopro_cam1`,
- streaming de cam2 mediante path nuevo `gopro_cam2`,
- streaming simultáneo de varias cámaras,
- integración posterior de GoPro MAX (`cam3`).
