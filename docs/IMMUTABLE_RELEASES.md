# Releases inmutables del worker del pantógrafo

El despliegue del worker pasa de "`git pull` sobre el checkout sucio" a
**releases inmutables**: cada SHA se materializa en un directorio propio y
la activación es un cambio de puntero atómico. Este documento describe el
modelo y **la herramienta que lo prepara**.

> **Esto no despliega nada.** La herramienta prepara, activa y deshace; el
> reinicio del servicio y la comprobación de salud son costuras que en la
> AGX se enchufan a `systemctl`. En este cambio no se ha ejecutado nada
> contra la AGX, ni por SSH, ni con sudo.

## Por qué

El checkout de la AGX (`/home/jetson/gopro_control`) está **sucio**: tiene
trabajo sin commitear y no se puede `git pull` sin arriesgarse a pisarlo. Un
release inmutable evita las dos cosas:

- el release es una exportación limpia de un SHA (`git archive`), así que
  no depende del estado del checkout;
- el checkout **no se toca**: la herramienta sólo **lee** su repositorio de
  objetos.

## Disposición

```text
/home/jetson/releases/gopro_control/
    <sha>/                 # release inmutable: export limpio del SHA
    current -> <sha>       # puntero atómico (symlink)
/home/jetson/gopro_control/          # checkout de desarrollo: NUNCA se toca
/etc/pantograph-worker.env           # configuración estable
/var/lib/pantograph/                  # estado, informes y muestras
```

La **configuración y el estado viven fuera** de los releases. Si vivieran
dentro, cada release tendría su propia configuración y no habría rollback
posible: la herramienta lo comprueba y se niega si se incumplen.

## La herramienta

`scripts/pantograph_release.py`:

```bash
# Materializar un SHA (idempotente: si ya existe, se reutiliza)
python scripts/pantograph_release.py prepare --sha <sha>

# Activar: puntero atómico -> reinicio -> salud. Si la salud falla, se
# revierte al release anterior y se reinicia otra vez.
python scripts/pantograph_release.py activate --sha <sha>

# Volver al release anterior
python scripts/pantograph_release.py rollback

# Qué está activo
python scripts/pantograph_release.py status
```

Opciones de disposición (por defecto, las de arriba):

| Opción | Por defecto |
|---|---|
| `--releases-dir` | `/home/jetson/releases/gopro_control` |
| `--checkout-dir` | `/home/jetson/gopro_control` (sólo se lee) |
| `--config-file` | `/etc/pantograph-worker.env` |
| `--state-dir` | `/var/lib/pantograph` |
| `--service` | `pantograph-worker.service` |
| `--health-cmd` | `systemctl is-active pantograph-worker.service` |
| `--no-restart` | no reinicia el servicio |

## Semántica de la activación

| Momento | Qué pasa |
|---|---|
| Antes de activar | Si falla la materialización, **el release activo no cambia**. |
| Al activar | El puntero pasa a `<sha>` de forma atómica (symlink + rename) y se reinicia el servicio. |
| Si la salud falla | El puntero **vuelve al release anterior**, se reinicia el servicio otra vez y la herramienta sale con error. |
| Si no había release anterior | Se quita el puntero: no queda nada activo. |

El puntero es un symlink en POSIX. En sistemas donde no se pueden crear
symlinks, la herramienta cae a un fichero de puntero con la **misma
semántica atómica** (escritura temporal + `os.replace`) y lo dice.

## Migración de systemd (pendiente, no aplicada)

Hoy la unidad sirve el worker desde el checkout de desarrollo:

```ini
WorkingDirectory=/home/jetson/gopro_control
EnvironmentFile=/etc/pantograph-worker.env
```

Con releases inmutables, la unidad pasa a servir el release activo:

```ini
WorkingDirectory=/home/jetson/releases/gopro_control/current
EnvironmentFile=/etc/pantograph-worker.env
```

Dos cosas **no** cambian:

- `EnvironmentFile` sigue en `/etc/pantograph-worker.env`: es la ruta
  estable de la configuración y queda fuera de los releases a propósito.
- El directorio de informes y muestras sigue fuera de los releases
  (`PANTOGRAPH_REPORT_DIR=/var/lib/pantograph/reports`), para que un
  rollback no se lleve por delante los datos.

Este cambio **no** modifica `deployment/systemd/pantograph-worker.service`:
la migración se hará junto con el primer despliegue real, en la AGX.

## Qué hay que tener en cuenta

- `git archive` necesita el SHA en el repositorio de objetos: si la AGX no
  tiene ese commit, hay que traerlo antes (`git fetch`).
- El puntero se cambia con un `rename` sobre el mismo sistema de ficheros:
  por eso el directorio de releases tiene que estar en **un** sistema de
  ficheros (no en un montaje distinto).
- Los releases son inmutables: para cambiar algo se prepara otro SHA. No se
  edita un release en su sitio.
- La herramienta no instala dependencias ni reinicia nada por su cuenta
  fuera de lo que se le pida explícitamente.

## Pruebas

`tests/test_release_tooling.py` lo ejercita entero en carpetas temporales,
con dobles de mentira para git, el reinicio del servicio y la salud. No
toca la AGX, ni systemd, ni sudo.
