import { env } from "../config/env";


/**
 * ============================================================
 * ApiError
 * ============================================================
 *
 * Error personalizado para las respuestas de FastAPI.
 *
 * Conservamos:
 *
 * - mensaje;
 * - código HTTP.
 *
 * Esto posteriormente nos permitirá distinguir:
 *
 * 409 -> conflicto de estado
 * 500 -> error interno
 * 404 -> recurso inexistente
 */
export class ApiError extends Error {
  status: number;

  constructor(
    message: string,
    status: number,
  ) {
    super(message);

    this.name = "ApiError";

    this.status = status;
  }
}


/**
 * Intenta obtener un mensaje entendible desde la estructura
 * de errores que utiliza FastAPI.
 *
 * FastAPI puede devolver:
 *
 * {
 *   "detail": "La GoPro no está conectada."
 * }
 *
 * o:
 *
 * {
 *   "detail": {
 *     "error": "RuntimeError",
 *     "message": "..."
 *   }
 * }
 */
function extractErrorMessage(
  payload: unknown,
  fallback: string,
): string {
  if (
    typeof payload !== "object" ||
    payload === null
  ) {
    return fallback;
  }

  const data = payload as {
    detail?: unknown;
  };


  /**
   * Primer caso:
   *
   * {
   *   "detail": "mensaje"
   * }
   */
  if (typeof data.detail === "string") {
    return data.detail;
  }


  /**
   * Segundo caso:
   *
   * {
   *   "detail": {
   *      "message": "mensaje"
   *   }
   * }
   */
  if (
    typeof data.detail === "object" &&
    data.detail !== null
  ) {
    const detail = data.detail as {
      message?: unknown;
    };

    if (typeof detail.message === "string") {
      return detail.message;
    }

    return JSON.stringify(
      data.detail,
    );
  }


  return fallback;
}


/**
 * ============================================================
 * apiRequest<T>
 * ============================================================
 *
 * Función HTTP genérica utilizada por todos nuestros módulos.
 *
 * El tipo genérico <T> representa la respuesta esperada.
 *
 * Ejemplo:
 *
 * const status =
 *   await apiRequest<StreamStatus>(
 *     "/stream/status"
 *   );
 */
export async function apiRequest<T>(
  endpoint: string,
  options: RequestInit = {},
): Promise<T> {
  /**
   * Si endpoint es:
   *
   *     /stream/status
   *
   * la URL final durante desarrollo será:
   *
   *     /api/stream/status
   */
  const url =
    `${env.apiBaseUrl}${endpoint}`;


  const response = await fetch(
    url,
    {
      ...options,

      /**
       * Todos nuestros endpoints actuales trabajan con JSON.
       */
      headers: {
        "Content-Type":
          "application/json",

        ...options.headers,
      },
    },
  );


  /**
   * Si FastAPI devolvió 4xx o 5xx:
   */
  if (!response.ok) {
    const fallback =
      `Error HTTP ${response.status}`;

    let message = fallback;

    try {
      const payload =
        await response.json();

      message =
        extractErrorMessage(
          payload,
          fallback,
        );
    } catch {
      /**
       * Si no era JSON dejamos el mensaje genérico.
       */
    }

    throw new ApiError(
      message,
      response.status,
    );
  }


  /**
   * Algunos endpoints podrían devolver HTTP 204
   * sin cuerpo.
   */
  if (response.status === 204) {
    return undefined as T;
  }


  /**
   * Si todo salió bien convertimos el JSON al tipo esperado.
   */
  return response.json() as Promise<T>;
}
