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
| `GET /telemetry/history` | historial local: `from_ns`, `to_ns`, `limit` (500, máx. 5000), `source` |
| `GET /storage/status` | WAL, ruta, totales, pendientes, entregados y tamaño |
| `GET /storage/pending` | pendientes de entrega (`limit`), solo lectura |
| `WS /ws/telemetry` | flujo de telemetría (replay de pendientes y luego vivo) |

## Contrato de telemetría

```json
{
  "sample_id": "rpi-1793452254999790326-1",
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

* `sample_id`: determinista `rpi-<utc_ns>-<sequence>`; no usa UUID aleatorio.
* `position.source`: `zed_f9r` -> `neo_m8p_backup` -> `unavailable`.
* `position.method`: `direct` o `unavailable`. **Nunca** `inertial_estimate`.
* `timestamp.timestamp_source`: `gnss` (UTC del ZED-F9R) o `system`.
* Los bloques ausentes se normalizan a `{}` / `{"available": false}`; nunca
  desaparecen del contrato.
* Los mensajes de `/ws/telemetry` añaden `delivery_mode`: `replay` para el
  buffer reenviado al conectar y `live` para el flujo nuevo.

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
  pendientes (`delivery_mode=replay`) y después sigue con el flujo vivo
  (`delivery_mode=live`).
* **No se borra nada al entregar**: el borrado solo ocurre por retención
  (`RETENTION_SECONDS`, `0` desactiva el borrado).
* `GET /telemetry/history` consulta por rango UTC y fuente con `LIMIT` en SQL
  (no carga la tabla entera) y devuelve `{count, items}` en orden `utc_ns`.
* `GET /storage/pending` es solo lectura: no cambia `delivered`.

## Uarts y alias del device tree

La Raspberry tiene dos UART y **el UART es exclusivo**: dos procesos no
pueden abrir el mismo puerto a la vez.

| Receptor | UART | Nodo estable | Alias con `dtoverlay=uart1` |
| --- | --- | --- | --- |
| ZED-F9R | mini UART (GPIO 14/15) | `/dev/ttyS0` | `/dev/serial1` |
| NEO-M8P | PL011 (GPIO 10/11) | `/dev/ttyAMA0` | `/dev/serial0` |

El overlay `uart1` **invierte** los alias `serial0` y `serial1` para no
romper instalaciones antiguas: con él, `/dev/serial0` pasa a ser el PL011 y
`/dev/serial1` el mini UART. Por eso el servicio usa los **nodos de
dispositivo** (`/dev/ttyS0`, `/dev/ttyAMA0`) y no los alias: el nodo es el
mismo en cualquier modelo y con cualquier overlay.

El GNSS de respaldo además **excluye por dispositivo real** (no por cadena)
el puerto que ya usa el ZED-F9R, así que un alias del mismo UART nunca se
abre dos veces.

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
tal cual. Sobre la misma serie se calcula un resumen estadístico de la ventana
reciente del eje Z:

* `accel_z_mean`, `accel_z_rms`, `accel_z_peak`, `accel_z_peak_to_peak`.

**No** se hace ningún análisis espectral (ni FFT, ni PSD): el análisis de
frecuencia es trabajo de la AGX.

El mapa de registros del ICM-20948 **no** es el del MPU-6050:

| Registro | Dirección | Qué se configura |
| --- | --- | --- |
| `WHO_AM_I` | `0x00` | `0xEA` identifica al ICM-20948 (`0x12`, el ICM-20689, también se acepta) |
| `ACCEL_CONFIG` | `0x19` | rango (±2 g) en los bits [2:0] y **tasa de salida** en los bits [7:5] |
| `GYRO_CONFIG` | `0x1A` | rango (±250 °/s) en los bits [2:0] y **tasa de salida** en los bits [7:5] |
| `PWR_MGMT_1` | `0x6B` | despertar el sensor |
| `PWR_MGMT_2` | `0x6C` | habilitar acelerómetro y giroscopio |
| `ACCEL_XOUT_H` | `0x3B` | bloque de 14 bytes: accel (6), temperatura (2), gyro (6), big-endian |

`0x1B` y `0x1C` son `GYRO_CONFIG2` y `ACCEL_CONFIG2`, **no** el rango ni la
tasa. Y si la tasa de salida (ODR) vale 0, el sensor no emite ninguna muestra
y los registros de datos se leen a cero aunque el cableado sea correcto. El
servicio elige siempre el ODR más lento que cubre `ICM20948_READ_RATE_HZ`
(1 = 32 Hz, 2 = 64 Hz, 3 = 100 Hz, 4 = 125 Hz, 5 = 250 Hz, 6 = 500 Hz,
7 = 1 kHz) y publica el valor en `/imu/status` (`odr_code`, `odr_hz`).

## Configuración

| Variable | Por defecto | Qué hace |
| --- | --- | --- |
| `RPI_GATEWAY_HOST` | `0.0.0.0` | dirección de escucha |
| `RPI_GATEWAY_PORT` | `9000` | puerto de escucha |
| `ZED_F9R_PORT` | `/dev/ttyS0` | UART del ZED-F9R (mini UART) |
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

El GNSS de respaldo se busca entre `/dev/ttyAMA0`, `/dev/serial0`,
`/dev/ttyUSB0`, `/dev/ttyUSB1` y `/dev/ttyACM0`, excluyendo el UART del
ZED-F9R. El protocolo se deduce **validando los checksums**: una frase NMEA
solo cuenta si su checksum XOR coincide y una trama UBX solo cuenta si su
checksum de Fletcher es correcto, así que el ruido de un baud incorrecto no
se confunde con tráfico GNSS.

## Despliegue en la Raspberry

```sh
# La NX copia el paquete a /home/pi/rpi_sensor_gateway y lo arranca:
cd /home/pi/rpi_sensor_gateway
./run_gateway.sh --daemon      # log en ./logs/gateway.log
```

Como servicio systemd (unidad en `rpi-sensor-gateway.service`):

```sh
sudo cp services/rpi_sensor_gateway/rpi-sensor-gateway.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now rpi-sensor-gateway
sudo systemctl restart rpi-sensor-gateway
```

La unidad arranca el gateway como `pi` desde `/home/pi/rpi_sensor_gateway`, en
`0.0.0.0:9000`, y reinicia el servicio siempre (`Restart=always`).


## Pruebas

```sh
python3 test_rpi_sensor_gateway.py
```

Cubren la lógica determinista: selección de posición, estadísticas de
vibración, almacén SQLite (WAL, índices, store-and-forward), forma del payload
de telemetría y defaults del bridge de la NX. No necesitan hardware.
