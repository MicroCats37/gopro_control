import asyncio
import os
from contextlib import asynccontextmanager
from typing import Literal

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field

from gopro_api import CameraRegistry
from gopro_manager import PresetRejectedError
from services.nx_gateway.sensor_bridge import RaspberrySensorBridge
from services.power_control import PowerScheduler

registry = CameraRegistry()
sensor_bridge = RaspberrySensorBridge()
power_scheduler = PowerScheduler()


def _camera(camera_id: str):
    try:
        return registry.get(camera_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


# ---------------------------------------------------------------
# TRADUCCIÓN DE ERRORES DE LA CÁMARA A CÓDIGOS HTTP
# ---------------------------------------------------------------

_CONFLICT_MARKERS = (
    "no está conectada",
    "mientras graba",
    "mientras la gopro está grabando",
    "mientras stream está activo",
)


def _settings_error(exc: Exception) -> HTTPException:
    """Mapea un fallo de configuración de video a un error HTTP."""

    message = str(exc)

    if isinstance(exc, PresetRejectedError):
        return HTTPException(status_code=409, detail=exc.detail)

    if isinstance(exc, ValueError):
        return HTTPException(status_code=400, detail=message)

    if "mientras graba" in message:
        return HTTPException(status_code=409, detail=message)

    if "no está conectada" in message:
        return HTTPException(status_code=409, detail=message)

    if "Error configurando" in message or "no confirmó" in message:
        return HTTPException(status_code=400, detail=message)

    return HTTPException(status_code=502, detail=message)


def _media_error(exc: Exception) -> HTTPException:
    """Mapea un fallo de operación de media a un error HTTP."""

    message = str(exc)

    if isinstance(exc, ValueError):
        return HTTPException(status_code=400, detail=message)

    lowered = message.lower()

    if any(marker in lowered for marker in _CONFLICT_MARKERS):
        return HTTPException(status_code=409, detail=message)

    if isinstance(exc, httpx.HTTPStatusError):
        return HTTPException(
            status_code=502,
            detail=(
                f"La GoPro respondió "
                f"{exc.response.status_code}: {exc.response.text[:300]}"
            ),
        )

    if isinstance(exc, httpx.HTTPError):
        return HTTPException(status_code=502, detail=message)

    return HTTPException(status_code=502, detail=message)


# ---------------------------------------------------------------
# MODELOS DE ENTRADA
# ---------------------------------------------------------------

class VideoSettingsUpdate(BaseModel):
    """Cambio parcial de la configuración de video de una cámara."""

    model_config = ConfigDict(extra="forbid")

    resolution: str | None = Field(
        default=None,
        description="4K, 2.7K, 1080, 5K o 5.3K",
    )
    fps: int | None = Field(
        default=None,
        description="24, 30, 60, 120 o 240",
    )
    lens: str | None = Field(
        default=None,
        description="wide, linear, narrow o superview",
    )
    hypersmooth: str | None = Field(
        default=None,
        description="off, low, high, boost, standard o auto_boost",
    )
    gps: bool | None = Field(
        default=None,
        description="Activa o desactiva el GPS de la GoPro",
    )


class MediaTransferRequest(BaseModel):
    """Archivo de la cámara a transferir en streaming a la AGX."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(
        description="Path relativo en la GoPro, p.ej. 100GOPRO/GX010673.MP4",
    )
    created_at: str | None = Field(
        default=None,
        max_length=64,
        description="Instante ISO-8601 que reportó la GoPro para el archivo",
    )


class PowerRequest(BaseModel):
    """Explicit acknowledgement required for a privileged power action."""

    model_config = ConfigDict(extra="forbid")

    confirm: str = Field(description='Must be exactly "SHUTDOWN"')
    reason: str = Field(min_length=1, max_length=500)
    force: bool = False


async def _require_empty_body(request: Request) -> None:
    if (await request.body()).strip():
        raise HTTPException(
            status_code=400,
            detail="Este preset no acepta cuerpo de configuración",
        )


async def _clock_watcher() -> None:
    """Mantiene el reloj de las GoPro en hora.

    La GoPro sella con su propio reloj los ficheros que escribe a la tarjeta.
    Sin batería su RTC se queda atrás y el material recién grabado aparece
    con una fecha antigua, lo que lo hace imposible de encontrar. Por eso el
    servicio lo comprueba de forma periódica y lo corrige solo: no depende
    de que nadie pulse un botón.
    """

    interval = max(
        float(os.getenv("GOPRO_CLOCK_CHECK_INTERVAL_S", "60")), 15.0
    )
    max_skew = float(os.getenv("GOPRO_CLOCK_MAX_SKEW_S", "60"))

    while True:
        await asyncio.sleep(interval)

        for camera_id in registry.camera_ids():
            try:
                camera = registry.get(camera_id)
                result = await asyncio.wait_for(
                    camera.ensure_clock(max_skew_seconds=max_skew),
                    timeout=30,
                )
            except asyncio.CancelledError:
                raise
            except Exception as error:
                print(
                    f"[GoPro] Aviso del vigilante de reloj ({camera_id}):",
                    repr(error),
                )
            else:
                if result.get("synced"):
                    print(
                        f"[GoPro] {camera_id}: reloj corregido "
                        f"(desfase de {result.get('skew_s')} s)"
                    )


@asynccontextmanager
async def lifespan(_: FastAPI):
    watcher = asyncio.create_task(_clock_watcher())

    try:
        yield
    finally:
        watcher.cancel()
        await registry.shutdown()


app = FastAPI(
    title="NX Edge Gateway API",
    version="0.1.0",
    description=(
        "Gateway físico para GoPro y Raspberry. La AGX debe consumir esta API; "
        "el frontend no debería depender directamente de ella."
    ),
    lifespan=lifespan,
)


@app.get("/health")
async def health():
    return {
        "ok": True,
        "service": "nx-edge-gateway",
        "cameras": registry.camera_ids(),
    }


@app.post("/api/v1/system/power/{target}", status_code=202)
async def schedule_system_power(
    target: Literal["raspberry", "nx"],
    payload: PowerRequest,
):
    """Schedules one local/downstream poweroff after acknowledging AGX."""
    if payload.confirm != "SHUTDOWN":
        raise HTTPException(status_code=400, detail='confirm debe ser "SHUTDOWN"')

    preflight = None
    if target == "raspberry":
        preflight = await sensor_bridge.health()
        if not preflight.get("ok", False) and not payload.force:
            return {
                "ok": False,
                "target": target,
                "state": "unreachable",
                "reason": payload.reason,
                "preflight": preflight,
            }

    wrappers = {
        "raspberry": os.getenv(
            "NX_RASPBERRY_POWEROFF_WRAPPER",
            "/usr/local/sbin/nx-rpi-poweroff",
        ),
        "nx": os.getenv("NX_POWEROFF_WRAPPER", "/usr/local/sbin/nx-poweroff"),
    }
    try:
        result = await power_scheduler.schedule(target, wrappers[target])
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    return {
        "ok": True,
        "target": result.target,
        "state": result.state,
        "reason": payload.reason,
        "preflight": preflight,
    }


@app.get("/api/v1/cameras")
async def list_cameras():
    return registry.list()


@app.post("/api/v1/cameras/connect")
async def connect_all():
    return await registry.connect_all()


@app.post("/api/v1/cameras/disconnect")
async def disconnect_all():
    return await registry.disconnect_all()


@app.get("/api/v1/cameras/state")
async def state_all():
    return await registry.get_state_all()


@app.post("/api/v1/cameras/record/start")
async def record_start_all():
    return await registry.start_recording_all()


@app.post("/api/v1/cameras/record/stop")
async def record_stop_all():
    return await registry.stop_recording_all()


@app.post("/api/v1/cameras/{camera_id}/connect")
async def connect_camera(camera_id: str):
    return await _camera(camera_id).connect()


@app.post("/api/v1/cameras/{camera_id}/disconnect")
async def disconnect_camera(camera_id: str):
    return await _camera(camera_id).disconnect()


@app.get("/api/v1/cameras/{camera_id}/state")
async def camera_state(camera_id: str):
    return await _camera(camera_id).get_state()


@app.get("/api/v1/cameras/{camera_id}/battery")
async def camera_battery(camera_id: str):
    return await _camera(camera_id).get_battery_state()


@app.post("/api/v1/cameras/{camera_id}/record/start")
async def camera_record_start(camera_id: str):
    return await _camera(camera_id).start_recording()


@app.post("/api/v1/cameras/{camera_id}/record/stop")
async def camera_record_stop(camera_id: str):
    return await _camera(camera_id).stop_recording()


@app.post("/api/v1/cameras/{camera_id}/stream/start")
async def camera_stream_start(camera_id: str):
    try:
        return await _camera(camera_id).start_stream()
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/api/v1/cameras/{camera_id}/stream/stop")
async def camera_stream_stop(camera_id: str):
    return await _camera(camera_id).stop_stream()


@app.get("/api/v1/cameras/{camera_id}/stream/status")
async def camera_stream_status(camera_id: str):
    return await _camera(camera_id).get_stream_status()


# ---------------------------------------------------------------------------
# Configuración de video: lectura real de la cámara y aplicación de
# cambios parciales (merge + validación + relectura del estado real).
# ---------------------------------------------------------------------------

@app.get("/api/v1/cameras/{camera_id}/settings/video")
async def camera_video_settings(camera_id: str):
    controller = _camera(camera_id)

    try:
        return await controller.get_video_settings()
    except Exception as exc:
        raise _settings_error(exc) from exc


@app.put("/api/v1/cameras/{camera_id}/settings/video")
async def camera_video_settings_update(
    camera_id: str,
    payload: VideoSettingsUpdate,
):
    controller = _camera(camera_id)

    updates = payload.model_dump(exclude_unset=True, exclude_none=True)

    try:
        return await controller.apply_video_settings(updates)
    except Exception as exc:
        raise _settings_error(exc) from exc


@app.post("/api/v1/cameras/{camera_id}/presets/stream")
async def camera_stream_preset(camera_id: str, request: Request):
    await _require_empty_body(request)
    try:
        return await _camera(camera_id).start_stream_with_preset()
    except Exception as exc:
        raise _settings_error(exc) from exc


@app.post("/api/v1/cameras/{camera_id}/presets/recording")
async def camera_recording_preset(camera_id: str, request: Request):
    await _require_empty_body(request)
    try:
        return await _camera(camera_id).apply_video_preset("recording")
    except Exception as exc:
        raise _settings_error(exc) from exc


@app.post("/api/v1/cameras/{camera_id}/presets/recording/4k120")
async def camera_recording_4k120_preset(camera_id: str, request: Request):
    await _require_empty_body(request)
    try:
        return await _camera(camera_id).apply_video_preset("recording/4k120")
    except Exception as exc:
        raise _settings_error(exc) from exc


# ---------------------------------------------------------------------------
# Media: listado, último archivo, metadata, borrado de un archivo y
# transferencia en streaming hacia la AGX.
# ---------------------------------------------------------------------------

@app.get("/api/v1/cameras/{camera_id}/media")
async def camera_media_list(
    camera_id: str,
    media_type: str = Query(default="all", alias="type"),
):
    controller = _camera(camera_id)

    try:
        return await controller.list_media_items(media_type=media_type)
    except Exception as exc:
        raise _media_error(exc) from exc


@app.get("/api/v1/cameras/{camera_id}/media/latest")
async def camera_media_latest(
    camera_id: str,
    media_type: str = Query(default="video", alias="type"),
):
    controller = _camera(camera_id)

    try:
        return await controller.get_latest_media_item(media_type=media_type)
    except Exception as exc:
        raise _media_error(exc) from exc


@app.get("/api/v1/cameras/{camera_id}/media/info")
async def camera_media_info(
    camera_id: str,
    path: str = Query(...),
):
    controller = _camera(camera_id)

    try:
        return await controller.get_media_info(path)
    except Exception as exc:
        raise _media_error(exc) from exc


@app.delete("/api/v1/cameras/{camera_id}/media")
async def camera_media_delete(
    camera_id: str,
    path: str = Query(...),
):
    """Borra UN archivo de la cámara. Nunca borra todo el contenido."""

    controller = _camera(camera_id)

    try:
        return await controller.delete_media_file(path)
    except Exception as exc:
        raise _media_error(exc) from exc


@app.post("/api/v1/cameras/{camera_id}/media/transfer")
async def camera_media_transfer(
    camera_id: str,
    payload: MediaTransferRequest,
):
    """Transfiere un archivo GoPro -> NX -> AGX sin almacenarlo en la NX."""

    controller = _camera(camera_id)

    try:
        return await controller.transfer_media_to_agx(
            camera_id=camera_id,
            camera_file=payload.path,
            created_at=payload.created_at,
        )
    except Exception as exc:
        raise _media_error(exc) from exc


@app.get("/api/v1/sensors/health")
async def sensors_health():
    return await sensor_bridge.health()


@app.websocket("/ws/cameras/{camera_id}/battery")
async def ws_camera_battery(websocket: WebSocket, camera_id: str):
    await websocket.accept()
    controller = registry.get(camera_id)

    try:
        while True:
            try:
                payload = await controller.get_battery_state()
            except Exception as exc:
                payload = {
                    "camera_id": camera_id,
                    "ok": False,
                    "error": type(exc).__name__,
                    "message": str(exc),
                }
            await websocket.send_json(payload)
            await asyncio.sleep(1.0)
    except WebSocketDisconnect:
        return


@app.websocket("/ws/batteries")
async def ws_batteries(websocket: WebSocket):
    await websocket.accept()

    try:
        while True:
            payload = await registry.get_battery_all()
            await websocket.send_json(payload)
            await asyncio.sleep(1.0)
    except WebSocketDisconnect:
        return


@app.websocket("/ws/sensors")
async def ws_sensors(websocket: WebSocket):
    """Proxy WebSocket Raspberry -> NX -> AGX."""
    await websocket.accept()

    try:
        async for payload in sensor_bridge.stream():
            await websocket.send_json(payload)
    except WebSocketDisconnect:
        return
