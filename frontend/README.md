# Frontend (AGX)

## Integración con AGX Core

El frontend habla **solo** con la API Core de la AGX
(`http://<AGX>:8000/api/v1`). Nunca debe usar la IP privada de la NX.

Flujo recomendado del timeline:

```text
GET /api/v1/videos?session_id=<session_id>
        |
        v
elegir video_id
        |
        v
GET /api/v1/videos/{video_id}/frame-at?utc_ns=<utc>
        |
        v
frame_index + delta_ns + confidence
        |
        v
GET /api/v1/videos/{video_id}/frames/{frame_index}/context
        |
        +--> frame (PTS/UTC/timestamp_source/timestamp_quality)
        +--> gnss (interpolated/nearest/unavailable + calidad)
        +--> imu (nearest_sample + ventana opcional)
        +--> vibration (match + rms/peak/peak_to_peak)
        +--> events (exact_frame_match / temporal_match)
        +--> fusion (deltas, session_scoped, calidad global)
```

Endpoints:

| uso | endpoint |
| --- | --- |
| tiempo del frame | `GET /api/v1/videos/{video_id}/frames/{frame_index}/time` |
| UTC → frame | `GET /api/v1/videos/{video_id}/frame-at?utc_ns=` |
| contexto del frame | `GET /api/v1/videos/{video_id}/frames/{frame_index}/context` |
| contexto en un UTC | `GET /api/v1/fusion/context?utc_ns=&session_id=&video_id=&camera_id=` |

Ejemplo de reproducción sincronizada:

1. Cargar el MP4 con `playback_url` de `GET /api/v1/videos/{video_id}`.
2. En cada `timeupdate`, pedir `frame-at?utc_ns=` (o calcular el frame con
   `time`/`frame_count`) y después `context`.
3. Pintar `frame.frame_time_s` en el vídeo, `gnss` en el mapa,
   `imu.samples`/`vibration` en los gráficos y `events.items` en la línea
   de tiempo.
4. Si `gnss.available=false` o `session_scoped=false`, mostrarlo en la UI:
   el frame sigue siendo válido aunque falte telemetría.

`delta_ns` en `frame-at` es `utc_ns - frame_utc_ns` (positivo si el UTC
pedido cae después del frame). Los `frame_to_*_delta_ms` de `fusion` son
`frame_utc_ns - sample_utc_ns` (positivo si la muestra es anterior).
`context` devuelve HTTP `416` si `frame_index` está fuera de rango.

# React + TypeScript + Vite

This template provides a minimal setup to get React working in Vite with HMR and some ESLint rules.

Currently, two official plugins are available:

- [@vitejs/plugin-react](https://github.com/vitejs/vite-plugin-react/blob/main/packages/plugin-react) uses [Oxc](https://oxc.rs)
- [@vitejs/plugin-react-swc](https://github.com/vitejs/vite-plugin-react/blob/main/packages/plugin-react-swc) uses [SWC](https://swc.rs/)

## React Compiler

The React Compiler is not enabled on this template because of its impact on dev & build performances. To add it, see [this documentation](https://react.dev/learn/react-compiler/installation).

## Expanding the ESLint configuration

If you are developing a production application, we recommend updating the configuration to enable type-aware lint rules:

```js
export default defineConfig([
  globalIgnores(['dist']),
  {
    files: ['**/*.{ts,tsx}'],
    extends: [
      // Other configs...

      // Remove tseslint.configs.recommended and replace with this
      tseslint.configs.recommendedTypeChecked,
      // Alternatively, use this for stricter rules
      tseslint.configs.strictTypeChecked,
      // Optionally, add this for stylistic rules
      tseslint.configs.stylisticTypeChecked,

      // Other configs...
    ],
    languageOptions: {
      parserOptions: {
        project: ['./tsconfig.node.json', './tsconfig.app.json'],
        tsconfigRootDir: import.meta.dirname,
      },
      // other options...
    },
  },
])

```

You can also install [eslint-plugin-react-x](https://npmx.dev/package/eslint-plugin-react-x) and [eslint-plugin-react-dom](https://npmx.dev/package/eslint-plugin-react-dom) for React-specific lint rules:

```js
// eslint.config.js
import reactX from 'eslint-plugin-react-x'
import reactDom from 'eslint-plugin-react-dom'

export default defineConfig([
  globalIgnores(['dist']),
  {
    files: ['**/*.{ts,tsx}'],
    extends: [
      // Other configs...
      // Enable lint rules for React
      reactX.configs['recommended-typescript'],
      // Enable lint rules for React DOM
      reactDom.configs.recommended,
    ],
    languageOptions: {
      parserOptions: {
        project: ['./tsconfig.node.json', './tsconfig.app.json'],
        tsconfigRootDir: import.meta.dirname,
      },
      // other options...
    },
  },
])

```
