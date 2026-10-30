# AGENTS.md

## Contexto del proyecto

Este repositorio controla un sistema ferroviario distribuido con:

- Jetson AGX Orin como servidor central
- Jetson Orin NX como Edge Gateway
- hasta 3 GoPro USB conectadas a la NX
- Raspberry Pi conectada al segundo RJ45 de la NX
- ZED-F9R para GNSS/dead reckoning
- ICM-20948 externa usada principalmente como sensor de vibración

Leer primero `docs/SYSTEM_ARCHITECTURE.md`.

## Arquitectura obligatoria

- El frontend habla con la API Core de la AGX.
- La AGX habla con la API Edge Gateway de la NX.
- La NX controla físicamente las GoPro y hace bridge de la Raspberry.
- La Raspberry NO tiene enlace directo a la AGX.
- MediaMTX final corre en la AGX.
- La NX reenvía el preview GoPro por RTSP a la AGX.
- Las grabaciones se guardan primero en la microSD de cada GoPro.
- Las descargas deben terminar en almacenamiento de la AGX.
- La fusión video/GPMF/GNSS/IMU/vibración se realiza en la AGX.

## Servicios nuevos

```text
services/nx_gateway/
services/agx_core/
```

NX:

```bash
uvicorn services.nx_gateway.app:app --host 0.0.0.0 --port 8001
```

AGX:

```bash
uvicorn services.agx_core.app:app --host 0.0.0.0 --port 8000
```

## GoPro

Cada GoPro debe estar identificada por serial en `config/cameras.json`.

Nunca introducir `WiredGoPro()` sin serial en la arquitectura multi-cámara.

Cada cámara debe tener:

- `camera_id`
- serial único
- `asyncio.Lock` propio
- puerto UDP propio
- path MediaMTX propio
- sesión de control independiente

Antes de habilitar una cámara nueva validar individualmente:

1. conexión
2. estado
3. firmware
4. START/STOP de grabación
5. batería
6. streaming

`cam3` GoPro MAX permanece deshabilitada hasta validación específica.

## Código histórico

Los archivos antiguos en la raíz se mantienen como base validada y referencia durante la migración.

No eliminarlos, moverlos ni reescribirlos de forma masiva sin autorización explícita del usuario.

El workspace `TRAIN_SYSTEM.code-workspace` los oculta visualmente para mantener VS Code limpio, pero siguen versionados.

## Flujo Git

- trabajar en ramas feature
- probar en hardware
- no fusionar a `main` sin confirmación explícita del usuario
- no borrar código validado antes de comprobar su reemplazo

## Próximos módulos previstos

AGX:

- almacenamiento/descarga de media
- MediaMTX y frontend
- GPMF parser
- fusión temporal
- IA de chispas
- eventos

NX:

- proxy de media GoPro hacia AGX sin copia permanente
- bridge robusto de telemetría Raspberry
- diagnóstico de red y sensores

Raspberry:

- `/health`
- GNSS ZED-F9R
- telemetría IMU/vibración
- WebSocket `/ws/telemetry`

## Fuente de verdad

La arquitectura física y de responsabilidades está documentada en:

`docs/SYSTEM_ARCHITECTURE.md`
