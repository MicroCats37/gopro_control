import asyncio
import datetime
import os
from typing import Any

from open_gopro import WiredGoPro
from open_gopro.models import constants
from open_gopro.models.constants.statuses import StatusId

from gopro_manager import GoProManager


OPERATION_CONNECT_ATTEMPTS = 3
OPERATION_CONNECT_RETRY_DELAY_S = 0.75


class CameraController(GoProManager):
    """Controlador de una única GoPro identificado por camera_id y serial.

    Hereda las capacidades ya validadas del GoProManager original
    (configuración, grabación, media y streaming), pero elimina la
    suposición de que solo existe una cámara en el sistema.

    En la arquitectura distribuida la NX recibe el preview de la GoPro y
    publica RTSP hacia MediaMTX ejecutándose en la AGX Orin.
    """

    def __init__(self, camera_id: str, config: dict[str, Any]):
        super().__init__()

        self.camera_id = camera_id
        self.enabled = bool(config.get("enabled", True))
        self.model = config.get("model", "GoPro")
        self.driver = config.get("driver", "open_gopro")
        self.serial = config.get("serial")
        self.full_serial = config.get("full_serial")
        self.firmware = config.get("firmware")
        self.role = config.get("role", "record")
        self.notes = config.get("notes")

        stream = config.get("stream", {})
        self.stream_udp_port = int(stream.get("udp_port", 8554))
        # IP local de la interfaz USB de esta cámara. Cada GoPro tiene la
        # suya, así cada preview entra por su propia interfaz y no se mezclan.
        self.local_ip = stream.get("local_ip") or stream.get("usb_host_ip")
        self.mediamtx_path = stream.get("mediamtx_path", f"gopro_{camera_id}")

        # MediaMTX vive en la AGX. Estas variables permiten cambiar IP sin
        # tocar el código cuando se configure la red definitiva del tren.
        rtsp_base = os.getenv("AGX_MEDIAMTX_RTSP_BASE", "rtsp://10.42.0.1:8554").rstrip("/")
        self.mediamtx_api_url = os.getenv(
            "AGX_MEDIAMTX_API_URL",
            "http://10.42.0.1:9997",
        ).rstrip("/")
        self.stream_rtsp_url = f"{rtsp_base}/{self.mediamtx_path}"

        if self.enabled and not self.serial:
            raise ValueError(
                f"{camera_id}: una cámara habilitada debe tener serial configurado"
            )

    def descriptor(self) -> dict[str, Any]:
        return {
            "camera_id": self.camera_id,
            "enabled": self.enabled,
            "model": self.model,
            "driver": self.driver,
            "serial": self.serial,
            "full_serial": self.full_serial,
            "firmware": self.firmware,
            "role": self.role,
            "connected": bool(self.gopro is not None and self.gopro.is_open),
            "ip": self.camera_ip,
            "recording": self.recording,
            "streaming": self.streaming,
            "stream": {
                "udp_port": self.stream_udp_port,
                "local_ip": self.local_ip,
                "mediamtx_path": self.mediamtx_path,
                "rtsp_publish": self.stream_rtsp_url,
                "mediamtx_api": self.mediamtx_api_url,
                "webrtc_path": f"/{self.mediamtx_path}/",
                "whep_path": f"/{self.mediamtx_path}/whep",
            },
            "notes": self.notes,
        }

    async def ensure_clock(self, max_skew_seconds: float = 60.0) -> dict:
        """Comprueba el reloj de la GoPro bajo el lock de la cámara.

        La comprobación periódica la hace el servicio de la NX: la cámara
        puede perder la hora después de haberla conectado, así que ajustar
        el reloj solo al conectar no basta.
        """

        async with self.lock:
            return await super().ensure_clock(
                max_skew_seconds=max_skew_seconds
            )

    async def _new_wired_gopro(self) -> WiredGoPro:
        if not self.enabled:
            raise RuntimeError(f"{self.camera_id}: cámara deshabilitada")
        if not self.serial:
            raise RuntimeError(f"{self.camera_id}: serial no configurado")

        gopro = WiredGoPro(serial=str(self.serial))
        await gopro.open()
        return gopro

    async def connect(self):
        async with self.lock:
            if not self.enabled:
                raise RuntimeError(f"{self.camera_id}: cámara deshabilitada")

            if self.gopro is not None and self.gopro.is_open:
                return {
                    "camera_id": self.camera_id,
                    "connected": True,
                    "ip": self.camera_ip,
                    "serial": self.serial,
                    "message": "GoPro ya estaba conectada",
                }

            try:
                self.gopro = await self._new_wired_gopro()
                self.camera_ip = str(self.gopro.ip_address)
                await self._sync_camera_clock()

                return {
                    "camera_id": self.camera_id,
                    "connected": True,
                    "ip": self.camera_ip,
                    "serial": self.serial,
                    "message": "GoPro conectada correctamente",
                }
            except Exception:
                if self.gopro is not None:
                    try:
                        await self.gopro.close()
                    except Exception:
                        pass
                self.gopro = None
                raise

    async def _reconnect_control_unlocked(self):
        """Reconstruye WiredGoPro manteniendo el serial de esta cámara."""
        if self.gopro is not None:
            try:
                await self.gopro.close()
            except Exception:
                pass

        self.gopro = None
        await asyncio.sleep(0.75)
        self.gopro = await self._new_wired_gopro()
        self.camera_ip = str(self.gopro.ip_address)
        self.recording = False
    async def _restore_control_unlocked(self, restore: bool) -> bool:
        """Restaura CONTROL después de MEDIA sobre la misma cámara física.

        El ciclo CONTROL -> MEDIA -> CONTROL deja la HERO10 con el
        control USB en un estado inconsistente: las consultas de estado
        siguen respondiendo, pero el shutter (start/stop de grabación)
        devuelve ErrorCode.ERROR. Reactivar el control por USB con el
        ciclo disable -> enable y reenviar la información de cliente
        deja la cámara en un estado operable.

        Sin esta recuperación, cualquier operación de media deja la
        cámara inutilizable para grabar hasta que se repita el ciclo.
        """

        if not restore:
            return False

        self.gopro = await self._new_wired_gopro()
        self.camera_ip = str(self.gopro.ip_address)
        await asyncio.sleep(0.5)

        if not await self._reset_usb_control_unlocked():
            # El control por USB no quedó operativo: reconstruimos la
            # sesión de control y reintentamos el reset.
            await self._reconnect_control_unlocked()
            await asyncio.sleep(0.5)
            await self._reset_usb_control_unlocked()

        return True

    async def _reset_usb_control_unlocked(self) -> bool:
        """Reinicia el control USB de la GoPro.

        Devuelve True si la sesión de control sigue respondiendo.
        """

        try:
            await self.gopro.http_command.wired_usb_control(
                control=constants.Toggle.DISABLE
            )
            await asyncio.sleep(0.3)

            await self.gopro.http_command.wired_usb_control(
                control=constants.Toggle.ENABLE
            )
            await asyncio.sleep(0.3)

            await self.gopro.http_command.set_third_party_client_info()
            await asyncio.sleep(0.3)

            response = await self.gopro.http_command.get_camera_state()

            return bool(response.ok)

        except Exception as error:
            print(
                f"[{self.camera_id}] Aviso: no se pudo reiniciar el "
                f"control USB de la GoPro: {error!r}"
            )
            return False

    async def get_state(self):
        state = await super().get_state()
        return {
            "camera_id": self.camera_id,
            "serial": self.serial,
            **state,
            "streaming": self.streaming,
        }

    async def get_battery_state(self) -> dict[str, Any]:
        """Lee telemetría de batería directamente desde la GoPro."""
        async with self.lock:
            self._check_connection()

            response = await self.gopro.http_command.get_camera_state()
            if not response.ok:
                raise RuntimeError(
                    f"{self.camera_id}: no se pudo leer batería: {response.status}"
                )

            state = response.data or {}
            battery_bars = state.get(StatusId.INTERNAL_BATTERY_BARS)
            battery_bars_name = getattr(battery_bars, "name", None)

            return {
                "camera_id": self.camera_id,
                "serial": self.serial,
                "connected": True,
                "ip": self.camera_ip,
                "battery_present": bool(state.get(StatusId.BATTERY_PRESENT, False)),
                "battery_percent": state.get(StatusId.INTERNAL_BATTERY_PERCENTAGE),
                "battery_bars": self._format_value(battery_bars),
                "charging": battery_bars_name == "CHARGING",
                "overheating": bool(state.get(StatusId.OVERHEATING, False)),
                "recording": bool(state.get(StatusId.ENCODING, False)),
                "ready": bool(state.get(StatusId.READY, False)),
                "usb_connected": bool(state.get(StatusId.USB_CONNECTED, False)),
                "status": str(response.status),
                "timestamp": self._timestamp(),
            }

    async def _connect_for_operation(self) -> dict[str, int | bool]:
        """Conecta bajo demanda con reintentos limitados para recuperación USB."""
        if self.gopro is not None and self.gopro.is_open:
            return {"connection_established": False, "connection_attempts": 0}

        last_error = None
        for attempt in range(1, OPERATION_CONNECT_ATTEMPTS + 1):
            try:
                await self.connect()
                return {
                    "connection_established": True,
                    "connection_attempts": attempt,
                }
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last_error = exc
                if attempt < OPERATION_CONNECT_ATTEMPTS:
                    await asyncio.sleep(OPERATION_CONNECT_RETRY_DELAY_S)

        raise RuntimeError(
            f"{self.camera_id}: no se pudo conectar la GoPro tras "
            f"{OPERATION_CONNECT_ATTEMPTS} intentos: {last_error}"
        ) from last_error

    async def start_recording(self):
        connection = await self._connect_for_operation()
        result = await super().start_recording()
        if isinstance(result, dict):
            result.update(connection)
        return result

    async def stop_recording(self):
        """Stops the physical shutter even when the NX service restarted.

        A service restart clears the in-memory ``recording`` flag while the
        GoPro can still be encoding. Re-read the physical status before
        delegating to the validated shutter-stop implementation.
        """
        connection = await self._connect_for_operation()

        if not self.recording:
            response = await self.gopro.http_command.get_camera_state()
            if not response.ok:
                raise RuntimeError(
                    f"{self.camera_id}: no se pudo leer el estado de grabación: "
                    f"{response.status}"
                )
            self.recording = bool((response.data or {}).get(StatusId.ENCODING, False))

        result = await super().stop_recording()
        if isinstance(result, dict):
            result["camera_id"] = self.camera_id
            result["serial"] = self.serial
            result.update(connection)
        return result

    async def start_stream(self):
        connection = await self._connect_for_operation()
        result = await super().start_stream()
        if isinstance(result, dict):
            result["camera_id"] = self.camera_id
            result["serial"] = self.serial
            result.update(connection)
            result.setdefault("mediamtx", {})
            result["mediamtx"].update(
                {
                    "path": self.mediamtx_path,
                    "rtsp_publish": self.stream_rtsp_url,
                    "mediamtx_api": self.mediamtx_api_url,
                    "webrtc_path": f"/{self.mediamtx_path}/",
                    "whep_path": f"/{self.mediamtx_path}/whep",
                }
            )
        return result

    async def apply_video_preset(self, preset: str) -> dict:
        connection = await self._connect_for_operation()
        result = await super().apply_video_preset(preset)
        if isinstance(result, dict):
            result.update(connection)
        return result

    async def start_stream_with_preset(self) -> dict:
        """Prepara el perfil de stream y arranca el preview en una operación."""
        preset = await self.apply_video_preset("stream")
        stream = await self.start_stream()
        if isinstance(stream, dict):
            stream["preset"] = preset
            stream["connection_established"] = preset["connection_established"]
            stream["connection_attempts"] = preset["connection_attempts"]
        return stream

    async def stop_stream(self):
        result = await super().stop_stream()
        if isinstance(result, dict):
            result["camera_id"] = self.camera_id
            result["serial"] = self.serial
        return result

    async def get_stream_status(self):
        async with self.lock:
            ffmpeg_running = (
                self.ffmpeg_process is not None
                and self.ffmpeg_process.returncode is None
            )

            # "streaming" solo es cierto si FFmpeg sigue vivo:
            # si el proceso muere, el estado anterior queda obsoleto.
            streaming = bool(self.streaming and ffmpeg_running)

            return {
                "camera_id": self.camera_id,
                "serial": self.serial,
                "streaming": streaming,
                "ffmpeg_running": ffmpeg_running,
                "udp_port": self.stream_udp_port,
                "local_ip": self.local_ip,
                "mediamtx_path": self.mediamtx_path,
                "rtsp_publish": self.stream_rtsp_url,
                "mediamtx_api": self.mediamtx_api_url,
                "webrtc_path": f"/{self.mediamtx_path}/",
                "whep_path": f"/{self.mediamtx_path}/whep",
            }
