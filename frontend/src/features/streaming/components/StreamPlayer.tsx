import { env } from "../../../config/env";


interface StreamPlayerProps {
  streaming: boolean;

  generation: number;
}


/**
 * ============================================================
 * StreamPlayer
 * ============================================================
 *
 * MediaMTX ya realiza:
 *
 * RTSP
 *   ↓
 * WebRTC
 *   ↓
 * navegador
 *
 * En esta primera versión utilizamos su reproductor WebRTC
 * mediante iframe.
 *
 * Más adelante podemos reemplazar SOLO este componente por
 * una implementación WHEP nativa sin modificar useStream(),
 * FastAPI ni el resto de la interfaz.
 */
export function StreamPlayer({
  streaming,
  generation,
}: StreamPlayerProps) {
  /**
   * Si el backend indica que no existe streaming, no queremos
   * que el iframe esté intentando conectarse continuamente.
   */
  if (!streaming) {
    return (
      <div className="stream-player stream-player--offline">
        <div>
          <strong>
            Transmisión detenida
          </strong>

          <p>
            Inicia el streaming para visualizar la GoPro.
          </p>
        </div>
      </div>
    );
  }


  return (
    <div className="stream-player">
      <iframe
        /**
         * Cada START incrementa generation.
         *
         * Esto obliga a React a destruir el reproductor anterior
         * y crear una nueva sesión WebRTC.
         */
        key={generation}

        src={env.goproWebRtcUrl}

        title="GoPro HERO10 Live Stream"

        allow="
          autoplay;
          fullscreen;
          picture-in-picture
        "

        allowFullScreen
      />
    </div>
  );
}
