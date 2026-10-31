# Raspberry Sensor Gateway

Gateway de sensores de la Raspberry: lee el **ZED-F9R**, el **NEO-M8P** y el
**ICM-20948**, y publica telemetría por HTTP + WebSocket en `0.0.0.0:9000`.

La NX consume este servicio (`services/nx_gateway/sensor_bridge.py`) y la AGX
consume la NX. El flujo completo es:

```text
Raspberry /ws/telemetry  ->  NX /ws/sensors  ->  AGX /ws/sensors
```

## Endpoints

| Endpoint | Qué devuelve |
| --- | --- |
| `GET /health` | estado del servicio, de los sensores y del almacén SQLite |
| `GET /gnss/status` | estado detallado del ZED-F9R y del NEO-M8P |
| `GET /imu/status` | estado del ICM-20948 y de la IMU interna del ZED-F9R |
| `GET /telemetry/latest` | última muestra de telemetría |
| `WS /ws/telemetry` | flujo de telemetría (con reenvío de pendientes) |

## Contrato de telemetría

```json
{
  "timestamp": {
    "utc_ns": 1793452254999790326,
    "utc_iso": "2026-10-31T13:10:54.999790+00:00",
    "monotonic_ns": 60342658786333,
    "source_timestamp": 565873000,
    "timestamp_source": "gnss"
  },
  "position": {
    "lat": -12.0794743, "lon": -77.0724024, "alt_m": 90.47,
    "speed_mps": 0.008, "heading_deg": 0.0,
    "source": "zed_f9r", "method": "direct",
    "quality": { "valid": true, "fix_type": 3, "num_sv": 26, "h_acc_m": 1.47 }
  },
  "zed_f9r": { "...": "datos del ZED-F9R" },
  "neo_m8p": { "...": "datos del NEO-M8P" },
  "icm20948": { "...": "datos del ICM-20948" }
}
```

* `position.source`: `zed_f9r` -> `neo_m8p_backup` -> `unavailable`.
* `position.method`: `direct` o `unavailable`. **Nunca** `inertial_estimate`.
* `timestamp.timestamp_source`: `gnss` (UTC del ZED-F9R) o `system`.
* Los datos de los tres sensores se publican siempre; la selección de
  posición solo afecta al bloque `position`.

## Timestamps

La AGX fusiona **por UTC**, nunca por índice de muestra. Por eso el UTC del
propio GNSS manda: si el ZED-F9R entrega un fix con fecha y hora válidas, ese
es el `utc_ns` de la muestra. Si no, se usa el reloj del sistema y
`timestamp_source` pasa a ser `system`, para que la AGX sepa que esa muestra
no se puede alinear con el vídeo con la misma confianza.

## Almacén y store-and-forward

* SQLite en modo **WAL** (las escrituras del lazo de muestreo no bloquean las
  lecturas de `/telemetry/latest`).
* Tabla `sensor_samples(id, utc_ns, monotonic_ns, source, payload_json,
  delivered, created_at)` con índices sobre `utc_ns` y `delivered`.
* Cada muestra se guarda **siempre**. `delivered = 0` mientras nadie la ha
  recibido; cuando un cliente WebSocket se conecta, el servidor le reenvía las
  pendientes y las marca como entregadas.
* **No se borra nada al entregar**: el borrado solo ocurre por retención
  (`RETENTION_SECONDS`, `0` desactiva el borrado).

## UBX en el ZED-F9R

El ZED-F9R viene con **solo NMEA** por UART: no responde a los POLL de UBX
mientras el protocolo UBX esté deshabilitado. Al arrancar, el servicio
habilita por UART1 los mensajes que necesita con `UBX-CFG-MSG`
(clase `0x06`, id `0x01`):

| Mensaje | Clase | ID | Para qué |
| --- | --- | --- | --- |
| NAV-PVT | `0x01` | `0x07` | posición, velocidad, rumbo, precisión y UTC |
| ESF-STATUS | `0x10` | `0x10` | estado de fusión (DR) e inicialización del IMU |
| ESF-ALG | `0x10` | `0x14` | yaw/pitch/roll del algoritmo |
| ESF-INS | `0x10` | `0x15` | aceleración y velocidad angular internas |
| ESF-RAW | `0x10` | `0x03` | datos crudos por sensor (opcional) |

`UBX-CFG-MSG` escribe en la **capa RAM**: el cambio aplica al receptor en
marcha y un reinicio del receptor lo revierte. La configuración persistente en
flash no se toca.

Si el UBX no está disponible, el lector cae al NMEA (GGA/RMC), que es lo que
publicaba el receptor tal como venía de fábrica.

## ICM-20948 y vibración

El ICM se lee **en crudo** (enteros del sensor, sin filtrar) y se publica
tal cual. Sobre la misma serie se calcula un resumen de la ventana reciente
del eje Z:

* `accel_z_mean`, `accel_z_rms`, `accel_z_peak`, `accel_z_peak_to_peak`.

**No** se hace ningún análisis espectral (ni FFT, ni PSD): el análisis de
frecuencia es trabajo de la AGX.

## Configuración

| Variable | Por defecto | Qué hace |
| --- | --- | --- |
| `RPI_GATEWAY_HOST` | `0.0.0.0` | dirección de escucha |
| `RPI_GATEWAY_PORT` | `9000` | puerto de escucha |
| `ZED_F9R_PORT` | `/dev/serial0` | UART del ZED-F9R |
| `ZED_F9R_BAUD` | `38400` | baud del ZED-F9R |
| `NEO_M8P_PORT` | (auto) | UART del GNSS de respaldo; si se deja vacío se descubre |
| `NEO_M8P_BAUD` | `9600` | baud del GNSS de respaldo |
| `ICM20948_BUS` | (auto) | bus I2C; si se deja vacío se descubre |
| `ICM20948_ADDRESS` | (auto) | dirección I2C; si se deja vacío se descubre |
| `ICM20948_READ_RATE_HZ` | `100` | frecuencia de lectura del IMU |
| `ICM20948_WINDOW_S` | `2.0` | ventana de estadísticas de vibración |
| `SQLITE_PATH` | `<base>/data/telemetry.db` | fichero SQLite |
| `SAMPLE_RATE_HZ` | `10` | cadencia de publicación |
| `RETENTION_SECONDS` | `3600` | retención de la tabla (`0` = sin borrado) |
| `REPLAY_LIMIT` | `500` | máximo de muestras reenviadas al conectar |

## Despliegue en la Raspberry

```sh
# La NX copia el paquete a /home/pi/rpi_sensor_gateway y lo arranca:
cd /home/pi/rpi_sensor_gateway
./run_gateway.sh --daemon      # log en ./logs/gateway.log
```

## Pruebas

```sh
python3 test_rpi_sensor_gateway.py
```

Cubren la lógica determinista: selección de posición, estadísticas de
vibración, almacén SQLite (WAL, índices, store-and-forward), forma del payload
de telemetría y defaults del bridge de la NX. No necesitan hardware.
