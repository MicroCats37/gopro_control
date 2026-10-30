/**
 * ============================================================
 * Tipos del módulo Recording
 * ============================================================
 *
 * Estos tipos reflejan los datos enviados y recibidos
 * por nuestra API FastAPI.
 */


/**
 * Valores que FastAPI acepta en VideoConfig.
 */
export type VideoResolution =
    | "1080"
    | "2.7k"
    | "4k"
    | "5.3k";

export type VideoFps =
    | 24
    | 30
    | 60
    | 120
    | 240;

export type VideoLens =
    | "wide"
    | "linear"
    | "narrow"
    | "superview";

export type HypersmoothMode =
    | "off"
    | "low"
    | "high"
    | "boost";


/**
 * Body utilizado por:
 *
 * POST /camera/config/video
 */
export interface VideoConfigRequest {
    resolution: VideoResolution;

    fps: VideoFps;

    lens: VideoLens;

    hypersmooth: HypersmoothMode;

    gps: boolean;
}


/**
 * ============================================================
 * Valor formateado recibido desde Open GoPro
 * ============================================================
 *
 * gopro_manager._format_value() puede devolver un objeto:
 *
 * {
 *   name: "...",
 *   value: ...
 * }
 *
 * en vez de devolver solamente un string.
 */
export interface GoProFormattedValue {
    name?: string;

    value?:
    | string
    | number
    | boolean
    | null;
}


/**
 * Algunos valores del backend pueden venir como:
 *
 * string
 * number
 * boolean
 * null
 *
 * o como:
 *
 * {
 *   name: "...",
 *   value: ...
 * }
 */
export type GoProValue =
    | string
    | number
    | boolean
    | null
    | GoProFormattedValue;


/**
 * Respuesta real de:
 *
 * GET /camera/config/current
 */
export interface CurrentVideoConfig {
    ok: boolean;

    video: {
        resolution: GoProValue;

        fps: GoProValue;

        lens: GoProValue;

        hypersmooth: GoProValue;

        gps: GoProValue;

        aspect_ratio: GoProValue;
    };

    status: {
        encoding: GoProValue;

        gps_lock: GoProValue;

        video_duration: GoProValue;
    };
}


/**
 * Estado simplificado de la cámara.
 *
 * Corresponde a GET /camera/state.
 */
export interface CameraState {
    connected: boolean;

    ip?: string | null;

    recording?: boolean;

    gps_lock?: boolean;

    video_duration_s?: number;
}


/**
 * Solo necesitamos saber si STREAM está activo para impedir
 * que el operador intente grabar simultáneamente.
 */
export interface StreamStatus {
    streaming: boolean;
}


/**
 * Estructura genérica del timestamp generado por el backend.
 *
 * Actualmente contiene datos de UTC, time_ns y monotonic_ns.
 * Lo dejamos flexible para no romper TypeScript si después
 * añadimos otra referencia temporal.
 */
export interface CommandTimestamp {
    utc?: string;

    time_ns?: number;

    monotonic_ns?: number;

    [key: string]:
    | string
    | number
    | boolean
    | undefined;
}


/**
 * Respuesta de:
 *
 * POST /record/start
 * POST /record/stop
 */
export interface RecordingCommandResponse {
    ok: boolean;

    recording: boolean;

    status?: string;

    message?: string;

    timestamp_before_command?: CommandTimestamp;

    timestamp_after_response?: CommandTimestamp;

    command_round_trip_ms?: number;
}


/**
 * Operaciones que pueden encontrarse actualmente en curso.
 *
 * Esto nos permite bloquear botones mientras FastAPI responde.
 */
export type RecordingAction =
    | "configure"
    | "start"
    | "stop"
    | null;