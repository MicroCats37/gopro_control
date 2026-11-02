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
    "source_utc_ns": 1793452254999790326,
    "monotonic_ns": 60342658786333,
    "source_timestamp": 565873000,
    "timestamp_source": "zed_gnss",
    "clock_sync": {
      "status": "synced",
      "synchronized": true,
      "reference": "10.43.0.1",
      "stratum": 5,
      "evidence": "chronyc_tracking_normal"
    }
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
* `timestamp.source_utc_ns`: instante de origen; **nunca** se sustituye por la
  hora de recepción en la NX o la AGX.
* `timestamp.timestamp_source`: `zed_gnss`, `neo_gnss`,
  `agx_synced_system`, `system_holdover` o el legado `system`.
* Los bloques ausentes se normalizan a `{}` / `{"available": false}`; nunca
  desaparecen del contrato.
* Los mensajes de `/ws/telemetry` añaden `delivery_mode`: `replay` para el
  buffer reenviado al conectar y `live` para el flujo nuevo.

## Timestamps

La AGX fusiona **por UTC**, nunca por índice de muestra. La jerarquía es:

1. UTC válido del ZED-F9R -> `zed_gnss`.
2. UTC válido del NEO-M8P -> `neo_gnss`.
3. Sin UTC GNSS, reloj sincronizado por chrony contra la NX/AGX ->
   `agx_synced_system`, con la evidencia en `timestamp.clock_sync`.
4. Sin referencia, pero con evidencia de chrony de que no está sincronizado ->
   `system_holdover`.
5. Si no se puede leer ninguna evidencia fiable -> se conserva el valor legado
   `system` para no romper consumidores antiguos.

`monotonic_ns` detecta saltos del reloj de pared y `source_timestamp` conserva
la marca original del receptor. Como el ZED-F9R publica NAV-PVT a ~1 Hz y el
lazo muestrea a 10 Hz, cada muestra parte del ancla UTC del GNSS
(`utc_anchor_ns`) y avanza con el tiempo monotónico transcurrido
(`monotonic_elapsed_ns`). Así `source_utc_ns` sigue siendo GNSS y cada muestra
tiene un instante distinto para la deduplicación/fusión de la AGX; nunca se
usa la hora de recepción de la NX o la AGX.

## Identificación GNSS (MON-VER)

El rol del puerto **no** se deduce del nombre del dispositivo. Ambos lectores
piden `UBX-MON-VER` y publican en `/gnss/status`:

* `detected`: el receptor respondió a MON-VER.
* `model`: el valor real de la extensión `MOD=` (por ejemplo `ZED-F9R`).
* `mon_ver`: firmware, hardware, protocolo y extensiones.

Así, si un puerto etiquetado como respaldo contiene un ZED-F9R, el estado lo
dice con claridad en lugar de inventar un NEO-M8P.

## Almacén y store-and-forward

* SQLite en modo **WAL** (las escrituras del lazo de muestreo no bloquean las
  lecturas de `/telemetry/latest`).
* Tabla `sensor_samples(id, utc_ns, monotonic_ns, source, payload_json,
  delivered, created_at)` con índices sobre `utc_ns` y `delivered`.
* Cada muestra se guarda **siempre**. `delivered = 0` mientras nadie la ha
  recibido; cuando un cliente WebSocket se conecta, el servidor le reenvía las
  pendientes en lotes de `REPLAY_LIMIT` (`delivery_mode=replay`) hasta drenar
  el backlog completo y después sigue con el flujo vivo (`delivery_mode=live`).
  Una sola conexión vacía un backlog mayor que un lote sin reconexiones
  manuales.
* **No se borra nada al entregar**: el borrado solo ocurre por retención.
* `GET /telemetry/history` consulta por rango UTC y fuente con `LIMIT` en SQL
  (no carga la tabla entera) y devuelve `{count, items}` en orden `utc_ns`.
* `GET /storage/pending` es solo lectura: no cambia `delivered`.

## Retención y seguridad de disco

La retención se ejecuta en un **worker periódico** (`RPI_RETENTION_CHECK_INTERVAL_SECONDS`,
60 s por defecto), fuera del lazo de adquisición. Cada `DELETE` va en lotes de
`RPI_RETENTION_BATCH_SIZE` filas y hace `commit` por lote, de modo que los
`INSERT` del lazo de muestreo se intercalan entre lotes.

Reglas:

* **Nunca** se borra una muestra con `delivered = 0`. Las pendientes son
  intocables aunque superen la ventana de retención: si no caben, el estado
  pasa a `critical` y se reporta, pero no se pierden.
* Por edad: `delivered = 1 AND utc_ns < now - RPI_TELEMETRY_RETENTION_SECONDS`.
* Por tamaño: si el tamaño efectivo (páginas vivas + WAL) supera
  `RPI_TELEMETRY_MAX_DB_MB`, se borran las entregadas más antiguas hasta dejar
  un margen del 90 %. Un `DELETE` **no** reduce el `.db` de inmediato: las
  páginas quedan en `freelist` y se reutilizan. Por eso el estado distingue
  `db_size_bytes`, `wal_size_bytes`, `sqlite_logical_bytes`,
  `sqlite_freelist_count` y `sqlite_effective_bytes`.
* Por disco: con `statvfs`, por debajo de `RPI_MIN_FREE_DISK_PERCENT` el estado
  es `degraded` y se acelera el borrado de entregadas; por debajo de
  `RPI_CRITICAL_FREE_DISK_PERCENT` es `critical`.
* WAL: se mantiene activo. Tras una limpieza significativa se hace
  `wal_checkpoint(PASSIVE)` y `TRUNCATE` cuando es seguro; un WAL anormalmente
  grande también se trunca. No se hace `VACUUM` en cada ciclo.

`GET /storage/status` expone `storage_state`, `disk_full_risk`,
`db_size_bytes`, `wal_size_bytes`, `sqlite_page_count`,
`sqlite_freelist_count`, `disk_free_percent`, los umbrales, los contadores
`total/delivered/pending_records` y el estado del worker
(`cleanup_active`, `cleanup_last_run`, `cleanup_last_deleted_rows`,
`cleanup_total_deleted_rows`). `GET /health` repite los campos de seguridad y
solo pasa a `ok=false` con `storage_state=critical`; una limpieza normal no lo
vuelve unhealthy.

## Uarts y alias del device tree

La Raspberry tiene dos UART y **el UART es exclusivo**: dos procesos no
pueden abrir el mismo puerto a la vez.

| Receptor | UART | Nodo estable | Notas |
| --- | --- | --- | --- |
| ZED-F9R | PL011 (GPIO 14/15) | `/dev/ttyAMA0` | Configuración actual de la Pi, validada con `MON-VER` |
| NEO-M8P | mini UART (GPIO 32/33) | `/dev/ttyS0` | Respaldo opcional; si no hay tráfico válido queda `unavailable` |

El overlay `uart1` **invierte** los alias `serial0` y `serial1` para no
romper instalaciones antiguas: con él, `/dev/serial0` pasa a ser el PL011 y
`/dev/serial1` el mini UART. Por eso el servicio usa los **nodos de
dispositivo** (`/dev/ttyAMA0`, `/dev/ttyS0`) y no los alias: el nodo es el
mismo en cualquier modelo y con cualquier overlay. El puerto del ZED se
configura con `ZED_F9R_PORT`; la unidad systemd del repositorio usa
`/dev/ttyAMA0`.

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

Las estadísticas declaran `accel_z_unit: "g"` y `raw_available: true` porque
el payload conserva `accel_raw`. `/imu/status` añade la salud de adquisición:
`reads`, `successful_reads`, `read_errors`, `error_rate`, `recovery_count` y
`actual_sample_rate`. Un `EIO` puntual se contabiliza y, tras cinco errores
consecutivos, el lector reabre y reconfigura el bus una vez (sin bucles
agresivos). El servicio nunca se detiene por un error I2C.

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
| `ZED_F9R_PORT` | `/dev/ttyAMA0` | UART del ZED-F9R (PL011 en esta Pi) |
| `ZED_F9R_BAUD` | `38400` | baud del ZED-F9R |
| `NEO_M8P_PORT` | (auto) | UART del GNSS de respaldo; si se deja vacío se descubre |
| `NEO_M8P_BAUD` | `9600` | baud del GNSS de respaldo |
| `ICM20948_BUS` | (auto) | bus I2C; si se deja vacío se descubre |
| `ICM20948_ADDRESS` | (auto) | dirección I2C; si se deja vacío se descubre |
| `ICM20948_READ_RATE_HZ` | `100` | frecuencia de lectura del IMU |
| `ICM20948_WINDOW_S` | `2.0` | ventana de estadísticas de vibración |
| `SQLITE_PATH` | `<base>/data/telemetry.db` | fichero SQLite |
| `SAMPLE_RATE_HZ` | `10` | cadencia de publicación |
| `RPI_TELEMETRY_RETENTION_SECONDS` | `43200` | retención por edad (`0` = sin borrado); tiene prioridad sobre `RETENTION_SECONDS` |
| `RETENTION_SECONDS` | `43200` | nombre legado de la retención |
| `RPI_TELEMETRY_MAX_DB_MB` | `2048` | límite de tamaño efectivo de SQLite (`0` = sin límite) |
| `RPI_MIN_FREE_DISK_PERCENT` | `20` | mínimo de espacio libre; por debajo, `degraded` y limpieza acelerada |
| `RPI_CRITICAL_FREE_DISK_PERCENT` | `10` | umbral crítico de espacio libre |
| `RPI_RETENTION_CHECK_INTERVAL_SECONDS` | `60` | cadencia del worker de retención |
| `RPI_RETENTION_BATCH_SIZE` | `2000` | filas por lote de borrado |
| `REPLAY_LIMIT` | `500` | tamaño de cada lote de replay |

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
