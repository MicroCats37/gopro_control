import asyncio
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from gopro_api import CameraRegistry

registry = CameraRegistry()


class VideoConfig(BaseModel):
    resolution: Literal["1080", "2.7k", "4k", "5.3k"] = "1080"
    fps: Literal[24, 30, 60, 120, 240] = 60
    lens: Literal["wide", "linear", "narrow", "superview"] = "wide"
    hypersmooth: Literal["off", "low", "high", "boost"] = "off"
    gps: bool = True


class DownloadRequest(BaseModel):
    camera_file: str
    local_name: str | None = None


class LatestDownloadRequest(BaseModel):
    media_type: Literal["video", "photo"] = "video"
    local_name: str | None = None


def camera_or_404(camera_id: str):
    try:
        return registry.get(camera_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def api_error(error: Exception):
    if isinstance(error, KeyError):
        return HTTPException(status_code=404, detail=str(error))
    if isinstance(error, ValueError):
        return HTTPException(status_code=400, detail=str(error))
    if isinstance(error, RuntimeError):
        return HTTPException(status_code=409, detail=str(error))
    return HTTPException(
        status_code=500,
        detail={"error": type(error).__name__, "message": str(error)},
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    print("=======================================")
    print(" Multi-GoPro Train Vision API")
    print(" Cameras:", ", ".join(registry.camera_ids()))
    print("=======================================")
    yield
    await registry.shutdown()


app = FastAPI(
    title="Multi-GoPro Jetson API",
    description=(
        "API modular para controlar, grabar y servir streaming de varias "
        "GoPro conectadas por USB a NVIDIA Jetson."
    ),
    version="4.0.0-dev",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health")
def health():
    return {
        "service": "multi-gopro-train-vision",
        "status": "ok",
        "configured_cameras": len(registry.camera_ids()),
        "enabled_cameras": len(registry.camera_ids(enabled_only=True)),
    }


# ---------------------------------------------------------------------------
# Registro / inventario
# ---------------------------------------------------------------------------
@app.get("/cameras")
def list_cameras():
    return {"cameras": registry.list()}


@app.get("/cameras/{camera_id}")
def camera_descriptor(camera_id: str):
    return camera_or_404(camera_id).descriptor()


# ---------------------------------------------------------------------------
# Conexión
# ---------------------------------------------------------------------------
@app.post("/cameras/connect")
async def connect_all():
    return await registry.connect_all()


@app.post("/cameras/disconnect")
async def disconnect_all():
    return await registry.disconnect_all()


@app.post("/cameras/{camera_id}/connect")
async def connect_camera(camera_id: str):
    try:
        return await camera_or_404(camera_id).connect()
    except HTTPException:
        raise
    except Exception as error:
        raise api_error(error)


@app.post("/cameras/{camera_id}/disconnect")
async def disconnect_camera(camera_id: str):
    try:
        return await camera_or_404(camera_id).disconnect()
    except HTTPException:
        raise
    except Exception as error:
        raise api_error(error)


# ---------------------------------------------------------------------------
# Estado / batería
# ---------------------------------------------------------------------------
@app.get("/cameras/state")
async def state_all():
    return await registry.get_state_all()


@app.get("/cameras/{camera_id}/state")
async def camera_state(camera_id: str):
    try:
        return await camera_or_404(camera_id).get_state()
    except HTTPException:
        raise
    except Exception as error:
        raise api_error(error)


@app.get("/cameras/{camera_id}/battery")
async def camera_battery(camera_id: str):
    try:
        return await camera_or_404(camera_id).get_battery_state()
    except HTTPException:
        raise
    except Exception as error:
        raise api_error(error)


@app.websocket("/ws/cameras/{camera_id}/battery")
async def battery_websocket(websocket: WebSocket, camera_id: str, interval: float = 2.0):
    await websocket.accept()

    try:
        controller = registry.get(camera_id)
    except KeyError as error:
        await websocket.send_json({"ok": False, "error": str(error)})
        await websocket.close(code=1008)
        return

    interval = max(0.5, min(float(interval), 30.0))

    try:
        while True:
            try:
                data = await controller.get_battery_state()
                await websocket.send_json({"ok": True, "data": data})
            except Exception as error:
                await websocket.send_json(
                    {
                        "ok": False,
                        "camera_id": camera_id,
                        "error": type(error).__name__,
                        "message": str(error),
                    }
                )
            await asyncio.sleep(interval)
    except WebSocketDisconnect:
        return


@app.websocket("/ws/batteries")
async def batteries_websocket(websocket: WebSocket, interval: float = 2.0):
    """Telemetría periódica de batería de todas las cámaras habilitadas."""
    await websocket.accept()
    interval = max(0.5, min(float(interval), 30.0))

    try:
        while True:
            data = await registry.get_battery_all()
            await websocket.send_json({"ok": True, "cameras": data})
            await asyncio.sleep(interval)
    except WebSocketDisconnect:
        return


# ---------------------------------------------------------------------------
# Configuración de video
# ---------------------------------------------------------------------------
@app.get("/cameras/{camera_id}/config/video")
async def current_video_config(camera_id: str):
    try:
        return await camera_or_404(camera_id).get_current_video_config()
    except HTTPException:
        raise
    except Exception as error:
        raise api_error(error)


@app.post("/cameras/{camera_id}/config/video")
async def configure_video(camera_id: str, config: VideoConfig):
    try:
        return await camera_or_404(camera_id).configure_video(
            resolution=config.resolution,
            fps=config.fps,
            lens=config.lens,
            hypersmooth=config.hypersmooth,
            gps=config.gps,
        )
    except HTTPException:
        raise
    except Exception as error:
        raise api_error(error)


# ---------------------------------------------------------------------------
# Grabación
# ---------------------------------------------------------------------------
@app.post("/cameras/record/start")
async def start_recording_all():
    return await registry.start_recording_all()


@app.post("/cameras/record/stop")
async def stop_recording_all():
    return await registry.stop_recording_all()


@app.post("/cameras/{camera_id}/record/start")
async def start_recording(camera_id: str):
    try:
        result = await camera_or_404(camera_id).start_recording()
        return {"camera_id": camera_id, **result}
    except HTTPException:
        raise
    except Exception as error:
        raise api_error(error)


@app.post("/cameras/{camera_id}/record/stop")
async def stop_recording(camera_id: str):
    try:
        result = await camera_or_404(camera_id).stop_recording()
        return {"camera_id": camera_id, **result}
    except HTTPException:
        raise
    except Exception as error:
        raise api_error(error)


# ---------------------------------------------------------------------------
# Streaming
# ---------------------------------------------------------------------------
@app.post("/cameras/{camera_id}/stream/start")
async def start_stream(camera_id: str):
    try:
        return await camera_or_404(camera_id).start_stream()
    except HTTPException:
        raise
    except Exception as error:
        raise api_error(error)


@app.post("/cameras/{camera_id}/stream/stop")
async def stop_stream(camera_id: str):
    try:
        return await camera_or_404(camera_id).stop_stream()
    except HTTPException:
        raise
    except Exception as error:
        raise api_error(error)


@app.get("/cameras/{camera_id}/stream/status")
async def stream_status(camera_id: str):
    try:
        return await camera_or_404(camera_id).get_stream_status()
    except HTTPException:
        raise
    except Exception as error:
        raise api_error(error)


# ---------------------------------------------------------------------------
# Media / descargas
# ---------------------------------------------------------------------------
@app.get("/cameras/{camera_id}/media")
async def media_list(
    camera_id: str,
    media_type: Literal["all", "video", "photo"] = "all",
):
    try:
        return await camera_or_404(camera_id).list_media(media_type=media_type)
    except HTTPException:
        raise
    except Exception as error:
        raise api_error(error)


@app.get("/cameras/{camera_id}/media/latest")
async def latest_media(
    camera_id: str,
    media_type: Literal["video", "photo"] = "video",
):
    try:
        return await camera_or_404(camera_id).get_latest_media(media_type=media_type)
    except HTTPException:
        raise
    except Exception as error:
        raise api_error(error)


@app.post("/cameras/{camera_id}/media/download")
async def download_media(camera_id: str, request: DownloadRequest):
    try:
        return await camera_or_404(camera_id).download_media(
            camera_file=request.camera_file,
            local_name=request.local_name,
        )
    except HTTPException:
        raise
    except Exception as error:
        raise api_error(error)


@app.post("/cameras/{camera_id}/media/download/latest")
async def download_latest(camera_id: str, request: LatestDownloadRequest):
    try:
        return await camera_or_404(camera_id).download_latest_media(
            media_type=request.media_type,
            local_name=request.local_name,
        )
    except HTTPException:
        raise
    except Exception as error:
        raise api_error(error)


@app.post("/cameras/{camera_id}/gpmf/download")
async def download_gpmf(camera_id: str, request: DownloadRequest):
    try:
        return await camera_or_404(camera_id).download_gpmf(request.camera_file)
    except HTTPException:
        raise
    except Exception as error:
        raise api_error(error)
