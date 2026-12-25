"""Tests de la herramienta de releases inmutables.

Todo ocurre en carpetas temporales: **nada** de esto toca la AGX, ni
systemd, ni sudo, ni el checkout de desarrollo. El git, el reinicio del
servicio y la comprobación de salud son costuras con dobles de mentira.

Se comprueban los dos escenarios que importan:

- **fallo antes de activar**: el release activo sigue como estaba.
- **fallo de salud después de activar**: el puntero vuelve al release
  anterior y el servicio se reinicia.
"""

from __future__ import annotations

import importlib.util
import io
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "pantograph_release.py"


def _load_release_tooling():
    """Carga el script de releases (no es un paquete)."""

    spec = importlib.util.spec_from_file_location("pantograph_release", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    # El módulo tiene que estar en sys.modules antes de ejecutarlo: los
    # dataclasses necesitan resolver su propio módulo para las anotaciones.
    sys.modules["pantograph_release"] = module
    spec.loader.exec_module(module)
    return module


release = _load_release_tooling()


def _fake_git(entries: dict[str, str]):
    """Git de mentira: crea el tar del release con las entradas pedidas."""

    def git(args, *, cwd):
        output = None
        for arg in args:
            if arg.startswith("--output="):
                output = Path(arg.split("=", 1)[1])

        if output is None:
            raise AssertionError("el runner de git tiene que recibir --output")

        with tarfile.open(output, "w") as tar:
            for name, content in entries.items():
                data = content.encode("utf-8")
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))

        return 0

    return git


def _failing_git(args, *, cwd):
    """Git de mentira que falla."""

    raise release.ReleaseError("git archive falló: la referencia no existe")


class ReleaseToolingTests(unittest.TestCase):
    """Base con carpetas temporales y una disposición segura."""

    def setUp(self):
        self._folder = tempfile.TemporaryDirectory()
        self.root = Path(self._folder.name)
        self.releases = self.root / "releases"
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        (self.checkout / "sentinel.txt").write_text("no tocar", encoding="utf-8")
        self.layout = release.ReleaseLayout(
            releases_dir=self.releases,
            checkout_dir=self.checkout,
            config_file=self.root / "etc" / "pantograph-worker.env",
            state_dir=self.root / "var" / "lib" / "pantograph",
        )

    def tearDown(self):
        self._folder.cleanup()

    def _prepare(self, sha: str = "a" * 40) -> Path:
        return release.materialize(
            sha,
            self.layout,
            git=_fake_git({"README.md": "release", "app.py": "print('hola')"}),
        )

    def _activate(self, sha: str = "a" * 40, *, health=lambda: True):
        """Materializa y activa un release (con salud buena)."""

        self._prepare(sha)
        return release.activate(
            sha,
            self.layout,
            health=health,
            git=_fake_git({"README.md": "release"}),
        )


class LayoutTests(ReleaseToolingTests):
    """La disposición tiene que ser segura antes de tocar nada."""

    def test_the_releases_cannot_live_inside_the_checkout(self):
        layout = release.ReleaseLayout(
            releases_dir=self.checkout / "releases",
            checkout_dir=self.checkout,
        )

        with self.assertRaises(release.ReleaseError):
            layout.validate()

    def test_the_configuration_cannot_live_inside_the_releases(self):
        layout = release.ReleaseLayout(
            releases_dir=self.releases,
            checkout_dir=self.checkout,
            config_file=self.releases / "pantograph-worker.env",
        )

        with self.assertRaises(release.ReleaseError):
            layout.validate()

    def test_the_state_cannot_live_inside_the_releases(self):
        layout = release.ReleaseLayout(
            releases_dir=self.releases,
            checkout_dir=self.checkout,
            state_dir=self.releases / "state",
        )

        with self.assertRaises(release.ReleaseError):
            layout.validate()

    def test_a_normal_layout_is_valid(self):
        self.assertIs(self.layout.validate(), self.layout)


class MaterializeTests(ReleaseToolingTests):
    """Materializar un SHA sin tocar el checkout."""

    def test_the_release_contains_the_exported_tree(self):
        target = self._prepare()

        self.assertTrue((target / "README.md").exists())
        self.assertTrue((target / "app.py").exists())
        self.assertEqual(
            (target / release.RELEASE_MARKER).read_text(encoding="utf-8").strip(),
            "a" * 40,
        )

    def test_the_release_lives_outside_the_checkout(self):
        target = self._prepare()

        self.assertNotIn(self.checkout.resolve(), target.resolve().parents)
        self.assertTrue(str(target).startswith(str(self.releases)))

    def test_the_checkout_is_never_modified(self):
        before = sorted(path.name for path in self.checkout.iterdir())

        self._prepare()

        self.assertEqual(
            sorted(path.name for path in self.checkout.iterdir()), before
        )
        self.assertEqual(
            (self.checkout / "sentinel.txt").read_text(encoding="utf-8"),
            "no tocar",
        )

    def test_materializing_twice_reuses_the_same_release(self):
        first = self._prepare()
        second = self._prepare()

        self.assertEqual(first, second)
        self.assertEqual(len(list(first.iterdir())), 3)

    def test_a_failing_git_leaves_no_release_behind(self):
        with self.assertRaises(release.ReleaseError):
            release.materialize("b" * 40, self.layout, git=_failing_git)

        self.assertFalse((self.releases / ("b" * 40)).exists())


class ActivationTests(ReleaseToolingTests):
    """Activar, y deshacer cuando la salud no viene bien."""

    def test_activating_switches_the_pointer(self):
        self._activate("a" * 40)
        second = self._prepare("b" * 40)

        result = release.activate(
            "b" * 40,
            self.layout,
            health=lambda: True,
            git=_fake_git({"README.md": "release"}),
        )

        self.assertEqual(release.resolve_pointer(self.layout.current_link), second)
        self.assertEqual(result.previous, "a" * 40)
        self.assertFalse(result.rolled_back)

    def test_a_healthy_activation_restarts_the_service(self):
        self._prepare()
        restarted: list[str] = []

        release.activate(
            "a" * 40,
            self.layout,
            health=lambda: True,
            restart=lambda: restarted.append("restart"),
            git=_fake_git({"README.md": "release"}),
        )

        self.assertEqual(restarted, ["restart"])

    def test_a_failed_health_check_rolls_back_to_the_previous_release(self):
        self._activate("a" * 40)
        self._prepare("b" * 40)
        restarted: list[str] = []

        with self.assertRaises(release.ActivationFailed):
            release.activate(
                "b" * 40,
                self.layout,
                health=lambda: False,
                restart=lambda: restarted.append("restart"),
                git=_fake_git({"README.md": "release"}),
            )

        self.assertEqual(
            release.resolve_pointer(self.layout.current_link).name,
            "a" * 40,
        )
        self.assertEqual(restarted, ["restart", "restart"])

    def test_a_failure_before_the_activation_leaves_the_pointer_alone(self):
        self._activate("a" * 40)

        with self.assertRaises(release.ReleaseError):
            release.activate(
                "z" * 40,
                self.layout,
                health=lambda: True,
                git=_failing_git,
            )

        self.assertEqual(
            release.resolve_pointer(self.layout.current_link).name,
            "a" * 40,
        )

    def test_a_failed_first_activation_leaves_no_pointer(self):
        self._prepare("a" * 40)

        with self.assertRaises(release.ActivationFailed):
            release.activate(
                "a" * 40,
                self.layout,
                health=lambda: False,
                git=_fake_git({"README.md": "release"}),
            )

        self.assertIsNone(release.resolve_pointer(self.layout.current_link))

    def test_the_rollback_command_goes_back_one_release(self):
        first = self._prepare("a" * 40)
        second = self._prepare("b" * 40)
        release.activate(
            "b" * 40,
            self.layout,
            health=lambda: True,
            git=_fake_git({"README.md": "release"}),
        )

        previous = release.rollback(self.layout)

        self.assertEqual(previous, first)
        self.assertEqual(release.resolve_pointer(self.layout.current_link), first)
        self.assertEqual(second.name, "b" * 40)


class StatusTests(ReleaseToolingTests):
    """Qué está activo."""

    def test_the_status_lists_the_releases_and_the_current_one(self):
        self._prepare("a" * 40)
        self._prepare("b" * 40)
        release.activate(
            "b" * 40,
            self.layout,
            health=lambda: True,
            git=_fake_git({"README.md": "release"}),
        )

        snapshot = release.status(self.layout)

        self.assertEqual(snapshot["current"], "b" * 40)
        self.assertEqual(sorted(snapshot["releases"]), ["a" * 40, "b" * 40])
        self.assertEqual(snapshot["config_file"], str(self.layout.config_file))
        self.assertEqual(snapshot["state_dir"], str(self.layout.state_dir))

    def test_the_status_without_releases_is_empty(self):
        snapshot = release.status(self.layout)

        self.assertIsNone(snapshot["current"])
        self.assertEqual(snapshot["releases"], [])


class PointerTests(ReleaseToolingTests):
    """El puntero atómico: symlink donde se puede, fichero donde no."""

    def test_the_pointer_mode_is_reported(self):
        self._prepare()

        result = release.activate(
            "a" * 40,
            self.layout,
            health=lambda: True,
            git=_fake_git({"README.md": "release"}),
        )

        self.assertIn(result.pointer_mode, ("symlink", "pointer-file"))

    def test_the_pointer_resolves_to_the_release(self):
        target = self._prepare()

        release.activate(
            "a" * 40,
            self.layout,
            health=lambda: True,
            git=_fake_git({"README.md": "release"}),
        )

        self.assertEqual(
            release.resolve_pointer(self.layout.current_link).resolve(),
            target.resolve(),
        )

    def test_a_pointer_file_can_be_read_back(self):
        """El modo sin symlinks también resuelve (mismo contrato)."""

        target = self._prepare()
        release.write_pointer(
            target,
            self.layout.current_link,
            prefer_symlink=False,
        )

        self.assertEqual(
            release.resolve_pointer(self.layout.current_link).resolve(),
            target.resolve(),
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
