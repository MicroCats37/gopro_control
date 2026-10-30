interface StatusBadgeProps {
  active: boolean;

  activeText: string;

  inactiveText: string;
}


/**
 * Indicador visual de estado.
 *
 * Ejemplos:
 *
 * ● ONLINE
 * ● OFFLINE
 *
 * ● CONECTADA
 * ● DESCONECTADA
 */
export function StatusBadge({
  active,
  activeText,
  inactiveText,
}: StatusBadgeProps) {
  return (
    <span
      className={
        active
          ? "status-badge status-badge--online"
          : "status-badge status-badge--offline"
      }
    >
      <span className="status-badge__dot" />

      {active
        ? activeText
        : inactiveText}
    </span>
  );
}
