# Worker del pantógrafo (GStreamer + PyTorch CUDA + Kornia)

Servicio de la AGX que procesa la imagen de una cámara y publica el
resultado como feed MJPEG. **No usa Docker y no usa OpenCV.**

## Flujo

```text
RTSP (MediaMTX en la AGX)
  -> GStreamer: rtspsrc ! h264parse ! nvv4l2decoder ! nvvidconv ! videoconvert
  -> appsink (RGB, uint8)
  -> tensor PyTorch CHW en CUDA
  -> recorte al ROI de la calibracion
  -> detector de geometria con Kornia (gris, gaussiana, Sobel, orientaciones)
  -> detector de contacto (banda brillante) dentro del ROI
  -> proyeccion del contacto sobre el eje de trabajo -> centralidad
  -> overlay sobre la imagen (ROI, eje, contacto, banda de estado)
  -> JPEG
  -> almacen en memoria (ultima imagen)
  -> multipart MJPEG
  -> AGX Core (proxy) -> <img> del navegador
```

El navegador nunca ve RTSP ni gestiona procesos: pide el arranque y la
parada del worker por HTTP y consume el `multipart/x-mixed-replace`.

## Módulos

| Módulo | Responsabilidad |
|---|---|
| `config.py` | Catálogo de cámaras permitidas (allowlist). Toda URL RTSP sale de aquí. |
| `calibration.py` | Contrato de calibración (schema v1): ROI + eje de trabajo, validado. |
| `contracts.py` | `ProcessingResult` y `WorkerStatus`: los contratos públicos. |
| `geometry.py` | Geometría del pantógrafo en Python puro (sin torch ni kornia). |
| `gstreamer_source.py` | Construcción de pipelines, lector `appsink` y backoff de reconexión. |
| `tensor.py` | Buffer RGB -> tensor CHW en CUDA. |
| `processing.py` | Contrato de procesamiento y detectores (Kornia). |
| `overlay.py` | Dibujo del overlay sobre la imagen. |
| `reports.py` | Muestras de centralidad en JSON y CSV (versionadas). |
| `jpeg.py` | Codificación JPEG (Pillow o torchvision). |
| `frame_store.py` | Almacén en memoria de la última imagen. |
| `mjpeg.py` | Framing `multipart/x-mixed-replace`. |
| `status.py` | Estado del worker: fuente, FPS, ángulo, latencia, último error. |
| `worker.py` | Orquestación del bucle de captura. |
| `app.py` | API HTTP del worker. |

## Sobre el ángulo

El detector incluido (`kornia-gradient-orientation`) es **heurístico**:
orientaciones de gradiente ajustadas por PCA. No es un modelo entrenado ni
validado contra una cámara real, así que:

- por defecto `PANTOGRAPH_DETECTOR=none` y el ángulo aparece siempre como
  `unavailable`;
- con el detector heurístico el ángulo se publica como `unvalidated` y la
  interfaz lo etiqueta como tal.

El estado `ok` queda reservado para un detector validado. **No se afirma un
ángulo real del pantógrafo hasta que exista ese detector.**

## Centralidad del contacto (primera métrica)

Con una calibración el worker publica la **posición del punto de contacto
sobre el eje de trabajo**, no el ángulo:

| Campo | Significado |
|---|---|
| `position_mm` | Distancia desde el origen del eje, en milímetros (`0..600` dentro del eje). |
| `offset_mm` | Posición menos el punto medio del eje, con signo (`-300..+300` para 600 mm). |
| `centrality` | `offset_mm` normalizado a la mitad del eje: `-1` origen, `0` centro, `+1` extremo. |
| `centrality_in_range` | Si el contacto cae entre los dos extremos del eje. |
| `centrality_state` | `unavailable`, `unvalidated` u `ok`, con la misma honestidad que el ángulo. |
| `validity_reason` | Por qué no hay valor, cuando no lo hay. |

Los valores son **crudos**: un contacto fuera del eje se publica con su
valor real y `centrality_in_range: false`. No se recorta en silencio.

El detector de contacto (`kornia-contact-strip`) es **heurístico** y corre
íntegramente con Kornia + PyTorch: separa el patín horizontal y el perfil
superior mediante gradientes direccionales, ajusta ambas rectas por PCA
ponderado y usa su intersección geométrica como punto de contacto. Sus
umbrales **no están validados contra una cámara real**, así que la centralidad
se publica como `unvalidated`. Por defecto sigue mandando
`PANTOGRAPH_DETECTOR=none` (`NullDetector`).

### ROI de búsqueda predeterminada

Sin una calibración guardada, el detector no busca en todo el fotograma. Usa
una ROI normalizada conservadora que cubre el 70% central de la mitad superior:

```json
{ "x": 0.15, "y": 0.03, "width": 0.70, "height": 0.50 }
```

Esta ROI excluye el suelo y la mayor parte de las estructuras laterales, y se
dibuja en azul en el overlay. Sólo limita la búsqueda visual: no inventa un
eje físico ni publica milímetros. Para obtener `position_mm`, `offset_mm` y
`centrality` sigue siendo necesaria la calibración del eje de trabajo.

En el overlay del detector de contacto, el patín se dibuja en cian, el perfil
superior en amarillo y su intersección con un marcador relleno de borde blanco.
El radio del marcador escala con la resolución para seguir visible en 4K.

### Formato de la calibración (schema v1)

```json
{
  "schema_version": 1,
  "camera_id": "cam1",
  "roi": { "x": 0.25, "y": 0.25, "width": 0.5, "height": 0.5 },
  "work_axis": {
    "start": { "x": 0.25, "y": 0.5 },
    "end": { "x": 0.75, "y": 0.5 },
    "span_mm": 600
  }
}
```

El ROI y el eje van en coordenadas **normalizadas** (`0..1` respecto al
fotograma), así que la calibración no depende de la resolución. La
separación entre los dos extremos del eje representa `span_mm` milímetros.

## Flujo manual de calibración

1. **Calibrar en el frontend.** En la página de cámaras, panel del
   pantógrafo, botón *Calibrate*: se dibuja el rectángulo de búsqueda y se
   arrastran los dos extremos del eje sobre el preview real. El borrador
   se guarda en el `localStorage` del navegador (no hay API de
   persistencia).
2. **Exportar.** Botón *Export JSON*: descarga
   `pantograph-calibration-<camera_id>.json`.
3. **Colocarlo en el worker.** Copiar el fichero junto al catálogo (por
   ejemplo `gopro_control/config/`) y referenciarlo en la cámara:

   ```json
   {
     "mediamtx_path": "gopro_cam1",
     "calibration_file": "pantograph_calibration_cam1.json"
   }
   ```

   La ruta relativa se resuelve contra el directorio del catálogo. Si el
   fichero no existe, el worker sigue funcionando y la centralidad sale
   como `unavailable`; si existe pero no cumple el contrato, el worker
   responde con un error explícito.
4. **Reiniciar el worker.** La calibración se carga al crear el worker de
   la cámara: hay que reiniciarlo para que la tome.

## Informes de centralidad

Con `PANTOGRAPH_REPORT_DIR` el worker escribe una muestra por fotograma:

- `<camera>-centrality.jsonl`: un objeto JSON por línea, con
  `schema_version`.
- `<camera>-centrality.csv`: cabecera fija + una fila por muestra.

Funciona igual con origen RTSP y con origen fichero (`PANTOGRAPH_SOURCE_FILE`).
No hay informes de Excel ni informes de ángulo.

## Arranque local (sin cámara)

```bash
cd gopro_control
python -m services.pantograph_worker --source-file clips/cam1.mp4 --port 8010
```

El modo fichero usa el decodificador de software (`avdec_h264`); el modo
RTSP usa `nvv4l2decoder` (hardware de la AGX).

## Endpoints del worker

| Método | Ruta | Qué hace |
|---|---|---|
| GET | `/health` | Estado de los workers activos. |
| GET | `/api/v1/pantograph/cameras` | Cámaras permitidas. |
| GET | `/api/v1/pantograph/{camera_id}/status` | Estado del worker. |
| POST | `/api/v1/pantograph/{camera_id}/start` | Arranca el worker. |
| POST | `/api/v1/pantograph/{camera_id}/stop` | Para el worker. |
| GET | `/api/v1/pantograph/{camera_id}/video_feed` | Feed MJPEG. |

El AGX Core expone los mismos endpoints de control y hace de proxy del feed
en `/api/v1/pantograph/{camera_id}/video_feed`.

## Configuración

| Variable | Por defecto | Para qué |
|---|---|---|
| `PANTOGRAPH_CAMERAS_FILE` | `config/pantograph_cameras.json` | Catálogo permitido. |
| `PANTOGRAPH_RTSP_BASE` | `rtsp://127.0.0.1:8554` | Base RTSP de MediaMTX. |
| `PANTOGRAPH_WORKER_BASE` | `http://127.0.0.1:8010` | Base del worker (la usa el Core). |
| `PANTOGRAPH_VIDEO_DECODER` | `nvv4l2decoder` | Decodificador del pipeline. |
| `PANTOGRAPH_OUTPUT_FORMAT` | `RGB` | Formato que entrega `appsink`. |
| `PANTOGRAPH_DETECTOR` | `none` | Detector de geometría (`none`, `kornia-gradient-orientation`, `kornia-contact-strip`). |
| `PANTOGRAPH_SOURCE_FILE` | - | Modo fichero (pruebas). |
| `PANTOGRAPH_REPORT_DIR` | - | Carpeta donde escribir las muestras de centralidad. |

## Qué falta para desplegar

1. Validar en la AGX que `nvv4l2decoder` está disponible y que el pipeline
   entrega RGB.
2. Instalar el entorno de `requirements.txt` (torch de NVIDIA para la
   versión de JetPack).
3. Crear la unidad `systemd` **restricted** del worker.
4. Arrancar MediaMTX y confirmar que `gopro_cam1` publica.
5. Comprobar que arrancar y parar el worker **no** interrumpe la grabación
   de MediaMTX ni la publicación en NX.

## Qué queda diferido

- **Validación de los umbrales con vídeo real.** El detector de contacto y
  los percentiles de la banda brillante son heurísticos: no hay umbrales
  validados contra una grabación real del pantógrafo. Todo lo que salga de
  ellos se publica como `unvalidated`.
- **Persistencia automática de la calibración.** Hoy el borrador vive en el
  `localStorage` del navegador y viaja como fichero JSON. No hay API de
  persistencia en el AGX.
- **Seguimiento y estabilización del ROI.** El ROI es una zona de búsqueda
  amplia con margen; el detector trabaja dinámicamente dentro. No hay
  auto-tracking del punto de contacto.
- **Informes de ángulo y de Excel.** La primera métrica es la centralidad;
  no se han implementado hojas de cálculo ni informes avanzados.
