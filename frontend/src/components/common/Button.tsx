import type {
  ButtonHTMLAttributes,
  ReactNode,
} from "react";


interface ButtonProps
  extends ButtonHTMLAttributes<HTMLButtonElement> {
  children: ReactNode;

  variant?:
    | "primary"
    | "danger"
    | "secondary";
}


/**
 * Botón reutilizable para toda la plataforma.
 *
 * Más adelante recording, media y navigation utilizarán
 * exactamente este mismo componente.
 */
export function Button({
  children,

  variant = "secondary",

  className = "",

  ...props
}: ButtonProps) {
  return (
    <button
      className={
        `button button--${variant} ${className}`
      }
      {...props}
    >
      {children}
    </button>
  );
}
