import { apiRequest } from "../../../api/httpClient";

import type {
    CameraState,
    CurrentVideoConfig,
    RecordingCommandResponse,
    StreamStatus,
    VideoConfigRequest,
} from "../types/recording.types";


/**
 * ============================================================
 * recordingService
 * ============================================================
 *
 * Centraliza todos los endpoints utilizados por el módulo
 * Recording.
 *
 * Los componentes React no hacen fetch() directamente.
 */
export const recordingService = {
    /**
     * Consulta la configuración real actualmente cargada
     * en la GoPro.
     */
    getCurrentConfig():
        Promise<CurrentVideoConfig> {
        return apiRequest<CurrentVideoConfig>(
            "/camera/config/current",
        );
    },


    /**
     * Envía una nueva configuración de video.
     */
    configureVideo(
        config: VideoConfigRequest,
    ): Promise<unknown> {
        return apiRequest(
            "/camera/config/video",
            {
                method: "POST",

                body: JSON.stringify(config),
            },
        );
    },


    /**
     * Obtiene el estado real de la cámara.
     *
     * Nos permite saber:
     *
     * - si está conectada;
     * - si está grabando;
     * - duración;
     * - GPS lock.
     */
    getCameraState():
        Promise<CameraState> {
        return apiRequest<CameraState>(
            "/camera/state",
        );
    },


    /**
     * Comprobamos STREAM porque la cámara no debe grabar
     * mientras Preview Stream está activo.
     */
    getStreamStatus():
        Promise<StreamStatus> {
        return apiRequest<StreamStatus>(
            "/stream/status",
        );
    },


    /**
     * Abre el shutter y comienza la grabación.
     */
    startRecording():
        Promise<RecordingCommandResponse> {
        return apiRequest<RecordingCommandResponse>(
            "/record/start",
            {
                method: "POST",
            },
        );
    },


    /**
     * Cierra el shutter y finaliza la grabación.
     */
    stopRecording():
        Promise<RecordingCommandResponse> {
        return apiRequest<RecordingCommandResponse>(
            "/record/stop",
            {
                method: "POST",
            },
        );
    },
};