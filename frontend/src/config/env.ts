/**
 * ============================================================
 * Configuración central del frontend
 * ============================================================
 *
 * Aquí centralizamos URLs y parámetros que dependen del
 * entorno donde se ejecuta la aplicación.
 *
 * Los componentes React NO deberían contener directamente
 * IPs como:
 *
 *     192.168.18.17
 *
 * Eso hace que el proyecto sea mucho más fácil de mantener.
 */


/**
 * Dirección base utilizada para comunicarnos con FastAPI.
 *
 * Actualmente:
 *
 *     /api
 *
 * será procesado por el proxy configurado en vite.config.ts.
 */
const apiBaseUrl =
  import.meta.env.VITE_API_BASE_URL || "/api";


/**
 * Podemos configurar manualmente la dirección WebRTC
 * mediante .env.
 *
 * Si está vacía, la calculamos automáticamente.
 */
const configuredWebRtcUrl =
  import.meta.env.VITE_GOPRO_WEBRTC_URL?.trim();


/**
 * window.location.hostname contiene la IP o hostname
 * utilizado por el navegador para abrir React.
 *
 * Si entramos desde:
 *
 *     http://192.168.18.17:5173
 *
 * entonces:
 *
 *     window.location.hostname
 *
 * vale:
 *
 *     192.168.18.17
 *
 * Por lo tanto construiremos:
 *
 *     http://192.168.18.17:8889/gopro/
 */
const automaticWebRtcUrl =
  `http://${window.location.hostname}:8889/gopro/`;


/**
 * Exportamos una sola configuración para que el resto
 * del frontend pueda utilizarla.
 */
export const env = {
  apiBaseUrl,

  goproWebRtcUrl:
    configuredWebRtcUrl || automaticWebRtcUrl,
};
