import asyncio
import hashlib
import os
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
from fastapi.responses import FileResponse
import httpx

from services.agx_core.media_catalog import MediaCatalog
from services.agx_core.media_storage import (
    CAMERA_ID_PATTERN,
    FILENAME_PATTERN,
    catalog_path,
    media_root,
    probe_media,
    relative_media_path,
    resolve_media_path,
)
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


def media_catalog() -> MediaCatalog:
    """Catálogo SQLite de videos, configurable con AGX_MEDIA_CATALOG_DB."""
    return MediaCatalog(catalog_path())


def _sanitize_nx(value: str) -> str:
    """Evita filtrar la dirección privada de la NX al frontend."""
    text = str(value)
    for secret in (nx.http_base, nx.ws_base, "10.42.0.133"):
        text = text.replace(secret, "<nx-gateway>")
    return text


def _public_error(exc: BaseException) -> dict:
    return {
        "error": type(exc).__name__,
        "message": _sanitize_nx(str(exc)),
    }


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


async def _proxy(
    method: str,
    path: str,
    *,
    params: dict | None = None,
    json_body: dict | None = None,
    timeout: float = 15.0,
):
    try:
        return await nx.request(
            method,
            path,
            params=params,
            json_body=json_body,
            timeout=timeout,
        )
    except httpx.HTTPStatusError as exc:
        try:
            payload = exc.response.json()
        except ValueError:
            payload = None

        if isinstance(payload, dict) and "detail" in payload:
            detail = payload["detail"]
        elif payload is not None:
            detail = payload
        else:
            detail = _sanitize_nx(exc.response.text)

        raise HTTPException(
            status_code=exc.response.status_code,
            detail=detail,
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=_sanitize_nx(str(exc)),
        ) from exc


async def _json_body(request: Request) -> dict:
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(
            status_code=400,
            detail="cuerpo JSON inválido",
        ) from exc
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=400,
            detail="el cuerpo debe ser un objeto JSON",
        )
    return payload


async def _mediamtx_health() -> dict:
    base = os.getenv(
        "AGX_MEDIAMTX_API_URL",
        "http://127.0.0.1:9997",
    ).rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            response = await client.get(f"{base}/v3/paths/list")
            response.raise_for_status()
            payload = response.json()
    except Exception as exc:
        return {"ok": False, "url": base, **_public_error(exc)}

    items = payload.get("items", []) if isinstance(payload, dict) else []
    return {
        "ok": True,
        "url": base,
        "path_count": len(items),
        "online_paths": [
            item.get("name") for item in items if item.get("online")
        ],
    }


def _media_root_health() -> dict:
    root = media_root()
    try:
        exists = root.is_dir()
        writable = os.access(root, os.W_OK) if exists else False
    except OSError as exc:
        return {
            "ok": False,
            "path": str(root),
            "exists": False,
            "writable": False,
            **_public_error(exc),
        }
    return {
        "ok": bool(exists and writable),
        "path": str(root),
        "exists": exists,
        "writable": writable,
    }


@app.get("/health")
async def health():
    edge_result, influx_result, mediamtx_result = await asyncio.gather(
        nx.health(),
        telemetry_store.health(),
        _mediamtx_health(),
        return_exceptions=True,
    )

    if isinstance(edge_result, Exception):
        edge = {"ok": False, **_public_error(edge_result)}
        edge_ok = False
    else:
        edge = edge_result
        edge_ok = bool(edge.get("ok", False)) if isinstance(edge, dict) else True

    if isinstance(influx_result, Exception):
        influx = {"ok": False, **_public_error(influx_result)}
    else:
        influx = influx_result

    if isinstance(mediamtx_result, Exception):
        mediamtx = {"ok": False, **_public_error(mediamtx_result)}
    else:
        mediamtx = mediamtx_result

    catalog = await asyncio.to_thread(media_catalog().health)
    root = _media_root_health()

    return {
        "ok": True,
        "service": "agx-core",
        "nx_gateway": edge,
        "edge_gateway_reachable": edge_ok,
        "edge_gateway": edge,
        "media_catalog": catalog,
        "media_root": root,
        "influx": influx,
        "mediamtx": mediamtx,
    }


# ---------------------------------------------------------------------------
# Cámaras: el frontend habla con AGX y AGX reenvía a NX.
# ---------------------------------------------------------------------------

async def _camera_enriched(descriptor: dict) -> dict:
    """Combina el descriptor NX con estado, batería y streaming reales."""
    camera_id = str(descriptor.get("camera_id") or "")
    base = f"/api/v1/cameras/{camera_id}"

    state_result, battery_result, stream_result = await asyncio.gather(
        nx.request("GET", f"{base}/state", timeout=5.0),
        nx.request("GET", f"{base}/battery", timeout=5.0),
        nx.request("GET", f"{base}/stream/status", timeout=5.0),
        return_exceptions=True,
    )

    errors: dict[str, dict] = {}

    def _payload(result, key: str) -> dict | None:
        if isinstance(result, Exception):
            errors[key] = _public_error(result)
            return None
        return result if isinstance(result, dict) else None

    state = _payload(state_result, "state")
    battery = _payload(battery_result, "battery")
    stream = _payload(stream_result, "stream_status")

    connected = (
        state.get("connected")
        if state is not None
        else descriptor.get("connected")
    )
    recording = (
        state.get("recording")
        if state is not None
        else descriptor.get("recording")
    )
    streaming = (
        stream.get("streaming")
        if stream is not None
        else descriptor.get("streaming")
    )

    stream_info = descriptor.get("stream") or {}
    mediamtx_path = stream_info.get("mediamtx_path") or f"gopro_{camera_id}"

    item = {
        **descriptor,
        "camera_id": camera_id,
        "connected": connected,
        "recording": recording,
        "streaming": streaming,
        "battery": battery,
        "battery_percent": (
            battery.get("battery_percent") if battery is not None else None
        ),
        "nx_online": True,
        "webrtc_url": f"/webrtc/{mediamtx_path}",
    }
    if errors:
        item["errors"] = errors
    return item


@app.get("/api/v1/cameras")
async def list_cameras():
    payload = await _proxy("GET", "/api/v1/cameras")

    if isinstance(payload, dict):
        descriptors = payload.get("cameras", [])
    else:
        descriptors = payload

    if not isinstance(descriptors, list):
        raise HTTPException(
            status_code=502,
            detail="respuesta inesperada del NX Edge Gateway",
        )

    descriptors = [item for item in descriptors if isinstance(item, dict)]
    return await asyncio.gather(
        *(_camera_enriched(item) for item in descriptors)
    )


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
# Configuración de video y media: mismo contrato que la NX, pero expuesto
# por la AGX para que el frontend nunca hable con 10.42.0.133.
# ---------------------------------------------------------------------------

def _validate_camera_id(camera_id: str) -> None:
    if not CAMERA_ID_PATTERN.fullmatch(camera_id):
        raise HTTPException(
            status_code=400,
            detail=f"camera_id inválido: {camera_id}",
        )


def _transfer_timeout() -> float:
    try:
        return float(os.getenv("AGX_NX_TRANSFER_TIMEOUT", "900"))
    except ValueError:
        return 900.0


@app.get("/api/v1/cameras/{camera_id}/settings/video")
async def camera_video_settings(camera_id: str):
    _validate_camera_id(camera_id)
    return await _proxy(
        "GET",
        f"/api/v1/cameras/{camera_id}/settings/video",
    )


@app.put("/api/v1/cameras/{camera_id}/settings/video")
async def camera_video_settings_update(camera_id: str, request: Request):
    _validate_camera_id(camera_id)
    return await _proxy(
        "PUT",
        f"/api/v1/cameras/{camera_id}/settings/video",
        json_body=await _json_body(request),
    )


@app.get("/api/v1/cameras/{camera_id}/media")
async def camera_media_list(
    camera_id: str,
    media_type: str = Query(default="all", alias="type"),
):
    _validate_camera_id(camera_id)
    return await _proxy(
        "GET",
        f"/api/v1/cameras/{camera_id}/media",
        params={"type": media_type},
    )


@app.get("/api/v1/cameras/{camera_id}/media/latest")
async def camera_media_latest(
    camera_id: str,
    media_type: str = Query(default="video", alias="type"),
):
    _validate_camera_id(camera_id)
    return await _proxy(
        "GET",
        f"/api/v1/cameras/{camera_id}/media/latest",
        params={"type": media_type},
    )


@app.get("/api/v1/cameras/{camera_id}/media/info")
async def camera_media_info(camera_id: str, path: str = Query(...)):
    _validate_camera_id(camera_id)
    return await _proxy(
        "GET",
        f"/api/v1/cameras/{camera_id}/media/info",
        params={"path": path},
    )


@app.post("/api/v1/cameras/{camera_id}/media/transfer")
async def camera_media_transfer(camera_id: str, request: Request):
    _validate_camera_id(camera_id)
    return await _proxy(
        "POST",
        f"/api/v1/cameras/{camera_id}/media/transfer",
        json_body=await _json_body(request),
        timeout=_transfer_timeout(),
    )


@app.delete("/api/v1/cameras/{camera_id}/media")
async def camera_media_delete(camera_id: str, path: str = Query(...)):
    _validate_camera_id(camera_id)
    return await _proxy(
        "DELETE",
        f"/api/v1/cameras/{camera_id}/media",
        params={"path": path},
    )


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

    relative_path = relative_media_path(camera_id, filename)

    try:
        final_path = resolve_media_path(relative_path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    destination_dir = final_path.parent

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

    partial_path = final_path.with_name(f"{final_path.name}.part")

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

    sha256 = digest.hexdigest()
    metadata = await asyncio.to_thread(probe_media, final_path)

    video = None
    duplicate_sha = False
    catalog_error = None

    try:
        outcome = await asyncio.to_thread(
            media_catalog().upsert_video,
            camera_id=camera_id,
            filename=filename,
            relative_path=relative_path,
            size_bytes=size_bytes,
            sha256=sha256,
            metadata=metadata,
        )
        video = outcome["video"]
        duplicate_sha = bool(outcome["duplicate_sha"])
    except Exception as exc:
        catalog_error = f"{type(exc).__name__}: {exc}"

    response = {
        "ok": True,
        "camera_id": camera_id,
        "filename": filename,
        "relative_path": relative_path,
        "path": str(final_path),
        "size_bytes": size_bytes,
        "sha256": sha256,
        "metadata": metadata,
        "video_id": video["video_id"] if video is not None else None,
        "duplicate_sha": duplicate_sha,
    }
    if catalog_error is not None:
        response["catalog_error"] = catalog_error
    return response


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

    root = media_root()
    flat_path = root / camera_id / filename
    if flat_path.is_file():
        return flat_path

    # Compatibilidad con la disposición opcional camN/YYYY-MM-DD/filename.
    try:
        dated = sorted(
            (
                candidate
                for candidate in (root / camera_id).glob(f"*/{filename}")
                if candidate.is_file()
            ),
            reverse=True,
        )
    except OSError:
        dated = []
    return dated[0] if dated else flat_path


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

    try:
        relative_path = video_path.resolve().relative_to(
            media_root().resolve()
        ).as_posix()
    except ValueError:
        relative_path = None

    if relative_path:
        try:
            await asyncio.to_thread(
                media_catalog().mark_telemetry_processed,
                relative_path,
                True,
            )
        except Exception:
            pass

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
# Catálogo de videos: metadatos en SQLite y playback con HTTP Range.
# El frontend recibe playback_url relativo, nunca rutas absolutas.
# ---------------------------------------------------------------------------

def _video_payload(row: dict) -> dict:
    payload = dict(row)
    payload["telemetry_processed"] = bool(payload.get("telemetry_processed"))
    payload["playback_url"] = f"/api/v1/videos/{payload['video_id']}/stream"
    return payload


@app.get("/api/v1/videos")
async def list_videos(
    camera_id: str | None = Query(default=None),
    from_ns: int | None = Query(default=None, ge=0),
    to_ns: int | None = Query(default=None, ge=0),
    limit: int = Query(default=100, ge=1, le=1000),
):
    if camera_id is not None and not CAMERA_ID_PATTERN.fullmatch(camera_id):
        raise HTTPException(
            status_code=400,
            detail=f"camera_id inválido: {camera_id}",
        )
    if from_ns is not None and to_ns is not None and from_ns > to_ns:
        raise HTTPException(
            status_code=400,
            detail="from_ns no puede ser mayor que to_ns",
        )

    rows = await asyncio.to_thread(
        media_catalog().list_videos,
        camera_id=camera_id,
        from_ns=from_ns,
        to_ns=to_ns,
        limit=limit,
    )

    return {
        "ok": True,
        "count": len(rows),
        "items": [_video_payload(row) for row in rows],
    }


@app.get("/api/v1/videos/{video_id}")
async def get_video(video_id: str):
    row = await asyncio.to_thread(media_catalog().get_video, video_id)
    if row is None:
        raise HTTPException(
            status_code=404,
            detail=f"video_id desconocido: {video_id}",
        )
    return {"ok": True, "video": _video_payload(row)}


@app.get("/api/v1/videos/{video_id}/stream")
async def stream_video(video_id: str):
    row = await asyncio.to_thread(media_catalog().get_video, video_id)
    if row is None:
        raise HTTPException(
            status_code=404,
            detail=f"video_id desconocido: {video_id}",
        )

    try:
        video_path = resolve_media_path(row["relative_path"])
    except ValueError:
        raise HTTPException(
            status_code=404,
            detail="el video no está dentro de la raíz de media",
        ) from None

    if not video_path.is_file():
        raise HTTPException(
            status_code=404,
            detail="el archivo del video no existe en disco",
        )

    return FileResponse(
        video_path,
        media_type="video/mp4",
        stat_result=video_path.stat(),
        headers={"Content-Disposition": "inline"},
    )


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
