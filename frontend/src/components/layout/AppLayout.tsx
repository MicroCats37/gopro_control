import type {
  ReactNode,
} from "react";

import {
  NavLink,
} from "react-router-dom";


interface AppLayoutProps {
  children: ReactNode;
}


/**
 * Layout principal.
 *
 * Desde aquí el operador puede cambiar entre los diferentes
 * subsistemas sin recargar la página.
 */
export function AppLayout({
  children,
}: AppLayoutProps) {
  return (
    <div className="app-shell">
      <header className="app-header">
        <div>
          <span className="app-header__eyebrow">
            NVIDIA JETSON AGX ORIN
          </span>

          <h1>
            Train Vision System
          </h1>
        </div>


        <nav className="app-nav">
          <NavLink
            to="/"

            end

            className={({
              isActive,
            }) =>
              isActive
                ? "app-nav__link app-nav__link--active"
                : "app-nav__link"
            }
          >
            Streaming
          </NavLink>


          <NavLink
            to="/recording"

            className={({
              isActive,
            }) =>
              isActive
                ? "app-nav__link app-nav__link--active"
                : "app-nav__link"
            }
          >
            Grabación
          </NavLink>
        </nav>


        <span className="app-header__device">
          GoPro HERO10
        </span>
      </header>


      <main className="app-main">
        {children}
      </main>
    </div>
  );
}