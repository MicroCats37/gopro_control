# Arquitectura del sistema distribuido GoPro + sensores

## Objetivo

Este repositorio evoluciona de una API monolítica de una sola GoPro a una arquitectura distribuida con dos APIs:

1. **API Edge Gateway en Jetson Orin NX**
2. **API Core en Jetson AGX Orin**

La Orin NX es el único equipo conectado físicamente a las tres GoPro por USB y también actúa como puente hacia la Raspberry Pi conectada al segundo puerto Ethernet de la NX.

La AGX Orin es el servidor central del sistema. El operador se conecta a la AGX desde el frontend y no necesita conocer las IP de las GoPro ni de la Raspberry.

---

## Topología física

```text
Laptop / navegador
        |
        | Ethernet
        v
Jetson AGX Orin
  - Frontend
  - API Core
  - MediaMTX
  - IA de chispas
  - almacenamiento
  - fusión temporal
        |
        | Ethernet único
        v
Jetson Orin NX
  - API Edge Gateway
  - Camera Gateway
  - Sensor Bridge
  |
  +-- USB --> cam1 HERO10
  +-- USB --> cam2 HERO10
  +-- USB --> cam3 GoPro MAX (pendiente)
  |
  +-- Ethernet #2 --> Raspberry Pi
                     - ZED-F9R
                     - ICM-20948
                     - sensores futuros
```

La Raspberry **no tiene enlace Ethernet directo a la AGX**. Todo su tráfico pasa por la Orin NX.

---

# 1. Responsabilidades de la Jetson Orin NX

La NX debe verse como un **Edge Gateway** con dos subsistemas.

## 1.1 Camera Gateway

Responsabilidades:

- descubrir y abrir cada GoPro por serial
- mantener una sesión `WiredGoPro` independiente por cámara
- START/STOP de grabación
- configuración de video
- lectura de batería y estado
- preview/streaming de una cámara seleccionada
- acceso a media/GPMF
- transferir archivos hacia la AGX
- no almacenar de forma permanente los videos del sistema

Las grabaciones permanecen en la microSD de cada GoPro hasta que la AGX solicite la descarga.

## 1.2 Sensor Bridge

Responsabilidades:

- comunicarse con la Raspberry por el segundo RJ45
- consultar salud del nodo de sensores
- recibir GNSS/IMU/telemetría
- reenviar datos a la AGX
- no fusionar datos en la NX

La lógica de sensores permanece en la Raspberry. La NX funciona como puente y punto de agregación.

---

# 2. Responsabilidades de la Jetson AGX Orin

La AGX es el servidor central.

Responsabilidades:

- servir el frontend al operador
- exponer la API pública del sistema
- controlar las cámaras a través de la NX
- consumir telemetría de batería a través de la NX
- consumir telemetría de la Raspberry a través de la NX
- ejecutar MediaMTX
- recibir streams reenviados por la NX
- ejecutar IA de detección de chispas
- almacenar videos descargados
- almacenar eventos y metadata
- fusionar temporalmente video + GPMF + GNSS + IMU + vibración

El frontend debe hablar principalmente con la **API Core de la AGX**, no directamente con la NX.

---

# 3. Flujo de control de cámaras

```text
Frontend
  -> AGX API Core
      -> NX API Edge Gateway
          -> CameraRegistry
              -> CameraController(camX)
                  -> WiredGoPro(serial=...)
                      -> GoPro USB
```

Cada cámara tiene su propia sesión y `asyncio.Lock`.

Nunca usar `WiredGoPro()` sin serial en el código multi-cámara.

---

# 4. Flujo de grabación

La grabación se realiza dentro de cada GoPro.

```text
AGX -> NX -> GoPro START
             |
             v
        microSD GoPro
```

El MP4 no atraviesa Ethernet durante la grabación.

Esto reduce tráfico de red y carga en la NX.

---

# 5. Flujo de streaming

El preview de GoPro entra a la NX y la NX lo reenvía a MediaMTX en la AGX.

```text
GoPro
  -> USB Preview
      -> NX
          -> FFmpeg
              -> RTSP por Ethernet
                  -> MediaMTX en AGX
                      +-> frontend
                      +-> IA
```

Paths propuestos:

```text
cam1 -> gopro_cam1
cam2 -> gopro_cam2
cam3 -> gopro_cam3
```

Puertos UDP locales de recepción en NX:

```text
cam1 -> 8554
cam2 -> 8555
cam3 -> 8556
```

La dirección de publicación RTSP debe configurarse con una variable de entorno en NX:

```text
AGX_MEDIAMTX_RTSP_BASE=rtsp://<IP_AGX>:8554
```

Ejemplo:

```text
rtsp://10.42.0.1:8554/gopro_cam1
```

MediaMTX debe ejecutarse en la AGX, no en la NX en la arquitectura final.

---

# 6. Flujo de descarga de archivos

Objetivo final:

```text
microSD GoPro
   -> USB
      -> NX
         -> streaming de bytes por Ethernet
            -> AGX
               -> almacenamiento local AGX
```

Evitar el patrón:

```text
GoPro -> archivo completo en NX -> copiar archivo a AGX
```

La NX debe actuar como proxy de transferencia siempre que sea posible.

Estructura sugerida en AGX:

```text
/data/gopro/
  cam1/YYYY-MM-DD/
  cam2/YYYY-MM-DD/
  cam3/YYYY-MM-DD/
```

---

# 7. Telemetría de batería

La NX consulta la batería directamente con Open GoPro y la expone por WebSocket.

Campos actuales:

- `battery_present`
- `battery_percent`
- `battery_bars`
- `charging`
- `overheating`
- `recording`
- `ready`
- `usb_connected`

La NX expone:

```text
/ws/cameras/{camera_id}/battery
/ws/batteries
```

La AGX puede consumir `/ws/batteries` y retransmitirlo al frontend.

No asumir que estos datos representan corriente, voltaje o potencia instantánea.

---

# 8. Sensor Gateway Raspberry

La Raspberry conserva su propia API/servicio de sensores.

Diseño previsto:

```text
GET /health
GET /gnss/status
GET /imu/status
WS  /ws/telemetry
```

Payload conceptual:

```json
{
  "timestamp_utc": "...",
  "gnss": {
    "lat": 0.0,
    "lon": 0.0,
    "alt": 0.0,
    "speed_mps": 0.0,
    "heading_deg": 0.0,
    "fix": "3D",
    "dead_reckoning": false
  },
  "vibration": {
    "accel_x": 0.0,
    "accel_y": 0.0,
    "accel_z": 0.0,
    "gyro_x": 0.0,
    "gyro_y": 0.0,
    "gyro_z": 0.0
  }
}
```

La NX se conecta a esta API y la expone hacia la AGX mediante su propio namespace.

Rutas propuestas en NX:

```text
GET /api/v1/sensors/health
WS  /ws/sensors
```

---

# 9. Sincronización temporal y fusión en AGX

Meta final:

```text
frame de video
+ GPMF GoPro
+ GNSS ZED-F9R
+ IMU del ZED-F9R
+ ICM-20948 usada como vibración
+ evento IA
```

Todos los registros deben incluir timestamps de alta resolución.

El servicio de fusión pertenece a la AGX.

Ejemplo conceptual:

```json
{
  "camera_id": "cam1",
  "frame": 18342,
  "timestamp_utc": "2026-10-30T20:15:04.283Z",
  "gopro": {
    "gps": {},
    "accel": [],
    "gyro": []
  },
  "navigation": {
    "source": "zed-f9r",
    "lat": 0.0,
    "lon": 0.0,
    "speed_mps": 0.0
  },
  "vibration": {
    "sensor": "icm-20948",
    "accel_x": 0.0,
    "accel_y": 0.0,
    "accel_z": 0.0
  }
}
```

## 9.1 Línea temporal del vídeo GoPro (ya implementada en la AGX)

El vídeo de GoPro lleva su propia línea temporal y hay que alinearla con el
UTC **antes** de fusionar nada. Los relojes que conviven en el MP4:

| reloj | fuente | referencia |
| --- | --- | --- |
| video | `PTS` del contenedor | primer frame = 0 |
| GPMF | `STMP` (µs absolutos) | inicio de la grabación |
| GNSS | `GPSU` | **UTC absoluto** |
| cámara | `creation_time` | hora local mal etiquetada como `Z` |

Reglas:

1. El UTC de referencia sale del **GNSS** (`GPSU`), nunca del
   `creation_time`: GoPro escribe la hora local con un sufijo `Z` que no
   significa UTC (en el fichero de referencia son 5 h de diferencia).
2. El desfase entre el reloj GPMF y el `PTS` del contenedor se deriva
   bloque a bloque (`PTS` del paquete `gpmd` frente al `STMP` del stream) y
   se resume con la mediana de todos los bloques.
3. La zona horaria se separa del error del reloj de la cámara: la primera
   es un número entero de horas, el segundo es un residuo pequeño.
4. Cada frame expone su `utc_ns` y un bloque `time_alignment` con el
   método, la confianza, el offset GPMF→vídeo y el desfase de zona
   horaria aplicado.

Detalle y código: `services/telemetry/README.md` y
`services/telemetry/alignment.py`.

## 9.2 Contrato de timestamps de la Raspberry (pendiente)

La Raspberry **aún no se integra**. Cuando se implemente, cada sample que
llegue de ella debe traer:

| campo | obligatoriedad | significado |
| --- | --- | --- |
| `utc_ns` | obligatorio | instante absoluto en UTC (ns desde epoch) |
| `monotonic_ns` | obligatorio | reloj monotónico del emisor (ns), sin saltos |
| `source_timestamp` | obligatorio | marca temporal original del sensor |

Reglas de fusión:

1. La AGX fusiona **por UTC**, nunca por índice de sample: vídeo, GPMF y
   Raspberry tienen tasas y desfases distintos.
2. `monotonic_ns` permite detectar Lost Events del reloj del emisor (el
   UTC puede saltar por NTP) y `source_timestamp` documenta el origen de
   cada muestra.
3. El instante de captura del vídeo es su `utc_ns` ya alineado con el
   anchor GNSS. Una muestra de la Raspberry se asocia al frame cuyo
   `utc_ns` cae en su ventana de tolerancia, **nunca** por posición en la
   lista.
4. La Raspberry no aporta un reloj absoluto propio: su `utc_ns` debe venir
   sincronizado (NTP/PPS contra el mismo UTC de la AGX). Si no puede
   sincronizarse se marca como no sincronizado y la fusión lo ignora en
   lugar de alinearlo por índice.

---

# 10. Dos APIs

## NX API Edge Gateway

Namespace principal:

```text
/api/v1/cameras/...
/api/v1/sensors/...
/ws/cameras/...
/ws/sensors
```

Esta API conoce hardware físico.

## AGX API Core

Namespace principal:

```text
/api/v1/system/...
/api/v1/cameras/...
/api/v1/sensors/...
/api/v1/events/...
/api/v1/media/...
/ws/system
/ws/cameras
/ws/sensors
```

Esta API es la interfaz pública para frontend y servicios centrales.

---

# 11. Estructura del repositorio

```text
services/
  nx_gateway/
    app.py
    sensor_bridge.py
    README.md

  agx_core/
    app.py
    nx_client.py
    README.md

gopro_api/
  controller.py
  registry.py

config/
  cameras.json
  system.example.env

streaming/
  mediamtx.yml

docs/
  SYSTEM_ARCHITECTURE.md
  MULTI_GOPRO_ARCHITECTURE.md

frontend/

legacy/base existente en raíz
```

Por ahora la base anterior se conserva para no perder código validado. No eliminar ni mover los managers antiguos hasta validar la nueva arquitectura de extremo a extremo.

---

# 12. Cómo agregar una nueva GoPro

1. Conectar físicamente la cámara a la NX.
2. Obtener el serial completo.
3. Verificar firmware.
4. Ejecutar diagnóstico individual.
5. Agregar entrada en `config/cameras.json`.
6. Asignar `udp_port` único.
7. Asignar `mediamtx_path` único.
8. Activar `enabled: true`.
9. Probar `connect`, `state`, `record`, batería y streaming por separado.
10. Solo después incluirla en operaciones grupales.

Ejemplo:

```json
"cam4": {
  "enabled": true,
  "model": "HERO10 Black",
  "serial": "123456",
  "role": "record",
  "stream": {
    "udp_port": 8557,
    "mediamtx_path": "gopro_cam4"
  }
}
```

---

# 13. Reglas para agentes futuros

- No cambiar `main` hasta que el usuario valide la rama actual.
- No fusionar ramas automáticamente.
- No eliminar la base histórica sin validación.
- No usar descubrimiento sin serial para cámaras múltiples.
- La NX es Edge Gateway; no es el servidor final.
- MediaMTX final pertenece a la AGX.
- Las grabaciones primarias permanecen en la microSD de cada GoPro.
- Los videos descargados deben terminar en almacenamiento de la AGX.
- La Raspberry está físicamente detrás de la NX.
- La fusión de sensores y video pertenece a la AGX.
- La ICM-20948 externa debe tratarse principalmente como sensor de vibración.
- Mantener cada cámara aislada mediante controlador, lock, puerto y path propios.
- Probar una cámara antes de ejecutar operaciones grupales.
