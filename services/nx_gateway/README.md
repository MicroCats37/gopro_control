# NX Edge Gateway

Servicio que corre en la Jetson Orin NX.

## Funciones

- controlar GoPro por USB usando serial
- grabar/configurar/consultar estado
- publicar telemetría de batería por WebSocket
- recibir preview de GoPro y reenviarlo por RTSP a MediaMTX en la AGX
- actuar como bridge hacia la Raspberry conectada al segundo RJ45

## Ejecutar

Desde la raíz del repositorio:

```bash
uvicorn services.nx_gateway.app:app --host 0.0.0.0 --port 8001
```

## Variables

Copiar los valores necesarios desde `config/system.example.env`.

## Nota

La NX no es el servidor final del sistema. No debe almacenar permanentemente los videos descargados ni ejecutar la fusión final de sensores/video.
