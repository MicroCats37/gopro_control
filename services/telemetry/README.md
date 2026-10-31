# Telemetría GPMF (AGX)

Extracción del GPMF de los MP4 de GoPro y construcción de un timeline de
telemetría **por frame de video**.

El GPMF viaja dentro del propio MP4 (track `gpmd`), así que todo el
procesado es local de la AGX: la NX no interviene y no se generan sidecars
allí.

## Módulos

| módulo | responsabilidad |
| --- | --- |
| `gpmf.py` | parser KLV/GPMF en Python puro (stdlib) |
| `extract.py` | lectura del contenedor con ffmpeg/ffprobe (sin modificar el MP4) |
| `alignment.py` | alineación temporal video ↔ GPMF ↔ UTC (anchor GNSS) |
| `timeline.py` | timeline de frames y asociación GPS / ACCL / GYRO |
| `pipeline.py` | procesado completo que escribe los sidecars |
| `api.py` | consulta reutilizable `get_frame_telemetry(frame_index)` |
| `schema.py` | enums de fuentes de posición y aceleración |

## Uso

```bash
# Procesa un MP4 y escribe los sidecars junto al vídeo
python scripts/process_gopro_telemetry.py /home/jetson/gopro_media/cam2/GX010678.MP4

# Solo informa, sin escribir nada
python scripts/process_gopro_telemetry.py <video> --dry-run --json

# Contrasta la alineación contra el anchor GNSS (GPSU)
python scripts/validate_gopro_time_alignment.py /home/jetson/gopro_media/cam2/GX010678.MP4

# Otros formatos de salida
python scripts/process_gopro_telemetry.py <video> --output-dir /tmp/out
python scripts/process_gopro_telemetry.py <video> --gps-direct-threshold-ms 100
```

Desde Python:

```python
from services.telemetry import get_frame_telemetry, process_video

outcome = process_video("/home/jetson/gopro_media/cam2/GX010678.MP4")
frame = get_frame_telemetry(42, outcome.video_path)
print(frame["position"], frame["accel"], frame["gyro"])
print(frame["utc_ns"], frame["utc_iso"], frame["time_alignment"])
```

## Salidas

El MP4 **no se modifica**. Se generan dos ficheros JSONL nuevos:

| fichero | contenido |
| --- | --- |
| `<video>.frames.jsonl` | un JSON por frame de video |
| `<video>.telemetry.jsonl` | un JSON por sample original de sensor |

Cada línea de `<video>.frames.jsonl`:

```json
{
  "frame_index": 9,
  "pts": 9009,
  "pts_time_s": 0.075075,
  "dts_time_s": 0.075075,
  "duration_s": 0.008342,
  "utc_ns": 1793429741766833080,
  "utc_iso": "2026-10-31T06:55:41.766833Z",
  "utc_timestamp": "2026-10-31T06:55:41.766833Z",
  "position": {"lat": -12.0794547, "lon": -77.07237754, "alt_m": 95.722,
               "source": "gopro_gps", "method": "interpolated", "quality": null},
  "position_context": {"previous_timestamp": 0.018317, "next_timestamp": 0.1178768,
                        "delta_previous_ms": 56.758, "delta_next_ms": 42.802},
  "accel": {"x": 9.808, "y": 0.110, "z": -0.062, "source": "gopro_gpmf",
            "timestamp_s": 0.075075, "method": "interpolated",
            "sample_timestamps_s": [0.070749, 0.075722]},
  "gyro": {"x": -0.002, "y": -0.001, "z": -0.004, "source": "gopro_gpmf",
           "timestamp_s": 0.075075, "method": "interpolated",
           "sample_timestamps_s": [0.070749, 0.075722]},
  "time_alignment": {"method": "gpsu_gnss_anchor+gpmf_stmp_median",
                     "confidence": "medium",
                     "gpmf_to_video_offset_ms": -36.01,
                     "utc_offset_applied_s": 18000.0,
                     "video_start_utc_ns": 1793429741691758080,
                     "time_origin_method": "gpsu_gnss_anchor",
                     "time_origin_confidence": "medium",
                     "inferred_camera_timezone": "UTC-05:00",
                     "clock_residual_s": 0.691758,
                     "gpmf_to_video_offset_by_stream_ns": {"GPS5": -36010000,
                                                           "ACCL": -20163000,
                                                           "GYRO": -20163000}}
}
```

El bloque `time_alignment` es **autocontenido**: cada frame lleva el modelo
que lo produjo, de modo que la capa de fusión no necesita releer el MP4.

Los timestamps de `position_context` y de `sample_timestamps_s` están
**en el reloj de video**, no en el reloj GPMF: son los instantes en los que
el sample cae dentro del frame, ya convertidos con el offset de su stream.

`method` de posición: `direct` (fix GPS dentro del umbral),
`interpolated` (interpolación lineal entre dos fixes) o `unavailable`
(sin GPS utilizable). `inertial_estimate` queda **reservado**: la
integración inercial todavía no se calcula.

Cada línea de `<video>.telemetry.jsonl`:

```json
{
  "timestamp_s": 0.054327,
  "sensor_time_s": 0.054327,
  "video_time_s": 0.018317,
  "utc_ns": 1793429741710075080,
  "utc_iso": "2026-10-31T06:55:41.710075Z",
  "source": "gopro_gps",
  "kind": "gps",
  "data_key": "GPS5",
  "gps": {"lat": -12.0794547, "lon": -77.0723775, "alt_m": 95.727,
          "speed2d": 0.085, "speed3d": 0.1},
  "accel": null,
  "gyro": null,
  "quality": {"fix": 3, "precision": 115.0, "precision_unit": null,
              "units": ["deg", "deg", "m", "m/s", "m/s"]},
  "camera_utc": "261031065540.700",
  "chunk_index": 0,
  "sample_index": 0
}
```

- `sensor_time_s` (igual que `timestamp_s`): instante en el **reloj GPMF**.
- `video_time_s`: ese mismo instante en el **reloj del contenedor**.
- `utc_ns` / `utc_iso`: instante **UTC** según el modelo de alineación.

Las frecuencias originales **no se alteran**: GPS ~10 Hz, ACCL/GYRO ~201 Hz,
y los timestamps de cada sensor son estrictamente crecientes.

## Método de alineación

### Los cuatro relojes

| reloj | fuente | referencia |
| --- | --- | --- |
| video | `PTS` del contenedor (`time_base` 1/120000) | primer frame = 0 |
| GPMF | `STMP` (µs absolutos) + `TSMP` (contador) | inicio de la grabación |
| GNSS | `GPSU` (`YYMMDDHHMMSS.mmm`) | UTC absoluto |
| cámara | `creation_time` del contenedor | **hora local mal etiquetada como `Z`** |

El `creation_time` de GoPro es la hora **local** de la cámara con un sufijo
`Z` que no significa UTC. En el fichero de referencia (Lima, UTC-5) vale
`2026-10-31T01:55:41Z` mientras que el GNSS dice `06:55:41Z`.

### Frames

Los timestamps vienen del **PTS real del contenedor**
(`ffprobe -show_packets`), nunca de `frame_index / fps`. Se conservan
todos los frames: los que no tienen GPS **no se descartan**, se marcan
con `method="unavailable"` y posición nula.

### UTC: el anchor es el GNSS, no el `creation_time`

`utc_ns` se calcula con el modelo de `services/telemetry/alignment.py`:

```text
video_start_utc = mediana_bloques( GPSU_b - (STMP_b/1e6 + offset_b) )
utc_ns(frame)   = video_start_utc + pts_time_exacto
```

- `GPSU_b` es la hora UTC del fix GNSS del bloque `b` (la única hora
  **absoluta y fiable** del fichero).
- `offset_b` es el desplazamiento del reloj GPMF al reloj del contenedor,
  derivado como se explica más abajo.
- El `PTS` se convierte con su `time_base` exacto (no con el `pts_time`
  impreso por `ffprobe`, que está redondeado a 6 decimales).

El `creation_time` **no se usa como UTC**: solo se compara con el anchor
GNSS para detectar la zona horaria de la cámara. La comparación se separa
en dos partes:

| parte | valor (fichero de referencia) | significado |
| --- | --- | --- |
| `utc_offset_applied_s` | `18000` (5 h) | zona horaria: `UTC-05:00` |
| `clock_residual_s` | `0.692` | error del reloj de la cámara (sin NTP) |

El desfase crudo es `+18000.692 s`: cae sobre una hora entera, así que se
interpreta como hora local mal etiquetada. Si el desfase fuese `~0` se
interpretaría como `creation_time` real en UTC; si no cayese sobre una
hora entera **no se inventa** zona horaria: se aplica el desfase tal cual
y la confianza baja.

Casos degradados:

| situación | `time_origin_method` | `time_origin_confidence` |
| --- | --- | --- |
| `GPSU` presente y coherente | `gpsu_gnss_anchor` | `high` / `medium` / `low` |
| `GPSU` ausente o malformado | `creation_time_fallback` | `low` |
| sin `GPSU` ni `creation_time` | `unavailable` | `low` |

La confianza del anchor GNSS sale del **p90 de los residuales** por bloque
(≤ 25 ms → `high`, ≤ 150 ms → `medium`, resto `low`).

### Offset GPMF ↔ video PTS

Cada bloque `DEVC` viaja en un paquete del track `gpmd` con su propio `PTS`
en el contenedor. Emparejando ese `PTS` con el `STMP` del stream:

```text
offset_bloque = PTS_contenedor - STMP/1e6
offset        = mediana(offsets de todos los bloques)
```

La mediana (y no un bloque suelto) porque la fase del primer sample dentro
del bloque deriva: el GPS viene cuantizado a *epochs* GNSS y la IMU a su
propio reloj de cámara. El rango entre bloques es el *skew* y la tendencia
lineal la deriva en ppm:

| stream | offset (mediana) | skew | deriva |
| --- | --- | --- | --- |
| `GPS5` | −36.010 ms | 29.322 ms | +2092 ppm |
| `ACCL` | −20.163 ms | 4.584 ms | −65 ppm |
| `GYRO` | −20.163 ms | 4.584 ms | −65 ppm |
| `CORI`/`GRAV`/`IORI` | −20.144 ms | 0.002 ms | +0.1 ppm |

La deriva del GPS no es un error de la cámara: el stream GNSS está
cuantizado a *epochs* de 1 s del receptor, que no van exactamente a la vez
que los bloques del contenedor. Los streams de orientación van clavados al
reloj de la cámara (−65 ppm es el error real del cristal).

Cada stream tiene **su** offset (el modelo los expone en
`gpmf_to_video_offset_by_stream_ns`) y la muestra se convierte con el suyo.
El offset por defecto del modelo (`gpmf_to_video_offset_ns`) es el del
stream GNSS, que es el que ancla el UTC.

### Samples GPMF

El track `gpmd` son bloques `DEVC` de ~1 s, cada uno
con su PTS en el contenedor. Dentro de cada bloque:

- `STMP` es el timestamp **absoluto** (µs) del primer sample del stream.
- `TSMP` es el contador **acumulado** de samples del stream.
- El periodo de muestreo del bloque se deduce del `STMP` del bloque
  siguiente, lo que reproduce el jitter real del sensor.

```text:
t_k = STMP/1e6 + k * (STMP_siguiente - STMP) / n_samples
```

El reloj del GPMF y el PTS del contenedor son relojes de cámara distintos:
la fase de la rejilla de samples dentro del bloque deriva, y la desviación
medida se publica en `gpmf_video_skew_ms`.

**No se resamplea ni se descarta ningún sample original**: además de
emitirse en crudo, cada uno lleva su instante de video y su UTC.


### GPS ↔ frame

Un fix GPS es **directo** para el frame si está a menos de
`gps_direct_threshold_s` (20 ms por defecto). Entre dos fixes válidos se
interpola lat/lon/alt linealmente (con 100 ms de ventana el arco terrestre
es despreciable) y se exponen los timestamps vecinos y sus deltas.

> Por qué 20 ms y no 100 ms: el GPS de la GoPro va a 10 Hz (periodo medido
> 99,95 ms). Con un umbral ≥ la mitad del periodo **todos** los frames caen
> dentro del alcance de algún fix y `interpolated` no se usaría nunca. Con
> 20 ms (1/5 del periodo) la clasificación distingue fixes observados de
> posiciones estimadas. Es configurable con `--gps-direct-threshold-ms`.

### Aceleración y giroscopio

`ACCL` y `GYRO` (201 Hz medidos) se interpolan linealmente para cada frame y
se registran los timestamps de los samples usados. **No se resamplea ni se
descarta ningún sample original**: además se emiten todos en crudo en
`<video>.telemetry.jsonl`.

## API de la AGX

```text
POST /api/v1/media/{camera_id}/{filename}/telemetry/process
GET  /api/v1/media/{camera_id}/{filename}/telemetry/status
GET  /api/v1/media/{camera_id}/{filename}/frames/{frame_index}/telemetry
GET  /api/v1/media/{camera_id}/{filename}/time-alignment
```

El `process` trabaja sobre `<AGX_MEDIA_ROOT>/<camera_id>/` y
escribe los sidecars junto al vídeo. El `status` informa de si existen los
sidecars, de cuántos frames tienen, del modelo de alineación y de los
metadatos de video. El `time-alignment` devuelve el modelo completo
(UTC del frame 0, zona horaria, offsets, residuales GNSS y deriva).

Metadatos de video expuestos (leídos con `ffprobe`, **no** dependen de los
metadatos de GoPro): `duration`, `width`, `height`, `codec`,
`avg_frame_rate`, `r_frame_rate`, `time_base`, `nb_frames`.

## Auditoría del MP4 de referencia (GX010678.MP4)

Todo lo que sigue está medido sobre el fichero real
(`/home/jetson/gopro_media/cam2/GX010678.MP4`, md5
`354e6c4a3b64ef32d2cd34017dd8b365`), no supuesto.

| reloj | medida |
| --- | --- |
| `creation_time` | `2026-10-31T01:55:41.000000Z` (**hora local** con sufijo `Z`) |
| `format.start_time` | `0.000000` |
| stream video `start_time` / `start_pts` | `0.000000` / `0` |
| `time_base` video | `1/120000` |
| PTS primer / último frame | `0` / `1762761` (1762 frames, DTS == PTS) |
| duración | `14.698667` s |
| codec / resolución | `hevc` 3840×2160, `120000/1001` fps |
| track `gpmd` | índice 3, `time_base` `1/1000`, 15 paquetes de 8996 B |
| PTS de los paquetes `gpmd` | `0, 1001, 2002 … 14014` (1.001 s entre bloques) |
| `GPSU` primero / último | `261031065540.700` / `261031065555.700` |
| `STMP` del stream GPS5 | `54327 … 14039005` µs (absolutos) |
| `TSMP` del stream GPS5 | `10, 20, 30 … 147` (contador de samples) |

Distribución de muestras: 147 GPS (~10.01 Hz), 2957 ACCL y 2957 GYRO
(~201.07 Hz).

Derivaciones y resultado:

| magnitud | valor |
| --- | --- |
| UTC del frame 0 (anchor GNSS) | `2026-10-31T06:55:41.691758Z` |
| desfase crudo frente a `creation_time` | `+18000.692` s |
| zona horaria inferida | `UTC-05:00` (`utc_offset_applied_s = 18000`) |
| error del reloj de la cámara | `clock_residual_s = +0.692` |
| offset GPMF→video (`GPS5`) | `−36.010` ms |
| offset GPMF→video (`ACCL`/`GYRO`) | `−20.163` ms |
| residual GNSS p90 | `104.7` ms → confianza `medium` |

Estructura del residual GNSS (el error NO es un drift continuo):

| bloques | residual | lectura |
| --- | --- | --- |
| 0 | `−1010` ms | `GPSU` obsoleto: la cámara aún no había atualizado el fix al empezar |
| 1–5 | `−97 … −106` ms | el reloj GNSS iba 100 ms por detrás |
| 6–14 | `−0.8 … +6.0` ms | el reloj GNSS corrigió +100 ms en el bloque 6 |

Es decir: **offset puro con un salto de 100 ms en la solución GNSS**
(≈ t = 6 s) más un `GPSU` viejo en el primer bloque. Dentro de cada
segmento el residual es de ±6 ms: no hay deriva lineal.

---


**La Raspberry todavía no se integra**: aquí solo queda el contrato que
deberá cumplir cuando se implemente.

Cada sample que llegue de la Raspberry **debe** traer:

| campo | obligatoriedad | significado |
| --- | --- | --- |
| `utc_ns` | obligatorio | instante absoluto en UTC (ns desde epoch) |
| `monotonic_ns` | obligatorio | reloj monotónico del emisor (ns), sin saltos |
| `source_timestamp` | obligatorio | marca temporal original del sensor |

Reglas:

1. La AGX fusiona **por UTC**, nunca por índice de sample: el vídeo, el
   GPMF y la Raspberry son fuentes con tasas y desfases distintos.
2. `monotonic_ns` se usa para detectar Lost Events del reloj del emisor
   (el UTC puede saltar por NTP); `source_timestamp` para saber de dónde
   viene cada muestra y cuánto ha Delayed.
3. El instante de captura del vídeo es `utc_ns` del frame (ya alineado con
   el anchor GNSS de la GoPro). Una muestra de la Raspberry se asocia al
   frame cuyo `utc_ns` cae en su ventana de tolerancia, **nunca** por
   posición en la lista.
4. La Raspberry no aporta reloj absoluto propio: su `utc_ns` debe venir
   sincronizado (NTP/PPS sobre el mismo UTC de la AGX). Si no puede
   sincronizarse, se marca como no sincronizado y la fusión lo ignora en
   lugar de alinearlo por índice.

## Sensores externos (reservado)

Todavía **no** se leen sensores externos. El esquema deja reservados:

| posición | fuente |
| --- | --- |
| `PositionSource` | `zed_f9r`, `neo_m8p_backup`, `gopro_gps`, `inertial_estimate` |
| `AccelSource` | `zed_f9r`, `gopro_gpmf`, `icm20948` |

Prioridad futura de la posición:

1. `zed_f9r` — GNSS de mayor tasa y calidad (Raspberry).
2. `neo_m8p_backup` — GNSS de respaldo.
3. `gopro_gps` — GPS embebido (10 Hz), útil como respaldo inmediato.
4. IMU a corto plazo, solo como puente.

La doble integración de la IMU **deriva** (el error crece con el cubo del
tiempo y no se corrige): la posición inercial solo se usa como valor
intermedio y **siempre** se corrige contra GNSS cuando hay fix.

## Notas del parser GPMF

Reglas verificadas contra el MP4 real (HERO10 Black, firmware H21.01.01.62.00):

- Los valores numéricos son **big endian**.
- Cada KLV está alineado a 4 bytes: si `Structure Size * Repeat Count` no es
  múltiplo de 4, el payload se rellena con NULs.
- En un contenedor anidado, `Structure Size` vale 1 y `Repeat Count` es el
  número de **bytes** del payload anidado.
- `SCAL` es un factor **divisor**: `ACCL` 4096 / 417 = 9,82 m/s² (gravedad).
- Estructuras usadas: `GPS5` (5 × int32), `ACCL`/`GYRO`/`GRAV` (3 × int16),
  `CORI`/`IORI` (4 × int16).
- El fichero de referencia **no** trae `GPS9` (solo `GPS5`); el parser lo
  soporta de forma genérica (campos int32) sin inventar semántica.
