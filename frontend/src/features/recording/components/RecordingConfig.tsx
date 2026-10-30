import type {
    Dispatch,
    SetStateAction,
} from "react";

import { Button } from "../../../components/common/Button";

import type {
    HypersmoothMode,
    VideoConfigRequest,
    VideoFps,
    VideoLens,
    VideoResolution,
} from "../types/recording.types";


interface RecordingConfigProps {
    /**
     * Configuración actualmente seleccionada
     * en el formulario.
     */
    config: VideoConfigRequest;

    /**
     * Función que permite modificar el estado
     * del formulario desde este componente.
     */
    setConfig: Dispatch<
        SetStateAction<VideoConfigRequest>
    >;

    /**
     * Bloquea todos los controles cuando:
     *
     * - la GoPro está desconectada;
     * - está grabando;
     * - streaming está activo;
     * - existe otra operación en curso.
     */
    disabled: boolean;

    /**
     * Indica que estamos esperando la respuesta
     * de POST /camera/config/video.
     */
    configuring: boolean;

    /**
     * Acción ejecutada al pulsar:
     *
     * Aplicar configuración
     */
    onApply: () => void;
}


/**
 * ============================================================
 * RecordingConfig
 * ============================================================
 *
 * Formulario para configurar los parámetros de video
 * de la GoPro HERO10.
 *
 * Los valores corresponden al modelo VideoConfig
 * definido actualmente en FastAPI.
 */
export function RecordingConfig({
    config,
    setConfig,
    disabled,
    configuring,
    onApply,
}: RecordingConfigProps) {
    return (
        <section className="recording-panel">

            {/*
       * ======================================================
       * Encabezado
       * ======================================================
       */}
            <div className="recording-panel__header">
                <div>
                    <span className="section-eyebrow">
                        VIDEO
                    </span>

                    <h3>
                        Configuración de cámara
                    </h3>
                </div>
            </div>


            {/*
       * ======================================================
       * Parámetros de grabación
       * ======================================================
       */}
            <div className="config-grid">

                {/*
         * ----------------------------------------------------
         * Resolución
         * ----------------------------------------------------
         */}
                <label className="form-field">
                    <span>
                        Resolución
                    </span>

                    <select
                        value={config.resolution}
                        disabled={disabled}
                        onChange={(event) => {
                            const resolution =
                                event.target.value as VideoResolution;

                            setConfig((current) => ({
                                ...current,
                                resolution,
                            }));
                        }}
                    >
                        <option value="1080">
                            1080p
                        </option>

                        <option value="2.7k">
                            2.7K
                        </option>

                        <option value="4k">
                            4K
                        </option>

                        <option value="5.3k">
                            5.3K
                        </option>
                    </select>
                </label>


                {/*
         * ----------------------------------------------------
         * Frames por segundo
         * ----------------------------------------------------
         *
         * event.target.value siempre llega desde HTML como
         * string, por eso primero utilizamos Number().
         */}
                <label className="form-field">
                    <span>
                        FPS
                    </span>

                    <select
                        value={config.fps}
                        disabled={disabled}
                        onChange={(event) => {
                            const fps =
                                Number(event.target.value) as VideoFps;

                            setConfig((current) => ({
                                ...current,
                                fps,
                            }));
                        }}
                    >
                        <option value={24}>
                            24
                        </option>

                        <option value={30}>
                            30
                        </option>

                        <option value={60}>
                            60
                        </option>

                        <option value={120}>
                            120
                        </option>

                        <option value={240}>
                            240
                        </option>
                    </select>
                </label>


                {/*
         * ----------------------------------------------------
         * Lente digital
         * ----------------------------------------------------
         */}
                <label className="form-field">
                    <span>
                        Lente
                    </span>

                    <select
                        value={config.lens}
                        disabled={disabled}
                        onChange={(event) => {
                            const lens =
                                event.target.value as VideoLens;

                            setConfig((current) => ({
                                ...current,
                                lens,
                            }));
                        }}
                    >
                        <option value="wide">
                            Wide
                        </option>

                        <option value="linear">
                            Linear
                        </option>

                        <option value="narrow">
                            Narrow
                        </option>

                        <option value="superview">
                            SuperView
                        </option>
                    </select>
                </label>


                {/*
         * ----------------------------------------------------
         * HyperSmooth
         * ----------------------------------------------------
         */}
                <label className="form-field">
                    <span>
                        HyperSmooth
                    </span>

                    <select
                        value={config.hypersmooth}
                        disabled={disabled}
                        onChange={(event) => {
                            const hypersmooth =
                                event.target.value as HypersmoothMode;

                            setConfig((current) => ({
                                ...current,
                                hypersmooth,
                            }));
                        }}
                    >
                        <option value="off">
                            Off
                        </option>

                        <option value="low">
                            Low
                        </option>

                        <option value="high">
                            High
                        </option>

                        <option value="boost">
                            Boost
                        </option>
                    </select>
                </label>


                {/*
         * ----------------------------------------------------
         * GPS
         * ----------------------------------------------------
         */}
                <label className="gps-toggle">
                    <input
                        type="checkbox"
                        checked={config.gps}
                        disabled={disabled}
                        onChange={(event) => {
                            const gps =
                                event.target.checked;

                            setConfig((current) => ({
                                ...current,
                                gps,
                            }));
                        }}
                    />

                    <div>
                        <strong>
                            GPS
                        </strong>

                        <small>
                            Incluir telemetría GNSS de la GoPro
                        </small>
                    </div>
                </label>
            </div>


            {/*
       * ======================================================
       * Aplicar configuración
       * ======================================================
       */}
            <Button
                variant="primary"
                disabled={disabled}
                onClick={onApply}
            >
                {configuring
                    ? "Aplicando..."
                    : "Aplicar configuración"}
            </Button>

        </section>
    );
}