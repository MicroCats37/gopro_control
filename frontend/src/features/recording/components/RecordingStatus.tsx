import { StatusBadge } from "../../../components/common/StatusBadge";

import type {
    CameraState,
    CurrentVideoConfig,
    GoProValue,
    RecordingCommandResponse,
} from "../types/recording.types";


interface RecordingStatusProps {
    cameraState: CameraState | null;

    currentConfig: CurrentVideoConfig | null;

    streaming: boolean;

    lastCommand:
    RecordingCommandResponse | null;
}


/**
 * ============================================================
 * formatDuration
 * ============================================================
 *
 * Convierte segundos a:
 *
 * HH:MM:SS
 */
function formatDuration(
    seconds: number,
): string {
    const safeSeconds =
        Math.max(
            0,
            Math.floor(seconds),
        );

    const hours =
        Math.floor(
            safeSeconds / 3600,
        );

    const minutes =
        Math.floor(
            (safeSeconds % 3600) / 60,
        );

    const remainingSeconds =
        safeSeconds % 60;


    return [
        hours,
        minutes,
        remainingSeconds,
    ]
        .map(
            (value) =>
                String(value).padStart(2, "0"),
        )
        .join(":");
}


/**
 * ============================================================
 * formatGoProValue
 * ============================================================
 *
 * Open GoPro puede entregarnos valores de dos maneras:
 *
 * Caso simple:
 *
 *     "1080"
 *
 *     240
 *
 * Caso objeto:
 *
 *     {
 *       name: "RESOLUTION_1080",
 *       value: 9
 *     }
 *
 * React NO puede renderizar un objeto directamente.
 *
 * Por eso convertimos cualquier valor recibido desde
 * FastAPI a un string seguro para mostrarlo en pantalla.
 */
function formatGoProValue(
    data: GoProValue,
): string {
    /**
     * Sin información.
     */
    if (
        data === null ||
        data === undefined
    ) {
        return "—";
    }


    /**
     * Valores simples.
     */
    if (
        typeof data === "string" ||
        typeof data === "number" ||
        typeof data === "boolean"
    ) {
        return String(data);
    }


    /**
     * Si recibimos:
     *
     * {
     *   name: "...",
     *   value: ...
     * }
     *
     * preferimos mostrar name porque normalmente es
     * más descriptivo que el ID numérico.
     */
    if (
        typeof data === "object"
    ) {
        if (
            data.name !== undefined &&
            data.name !== null
        ) {
            return String(data.name);
        }


        if (
            data.value !== undefined &&
            data.value !== null
        ) {
            return String(data.value);
        }
    }


    return "—";
}


/**
 * ============================================================
 * RecordingStatus
 * ============================================================
 *
 * Muestra el estado operacional de la GoPro y la
 * configuración real leída desde la cámara.
 */
export function RecordingStatus({
    cameraState,
    currentConfig,
    streaming,
    lastCommand,
}: RecordingStatusProps) {
    const connected =
        cameraState?.connected ?? false;

    const recording =
        cameraState?.recording ?? false;

    const duration =
        cameraState?.video_duration_s ?? 0;


    return (
        <>
            {/*
       * ======================================================
       * Estado general
       * ======================================================
       */}
            <section className="recording-status-grid">

                <article className="status-card">
                    <span className="status-card__label">
                        GoPro
                    </span>

                    <StatusBadge
                        active={connected}
                        activeText="CONECTADA"
                        inactiveText="DESCONECTADA"
                    />
                </article>


                <article className="status-card">
                    <span className="status-card__label">
                        Grabación
                    </span>

                    <StatusBadge
                        active={recording}
                        activeText="REC"
                        inactiveText="DETENIDA"
                    />
                </article>


                <article className="status-card">
                    <span className="status-card__label">
                        Duración
                    </span>

                    <strong className="recording-duration">
                        {formatDuration(duration)}
                    </strong>
                </article>


                <article className="status-card">
                    <span className="status-card__label">
                        GPS Lock
                    </span>

                    <StatusBadge
                        active={
                            cameraState?.gps_lock ??
                            false
                        }
                        activeText="LOCK"
                        inactiveText="SIN LOCK"
                    />
                </article>


                <article className="status-card">
                    <span className="status-card__label">
                        Streaming
                    </span>

                    <StatusBadge
                        active={streaming}
                        activeText="ACTIVO"
                        inactiveText="DETENIDO"
                    />
                </article>

            </section>


            {/*
       * ======================================================
       * Configuración REAL leída desde la GoPro
       * ======================================================
       */}
            {currentConfig && (
                <section className="current-config">

                    <div>
                        <span>
                            Resolución actual
                        </span>

                        <strong>
                            {formatGoProValue(
                                currentConfig.video.resolution,
                            )}
                        </strong>
                    </div>


                    <div>
                        <span>
                            FPS actual
                        </span>

                        <strong>
                            {formatGoProValue(
                                currentConfig.video.fps,
                            )}
                        </strong>
                    </div>


                    <div>
                        <span>
                            Lente
                        </span>

                        <strong>
                            {formatGoProValue(
                                currentConfig.video.lens,
                            )}
                        </strong>
                    </div>


                    <div>
                        <span>
                            HyperSmooth
                        </span>

                        <strong>
                            {formatGoProValue(
                                currentConfig.video.hypersmooth,
                            )}
                        </strong>
                    </div>


                    <div>
                        <span>
                            GPS
                        </span>

                        <strong>
                            {formatGoProValue(
                                currentConfig.video.gps,
                            )}
                        </strong>
                    </div>


                    <div>
                        <span>
                            Aspect Ratio
                        </span>

                        <strong>
                            {formatGoProValue(
                                currentConfig.video.aspect_ratio,
                            )}
                        </strong>
                    </div>

                </section>
            )}


            {/*
       * ======================================================
       * Métrica del último comando START / STOP
       * ======================================================
       */}
            {lastCommand?.command_round_trip_ms !==
                undefined && (
                    <div className="command-metric">
                        Último comando GoPro:

                        <strong>
                            {" "}
                            {lastCommand.command_round_trip_ms.toFixed(
                                1,
                            )} ms
                        </strong>
                    </div>
                )}
        </>
    );
}