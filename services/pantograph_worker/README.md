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
| `registry.py` | Registro central de procesadores: nombres, fábricas, alias, valores por defecto y variables de entorno. |
| `processors/` | Un módulo por algoritmo: `legacy`, `double_edge`, `mask_first_legacy`, `mask_first_v16_1`. Ninguno importa la implementación de otro. |
| `conformance.py` | Arnés de conformidad **por tolerancia** (estados, 1 px, 1e-4). |
| `localrun.py` | CLI de ejecución local: vídeo -> ffmpeg -> procesador -> informe. |
| `geometry.py` | Geometría del pantógrafo en Python puro (sin torch ni kornia). |
| `gstreamer_source.py` | Fachada de `sources/gstreamer.py`. |
| `sources/gstreamer.py` | Construcción de pipelines, lector `appsink` y backoff de reconexión. |
| `sources/ffmpeg_rawvideo.py` | Vídeos locales leídos del ffmpeg del sistema como RGB crudo. |
| `tensor.py` | Buffer RGB -> tensor CHW, y la frontera de dispositivo `auto\|cpu\|cuda`. |
| `processing.py` | Contrato de procesamiento y detectores (Kornia). |
| `overlay.py` | Dibujo del overlay sobre la imagen. |
| `publication.py` | Publicación opcional: overlay -> JPEG -> almacén. |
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

## Contrato del procesamiento

Todo lo que el worker publica usa un contrato estable, en `contracts.py`:

- **Coordenadas del fotograma completo.** El detector puede trabajar dentro de
  un recorte, pero el procesador traslada esa geometría al fotograma completo
  **una sola vez**. El resultado declara `coordinate_space:
  full-frame-pixels` (origen arriba a la izquierda, `x` a la derecha, `y`
  abajo) y el tamaño del fotograma (`frame_width`, `frame_height`). Quien
  consume el resultado —el overlay, el informe, el estado— **no** vuelve a
  trasladarlo.
- **Entrada CHW.** `GeometryDetector.detect` recibe exactamente un fotograma
  `(3, H, W)`, igual que lo produce `RawFrameTensorizer`; no recibe un lote
  BCHW. El camino canónico v16.1 rechaza rangos o canales distintos en su
  frontera, antes de recortar la altura. Los adaptadores legacy pueden conservar
  su tolerancia histórica a BCHW sólo por compatibilidad.
- **Ciclo de vida.** El procesador se construye una vez por worker. `reset()`
  es idempotente y olvida el estado temporal (rastreadores, cachés): se llama
  antes del primer fotograma, tras una reconexión o un cambio de fuente y
  cuando el reloj del fotograma retrocede. Nunca por fotograma.
- **Registro central.** `registry.py` es el dueño de la construcción: qué
  nombres existen, qué fábrica corresponde a cada uno, qué alias se aplica a la
  configuración desplegada y qué variables de entorno ajustan cada detector.
  Un nombre desconocido es un error explícito, nunca un detector por defecto.

## Aislamiento de los algoritmos

Cada algoritmo tiene su módulo dentro de `processors/`:

| Módulo | Qué es |
|---|---|
| `processors/legacy.py` | Los detectores que ya estaban en producción (nada, gradiente, banda de contacto) y el armazón que los convierte en procesadores. |
| `processors/double_edge.py` | El detector de doble borde. |
| `processors/mask_first_legacy.py` | El prototipo mask-first **legacy**. |
| `processors/mask_first_v16_1/` | El camino **canónico v16.1**: máscara con `height_limit=420`, banco de pendientes, propuestas, corredores, ajuste robusto, caché de la línea con mediana móvil de 120 observaciones y rastreador de contacto separado. Con su `provenance.json`. |

Las reglas, y se comprueban en `tests/test_pantograph_processors.py`:

- **Cada algoritmo es dueño de su implementación.** La lógica de imagen —el
  preprocesado, la inferencia, el seguimiento— vive dentro del módulo del
  algoritmo, con sus constantes. No hay una "primitiva compartida" de
  imagen: lo único que dos algoritmos pueden compartir son los contratos
  (`contracts.py`), la geometría (`geometry.py`) y la calibración
  (`calibration.py`). Todo lo demás está en la lista blanca de la
  auditoría, y cualquier módulo nuevo fuera de ella hace fallar la prueba.
- **Nadie alcanza un atributo privado ajeno.** Antes, el prototipo mask-first
  llamaba a `KorniaDoubleEdgeDetector._dark_block_axis`; ahora tiene su
  propia rutina y no depende del detector de doble borde. Duplicar esa
  lógica es un coste aceptado a propósito: un algoritmo que se apoya en la
  implementación privada de otro deja de ser reproducible por sí solo.
- **Las imports de siempre siguen funcionando.** `processing.py`,
  `double_edge.py` y `mask_first.py` son fachadas de compatibilidad: devuelven
  los mismos objetos que antes, así que nadie de fuera se rompe.

El prototipo mask-first se declara como lo que es: `algorithm_version =
"legacy-prototype"`, heurístico y sin validar. **No** es la versión canónica
v16.1, que llega en su propio paquete con su procedencia y su informe de
conformidad.

### El camino canónico v16.1 y su procedencia

`processors/mask_first_v16_1/` es el camino canónico, con su propio
`provenance.json`. **Ser el canónico no es lo mismo que estar validado**, y
el artefacto lo dice sin ambages:

- `conformant: false` y `accuracy_validated: false` — no se ha ejecutado
  ningún informe de conformidad contra la referencia y no hay etiquetas.
- `conformance_report: null` — el informe no existe.
- `ground_truth_labels_available: 0` de `194` requeridas.
- `local_cpu_conformance`, `cuda_conformance` y `agx_evidence`: **pending**.
  En el entorno de desarrollo no hay `kornia` ni `numpy` (sí `torch`, CPU),
  así que la conformidad en CPU no se ha podido ejecutar: no se ha
  instalado nada ni se ha fabricado evidencia.
- La procedencia lleva el linaje (fichero de origen y su SHA-256) y la
  identidad de la implementación (ruta y revisión), y **no** cifra el
  rendimiento del puerto: las cifras del experimento están en la memoria del
  proyecto, donde sí se pueden atribuir al experimento.

El detector lee esos indicadores de la procedencia, así que el artefacto es
la única fuente de verdad: si algún día cambia, cambia lo que se publica.

La conformidad se comprueba con `conformance.py`, que compara dos ejecuciones
**por tolerancia** y no bit a bit: los estados tienen que coincidir, la
geometría estar dentro de 1 píxel y las puntuaciones dentro de 1e-4. Un
informe dice qué fotograma y qué campo fallaron. Ejecutar el arnés **no**
abre la puerta de la evidencia por sí solo: hace falta un informe aprobado.

El nombre canónico es `kornia-mask-first-v16.1` y es **opt-in**: no es el
valor por defecto, no es un alias y no sustituye a nada.

## Ejecución local

`localrun.py` procesa un vídeo local **sin AGX**, sin RTSP, sin GStreamer y
sin OpenCV: sólo el ffmpeg del sistema y el mismo procesador del registro.

```bash
python -m services.pantograph_worker.localrun clip.mp4 --output localruns --name cam1
```

| Opción | Qué hace |
|---|---|
| `--device` | `auto`, `cpu` o `cuda`. **Por defecto `cpu`**: en local no se depende de la GPU de la AGX. |
| `--detector` | Procesador del registro. Por defecto el canónico v16.1. |
| `--output` | Carpeta del informe. Nunca el estado de despliegue. |
| `--publish` | Escribe también los fotogramas renderizados. **Desactivado** por defecto: aquí interesa el rendimiento. |
| `--compare` | Compara con otra ejecución mediante el arnés de conformidad. |

La ejecución escribe tres ficheros en la carpeta pedida:

| Fichero | Contenido |
|---|---|
| `<nombre>.jsonl` | Un registro por fotograma: fotograma, instante, estado del algoritmo, geometría, tiempos y las banderas honestas. |
| `<nombre>.csv` | Lo mismo, en columnas planas y con cabecera fija. |
| `<nombre>.meta.json` | Procedencia de la ejecución: dispositivo, procesador, versión del algoritmo, tolerancias y las banderas. |

El informe es **determinista**: el mismo vídeo da las mismas filas (el reloj
es una costura, así que también los tiempos lo son). Los registros llevan
los nombres de campo que usa el arnés de conformidad, así que dos
ejecuciones se comparan sin transformar nada.

`--compare` **no** abre la puerta de la evidencia: escribe el informe de
conformidad (`<nombre>.conformance.json`), dice qué fotograma y qué campo
fallaron y sale con código 3 si no pasa. La procedencia del algoritmo
canónico sigue como estaba.

## Fuentes de fotogramas y frontera de dispositivo

Todas las fuentes entregan el mismo contrato (`contracts.py`): un `RawFrame`
con los bytes RGB, el tamaño, los canales y el instante.

| Fuente | Para qué |
|---|---|
| `sources/gstreamer.py` | La de producción: RTSP o fichero, con GStreamer. |
| `sources/ffmpeg_rawvideo.py` | Vídeos locales: el ffmpeg del sistema entrega el RGB crudo (`-f rawvideo -pix_fmt rgb24`). Sin OpenCV y sin decodificador nuevo en Python. |

La fuente de ffmpeg lee los fotogramas **exactos** (`width * height * 3`
bytes): un final de flujo limpio (cero bytes) es el fin del vídeo y un
fotograma a medias es un error. Las marcas de tiempo salen del índice y de la
cadencia (`índice / fps`), así que son deterministas. `close()` termina el
ffmpeg, espera y, si no obedece, lo mata; y es idempotente.

El **dispositivo se resuelve una sola vez**, al arrancar, en `tensor.py`:

- `auto`: CUDA si está disponible; si no, CPU.
- `cpu`: siempre CPU.
- `cuda`: CUDA, o un error que dice qué hacer. **No** baja a CPU en
  silencio: un despliegue que cree estar en la GPU y esté en la CPU es un
  fallo silencioso.

`RawFrameTensorizer` es el único punto que convierte bytes RGB en tensor y
lo lleva al dispositivo, así que los algoritmos reciben un tensor ya
colocado y no contienen ninguna rama por dispositivo.

## Inferencia y publicación

El fotograma pasa por dos etapas separadas, cada una con su tiempo:

| Etapa | Qué incluye | Tiempo |
|---|---|---|
| Inferencia | Tensorizar y procesar. Siempre ocurre. | `inference_ms` |
| Publicación | Overlay, JPEG y publicación en el almacén. **Opcional**. | `overlay_ms` y `encode_publish_ms` |
| Total | Todo lo anterior. | `total_ms` (y `latency_ms`, que es lo mismo) |

La publicación vive en `publication.py` y es el **único** sitio que llama
al overlay, al tensor-a-CPU, al codificador JPEG y al almacén. Desactivarla
(`PantographWorker(..., publish=False)`) es desactivar una pieza: el worker
sigue midiendo, sigue publicando el estado y sigue escribiendo el informe,
pero no dibuja el overlay, no codifica el JPEG y no publica el fotograma.

Un fallo de publicación **no** se lleva por delante la inferencia: el
fotograma ya está medido, el error queda en el estado y el bucle sigue.

### Schema v2

El estado y el informe pasan a la **v2** (`schema_version: 2`). Los campos
nuevos se **suman** y los de siempre se quedan donde estaban:

- `latency_ms` sigue siendo el tiempo total del fotograma.
- En el CSV las columnas nuevas van **al final**: las de siempre conservan
  su posición y su significado, así que un lector de la v1 sigue leyendo
  las mismas columnas en las mismas posiciones.
- El AGX Core hace de proxy del estado sin tocarlo, así que los campos
  nuevos llegan como campos nuevos.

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
| `PANTOGRAPH_DETECTOR` | `none` | Detector de geometría (`none`, `kornia-gradient-orientation`, `kornia-contact-strip`, `kornia-double-edge`, `kornia-mask-first`). Lo resuelve `registry.py`. |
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
