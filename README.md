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

## Configuración

- inventario GoPro: `config/cameras.json`
- variables de red: `config/system.example.env`
- MediaMTX en AGX: `streaming/mediamtx.yml`

## Estado de migración

La arquitectura nueva todavía está en rama feature. La base histórica se conserva hasta validar en hardware la comunicación:

```text
GoPro -> NX -> AGX
Raspberry -> NX -> AGX
```

No fusionar a `main` hasta terminar las pruebas físicas.
