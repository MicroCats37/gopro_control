import { Button } from "../../../components/common/Button";

import type {
    RecordingAction,
} from "../types/recording.types";


interface RecordingControlsProps {
    connected: boolean;

    recording: boolean;

    streaming: boolean;

    action: RecordingAction;

    onStart: () => void;

    onStop: () => void;
}


/**
 * Controles principales de grabación.
 */
export function RecordingControls({
    connected,
    recording,
    streaming,
    action,
    onStart,
    onStop,
}: RecordingControlsProps) {
    const busy =
        action !== null;


    return (
        <section className="recording-controls">
            <Button
                variant="primary"

                disabled={
                    busy ||
                    !connected ||
                    recording ||
                    streaming
                }

                onClick={onStart}
            >
                {action === "start"
                    ? "Iniciando..."
                    : "● Iniciar grabación"}
            </Button>


            <Button
                variant="danger"

                disabled={
                    busy ||
                    !connected ||
                    !recording
                }

                onClick={onStop}
            >
                {action === "stop"
                    ? "Deteniendo..."
                    : "■ Detener grabación"}
            </Button>
        </section>
    );
}