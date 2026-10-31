import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect

from gopro_api import CameraRegistry
from services.nx_gateway.sensor_bridge import RaspberrySensorBridge

registry = CameraRegistry()
sensor_bridge = RaspberrySensorBridge()


def _camera(camera_id: str):
    try:
        return registry.get(camera_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield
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
