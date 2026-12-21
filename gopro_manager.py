import asyncio
import hashlib
import os
import re
import shutil
import time
import httpx
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from urllib.parse import quote

from open_gopro import WiredGoPro
from open_gopro.models import constants, proto

from open_gopro.models.constants.settings import (
    SettingId,
    VideoResolution,
    FramesPerSecond,
    VideoLens,
    Hypersmooth,
    VideoPerformanceMode,
    Gps,
)

from open_gopro.models.constants.statuses import StatusId

BASE_DIR = Path(__file__).resolve().parent

DATA_DIR = BASE_DIR / "data"
MEDIA_DIR = DATA_DIR / "media"
GPMF_DIR = DATA_DIR / "gpmf"

# =====================================================
# NORMALIZACIÓN DE AJUSTES DE VIDEO
# =====================================================
#
# La GoPro expone sus ajustes con identificadores numéricos (SettingId)
# y valores enumerados (VideoResolution, FramesPerSecond, ...). La API
# pública necesita nombres legibles y estables, y además necesita poder
# reenviar esos mismos valores a configure_video() sin ambigüedad.

# Nombre del enum de Open GoPro -> token canónico accepted por
# configure_video().
VIDEO_RESOLUTION_TOKENS = {
    "NUM_1080": "1080",
    "NUM_2_7K": "2.7k",
    "NUM_4K": "4k",
    "NUM_5K": "5k",
    "NUM_5_3K": "5.3k",
    "NUM_4K_4_3": "4k_4_3",
    "NUM_2_7K_4_3": "2.7k_4_3",
    "NUM_5_3K_4_3": "5.3k_4_3",
    "NUM_5K_4_3": "5k_4_3",
    "NUM_1440": "1440",
    "NUM_720": "720",
    "NUM_5_6K": "5.6k",
    "NUM_8K": "8k",
    "NUM_4K_8_7": "4k_8_7",
    "NUM_5_3K_8_7": "5.3k_8_7",
    "NUM_4K_21_9": "4k_21_9",
    "NUM_5_3K_21_9": "5.3k_21_9",
    "NUM_4K_1_1": "4k_1_1",
    "NUM_900": "900",
    "NUM_4K_SPH": "4k_sph",
}

# Path relativo dentro del namespace DCIM de la GoPro.
# Solo se admiten caracteres seguros: nada de espacios, barras
# invertidas ni rutas absolutas.
MEDIA_PATH_PATTERN = re.compile(r"^[A-Za-z0-9._\-/]+$")

# Base de la API Core en la AGX. La NX solo la usa para transferir
# media; no debe convertirse en un almacén de vídeo.
DEFAULT_AGX_CORE_BASE = "http://10.42.0.1:8000"


class PresetRejectedError(RuntimeError):
    """Error de un preset que conserva la evidencia devuelta por la GoPro."""

    def __init__(
        self,
        preset: str,
        setting: str,
        *,
        supported_options: list | None = None,
        reason: str | None = None,
    ):
        self.detail = {
            "error": "preset_rejected",
            "preset": preset,
            "setting": setting,
        }
        if supported_options is not None:
            self.detail["supported_options"] = supported_options
        if reason:
            self.detail["reason"] = reason
        message = f'Preset "{preset}" rechazado para {setting}'
        if reason:
            message = f"{message}: {reason}"
        super().__init__(message)


def _raw_setting_name(value):
    """Nombre del enum de Open GoPro dentro de un valor crudo."""
    if value is None:
        return None
    if isinstance(value, dict):
        return value.get("name")
    if isinstance(value, Enum):
        return value.name
    if isinstance(value, str):
        return value
    return None


def _raw_setting_value(value):
    """Valor numérico/crudo de un ajuste de la GoPro."""
    if isinstance(value, dict):
        return value.get("value")
    if isinstance(value, Enum):
        return value.value
    return value


def _resolution_token(name):
    """Nombre del enum de resolución -> token canónico ('4k', '2.7k')."""
    if not name:
        return None
    if name in VIDEO_RESOLUTION_TOKENS:
        return VIDEO_RESOLUTION_TOKENS[name]
    token = name.removeprefix("NUM_").lower()
    match = re.fullmatch(r"(\d+)_(\d+)k", token)
    if match:
        return f"{match.group(1)}.{match.group(2)}k"
    return token


def _resolution_display(token):
    """Token canónico -> forma legible ('4k' -> '4K', '2.7k' -> '2.7K')."""
    if token and token.endswith("k"):
        return token[:-1] + "K"
    return token


def _fps_value(name):
    """Nombre del enum de FPS ('NUM_120_0') -> 120."""
    if not name:
        return None
    token = name.removeprefix("NUM_")
    head = token.split("_")[0]
    try:
        return int(head)
    except ValueError:
        return None


def _bool_value(value):
    """Convierte un ajuste booleano de la GoPro a bool o None."""
    raw = _raw_setting_value(value)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    truthy = {"ON", "TRUE", "1", "ENABLE", "ENABLED"}
    if isinstance(raw, str):
        return raw.strip().upper() in truthy
    name = _raw_setting_name(value)
    if name:
        return name.strip().upper() in truthy
    return None


def _epoch_to_iso(value):
    """Epoch en segundos -> ISO-8601 UTC (o None si no es válido)."""
    try:
        return datetime.fromtimestamp(
            int(value),
            tz=timezone.utc,
        ).isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _to_int(value):
    """Convierte a int tolerando strings numéricos (o None)."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _to_float(value):
    """Convierte a float tolerando strings numéricos (o None)."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class GoProManager:

    def __init__(self):
        self.gopro: WiredGoPro | None = None
        self.camera_ip: str | None = None
        
        self.lock = asyncio.Lock()

        self.recording = False
        # Última configuración solicitada
        self.video_config = None
        
        self.streaming = False
        self.ffmpeg_process = None
        
        self.mediamtx_api_url = "http://127.0.0.1:9997"
        self.mediamtx_path = "gopro"

        self.stream_udp_port = 8554
        self.stream_rtsp_url = "rtsp://127.0.0.1:8554/gopro"

        # IP local de la interfaz USB a la que está conectada esta cámara.
        # Si es None, FFmpeg escucha en la wildcard (0.0.0.0).
        self.local_ip = None
        
        MEDIA_DIR.mkdir(parents=True, exist_ok=True)
        GPMF_DIR.mkdir(parents=True, exist_ok=True)
        
    # =====================================================
    # UTILIDADES
    # =====================================================

    def _check_connection(self):

        if self.gopro is None or not self.gopro.is_open:
            raise RuntimeError("La GoPro no está conectada")
        
    # =====================================================
    # UTILIDADES HTTP
    # =====================================================
    # sirve para obtener la URL base de la cámara, que es http://IP:8080, donde IP es la dirección IP de la GoPro. 
    # Si no se conoce la IP, lanza un error.    
    def _camera_base_url(self):
        if self.camera_ip is None:
            raise RuntimeError(
                "No se conoce todavía la IP de la GoPro. "
                "Conecta la cámara al menos una vez."
            )
        return f"http://{self.camera_ip}:8080"

    @staticmethod
    def _timestamp():
        return {
            "utc": datetime.now(timezone.utc).isoformat(),
            "unix_ns": time.time_ns(),
            "monotonic_ns": time.monotonic_ns(),
        }
        
    @staticmethod
    def _format_value(value):
        """
        Convierte enums de Open GoPro en JSON legible.
        """

        if value is None:
            return None

        if isinstance(value, Enum):
            return {
                "name": value.name,
                "value": value.value
            }

        return value

    # =====================================================
    # CONFIGURACIÓN REAL DE LA CÁMARA
    # =====================================================
    async def get_current_video_config(self):

        async with self.lock:

            self._check_connection()

            response = (
                await self.gopro.http_command.get_camera_state()
            )

            if not response.ok:
                raise RuntimeError(
                    f"No se pudo leer estado: {response.status}"
                )

            state = response.data or {}

            return {
                "ok": True,

                "video": {
                    "resolution": self._format_value(
                        state.get(SettingId.VIDEO_RESOLUTION)
                    ),

                    "fps": self._format_value(
                        state.get(SettingId.FRAMES_PER_SECOND)
                    ),

                    "lens": self._format_value(
                        state.get(SettingId.VIDEO_LENS)
                    ),

                    "hypersmooth": self._format_value(
                        state.get(SettingId.HYPERSMOOTH)
                    ),

                    "gps": self._format_value(
                        state.get(SettingId.GPS)
                    ),

                    "aspect_ratio": self._format_value(
                        state.get(SettingId.VIDEO_ASPECT_RATIO)
                    ),
                },

                "status": {
                    "encoding": self._format_value(
                        state.get(StatusId.ENCODING)
                    ),

                    "gps_lock": self._format_value(
                        state.get(StatusId.GPS_LOCK)
                    ),

                    "video_duration": self._format_value(
                        state.get(StatusId.VIDEO_ENCODING_DURATION)
                    ),
                }
            }

    # =====================================================
    # CONECTAR
    # =====================================================

    async def connect(self):

        async with self.lock:
            if self.gopro is not None and self.gopro.is_open:
                return {
                    "connected": True,
                    "ip": self.camera_ip,
                    "message": "GoPro ya estaba conectada"
                }

            try:
                self.gopro = WiredGoPro()
                await self.gopro.open()

                self.camera_ip = str(self.gopro.ip_address)

                return {
                    "connected": True,
                    "ip": self.camera_ip,
                    "message": "GoPro conectada correctamente"
                }

            except Exception:
                if self.gopro is not None:
                    try:
                        await self.gopro.close()
                    except Exception:
                        pass
                self.gopro = None
                raise

    # =====================================================
    # DESCONECTAR
    # =====================================================

    async def disconnect(self):

        async with self.lock:
            if self.gopro is None:
                return {
                    "connected": False,
                    "message": "No había GoPro conectada"
                }

            try:
                await self.gopro.close()

            finally:
                self.gopro = None
                self.recording = False

            return {
                "connected": False,
                "message": "GoPro desconectada"
            }

    # =====================================================
    # ESTADO
    # =====================================================
    # este metodo devuelve el estado real de la cámara, no lo que cree el servicio 
    # lo hace para poder sincronizar el estado del servicio con el de la cámara
    # internamente el servicio mantiene una variable booleana que indica si la cámara está grabando o no, pero esto puede no reflejar la realidad si por ejemplo se reinicia la cámara o se desconecta y conecta nuevamente, para solucionarlo se implementa este método que consulta directamente a la cámara y devuelve su estado real, de esta manera el servicio puede actualizar su variable interna y reflejar el estado correcto de la cámara
    # los estado que retorna son: connected, ip, ok, status, recording, gps_lock, video_duration_s, video_config_requested  
    # entonces este método permite obtener el estado real de la cámara y sincronizarlo con el servicio
    # como sincronizarlo con el servicio? bueno, el servicio tiene una variable booleana llamada recording que indica si la cámara está grabando o no, entonces cuando se llama a este método se obtiene el estado real de la cámara y se actualiza la variable recording del servicio con el valor real de la cámara, de esta manera el servicio siempre tendrá el estado correcto de la cámara y podrá reflejarlo en sus respuestas a los clientes
    # solo cuando se llama a este método se actualiza la variable recording del servicio, entonces si la cámara está grabando y el servicio cree que no lo está, al llamar a este método se actualizará la variable recording del servicio a True, y viceversa
    async def get_state(self):

        async with self.lock:

            self._check_connection()

            response = (
                await self.gopro.http_command.get_camera_state()
            )

            if not response.ok:
                raise RuntimeError(
                    f"No se pudo obtener estado: {response.status}"
                )

            state = response.data or {}

            encoding = state.get(
                StatusId.ENCODING,
                False
            )

            gps_lock = state.get(
                StatusId.GPS_LOCK,
                False
            )

            video_duration = state.get(
                StatusId.VIDEO_ENCODING_DURATION,
                0
            )

            # Sincronizamos nuestra variable local
            # con lo que dice realmente la GoPro.
            self.recording = bool(encoding)

            return {
                "connected": True,
                "ip": self.camera_ip,

                "ok": response.ok,
                "status": str(response.status),

                "recording": bool(encoding),
                "gps_lock": bool(gps_lock),

                "video_duration_s": video_duration,

                "video_config_requested": self.video_config,
            }

    # =====================================================
    # CONFIGURAR VIDEO
    # =====================================================

    async def configure_video(
        self,
        resolution: str,
        fps: int,
        lens: str,
        hypersmooth: str,
        gps: bool,
        only: set[str] | None = None,
        write_order: tuple[str, ...] | None = None,
        preset_name: str | None = None,
    ):
        """Aplica la configuración de video en la GoPro.

        `only` permite limitar la escritura a un subconjunto de
        ajustes ('resolution', 'fps', 'lens', 'hypersmooth', 'gps').
        Por defecto (None) se escriben todos, que es el
        comportamiento histórico de este método.
        """

        async with self.lock:

            self._check_connection()

            if self.recording:
                raise RuntimeError(
                    "No se puede cambiar la configuración mientras graba"
                )

            def _applies(field: str) -> bool:
                return only is None or field in only

            # -------------------------------------------------
            # TABLAS DE CONVERSIÓN
            # -------------------------------------------------

            resolutions = {
                "1080": VideoResolution.NUM_1080,
                "2.7k": VideoResolution.NUM_2_7K,
                "4k": VideoResolution.NUM_4K,
                "5k": VideoResolution.NUM_5K,
                "5.3k": VideoResolution.NUM_5_3K,
            }

            frame_rates = {
                24: FramesPerSecond.NUM_24_0,
                30: FramesPerSecond.NUM_30_0,
                60: FramesPerSecond.NUM_60_0,
                120: FramesPerSecond.NUM_120_0,
                240: FramesPerSecond.NUM_240_0,
            }

            lenses = {
                "wide": VideoLens.WIDE,
                "linear": VideoLens.LINEAR,
                "narrow": VideoLens.NARROW,
                "superview": VideoLens.SUPERVIEW,
            }

            hypersmooth_modes = {
                "off": Hypersmooth.OFF,
                "low": Hypersmooth.LOW,
                "high": Hypersmooth.HIGH,
                "boost": Hypersmooth.BOOST,
                "standard": Hypersmooth.STANDARD,
                "auto_boost": Hypersmooth.AUTO_BOOST,
            }

            # -------------------------------------------------
            # VALIDACIÓN LOCAL
            # -------------------------------------------------
            #
            # Solo se validan los ajustes que realmente se van a
            # escribir. Con `only` restringido, el resto de campos
            # puede venir sin valor de la cámara.

            if _applies("resolution"):

                resolution = resolution.lower()

                if resolution not in resolutions:
                    raise ValueError(
                        f"Resolución no soportada por API: {resolution}"
                    )

            if _applies("fps"):

                if fps not in frame_rates:
                    raise ValueError(
                        f"FPS no soportado por API: {fps}"
                    )

            if _applies("lens"):

                lens = lens.lower()

                if lens not in lenses:
                    raise ValueError(
                        f"Lente no válido: {lens}"
                    )

            if _applies("hypersmooth"):

                hypersmooth = hypersmooth.lower()

                if hypersmooth not in hypersmooth_modes:
                    raise ValueError(
                        f"HyperSmooth no válido: {hypersmooth}"
                    )

            # =================================================
            # PONER CÁMARA EN VIDEO
            # =================================================

            preset = (
                await self.gopro.http_command.load_preset_group(
                    group=proto.EnumPresetGroup.PRESET_GROUP_ID_VIDEO
                )
            )

            if not preset.ok:
                raise RuntimeError(
                    f"No se pudo activar VIDEO: {preset.status}"
                )

            await asyncio.sleep(1)

            resultados = {}

            async def write_setting(field, label, setter, value):
                response = await setter(value)
                resultados[field] = str(response.status)
                if not response.ok:
                    data = getattr(response, "data", None)
                    if hasattr(data, "model_dump"):
                        data = data.model_dump()
                    supported_options = (
                        data.get("supported_options")
                        if isinstance(data, dict)
                        else None
                    )
                    if preset_name:
                        raise PresetRejectedError(
                            preset_name,
                            field,
                            supported_options=supported_options,
                        )
                    raise RuntimeError(
                        f"Error configurando {label}: {response.status}"
                    )
                await asyncio.sleep(0.5)

            operations = {
                "resolution": lambda: write_setting(
                    "resolution",
                    "resolución",
                    self.gopro.http_setting.video_resolution.set,
                    resolutions[resolution],
                ),
                "fps": lambda: write_setting(
                    "fps",
                    "FPS",
                    self.gopro.http_setting.frames_per_second.set,
                    frame_rates[fps],
                ),
                "lens": lambda: write_setting(
                    "lens",
                    "lente",
                    self.gopro.http_setting.video_lens.set,
                    lenses[lens],
                ),
                "hypersmooth": lambda: write_setting(
                    "hypersmooth",
                    "HyperSmooth",
                    self.gopro.http_setting.hypersmooth.set,
                    hypersmooth_modes[hypersmooth],
                ),
                "gps": lambda: write_setting(
                    "gps",
                    "GPS",
                    self.gopro.http_setting.gps.set,
                    Gps.ON if gps else Gps.OFF,
                ),
            }
            order = write_order or (
                "resolution", "fps", "lens", "hypersmooth", "gps"
            )
            if set(order) != set(operations) or len(order) != len(operations):
                raise ValueError("Orden de escritura de video inválido")
            for field in order:
                if _applies(field):
                    await operations[field]()

            # Configuración almacenada localmente
            self.video_config = {
                "resolution": resolution,
                "fps": fps,
                "lens": lens,
                "hypersmooth": hypersmooth,
                "gps": gps,
            }

            return {
                "ok": True,
                "message": "Configuración aplicada",
                "config": self.video_config,
                "results": resultados,
            }

    # =====================================================
    # CONFIGURACIÓN DE VIDEO - LECTURA NORMALIZADA
    # =====================================================

    # Valores que esta API sabe escribir en la GoPro.
    SUPPORTED_RESOLUTIONS = ("1080", "2.7k", "4k", "5k", "5.3k")
    SUPPORTED_FPS = (24, 30, 60, 120, 240)
    SUPPORTED_LENSES = ("wide", "linear", "narrow", "superview")
    SUPPORTED_HYPERSMOOTH = (
        "off",
        "low",
        "high",
        "boost",
        "standard",
        "auto_boost",
    )

    def _normalize_video_settings(self, config: dict) -> dict:
        """Convierte la respuesta cruda de la GoPro en campos legibles."""

        video = (config or {}).get("video") or {}

        resolution = _resolution_token(
            _raw_setting_name(video.get("resolution"))
        )

        lens_name = _raw_setting_name(video.get("lens"))
        hypersmooth_name = _raw_setting_name(video.get("hypersmooth"))
        aspect_name = _raw_setting_name(video.get("aspect_ratio"))

        canonical = {
            "resolution": resolution,
            "fps": _fps_value(
                _raw_setting_name(video.get("fps"))
            ),
            "lens": lens_name.lower() if lens_name else None,
            "hypersmooth": (
                hypersmooth_name.lower() if hypersmooth_name else None
            ),
            "gps": _bool_value(video.get("gps")),
        }

        return {
            "resolution": _resolution_display(resolution),
            "fps": canonical["fps"],
            "lens": canonical["lens"],
            "hypersmooth": canonical["hypersmooth"],
            "gps": canonical["gps"],
            "aspect_ratio": aspect_name.lower() if aspect_name else None,
            "canonical": canonical,
            "raw": video,
            "setting_ids": {
                "resolution": int(SettingId.VIDEO_RESOLUTION),
                "fps": int(SettingId.FRAMES_PER_SECOND),
                "lens": int(SettingId.VIDEO_LENS),
                "hypersmooth": int(SettingId.HYPERSMOOTH),
                "gps": int(SettingId.GPS),
                "aspect_ratio": int(SettingId.VIDEO_ASPECT_RATIO),
            },
        }

    @staticmethod
    def _display_video_settings(canonical: dict) -> dict:
        """Forma legible de un conjunto canónico de ajustes.

        Solo devuelve los campos presentes en el diccionario de entrada,
        para no confundir "no solicitado" con "sin valor".
        """

        display = {}

        for field in (
            "resolution",
            "fps",
            "lens",
            "hypersmooth",
            "gps",
        ):
            if field not in canonical:
                continue

            value = canonical[field]

            if field == "resolution":
                value = _resolution_display(value)

            display[field] = value

        return display

    def _canonical_video_settings(self, values: dict) -> dict:
        """Valida y normaliza los ajustes solicitados por el cliente.

        Lanza ValueError con un mensaje explícito cuando un valor no
        es válido para esta API.
        """

        canonical: dict = {}

        if "resolution" in values:
            token = str(values["resolution"]).strip().lower()
            if token not in self.SUPPORTED_RESOLUTIONS:
                raise ValueError(
                    f"Resolución no soportada: {values['resolution']}. "
                    f"Soportadas: "
                    f"{', '.join(self.SUPPORTED_RESOLUTIONS)}"
                )
            canonical["resolution"] = token

        if "fps" in values:
            fps = _to_int(values["fps"])
            if fps is None or fps not in self.SUPPORTED_FPS:
                raise ValueError(
                    f"FPS no soportado: {values['fps']}. "
                    f"Soportados: "
                    f"{', '.join(str(f) for f in self.SUPPORTED_FPS)}"
                )
            canonical["fps"] = fps

        if "lens" in values:
            lens = str(values["lens"]).strip().lower()
            if lens not in self.SUPPORTED_LENSES:
                raise ValueError(
                    f"Lente no válida: {values['lens']}. "
                    f"Soportadas: "
                    f"{', '.join(self.SUPPORTED_LENSES)}"
                )
            canonical["lens"] = lens

        if "hypersmooth" in values:
            hypersmooth = str(values["hypersmooth"]).strip().lower()
            if hypersmooth not in self.SUPPORTED_HYPERSMOOTH:
                raise ValueError(
                    f"HyperSmooth no válido: {values['hypersmooth']}. "
                    f"Soportados: "
                    f"{', '.join(self.SUPPORTED_HYPERSMOOTH)}"
                )
            canonical["hypersmooth"] = hypersmooth

        if "gps" in values:
            value = values["gps"]
            if isinstance(value, bool):
                canonical["gps"] = value
            else:
                text = str(value).strip().lower()
                if text in {"true", "on", "1", "yes"}:
                    canonical["gps"] = True
                elif text in {"false", "off", "0", "no"}:
                    canonical["gps"] = False
                else:
                    raise ValueError(
                        f"GPS inválido: {values['gps']}. "
                        "Se espera un booleano."
                    )

        return canonical

    async def get_video_settings(self) -> dict:
        """Configuración de video real de la cámara, normalizada."""

        config = await self.get_current_video_config()

        normalized = self._normalize_video_settings(config)
        normalized.pop("canonical", None)

        return {
            "ok": True,
            "camera_id": getattr(self, "camera_id", None),
            "camera_ip": self.camera_ip,
            **normalized,
            "status": (config or {}).get("status"),
        }

    async def apply_video_settings(
        self,
        updates: dict,
        *,
        write_order: tuple[str, ...] | None = None,
        preset_name: str | None = None,
    ) -> dict:
        """Aplica un cambio parcial de configuración de video.

        Los campos ausentes se heredan del estado real de la cámara.
        Después de escribir se vuelve a leer la configuración: el
        valor aplicado por la GoPro es la verdad, no lo solicitado.
        """

        allowed = {
            "resolution",
            "fps",
            "lens",
            "hypersmooth",
            "gps",
        }

        unknown = sorted(set(updates) - allowed)

        if unknown:
            raise ValueError(
                f"Campos de video no soportados: "
                f"{', '.join(unknown)}. "
                f"Admitidos: {', '.join(sorted(allowed))}"
            )

        requested = {
            key: value
            for key, value in updates.items()
            if value is not None
        }

        canonical_requested = self._canonical_video_settings(requested)

        current_config = await self.get_current_video_config()
        current = self._normalize_video_settings(current_config)["canonical"]

        merged = dict(current)
        merged.update(canonical_requested)

        changed = {
            key for key, value in merged.items()
            if value != current.get(key)
        }

        results: dict = {}

        if changed:
            outcome = await self.configure_video(
                resolution=merged["resolution"],
                fps=merged["fps"],
                lens=merged["lens"],
                hypersmooth=merged["hypersmooth"],
                gps=merged["gps"],
                only=changed,
                write_order=write_order,
                preset_name=preset_name,
            )

            results = outcome.get("results") or {}

            # Un status distinto de SUCCESS significa que la GoPro no
            # confirmó la escritura: no se da por buena la operación.
            not_confirmed = {
                key: value
                for key, value in results.items()
                if value != "ErrorCode.SUCCESS"
            }

            if not_confirmed:
                raise RuntimeError(
                    "La GoPro no confirmó la configuración: "
                    + ", ".join(
                        f"{key}={value}"
                        for key, value in not_confirmed.items()
                    )
                )

            # Releemos el estado real de la cámara.
            current_config = await self.get_current_video_config()

        applied = self._normalize_video_settings(current_config)
        applied_canonical = applied["canonical"]
        applied.pop("canonical", None)

        mismatches = {
            key: {
                "requested": canonical_requested[key],
                "applied": applied_canonical.get(key),
            }
            for key in canonical_requested
            if applied_canonical.get(key) != canonical_requested[key]
        }

        return {
            "ok": True,
            "camera_id": getattr(self, "camera_id", None),
            "requested": self._display_video_settings(canonical_requested),
            "previous": self._display_video_settings(current),
            "changed": sorted(changed),
            "applied": applied,
            "mismatches": mismatches,
            "results": results,
        }

    async def get_runtime_camera_info(self) -> dict:
        """Lee la identidad real del dispositivo, sin confiar en config local."""

        async with self.lock:
            self._check_connection()
            response = await self.gopro.http_command.get_camera_info()
            if not response.ok or response.data is None:
                raise RuntimeError(
                    f"No se pudo identificar la GoPro: {response.status}"
                )
            data = response.data
            if hasattr(data, "model_dump"):
                data = data.model_dump()
            if not isinstance(data, dict):
                raise RuntimeError("La GoPro devolvió una identidad inválida")
            return {
                key: data.get(key)
                for key in ("model_name", "model_number", "firmware_version", "serial_number")
            }

    async def apply_video_preset(self, preset: str) -> dict:
        """Aplica un preset fijo reutilizando la ruta de settings validada."""

        presets = {
            "stream": {"resolution": "1080", "fps": 30},
            "recording": {
                "resolution": "2.7k",
                "fps": 120,
                "hypersmooth": "high",
            },
            "recording/4k120": {
                "resolution": "4k",
                "fps": 120,
                "hypersmooth": "standard",
            },
        }
        target = presets.get(preset)
        if target is None:
            raise ValueError(
                f'Preset desconocido: "{preset}". '
                f"Disponibles: {', '.join(presets)}"
            )

        updates = dict(target)
        # Wide ya está respaldado por el enum y el mapeo de configure_video.
        if hasattr(VideoLens, "WIDE") and "wide" in self.SUPPORTED_LENSES:
            updates["lens"] = "wide"

        if preset.startswith("recording"):
            async with self.lock:
                self._check_connection()
                response = await self.gopro.http_setting.video_performance_mode.set(
                    VideoPerformanceMode.MAXIMUM_VIDEO_PERFORMANCE
                )
                if not response.ok:
                    data = getattr(response, "data", None)
                    if hasattr(data, "model_dump"):
                        data = data.model_dump()
                    supported_options = (
                        data.get("supported_options")
                        if isinstance(data, dict)
                        else None
                    )
                    raise PresetRejectedError(
                        preset,
                        "video_performance_mode",
                        supported_options=supported_options,
                    )
                await asyncio.sleep(0.5)

        result = await self.apply_video_settings(
            updates,
            write_order=("fps", "resolution", "lens", "hypersmooth", "gps"),
            preset_name=preset,
        )
        if result["mismatches"]:
            raise PresetRejectedError(
                preset,
                "video",
                reason="la GoPro no confirmó los valores solicitados",
            )

        return {
            **result,
            "preset": preset,
            "target": self._display_video_settings(updates),
            "notes": (
                [
                    "El preview USB/MediaMTX sigue siendo independiente "
                    "(actualmente 720p); este preset solo cambia el modo "
                    "de video/grabación."
                ]
                if preset == "stream"
                else []
            ),
        }
            
    # =========================================================
    # RECONEXIÓN INTERNA DEL CANAL DE CONTROL GOPRO
    # =========================================================
    async def ensure_clock(self, max_skew_seconds: float = 60.0) -> dict:
        """Comprueba el reloj de la GoPro y lo corrige si se ha desviado.

        La GoPro sella con su propio reloj los ficheros que escribe. Sin
        batería su RTC se queda atrás y el material nuevo aparece con una
        fecha antigua, lo que lo hace imposible de encontrar.

        El servicio lo comprueba de forma periódica: no basta con ajustarlo
        al conectar, porque la cámara puede perder la hora después (apagada,
        sin batería, o con el reloj reiniciado).

        Devuelve el desfase encontrado y si se corrigió.
        """

        if self.gopro is None or not self.gopro.is_open:
            return {"ok": False, "reason": "not_connected"}

        # Mientras la cámara graba no se le pregunta nada: la GoPro contesta
        # muy despacio al control USB durante la grabación y la comprobación
        # expiraría sin aportar nada. Su reloj tampoco se desvía mientras
        # recibe alimentación.
        if self.recording:
            return {"ok": False, "reason": "recording"}

        host_utc = datetime.now(timezone.utc)
        camera_utc = await self._read_camera_clock()

        if camera_utc is None:
            return {"ok": False, "reason": "unreadable"}

        skew = (host_utc - camera_utc).total_seconds()

        if abs(skew) <= max_skew_seconds:
            return {
                "ok": True,
                "synced": False,
                "skew_s": round(skew, 3),
                "camera_utc": camera_utc.isoformat(),
                "host_utc": host_utc.isoformat(),
            }

        try:
            response = await self.gopro.http_command.set_date_time(
                date_time=host_utc,
                tz_offset=0,
                is_dst=False,
            )
        except Exception as error:
            print(
                "[GoPro] Aviso: no se pudo sincronizar el reloj de la cámara:",
                repr(error),
            )
            return {
                "ok": False,
                "reason": type(error).__name__,
                "skew_s": round(skew, 3),
            }

        ok = bool(response.ok)

        print(
            f"[GoPro] Reloj de la cámara corregido: desfase de {round(skew)} s",
            f"-> {host_utc.isoformat()}" if ok else "(la cámara no lo aceptó)",
        )

        return {
            "ok": ok,
            "synced": ok,
            "skew_s": round(skew, 3),
            "camera_utc": camera_utc.isoformat(),
            "host_utc": host_utc.isoformat(),
            "message": (
                "reloj sincronizado" if ok else "la cámara no aceptó la hora"
            ),
        }

    async def _read_camera_clock(self) -> datetime | None:
        """Lee el reloj de la GoPro y lo devuelve en UTC, o None si falla."""

        try:
            response = await self.gopro.http_command.get_date_time()
        except Exception:
            return None

        data = getattr(response, "data", None)

        if isinstance(data, datetime):
            return data if data.tzinfo else data.replace(tzinfo=timezone.utc)

        if isinstance(data, dict):
            return self._parse_camera_clock(data)

        return None

    @staticmethod
    def _parse_camera_clock(data: dict) -> datetime | None:
        """Interpreta el reloj que devuelve la GoPro.

        La GoPro contesta ``{"date": "2026_12_7", "time": "17_46_44",
        "tzone": 0, "dst": 0}``: la hora local de la cámara más su
        desfase horario.
        """

        try:
            year, month, day = (
                int(part) for part in str(data.get("date", "")).split("_")
            )
            hour, minute, second = (
                int(part) for part in str(data.get("time", "")).split("_")
            )
        except (TypeError, ValueError):
            return None

        tzone = int(data.get("tzone") or 0)
        dst = int(data.get("dst") or 0)

        local = datetime(
            year, month, day, hour, minute, second, tzinfo=timezone.utc
        )

        # La hora local de la cámara menos su desfase horario da el UTC.
        return local - timedelta(hours=tzone + dst)

    async def _sync_camera_clock(self) -> bool:
        """Pone el reloj de la GoPro a la hora del host.

        La GoPro sella con su propio reloj los ficheros que escribe a la
        tarjeta. Sin batería el RTC se queda atrás y los ficheros nuevos
        aparecen con una fecha antigua, lo que hace imposible encontrar el
        material recién grabado.

        La llamada es tolerante a fallo: si la cámara no acepta el comando,
        el resto del control sigue funcionando igual.
        """

        if self.gopro is None:
            return False

        now = datetime.now(timezone.utc)

        try:
            response = await self.gopro.http_command.set_date_time(
                date_time=now,
                tz_offset=0,
                is_dst=False,
            )
        except Exception as error:
            print(
                "[GoPro] Aviso: no se pudo sincronizar el reloj de la cámara:",
                repr(error),
            )
            return False

        ok = bool(response.ok)

        print(
            "[GoPro] Reloj de la cámara",
            f"sincronizado a {now.isoformat()}" if ok else "no sincronizado",
        )

        return ok

    async def _reconnect_control_unlocked(self):
        """
        Cierra y vuelve a abrir la sesión WiredGoPro.

        IMPORTANTE:
        Este método NO utiliza self.lock porque está diseñado para
        ser llamado desde métodos que ya tienen adquirido el lock.

        No debemos llamar aquí a:

            await self.connect()

        porque connect() también intenta adquirir self.lock y eso
        produciría un deadlock.

        Esta reconexión es útil cuando la GoPro sigue físicamente
        conectada por USB, pero la sesión HTTP/control queda en un
        estado donde determinados comandos (por ejemplo shutter)
        empiezan a responder ErrorCode.ERROR.
        """

        print(
            "[GoPro] Reiniciando sesión de control WiredGoPro..."
        )

        # -----------------------------------------------------
        # Cerrar la sesión actual
        # -----------------------------------------------------
        if self.gopro is not None:
            try:
                await self.gopro.close()

            except Exception as error:
                # Un fallo al cerrar no debe impedir que intentemos
                # crear una conexión nueva.
                print(
                    "[GoPro] Advertencia al cerrar sesión anterior:",
                    repr(error),
                )

        # Eliminamos la referencia anterior antes de crear otra.
        self.gopro = None

        # Damos tiempo al USB/HTTP de la cámara para liberar
        # completamente la sesión anterior.
        await asyncio.sleep(0.75)

        # -----------------------------------------------------
        # Crear una nueva sesión
        # -----------------------------------------------------
        new_gopro = WiredGoPro()

        await new_gopro.open()

        self.gopro = new_gopro

        # Actualizamos nuevamente la IP USB de la cámara.
        self.camera_ip = str(
            self.gopro.ip_address
        )

        # Una sesión nueva arranca con el reloj que la cámara tenía guardado.
        await self._sync_camera_clock()

        # Una sesión recién creada no debe considerarse grabando
        # hasta que nosotros abramos nuevamente el shutter.
        self.recording = False

        print(
            "[GoPro] Nueva sesión de control abierta.",
            "IP:",
            self.camera_ip,
        )

    # =========================================================
    # INICIAR GRABACIÓN
    # =========================================================
    async def start_recording(self):
        """
        Inicia una grabación de video en la GoPro.

        Estrategia de recuperación:

            Intento normal
                ↓
            preset VIDEO
                ↓
            shutter ENABLE
                ↓
            ¿SUCCESS?
            ├── Sí -> grabando
            │
            └── No
                    ↓
            reconstruir WiredGoPro
                    ↓
            volver a cargar VIDEO
                    ↓
            segundo intento shutter

        Esto evita que una sesión de control degradada obligue al
        operador a reiniciar FastAPI manualmente.
        """

        async with self.lock:

            # -------------------------------------------------
            # Verificar conexión
            # -------------------------------------------------
            self._check_connection()


            # -------------------------------------------------
            # Si nuestro servicio ya considera que está grabando
            # no volvemos a mandar shutter ENABLE.
            # -------------------------------------------------
            if self.recording:
                return {
                    "ok": True,
                    "recording": True,
                    "message":
                        "La cámara ya estaba grabando",
                }


            # -------------------------------------------------
            # STREAM y RECORD son modos excluyentes.
            # -------------------------------------------------
            if self.streaming:
                raise RuntimeError(
                    "No se puede iniciar grabación mientras "
                    "STREAM está activo."
                )


            # =================================================
            # Función interna para realizar UN intento
            # =================================================
            async def attempt_start():
                """
                Carga el preset VIDEO y posteriormente envía
                shutter ENABLE.

                Devuelve:
                    response
                    timestamp before
                    timestamp after
                """

                # ---------------------------------------------
                # Garantizar modo VIDEO
                # ---------------------------------------------
                preset = (
                    await self.gopro.http_command
                    .load_preset_group(
                        group=(
                            proto.EnumPresetGroup
                            .PRESET_GROUP_ID_VIDEO
                        )
                    )
                )

                if not preset.ok:
                    raise RuntimeError(
                        "No se pudo activar VIDEO: "
                        f"{preset.status}"
                    )

                # La GoPro necesita un pequeño tiempo para
                # terminar de cambiar al grupo VIDEO.
                await asyncio.sleep(0.5)


                # ---------------------------------------------
                # Timestamp inmediatamente antes de shutter
                # ---------------------------------------------
                before = self._timestamp()


                # ---------------------------------------------
                # Abrir shutter
                # ---------------------------------------------
                response = (
                    await self.gopro.http_command
                    .set_shutter(
                        shutter=
                            constants.Toggle.ENABLE
                    )
                )


                # ---------------------------------------------
                # Timestamp inmediatamente después
                # ---------------------------------------------
                after = self._timestamp()


                return (
                    response,
                    before,
                    after,
                )


            # =================================================
            # PRIMER INTENTO
            # =================================================

            print(
                "[GoPro] Intentando iniciar grabación..."
            )

            (
                response,
                before,
                after,
            ) = await attempt_start()


            recovered_session = False
            attempts = 1


            # =================================================
            # RECUPERACIÓN AUTOMÁTICA
            # =================================================
            #
            # Ya comprobamos experimentalmente que una sesión
            # WiredGoPro nueva permite grabar aunque la sesión
            # persistente anterior devuelva ErrorCode.ERROR.
            #
            if not response.ok:

                print(
                    "[GoPro] Primer shutter ENABLE falló:",
                    response.status,
                )

                print(
                    "[GoPro] Se intentará recuperar "
                    "la sesión automáticamente."
                )


                # ---------------------------------------------
                # Reconstruimos el canal de control
                # ---------------------------------------------
                await self._reconnect_control_unlocked()


                # Un pequeño margen adicional después del OPEN.
                await asyncio.sleep(0.5)


                # ---------------------------------------------
                # SEGUNDO INTENTO
                # ---------------------------------------------
                (
                    response,
                    before,
                    after,
                ) = await attempt_start()


                recovered_session = True
                attempts = 2


            # =================================================
            # Si también falla con una sesión nueva,
            # devolvemos el error real.
            # =================================================
            if not response.ok:
                raise RuntimeError(
                    "No se pudo iniciar grabación "
                    "después de reconstruir la sesión: "
                    f"{response.status}"
                )


            # =================================================
            # GRABACIÓN INICIADA
            # =================================================

            self.recording = True


            command_round_trip_ms = (
                after["monotonic_ns"]
                - before["monotonic_ns"]
            ) / 1_000_000


            print(
                "[GoPro] Grabación iniciada.",
                "Round trip:",
                command_round_trip_ms,
                "ms",
            )


            return {
                "ok": True,

                "recording": True,

                "status":
                    str(response.status),

                "timestamp_before_command":
                    before,

                "timestamp_after_response":
                    after,

                "command_round_trip_ms":
                    command_round_trip_ms,

                # Información diagnóstica útil.
                "control_session_recovered":
                    recovered_session,

                "attempts":
                    attempts,
            }

    # =====================================================
    # DETENER GRABACIÓN
    # =====================================================

    async def stop_recording(self):

        async with self.lock:

            self._check_connection()

            if not self.recording:

                return {
                    "ok": True,
                    "recording": False,
                    "message": "Según el servicio, la cámara no estaba grabando"
                }

            before = self._timestamp()

            response = (
                await self.gopro.http_command.set_shutter(
                    shutter=constants.Toggle.DISABLE
                )
            )

            after = self._timestamp()

            if not response.ok:

                raise RuntimeError(
                    f"No se pudo detener grabación: {response.status}"
                )

            self.recording = False

            return {
                "ok": True,
                "recording": False,
                "status": str(response.status),
                "timestamp_before_command": before,
                "timestamp_after_response": after,
                "command_round_trip_ms": (
                    after["monotonic_ns"]
                    - before["monotonic_ns"]
                ) / 1_000_000,
            }
            
    # =====================================================
    # FORMATEAR MEDIA
    # =====================================================
    @staticmethod
    def _media_to_dict(media):

        filename = media.filename

        extension = Path(filename).suffix.lower()

        if extension == ".mp4":
            media_type = "video"

        elif extension in (".jpg", ".jpeg"):
            media_type = "photo"

        else:
            media_type = "other"

        try:

            timestamp = int(media.creation_timestamp)

            creation_utc = datetime.fromtimestamp(
                timestamp,
                tz=timezone.utc
            ).isoformat()

        except Exception:

            creation_utc = None

        return {
            "filename": filename,
            "type": media_type,
            "creation_timestamp": media.creation_timestamp,
            "creation_utc": creation_utc,
            "modified_time": media.modified_time,
        }

    # =====================================================
    # MEDIA LIST - HTTP DIRECTO
    # =====================================================
    async def _list_media_http(
        self,
        media_type="all"
    ):

        url = (
            f"{self._camera_base_url()}"
            "/gopro/media/list"
        )

        timeout = httpx.Timeout(
            connect=5.0,
            read=20.0,
            write=20.0,
            pool=5.0
        )

        async with httpx.AsyncClient(
            timeout=timeout
        ) as client:

            response = await client.get(url)

            if response.status_code != 200:

                raise RuntimeError(
                    f"GoPro respondió HTTP "
                    f"{response.status_code}: "
                    f"{response.text}"
                )

            data = response.json()

        # GoPro a veces responde 200 pero con:
        # {"message": "Unknown Error."}

        if (
            isinstance(data, dict)
            and "message" in data
            and "media" not in data
        ):

            raise RuntimeError(
                f"GoPro Media API: "
                f"{data.get('message')}"
            )

        archivos = []

        for carpeta in data.get(
            "media",
            []
        ):

            directorio = carpeta.get(
                "d",
                ""
            )

            for archivo in carpeta.get(
                "fs",
                []
            ):

                nombre = archivo.get(
                    "n",
                    ""
                )

                extension = (
                    Path(nombre)
                    .suffix
                    .lower()
                )

                if extension == ".mp4":

                    tipo = "video"

                elif extension in (
                    ".jpg",
                    ".jpeg"
                ):

                    tipo = "photo"

                else:

                    tipo = "other"

                if (
                    media_type != "all"
                    and tipo != media_type
                ):
                    continue

                size_bytes = int(
                    archivo.get("s", 0)
                )

                archivos.append(
                    {
                        "filename":
                            f"{directorio}/{nombre}",

                        "directory":
                            directorio,

                        "name":
                            nombre,

                        "type":
                            tipo,

                        "creation_timestamp":
                            archivo.get("cre"),

                        "modified_timestamp":
                            archivo.get("mod"),

                        "size_bytes":
                            size_bytes,

                        "size_mb":
                            round(
                                size_bytes
                                / 1024
                                / 1024,
                                2
                            ),
                    }
                )

        # Más reciente primero
        archivos.sort(
            key=lambda item: int(
                item["creation_timestamp"]
                or 0
            ),
            reverse=True
        )

        return {
            "ok": True,
            "camera_ip": self.camera_ip,
            "count": len(archivos),
            "videos": sum(
                x["type"] == "video"
                for x in archivos
            ),
            "photos": sum(
                x["type"] == "photo"
                for x in archivos
            ),
            "files": archivos,
        }

    # =====================================================
    # LISTAR MEDIOS - AUTOMÁTICO
    # =====================================================

    async def list_media(
        self,
        media_type="all"
    ):

        async with self.lock:

            # El control de STREAM se comprueba ANTES de entrar en modo
            # MEDIA: entrar en modo MEDIA cierra la sesión CONTROL y
            # una cámara en streaming se quedaría sin control.
            if self.streaming:
                raise RuntimeError(
                    "No se puede acceder a MEDIA mientras STREAM está activo."
                )

            restore_control = (
                await self._enter_media_mode_unlocked()
            )

            try:

                result = await self._list_media_http(
                    media_type=media_type
                )

            finally:

                if restore_control:

                    await self._restore_control_unlocked(
                        True
                    )

            result["control_restored"] = (
                restore_control
            )

            return result

    # =====================================================
    # OBTENER ÚLTIMO MEDIO
    # =====================================================
    async def get_latest_media(self, media_type="video"):
        async with self.lock:
            # Ver list_media(): el control de STREAM va antes de entrar
            # en modo MEDIA para no dejar la cámara sin control.
            if self.streaming:
                raise RuntimeError(
                    "No se puede acceder a MEDIA mientras STREAM está activo."
                )

            restore_control = (
                await self._enter_media_mode_unlocked()
            )

            try:
                result = await self._list_media_http(
                    media_type=media_type
                )
                archivos = result["files"]

                if not archivos:

                    raise RuntimeError(
                        f"No existen archivos "
                        f"de tipo {media_type}"
                    )

                ultimo = archivos[0]

            finally:
                if restore_control:
                    await self._restore_control_unlocked(
                        True
                    )

            return {
                "ok": True,
                "control_restored":
                    restore_control,
                **ultimo
            }
    
    # =====================================================
    # DESCARGA HTTP INTERNA
    # =====================================================

    async def _download_media_http(
        self,
        camera_file: str,
        local_name: str | None = None
    ):

        if self.camera_ip is None:
            raise RuntimeError(
                "No se conoce la IP de la GoPro."
            )

        # Ejemplo:
        # camera_file =
        # 100GOPRO/GX010611.MP4

        camera_path = quote(
            camera_file,
            safe="/"
        )

        url = (
            f"http://{self.camera_ip}:8080"
            f"/videos/DCIM/{camera_path}"
        )

        if local_name:

            nombre_local = Path(
                local_name
            ).name

        else:

            nombre_local = Path(
                camera_file
            ).name

        destino = (
            MEDIA_DIR
            / nombre_local
        )

        destino.parent.mkdir(
            parents=True,
            exist_ok=True
        )

        # Durante descarga usamos .part.
        # Así un corte de energía no deja
        # un MP4 aparentemente válido.

        temporal = Path(
            str(destino) + ".part"
        )

        timeout = httpx.Timeout(
            connect=5.0,
            read=60.0,
            write=60.0,
            pool=5.0
        )

        bytes_descargados = 0
        expected_size = None

        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=True
        ) as client:

            async with client.stream(
                "GET",
                url
            ) as response:

                response.raise_for_status()

                content_length = (
                    response.headers.get(
                        "Content-Length"
                    )
                )

                if content_length:

                    expected_size = int(
                        content_length
                    )

                with open(
                    temporal,
                    "wb"
                ) as file:

                    async for chunk in (
                        response.aiter_bytes(
                            chunk_size=1024 * 1024
                        )
                    ):

                        file.write(chunk)

                        bytes_descargados += len(
                            chunk
                        )

        # Validación de tamaño
        if (
            expected_size is not None
            and bytes_descargados
            != expected_size
        ):

            temporal.unlink(
                missing_ok=True
            )

            raise RuntimeError(
                "Descarga incompleta. "
                f"Esperados {expected_size} bytes, "
                f"recibidos {bytes_descargados}."
            )

        # Renombrado atómico al terminar
        temporal.replace(destino)

        return {
            "ok": True,
            "camera_file": camera_file,
            "local_file": str(destino),
            "size_bytes": bytes_descargados,
            "size_mb": round(
                bytes_descargados
                / 1024
                / 1024,
                2
            )
        }
    
    # =====================================================
    # METADATA DE UN ARCHIVO
    # =====================================================
    async def get_media_metadata(self, camera_file: str):

        async with self.lock:

            self._check_connection()

            response = (
                await self.gopro.http_command.get_media_metadata(
                    path=camera_file
                )
            )

            if not response.ok or response.data is None:

                raise RuntimeError(
                    f"No se pudo obtener metadata: {response.status}"
                )

            return {
                "ok": True,
                "camera_file": camera_file,
                "metadata": response.data.model_dump(
                    mode="json"
                ),
            }


    # =====================================================
    # DESCARGAR ARCHIVO
    # =====================================================
    async def download_media(
        self,
        camera_file: str,
        local_name: str | None = None
    ):

        async with self.lock:
            restore_control = (
                await self._enter_media_mode_unlocked()
            )

            try:
                result = (
                    await self._download_media_http(
                        camera_file=camera_file,
                        local_name=local_name
                    )
                )

            finally:
                if restore_control:

                    await self._restore_control_unlocked(
                        True
                    )

            result["control_restored"] = (
                restore_control
            )

            return result

    # =====================================================
    # DESCARGAR GPMF
    # =====================================================

    async def download_gpmf(self, camera_file: str):

        async with self.lock:

            self._check_connection()

        nombre = (
            Path(camera_file).stem
            + ".gpmf"
        )

        destino = GPMF_DIR / nombre

        response = (
            await self.gopro.http_command.get_gpmf_data(
                camera_file=camera_file,
                local_file=destino
            )
        )

        if not response.ok:

            raise RuntimeError(
                f"No se pudo obtener GPMF: {response.status}"
            )

        if not destino.exists():

            raise RuntimeError(
                "GPMF no apareció en disco"
            )

        return {
            "ok": True,
            "camera_file": camera_file,
            "gpmf_file": str(destino),
            "size_bytes": destino.stat().st_size,
        }
        
    # =====================================================
    # CAMBIO CONTROL -> MEDIA
    # =====================================================

    async def _enter_media_mode_unlocked(self) -> bool:
        """
        Cierra temporalmente WiredGoPro para dejar disponible
        el servidor de medios HTTP de la HERO10.

        Retorna True si había una sesión CONTROL activa.
        """

        was_control_connected = (
            self.gopro is not None
            and self.gopro.is_open
        )

        if not was_control_connected:
            return False

        if self.recording:
            raise RuntimeError(
                "No se puede entrar en modo MEDIA mientras "
                "la GoPro está grabando."
            )

        await self.gopro.close()

        self.gopro = None
        self.recording = False

        # Tiempo para que la HERO10 libere el Media API
        await asyncio.sleep(1.0)

        return True


    # =====================================================
    # CAMBIO MEDIA -> CONTROL
    # =====================================================

    async def _restore_control_unlocked(
        self,
        restore: bool
    ) -> bool:

        if not restore:
            return False

        self.gopro = WiredGoPro()

        await self.gopro.open()

        self.camera_ip = str(
            self.gopro.ip_address
        )

        # Pequeño tiempo de estabilización
        await asyncio.sleep(0.5)

        return True

    # =====================================================
    # MEDIA - VALIDACIÓN DE PATH
    # =====================================================

    def _ensure_media_access(self):
        """Impide operaciones de media mientras la cámara está en STREAM.

        Entrar en modo MEDIA cierra la sesión CONTROL de la GoPro: una
        cámara en streaming se quedaría sin control, así que se rechaza
        antes de tocar la sesión.
        """

        if self.streaming:
            raise RuntimeError(
                "No se puede acceder a MEDIA mientras STREAM está activo."
            )

    @staticmethod
    def validate_media_path(camera_file: str) -> str:
        """Valida un path relativo dentro del namespace DCIM de la GoPro.

        Rechaza rutas absolutas, traversal ('..'), barras invertidas y
        cualquier carácter fuera del juego seguro. Devuelve el path
        normalizado.
        """

        if not isinstance(camera_file, str):
            raise ValueError(
                "El path de media debe ser una cadena de texto"
            )

        candidate = camera_file.strip()

        if not candidate:
            raise ValueError(
                "El path de media no puede estar vacío"
            )

        if candidate.startswith("/") or candidate.startswith("\\"):
            raise ValueError(
                "El path de media debe ser relativo al namespace DCIM "
                "de la cámara"
            )

        if "\\" in candidate:
            raise ValueError(
                "El path de media no puede contener barras invertidas"
            )

        if not MEDIA_PATH_PATTERN.fullmatch(candidate):
            raise ValueError(
                "El path de media contiene caracteres no permitidos: "
                f"{candidate}"
            )

        parts = [part for part in candidate.split("/") if part]

        if not parts:
            raise ValueError(
                "El path de media no puede estar vacío"
            )

        for part in parts:
            if part in (".", ".."):
                raise ValueError(
                    "El path de media no puede contener segmentos de "
                    "navegación ('.' o '..')"
                )

        if len(parts) > 4:
            raise ValueError(
                "El path de media es demasiado profundo para el "
                "namespace DCIM"
            )

        return "/".join(parts)

    # =====================================================
    # MEDIA - NORMALIZACIÓN
    # =====================================================

    def _media_download_url(self, path: str) -> str | None:
        """URL pública del archivo en el servidor de medios de la GoPro."""
        if not path or self.camera_ip is None:
            return None
        return (
            f"http://{self.camera_ip}:8080"
            f"/videos/DCIM/{quote(path, safe='/')}"
        )

    def _normalize_media_item(self, item: dict) -> dict:
        """Normaliza una entrada del listado de media de la GoPro."""

        path = item.get("filename") or item.get("path") or ""

        directory = item.get("directory")

        if not directory and path:
            directory = Path(path).parent.as_posix()
            if directory == ".":
                directory = ""

        name = item.get("name") or (
            path.rsplit("/", 1)[-1] if path else ""
        )

        size = _to_int(item.get("size_bytes")) or 0

        created = item.get("creation_timestamp")
        modified = item.get("modified_timestamp")

        return {
            "path": path,
            "directory": directory,
            "name": name,
            "type": item.get("type"),
            "size_bytes": size,
            "size_mb": round(size / 1024 / 1024, 2),
            "created_at": _epoch_to_iso(created),
            "modified_at": _epoch_to_iso(modified),
            "creation_timestamp": created,
            "modified_timestamp": modified,
            "download_url": self._media_download_url(path),
        }

    @staticmethod
    def _normalize_media_metadata(metadata: dict) -> dict:
        """Normaliza la metadata de un archivo de media.

        Acepta tanto el volcado del modelo de Open GoPro (nombres
        largos) como el JSON crudo de la GoPro (nombres cortos).
        """

        metadata = metadata or {}

        def pick(long_key: str, short_key: str):
            value = metadata.get(long_key)
            if value is None:
                value = metadata.get(short_key)
            return value

        duration = _to_float(pick("duration", "dur"))
        fps = _to_float(pick("frame_rate", "fps"))
        width = _to_int(pick("width", "w"))
        height = _to_int(pick("height", "h"))
        size = _to_int(pick("file_size", "s"))

        avc_profile = pick("avc_profile", "avc_profile")
        avc_level = pick("avc_level", "profile")
        content_type = pick("content_type", "ct")

        codec = None

        if avc_profile or avc_level:
            codec = "H.264"

        return {
            "size_bytes": size,
            "duration": duration,
            "width": width,
            "height": height,
            "fps": fps,
            "codec": codec,
            "codec_profile": avc_profile,
            "codec_level": avc_level,
            "content_type": content_type,
            "created_at": _epoch_to_iso(pick("creation_timestamp", "cre")),
            "gumi": pick("gumi", "gumi"),
        }

    # =====================================================
    # MEDIA - LISTADO / ÚLTIMO / INFO
    # =====================================================

    async def list_media_items(self, media_type: str = "all") -> dict:
        """Listado de media utilizable de la cámara, normalizado.

        La HERO10 puede dejar un MP4 de 0 bytes como marcador mientras cierra
        una grabación. No es transferible ni debe presentarse como el último
        video disponible.
        """

        result = await self.list_media(media_type=media_type)

        items = [
            self._normalize_media_item(item)
            for item in (result.get("files") or [])
        ]
        items = [
            item
            for item in items
            if item["type"] != "video" or item["size_bytes"] > 0
        ]

        return {
            "ok": True,
            "camera_id": getattr(self, "camera_id", None),
            "camera_ip": result.get("camera_ip"),
            "count": len(items),
            "videos": sum(
                item["type"] == "video" for item in items
            ),
            "photos": sum(
                item["type"] == "photo" for item in items
            ),
            "items": items,
        }

    async def get_latest_media_item(
        self,
        media_type: str = "video",
    ) -> dict:
        """Último archivo de media terminado y normalizado."""

        result = await self.list_media_items(media_type=media_type)
        items = result["items"]

        if not items:
            raise RuntimeError("La cámara no tiene archivos de media terminados")

        item = items[0]

        return {
            "ok": True,
            "camera_id": getattr(self, "camera_id", None),
            "camera_ip": self.camera_ip,
            "count": 1,
            "item": item,
            "items": [item],
        }

    async def get_media_info(self, camera_file: str) -> dict:
        """Metadata de un archivo de media de la cámara."""

        self._ensure_media_access()

        path = self.validate_media_path(camera_file)

        try:
            result = await self.get_media_metadata(path)
            metadata = result.get("metadata") or {}
        except Exception:
            # El Media API de la GoPro no siempre responde mientras la
            # sesión CONTROL está abierta: reintentamos en modo MEDIA.
            async with self.lock:
                restore_control = (
                    await self._enter_media_mode_unlocked()
                )
                try:
                    result = await self._get_media_metadata_http(path)
                    metadata = result.get("metadata") or {}
                finally:
                    if restore_control:
                        await self._restore_control_unlocked(True)

        normalized = self._normalize_media_metadata(metadata)

        return {
            "ok": True,
            "camera_id": getattr(self, "camera_id", None),
            "camera_ip": self.camera_ip,
            "path": path,
            "name": Path(path).name,
            **normalized,
            "raw": metadata,
        }

    async def _get_media_metadata_http(self, camera_file: str) -> dict:
        """Metadata via Media API HTTP (modo MEDIA)."""

        url = f"{self._camera_base_url()}/gopro/media/info"

        timeout = httpx.Timeout(
            connect=5.0,
            read=20.0,
            write=20.0,
            pool=5.0,
        )

        async with httpx.AsyncClient(timeout=timeout) as client:

            response = await client.get(
                url,
                params={"path": camera_file},
            )

            if response.status_code != 200:
                raise RuntimeError(
                    f"GoPro respondió HTTP "
                    f"{response.status_code}: {response.text}"
                )

            data = response.json()

        if not isinstance(data, dict) or not data:
            raise RuntimeError(
                f"La GoPro no devolvió metadata para {camera_file}"
            )

        return {
            "ok": True,
            "camera_file": camera_file,
            "metadata": data,
        }

    # =====================================================
    # MEDIA - BORRADO DE UN ARCHIVO
    # =====================================================

    async def _delete_media_http(self, camera_file: str) -> dict:
        """Borra un archivo vía Media API HTTP (modo MEDIA)."""

        url = f"{self._camera_base_url()}/gopro/media/delete/file"

        timeout = httpx.Timeout(
            connect=5.0,
            read=30.0,
            write=30.0,
            pool=5.0,
        )

        async with httpx.AsyncClient(timeout=timeout) as client:

            response = await client.get(
                url,
                params={"path": camera_file},
            )

            if response.status_code != 200:
                raise RuntimeError(
                    f"GoPro respondió HTTP "
                    f"{response.status_code}: {response.text}"
                )

            data = response.json()

        status = None

        if isinstance(data, dict):
            status = data.get("status")

        return {
            "ok": True,
            "camera_file": camera_file,
            "status": status,
        }

    async def _media_path_exists_unlocked(self, path: str) -> bool:
        """Comprueba si un archivo sigue en la lista (modo MEDIA)."""

        restore_control = await self._enter_media_mode_unlocked()

        try:
            result = await self._list_media_http(media_type="all")
        finally:
            if restore_control:
                await self._restore_control_unlocked(True)

        return any(
            item.get("filename") == path
            for item in (result.get("files") or [])
        )

    async def delete_media_file(self, camera_file: str) -> dict:
        """Borra UN archivo de la cámara. Nunca borra todo.

        Usa el comando delete_file de Open GoPro y, si la cámara no lo
        acepta por la sesión CONTROL, recurre al Media API HTTP en modo
        MEDIA. Al final verifica que el archivo ya no exista.
        """

        self._ensure_media_access()

        path = self.validate_media_path(camera_file)

        async with self.lock:

            self._check_connection()

            attempts: list[dict] = []
            deleted = False

            # -------------------------------------------------
            # Intento 1: comando Open GoPro sobre la sesión CONTROL
            # -------------------------------------------------

            try:
                response = (
                    await self.gopro.http_command.delete_file(
                        path=path
                    )
                )

                status = str(response.status)

                attempts.append(
                    {
                        "method": "open_gopro.delete_file",
                        "status": status,
                        "ok": bool(response.ok),
                    }
                )

                deleted = (
                    bool(response.ok) and status == "ErrorCode.SUCCESS"
                )

            except Exception as exc:
                attempts.append(
                    {
                        "method": "open_gopro.delete_file",
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )

            # -------------------------------------------------
            # Intento 2: Media API HTTP en modo MEDIA
            # -------------------------------------------------

            if not deleted:

                restore_control = (
                    await self._enter_media_mode_unlocked()
                )

                try:
                    result = await self._delete_media_http(path)

                    attempts.append(
                        {
                            "method": "http_media_api",
                            "status": result.get("status"),
                        }
                    )

                    deleted = True

                finally:
                    if restore_control:
                        await self._restore_control_unlocked(True)

            if not deleted:
                raise RuntimeError(
                    f"No se pudo borrar {path} en la GoPro"
                )

            # -------------------------------------------------
            # Verificación: el archivo ya no debe existir
            # -------------------------------------------------

            if await self._media_path_exists_unlocked(path):
                raise RuntimeError(
                    f"La GoPro sigue reportando {path} tras el borrado"
                )

            return {
                "ok": True,
                "camera_id": getattr(self, "camera_id", None),
                "path": path,
                "deleted": True,
                "attempts": attempts,
            }

    # =====================================================
    # MEDIA - TRANSFERENCIA EN STREAM A LA AGX
    # =====================================================

    async def transfer_media_to_agx(
        self,
        camera_id: str,
        camera_file: str,
        agx_base: str | None = None,
        chunk_size: int = 64 * 1024,
    ) -> dict:
        """Transfiere un archivo GoPro -> NX -> AGX sin copiarlo en la NX.

        La NX no escribe el MP4 en disco: lee el archivo del servidor
        de medios de la GoPro por USB y reenvía cada chunk a la API Core
        de la AGX. El archivo original nunca se borra automáticamente.
        """

        path = self.validate_media_path(camera_file)
        filename = Path(path).name

        base = (
            agx_base
            or os.getenv("AGX_CORE_BASE", DEFAULT_AGX_CORE_BASE)
        ).rstrip("/")

        digest = hashlib.sha256()
        counter = {"bytes": 0}

        async with self.lock:

            self._check_connection()

            if self.recording:
                raise RuntimeError(
                    "No se puede transferir mientras la GoPro está grabando"
                )

            self._ensure_media_access()

            source_url = (
                f"{self._camera_base_url()}"
                f"/videos/DCIM/{quote(path, safe='/')}"
            )

            destination_url = (
                f"{base}/api/v1/storage/media"
                f"/{quote(camera_id, safe='')}"
                f"/{quote(filename, safe='')}"
            )

            async def stream_chunks():
                """Lee la GoPro y emite los chunks hacia la AGX."""

                source_timeout = httpx.Timeout(
                    connect=10.0,
                    read=120.0,
                    write=120.0,
                    pool=10.0,
                )

                async with httpx.AsyncClient(
                    timeout=source_timeout,
                    follow_redirects=True,
                ) as client:

                    async with client.stream(
                        "GET",
                        source_url,
                    ) as response:

                        response.raise_for_status()

                        async for chunk in response.aiter_bytes(
                            chunk_size
                        ):
                            digest.update(chunk)
                            counter["bytes"] += len(chunk)
                            yield chunk

            restore_control = await self._enter_media_mode_unlocked()

            try:
                destination_timeout = httpx.Timeout(
                    connect=10.0,
                    read=300.0,
                    write=300.0,
                    pool=10.0,
                )

                started = time.monotonic()

                async with httpx.AsyncClient(
                    timeout=destination_timeout,
                ) as client:

                    response = await client.put(
                        destination_url,
                        content=stream_chunks(),
                        headers={
                            "Content-Type": "application/octet-stream",
                        },
                    )

                elapsed = time.monotonic() - started

                if response.status_code >= 400:
                    raise RuntimeError(
                        f"La AGX respondió HTTP "
                        f"{response.status_code}: "
                        f"{response.text[:500]}"
                    )

                try:
                    agx_payload = response.json()
                except Exception:
                    agx_payload = {"raw": response.text[:500]}

            finally:
                if restore_control:
                    await self._restore_control_unlocked(True)

        source_size = counter["bytes"]
        source_sha256 = digest.hexdigest()

        return {
            "ok": True,
            "camera_id": camera_id,
            "path": path,
            "filename": filename,
            "source": source_url,
            "destination": destination_url,
            "source_sha256": source_sha256,
            "source_size_bytes": source_size,
            "duration_s": round(elapsed, 3),
            "bytes_per_second": (
                round(source_size / elapsed, 2) if elapsed > 0 else None
            ),
            "agx": agx_payload,
        }


    # =====================================================
    # DESCARGAR ÚLTIMO MEDIO
    # =====================================================
    async def download_latest_media(self, media_type="video", local_name=None):
        async with self.lock:
            restore_control = (
                await self._enter_media_mode_unlocked()
            )

            try:
                media = await self._list_media_http(
                    media_type=media_type
                )

                archivos = media["files"]

                if not archivos:
                    raise RuntimeError(
                        f"No existen archivos "
                        f"de tipo {media_type}"
                    )

                ultimo = archivos[0]

                descarga = (
                    await self._download_media_http(
                        camera_file=
                            ultimo["filename"],

                        local_name=
                            local_name
                    )
                )

            finally:
                if restore_control:
                    await self._restore_control_unlocked(
                        True
                    )

            return {
                "ok": True,
                "media": ultimo,
                "download": descarga,
                "control_restored":
                    restore_control
            }
    
    # =====================================================
    # MEDIA MTX STREAM
    # =====================================================
    async def _wait_mediamtx_stream_unlocked(
        self,
        timeout: float = 10.0,
    ) -> bool:
        """
        Espera hasta que MediaMTX confirme que el path "gopro"
        está realmente disponible y online.

        Este método se utiliza durante POST /stream/start.

        La idea es no responder "streaming iniciado" solamente
        porque:

            - la GoPro aceptó Preview ON
            - FFmpeg sigue ejecutándose

        Queremos comprobar toda la cadena:

            GoPro
            ↓
            UDP
            ↓
            FFmpeg
            ↓
            RTSP
            ↓
            MediaMTX /gopro
            ↓
            ONLINE

        Parameters
        ----------
        timeout:
            Tiempo máximo, en segundos, que esperamos a que
            MediaMTX indique que el stream está disponible.

        Returns
        -------
        bool:
            True  -> MediaMTX confirmó el stream.
            False -> venció el timeout sin confirmar el stream.

        Nota
        ----
        El sufijo "_unlocked" significa que este método NO utiliza
        "async with self.lock".

        Esto es intencional porque start_stream() ya tiene tomado
        self.lock. Si intentáramos adquirirlo nuevamente,
        podríamos producir un deadlock.
        """

        # Calculamos el instante límite usando monotonic().
        #
        # monotonic() es preferible a time.time() para medir
        # intervalos porque no se ve afectado por ajustes del
        # reloj del sistema.
        deadline = time.monotonic() + timeout

        # Creamos un cliente HTTP únicamente para consultar
        # la API local de MediaMTX.
        async with httpx.AsyncClient(
            timeout=1.5
        ) as client:

            # Seguiremos consultando hasta alcanzar el timeout.
            while time.monotonic() < deadline:

                try:

                    response = await client.get(
                        f"{self.mediamtx_api_url}/v3/paths/list"
                    )

                    # Solo procesamos la respuesta si MediaMTX
                    # contestó correctamente.
                    if response.status_code == 200:

                        data = response.json()

                        # MediaMTX devuelve una lista de paths.
                        for path in data.get("items", []):

                            # Buscamos exclusivamente nuestro path.
                            if path.get("name") != self.mediamtx_path:
                                continue

                            # MediaMTX v1.21.x proporciona varios
                            # indicadores relacionados con el estado.
                            #
                            # En nuestra versión hemos visto:
                            #
                            # ready
                            # available
                            # online
                            #
                            # Para considerar el stream válido,
                            # "online" es el indicador principal.
                            online = path.get("online", False)

                            available = path.get(
                                "available",
                                False,
                            )

                            ready = path.get(
                                "ready",
                                False,
                            )

                            # Con que MediaMTX lo considere online
                            # o disponible podemos aceptar el stream.
                            if online or available or ready:

                                print(
                                    "MediaMTX confirmó "
                                    f"path '{self.mediamtx_path}' ONLINE."
                                )

                                return True

                except httpx.RequestError as exc:

                    # MediaMTX podría estar arrancando todavía.
                    # No abortamos inmediatamente.
                    print(
                        "Esperando MediaMTX:",
                        exc,
                    )

                except Exception as exc:

                    # Una respuesta inesperada tampoco debe tumbar
                    # inmediatamente el procedimiento.
                    print(
                        "Error consultando MediaMTX:",
                        exc,
                    )

                # No queremos bombardear MediaMTX con peticiones.
                await asyncio.sleep(0.25)

        # Llegamos aquí solamente si transcurrieron todos los
        # segundos definidos en timeout.
        print(
            "Timeout esperando que MediaMTX "
            f"publique '{self.mediamtx_path}'."
        )

        return False     
    # =====================================================
    # INICIAR STREAMING
    # =====================================================       
    async def start_stream(self):
        """
        Inicia la cadena completa de streaming:

            GoPro
            ↓
            UDP / MPEG-TS
            ↓
            FFmpeg
            ↓
            RTSP
            ↓
            MediaMTX
            ↓
            WebRTC
            ↓
            navegador / React

        El método NO devuelve éxito hasta comprobar que MediaMTX
        realmente tiene disponible el path "gopro".
        """

        async with self.lock:

            # ====================================================
            # 1. VALIDACIONES INICIALES
            # ====================================================

            if self.gopro is None or not self.gopro.is_open:
                raise RuntimeError(
                    "La GoPro no está conectada."
                )

            if self.recording:
                raise RuntimeError(
                    "No se puede iniciar streaming "
                    "mientras la GoPro está grabando."
                )

            # Si nuestro backend ya sabe que el streaming está
            # activo y FFmpeg continúa ejecutándose, no iniciamos
            # una segunda instancia.
            ffmpeg_running = (
                self.ffmpeg_process is not None
                and self.ffmpeg_process.returncode is None
            )

            if self.streaming and ffmpeg_running:

                return {
                    "ok": True,
                    "message": "El streaming ya está activo.",
                    "streaming": True,
                    "udp_port": self.stream_udp_port,
                    "rtsp_url": self.stream_rtsp_url,
                }

            # ====================================================
            # 1.b PREFLIGHT DE FFMPEG
            # ====================================================
            #
            # FFmpeg es una dependencia de la NX. Si no está instalado,
            # fallamos antes de tocar la GoPro y antes de dejar la cámara
            # en un estado inconsistente (preview encendido sin publicador).

            ffmpeg_bin = os.getenv("NX_FFMPEG_BINARY", "ffmpeg")

            if shutil.which(ffmpeg_bin) is None:
                raise RuntimeError(
                    f"FFmpeg no está instalado en la NX (binario '{ffmpeg_bin}' no encontrado). "
                    "Instálalo con 'sudo apt install ffmpeg' o define NX_FFMPEG_BINARY."
                )

            # ====================================================
            # 2. NORMALIZAR ESTADO DE LA GOPRO
            # ====================================================
            #
            # Este es el cambio importante para solucionar el 409.
            #
            # La cámara podría seguir considerando Preview = ON
            # debido a una ejecución anterior.
            #

            await self._force_preview_off_unlocked()

            # ====================================================
            # 3. ELIMINAR FFmpeg CONTROLADO POR ESTA INSTANCIA
            # ====================================================

            await self._terminate_ffmpeg_unlocked()

            # ====================================================
            # 4. PREPARAR COMANDO FFmpeg
            # ====================================================

            # ------------------------------------------------
            # Entrada UDP
            # ------------------------------------------------
            #
            # GoPro enviará MPEG-TS mediante UDP a este puerto.
            #
            # El host de la URL NO decide el bind: FFmpeg escucha en
            # la wildcard (0.0.0.0) salvo que se le pase "localaddr".
            # Sin eso, dos cámaras en el mismo puerto chocan con
            # "Address already in use" y una de ellas se queda sin stream.
            #
            # Cada cámara se ata a la interfaz USB que la sirve
            # (local_ip viene de config/cameras.json, no está en el código).

            udp_params = [
                "overrun_nonfatal=1",
                "fifo_size=50000000",
            ]

            if self.local_ip:
                udp_params.insert(0, f"localaddr={self.local_ip}")

            stream_input = (
                f"udp://{self.local_ip or '0.0.0.0'}:{self.stream_udp_port}"
                f"?{'&'.join(udp_params)}"
            )

            ffmpeg_command = [
                ffmpeg_bin,

                # Evita información innecesaria de versión.
                "-hide_banner",

                # Solo mostramos warnings y errores.
                "-loglevel",
                "warning",

                # Reducimos buffering para disminuir latencia.
                "-fflags",
                "nobuffer",

                "-i",
                stream_input,

                # Seleccionamos únicamente el primer stream
                # de video de la GoPro.
                "-map",
                "0:v:0",

                # No necesitamos audio.
                "-an",

                # ------------------------------------------------
                # Video
                # ------------------------------------------------
                #
                # Ya comprobamos experimentalmente:
                #
                #   H.264 High
                #   1280x720
                #   29.97 fps
                #   I/P frames
                #   SIN B-frames
                #
                # Por eso no necesitamos recodificar.
                #
                "-c:v",
                "copy",

                # ------------------------------------------------
                # Salida hacia MediaMTX
                # ------------------------------------------------

                "-f",
                "rtsp",

                "-rtsp_transport",
                "tcp",

                self.stream_rtsp_url,
            ]

            # ====================================================
            # 5. INICIAR FFmpeg
            # ====================================================

            print("Iniciando FFmpeg...")

            self.ffmpeg_process = (
                await asyncio.create_subprocess_exec(
                    *ffmpeg_command,

                    # No necesitamos stdout.
                    stdout=asyncio.subprocess.DEVNULL,

                    # stderr se hereda de la API (log de uvicorn) para
                    # poder ver los errores útiles si FFmpeg falla.
                    stderr=None,
                )
            )

            # Damos tiempo a FFmpeg para abrir UDP :8554.
            await asyncio.sleep(0.5)

            # ----------------------------------------------------
            # Comprobar que FFmpeg arrancó correctamente
            # ----------------------------------------------------

            if self.ffmpeg_process.returncode is not None:

                error_text = ""

                if self.ffmpeg_process.stderr:

                    raw = (
                        await self.ffmpeg_process.stderr.read()
                    )

                    error_text = raw.decode(
                        errors="replace"
                    )

                self.ffmpeg_process = None

                raise RuntimeError(
                    "FFmpeg no pudo iniciar.\n"
                    f"{error_text}"
                )

            # ====================================================
            # 6. INICIAR PREVIEW GOPRO
            # ====================================================

            print(
                "Iniciando GoPro Preview "
                f"UDP:{self.stream_udp_port}..."
            )

            response = (
                await self.gopro.http_command.set_preview_stream(
                    mode=constants.Toggle.ENABLE,
                    port=self.stream_udp_port,
                )
            )

            # ====================================================
            # 7. RECUPERACIÓN ANTE ERROR
            # ====================================================
            #
            # Si el firmware todavía devuelve un error,
            # hacemos un segundo intento OFF -> ON.
            #
            # Esto especialmente protege frente al HTTP 409.
            #

            if not response.ok:

                print(
                    "Primer intento de Preview falló:",
                    response.status,
                )

                print(
                    "Reintentando normalización "
                    "Preview OFF -> ON..."
                )

                await self._force_preview_off_unlocked()

                response = (
                    await self.gopro.http_command.set_preview_stream(
                        mode=constants.Toggle.ENABLE,
                        port=self.stream_udp_port,
                    )
                )

            # Si incluso el segundo intento falla, abortamos.
            if not response.ok:

                await self._terminate_ffmpeg_unlocked()

                self.streaming = False

                raise RuntimeError(
                    "No se pudo iniciar Preview GoPro "
                    "después de la recuperación. "
                    f"Estado: {response.status}"
                )

            print(
                "GoPro Preview iniciado correctamente."
            )

            # ====================================================
            # 8. VERIFICAR MediaMTX
            # ====================================================
            #
            # No consideramos que el streaming esté funcionando
            # simplemente porque FFmpeg siga vivo.
            #
            # Esperamos a que MediaMTX confirme:
            #
            #     /gopro -> online
            #

            print(
                "Esperando confirmación de MediaMTX..."
            )

            stream_ready = (
                await self._wait_mediamtx_stream_unlocked(
                    timeout=10.0
                )
            )

            if not stream_ready:

                print(
                    "MediaMTX no recibió el stream "
                    "dentro del tiempo esperado."
                )

                # Intentamos detener Preview para no dejar
                # la cámara transmitiendo sola.
                try:

                    await self.gopro.http_command.set_preview_stream(
                        mode=constants.Toggle.DISABLE
                    )

                except Exception:
                    pass

                # Cerramos FFmpeg.
                await self._terminate_ffmpeg_unlocked()

                self.streaming = False

                raise RuntimeError(
                    "La GoPro inició Preview, pero MediaMTX "
                    "no recibió el stream."
                )

            # ====================================================
            # 9. STREAM COMPLETAMENTE OPERATIVO
            # ====================================================

            self.streaming = True

            print(
                "Streaming completamente operativo."
            )

            return {
                "ok": True,

                "message": "Streaming iniciado.",

                "streaming": True,

                "source": {
                    "transport": "UDP",
                    "container": "MPEG-TS",
                    "video": "H.264",
                    "resolution": "1280x720",
                    "fps": 29.97,
                    "udp_port": self.stream_udp_port,
                },

                "mediamtx": {
                    "path": self.mediamtx_path,
                    "rtsp_publish": self.stream_rtsp_url,
                    "webrtc_path": f"/{self.mediamtx_path}/",
                    "whep_path": f"/{self.mediamtx_path}/whep",
                },
            }
    # =====================================================
    # DETENER STREAMING
    # =====================================================           
    async def stop_stream(self):
        async with self.lock:
            return await self._stop_stream_unlocked()

    # =====================================================
    # DETENER STREAMING (SIN LOCK)
    # =====================================================
    async def _stop_stream_unlocked(self):
        preview_error = None
        #
        # 1. Detener GoPro Preview.
        #
        if self.gopro is not None and self.gopro.is_open:
            try:
                response = (
                    await self.gopro.http_command.set_preview_stream(
                        mode=constants.Toggle.DISABLE
                    )
                )

                if not response.ok:
                    preview_error = str(response.status)

            except Exception as exc:
                preview_error = str(exc)
        #
        # 2. Terminar FFmpeg.
        #
        await self._terminate_ffmpeg_unlocked()
        self.streaming = False
        return {
            "ok": preview_error is None,
            "message": (
                "Streaming detenido."
                if preview_error is None
                else "FFmpeg detenido, pero GoPro devolvió un error."
            ),
            "streaming": False,
            "preview_error": preview_error,
        }

    # =====================================================
    # TERMINAR FFMPEG (SIN LOCK)
    # =====================================================
    async def _terminate_ffmpeg_unlocked(self):
        if self.ffmpeg_process is None:
            return

        process = self.ffmpeg_process

        if process.returncode is None:

            process.terminate()

            try:

                await asyncio.wait_for(
                    process.wait(),
                    timeout=3,
                )

            except asyncio.TimeoutError:

                process.kill()
                await process.wait()

        self.ffmpeg_process = None
    
    #=====================================================
    # ESTADO DEL STREAMING
    #=====================================================    
    async def get_stream_status(self):
        async with self.lock:

            ffmpeg_running = (
                self.ffmpeg_process is not None
                and self.ffmpeg_process.returncode is None
            )

            # No decimos "streaming" si FFmpeg ya no está vivo:
            # si el proceso muere, el estado queda obsoleto.
            streaming = bool(self.streaming and ffmpeg_running)

            return {
                "streaming": streaming,
                "ffmpeg_running": ffmpeg_running,
                "udp_port": self.stream_udp_port,
                "rtsp_publish": self.stream_rtsp_url,
                "webrtc_path": f"/{self.mediamtx_path}/",
                "whep_path": f"/{self.mediamtx_path}/whep",
            }
            
    async def _force_preview_off_unlocked(self):
        """
        Fuerza el Preview Stream de la GoPro al estado OFF.

        Este método se usa antes de iniciar un nuevo streaming.

        ¿Por qué es necesario?

        La GoPro puede conservar internamente el estado de Preview
        aunque FastAPI haya sido reiniciado. En ese escenario:

            GoPro       -> Preview ON
            GoProManager -> streaming = False

        Si enviamos directamente otro ENABLE, la cámara puede
        responder HTTP 409 Conflict.

        Por eso siempre normalizamos primero la cámara a OFF.

        El sufijo "_unlocked" significa que este método NO adquiere
        self.lock. Debe ejecutarse desde otro método que ya tenga
        adquirido el lock.
        """

        # Si no existe una sesión abierta con la GoPro,
        # no hay nada que podamos detener.
        if self.gopro is None or not self.gopro.is_open:
            return

        try:

            print(
                "Normalizando GoPro: "
                "forzando Preview Stream OFF..."
            )

            response = (
                await self.gopro.http_command.set_preview_stream(
                    mode=constants.Toggle.DISABLE
                )
            )

            print(
                "Respuesta Preview OFF:",
                response.status,
            )

        except Exception as exc:

            # Para esta operación de normalización no queremos
            # detener todo el procedimiento por un fallo puntual.
            #
            # El ENABLE posterior será el que determine realmente
            # si la cámara está preparada para transmitir.
            print(
                "Advertencia al forzar Preview OFF:",
                exc,
            )

        # Dejamos tiempo al firmware de la GoPro para completar
        # el cambio de estado antes de enviar otro comando.
        await asyncio.sleep(0.75)
