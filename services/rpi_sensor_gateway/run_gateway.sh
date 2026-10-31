#!/bin/sh
# Arranque del gateway de sensores de la Raspberry.
#
# El servicio se ejecuta desde /home/pi/rpi_sensor_gateway, que es donde
# vive la copia del paquete services.rpi_sensor_gateway.
#
# Uso:
#   ./run_gateway.sh            # arranca en primer plano
#   ./run_gateway.sh --daemon   # arranca en segundo plano y deja el log

set -e

BASE_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$BASE_DIR"

export PYTHONPATH="$BASE_DIR${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONUNBUFFERED=1
export SQLITE_PATH="${SQLITE_PATH:-$BASE_DIR/data/telemetry.db}"

HOST="${RPI_GATEWAY_HOST:-0.0.0.0}"
PORT="${RPI_GATEWAY_PORT:-9000}"
LOG_DIR="$BASE_DIR/logs"
LOG_FILE="$LOG_DIR/gateway.log"

mkdir -p "$LOG_DIR" "$BASE_DIR/data"

if [ "$1" = "--daemon" ]; then
    nohup python3 -m uvicorn services.rpi_sensor_gateway.app:app \
        --host "$HOST" --port "$PORT" \
        >> "$LOG_FILE" 2>&1 &
    echo "gateway arrancado en $HOST:$PORT (pid $!), log en $LOG_FILE"
else
    exec python3 -m uvicorn services.rpi_sensor_gateway.app:app \
        --host "$HOST" --port "$PORT"
fi
