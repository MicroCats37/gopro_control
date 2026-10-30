import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

/**
 * ============================================================
 * Configuración de Vite
 * ============================================================
 *
 * Vite cumple dos funciones durante desarrollo:
 *
 * 1. Servir el frontend React.
 *
 *      http://IP_JETSON:5173
 *
 * 2. Actuar como proxy hacia FastAPI.
 *
 * React llamará, por ejemplo:
 *
 *      /api/stream/start
 *
 * Vite recibirá esa petición y la enviará internamente a:
 *
 *      http://127.0.0.1:8000/stream/start
 *
 * De esta forma:
 *
 * - no escribimos la IP de FastAPI dentro de cada componente;
 * - evitamos problemas de CORS durante desarrollo;
 * - frontend y backend quedan desacoplados.
 */

export default defineConfig({
  plugins: [react()],

  server: {
    /**
     * Permite acceder al frontend desde otro equipo de la red.
     *
     * Por ejemplo desde tu PC:
     *
     * http://192.168.18.17:5173
     */
    host: "0.0.0.0",

    /**
     * Puerto del servidor de desarrollo React.
     */
    port: 5173,

    /**
     * Si 5173 ya está ocupado queremos que Vite falle,
     * no que cambie silenciosamente a 5174.
     */
    strictPort: true,

    proxy: {
      "/api": {
        /**
         * FastAPI se ejecuta en la misma Jetson mediante
         * gopro-api.service.
         */
        target: "http://127.0.0.1:8000",

        changeOrigin: true,

        /**
         * Eliminamos "/api" antes de enviar la petición
         * a FastAPI.
         *
         * React:
         *
         * /api/stream/start
         *
         * FastAPI recibe:
         *
         * /stream/start
         */
        rewrite: (path) => path.replace(/^\/api/, ""),
      },
    },
  },
});