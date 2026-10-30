import { StreamControls } from "../features/streaming/components/StreamControls";
import { StreamPlayer } from "../features/streaming/components/StreamPlayer";
import { StreamStatus } from "../features/streaming/components/StreamStatus";

import { useStream } from "../features/streaming/hooks/useStream";

import "../features/streaming/streaming.css";


/**
 * Página principal de streaming.
 *
 * Importante:
 *
 * Esta página no conoce FastAPI, fetch, puertos ni direcciones.
 *
 * Simplemente consume useStream().
 */
export function StreamingPage() {
  const {
    backendOnline,

    cameraState,

    streamStatus,

    streamGeneration,

    action,

    error,

    connectCamera,

    startStream,

    stopStream,
  } = useStream();


  const streaming =
    streamStatus?.streaming ?? false;


  const cameraConnected =
    cameraState?.connected ?? false;


  return (
    <div className="streaming-page">
      <section className="page-heading">
        <div>
          <span className="page-heading__eyebrow">
            VIDEO EN TIEMPO REAL
          </span>

          <h2>
            GoPro Live Preview
          </h2>

          <p>
            Monitorización en tiempo real desde la
            GoPro HERO10 instalada en el tren.
          </p>
        </div>
      </section>


      <StreamStatus
        backendOnline={backendOnline}
        cameraState={cameraState}
        streamStatus={streamStatus}
      />


      {error && (
        <div
          className="error-banner"
          role="alert"
        >
          <strong>
            Error
          </strong>

          <span>
            {error}
          </span>
        </div>
      )}


      <StreamPlayer
        streaming={streaming}
        generation={streamGeneration}
      />


      <StreamControls
        backendOnline={backendOnline}
        cameraConnected={cameraConnected}
        streaming={streaming}
        action={action}
        onConnect={() => {
          void connectCamera();
        }}
        onStart={() => {
          void startStream();
        }}
        onStop={() => {
          void stopStream();
        }}
      />


      <section className="stream-details">
        <div>
          <span>
            GOPRO → JETSON
          </span>

          <strong>
            UDP / MPEG-TS
          </strong>
        </div>


        <div>
          <span>
            VIDEO
          </span>

          <strong>
            H.264 High
          </strong>
        </div>


        <div>
          <span>
            PREVIEW
          </span>

          <strong>
            1280 × 720 · 29.97 FPS
          </strong>
        </div>


        <div>
          <span>
            NAVEGADOR
          </span>

          <strong>
            WebRTC
          </strong>
        </div>
      </section>
    </div>
  );
}
