import {
    useCallback,
    useEffect,
    useState,
} from "react";

import { recordingService } from "../services/recordingService";

import type {
    CameraState,
    CurrentVideoConfig,
    RecordingAction,
    RecordingCommandResponse,
    VideoConfigRequest,
} from "../types/recording.types";


/**
 * Configuración inicial propuesta para la prueba de chispas.
 *
 * Estos valores solo representan el formulario inicial.
 * La configuración real siempre se consulta a la GoPro.
 */
const DEFAULT_CONFIG: VideoConfigRequest = {
    resolution: "1080",
    fps: 240,
    lens: "wide",
    hypersmooth: "off",
    gps: true,
};


/**
 * Consultaremos el estado una vez por segundo mientras esta
 * página esté abierta.
 *
 * Así la duración de grabación y el estado REC se actualizan
 * sin necesidad de refrescar el navegador.
 */
const POLLING_INTERVAL_MS = 1000;


/**
 * ============================================================
 * useRecording
 * ============================================================
 *
 * Gestiona:
 *
 * - configuración del formulario;
 * - configuración real de GoPro;
 * - START;
 * - STOP;
 * - estado de grabación;
 * - duración;
 * - conflicto con STREAM;
 * - mensajes de error.
 */
export function useRecording() {
    const [
        formConfig,
        setFormConfig,
    ] = useState<VideoConfigRequest>(
        DEFAULT_CONFIG,
    );


    const [
        currentConfig,
        setCurrentConfig,
    ] = useState<CurrentVideoConfig | null>(
        null,
    );


    const [
        cameraState,
        setCameraState,
    ] = useState<CameraState | null>(
        null,
    );


    const [
        streaming,
        setStreaming,
    ] = useState(false);


    const [
        action,
        setAction,
    ] = useState<RecordingAction>(null);


    const [
        error,
        setError,
    ] = useState<string | null>(null);


    const [
        successMessage,
        setSuccessMessage,
    ] = useState<string | null>(null);


    /**
     * Conservamos la última respuesta START/STOP.
     *
     * Esto nos permite mostrar el command round trip
     * posteriormente.
     */
    const [
        lastCommand,
        setLastCommand,
    ] =
        useState<RecordingCommandResponse | null>(
            null,
        );


    /**
     * ----------------------------------------------------------
     * refreshState
     * ----------------------------------------------------------
     *
     * Estado ligero y periódico.
     *
     * No descargamos configuración completa cada segundo porque
     * no es necesario.
     */
    const refreshState = useCallback(
        async () => {
            const [
                cameraResult,
                streamResult,
            ] = await Promise.allSettled([
                recordingService.getCameraState(),

                recordingService.getStreamStatus(),
            ]);


            if (
                cameraResult.status ===
                "fulfilled"
            ) {
                setCameraState(
                    cameraResult.value,
                );
            } else {
                setCameraState({
                    connected: false,
                });
            }


            if (
                streamResult.status ===
                "fulfilled"
            ) {
                setStreaming(
                    streamResult.value.streaming,
                );
            }
        },
        [],
    );


    /**
     * ----------------------------------------------------------
     * loadCurrentConfig
     * ----------------------------------------------------------
     *
     * Consulta la configuración realmente cargada en la cámara.
     */
    const loadCurrentConfig =
        useCallback(
            async () => {
                try {
                    const config =
                        await recordingService.getCurrentConfig();

                    setCurrentConfig(config);
                } catch {
                    /**
                     * Si la cámara aún no está conectada simplemente
                     * dejamos la configuración actual en null.
                     */
                    setCurrentConfig(null);
                }
            },
            [],
        );


    /**
     * Al abrir la página hacemos una primera lectura.
     */
    useEffect(() => {
        void refreshState();

        void loadCurrentConfig();


        const timer =
            window.setInterval(
                () => {
                    void refreshState();
                },
                POLLING_INTERVAL_MS,
            );


        return () => {
            window.clearInterval(timer);
        };
    }, [
        refreshState,
        loadCurrentConfig,
    ]);


    /**
     * ----------------------------------------------------------
     * applyConfig
     * ----------------------------------------------------------
     */
    const applyConfig = async () => {
        setError(null);

        setSuccessMessage(null);

        setAction("configure");


        try {
            /**
             * Aunque el backend ya protege estos estados,
             * también evitamos una operación inválida desde UI.
             */
            if (streaming) {
                throw new Error(
                    "Detén la transmisión antes de configurar la cámara.",
                );
            }


            if (cameraState?.recording) {
                throw new Error(
                    "Detén la grabación antes de modificar la configuración.",
                );
            }


            await recordingService.configureVideo(
                formConfig,
            );


            /**
             * Después de modificar la cámara volvemos a leer el
             * estado real desde GoPro.
             */
            await loadCurrentConfig();


            setSuccessMessage(
                "Configuración aplicada correctamente.",
            );
        } catch (caughtError) {
            setError(
                caughtError instanceof Error
                    ? caughtError.message
                    : "No se pudo configurar la cámara.",
            );
        } finally {
            setAction(null);
        }
    };


    /**
     * ----------------------------------------------------------
     * START
     * ----------------------------------------------------------
     */
    const startRecording = async () => {
        setError(null);

        setSuccessMessage(null);

        setAction("start");


        try {
            if (streaming) {
                throw new Error(
                    "No se puede grabar mientras STREAM está activo.",
                );
            }


            const result =
                await recordingService.startRecording();


            setLastCommand(result);


            setSuccessMessage(
                "Grabación iniciada.",
            );


            await refreshState();
        } catch (caughtError) {
            setError(
                caughtError instanceof Error
                    ? caughtError.message
                    : "No se pudo iniciar la grabación.",
            );
        } finally {
            setAction(null);
        }
    };


    /**
     * ----------------------------------------------------------
     * STOP
     * ----------------------------------------------------------
     */
    const stopRecording = async () => {
        setError(null);

        setSuccessMessage(null);

        setAction("stop");


        try {
            const result =
                await recordingService.stopRecording();


            setLastCommand(result);


            setSuccessMessage(
                "Grabación detenida correctamente.",
            );


            await refreshState();

            /**
             * Volvemos a cargar también los estados internos
             * de la cámara después de finalizar.
             */
            await loadCurrentConfig();
        } catch (caughtError) {
            setError(
                caughtError instanceof Error
                    ? caughtError.message
                    : "No se pudo detener la grabación.",
            );
        } finally {
            setAction(null);
        }
    };


    return {
        formConfig,

        setFormConfig,

        currentConfig,

        cameraState,

        streaming,

        action,

        error,

        successMessage,

        lastCommand,

        applyConfig,

        startRecording,

        stopRecording,

        loadCurrentConfig,
    };
}