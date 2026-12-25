"""Worker del pantógrafo: GStreamer -> PyTorch CUDA -> Kornia -> MJPEG.

El paquete no importa ``torch``, ``kornia`` ni ``gi`` al importarse: cada
dependencia se carga dentro de la función que la necesita, de modo que el
catálogo, la geometría, el estado y el framing MJPEG se puedan probar sin
hardware y sin GPU.
"""

from importlib import import_module

from services.pantograph_worker.calibration import (
    SCHEMA_VERSION,
    CalibrationError,
    CentralityMeasurement,
    NormalizedPoint,
    NormalizedRect,
    PantographCalibration,
    WorkAxis,
)
from services.pantograph_worker.config import (
    InvalidCameraConfigError,
    PantographCamera,
    PantographCameraCatalog,
    UnknownCameraError,
    build_rtsp_url,
)
from services.pantograph_worker.conformance import (
    ConformanceReport,
    ConformanceTolerances,
    compare_runs,
)
from services.pantograph_worker.contracts import (
    COORDINATE_SPACE_FULL_FRAME,
    STATUS_SCHEMA_VERSION,
    FrameSource,
    FrameSourceError,
    ProcessingResult,
    Processor,
    ProcessorMetadata,
    RawFrame,
    StageTimings,
    WorkerStatus,
)
from services.pantograph_worker.frame_store import FrameSnapshot, LatestFrameStore
from services.pantograph_worker.geometry import (
    AxisProjection,
    LineSegment,
    Point,
    angle_between_lines,
    project_point_on_axis,
    select_pantograph_arms,
)
from services.pantograph_worker.mjpeg import (
    DEFAULT_BOUNDARY,
    build_multipart_part,
    multipart_stream,
)
from services.pantograph_worker.processors.legacy import (
    KorniaContactStripDetector,
    KorniaGradientDetector,
    KorniaPantographProcessor,
    NullDetector,
)
from services.pantograph_worker.processors.mask_first_v16_1 import (
    MaskFirstV16Detector,
)
from services.pantograph_worker.publication import (
    FramePublisher,
    PublicationError,
    PublicationTimings,
    Publisher,
)
from services.pantograph_worker.registry import (
    ProcessorConfigError,
    UnknownProcessorError,
    processor_names,
    resolve_processor_name,
)
from services.pantograph_worker.reports import (
    CentralityReportWriter,
    CentralitySample,
)
from services.pantograph_worker.status import WorkerStatusTracker
from services.pantograph_worker.tensor import (
    DeviceContext,
    DeviceUnavailableError,
    RawFrameTensorizer,
    resolve_device_context,
)

_LOCALRUN_EXPORTS = {
    "LocalRunConfig",
    "LocalRunRecorder",
    "LocalRunSummary",
    "compare_with",
    "run_local",
}


def __getattr__(name: str):
    """Load the local-run facade only when one of its exports is requested."""

    if name not in _LOCALRUN_EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module("services.pantograph_worker.localrun"), name)
    globals()[name] = value
    return value

__all__ = [
    "COORDINATE_SPACE_FULL_FRAME",
    "DEFAULT_BOUNDARY",
    "SCHEMA_VERSION",
    "STATUS_SCHEMA_VERSION",
    "AxisProjection",
    "CalibrationError",
    "CentralityMeasurement",
    "CentralityReportWriter",
    "CentralitySample",
    "ConformanceReport",
    "ConformanceTolerances",
    "DeviceContext",
    "DeviceUnavailableError",
    "FramePublisher",
    "FrameSnapshot",
    "FrameSource",
    "FrameSourceError",
    "InvalidCameraConfigError",
    "KorniaContactStripDetector",
    "KorniaGradientDetector",
    "KorniaPantographProcessor",
    "LatestFrameStore",
    "LineSegment",
    "LocalRunConfig",
    "LocalRunRecorder",
    "LocalRunSummary",
    "MaskFirstV16Detector",
    "NormalizedPoint",
    "NormalizedRect",
    "NullDetector",
    "PantographCalibration",
    "PantographCamera",
    "PantographCameraCatalog",
    "Point",
    "ProcessingResult",
    "Processor",
    "ProcessorConfigError",
    "ProcessorMetadata",
    "PublicationError",
    "PublicationTimings",
    "Publisher",
    "RawFrame",
    "RawFrameTensorizer",
    "StageTimings",
    "UnknownCameraError",
    "UnknownProcessorError",
    "WorkerStatus",
    "WorkerStatusTracker",
    "WorkAxis",
    "angle_between_lines",
    "build_multipart_part",
    "build_rtsp_url",
    "compare_runs",
    "compare_with",
    "multipart_stream",
    "processor_names",
    "project_point_on_axis",
    "resolve_device_context",
    "resolve_processor_name",
    "run_local",
    "select_pantograph_arms",
]
