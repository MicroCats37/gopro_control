"""Tests del aislamiento de los procesadores del pantógrafo.

Dos cosas se comprueban aquí:

- **«Package dependency audit»**: dentro del paquete ``processors`` ningún
  algoritmo importa la implementación de otro, y nadie alcanza un atributo
  privado que no sea el suyo. La auditoría se hace sobre el AST, no sobre
  una lista escrita a mano, para que no se pueda quedar dormida.
- **Comportamiento de los adaptadores**: los nombres públicos de los
  detectores no cambian, las imports de siempre siguen funcionando y el
  prototipo mask-first se declara como lo que es: legacy, no la versión
  canónica v16.1.
"""

from __future__ import annotations

import ast
import sys
import unittest
from pathlib import Path

from services.pantograph_worker import processing
from services.pantograph_worker import double_edge as double_edge_facade
from services.pantograph_worker import mask_first as mask_first_facade
from services.pantograph_worker.processors import (
    double_edge,
    legacy,
    mask_first_legacy,
)
from services.pantograph_worker.registry import build_processor

PACKAGE_DIR = Path(__file__).resolve().parents[1] / "services" / "pantograph_worker" / "processors"
SOURCES_DIR = Path(__file__).resolve().parents[1] / "services" / "pantograph_worker" / "sources"
PACKAGE_PREFIX = "services.pantograph_worker.processors"

#: Lo único que dos algoritmos pueden compartir. Todo lo demás —la lógica de
#: imagen, los detectores, las primitivas de un algoritmo— es de cada uno.
ALLOWED_SHARED_MODULES = {
    "services.pantograph_worker.contracts",
    "services.pantograph_worker.geometry",
    "services.pantograph_worker.calibration",
}

#: Las fuentes son otra capa: pueden mirar además el catálogo de cámaras.
ALLOWED_SOURCE_MODULES = ALLOWED_SHARED_MODULES | {
    "services.pantograph_worker.config",
}

#: Bibliotecas de motor: son el motor del algoritmo o de la fuente, no
#: lógica compartida. (``gi`` es el enlace de GStreamer.)
ALLOWED_BACKENDS = {"torch", "kornia", "numpy", "gi"}


def _owner(name: str) -> str:
    """El algoritmo al que pertenece un módulo (ruta de fichero o nombre)."""

    first = name.replace("\\", "/").split("/")[0]
    return first.split(".")[0]


def _module_files() -> list[Path]:
    """Todos los módulos del paquete, subpaquetes incluidos."""

    return sorted(PACKAGE_DIR.rglob("*.py"))


def _imported_modules(tree: ast.AST) -> set[str]:
    """Módulos importados por un fichero, incluidos los perezosos."""

    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    return imported


def _module_level_imports(tree: ast.AST) -> set[str]:
    """Módulos importados **al cargarse** el fichero.

    Un ``import torch`` dentro de una función es perezoso y no arrastra el
    backend; uno en el cuerpo del módulo sí.
    """

    imported: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    return imported


def _forbidden_shared_imports(tree: ast.AST) -> list[str]:
    """Módulos que un algoritmo no puede usar: los compartibles y los demás.

    Fuera de la biblioteca estándar, un algoritmo sólo puede usar los
    módulos de la lista blanca. Así ni otro algoritmo ni una primitiva de
    imagen compartida (un ``dark_blocks`` cualquiera) se cuelan por debajo.
    """

    forbidden: list[str] = []
    for module in sorted(_imported_modules(tree)):
        root = module.split(".")[0]
        if root in sys.stdlib_module_names or root in ALLOWED_BACKENDS:
            continue
        if module in ALLOWED_SHARED_MODULES:
            continue
        if module.startswith(PACKAGE_PREFIX):
            # Los imports dentro del paquete los juzga la regla de algoritmo:
            # nadie depende de la implementación de otro.
            continue
        forbidden.append(module)
    return forbidden


def _private_accesses(tree: ast.AST) -> list[str]:
    """Atributos privados (``_nombre``) leídos sobre algo que no es ``self``.

    ``self._propio`` es el estado del propio algoritmo y no es un acceso
    cruzado. ``otro._privado`` sí lo es: reaches into another module's
    private implementation.
    """

    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        if not node.attr.startswith("_") or node.attr.startswith("__"):
            continue
        receiver = node.value
        if isinstance(receiver, ast.Name) and receiver.id in ("self", "cls"):
            continue
        found.append(node.attr)
    return found


def _device_policy_violations(tree: ast.AST) -> list[str]:
    """Device choices forbidden inside algorithms.

    Tensor factories may inherit ``input.device`` (or a local alias for it),
    but algorithms may not select, transfer to, or branch on a backend.
    """

    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "is_cuda":
            violations.append(f"line {node.lineno}: is_cuda")
            continue

        if (
            isinstance(node, ast.Attribute)
            and node.attr == "cuda"
            and isinstance(node.value, ast.Name)
            and node.value.id == "torch"
        ):
            violations.append(f"line {node.lineno}: torch.cuda")
            continue

        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and node.func.attr == "cuda":
                violations.append(f"line {node.lineno}: .cuda()")

            call_name = ""
            if isinstance(node.func, ast.Name):
                call_name = node.func.id
            elif isinstance(node.func, ast.Attribute) and isinstance(
                node.func.value, ast.Name
            ):
                call_name = f"{node.func.value.id}.{node.func.attr}"
            if call_name in {"torch.device", "resolve_device", "resolve_device_context"}:
                violations.append(f"line {node.lineno}: {call_name}()")

            is_transfer = isinstance(node.func, ast.Attribute) and node.func.attr == "to"
            if not is_transfer:
                for keyword in node.keywords:
                    if (
                        keyword.arg == "device"
                        and isinstance(keyword.value, ast.Constant)
                        and isinstance(keyword.value.value, str)
                        and keyword.value.value.lower().startswith(("cpu", "cuda"))
                    ):
                        violations.append(
                            f"line {node.lineno}: device={keyword.value.value!r}"
                        )

            if is_transfer:
                device_args = list(node.args) + [
                    keyword.value for keyword in node.keywords if keyword.arg == "device"
                ]
                if any(
                    isinstance(argument, ast.Constant)
                    and isinstance(argument.value, str)
                    and argument.value.lower().startswith("cuda")
                    for argument in device_args
                ):
                    violations.append(f"line {node.lineno}: .to(hardcoded_device)")

        if isinstance(node, (ast.If, ast.IfExp)):
            test_nodes = list(ast.walk(node.test))
            has_device_reference = any(
                isinstance(part, ast.Attribute)
                and part.attr in {"device", "is_cuda", "type"}
                for part in test_nodes
            )
            has_backend_literal = any(
                isinstance(part, ast.Constant)
                and isinstance(part.value, str)
                and part.value.lower().startswith(("cpu", "cuda"))
                for part in test_nodes
            )
            if has_device_reference and has_backend_literal:
                violations.append(f"line {node.lineno}: device-specific branch")

    return violations


class PackageDependencyAuditTests(unittest.TestCase):
    """Escenario «Package dependency audit»."""

    def test_the_package_has_the_expected_modules(self):
        self.assertEqual(
            [str(path.relative_to(PACKAGE_DIR)).replace("\\", "/") for path in _module_files()],
            [
                "__init__.py",
                "double_edge.py",
                "legacy.py",
                "mask_first_legacy.py",
                "mask_first_v16_1/__init__.py",
                "mask_first_v16_1/algorithm.py",
            ],
        )

    def test_no_processor_reaches_into_a_private_member(self):
        for path in _module_files():
            tree = ast.parse(path.read_text(encoding="utf-8"))
            accesses = _private_accesses(tree)
            self.assertEqual(
                accesses,
                [],
                f"{path.name} accede a atributos privados ajenos: {accesses}",
            )

    def test_the_audit_would_catch_a_private_cross_processor_access(self):
        source = "class A:\n    def f(self, other):\n        return other._secret\n"

        self.assertIn("_secret", _private_accesses(ast.parse(source)))

    def test_the_algorithms_only_use_the_allowed_shared_modules(self):
        for path in _module_files():
            tree = ast.parse(path.read_text(encoding="utf-8"))
            forbidden = _forbidden_shared_imports(tree)
            self.assertEqual(
                forbidden,
                [],
                f"{path.name} importa {forbidden}: la lógica de imagen de un "
                "algoritmo no se comparte",
            )

    def test_the_audit_would_reject_an_algorithm_specific_shared_primitive(self):
        source = (
            "from services.pantograph_worker.dark_blocks import dark_block_axis\n"
        )

        self.assertEqual(
            _forbidden_shared_imports(ast.parse(source)),
            ["services.pantograph_worker.dark_blocks"],
        )

    def test_no_algorithm_imports_another_algorithm(self):
        for path in _module_files():
            relative = str(path.relative_to(PACKAGE_DIR)).replace("\\", "/")
            owner = _owner(relative)
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for module in sorted(_imported_modules(tree)):
                if not module.startswith(f"{PACKAGE_PREFIX}."):
                    continue
                imported_owner = _owner(module[len(PACKAGE_PREFIX) + 1 :])
                self.assertEqual(
                    imported_owner,
                    owner,
                    f"{relative} importa {module}: un algoritmo no puede "
                    "depender de la implementación de otro",
                )

    def test_the_audit_would_accept_the_allowed_shared_modules(self):
        source = (
            "from services.pantograph_worker.contracts import Detection\n"
            "from services.pantograph_worker.geometry import LineSegment\n"
        )

        self.assertEqual(_forbidden_shared_imports(ast.parse(source)), [])

    def test_the_backends_are_not_imported_at_module_level(self):
        for path in _module_files():
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for module in _module_level_imports(tree):
                self.assertNotIn(
                    module.split(".")[0],
                    ("torch", "kornia"),
                    f"{path.name} importa {module} al cargarse",
                )

    def test_algorithms_do_not_select_or_branch_on_a_device(self):
        for path in _module_files():
            tree = ast.parse(path.read_text(encoding="utf-8"))
            violations = _device_policy_violations(tree)
            self.assertEqual(
                violations,
                [],
                f"{path.name} contiene decisiones de dispositivo: {violations}",
            )

    def test_the_device_audit_rejects_backend_specific_code(self):
        cases = {
            "is_cuda": "if image.is_cuda:\n    return image\n",
            "CUDA availability": "available = torch.cuda.is_available()\n",
            "direct CUDA selection": "backend = torch.cuda\n",
            "cuda transfer": "result = image.cuda()\n",
            "hardcoded CUDA factory": "result = torch.zeros(1, device='cuda')\n",
            "hardcoded CPU factory": "result = torch.zeros(1, device='cpu')\n",
            "device construction": "device = torch.device('cuda')\n",
            "device branch": "if image.device.type == 'cuda':\n    return image\n",
            "hardcoded to": "result = image.to('cuda')\n",
        }
        for name, source in cases.items():
            with self.subTest(name=name):
                self.assertTrue(_device_policy_violations(ast.parse(source)))

    def test_the_device_audit_accepts_input_device_preservation(self):
        source = (
            "device = image.device\n"
            "rows = torch.arange(10, device=device)\n"
            "kernel = torch.ones((3, 3), device=image.device)\n"
            "values = kernel.to('cpu').tolist()\n"
        )

        self.assertEqual(_device_policy_violations(ast.parse(source)), [])

    def test_each_algorithm_owns_its_dark_profile_implementation(self):
        for name in ("double_edge", "mask_first_legacy"):
            source = (PACKAGE_DIR / f"{name}.py").read_text(encoding="utf-8")
            self.assertIn(
                "def _dark_block_axis(",
                source,
                f"{name} debe tener su propia rutina de perfil oscuro",
            )

    def test_the_mask_first_prototype_does_not_import_the_double_edge(self):
        tree = ast.parse((PACKAGE_DIR / "mask_first_legacy.py").read_text(encoding="utf-8"))

        self.assertNotIn(f"{PACKAGE_PREFIX}.double_edge", _imported_modules(tree))

    def test_the_sources_only_use_the_allowed_shared_modules(self):
        for path in sorted(SOURCES_DIR.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for module in sorted(_imported_modules(tree)):
                root = module.split(".")[0]
                if root in sys.stdlib_module_names or root in ALLOWED_BACKENDS:
                    continue
                self.assertIn(
                    module,
                    ALLOWED_SOURCE_MODULES,
                    f"{path.name} importa {module}: una fuente no alcanza a los "
                    "algoritmos",
                )


class ProcessorAdapterTests(unittest.TestCase):
    """Los adaptadores mantienen los nombres y las imports de siempre."""

    def test_the_legacy_detectors_live_in_their_own_module(self):
        self.assertEqual(legacy.NullDetector.name, "none")
        self.assertEqual(legacy.KorniaGradientDetector.name, "kornia-gradient-orientation")
        self.assertEqual(legacy.KorniaContactStripDetector.name, "kornia-contact-strip")

    def test_the_compatibility_facades_expose_the_same_objects(self):
        self.assertIs(processing.NullDetector, legacy.NullDetector)
        self.assertIs(processing.KorniaGradientDetector, legacy.KorniaGradientDetector)
        self.assertIs(
            processing.KorniaContactStripDetector,
            legacy.KorniaContactStripDetector,
        )
        self.assertIs(
            processing.KorniaPantographProcessor,
            legacy.KorniaPantographProcessor,
        )
        self.assertIs(
            double_edge_facade.KorniaDoubleEdgeDetector,
            double_edge.KorniaDoubleEdgeDetector,
        )
        self.assertIs(
            mask_first_facade.KorniaMaskFirstDetector,
            mask_first_legacy.KorniaMaskFirstDetector,
        )

    def test_the_facades_still_expose_the_module_constants(self):
        self.assertEqual(double_edge_facade.DEFAULT_EXPECTED_THICKNESS_PX, 37.0)
        self.assertEqual(
            double_edge_facade.KorniaDoubleEdgeDetector,
            double_edge.KorniaDoubleEdgeDetector,
        )

    def test_the_detector_names_are_unchanged(self):
        for name in (
            "none",
            "kornia-gradient-orientation",
            "kornia-contact-strip",
            "kornia-double-edge",
            "kornia-mask-first",
        ):
            with self.subTest(name=name):
                self.assertEqual(build_processor(name).detector.name, name)

    def test_the_registry_builds_the_adapted_processors(self):
        processor = build_processor("kornia-double-edge")

        self.assertIsInstance(processor.detector, double_edge.KorniaDoubleEdgeDetector)
        self.assertIsInstance(processor, legacy.KorniaPantographProcessor)

    def test_the_processor_reports_its_metadata(self):
        processor = build_processor("kornia-mask-first")

        self.assertEqual(processor.metadata.name, "kornia-mask-first")
        self.assertFalse(processor.metadata.validated)

    def test_the_mask_first_prototype_declares_its_legacy_version(self):
        detector = mask_first_legacy.KorniaMaskFirstDetector()

        self.assertEqual(detector.algorithm_version, "legacy-prototype")
        self.assertNotIn("16.1", detector.algorithm_version)
        self.assertNotIn("16.1", detector.name)

    def test_the_prototype_does_not_claim_the_canonical_version(self):
        source = (PACKAGE_DIR / "mask_first_legacy.py").read_text(encoding="utf-8")

        self.assertIn("legacy", source.lower())
        self.assertIn("v16.1", source)

    def test_the_prototype_reports_its_version_in_the_metadata(self):
        processor = build_processor("kornia-mask-first")

        self.assertEqual(processor.metadata.algorithm_version, "legacy-prototype")

    def test_the_other_processors_do_not_declare_a_version(self):
        processor = build_processor("kornia-double-edge")

        self.assertIsNone(processor.metadata.algorithm_version)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
