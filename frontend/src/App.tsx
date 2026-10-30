import {
  BrowserRouter,
} from "react-router-dom";

import { AppLayout } from "./components/layout/AppLayout";
import { AppRouter } from "./router/AppRouter";


/**
 * Componente raíz del frontend.
 */
function App() {
  return (
    <BrowserRouter>
      <AppLayout>
        <AppRouter />
      </AppLayout>
    </BrowserRouter>
  );
}

export default App;
