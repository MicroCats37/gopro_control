# Train GoPro Edge System

Sistema distribuido para control de múltiples GoPro, streaming, sensores GNSS/IMU y procesamiento central en Jetson.

## Arquitectura activa

```text
Laptop / Frontend
       |
       v
Jetson AGX Orin
  - AGX Core API
  - MediaMTX
  - IA
  - almacenamiento
       |
       | Ethernet
       v
Jetson Orin NX
  - NX Edge Gateway API
  - 3 GoPro por USB
  - bridge Ethernet hacia Raspberry
       |
       v
Raspberry Pi
  - ZED-F9R
  - ICM-20948
```

## Red validada

```text
AGX Orin <-> Orin NX
Red: 10.42.0.0/24
AGX eno1: 10.42.0.1
NX  eth1: 10.42.0.133

Orin NX <-> Raspberry
Red: 10.43.0.0/24
NX eth0: 10.43.0.1
Raspberry prevista: 10.43.0.2

GoPro cam1 <-> NX
GoPro: 172.25.104.51
NX eth3: 172.25.104.52

GoPro cam2 <-> NX
GoPro: 172.21.100.51
NX eth2: 172.21.100.52
```

La ruta por defecto de la NX debe permanecer por `eth1` hacia `10.42.0.1`. La interfaz `eth0` de sensores no debe crear una ruta por defecto.

Leer primero:

- `AGENTS.md`
- `docs/SYSTEM_ARCHITECTURE.md`
- `docs/MULTI_GOPRO_ARCHITECTURE.md`

## Abrir limpio en VS Code

En lugar de abrir la carpeta directamente:

```bash
code TRAIN_SYSTEM.code-workspace
```

El workspace oculta visualmente los archivos históricos de la raíz, pero **no los elimina**. Siguen versionados como respaldo de la base ya validada.

## APIs

### NX Edge Gateway

```bash
uvicorn services.nx_gateway.app:app --host 0.0.0.0 --port 8001
```

### AGX Core

```bash
uvicorn services.agx_core.app:app --host 0.0.0.0 --port 8000
```

El frontend debe conectarse a la AGX.

Con el servicio AGX Core activo:

```text
REST     http://<AGX>:8000/api/v1/...
WS       ws://<AGX>:8000/ws/sensors
WebRTC   http://<AGX>:8889 + webrtc_url de GET /api/v1/cameras
Media    GET /api/v1/videos y /api/v1/videos/{video_id}/stream
```

El contrato completo, los ejemplos `curl` y las variables del catálogo
están en `services/agx_core/README.md`. El frontend nunca debe usar la
IP privada de la NX (`10.42.0.133`).

## Configuración

- inventario GoPro: `config/cameras.json`
- variables de red: `config/system.example.env`
- MediaMTX en AGX: `streaming/mediamtx.yml`
- ejemplo frontend: `frontend/.env.example`

## Estado de migración

Validado hasta ahora:

```text
cam1 + cam2 -> NX Edge Gateway
NX <-> AGX por 10.42.0.0/24
AGX Core -> NX API
NX -> AGX Core
MediaMTX ejecutándose en AGX
```

Pendiente de validación:

```text
GoPro preview -> NX FFmpeg -> AGX MediaMTX
Raspberry 10.43.0.2 -> NX -> AGX
transferencia de media hacia almacenamiento AGX
sincronización GPMF + GNSS + IMU
```

La arquitectura nueva continúa en rama feature. No fusionar a `main` hasta terminar las pruebas físicas.
