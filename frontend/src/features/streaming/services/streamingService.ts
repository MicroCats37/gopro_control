import { apiRequest } from "../../../api/httpClient";

import type {
  CameraConnectResponse,
  CameraState,
  HealthResponse,
  StreamStartResponse,
  StreamStatus,
  StreamStopResponse,
} from "../types/streaming.types";


/**
 * ============================================================
 * streamingService
 * ============================================================
 *
 * Este archivo es el único responsable de conocer las rutas
 * HTTP relacionadas con streaming.
 *
 * Los componentes React no deben llamar fetch() directamente.
 *
 * Arquitectura:
 *
 * Componente
 *    ↓
 * useStream()
 *    ↓
 * streamingService
 *    ↓
 * apiRequest()
 *    ↓
 * FastAPI
 */

export const streamingService = {
  /**
   * Verifica si FastAPI está disponible.
   */
  getHealth(): Promise<HealthResponse> {
    return apiRequest<HealthResponse>(
      "/health",
    );
  },


  /**
   * Abre la sesión WiredGoPro en el backend.
   */
  connectCamera(): Promise<CameraConnectResponse> {
    return apiRequest<CameraConnectResponse>(
      "/camera/connect",
      {
        method: "POST",
      },
    );
  },


  /**
   * Consulta el estado actual de la cámara.
   */
  getCameraState(): Promise<CameraState> {
    return apiRequest<CameraState>(
      "/camera/state",
    );
  },


  /**
   * Inicia toda la cadena:
   *
   * GoPro Preview
   *      ↓
   * UDP
   *      ↓
   * FFmpeg
   *      ↓
   * RTSP
   *      ↓
   * MediaMTX
   *      ↓
   * WebRTC
   */
  startStream(): Promise<StreamStartResponse> {
    return apiRequest<StreamStartResponse>(
      "/stream/start",
      {
        method: "POST",
      },
    );
  },


  /**
   * Detiene Preview y FFmpeg.
   */
  stopStream(): Promise<StreamStopResponse> {
    return apiRequest<StreamStopResponse>(
      "/stream/stop",
      {
        method: "POST",
      },
    );
  },


  /**
   * Consulta el estado del pipeline.
   */
  getStreamStatus(): Promise<StreamStatus> {
    return apiRequest<StreamStatus>(
      "/stream/status",
    );
  },
};
