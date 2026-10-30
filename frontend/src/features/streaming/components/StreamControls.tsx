import { Button } from "../../../components/common/Button";

import type {
  StreamAction,
} from "../types/streaming.types";


interface StreamControlsProps {
  backendOnline: boolean;

  cameraConnected: boolean;

  streaming: boolean;

  action: StreamAction;

  onConnect: () => void;

  onStart: () => void;

  onStop: () => void;
}


/**
 * Controles utilizados por el operador.
 *
 * Bloqueamos botones cuando existe una petición en curso para
 * evitar mandar START o STOP varias veces seguidas.
 */
export function StreamControls({
  backendOnline,
  cameraConnected,
  streaming,
  action,
  onConnect,
  onStart,
  onStop,
}: StreamControlsProps) {
  const busy =
    action !== null;


  return (
    <section className="stream-controls">
      <Button
        onClick={onConnect}
        disabled={
          busy ||
          !backendOnline ||
          cameraConnected
        }
      >
        {action === "connect"
          ? "Conectando..."
          : cameraConnected
            ? "GoPro conectada"
            : "Conectar GoPro"}
      </Button>


      <Button
        variant="primary"
        onClick={onStart}
        disabled={
          busy ||
          streaming ||
          !backendOnline ||
          !cameraConnected
        }
      >
        {action === "start"
          ? "Iniciando..."
          : "Iniciar transmisión"}
      </Button>


      <Button
        variant="danger"
        onClick={onStop}
        disabled={
          busy ||
          !streaming ||
          !backendOnline
        }
      >
        {action === "stop"
          ? "Deteniendo..."
          : "Detener transmisión"}
      </Button>
    </section>
  );
}
