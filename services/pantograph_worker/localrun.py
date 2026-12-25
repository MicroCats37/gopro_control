"""Ejecución local de un vídeo por el procesador del registro.

El runner es la vía **local**: lee un vídeo con el ffmpeg del sistema, lo
pasa por el mismo procesador del registro y escribe un informe determinista
en JSONL y CSV.

- El dispositivo por defecto es **CPU**: una ejecución local no debe
  depender de la GPU de la AGX. ``--device`` acepta ``auto``, ``cpu`` y
  ``cuda`` por la misma frontera de dispositivo del worker, así que ningún
  algoritmo gana una rama por dispositivo.
- La publicación está **desactivada** por defecto: aquí interesa el
  rendimiento y el informe, no el feed.
- No hay RTSP, ni GStreamer, ni OpenCV: sólo el ffmpeg del sistema.
- **No se instala nada.** Si falta torch, kornia, numpy o ffmpeg, el error
  lo dice con remedy y se para.

El modo ``--compare`` compara esta ejecución con otra mediante el arnés de
conformidad **por tolerancia** (estados iguales, geometría dentro de 1 px,
puntuaciones dentro de 1e-4). Comparar **no** abre la puerta de la
evidencia: la procedencia del algoritmo canónico sigue como esté.

El informe va a la carpeta que se le pida, nunca al estado de despliegue.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from services.pantograph_worker import registry
from services.pantograph_worker.conformance import (
    ConformanceReport,
    ConformanceTolerances,
    compare_runs,
)
from services.pantograph_worker.contracts import (
    FrameSource,
    FrameSourceError,
    ProcessingBackendUnavailableError,
    ProcessingResult,
)
from services.pantograph_worker.jpeg import JpegEncoderUnavailableError
from services.pantograph_worker.publication import (
    FramePublisher,
    PublicationError,
    Publisher,
)
from services.pantograph_worker.sources.ffmpeg_rawvideo import FfmpegRawVideoSource
from services.pantograph_worker.tensor import (
    DEVICE_CHOICES,
    DeviceUnavailableError,
    RawFrameTensorizer,
    TensorBackendUnavailableError,
)

#: Versión del esquema del informe local. Es un artefacto distinto del
#: informe de centralidad del worker: tiene su propio linaje.
LOCAL_RUN_SCHEMA_VERSION = 1

#: En local se ejecuta en CPU: no depende de la GPU de la AGX.
DEFAULT_DEVICE = "cpu"

#: El camino canónico es el interesante para una ejecución local.
DEFAULT_DETECTOR = "kornia-mask-first-v16.1"

DEFAULT_OUTPUT_DIR = "localruns"
DEFAULT_NAME = "localrun"

#: Columnas del CSV, en orden fijo. Los pares de bordes van partidos en
#: dos columnas para que el CSV sea plano.
LOCAL_RUN_CSV_COLUMNS = (
    "schema_version",
    "frame",
    "timestamp_ns",
    "line_state",
    "frame_state",
    "tracking_state",
    "strip_state",
    "contact_x",
    "contact_y",
    "line_y",
    "line_length_px",
    "outer_x_left",
    "outer_x_right",
    "proposed_outer_x_left",
    "proposed_outer_x_right",
    "position_mm",
    "offset_mm",
    "centrality",
    "centrality_state",
    "score",
    "inference_ms",
    "total_ms",
    "overlay_ms",
    "encode_publish_ms",
    "algorithm_version",
    "conformant",
    "accuracy_validated",
)


class LocalRunError(RuntimeError):
    """La ejecución local no se pudo completar."""


@dataclass(frozen=True)
class LocalRunConfig:
    """Configuración de una ejecución local."""

    video: str
    output_dir: Path = Path(DEFAULT_OUTPUT_DIR)
    name: str = DEFAULT_NAME
    detector: str = DEFAULT_DETECTOR
    device: str = DEFAULT_DEVICE
    fps: float | None = None
    max_frames: int | None = None
    publish: bool = False
    compare: str | None = None

    def validate(self) -> "LocalRunConfig":
        """Comprueba la configuración antes de tocar nada."""

        if not self.video:
            raise LocalRunError("hace falta un vídeo")

        choice = (self.device or "").strip().lower()
        if choice not in DEVICE_CHOICES:
            raise LocalRunError(
                f"dispositivo no soportado: {self.device!r} "
                f"(use {', '.join(DEVICE_CHOICES)})"
            )

        if self.detector not in registry.processor_names():
            raise LocalRunError(f"detector de pantógrafo no soportado: {self.detector!r}")

        if self.fps is not None and self.fps <= 0:
            raise LocalRunError(f"cadencia no válida: {self.fps!r}")

        if self.max_frames is not None and self.max_frames <= 0:
            raise LocalRunError(f"número de fotogramas no válido: {self.max_frames!r}")

        return self


@dataclass(frozen=True)
class LocalRunSummary:
    """Qué pasó en una ejecución local."""

    frames: int = 0
    publication_errors: int = 0
    output_dir: Path = Path(DEFAULT_OUTPUT_DIR)
    name: str = DEFAULT_NAME


class FrameDirectoryWriter:
    """Publica los fotogramas renderizados como ficheros JPEG.

    Implementa el mismo ``publish()`` que el almacén en memoria, así que el
    publicador no cambia: aquí lo que se escribe es a disco, para poder
    revisar la ejecución a ojo.
    """

    def __init__(self, directory: Path) -> None:
        self._directory = Path(directory)
        self._sequence = 0

    @property
    def directory(self) -> Path:
        return self._directory

    def publish(self, payload: bytes, content_type: str = "image/jpeg") -> None:
        if not payload:
            raise ValueError("una imagen vacía no se publica")

        self._directory.mkdir(parents=True, exist_ok=True)
        self._sequence += 1
        suffix = "jpg" if "jpeg" in content_type else "bin"
        (self._directory / f"frame-{self._sequence:06d}.{suffix}").write_bytes(payload)


class LocalRunRecorder:
    """Escribe el informe local en JSONL y CSV, y sus metadatos aparte.

    Los registros son **deterministas**: el mismo vídeo da las mismas
    filas. Las únicas magnitudes que no lo son son los tiempos medidos, y
    por eso el reloj es una costura inyectable.
    """

    def __init__(self, directory: Path, name: str = DEFAULT_NAME) -> None:
        self._directory = Path(directory)
        self._name = name
        self._rows = 0

    @property
    def directory(self) -> Path:
        return self._directory

    @property
    def jsonl_path(self) -> Path:
        return self._directory / f"{self._name}.jsonl"

    @property
    def csv_path(self) -> Path:
        return self._directory / f"{self._name}.csv"

    @property
    def meta_path(self) -> Path:
        return self._directory / f"{self._name}.meta.json"

    @property
    def rows(self) -> int:
        return self._rows

    def write(self, record: Mapping[str, Any]) -> None:
        """Añade un fotograma al informe.

        La primera fila **trunca** los ficheros: una ejecución local escribe
        su informe, no lo añade al de otra.
        """

        self._directory.mkdir(parents=True, exist_ok=True)
        mode = "w" if self._rows == 0 else "a"

        with self.jsonl_path.open(mode, encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")

        with self.csv_path.open(mode, encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            if mode == "w":
                writer.writerow(LOCAL_RUN_CSV_COLUMNS)
            writer.writerow(_csv_row(record))

        self._rows += 1

    def write_meta(self, meta: Mapping[str, Any]) -> None:
        """Escribe los metadatos de la ejecución (procedencia y banderas)."""

        self._directory.mkdir(parents=True, exist_ok=True)
        self.meta_path.write_text(
            json.dumps(meta, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )


def _csv_row(record: Mapping[str, Any]) -> list:
    """Convierte un registro en la fila plana del CSV."""

    bounds = record.get("outer_x_bounds") or (None, None)
    proposed = record.get("proposed_outer_x_bounds") or (None, None)
    values = {
        **record,
        "outer_x_left": bounds[0],
        "outer_x_right": bounds[1],
        "proposed_outer_x_left": proposed[0],
        "proposed_outer_x_right": proposed[1],
    }
    return ["" if values.get(column) is None else values.get(column) for column in LOCAL_RUN_CSV_COLUMNS]


def build_record(
    *,
    frame: int,
    timestamp_ns: int,
    result: ProcessingResult,
    diagnostics: Mapping[str, Any],
    inference_ms: float,
    total_ms: float,
    overlay_ms: float | None = None,
    encode_publish_ms: float | None = None,
    algorithm_version: str | None = None,
    conformant: bool = False,
    accuracy_validated: bool = False,
) -> dict:
    """Construye el registro de un fotograma.

    Los campos de estado y de geometría llevan los nombres que usa el arnés
    de conformidad, para que una ejecución local se pueda comparar con otra
    sin transformar nada.
    """

    contact = result.contact_point
    bounds = diagnostics.get("outer_x_bounds")
    proposed = diagnostics.get("proposed_outer_x_bounds")

    return {
        "schema_version": LOCAL_RUN_SCHEMA_VERSION,
        "frame": frame,
        "timestamp_ns": timestamp_ns,
        "line_state": diagnostics.get("line_state"),
        "frame_state": diagnostics.get("frame_state"),
        "tracking_state": diagnostics.get("tracking_state"),
        "strip_state": diagnostics.get("strip_state"),
        "contact_x": contact[0] if contact is not None else None,
        "contact_y": contact[1] if contact is not None else None,
        "line_y": diagnostics.get("contact_y"),
        "line_length_px": diagnostics.get("line_length_px"),
        "outer_x_bounds": list(bounds) if bounds is not None else None,
        "proposed_outer_x_bounds": list(proposed) if proposed is not None else None,
        "position_mm": result.position_mm,
        "offset_mm": result.offset_mm,
        "centrality": result.centrality,
        "centrality_state": result.centrality_state,
        "score": diagnostics.get("score"),
        "inference_ms": round(inference_ms, 3),
        "total_ms": round(total_ms, 3),
        "overlay_ms": None if overlay_ms is None else round(overlay_ms, 3),
        "encode_publish_ms": (
            None if encode_publish_ms is None else round(encode_publish_ms, 3)
        ),
        "algorithm_version": algorithm_version,
        "conformant": conformant,
        "accuracy_validated": accuracy_validated,
    }


class LocalRunner:
    """Ejecuta un vídeo local y escribe el informe.

    Todas las piezas son inyectables (fuente, procesador, tensorizador,
    publicador y reloj), así que las pruebas no necesitan ffmpeg, ni torch,
    ni Kornia, ni hardware.
    """

    def __init__(
        self,
        *,
        source: FrameSource,
        processor: Any,
        tensorizer: RawFrameTensorizer,
        recorder: LocalRunRecorder,
        publisher: Publisher | None = None,
        max_frames: int | None = None,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self._source = source
        self._processor = processor
        self._tensorizer = tensorizer
        self._recorder = recorder
        self._publisher = publisher
        self._max_frames = max_frames
        self._clock = clock

    def run(self) -> LocalRunSummary:
        """Procesa el vídeo hasta el final y escribe el informe."""

        frames = 0
        publication_errors = 0
        metadata = self._processor.metadata

        try:
            while True:
                if self._max_frames is not None and frames >= self._max_frames:
                    break

                frame = self._source.read()
                if frame is None:
                    break

                started = self._clock()
                inference_started = self._clock()
                tensor = self._tensorizer.to_tensor(frame)
                result = self._processor.process(tensor, timestamp_ns=frame.timestamp_ns)
                inference_ms = (self._clock() - inference_started) * 1000.0

                overlay_ms: float | None = None
                encode_publish_ms: float | None = None
                if self._publisher is not None:
                    try:
                        timings = self._publisher.publish(
                            tensor,
                            result,
                            calibration=getattr(self._processor, "calibration", None),
                            search_roi=getattr(self._processor, "search_roi", None),
                        )
                        overlay_ms = timings.overlay_ms
                        encode_publish_ms = timings.encode_publish_ms
                    except PublicationError as exc:
                        # La inferencia ya está: el fallo de publicación se
                        # acota y el vídeo sigue.
                        publication_errors += 1
                        print(
                            f"aviso: {exc}",
                            file=sys.stderr,
                        )

                total_ms = (self._clock() - started) * 1000.0

                diagnostics = getattr(
                    getattr(self._processor, "detector", None),
                    "last_diagnostics",
                    {},
                )
                self._recorder.write(
                    build_record(
                        frame=frames,
                        timestamp_ns=frame.timestamp_ns,
                        result=result,
                        diagnostics=diagnostics or {},
                        inference_ms=inference_ms,
                        total_ms=total_ms,
                        overlay_ms=overlay_ms,
                        encode_publish_ms=encode_publish_ms,
                        algorithm_version=metadata.algorithm_version,
                        conformant=metadata.conformant,
                        accuracy_validated=metadata.accuracy_validated,
                    )
                )
                frames += 1
        finally:
            # La fuente se cierra siempre: el bucle puede romperse.
            self._source.close()

        return LocalRunSummary(
            frames=frames,
            publication_errors=publication_errors,
            output_dir=self._recorder.directory,
            name=self._recorder.jsonl_path.stem,
        )


def build_source(config: LocalRunConfig) -> FfmpegRawVideoSource:
    """La fuente: el ffmpeg del sistema, en RGB crudo."""

    return FfmpegRawVideoSource(config.video, fps=config.fps)


def build_tensorizer(config: LocalRunConfig) -> RawFrameTensorizer:
    """El tensorizador, con el dispositivo resuelto por la frontera común."""

    return RawFrameTensorizer(device=config.device)


def run_local(
    config: LocalRunConfig,
    *,
    source: FrameSource | None = None,
    processor: Any | None = None,
    tensorizer: RawFrameTensorizer | None = None,
    publisher: Publisher | None = None,
    clock: Callable[[], float] = time.perf_counter,
) -> LocalRunSummary:
    """Ejecuta una configuración local y escribe el informe.

    Las piezas se pueden inyectar: es la costura que permite probar el
    runner sin ffmpeg, sin torch y sin hardware.
    """

    config.validate()

    resolved_source = source if source is not None else build_source(config)
    resolved_processor = (
        processor if processor is not None else registry.build_processor(config.detector)
    )
    resolved_tensorizer = (
        tensorizer if tensorizer is not None else build_tensorizer(config)
    )
    resolved_publisher = publisher
    if resolved_publisher is None and config.publish:
        frames_dir = Path(config.output_dir) / f"{config.name}.frames"
        resolved_publisher = FramePublisher(FrameDirectoryWriter(frames_dir))

    recorder = LocalRunRecorder(Path(config.output_dir), config.name)
    runner = LocalRunner(
        source=resolved_source,
        processor=resolved_processor,
        tensorizer=resolved_tensorizer,
        recorder=recorder,
        publisher=resolved_publisher,
        max_frames=config.max_frames,
        clock=clock,
    )

    summary = runner.run()

    metadata = resolved_processor.metadata
    recorder.write_meta(
        {
            "schema_version": LOCAL_RUN_SCHEMA_VERSION,
            "video": str(config.video),
            "detector": config.detector,
            "device": resolved_tensorizer.context.device,
            "frames": summary.frames,
            "publication": config.publish,
            "publication_errors": summary.publication_errors,
            "algorithm_version": metadata.algorithm_version,
            "conformant": metadata.conformant,
            "accuracy_validated": metadata.accuracy_validated,
            "tolerances": ConformanceTolerances().to_dict(),
            "note": (
                "Ejecución local. Las banderas de conformidad y precisión son "
                "las del procesador: comparar no las abre."
            ),
        }
    )

    return summary


def read_records(path: str | Path) -> list[dict]:
    """Lee los registros JSONL de una ejecución."""

    target = Path(path)
    records: list[dict] = []
    with target.open(encoding="utf-8") as stream:
        for line in stream:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    return records


def compare_with(reference: str | Path, actual: str | Path) -> ConformanceReport:
    """Compara dos ejecuciones con el arnés de conformidad por tolerancia.

    No modifica la procedencia de nadie: sólo dice si las dos ejecuciones
    se parecen dentro de la tolerancia.
    """

    return compare_runs(read_records(reference), read_records(actual))


def build_parser() -> argparse.ArgumentParser:
    """El parser de la línea de órdenes."""

    parser = argparse.ArgumentParser(
        prog="python -m services.pantograph_worker.localrun",
        description=(
            "Procesa un vídeo local con el ffmpeg del sistema y escribe un "
            "informe determinista en JSONL y CSV."
        ),
    )
    parser.add_argument("video", help="Vídeo local a procesar")
    parser.add_argument(
        "--output",
        default=DEFAULT_OUTPUT_DIR,
        help="Carpeta del informe (nunca el estado de despliegue)",
    )
    parser.add_argument("--name", default=DEFAULT_NAME, help="Nombre base de los ficheros")
    parser.add_argument(
        "--detector",
        default=DEFAULT_DETECTOR,
        choices=list(registry.processor_names()),
        help="Procesador del registro",
    )
    parser.add_argument(
        "--device",
        default=DEFAULT_DEVICE,
        choices=list(DEVICE_CHOICES),
        help="Dispositivo: por defecto CPU en local",
    )
    parser.add_argument("--fps", type=float, default=None, help="Cadencia forzada")
    parser.add_argument(
        "--max-frames",
        type=int,
        default=None,
        help="Máximo de fotogramas a procesar",
    )
    parser.add_argument(
        "--publish",
        action="store_true",
        help="Escribe también los fotogramas renderizados (más lento)",
    )
    parser.add_argument(
        "--compare",
        default=None,
        help="Compara con otra ejecución (arnés de conformidad por tolerancia)",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    run: Callable[[LocalRunConfig], LocalRunSummary] = run_local,
    compare: Callable[[Any, Any], ConformanceReport] = compare_with,
) -> int:
    """Punto de entrada de la línea de órdenes.

    ``run`` y ``compare`` son costuras: las pruebas pueden ejecutar la
    línea de órdenes entera sin ffmpeg.
    """

    args = build_parser().parse_args(argv)

    try:
        config = LocalRunConfig(
            video=args.video,
            output_dir=Path(args.output),
            name=args.name,
            detector=args.detector,
            device=args.device,
            fps=args.fps,
            max_frames=args.max_frames,
            publish=args.publish,
            compare=args.compare,
        )
        config.validate()
    except LocalRunError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    try:
        summary = run(config)
    except (
        FrameSourceError,
        DeviceUnavailableError,
        ProcessingBackendUnavailableError,
        TensorBackendUnavailableError,
        JpegEncoderUnavailableError,
        registry.UnknownProcessorError,
        registry.ProcessorConfigError,
        LocalRunError,
    ) as exc:
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    print(
        f"{summary.frames} fotogramas -> {summary.output_dir / (summary.name + '.jsonl')}"
    )

    if config.compare:
        try:
            report = compare(
                config.compare,
                summary.output_dir / f"{summary.name}.jsonl",
            )
        except (OSError, ValueError) as exc:
            print(f"error: no se pudo comparar: {exc}", file=sys.stderr)
            return 1

        target = summary.output_dir / f"{summary.name}.conformance.json"
        target.write_text(
            json.dumps(report.to_dict(), ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

        if report.conformant:
            print(f"conformidad: pasa ({report.frames_compared} fotogramas) -> {target}")
            return 0

        print(
            f"conformidad: FALLA ({len(report.mismatches)} diferencias) -> {target}",
            file=sys.stderr,
        )
        for mismatch in report.mismatches[:10]:
            print(
                f"  fotograma {mismatch.frame} · {mismatch.field}: "
                f"{mismatch.expected!r} != {mismatch.actual!r} ({mismatch.detail})",
                file=sys.stderr,
            )
        return 3

    return 0


__all__ = [
    "DEFAULT_DETECTOR",
    "DEFAULT_DEVICE",
    "LOCAL_RUN_CSV_COLUMNS",
    "LOCAL_RUN_SCHEMA_VERSION",
    "FrameDirectoryWriter",
    "LocalRunConfig",
    "LocalRunError",
    "LocalRunRecorder",
    "LocalRunSummary",
    "LocalRunner",
    "build_parser",
    "build_record",
    "compare_with",
    "main",
    "read_records",
    "run_local",
]


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
