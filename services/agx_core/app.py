from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
import httpx

from services.agx_core.nx_client import NXGatewayClient

nx = NXGatewayClient()

app = FastAPI(
    title="AGX Core API",
    version="0.1.0",
    description=(
        "API central del sistema. El frontend debe consumir esta API; "
        "la AGX orquesta la NX, MediaMTX, IA, almacenamiento y fusión futura."
    ),
)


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
# Sensores: por ahora la AGX consulta y retransmite lo que la NX recibe
# de la Raspberry. La fusión temporal se implementará posteriormente aquí.
# ---------------------------------------------------------------------------

@app.get("/api/v1/sensors/health")
async def sensors_health():
    return await _proxy("GET", "/api/v1/sensors/health")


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
