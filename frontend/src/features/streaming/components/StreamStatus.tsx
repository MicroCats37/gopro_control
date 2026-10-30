import { StatusBadge } from "../../../components/common/StatusBadge";

import type {
  CameraState,
  StreamStatus as StreamStatusType,
} from "../types/streaming.types";


interface StreamStatusProps {
  backendOnline: boolean;

  cameraState: CameraState | null;

  streamStatus: StreamStatusType | null;
}


/**
 * Muestra cada capa de nuestra arquitectura.
 *
 * Esto es especialmente útil para diagnóstico:
 *
 * Backend
 *   ↓
 * GoPro
 *   ↓
 * Preview
 *   ↓
 * FFmpeg
 *   ↓
 * MediaMTX
 */
export function StreamStatus({
  backendOnline,
  cameraState,
  streamStatus,
}: StreamStatusProps) {
  const cameraConnected =
    cameraState?.connected ?? false;

  const streaming =
    streamStatus?.streaming ?? false;

  const ffmpegRunning =
    streamStatus?.ffmpeg_running ?? false;


  /**
   * Tu /stream/status todavía no devuelve explícitamente
   * mediamtx_online.
   *
   * Como start_stream() ya verifica MediaMTX antes de poner
   * streaming=True, podemos usar ese dato temporalmente.
   */
  const mediaMtxOnline =
    streamStatus?.mediamtx_online ??
    streaming;


  return (
    <section className="status-grid">
      <article className="status-card">
        <span className="status-card__label">
          Backend
        </span>

        <StatusBadge
          active={backendOnline}
          activeText="ONLINE"
          inactiveText="OFFLINE"
        />
      </article>


      <article className="status-card">
        <span className="status-card__label">
          GoPro
        </span>

        <StatusBadge
          active={cameraConnected}
          activeText="CONECTADA"
          inactiveText="DESCONECTADA"
        />

        {cameraState?.ip && (
          <small>
            {cameraState.ip}
          </small>
        )}
      </article>


      <article className="status-card">
        <span className="status-card__label">
          Preview
        </span>

        <StatusBadge
          active={streaming}
          activeText="ACTIVO"
          inactiveText="DETENIDO"
        />
      </article>


      <article className="status-card">
        <span className="status-card__label">
          FFmpeg
        </span>

        <StatusBadge
          active={ffmpegRunning}
          activeText="ACTIVO"
          inactiveText="DETENIDO"
        />
      </article>


      <article className="status-card">
        <span className="status-card__label">
          MediaMTX
        </span>

        <StatusBadge
          active={mediaMtxOnline}
          activeText="ONLINE"
          inactiveText="OFFLINE"
        />
      </article>
    </section>
  );
}
