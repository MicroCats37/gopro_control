import { StrictMode } from "react";
import { createRoot } from "react-dom/client";

import App from "./App";

/**
 * Los estilos se importan una sola vez desde el punto
 * de entrada principal de React.
 */
import "./styles/variables.css";
import "./styles/globals.css";


/**
 * ============================================================
 * Punto de entrada de React
 * ============================================================
 *
 * index.html contiene:
 *
 *     <div id="root"></div>
 *
 * React toma ese elemento y monta dentro de él toda
 * nuestra aplicación.
 */

createRoot(
  document.getElementById("root")!,
).render(
  <StrictMode>
    <App />
  </StrictMode>,
);