import {
  useCallback,
  useEffect,
  useState,
} from "react";

import { streamingService } from "../services/streamingService";

import type {
  CameraState,
  StreamAction,
  StreamStatus,
} from "../types/streaming.types";


/**
 * Cada cuánto tiempo React consulta nuevamente el backend.
 *
 * 2000 ms = 2 segundos.
 *
 * Esto NO afecta al video.
 * El video WebRTC viaja por otro canal.
 */
const POLLING_INTERVAL_MS = 2000;


/**
 * ============================================================
 * useStream
 * ============================================================
 *
 * Este hook contiene la lógica del módulo.
 *
 * Se encarga de:
 *
 * - comprobar FastAPI;
 * - comprobar GoPro;
 * - consultar streaming;
 * - conectar cámara;
 * - iniciar stream;
 * - detener stream;
 * - manejar errores;
 * - actualizar estados periódicamente.
 */
export function useStream() {
  const [
    backendOnline,
    setBackendOnline,
  ] = useState(false);


  const [
    cameraState,
    setCameraState,
  ] = useState<CameraState | null>(
    null,
  );


  const [
    streamStatus,
    setStreamStatus,
  ] = useState<StreamStatus | null>(
    null,
  );


  const [
    action,
    setAction,
  ] = useState<StreamAction>(null);


  const [
    error,
    setError,
  ] = useState<string | null>(null);


  /**
   * Cada nuevo START incrementa este número.
   *
   * Lo utilizaremos para forzar que React vuelva a crear
   * el reproductor WebRTC.
   */
  const [
    streamGeneration,
    setStreamGeneration,
  ] = useState(0);


  /**
   * ==========================================================
   * refreshStatus
   * ==========================================================
   *
   * Actualiza los estados principales del sistema.
   */
  const refreshStatus = useCallback(
    async () => {
      /**
       * Primero comprobamos si FastAPI responde.
       */
      try {
        await streamingService.getHealth();

        setBackendOnline(true);
      } catch {
        setBackendOnline(false);

        /**
         * Si el backend está caído no seguimos enviando
         * peticiones adicionales.
         */
        return;
      }


      /**
       * Consultamos cámara y streaming en paralelo.
       *
       * allSettled permite que una petición falle sin cancelar
       * la otra.
       *
       * Esto es útil porque /camera/state puede fallar si la
       * cámara todavía no está conectada.
       */
      const [
        streamResult,
        cameraResult,
      ] = await Promise.allSettled([
        streamingService.getStreamStatus(),
        streamingService.getCameraState(),
      ]);


      if (
        streamResult.status ===
        "fulfilled"
      ) {
        setStreamStatus(
          streamResult.value,
        );
      }


      if (
        cameraResult.status ===
        "fulfilled"
      ) {
        setCameraState(
          cameraResult.value,
        );
      } else {
        /**
         * Si FastAPI responde pero /camera/state falla,
         * consideramos que la cámara no está conectada.
         */
        setCameraState({
          connected: false,
        });
      }
    },
    [],
  );


  /**
   * ==========================================================
   * Polling automático
   * ==========================================================
   *
   * Al abrir la página:
   *
   * 1. consultamos inmediatamente;
   * 2. repetimos cada 2 segundos.
   */
  useEffect(() => {
    void refreshStatus();

    const timer =
      window.setInterval(
        () => {
          void refreshStatus();
        },
        POLLING_INTERVAL_MS,
      );


    /**
     * Cuando React destruya esta página eliminamos el timer
     * para evitar procesos innecesarios.
     */
    return () => {
      window.clearInterval(timer);
    };
  }, [refreshStatus]);


  /**
   * ==========================================================
   * Conectar GoPro
   * ==========================================================
   */
  const connectCamera = async () => {
    setError(null);

    setAction("connect");

    try {
      await streamingService.connectCamera();

      await refreshStatus();
    } catch (caughtError) {
      const message =
        caughtError instanceof Error
          ? caughtError.message
          : "No se pudo conectar la GoPro.";

      setError(message);
    } finally {
      setAction(null);
    }
  };


  /**
   * ==========================================================
   * Iniciar streaming
   * ==========================================================
   */
  const startStream = async () => {
    setError(null);

    setAction("start");

    try {
      await streamingService.startStream();

      /**
       * Creamos una nueva sesión visual WebRTC.
       */
      setStreamGeneration(
        (current) => current + 1,
      );

      await refreshStatus();
    } catch (caughtError) {
      const message =
        caughtError instanceof Error
          ? caughtError.message
          : "No se pudo iniciar el streaming.";

      setError(message);
    } finally {
      setAction(null);
    }
  };


  /**
   * ==========================================================
   * Detener streaming
   * ==========================================================
   */
  const stopStream = async () => {
    setError(null);

    setAction("stop");

    try {
      await streamingService.stopStream();

      await refreshStatus();
    } catch (caughtError) {
      const message =
        caughtError instanceof Error
          ? caughtError.message
          : "No se pudo detener el streaming.";

      setError(message);
    } finally {
      setAction(null);
    }
  };


  return {
    backendOnline,

    cameraState,

    streamStatus,

    streamGeneration,

    action,

    error,

    connectCamera,

    startStream,

    stopStream,

    refreshStatus,
  };
}
