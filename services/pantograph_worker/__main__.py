"""Punto de entrada del worker del pantógrafo.

    python -m services.pantograph_worker --port 8010
    python -m services.pantograph_worker --source-file clips/cam1.mp4
"""

from __future__ import annotations

import argparse
import os

from services.pantograph_worker.app import app


def main() -> None:
    parser = argparse.ArgumentParser(description="Worker del pantógrafo (GStreamer + Kornia)")
    parser.add_argument("--host", default=os.getenv("PANTOGRAPH_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("PANTOGRAPH_PORT", "8010")))
    parser.add_argument(
        "--source-file",
        default=os.getenv("PANTOGRAPH_SOURCE_FILE"),
        help="ruta de un fichero local en lugar del RTSP (modo prueba)",
    )
    parser.add_argument(
        "--detector",
        default=os.getenv("PANTOGRAPH_DETECTOR", "none"),
        choices=[
            "none",
            "kornia-gradient-orientation",
            "kornia-contact-strip",
            "kornia-double-edge",
        ],
    )
    args = parser.parse_args()

    if args.source_file:
        os.environ["PANTOGRAPH_SOURCE_FILE"] = args.source_file
    os.environ["PANTOGRAPH_DETECTOR"] = args.detector

    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
