import {
  Navigate,
  Route,
  Routes,
} from "react-router-dom";

import { RecordingPage } from "../pages/RecordingPage";
import { StreamingPage } from "../pages/StreamingPage";


/**
 * Router principal.
 *
 * /
 *      -> Streaming
 *
 * /recording
 *      -> Grabación
 *
 * Después tendremos:
 *
 * /media
 * /navigation
 * /events
 */
export function AppRouter() {
  return (
    <Routes>
      <Route
        path="/"
        element={
          <StreamingPage />
        }
      />


      <Route
        path="/recording"
        element={
          <RecordingPage />
        }
      />


      <Route
        path="*"
        element={
          <Navigate
            to="/"
            replace
          />
        }
      />
    </Routes>
  );
}
