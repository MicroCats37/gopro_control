#!/usr/bin/env python3
"""Preparación de releases inmutables del worker del pantógrafo.

El despliegue nuevo es **inmutable**: cada SHA se materializa en un
directorio propio y la activación es un cambio de puntero atómico. El
checkout de desarrollo (``/home/jetson/gopro_control``) queda intacto: es
sucio, tiene trabajo sin commitear y **no se toca**.

Layout::

    /home/jetson/releases/gopro_control/
        <sha>/              # release inmutable (export limpio del SHA)
        current -> <sha>    # puntero atómico (symlink en la AGX)
    /home/jetson/gopro_control/     # checkout de desarrollo: NUNCA se toca
    /etc/pantograph-worker.env      # configuración estable (fuera del release)
    /var/lib/pantograph/             # estado e informes (fuera del release)

La configuración y el estado viven **fuera** de los releases: si vivieran
dentro, cada release tendría su propia configuración y no habría rollback
posible.

**Esta herramienta no despliega nada por sí sola**: prepara, activa y
deshace. El reinicio del servicio y la comprobación de salud son costuras:
en la AGX se enchufan al ``systemctl`` y al endpoint de salud; en las
pruebas, a dobles de mentira. Ninguna orden toca la AGX por su cuenta.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tarfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

DEFAULT_RELEASES_DIR = Path("/home/jetson/releases/gopro_control")
DEFAULT_CHECKOUT_DIR = Path("/home/jetson/gopro_control")
DEFAULT_CONFIG_FILE = Path("/etc/pantograph-worker.env")
DEFAULT_STATE_DIR = Path("/var/lib/pantograph")
DEFAULT_SERVICE = "pantograph-worker.service"

#: Marca de un release ya materializado. Su contenido es sólo el SHA: el
#: release es inmutable y se puede comparar con `git archive` otra vez.
RELEASE_MARKER = ".pantograph-release"

HealthCheck = Callable[[], bool]
ServiceRestart = Callable[[], None]
GitRunner = Callable[..., int]


class ReleaseError(RuntimeError):
    """La preparación o la activación del release ha fallado."""


class HealthCheckFailed(ReleaseError):
    """La comprobación de salud ha fallado después de activar."""


class ActivationFailed(ReleaseError):
    """La activación ha fallado y se ha revertido."""


@dataclass(frozen=True)
class ReleaseLayout:
    """Dónde vive cada cosa.

    ``releases_dir`` es lo único que escribe la herramienta. El checkout de
    desarrollo sólo se **lee** (el repositorio de objetos de git), nunca se
    modifica.
    """

    releases_dir: Path = DEFAULT_RELEASES_DIR
    checkout_dir: Path = DEFAULT_CHECKOUT_DIR
    config_file: Path = DEFAULT_CONFIG_FILE
    state_dir: Path = DEFAULT_STATE_DIR
    service: str = DEFAULT_SERVICE

    @property
    def current_link(self) -> Path:
        return self.releases_dir / "current"

    def release_dir(self, sha: str) -> Path:
        return self.releases_dir / sha

    def validate(self) -> "ReleaseLayout":
        """Comprueba que la disposición es segura antes de tocar nada."""

        releases = self.releases_dir.resolve()
        checkout = self.checkout_dir.resolve()

        if releases == checkout or checkout in releases.parents:
            raise ReleaseError(
                "el directorio de releases no puede estar dentro del checkout "
                "de desarrollo: el checkout sucio no se toca"
            )

        for label, path in (
            ("configuración", self.config_file),
            ("estado", self.state_dir),
        ):
            resolved = path.resolve()
            if resolved == releases or releases in resolved.parents:
                raise ReleaseError(
                    f"la {label} tiene que vivir fuera de los releases: si no, "
                    "cada release tendría su propia configuración"
                )

        return self


@dataclass(frozen=True)
class ActivationResult:
    """Qué pasó al activar."""

    sha: str
    previous: str | None = None
    pointer_mode: str = "symlink"
    health_ok: bool = True
    restarted: bool = False
    rolled_back: bool = False


def run_git(args: Sequence[str], *, cwd: Path) -> int:
    """Ejecuta git en el checkout. Sólo **lee** el repositorio de objetos."""

    try:
        result = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            timeout=300,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReleaseError(f"no se pudo ejecutar git: {exc}") from exc

    if result.returncode != 0:
        detail = (result.stderr or b"").decode("utf-8", errors="replace").strip()
        raise ReleaseError(f"git {' '.join(args)} falló: {detail[:400]}")

    return result.returncode


def systemd_restart(service: str, *, sudo: bool = True) -> ServiceRestart:
    """El reinicio del servicio (es una costura: aquí se enchufa systemd)."""

    command = ["sudo", "systemctl", "restart", service] if sudo else [
        "systemctl",
        "restart",
        service,
    ]

    def restart() -> None:
        subprocess.run(command, check=True)

    return restart


def command_health_check(command: Sequence[str]) -> HealthCheck:
    """Comprobación de salud por comando (es una costura)."""

    def check() -> bool:
        try:
            result = subprocess.run(
                list(command),
                capture_output=True,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return result.returncode == 0

    return check


def _atomic_symlink(target: Path, link: Path) -> None:
    """Symlink + rename: el cambio es atómico."""

    temporary = link.with_name(f".{link.name}.tmp-{os.getpid()}")
    if temporary.is_symlink() or temporary.exists():
        temporary.unlink()
    os.symlink(target, temporary, target_is_directory=True)
    os.replace(temporary, link)


def _atomic_pointer_file(target: Path, link: Path) -> None:
    """Fichero de puntero + rename: el mismo cambio atómico, sin symlinks."""

    temporary = link.with_name(f".{link.name}.tmp-{os.getpid()}")
    temporary.write_text(f"{target}\n", encoding="utf-8")
    os.replace(temporary, link)


def write_pointer(target: Path, link: Path, *, prefer_symlink: bool = True) -> str:
    """Apunta ``link`` a ``target`` de forma atómica.

    En POSIX es un symlink (symlink + rename), que es lo que quiere el
    despliegue. Si el sistema no permite symlinks, cae a un fichero de
    puntero con la misma semántica atómica y lo dice. Devuelve el modo.
    """

    if prefer_symlink:
        try:
            _atomic_symlink(target, link)
            return "symlink"
        except OSError:
            pass

    _atomic_pointer_file(target, link)
    return "pointer-file"


def resolve_pointer(link: Path) -> Path | None:
    """A qué release apunta el puntero, o ``None`` si no hay ninguno."""

    if link.is_symlink():
        raw = Path(os.readlink(link))
        return raw if raw.is_absolute() else (link.parent / raw)

    if link.is_file():
        text = link.read_text(encoding="utf-8").strip()
        return Path(text) if text else None

    return None


def materialize(sha: str, layout: ReleaseLayout, *, git: GitRunner = run_git) -> Path:
    """Materializa el SHA en un directorio inmutable.

    El export sale del **repositorio de objetos** de git (``git archive``),
    así que el checkout de desarrollo no se lee ni se modifica. Si el
    release ya existe, se reutiliza: es inmutable.
    """

    layout.validate()
    target = layout.release_dir(sha)

    if (target / RELEASE_MARKER).exists():
        return target

    layout.releases_dir.mkdir(parents=True, exist_ok=True)
    staging = layout.releases_dir / f".staging-{sha}"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)

    archive = layout.releases_dir / f".staging-{sha}.tar"
    try:
        git(
            ["archive", "--format=tar", f"--output={archive}", sha],
            cwd=layout.checkout_dir,
        )
        _extract(archive, staging)
    finally:
        if archive.exists():
            archive.unlink()

    (staging / RELEASE_MARKER).write_text(f"{sha}\n", encoding="utf-8")
    os.replace(staging, target)
    return target


def _extract(archive: Path, destination: Path) -> None:
    """Descomprime el tar del release."""

    with tarfile.open(archive) as tar:
        if hasattr(tarfile, "data_filter"):
            tar.extractall(destination, filter="data")
        else:  # pragma: no cover - Python antiguo
            tar.extractall(destination)


def activate(
    sha: str,
    layout: ReleaseLayout,
    *,
    health: HealthCheck | None = None,
    restart: ServiceRestart | None = None,
    prepare: bool = True,
    git: GitRunner = run_git,
    prefer_symlink: bool = True,
) -> ActivationResult:
    """Activa un release y lo revierte si la salud no viene bien.

    Si algo falla **antes** de cambiar el puntero, el release activo sigue
    como estaba. Si falla **después** (servicio o salud), el puntero vuelve
    al release anterior y el servicio se reinicia otra vez.
    """

    layout.validate()

    if prepare:
        materialize(sha, layout, git=git)

    release = layout.release_dir(sha)
    if not release.is_dir():
        raise ActivationFailed(
            f"no hay release materializado para {sha}: no se ha activado nada"
        )

    previous = resolve_pointer(layout.current_link)
    mode = write_pointer(release, layout.current_link, prefer_symlink=prefer_symlink)

    try:
        if restart is not None:
            restart()
        if health is not None and not health():
            raise HealthCheckFailed(f"la salud de {sha} no es buena")
    except Exception as exc:
        _rollback(previous, layout, prefer_symlink=prefer_symlink)
        if restart is not None:
            try:
                restart()
            except Exception:  # noqa: BLE001 - el reinicio de vuelta es best effort
                pass
        raise ActivationFailed(
            f"la activación de {sha} ha fallado y se ha revertido a "
            f"{previous.name if previous is not None else 'sin release'}: {exc}"
        ) from exc

    return ActivationResult(
        sha=sha,
        previous=previous.name if previous is not None else None,
        pointer_mode=mode,
        health_ok=True,
        restarted=restart is not None,
        rolled_back=False,
    )


def _rollback(
    previous: Path | None,
    layout: ReleaseLayout,
    *,
    prefer_symlink: bool = True,
) -> None:
    """Vuelve al release anterior (o quita el puntero si no había ninguno)."""

    if previous is None:
        link = layout.current_link
        if link.is_symlink() or link.exists():
            link.unlink()
        return

    write_pointer(previous, layout.current_link, prefer_symlink=prefer_symlink)


def rollback(
    layout: ReleaseLayout,
    *,
    restart: ServiceRestart | None = None,
    prefer_symlink: bool = True,
) -> Path | None:
    """Revierte al release anterior al que está activo."""

    layout.validate()
    current = resolve_pointer(layout.current_link)
    if current is None:
        raise ReleaseError("no hay ningún release activo que deshacer")

    releases = sorted(
        (path for path in layout.releases_dir.glob("*") if path.is_dir()),
        key=lambda path: path.stat().st_mtime,
    )
    previous = None
    for candidate in releases:
        if candidate.resolve() != current.resolve():
            previous = candidate
    if previous is None:
        raise ReleaseError("no hay ningún release anterior al que volver")

    write_pointer(previous, layout.current_link, prefer_symlink=prefer_symlink)
    if restart is not None:
        restart()

    return previous


def status(layout: ReleaseLayout) -> dict:
    """Qué está activo y qué releases hay."""

    layout.validate()
    current = resolve_pointer(layout.current_link)
    releases = sorted(
        path.name
        for path in layout.releases_dir.glob("*")
        if path.is_dir() and not path.name.startswith(".")
    ) if layout.releases_dir.is_dir() else []

    return {
        "releases_dir": str(layout.releases_dir),
        "checkout_dir": str(layout.checkout_dir),
        "config_file": str(layout.config_file),
        "state_dir": str(layout.state_dir),
        "current": current.name if current is not None else None,
        "releases": releases,
    }


def build_parser() -> argparse.ArgumentParser:
    """El parser de la línea de órdenes."""

    parser = argparse.ArgumentParser(
        prog="python scripts/pantograph_release.py",
        description=(
            "Prepara, activa y deshace releases inmutables del worker. "
            "No despliega nada por su cuenta: el reinicio y la salud son "
            "costuras."
        ),
    )
    parser.add_argument(
        "--releases-dir",
        type=Path,
        default=DEFAULT_RELEASES_DIR,
        help="Raíz de los releases inmutables",
    )
    parser.add_argument(
        "--checkout-dir",
        type=Path,
        default=DEFAULT_CHECKOUT_DIR,
        help="Checkout de desarrollo (sólo se lee)",
    )
    parser.add_argument(
        "--config-file",
        type=Path,
        default=DEFAULT_CONFIG_FILE,
        help="Configuración estable (fuera de los releases)",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=DEFAULT_STATE_DIR,
        help="Estado e informes (fuera de los releases)",
    )
    parser.add_argument(
        "--service",
        default=DEFAULT_SERVICE,
        help="Unidad de systemd que sirve el worker",
    )
    parser.add_argument(
        "--no-restart",
        action="store_true",
        help="No reinicia el servicio al activar o deshacer",
    )
    parser.add_argument(
        "--health-cmd",
        default=None,
        help="Comando de salud (por defecto, is-active del servicio)",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)
    prepare = subparsers.add_parser("prepare", help="Materializa un SHA")
    prepare.add_argument("--sha", required=True, help="SHA a materializar")

    activate_parser = subparsers.add_parser("activate", help="Activa un release")
    activate_parser.add_argument("--sha", required=True, help="SHA a activar")

    subparsers.add_parser("status", help="Qué está activo")
    subparsers.add_parser("rollback", help="Vuelve al release anterior")

    return parser


def _layout_from_args(args: argparse.Namespace) -> ReleaseLayout:
    return ReleaseLayout(
        releases_dir=args.releases_dir,
        checkout_dir=args.checkout_dir,
        config_file=args.config_file,
        state_dir=args.state_dir,
        service=args.service,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Punto de entrada de la línea de órdenes."""

    args = build_parser().parse_args(argv)
    layout = _layout_from_args(args)

    health = None
    restart = None
    if args.command in ("activate", "rollback"):
        command = args.health_cmd or f"systemctl is-active {args.service}"
        health = command_health_check(command.split())
        if not args.no_restart:
            restart = systemd_restart(args.service)

    try:
        if args.command == "prepare":
            target = materialize(args.sha, layout)
            print(f"release preparado: {target}")
            return 0

        if args.command == "activate":
            result = activate(args.sha, layout, health=health, restart=restart)
            print(f"activado {result.sha} (puntero: {result.pointer_mode})")
            return 0

        if args.command == "rollback":
            previous = rollback(layout, restart=restart)
            print(f"revertido a {previous.name if previous else '?'}")
            return 0

        print(json.dumps(status(layout), ensure_ascii=False, indent=2))
        return 0
    except ReleaseError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
