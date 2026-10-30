# AGX Core API

Servicio que corre en la Jetson AGX Orin.

## Funciones actuales

- API pública para el frontend
- proxy/orquestación de comandos hacia la NX
- retransmisión WebSocket de batería de cámaras
- retransmisión WebSocket de sensores Raspberry vía NX
- health check del Edge Gateway

## Funciones reservadas para siguientes etapas

- almacenamiento definitivo de videos descargados
- Media API central
- extracción/fusión GPMF
- sincronización temporal GNSS/video/IMU
- IA de detección de chispas
- eventos y base de datos

## Ejecutar

Desde la raíz del repositorio:

```bash
uvicorn services.agx_core.app:app --host 0.0.0.0 --port 8000
```

El frontend debe consumir esta API, no la API de la NX.
