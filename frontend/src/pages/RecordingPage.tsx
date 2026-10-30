import { RecordingConfig } from "../features/recording/components/RecordingConfig";

import { RecordingControls } from "../features/recording/components/RecordingControls";

import { RecordingStatus } from "../features/recording/components/RecordingStatus";

import { useRecording } from "../features/recording/hooks/useRecording";

import "../features/recording/recording.css";


/**
 * ============================================================
 * RecordingPage
 * ============================================================
 *
 * Esta página controla exclusivamente grabación de alta
 * velocidad en la SD de la GoPro.
 *
 * No maneja streaming WebRTC.
 * No maneja descarga.
 */
export function RecordingPage() {
    const {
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
    } = useRecording();


    const connected =
        cameraState?.connected ?? false;

    const recording =
        cameraState?.recording ?? false;


    /**
     * La configuración no debe modificarse mientras:
     *
     * - GoPro está desconectada;
     * - está grabando;
     * - STREAM está activo;
     * - existe otra operación pendiente.
     */
    const configDisabled =
        !connected ||
        recording ||
        streaming ||
        action !== null;


    return (
        <div className="recording-page">
            <section className="page-heading">
                <div>
                    <span className="page-heading__eyebrow">
                        CAPTURE MODE
                    </span>

                    <h2>
                        Grabación GoPro
                    </h2>

                    <p>
                        Configuración y control de grabación
                        de alta velocidad en la HERO10.
                    </p>
                </div>
            </section>


            <RecordingStatus
                cameraState={cameraState}
                currentConfig={currentConfig}
                streaming={streaming}
                lastCommand={lastCommand}
            />


            {streaming && (
                <div className="warning-banner">
                    <strong>
                        STREAM activo
                    </strong>

                    <span>
                        Detén la transmisión antes de iniciar
                        una grabación.
                    </span>
                </div>
            )}


            {error && (
                <div
                    className="error-banner"
                    role="alert"
                >
                    <strong>Error</strong>

                    <span>{error}</span>
                </div>
            )}


            {successMessage && (
                <div className="success-banner">
                    {successMessage}
                </div>
            )}


            <RecordingConfig
                config={formConfig}

                setConfig={setFormConfig}

                disabled={configDisabled}

                configuring={
                    action === "configure"
                }

                onApply={() => {
                    void applyConfig();
                }}
            />


            <RecordingControls
                connected={connected}

                recording={recording}

                streaming={streaming}

                action={action}

                onStart={() => {
                    void startRecording();
                }}

                onStop={() => {
                    void stopRecording();
                }}
            />
        </div>
    );
}