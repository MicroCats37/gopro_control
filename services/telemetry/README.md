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
  "utc_ns": 1793411741075075000,
  "utc_timestamp": "2026-10-31T01:55:41.075075Z",
  "position": {"lat": -12.0794547, "lon": -77.0723775, "alt_m": 95.722,
               "source": "gopro_gps", "method": "interpolated", "quality": null},
  "position_context": {"previous_timestamp": 0.054327, "next_timestamp": 0.1538868,
                        "delta_previous_ms": 20.748, "delta_next_ms": 78.811},
  "accel": {"x": 9.819, "y": 0.083, "z": -0.063, "source": "gopro_gpmf",
            "timestamp_s": 0.075075, "method": "interpolated",
            "sample_timestamps_s": [0.07102, 0.075993]},
  "gyro": {"x": -0.005, "y": 0.0, "z": -0.004, "source": "gopro_gpmf",
           "timestamp_s": 0.075075, "method": "interpolated",
           "sample_timestamps_s": [0.07102, 0.075993]}
}
```

`method` de posición: `direct` (fix GPS dentro del umbral),
`interpolated` (interpolación lineal entre dos fixes) o `unavailable`
(sin GPS utilizable). `inertial_estimate` queda **reservado**: la
integración inercial todavía no se calcula.

## Método de alineación

### Frames

Los timestamps vienen del **PTS real del contenedor**
(`ffprobe -show_packets`), nunca de `frame_index / fps`. Se conservan
todos los frames: los que no tienen GPS **no se descartan**, se marcan
con `method="unavailable"` y posición nula.

### UTC

`utc_ns = creation_time del contenedor + pts_time`. Se asume que
`creation_time` es el instante UTC del frame 0 (PTS 0).

Aviso: en el fichero de referencia la cámara escribe su `creation_time` en
hora local con sufijo `Z` y el GPMF publica el reloj GNSS en `GPSU`. La
diferencia medida entre ambos es de **+5 h 00:00,66** (`gnss_clock_offset_s`
en los metadatos), así que el `creation_time` del contenedor **no** es UTC
real. Cada sample GPS conserva su `camera_utc` original (clave `GPSU`) para
que la capa de fusión pueda corregir el reloj.

### Samples GPMF

El track `gpmd` son bloques `DEVC` de ~1 s, cada uno con su PTS en el
contenedor. Dentro de cada bloque:

- `STMP` es el timestamp **absoluto** (µs) del primer sample del stream.
- `TSMP` es el contador **acumulado** de samples del stream.
- El periodo de muestreo del bloque se deduce del `STMP` del bloque
  siguiente, lo que reproduce el jitter real del sensor.

```text
t_k = STMP/1e6 + k * (STMP_siguiente - STMP) / n_samples
```

El reloj del GPMF y el PTS del contenedor son el mismo reloj de cámara; la
fase de la rejilla de samples dentro del bloque deriva, y la desviación
medida se publica en `gpmf_video_skew_ms` (36 ms en el fichero de
referencia).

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
```

El `process` trabaja sobre `<AGX_MEDIA_ROOT>/<camera_id>/` y
escribe los sidecars junto al vídeo. El `status` informa de si existen los
sidecars y de cuántos frames tienen.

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
