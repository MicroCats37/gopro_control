# Despliegue del stack HITACHI en la AGX

El despliegue se hace por **Git**, no por SCP. Cada repositorio se baja con
`git pull` y se recarga el servicio que lo sirve.

## Repositorios y servicios

| Repositorio | Ruta en la AGX | Rama | Servicio / contenedor |
|-------------|----------------|------|------------------------|
| `MicroCats37/gopro_control` | `/home/jetson/gopro_control` | `feat/mediamtx-stream-archive-catalog` | `agx-core.service`, `pantograph-worker.service` |
| `MicroCats37/hitachi-front` | `/home/jetson/hitachi-front` | `master` | contenedor Docker `hitachi-frontend` (`:3333`) |

- `agx-core` expone la API Core en `:8000`.
- `pantograph-worker` procesa el pantógrafo en `:8010` (arranca solo al encender).
- El frontend corre en Docker: `nginx` sirve el SPA y proxa `/api`, `/ws` y
  `/mediamtx` hacia los servicios del host.

## Flujo manual

### gopro_control

```bash
cd /home/jetson/gopro_control
git pull --ff-only
sudo systemctl restart agx-core pantograph-worker
```

### frontend

```bash
cd /home/jetson/hitachi-front
git pull --ff-only
docker compose up -d --build
```

## Script unificado

```bash
/home/jetson/gopro_control/deployment/deploy-hitachi.sh
```

Hace el pull de ambos repositorios, reconstruye el frontend y reinicia los
servicios. Solo el `systemctl restart` pide la contraseña de `sudo`.

## Notas

- `--ff-only` protege el trabajo local: si la AGX tiene commits propios o
  cambios sin commitear que entran en conflicto, el pull falla en vez de
  sobrescribir. Para limpiar el árbol de la AGX hay un respaldo previo: tag
  `backup/pre-branch-reset-803e099` y
  `/tmp/gopro_control-backup/worktree-803e099.tar.gz`.
- El frontend se compila dentro del contenedor (`npm ci && npm run build`),
  así que no hace falta Node en el host.
- El worker y el Core arrancan al encender la máquina (`systemctl enable`).
  Tras un `git pull` que cambie código Python, hay que reiniciar el servicio
  para que cargue los cambios: no recargan solos.
