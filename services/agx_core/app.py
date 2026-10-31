import asyncio
import hashlib
import os
import re
import shutil
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import (
    FastAPI,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
import httpx

from services.agx_core.nx_client import NXGatewayClient
from services.agx_core.telemetry_store import (
    MEASUREMENTS,
    InfluxStore,
    run_writer,
)
from services.telemetry.api import (
    frames_path_for,
    get_frame_telemetry,
    get_time_alignment,
    gnss_alignment_drift,
    load_telemetry_rows,
    telemetry_path_for,
)
from services.telemetry.extract import FfmpegError, probe_container
from services.telemetry.gpmf import GpmfError
from services.telemetry.pipeline import process_video

nx = NXGatewayClient()
telemetry_store = InfluxStore()

# Raíz de almacenamiento de media en la AGX.
# "/data" es root-only en esta AGX, así que el valor real de despliegue
# se define con la variable de entorno AGX_MEDIA_ROOT.
DEFAULT_MEDIA_ROOT = "/data/gopro"

CAMERA_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
FILENAME_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,255}$")


def media_root() -> Path:
    """Raíz de media configurable de la AGX."""
    return Path(
        os.getenv("AGX_MEDIA_ROOT", DEFAULT_MEDIA_ROOT)
    ).expanduser()


@asynccontextmanager
async def lifespan(application: FastAPI):
    """Arranca el writer de telemetría mientras viva la API."""

    writer_task = None
    if telemetry_store.enabled:
        writer_task = asyncio.create_task(run_writer(nx, telemetry_store))
    try:
        yield
    finally:
        if writer_task is not None:
            writer_task.cancel()
            try:
                await writer_task
            except asyncio.CancelledError:
                pass


app = FastAPI(
    title="AGX Core API",
    version="0.2.0",
    description=(
        "API central del sistema. El frontend debe consumir esta API; "
        "la AGX orquesta la NX, MediaMTX, IA, almacenamiento y fusión futura."
    ),
    lifespan=lifespan,
)
app.state.telemetry_store = telemetry_store


async def _proxy(method: str, path: str):
    try:
        return await nx.request(method, path)
    except httpx.HTTPStatusError as exc:
        raise HTTPException(
            status_code=exc.response.status_code,
            detail=exc.response.text,
        ) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/health")
async def health():
    try:
        edge = await nx.health()
        edge_ok = bool(edge.get("ok", False)) if isinstance(edge, dict) else True
    except Exception as exc:
        edge = {"ok": False, "error": type(exc).__name__, "message": str(exc)}
        edge_ok = False

    return {
        "ok": True,
        "service": "agx-core",
        "edge_gateway_reachable": edge_ok,
        "edge_gateway": edge,
    }


# ---------------------------------------------------------------------------
# Cámaras: el frontend habla con AGX y AGX reenvía a NX.
# ---------------------------------------------------------------------------

@app.get("/api/v1/cameras")
async def list_cameras():
    return await _proxy("GET", "/api/v1/cameras")


@app.get("/api/v1/cameras/state")
async def cameras_state():
    return await _proxy("GET", "/api/v1/cameras/state")


@app.post("/api/v1/cameras/connect")
async def cameras_connect():
    return await _proxy("POST", "/api/v1/cameras/connect")


@app.post("/api/v1/cameras/disconnect")
async def cameras_disconnect():
    return await _proxy("POST", "/api/v1/cameras/disconnect")


@app.post("/api/v1/cameras/record/start")
async def cameras_record_start():
    return await _proxy("POST", "/api/v1/cameras/record/start")


@app.post("/api/v1/cameras/record/stop")
async def cameras_record_stop():
    return await _proxy("POST", "/api/v1/cameras/record/stop")


@app.post("/api/v1/cameras/{camera_id}/connect")
async def camera_connect(camera_id: str):
    return await _proxy("POST", f"/api/v1/cameras/{camera_id}/connect")


@app.post("/api/v1/cameras/{camera_id}/disconnect")
async def camera_disconnect(camera_id: str):
    return await _proxy("POST", f"/api/v1/cameras/{camera_id}/disconnect")


@app.get("/api/v1/cameras/{camera_id}/state")
async def camera_state(camera_id: str):
    return await _proxy("GET", f"/api/v1/cameras/{camera_id}/state")


@app.get("/api/v1/cameras/{camera_id}/battery")
async def camera_battery(camera_id: str):
    return await _proxy("GET", f"/api/v1/cameras/{camera_id}/battery")


@app.post("/api/v1/cameras/{camera_id}/record/start")
async def camera_record_start(camera_id: str):
    return await _proxy("POST", f"/api/v1/cameras/{camera_id}/record/start")


@app.post("/api/v1/cameras/{camera_id}/record/stop")
async def camera_record_stop(camera_id: str):
    return await _proxy("POST", f"/api/v1/cameras/{camera_id}/record/stop")


@app.post("/api/v1/cameras/{camera_id}/stream/start")
async def camera_stream_start(camera_id: str):
    return await _proxy("POST", f"/api/v1/cameras/{camera_id}/stream/start")


@app.post("/api/v1/cameras/{camera_id}/stream/stop")
async def camera_stream_stop(camera_id: str):
    return await _proxy("POST", f"/api/v1/cameras/{camera_id}/stream/stop")


@app.get("/api/v1/cameras/{camera_id}/stream/status")
async def camera_stream_status(camera_id: str):
    return await _proxy("GET", f"/api/v1/cameras/{camera_id}/stream/status")


# ---------------------------------------------------------------------------
# Almacenamiento de media: la NX reenvía en streaming los archivos de la
# GoPro. La AGX los recibe chunk a chunk y los deja en disco de forma
# atómica, sin nunca cargar el MP4 completo en memoria.
# ---------------------------------------------------------------------------

@app.put("/api/v1/storage/media/{camera_id}/{filename}")
async def receive_media(
    camera_id: str,
    filename: str,
    request: Request,
):
    if not CAMERA_ID_PATTERN.fullmatch(camera_id):
        raise HTTPException(
            status_code=400,
            detail=f"camera_id inválido: {camera_id}",
        )

    if (
        not FILENAME_PATTERN.fullmatch(filename)
        or filename in (".", "..")
    ):
        raise HTTPException(
            status_code=400,
            detail=f"filename inválido: {filename}",
        )

    root = media_root()
    destination_dir = root / camera_id

    try:
        destination_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise HTTPException(
            status_code=500,
            detail=(
                f"No se pudo preparar el directorio de destino "
                f"{destination_dir}: {exc}"
            ),
        ) from exc

    final_path = destination_dir / filename
    partial_path = destination_dir / f"{filename}.part"

    digest = hashlib.sha256()
    size_bytes = 0

    try:
        with open(partial_path, "wb") as handle:
            async for chunk in request.stream():
                if not chunk:
                    continue
                digest.update(chunk)
                size_bytes += len(chunk)
                handle.write(chunk)

        # Renombrado atómico: el archivo final solo existe completo.
        os.replace(partial_path, final_path)

    except HTTPException:
        raise
    except Exception as exc:
        partial_path.unlink(missing_ok=True)
        raise HTTPException(
            status_code=500,
            detail=f"Fallo al recibir el media: {type(exc).__name__}: {exc}",
        ) from exc

    return {
        "ok": True,
        "camera_id": camera_id,
        "filename": filename,
        "path": str(final_path),
        "size_bytes": size_bytes,
        "sha256": digest.hexdigest(),
    }


# ---------------------------------------------------------------------------
# Telemetría por frame: extracción del GPMF de la GoPro y timeline de frames.
# La NX no interviene: el GPMF viaja dentro del MP4 y el procesado es local
# de la AGX.
# ---------------------------------------------------------------------------

def _media_file(camera_id: str, filename: str) -> Path:
    """Ruta de un fichero de media validando camera_id y filename."""
    if not CAMERA_ID_PATTERN.fullmatch(camera_id):
        raise HTTPException(
            status_code=400,
            detail=f"camera_id inválido: {camera_id}",
        )

    if not FILENAME_PATTERN.fullmatch(filename) or filename in (".", ".."):
        raise HTTPException(
            status_code=400,
            detail=f"filename inválido: {filename}",
        )

    return media_root() / camera_id / filename


def _video_metadata(video_path: Path) -> dict:
    """Metadatos de video leidos con ffprobe (no dependen de GoPro)."""
    if not video_path.is_file():
        return {}
    try:
        container = probe_container(video_path)
    except (FfmpegError, OSError, ValueError):
        return {}
    streams = container.get("streams", []) or []
    video_stream = next(
        (s for s in streams if s.get("codec_type") == "video"),
        {},
    )
    fmt = container.get("format", {}) or {}

    def _float(value):
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def _rate(value):
        if not value or "/" not in str(value):
            return _float(value)
        num, den = str(value).split("/", 1)
        try:
            numerator, denominator = float(num), float(den)
        except ValueError:
            return None
        return numerator / denominator if denominator else None

    def _int(value):
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):
            return None

    return {
        "duration_s": _float(fmt.get("duration")),
        "width": video_stream.get("width"),
        "height": video_stream.get("height"),
        "codec": video_stream.get("codec_name"),
        "codec_tag_string": video_stream.get("codec_tag_string"),
        "avg_frame_rate": _rate(video_stream.get("avg_frame_rate")),
        "r_frame_rate": _rate(video_stream.get("r_frame_rate")),
        "time_base": video_stream.get("time_base"),
        "nb_frames": _int(video_stream.get("nb_frames")),
        "start_time": _float(video_stream.get("start_time")),
        "pix_fmt": video_stream.get("pix_fmt"),
        "nb_streams": fmt.get("nb_streams"),
        "container_format": fmt.get("format_name"),
    }


@app.post("/api/v1/media/{camera_id}/{filename}/telemetry/process")
async def process_media_telemetry(camera_id: str, filename: str):
    """Extrae el GPMF del MP4 y genera los sidecars de telemetría.

    No modifica el MP4: escribe ``<video>.frames.jsonl`` y
    ``<video>.telemetry.jsonl`` junto al vídeo.
    """
    video_path = _media_file(camera_id, filename)

    if not video_path.is_file():
        raise HTTPException(
            status_code=404,
            detail=f"no existe el media: {video_path}",
        )

    try:
        outcome = await asyncio.to_thread(process_video, video_path)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (FfmpegError, GpmfError, ValueError) as exc:
        raise HTTPException(
            status_code=422,
            detail=f"no se pudo procesar la telemetría: {type(exc).__name__}: {exc}",
        ) from exc

    return outcome.summary()


@app.get("/api/v1/media/{camera_id}/{filename}/telemetry/status")
async def media_telemetry_status(camera_id: str, filename: str):
    """Estado de los sidecars de telemetría de un media."""
    video_path = _media_file(camera_id, filename)
    frames_path = frames_path_for(video_path)
    telemetry_path = telemetry_path_for(video_path)

    def _describe(path: Path) -> dict:
        if not path.is_file():
            return {
                "path": str(path),
                "exists": False,
                "size_bytes": None,
                "modified_at": None,
            }
        stat = path.stat()
        return {
            "path": str(path),
            "exists": True,
            "size_bytes": stat.st_size,
            "modified_at": datetime.fromtimestamp(
                stat.st_mtime, tz=timezone.utc
            ).isoformat().replace("+00:00", "Z"),
        }

    frames = _describe(frames_path)
    if frames["exists"]:
        with frames_path.open("r", encoding="utf-8") as handle:
            frames["frame_count"] = sum(1 for line in handle if line.strip())
    else:
        frames["frame_count"] = None

    alignment = get_time_alignment(video_path)

    return {
        "ok": True,
        "camera_id": camera_id,
        "filename": filename,
        "media_exists": video_path.is_file(),
        "frames": frames,
        "telemetry": _describe(telemetry_path),
        "time_alignment": alignment,
        "video_metadata": _video_metadata(video_path),
    }


@app.get("/api/v1/media/{camera_id}/{filename}/time-alignment")
async def media_time_alignment(camera_id: str, filename: str):
    """Alineacion temporal del media: video <-> GPMF <-> UTC (GNSS)."""
    video_path = _media_file(camera_id, filename)
    frames_path = frames_path_for(video_path)
    telemetry_path = telemetry_path_for(video_path)

    alignment = get_time_alignment(video_path)

    rows: list[dict] = []
    if telemetry_path.is_file():
        try:
            rows = await asyncio.to_thread(load_telemetry_rows, telemetry_path)
        except (OSError, ValueError):
            rows = []
    drift = gnss_alignment_drift(
        rows,
        alignment.get("video_start_utc_ns") if alignment else None,
    )

    return {
        "ok": True,
        "camera_id": camera_id,
        "filename": filename,
        "media_exists": video_path.is_file(),
        "time_alignment": alignment,
        "video_metadata": _video_metadata(video_path),
        "gnss_drift": drift,
    }


@app.get(
    "/api/v1/media/{camera_id}/{filename}/frames/{frame_index}/telemetry"
)
async def media_frame_telemetry(
    camera_id: str,
    filename: str,
    frame_index: int,
):
    """Telemetría de un frame concreto del media."""
    video_path = _media_file(camera_id, filename)
    frames_path = frames_path_for(video_path)

    if not frames_path.is_file():
        raise HTTPException(
            status_code=404,
            detail=(
                f"no hay timeline de telemetría para {filename}: ejecuta "
                f"POST /api/v1/media/{camera_id}/{filename}/telemetry/process"
            ),
        )

    try:
        frame = await asyncio.to_thread(
            get_frame_telemetry, frame_index, video_path
        )
    except IndexError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    return {
        "ok": True,
        "camera_id": camera_id,
        "filename": filename,
        "frame": frame,
    }


# ---------------------------------------------------------------------------
# Sensores: por ahora la AGX consulta y retransmite lo que la NX recibe
# de la Raspberry. La fusión temporal se implementará posteriormente aquí.
# ---------------------------------------------------------------------------

@app.get("/api/v1/sensors/health")
async def sensors_health():
    return await _proxy("GET", "/api/v1/sensors/health")


# ---------------------------------------------------------------------------
# Historial de telemetría persistida en InfluxDB (instancia propia 8087).
# El timestamp de cada item es siempre source_utc_ns, nunca la recepción.
# ---------------------------------------------------------------------------

def _telemetry_store(request: Request) -> InfluxStore:
    store = getattr(request.app.state, "telemetry_store", None)
    if store is None:
        raise HTTPException(
            status_code=503,
            detail="persistencia de telemetría no inicializada",
        )
    return store


@app.get("/api/v1/history/{measurement}")
async def telemetry_history(
    measurement: str,
    request: Request,
    from_ns: int | None = Query(None, ge=0),
    to_ns: int | None = Query(None, ge=0),
    limit: int = Query(500, ge=1, le=5000),
):
    if measurement not in MEASUREMENTS:
        raise HTTPException(
            status_code=404,
            detail=(
                f"measurement inválido: {measurement}. "
                f"Válidos: {', '.join(MEASUREMENTS)}"
            ),
        )
    if from_ns is not None and to_ns is not None and from_ns > to_ns:
        raise HTTPException(
            status_code=400,
            detail="from_ns no puede ser mayor que to_ns",
        )

    store = _telemetry_store(request)
    if not store.enabled:
        raise HTTPException(
            status_code=503,
            detail="InfluxDB no configurado (falta INFLUX_TOKEN)",
        )

    try:
        items = await store.history(
            measurement,
            from_ns=from_ns,
            to_ns=to_ns,
            limit=limit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"InfluxDB query falló: {type(exc).__name__}: {exc}",
        ) from exc

    return {
        "ok": True,
        "measurement": measurement,
        "from_ns": from_ns,
        "to_ns": to_ns,
        "limit": limit,
        "count": len(items),
        "items": items,
    }


@app.get("/api/v1/storage/status")
async def storage_status(request: Request):
    store = _telemetry_store(request)
    influx = await store.health()
    bucket = await store.bucket_info()
    counts = await store.counts()

    root = media_root()
    try:
        root_exists = root.is_dir()
    except OSError:
        root_exists = False

    probe = root
    if not root_exists:
        probe = root.parent
    disk: dict = {"path": str(probe)}
    try:
        usage = shutil.disk_usage(probe)
        disk.update(
            {
                "total_bytes": usage.total,
                "used_bytes": usage.used,
                "free_bytes": usage.free,
            }
        )
    except OSError as exc:
        if probe != root.parent:
            probe = root.parent
            try:
                usage = shutil.disk_usage(probe)
                disk = {
                    "path": str(probe),
                    "total_bytes": usage.total,
                    "used_bytes": usage.used,
                    "free_bytes": usage.free,
                }
            except OSError as nested:
                disk = {"path": str(probe), "error": str(nested)}
        else:
            disk = {"path": str(probe), "error": str(exc)}

    return {
        "ok": True,
        "service": "agx-core",
        "influx": influx,
        "bucket": bucket,
        "counts": counts,
        "writer": store.stats.to_dict(),
        "media": {
            "root": str(root),
            "exists": root_exists,
            "disk": disk,
        },
    }


@app.websocket("/ws/cameras")
async def ws_cameras(websocket: WebSocket):
    """Retransmite batería/estado de todas las cámaras desde la NX."""
    await websocket.accept()
    try:
        async for payload in nx.websocket("/ws/batteries"):
            await websocket.send_json(payload)
    except WebSocketDisconnect:
        return
    except Exception as exc:
        try:
            await websocket.send_json(
                {"ok": False, "error": type(exc).__name__, "message": str(exc)}
            )
        except Exception:
            pass


@app.websocket("/ws/cameras/{camera_id}/battery")
async def ws_camera_battery(websocket: WebSocket, camera_id: str):
    await websocket.accept()
    try:
        async for payload in nx.websocket(f"/ws/cameras/{camera_id}/battery"):
            await websocket.send_json(payload)
    except WebSocketDisconnect:
        return
    except Exception as exc:
        try:
            await websocket.send_json(
                {"ok": False, "error": type(exc).__name__, "message": str(exc)}
            )
        except Exception:
            pass


@app.websocket("/ws/sensors")
async def ws_sensors(websocket: WebSocket):
    """Raspberry -> NX -> AGX -> frontend/servicios centrales."""
    await websocket.accept()
    try:
        async for payload in nx.websocket("/ws/sensors"):
            await websocket.send_json(payload)
    except WebSocketDisconnect:
        return
    except Exception as exc:
        try:
            await websocket.send_json(
                {"ok": False, "error": type(exc).__name__, "message": str(exc)}
            )
        except Exception:
            pass
