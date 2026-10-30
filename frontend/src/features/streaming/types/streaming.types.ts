/**
 * ============================================================
 * Tipos del módulo Streaming
 * ============================================================
 *
 * Aquí describimos las respuestas que recibimos desde FastAPI.
 *
 * La ventaja de TypeScript es que si más adelante cambiamos
 * el backend, el compilador nos ayudará a detectar qué partes
 * del frontend debemos actualizar.
 */


/**
 * Respuesta de:
 *
 * GET /health
 */
export interface HealthResponse {
  service: string;
  status: string;
}


/**
 * Estado de la GoPro.
 *
 * Algunos campos son opcionales porque el backend puede
 * devolver más o menos información dependiendo de si la
 * cámara está conectada.
 */
export interface CameraState {
  connected: boolean;

  ip?: string | null;

  recording?: boolean;

  gps_lock?: boolean;

  video_duration_s?: number;

  status?: string;
}


/**
 * Respuesta de:
 *
 * POST /camera/connect
 *
 * Dejamos propiedades adicionales permitidas porque nuestro
 * backend podría devolver datos extra sin que el frontend
 * deje de compilar.
 */
export interface CameraConnectResponse {
  connected?: boolean;
  ip?: string;
  message?: string;

  [key: string]: unknown;
}


/**
 * Respuesta de:
 *
 * POST /stream/start
 */
export interface StreamStartResponse {
  ok: boolean;

  message: string;

  streaming: boolean;

  source: {
    transport: string;
    container: string;
    video: string;
    resolution: string;
    fps: number;
    udp_port: number;
  };

  mediamtx: {
    path: string;
    rtsp_publish: string;
    webrtc_path: string;
    whep_path: string;
  };
}


/**
 * Respuesta actual de:
 *
 * GET /stream/status
 */
export interface StreamStatus {
  streaming: boolean;

  ffmpeg_running: boolean;

  udp_port: number;

  rtsp_publish: string;

  webrtc_path: string;

  whep_path: string;

  /**
   * Estos campos quedan opcionales porque podemos agregarlos
   * posteriormente al backend sin romper el frontend actual.
   */
  mediamtx_online?: boolean;

  gopro_preview_requested?: boolean;
}


/**
 * Respuesta de:
 *
 * POST /stream/stop
 */
export interface StreamStopResponse {
  ok: boolean;

  message: string;

  streaming: boolean;

  preview_error?: string | null;
}


/**
 * Operación que actualmente está ejecutando la interfaz.
 *
 * La usamos para bloquear botones mientras esperamos la
 * respuesta de FastAPI.
 */
export type StreamAction =
  | "connect"
  | "start"
  | "stop"
  | null;
