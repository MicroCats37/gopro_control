"""Worker del pantógrafo: GStreamer -> PyTorch CUDA -> Kornia -> MJPEG.

El paquete no importa ``torch``, ``kornia`` ni ``gi`` al importarse: cada
dependencia se carga dentro de la función que la necesita, de modo que el
catálogo, la geometría, el estado y el framing MJPEG se puedan probar sin
hardware y sin GPU.
"""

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
from services.pantograph_worker.contracts import (
    ProcessingResult,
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
from services.pantograph_worker.reports import (
    CentralityReportWriter,
    CentralitySample,
)
from services.pantograph_worker.status import WorkerStatusTracker

__all__ = [
    "DEFAULT_BOUNDARY",
    "SCHEMA_VERSION",
    "AxisProjection",
    "CalibrationError",
    "CentralityMeasurement",
    "CentralityReportWriter",
    "CentralitySample",
    "FrameSnapshot",
    "InvalidCameraConfigError",
    "LatestFrameStore",
    "LineSegment",
    "NormalizedPoint",
    "NormalizedRect",
    "PantographCalibration",
    "PantographCamera",
    "PantographCameraCatalog",
    "Point",
    "ProcessingResult",
    "UnknownCameraError",
    "WorkerStatus",
    "WorkerStatusTracker",
    "WorkAxis",
    "angle_between_lines",
    "build_multipart_part",
    "build_rtsp_url",
    "multipart_stream",
    "project_point_on_axis",
    "select_pantograph_arms",
]
