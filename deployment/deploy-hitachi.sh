#!/usr/bin/env bash
# Despliegue del stack HITACHI en la AGX.
#
# Baja ambos repositorios y recarga los servicios:
#   - gopro_control  -> git pull + restart de agx-core y pantograph-worker
#   - hitachi-front  -> git pull + rebuild/recreate del contenedor de frontend
#
# Uso (en la AGX, como el usuario jetson):
#   /home/jetson/gopro_control/deployment/deploy-hitachi.sh
#
# Solo el restart de systemd pide sudo; el resto corre sin privilegios.

set -euo pipefail

GOPRO_DIR="/home/jetson/gopro_control"
FRONT_DIR="/home/jetson/hitachi-front"

echo "==> [gopro_control] git pull"
git -C "$GOPRO_DIR" pull --ff-only

echo "==> [hitachi-front] git pull"
git -C "$FRONT_DIR" pull --ff-only

echo "==> [frontend] rebuild + recreate (docker compose)"
(
  cd "$FRONT_DIR"
  docker compose up -d --build
)

echo "==> [servicios] restart agx-core + pantograph-worker"
sudo systemctl restart agx-core pantograph-worker

echo "==> Estado final"
systemctl --no-pager --lines=0 is-active agx-core pantograph-worker
docker ps --filter "name=hitachi-frontend" --format '{{.Names}}  {{.Status}}'
