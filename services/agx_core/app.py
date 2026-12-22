import asyncio
import hashlib
import json
import os
import shutil
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from fastapi import (
    FastAPI,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse, StreamingResponse
import httpx
from pydantic import BaseModel, ConfigDict, Field

from services.agx_core.calibration_store import CalibrationStore
from services.agx_core.catalog_schema import EVENT_TYPES, SESSION_STATUSES
from services.agx_core.fusion import (
    FrameOutOfRange,
    FrameTimelineUnavailable,
    FusionSettings,
    build_frame_context,
    build_utc_context,
    load_frame_timeline,
)
from services.agx_core.media_catalog import MediaCatalog
from services.agx_core.media_indexer import StreamArchiveIndexer
from services.agx_core.media_storage import (
    CAMERA_ID_PATTERN,
    FILENAME_PATTERN,
    catalog_path,
    media_root,
    parse_utc_ns,
    probe_media,
    relative_media_path,
    resolve_media_path,
)
from services.agx_core.nx_client import NXGatewayClient
from services.agx_core.recamera import ReCameraServiceClient
from services.agx_core.test_stream import TestStreamController, UnknownClipError
from services.agx_core.pantograph import (
    PantographWorkerClient,
    PantographWorkerError,
    allowed_camera,
    pantograph_catalog,
)
from services.agx_core.session_store import (
    EventStore,
    SessionConflict,
    SessionNotFound,
    SessionStore,
)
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
from services.power_control import PowerScheduler
from services.pantograph_worker.calibration import CalibrationError, PantographCalibration
from services.pantograph_worker.config import InvalidCameraConfigError, UnknownCameraError
from services.pantograph_worker.mjpeg import MIXED_CONTENT_TYPE

nx = NXGatewayClient()
recamera = ReCameraServiceClient()
test_stream = TestStreamController()
telemetry_store = InfluxStore()
power_scheduler = PowerScheduler()

GOPRO_NATIVE_SOURCE = "gopro_native"
STREAM_CAPTURE_SOURCE = "mediamtx_stream"
CAPTURE_TITLE_MAX_LENGTH = 200


class PowerRequest(BaseModel):
    """Explicit acknowledgement required for a privileged power action."""

    model_config = ConfigDict(extra="forbid")

    confirm: str = Field(description='Must be exactly "SHUTDOWN"')
    reason: str = Field(min_length=1, max_length=500)
    force: bool = False


class PantographStartRequest(BaseModel):
    """Arranque del worker del pantógrafo para una cámara.

    ``source_file`` pide procesar un clip del catálogo en vez de la RTSP.
    """

    model_config = ConfigDict(extra="forbid")

    source_file: str | None = None


def media_catalog() -> MediaCatalog:
    """Catálogo SQLite de videos, configurable con AGX_MEDIA_CATALOG_DB."""
    return MediaCatalog(catalog_path())


def calibration_store() -> CalibrationStore:
    """Calibraciones del pantógrafo, en el mismo SQLite del catálogo."""
    return CalibrationStore(catalog_path())


def session_store() -> SessionStore:
    return SessionStore(catalog_path())


def event_store() -> EventStore:
    return EventStore(catalog_path())


def _validate_uuid(value: str, field: str) -> str:
    try:
        parsed = uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError) as exc:
        raise HTTPException(
            status_code=400,
            detail=f"{field} inválido: {value}",
        ) from exc
    return str(parsed)


def _validate_session_id(value: str) -> str:
    return _validate_uuid(value, "session_id")


def _session_or_404(session_id: str) -> dict:
    session = session_store().get(session_id)
    if session is None:
        raise HTTPException(
            status_code=404,
            detail=f"session_id desconocido: {session_id}",
        )
    return session


async def _active_session_id() -> str | None:
    try:
        active = await asyncio.to_thread(session_store().get_active)
    except Exception:
        return None
    return active["session_id"] if active is not None else None


def _recover_active_session() -> dict | None:
    try:
        return session_store().recover_active_session()
    except Exception:
        return None


def _record_shutdown_event() -> dict | None:
    try:
        return session_store().record_shutdown_event()
    except Exception:
        return None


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
    """Recupera estado y arranca tareas centrales de bajo impacto."""

    recovered = await asyncio.to_thread(_recover_active_session)
    application.state.recovered_active_session_id = (
        recovered["session_id"] if recovered is not None else None
    )

    writer_task = None
    if telemetry_store.enabled:
        writer_task = asyncio.create_task(
            run_writer(
                nx,
                telemetry_store,
                session_id_provider=_active_session_id,
            )
        )
    stream_indexer = StreamArchiveIndexer(media_catalog())
    stream_indexer_task = asyncio.create_task(
        _run_stream_indexer(stream_indexer)
    )
    try:
        yield
    finally:
        await asyncio.to_thread(_record_shutdown_event)
        if writer_task is not None:
            writer_task.cancel()
            try:
                await writer_task
            except asyncio.CancelledError:
                pass
        stream_indexer_task.cancel()
        try:
            await stream_indexer_task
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


async def _run_stream_indexer(indexer: StreamArchiveIndexer) -> None:
    """Descubre de forma continua los segmentos de MediaMTX ya terminados."""
    interval_s = max(float(os.getenv("AGX_STREAM_INDEX_INTERVAL_S", "30")), 2.0)
    while True:
        try:
            await asyncio.to_thread(indexer.scan)
        except Exception as exc:
            print(
                "[stream-indexer] "
                f"escaneo fallido: {type(exc).__name__}: {exc}"
            )
        await asyncio.sleep(interval_s)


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


async def _optional_json_body(request: Request) -> dict:
    raw = await request.body()
    if not raw or not raw.strip():
        return {}
    try:
        payload = json.loads(raw)
    except ValueError as exc:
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


def _capture_title(payload: dict) -> str | None:
    unexpected = set(payload).difference({"title"})
    if unexpected:
        raise HTTPException(
            status_code=400,
            detail="el cuerpo solo acepta el campo title",
        )

    value = payload.get("title")
    if value is None:
        return None
    if not isinstance(value, str):
        raise HTTPException(status_code=400, detail="title debe ser texto")

    title = value.strip()
    if len(title) > CAPTURE_TITLE_MAX_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"title no puede superar {CAPTURE_TITLE_MAX_LENGTH} caracteres",
        )
    return title or None


async def _begin_capture_label(
    camera_id: str,
    source: str,
    title: str | None,
) -> None:
    await asyncio.to_thread(
        media_catalog().begin_capture_label,
        camera_id=camera_id,
        source=source,
        title=title,
        started_at_utc_ns=time.time_ns(),
    )


async def _end_capture_label(camera_id: str, source: str) -> None:
    await asyncio.to_thread(
        media_catalog().end_capture_label,
        camera_id=camera_id,
        source=source,
        ended_at_utc_ns=time.time_ns(),
    )


async def _start_capture(
    camera_id: str,
    source: str,
    title: str | None,
    action,
):
    """Runs a start command inside a capture-label window.

    The window opens **before** the command: the camera stamps its file when
    the shutter opens, while the command is still travelling, so a window
    opened after the answer would never contain the recording. A command that
    fails closes the window again, so a later video cannot inherit its label.
    """

    await _begin_capture_label(camera_id, source, title)
    try:
        return await action()
    except BaseException:
        await _end_capture_label(camera_id, source)
        raise


async def _require_empty_body(request: Request) -> None:
    if (await request.body()).strip():
        raise HTTPException(
            status_code=400,
            detail="Este preset no acepta cuerpo de configuración",
        )


def _session_exception(exc: Exception) -> HTTPException:
    if isinstance(exc, SessionNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, SessionConflict):
        return HTTPException(status_code=409, detail=str(exc))
    return HTTPException(status_code=400, detail=str(exc))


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


def _session_health() -> dict:
    """Estado de la sesión activa sin afectar el ``ok`` global del health."""

    try:
        active = session_store().get_active()
    except Exception as exc:
        return {
            "ok": False,
            "active_session_id": None,
            "status": None,
            "started_at_utc_ns": None,
            **_public_error(exc),
        }
    if active is None:
        return {
            "ok": True,
            "active_session_id": None,
            "status": None,
            "started_at_utc_ns": None,
        }
    return {
        "ok": True,
        "active_session_id": active["session_id"],
        "status": active["status"],
        "started_at_utc_ns": active["started_at_utc_ns"],
    }


# ---------------------------------------------------------------------------
# reCamera: fuente de video externa consumida por la AGX.
# No forma parte de /api/v1/cameras: no es una GoPro (sin serial ni batería).
# ---------------------------------------------------------------------------


def _sanitize_recamera(value: str) -> str:
    """Evita filtrar la dirección interna del servicio reCamera."""
    text = str(value)
    for secret in (recamera.http_base, "127.0.0.1:8020"):
        text = text.replace(secret, "<recamera-service>")
    return text


async def _recamera_proxy(
    method: str,
    path: str,
    *,
    params: dict | None = None,
    json_body: dict | None = None,
    timeout: float = 10.0,
):
    try:
        return await recamera.request(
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
            detail = _sanitize_recamera(exc.response.text)

        raise HTTPException(
            status_code=exc.response.status_code,
            detail=detail,
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=_sanitize_recamera(str(exc)),
        ) from exc


def _validate_recamera_source_id(source_id: str) -> str:
    if not CAMERA_ID_PATTERN.fullmatch(source_id):
        raise HTTPException(
            status_code=400,
            detail=f"source_id inválido: {source_id}",
        )
    return source_id


@app.get("/api/v1/recamera")
async def recamera_list():
    payload = await _recamera_proxy("GET", "/api/v1/recamera")
    items = payload if isinstance(payload, list) else []
    for item in items:
        if isinstance(item, dict) and "source_id" in item:
            item["webrtc_url"] = f"/webrtc/{item['source_id']}"
    return items


@app.get("/api/v1/recamera/{source_id}/status")
async def recamera_status(source_id: str):
    _validate_recamera_source_id(source_id)
    return await _recamera_proxy("GET", f"/api/v1/recamera/{source_id}/status")


@app.post("/api/v1/recamera/{source_id}/start")
async def recamera_start(source_id: str, request: Request):
    _validate_recamera_source_id(source_id)
    title = _capture_title(await _optional_json_body(request))

    async def action():
        return await _recamera_proxy(
            "POST",
            f"/api/v1/recamera/{source_id}/start",
            timeout=30.0,
        )

    return await _start_capture(
        source_id,
        STREAM_CAPTURE_SOURCE,
        title,
        action,
    )


@app.post("/api/v1/recamera/{source_id}/stop")
async def recamera_stop(source_id: str):
    _validate_recamera_source_id(source_id)
    response = await _recamera_proxy("POST", f"/api/v1/recamera/{source_id}/stop")
    await _end_capture_label(source_id, STREAM_CAPTURE_SOURCE)
    return response


@app.get("/api/v1/pantograph/test-stream/clips")
async def test_stream_clips():
    """Clips disponibles en el directorio de clips de prueba."""

    return {"clips": test_stream.clips()}


@app.post("/api/v1/pantograph/test-stream/start")
async def test_stream_start(request: Request):
    """Arranca el stream de prueba (loop de ffmpeg) hacia MediaMTX.

    El cuerpo es opcional: ``{"clip": "GX050235.mp4"}`` elige el clip; sin
    cuerpo se usa ``PANTOGRAPH_TEST_CLIP`` o la fuente sintética.
    """

    try:
        payload = await request.json()
    except Exception:
        payload = {}

    if not isinstance(payload, dict):
        payload = {}

    clip = payload.get("clip")
    if clip is not None and not isinstance(clip, str):
        raise HTTPException(status_code=400, detail="clip debe ser un string")

    try:
        return test_stream.start(clip)
    except UnknownClipError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"clip desconocido: {exc}",
        ) from exc


@app.post("/api/v1/pantograph/test-stream/stop")
async def test_stream_stop():
    """Para el stream de prueba."""

    return test_stream.stop()


@app.get("/api/v1/pantograph/test-stream/status")
async def test_stream_status():
    return test_stream.status()


async def _worker_active(camera_id: str) -> bool:
    """Verdadero si el worker del pantógrafo está procesando esta cámara."""

    try:
        status = await _pantograph_worker_client().status(camera_id)
        return status.get("source_state") == "streaming"
    except Exception:  # noqa: BLE001 - sin worker no hay indicador
        return False


@app.get("/api/v1/sources")
async def list_sources():
    """Fuentes de video unificadas: GoPro + reCamera, con estado y worker."""

    try:
        cameras = await list_cameras()
    except HTTPException:
        cameras = []

    try:
        recameras = await recamera_list()
    except HTTPException:
        recameras = []

    if not isinstance(recameras, list):
        recameras = []

    sources = []

    for camera in cameras:
        if not isinstance(camera, dict):
            continue
        camera_id = camera.get("camera_id")
        sources.append(
            {
                "source_id": camera_id,
                "kind": "gopro",
                "label": (
                    f"CAM {camera_id[3:]}" if camera_id.startswith("cam") else camera_id
                ),
                "connected": camera.get("connected") is True,
                "streaming": camera.get("streaming") is True,
                "worker_active": await _worker_active(camera_id),
                "webrtc_url": camera.get("webrtc_url"),
            }
        )

    for recam in recameras:
        if not isinstance(recam, dict):
            continue
        source_id = recam.get("source_id")
        online = recam.get("state") == "streaming"
        sources.append(
            {
                "source_id": source_id,
                "kind": "recamera",
                "label": source_id,
                "connected": online,
                "streaming": online,
                "worker_active": await _worker_active(source_id),
                "webrtc_url": recam.get("webrtc_url"),
                "state": recam.get("state"),
                "last_error": recam.get("last_error"),
                "rtsp_ready": recam.get("rtsp_ready"),
                "pid": recam.get("pid"),
            }
        )

    return sources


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
    session = await asyncio.to_thread(_session_health)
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
        "session": session,
        "active_session_id": session.get("active_session_id"),
        "active_session_status": session.get("status"),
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


def _offline_camera_fallback() -> list[dict]:
    """Cámaras locales degradadas a ``offline`` cuando el NX no responde.

    Evita que una caída del NX rompa toda la lista con un 502: el frontend
    debe poder pintar las cámaras como "no conectar" en vez de un error crudo.
    """

    try:
        cameras = pantograph_catalog().list()
    except Exception:  # noqa: BLE001 - el fallback nunca rompe la lista
        return []

    items = []
    for camera in cameras:
        if camera.camera_id.startswith("test_"):
            continue
        path = camera.rtsp_url.rsplit("/", 1)[-1]
        items.append(
            {
                "camera_id": camera.camera_id,
                "connected": False,
                "recording": False,
                "streaming": False,
                "nx_online": False,
                "enabled": camera.enabled,
                "webrtc_url": f"/webrtc/{path}",
            }
        )
    return items


@app.get("/api/v1/cameras")
async def list_cameras():
    try:
        # Timeout corto a propósito: con el NX caído el fallback offline debe
        # entrar rápido, si no la lista supera el timeout del frontend.
        payload = await _proxy("GET", "/api/v1/cameras", timeout=3.0)
    except HTTPException as exc:
        if exc.status_code == 502:
            return _offline_camera_fallback()
        raise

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
    return await _proxy(
        "POST",
        "/api/v1/cameras/record/start",
        timeout=_start_timeout(),
    )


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
async def camera_record_start(camera_id: str, request: Request):
    title = _capture_title(await _optional_json_body(request))

    async def action():
        return await _proxy(
            "POST",
            f"/api/v1/cameras/{camera_id}/record/start",
            timeout=_start_timeout(),
        )

    return await _start_capture(
        camera_id,
        GOPRO_NATIVE_SOURCE,
        title,
        action,
    )


@app.post("/api/v1/cameras/{camera_id}/record/stop")
async def camera_record_stop(camera_id: str):
    response = await _proxy("POST", f"/api/v1/cameras/{camera_id}/record/stop")
    await _end_capture_label(camera_id, GOPRO_NATIVE_SOURCE)
    return response


@app.post("/api/v1/cameras/{camera_id}/stream/start")
async def camera_stream_start(camera_id: str, request: Request):
    title = _capture_title(await _optional_json_body(request))

    async def action():
        return await _proxy(
            "POST",
            f"/api/v1/cameras/{camera_id}/stream/start",
            timeout=_start_timeout(),
        )

    return await _start_capture(
        camera_id,
        STREAM_CAPTURE_SOURCE,
        title,
        action,
    )


@app.post("/api/v1/cameras/{camera_id}/stream/stop")
async def camera_stream_stop(camera_id: str):
    response = await _proxy("POST", f"/api/v1/cameras/{camera_id}/stream/stop")
    await _end_capture_label(camera_id, STREAM_CAPTURE_SOURCE)
    return response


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


def _start_timeout() -> float:
    try:
        return float(os.getenv("AGX_NX_START_TIMEOUT", "45"))
    except ValueError:
        return 45.0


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


@app.post("/api/v1/cameras/{camera_id}/presets/stream")
async def camera_stream_preset(camera_id: str, request: Request):
    _validate_camera_id(camera_id)
    title = _capture_title(await _optional_json_body(request))

    async def action():
        return await _proxy(
            "POST",
            f"/api/v1/cameras/{camera_id}/presets/stream",
            timeout=_start_timeout(),
        )

    return await _start_capture(
        camera_id,
        STREAM_CAPTURE_SOURCE,
        title,
        action,
    )


@app.post("/api/v1/cameras/{camera_id}/presets/recording")
async def camera_recording_preset(camera_id: str, request: Request):
    _validate_camera_id(camera_id)
    await _require_empty_body(request)
    return await _proxy(
        "POST",
        f"/api/v1/cameras/{camera_id}/presets/recording",
        timeout=_start_timeout(),
    )


@app.post("/api/v1/cameras/{camera_id}/presets/recording/4k120")
async def camera_recording_4k120_preset(camera_id: str, request: Request):
    _validate_camera_id(camera_id)
    await _require_empty_body(request)
    return await _proxy(
        "POST",
        f"/api/v1/cameras/{camera_id}/presets/recording/4k120",
        timeout=_start_timeout(),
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
    captured_at_utc_ns = parse_utc_ns(
        request.headers.get("X-GoPro-Created-At")
    )
    if metadata.get("start_utc_ns") is None and captured_at_utc_ns is not None:
        metadata = dict(metadata)
        metadata["start_utc_ns"] = captured_at_utc_ns
        duration_s = metadata.get("duration_s")
        if duration_s is not None:
            metadata["end_utc_ns"] = captured_at_utc_ns + int(
                float(duration_s) * 1_000_000_000
            )

    title = await asyncio.to_thread(
        media_catalog().capture_title_for,
        camera_id=camera_id,
        source=GOPRO_NATIVE_SOURCE,
        captured_at_utc_ns=metadata.get("start_utc_ns"),
    )

    video = None
    duplicate_sha = False
    catalog_error = None
    session_error = None

    # La asociación a la sesión activa es best-effort: una transferencia
    # nunca debe fallar porque la consulta de sesión falle.
    active_session = None
    try:
        active_session = await asyncio.to_thread(session_store().get_active)
    except Exception as exc:
        session_error = f"{type(exc).__name__}: {exc}"
    active_session_id = (
        active_session["session_id"] if active_session is not None else None
    )

    try:
        outcome = await asyncio.to_thread(
            media_catalog().upsert_video,
            camera_id=camera_id,
            filename=filename,
            title=title,
            relative_path=relative_path,
            size_bytes=size_bytes,
            sha256=sha256,
            metadata=metadata,
            session_id=active_session_id,
        )
        video = outcome["video"]
        duplicate_sha = bool(outcome["duplicate_sha"])
    except Exception as exc:
        catalog_error = f"{type(exc).__name__}: {exc}"

    if (
        video is not None
        and active_session_id is not None
        and video.get("session_id") is None
    ):
        try:
            assigned = await asyncio.to_thread(
                media_catalog().assign_session,
                video["video_id"],
                active_session_id,
            )
            if assigned:
                refreshed = await asyncio.to_thread(
                    media_catalog().get_video,
                    video["video_id"],
                )
                if refreshed is not None:
                    video = refreshed
        except Exception as exc:
            session_error = f"{type(exc).__name__}: {exc}"

    response = {
        "ok": True,
        "camera_id": camera_id,
        "filename": filename,
        "relative_path": relative_path,
        "path": str(final_path),
        "size_bytes": size_bytes,
        "sha256": sha256,
        "metadata": metadata,
        "title": video.get("title") if video is not None else title,
        "video_id": video["video_id"] if video is not None else None,
        "session_id": video.get("session_id") if video is not None else None,
        "duplicate_sha": duplicate_sha,
    }
    if catalog_error is not None:
        response["catalog_error"] = catalog_error
    if session_error is not None:
        response["session_error"] = session_error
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
    payload["source"] = payload.get("source") or "gopro_native"
    payload["playback_url"] = f"/api/v1/videos/{payload['video_id']}/stream"
    return payload


@app.get("/api/v1/videos")
async def list_videos(
    camera_id: str | None = Query(default=None),
    session_id: str | None = Query(default=None),
    from_ns: int | None = Query(default=None, ge=0),
    to_ns: int | None = Query(default=None, ge=0),
    limit: int = Query(default=100, ge=1, le=1000),
):
    if camera_id is not None and not CAMERA_ID_PATTERN.fullmatch(camera_id):
        raise HTTPException(
            status_code=400,
            detail=f"camera_id inválido: {camera_id}",
        )
    if session_id is not None:
        session_id = _validate_session_id(session_id)
    if from_ns is not None and to_ns is not None and from_ns > to_ns:
        raise HTTPException(
            status_code=400,
            detail="from_ns no puede ser mayor que to_ns",
        )

    rows = await asyncio.to_thread(
        media_catalog().list_videos,
        camera_id=camera_id,
        session_id=session_id,
        from_ns=from_ns,
        to_ns=to_ns,
        limit=limit,
    )

    return {
        "ok": True,
        "session_id": session_id,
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
# Fusión temporal frame <-> telemetría (GNSS / IMU / vibración / eventos).
# ---------------------------------------------------------------------------

def _as_int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _iso_from_ns(value: int | None) -> str | None:
    if value is None:
        return None
    return (
        datetime.fromtimestamp(value / 1e9, tz=timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _context_settings(
    *,
    gnss_max_gap_ms: int | None = None,
    gnss_nearest_max_ms: int | None = None,
    event_tolerance_ms: int | None = None,
    imu_window_ms: int | None = None,
    vibration_window_ms: int | None = None,
) -> FusionSettings:
    settings = FusionSettings.from_env()
    updates = {}
    if gnss_max_gap_ms is not None:
        updates["gnss_max_interpolation_gap_ms"] = int(gnss_max_gap_ms)
    if gnss_nearest_max_ms is not None:
        updates["gnss_nearest_max_ms"] = int(gnss_nearest_max_ms)
    if event_tolerance_ms is not None:
        updates["event_match_tolerance_ms"] = int(event_tolerance_ms)
    if imu_window_ms is not None:
        updates["imu_window_ms"] = int(imu_window_ms)
    if vibration_window_ms is not None:
        updates["vibration_window_ms"] = int(vibration_window_ms)
    return replace(settings, **updates) if updates else settings


async def _video_or_404(video_id: str) -> dict:
    row = await asyncio.to_thread(media_catalog().get_video, video_id)
    if row is None:
        raise HTTPException(
            status_code=404,
            detail=f"video_id desconocido: {video_id}",
        )
    return row


async def _timeline_for_video(row: dict):
    try:
        return await asyncio.to_thread(load_frame_timeline, row)
    except FrameTimelineUnavailable as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def _frame_out_of_range(exc: FrameOutOfRange) -> HTTPException:
    return HTTPException(
        status_code=416,
        detail={
            "error": "frame_out_of_range",
            "frame_index": exc.frame_index,
            "frame_count": exc.frame_count,
            "message": str(exc),
        },
        headers={"Content-Range": f"frames */{exc.frame_count}"},
    )


async def _video_covering_utc(
    utc_ns: int,
    *,
    session_id: str | None,
    camera_id: str | None,
) -> dict | None:
    """Vídeo del catálogo cuyo timeline cubre ``utc_ns`` (si existe)."""
    rows = await asyncio.to_thread(
        media_catalog().list_videos,
        camera_id=camera_id,
        session_id=session_id,
        limit=200,
    )
    covered = []
    for row in rows:
        start = _as_int(row.get("start_utc_ns"))
        end = _as_int(row.get("end_utc_ns"))
        if start is not None and end is not None and start <= utc_ns <= end:
            covered.append(row)
    if covered:
        covered.sort(
            key=lambda item: _as_int(item.get("start_utc_ns")) or 0,
            reverse=True,
        )
        return covered[0]

    # El catálogo usa creation_time (hora local mal etiquetada) como
    # aproximación. Si no cubre, se contrasta con el timeline real (GPSU)
    # de los candidatos más recientes, sin descargar telemetría.
    for row in rows[:12]:
        try:
            timeline = await asyncio.to_thread(load_frame_timeline, row)
        except FrameTimelineUnavailable:
            continue
        start, end = timeline.coverage()
        if start is not None and end is not None and start <= utc_ns <= end:
            return row
    return None


@app.get("/api/v1/videos/{video_id}/frames/{frame_index}/time")
async def video_frame_time(video_id: str, frame_index: int):
    """Instante UTC de un frame del timeline."""
    row = await _video_or_404(video_id)
    timeline = await _timeline_for_video(row)
    try:
        timeline.check_bounds(frame_index)
    except FrameOutOfRange as exc:
        raise _frame_out_of_range(exc) from exc
    timing = timeline.frame_timing(frame_index)
    return {
        "ok": True,
        "video_id": row["video_id"],
        "camera_id": row.get("camera_id"),
        "frame_index": frame_index,
        "utc_ns": timing["utc_ns"],
        "utc": _iso_from_ns(timing["utc_ns"]),
        "time_s": timeline.time_at(frame_index),
        "timestamp_source": timing["timestamp_source"],
        "confidence": timing["timestamp_quality"],
        "frame_count": timeline.frame_count,
        "timeline_source": timeline.source,
        "timing_model": timing["timing_model"],
        "residual_p90_ms": timing["residual_p90_ms"],
        "drift_ppm": timing["drift_ppm"],
    }


@app.get("/api/v1/videos/{video_id}/frame-at")
async def video_frame_at(
    video_id: str,
    utc_ns: int = Query(..., ge=1),
):
    """Frame más cercano a un instante UTC absoluto."""
    row = await _video_or_404(video_id)
    timeline = await _timeline_for_video(row)
    hit = timeline.frame_at_utc(utc_ns)
    first, last = timeline.coverage()
    if hit is None:
        return {
            "ok": True,
            "video_id": row["video_id"],
            "camera_id": row.get("camera_id"),
            "utc_ns": utc_ns,
            "utc": _iso_from_ns(utc_ns),
            "frame_index": None,
            "frame_utc_ns": None,
            "delta_ns": None,
            "confidence": "unavailable",
            "timestamp_source": "unavailable",
            "frame_count": timeline.frame_count,
            "timeline_source": timeline.source,
            "within_video": False,
            "reason": "timeline_sin_utc",
        }
    return {
        "ok": True,
        "video_id": row["video_id"],
        "camera_id": row.get("camera_id"),
        "utc_ns": utc_ns,
        "utc": _iso_from_ns(utc_ns),
        "frame_index": hit["frame_index"],
        "frame_utc_ns": hit["frame_utc_ns"],
        "frame_utc": _iso_from_ns(hit["frame_utc_ns"]),
        "delta_ns": hit["delta_ns"],
        "confidence": hit["confidence"],
        "timestamp_source": hit["timestamp_source"],
        "frame_count": timeline.frame_count,
        "timeline_source": timeline.source,
        "within_video": (
            first is not None
            and last is not None
            and first <= utc_ns <= last
        ),
    }


@app.get("/api/v1/videos/{video_id}/frames/{frame_index}/context")
async def video_frame_context(
    video_id: str,
    frame_index: int,
    request: Request,
    gnss_max_gap_ms: int | None = Query(default=None, ge=1, le=60000),
    gnss_nearest_max_ms: int | None = Query(default=None, ge=1, le=60000),
    event_tolerance_ms: int | None = Query(default=None, ge=0, le=5000),
    imu_window_ms: int | None = Query(default=None, ge=0, le=200),
    vibration_window_ms: int | None = Query(default=None, ge=0, le=500),
    include_latency: bool = Query(default=True),
):
    """Contexto de fusión de un frame: frame + GNSS + IMU + vibración + eventos."""
    row = await _video_or_404(video_id)
    settings = _context_settings(
        gnss_max_gap_ms=gnss_max_gap_ms,
        gnss_nearest_max_ms=gnss_nearest_max_ms,
        event_tolerance_ms=event_tolerance_ms,
        imu_window_ms=imu_window_ms,
        vibration_window_ms=vibration_window_ms,
    )
    try:
        return await build_frame_context(
            row,
            frame_index,
            store=_telemetry_store(request),
            event_store=event_store(),
            settings=settings,
            include_latency=include_latency,
        )
    except FrameOutOfRange as exc:
        raise _frame_out_of_range(exc) from exc
    except FrameTimelineUnavailable as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/v1/fusion/context")
async def fusion_context(
    request: Request,
    utc_ns: int = Query(..., ge=1),
    session_id: str | None = Query(default=None),
    video_id: str | None = Query(default=None),
    camera_id: str | None = Query(default=None),
    gnss_max_gap_ms: int | None = Query(default=None, ge=1, le=60000),
    gnss_nearest_max_ms: int | None = Query(default=None, ge=1, le=60000),
    event_tolerance_ms: int | None = Query(default=None, ge=0, le=5000),
    imu_window_ms: int | None = Query(default=None, ge=0, le=200),
    vibration_window_ms: int | None = Query(default=None, ge=0, le=500),
    include_latency: bool = Query(default=True),
):
    """Contexto de fusión en un instante UTC, con filtros de sesión/vídeo/cámara."""
    if session_id is not None:
        session_id = _validate_session_id(session_id)
    if camera_id is not None and not CAMERA_ID_PATTERN.fullmatch(camera_id):
        raise HTTPException(
            status_code=400,
            detail=f"camera_id inválido: {camera_id}",
        )

    if video_id is not None:
        row = await _video_or_404(video_id)
    else:
        row = await _video_covering_utc(
            utc_ns,
            session_id=session_id,
            camera_id=camera_id,
        )

    settings = _context_settings(
        gnss_max_gap_ms=gnss_max_gap_ms,
        gnss_nearest_max_ms=gnss_nearest_max_ms,
        event_tolerance_ms=event_tolerance_ms,
        imu_window_ms=imu_window_ms,
        vibration_window_ms=vibration_window_ms,
    )
    try:
        return await build_utc_context(
            utc_ns,
            video_row=row,
            store=_telemetry_store(request),
            event_store=event_store(),
            settings=settings,
            session_id=session_id,
            camera_id=camera_id,
            include_latency=include_latency,
        )
    except FrameTimelineUnavailable as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Sesiones y eventos: unidad de negocio que agrupa videos, telemetría y
# eventos. Solo puede existir una sesión activa a la vez.
# ---------------------------------------------------------------------------

@app.post("/api/v1/sessions", status_code=201)
async def create_session(request: Request):
    payload = await _json_body(request)
    name = payload.get("name")
    if not isinstance(name, str) or not name.strip():
        raise HTTPException(status_code=400, detail="name es obligatorio")
    try:
        session = await asyncio.to_thread(
            session_store().create,
            name=name,
            description=payload.get("description"),
            display_name=payload.get("display_name"),
            metadata=payload.get("metadata"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "session": session}


@app.get("/api/v1/sessions")
async def list_sessions(
    status: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=1000),
):
    try:
        items = await asyncio.to_thread(
            session_store().list_sessions,
            status=status,
            limit=limit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "count": len(items), "items": items}


@app.get("/api/v1/sessions/active")
async def active_session():
    session = await asyncio.to_thread(session_store().get_active)
    return {
        "ok": True,
        "active_session_id": (
            session["session_id"] if session is not None else None
        ),
        "session": session,
    }


@app.get("/api/v1/sessions/{session_id}")
async def get_session(session_id: str):
    session_id = _validate_session_id(session_id)
    session = await asyncio.to_thread(session_store().get, session_id)
    if session is None:
        raise HTTPException(
            status_code=404,
            detail=f"session_id desconocido: {session_id}",
        )
    return {"ok": True, "session": session}


@app.post("/api/v1/sessions/{session_id}/start")
async def start_session(session_id: str):
    session_id = _validate_session_id(session_id)
    try:
        session = await asyncio.to_thread(
            session_store().start,
            session_id,
        )
    except (SessionNotFound, SessionConflict, ValueError) as exc:
        raise _session_exception(exc) from exc
    return {"ok": True, "session": session}


@app.post("/api/v1/sessions/{session_id}/stop")
async def stop_session(session_id: str, request: Request):
    session_id = _validate_session_id(session_id)
    payload = await _optional_json_body(request)
    final_status = payload.get("status", "completed")
    try:
        session = await asyncio.to_thread(
            session_store().stop,
            session_id,
            final_status=final_status,
        )
    except SessionNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SessionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "session": session}


@app.post("/api/v1/sessions/{session_id}/abort")
async def abort_session(session_id: str, request: Request):
    session_id = _validate_session_id(session_id)
    payload = await _optional_json_body(request)
    try:
        session = await asyncio.to_thread(
            session_store().abort,
            session_id,
        )
    except SessionNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SessionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    reason = payload.get("reason")
    if isinstance(reason, str) and reason.strip():
        try:
            await asyncio.to_thread(
                event_store().create,
                session_id=session_id,
                event_type="system",
                utc_ns=session["ended_at_utc_ns"] or time.time_ns(),
                severity="warning",
                metadata={
                    "event": "session_aborted",
                    "reason": reason.strip()[:500],
                },
            )
        except Exception:
            pass
    return {"ok": True, "session": session}


@app.get("/api/v1/sessions/{session_id}/summary")
async def session_summary(session_id: str, request: Request):
    session_id = _validate_session_id(session_id)
    session = await asyncio.to_thread(session_store().get, session_id)
    if session is None:
        raise HTTPException(
            status_code=404,
            detail=f"session_id desconocido: {session_id}",
        )

    videos = await asyncio.to_thread(
        media_catalog().list_videos,
        session_id=session_id,
        limit=1000,
    )
    video_count = await asyncio.to_thread(
        media_catalog().count_videos,
        session_id,
    )
    events = await asyncio.to_thread(event_store().summary, session_id)

    store = _telemetry_store(request)
    telemetry: dict = {
        measurement: {
            "count": None,
            "first_utc_ns": None,
            "last_utc_ns": None,
            "error": "unavailable",
        }
        for measurement in MEASUREMENTS
    }
    if store.enabled and hasattr(store, "session_summary"):
        try:
            telemetry = await store.session_summary(session_id)
        except Exception as exc:
            telemetry = {
                measurement: {
                    "count": None,
                    "first_utc_ns": None,
                    "last_utc_ns": None,
                    "error": f"{type(exc).__name__}: {exc}",
                }
                for measurement in MEASUREMENTS
            }

    candidates: list[int] = []
    for value in (
        session.get("started_at_utc_ns"),
        session.get("ended_at_utc_ns"),
        events.get("first_utc_ns"),
        events.get("last_utc_ns"),
    ):
        if value is not None:
            candidates.append(int(value))
    for video in videos:
        for key in ("start_utc_ns", "end_utc_ns"):
            if video.get(key) is not None:
                candidates.append(int(video[key]))
    for item in telemetry.values():
        if not isinstance(item, dict):
            continue
        for key in ("first_utc_ns", "last_utc_ns"):
            if item.get(key) is not None:
                candidates.append(int(item[key]))

    return {
        "ok": True,
        "session": session,
        "videos": {
            "count": video_count,
            "items": [_video_payload(video) for video in videos],
        },
        "events": events,
        "telemetry": telemetry,
        "first_utc_ns": min(candidates) if candidates else None,
        "last_utc_ns": max(candidates) if candidates else None,
    }


@app.get("/api/v1/sessions/{session_id}/timeline")
async def session_timeline(
    session_id: str,
    limit: int = Query(default=1000, ge=1, le=5000),
):
    session_id = _validate_session_id(session_id)
    session = await asyncio.to_thread(session_store().get, session_id)
    if session is None:
        raise HTTPException(
            status_code=404,
            detail=f"session_id desconocido: {session_id}",
        )

    videos = await asyncio.to_thread(
        media_catalog().list_videos,
        session_id=session_id,
        limit=1000,
    )
    events = await asyncio.to_thread(
        event_store().list_events,
        session_id=session_id,
        limit=limit,
        ascending=True,
    )

    priority = {
        "session_start": 0,
        "video_start": 1,
        "event": 2,
        "video_end": 3,
        "session_stop": 4,
    }
    items: list[dict] = []

    if session.get("started_at_utc_ns") is not None:
        items.append(
            {
                "utc_ns": int(session["started_at_utc_ns"]),
                "kind": "session_start",
                "session_id": session_id,
                "status": "active",
            }
        )

    for video in videos:
        base = {
            "session_id": session_id,
            "video_id": video["video_id"],
            "camera_id": video["camera_id"],
            "filename": video["filename"],
        }
        if video.get("start_utc_ns") is not None:
            items.append(
                {
                    **base,
                    "utc_ns": int(video["start_utc_ns"]),
                    "kind": "video_start",
                }
            )
        if video.get("end_utc_ns") is not None:
            items.append(
                {
                    **base,
                    "utc_ns": int(video["end_utc_ns"]),
                    "kind": "video_end",
                }
            )

    for event in events:
        items.append(
            {
                "utc_ns": int(event["utc_ns"]),
                "kind": "event",
                "session_id": event["session_id"],
                "event_id": event["event_id"],
                "event_type": event["event_type"],
                "camera_id": event["camera_id"],
                "video_id": event["video_id"],
                "frame_index": event["frame_index"],
                "severity": event["severity"],
                "confidence": event["confidence"],
                "latitude": event["latitude"],
                "longitude": event["longitude"],
                "metadata": event["metadata"],
            }
        )

    if session.get("ended_at_utc_ns") is not None:
        items.append(
            {
                "utc_ns": int(session["ended_at_utc_ns"]),
                "kind": "session_stop",
                "session_id": session_id,
                "status": session["status"],
            }
        )

    items.sort(key=lambda item: (item["utc_ns"], priority[item["kind"]]))
    return {
        "ok": True,
        "session_id": session_id,
        "count": len(items),
        "event_limit": limit,
        "items": items,
    }


# ---------------------------------------------------------------------------
# Eventos: manual/system/camera/spark_detection. En esta etapa no hay IA.
# ---------------------------------------------------------------------------

@app.post("/api/v1/events", status_code=201)
async def create_event(request: Request):
    payload = await _json_body(request)
    session_id = payload.get("session_id")
    if session_id is not None:
        session_id = _validate_session_id(session_id)
    else:
        active = await asyncio.to_thread(session_store().get_active)
        session_id = active["session_id"] if active is not None else None

    camera_id = payload.get("camera_id")
    if camera_id is not None and not CAMERA_ID_PATTERN.fullmatch(str(camera_id)):
        raise HTTPException(
            status_code=400,
            detail=f"camera_id inválido: {camera_id}",
        )

    try:
        event = await asyncio.to_thread(
            event_store().create,
            event_type=payload.get("event_type"),
            session_id=session_id,
            utc_ns=payload.get("utc_ns"),
            camera_id=camera_id,
            video_id=payload.get("video_id"),
            frame_index=payload.get("frame_index"),
            severity=payload.get("severity"),
            confidence=payload.get("confidence"),
            latitude=payload.get("latitude"),
            longitude=payload.get("longitude"),
            metadata=payload.get("metadata"),
        )
    except SessionNotFound as exc:
        raise HTTPException(
            status_code=400,
            detail=f"session_id inválido: {exc}",
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "event": event}


@app.get("/api/v1/events")
async def list_events(
    session_id: str | None = Query(default=None),
    event_type: str | None = Query(default=None),
    camera_id: str | None = Query(default=None),
    from_ns: int | None = Query(default=None, ge=0),
    to_ns: int | None = Query(default=None, ge=0),
    limit: int = Query(default=100, ge=1, le=5000),
):
    if session_id is not None:
        session_id = _validate_session_id(session_id)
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
    try:
        items = await asyncio.to_thread(
            event_store().list_events,
            session_id=session_id,
            event_type=event_type,
            camera_id=camera_id,
            from_ns=from_ns,
            to_ns=to_ns,
            limit=limit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "ok": True,
        "session_id": session_id,
        "count": len(items),
        "items": items,
    }


@app.get("/api/v1/events/{event_id}")
async def get_event(event_id: str):
    event_id = _validate_uuid(event_id, "event_id")
    event = await asyncio.to_thread(event_store().get, event_id)
    if event is None:
        raise HTTPException(
            status_code=404,
            detail=f"event_id desconocido: {event_id}",
        )
    return {"ok": True, "event": event}


# ---------------------------------------------------------------------------
# Sensores: por ahora la AGX consulta y retransmite lo que la NX recibe
# de la Raspberry. La fusión temporal se implementará posteriormente aquí.
# ---------------------------------------------------------------------------

@app.get("/api/v1/sensors/health")
async def sensors_health():
    return await _proxy("GET", "/api/v1/sensors/health")


# ---------------------------------------------------------------------------
# Control de energía: rutas administrativas, deshabilitadas hasta que los
# wrappers root se instalen explícitamente en cada host.
# ---------------------------------------------------------------------------

@app.post("/api/v1/system/power/{target}", status_code=202)
async def schedule_system_power(
    target: Literal["raspberry", "nx", "agx"],
    payload: PowerRequest,
):
    if payload.confirm != "SHUTDOWN":
        raise HTTPException(status_code=400, detail='confirm debe ser "SHUTDOWN"')

    if target == "agx":
        wrapper = os.getenv("AGX_POWEROFF_WRAPPER", "/usr/local/sbin/agx-poweroff")
        try:
            result = await power_scheduler.schedule(target, wrapper)
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {
            "ok": True,
            "target": result.target,
            "state": result.state,
            "reason": payload.reason,
        }

    result = await _proxy(
        "POST",
        f"/api/v1/system/power/{target}",
        json_body=payload.model_dump(),
        timeout=10.0,
    )
    return {"ok": True, "target": target, "upstream": result}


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
    session_id: str | None = Query(None),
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
    if session_id is not None:
        session_id = _validate_session_id(session_id)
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
        if session_id is None:
            items = await store.history(
                measurement,
                from_ns=from_ns,
                to_ns=to_ns,
                limit=limit,
            )
        else:
            items = await store.history(
                measurement,
                from_ns=from_ns,
                to_ns=to_ns,
                limit=limit,
                session_id=session_id,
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
        "session_id": session_id,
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


# ---------------------------------------------------------------------------
# Worker del pantógrafo
#
# El Core no procesa imagen: habla con el worker del pantógrafo (servicio
# local de la AGX) y le hace de proxy. La cámara se resuelve siempre contra
# el catálogo permitido, así que ni el frontend ni el Core aceptan una URL
# RTSP ni un comando de shell.
# ---------------------------------------------------------------------------


def _pantograph_worker_client() -> PantographWorkerClient:
    return PantographWorkerClient()


def _require_pantograph_camera(camera_id: str) -> None:
    """Valida el ``camera_id`` contra el catálogo permitido del worker."""

    try:
        allowed_camera(camera_id)
    except UnknownCameraError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except InvalidCameraConfigError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def _pantograph_http_error(exc: PantographWorkerError) -> HTTPException:
    """Traduce el fallo del worker a una respuesta HTTP del Core.

    Un 404 del worker significa que la cámara no existe en su catálogo: se
    propaga como 404. El resto de fallos son del worker y se responden con
    502, que es un error de puerta de enlace y no de la petición.
    """

    if exc.status_code == 404:
        return HTTPException(status_code=404, detail=str(exc))

    return HTTPException(status_code=502, detail=str(exc))


@app.get("/api/v1/pantograph/cameras")
async def pantograph_cameras() -> dict:
    """Cámaras con worker de pantógrafo configurado."""

    try:
        cameras = pantograph_catalog().list()
    except InvalidCameraConfigError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    return {"ok": True, "cameras": [camera.to_dict() for camera in cameras]}


@app.get("/api/v1/pantograph/{camera_id}/status")
async def pantograph_status(camera_id: str) -> dict:
    _require_pantograph_camera(camera_id)

    try:
        payload = await _pantograph_worker_client().status(camera_id)
    except PantographWorkerError as exc:
        raise _pantograph_http_error(exc) from exc

    return payload


@app.post("/api/v1/pantograph/{camera_id}/start")
async def pantograph_start(
    camera_id: str,
    request: PantographStartRequest | None = None,
) -> dict:
    _require_pantograph_camera(camera_id)

    source_file = request.source_file if request else None
    if source_file is not None:
        try:
            source_file = str(resolve_media_path(source_file))
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail=f"source_file no válido: {exc}",
            ) from exc

    calibration = calibration_store().get(camera_id)

    try:
        payload = await _pantograph_worker_client().start(
            camera_id,
            source_file=source_file,
            calibration=calibration.to_dict() if calibration else None,
        )
    except PantographWorkerError as exc:
        raise _pantograph_http_error(exc) from exc

    return payload


@app.post("/api/v1/pantograph/{camera_id}/stop")
async def pantograph_stop(camera_id: str) -> dict:
    _require_pantograph_camera(camera_id)

    try:
        payload = await _pantograph_worker_client().stop(camera_id)
    except PantographWorkerError as exc:
        raise _pantograph_http_error(exc) from exc

    return payload


@app.get("/api/v1/pantograph/{camera_id}/video_feed")
async def pantograph_video_feed(camera_id: str) -> StreamingResponse:
    """Proxy del feed MJPEG del worker.

    El navegador consume este multipart y nunca ve RTSP ni gestiona
    procesos: el arranque y la parada van por los endpoints de control.
    """

    _require_pantograph_camera(camera_id)

    try:
        iterator = await _pantograph_worker_client().stream_video_feed(camera_id)
    except PantographWorkerError as exc:
        raise _pantograph_http_error(exc) from exc

    return StreamingResponse(
        iterator,
        media_type=MIXED_CONTENT_TYPE,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
        },
    )


@app.get("/api/v1/pantograph/{camera_id}/calibration")
async def pantograph_calibration_get(camera_id: str) -> dict:
    """La calibración (ROI + eje) guardada de una cámara, o ``null``."""

    _require_pantograph_camera(camera_id)
    calibration = calibration_store().get(camera_id)

    return {
        "ok": True,
        "camera_id": camera_id,
        "calibration": calibration.to_dict() if calibration else None,
    }


@app.put("/api/v1/pantograph/{camera_id}/calibration")
async def pantograph_calibration_put(camera_id: str, request: Request) -> dict:
    """Guarda la calibración que el operador dibujó en el frontend.

    El ``camera_id`` viene de la ruta: el cuerpo sólo trae ``roi`` y
    ``work_axis``. Se valida con el schema v1 del worker antes de guardar.
    """

    _require_pantograph_camera(camera_id)

    try:
        payload = await request.json()
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=422,
            detail="la calibración no es JSON válido",
        ) from exc

    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=422,
            detail="la calibración debe ser un objeto",
        )

    payload["camera_id"] = camera_id

    try:
        calibration = PantographCalibration.from_dict(payload)
    except CalibrationError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"calibración no válida: {exc}",
        ) from exc

    calibration_store().put(calibration)

    return {
        "ok": True,
        "camera_id": camera_id,
        "calibration": calibration.to_dict(),
    }
