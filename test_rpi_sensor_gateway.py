"""Pruebas del gateway de sensores de la Raspberry.

Se ejecutan con la biblioteca estándar, sin dependencias externas::

    python3 test_rpi_sensor_gateway.py
    # o con pytest:
    pytest -q test_rpi_sensor_gateway.py

Cubren la lógica determinista: selección de posición, estadísticas de
vibración, almacén SQLite con WAL y store-and-forward, forma del payload de
telemetría y defaults del bridge de la NX.
"""

import json
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from services.rpi_sensor_gateway.app import SensorGateway
from services.rpi_sensor_gateway.config import (
    Icm20948Config,
    NeoM8PConfig,
    ZedF9RConfig,
    load_config,
)
from services.rpi_sensor_gateway.sensors.icm20948 import _s16
from services.rpi_sensor_gateway.storage.sqlite_store import SqliteStore
from services.rpi_sensor_gateway.telemetry.position import (
    MAX_FIX_AGE_S,
    build_position,
    is_valid_fix,
)
from services.rpi_sensor_gateway.telemetry.schema import (
    TELEMETRY_ROOT_KEYS,
    PositionMethod,
    PositionSource,
    TimestampSource,
)
from services.rpi_sensor_gateway.telemetry.vibration import VibrationWindow


def make_fix(**overrides):
    """Fix GNSS sintético y válido."""

    fix = {
        "available": True,
        "valid": True,
        "fix_type": 3,
        "fix_type_name": "3D FIX",
        "num_sv": 12,
        "lat": -12.0794825,
        "lon": -77.0723911,
        "alt_m": 88.464,
        "speed_mps": 0.009,
        "heading_deg": 0.0,
        "h_acc_m": 2.087,
        "v_acc_m": 3.305,
        "hdop": 0.99,
        "utc_ns": 1793500000_000000000,
        "utc_valid": True,
        "source_timestamp": 564528000,
        "received_at": 1000.0,
        "age_s": 0.5,
    }
    fix.update(overrides)
    return fix


# ---------------------------------------------------------------------------
# Selección de posición
# ---------------------------------------------------------------------------

class PositionSelectionTest(unittest.TestCase):

    def test_zed_f9r_wins_when_valid(self):
        position = build_position(make_fix(), make_fix(lat=1.0, lon=2.0))
        self.assertEqual(position["source"], PositionSource.ZED_F9R.value)
        self.assertEqual(position["method"], PositionMethod.DIRECT.value)
        self.assertEqual(position["lat"], -12.0794825)

    def test_falls_back_to_neo_m8p(self):
        position = build_position(make_fix(valid=False), make_fix(lat=1.0, lon=2.0))
        self.assertEqual(position["source"], PositionSource.NEO_M8P_BACKUP.value)
        self.assertEqual(position["method"], PositionMethod.DIRECT.value)
        self.assertEqual(position["lat"], 1.0)

    def test_unavailable_when_no_receiver_has_a_fix(self):
        position = build_position(None, make_fix(valid=False))
        self.assertEqual(position["source"], PositionSource.UNAVAILABLE.value)
        self.assertEqual(position["method"], PositionMethod.UNAVAILABLE.value)
        self.assertIsNone(position["lat"])

    def test_stale_zed_fix_is_not_used(self):
        stale = make_fix(age_s=MAX_FIX_AGE_S + 1.0)
        position = build_position(stale, make_fix(lat=3.0, lon=4.0))
        self.assertEqual(position["source"], PositionSource.NEO_M8P_BACKUP.value)

    def test_out_of_range_coordinates_are_invalid(self):
        self.assertFalse(is_valid_fix(make_fix(lat=91.0)))
        self.assertFalse(is_valid_fix(make_fix(lon=-181.0)))
        self.assertTrue(is_valid_fix(make_fix()))

    def test_missing_coordinates_are_invalid(self):
        self.assertFalse(is_valid_fix(make_fix(lat=None)))
        self.assertFalse(is_valid_fix(make_fix(lon=None)))
        self.assertFalse(is_valid_fix(None))

    def test_inertial_estimate_is_never_emitted(self):
        position = build_position(None, None)
        self.assertNotIn("inertial_estimate", position.values())
        self.assertNotIn("inertial_estimate", json.dumps(position))


# ---------------------------------------------------------------------------
# Estadísticas de vibración
# ---------------------------------------------------------------------------

class VibrationWindowTest(unittest.TestCase):

    def test_statistics_of_a_known_series(self):
        window = VibrationWindow(window_s=10.0)
        for value in (-1.0, 0.0, 1.0, 2.0):
            window.add(value, now=0.0)

        stats = window.stats()
        self.assertAlmostEqual(stats["accel_z_mean"], 0.5)
        # RMS = sqrt((1 + 0 + 1 + 4) / 4) = sqrt(1.5)
        self.assertAlmostEqual(stats["accel_z_rms"], (1.5 ** 0.5), places=6)
        self.assertAlmostEqual(stats["accel_z_peak"], 2.0)
        self.assertAlmostEqual(stats["accel_z_peak_to_peak"], 3.0)
        self.assertEqual(stats["window_samples"], 4)

    def test_empty_window_returns_none(self):
        stats = VibrationWindow(window_s=1.0).stats()
        self.assertIsNone(stats["accel_z_mean"])
        self.assertIsNone(stats["accel_z_rms"])
        self.assertIsNone(stats["accel_z_peak"])
        self.assertIsNone(stats["accel_z_peak_to_peak"])

    def test_samples_outside_the_window_are_evicted(self):
        window = VibrationWindow(window_s=1.0)
        window.add(10.0, now=0.0)
        window.add(0.0, now=2.0)
        stats = window.stats()
        self.assertEqual(stats["window_samples"], 1)
        self.assertAlmostEqual(stats["accel_z_mean"], 0.0)

    def test_no_fft_keys_are_produced(self):
        window = VibrationWindow(window_s=1.0)
        window.add(0.5, now=0.0)
        stats = window.stats()
        for key in stats:
            self.assertNotIn("fft", key.lower())
            self.assertNotIn("spectrum", key.lower())


# ---------------------------------------------------------------------------
# Almacén SQLite
# ---------------------------------------------------------------------------

class SqliteStoreTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "telemetry.db")
        self.store = SqliteStore(self.path, retention_seconds=3600.0)
        self.store.open()

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_wal_is_enabled(self):
        self.assertEqual(self.store.journal_mode.lower(), "wal")

    def test_schema_has_the_expected_columns(self):
        conn = sqlite3.connect(self.path)
        try:
            columns = [row[1] for row in conn.execute("PRAGMA table_info(sensor_samples)")]
        finally:
            conn.close()
        self.assertEqual(
            columns,
            ["id", "utc_ns", "monotonic_ns", "source", "payload_json", "delivered", "created_at"],
        )

    def test_indexes_on_utc_ns_and_delivered(self):
        conn = sqlite3.connect(self.path)
        try:
            indexed = set()
            for row in conn.execute("PRAGMA index_list(sensor_samples)"):
                name = row[1]
                for info in conn.execute("PRAGMA index_info(%s)" % name):
                    indexed.add(info[2])
        finally:
            conn.close()
        self.assertIn("utc_ns", indexed)
        self.assertIn("delivered", indexed)

    def test_store_and_forward_delivery_cycle(self):
        payload = {"timestamp": {"utc_ns": 1}}
        first = self.store.store(1, 2, "zed_f9r", payload, delivered=False)
        second = self.store.store(3, 4, "zed_f9r", payload, delivered=False)

        self.assertEqual(self.store.count(), 2)
        self.assertEqual(self.store.count(delivered=False), 2)
        self.assertEqual(self.store.count(delivered=True), 0)

        pending = self.store.pending()
        self.assertEqual([record.id for record in pending], [first, second])
        self.assertEqual(pending[0].payload, payload)

        marked = self.store.mark_delivered([record.id for record in pending])
        self.assertEqual(marked, 2)
        self.assertEqual(self.store.count(delivered=False), 0)
        self.assertEqual(self.store.count(delivered=True), 2)

        # No se borra nada al entregar: la auditoría lo requiere.
        self.assertEqual(self.store.count(), 2)

    def test_purge_respects_retention(self):
        # Retención de 1 s: se purga lo que sea más antiguo que eso.
        store = SqliteStore(os.path.join(self.tmp.name, "short.db"), retention_seconds=1.0)
        store.open()
        try:
            store.store(1, 2, "zed_f9r", {"a": 1}, delivered=True)
            # Dentro de la ventana de retención: no se borra nada.
            self.assertEqual(store.purge_expired(now_ns=time_now_ns()), 0)
            self.assertEqual(store.count(), 1)
            # Pasada la ventana: se borra.
            self.assertEqual(store.purge_expired(now_ns=time_now_ns() + 5_000_000_000), 1)
            self.assertEqual(store.count(), 0)
        finally:
            store.close()

    def test_purge_is_disabled_with_zero_retention(self):
        store = SqliteStore(os.path.join(self.tmp.name, "keep.db"), retention_seconds=0.0)
        store.open()
        try:
            store.store(1, 2, "zed_f9r", {"a": 1}, delivered=True)
            self.assertEqual(store.purge_expired(now_ns=time_now_ns() + 10_000_000_000), 0)
            self.assertEqual(store.count(), 1)
        finally:
            store.close()

    def test_latest_returns_the_newest_payload(self):
        self.store.store(1, 2, "zed_f9r", {"n": 1}, delivered=True)
        self.store.store(3, 4, "zed_f9r", {"n": 2}, delivered=True)
        self.assertEqual(self.store.latest_payload(), {"n": 2})


def time_now_ns():
    import time

    return time.time_ns()


# ---------------------------------------------------------------------------
# Forma del payload de telemetría
# ---------------------------------------------------------------------------

class TelemetryPayloadTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config = load_config()
        object.__setattr__(
            self.config,
            "sqlite_path",
            os.path.join(self.tmp.name, "telemetry.db"),
        )
        self.gateway = SensorGateway(self.config)

    def tearDown(self):
        self.tmp.cleanup()

    def test_payload_has_exactly_the_contract_keys(self):
        sample = self.gateway.build_sample()
        self.assertEqual(set(sample.keys()), set(TELEMETRY_ROOT_KEYS))

    def test_timestamp_block(self):
        timing = self.gateway.build_sample()["timestamp"]
        self.assertEqual(
            set(timing.keys()),
            {"utc_ns", "utc_iso", "monotonic_ns", "source_timestamp", "timestamp_source"},
        )
        self.assertIsInstance(timing["utc_ns"], int)
        self.assertIsInstance(timing["monotonic_ns"], int)
        self.assertTrue(timing["utc_iso"].endswith("+00:00"))
        self.assertIn(timing["timestamp_source"], ("gnss", "system"))

    def test_position_block(self):
        position = self.gateway.build_sample()["position"]
        self.assertEqual(
            set(position.keys()),
            {"lat", "lon", "alt_m", "speed_mps", "heading_deg", "source", "method", "quality"},
        )

    def test_system_timestamp_when_no_gnss_utc(self):
        timing = self.gateway.build_sample()["timestamp"]
        self.assertEqual(timing["timestamp_source"], TimestampSource.SYSTEM.value)

    def test_payload_is_json_serialisable(self):
        blob = json.dumps(self.gateway.build_sample())
        self.assertIn('"zed_f9r"', blob)
        self.assertIn('"neo_m8p"', blob)
        self.assertIn('"icm20948"', blob)


# ---------------------------------------------------------------------------
# Bridge de la NX
# ---------------------------------------------------------------------------

class SensorBridgeDefaultsTest(unittest.TestCase):

    def _bridge(self):
        import importlib

        from services.nx_gateway import sensor_bridge as module

        return importlib.reload(module).RaspberrySensorBridge()

    def test_default_targets_the_private_raspberry_link(self):
        for name in ("RASPBERRY_HTTP_BASE", "RASPBERRY_WS_URL"):
            os.environ.pop(name, None)
        bridge = self._bridge()
        self.assertEqual(bridge.http_base, "http://10.43.0.2:9000")
        self.assertEqual(bridge.ws_url, "ws://10.43.0.2:9000/ws/telemetry")

    def test_environment_overrides_the_defaults(self):
        os.environ["RASPBERRY_HTTP_BASE"] = "http://127.0.0.1:9999/"
        os.environ["RASPBERRY_WS_URL"] = "ws://127.0.0.1:9999/ws/telemetry"
        try:
            bridge = self._bridge()
            self.assertEqual(bridge.http_base, "http://127.0.0.1:9999")
            self.assertEqual(bridge.ws_url, "ws://127.0.0.1:9999/ws/telemetry")
        finally:
            os.environ.pop("RASPBERRY_HTTP_BASE", None)
            os.environ.pop("RASPBERRY_WS_URL", None)


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

class Signed16Test(unittest.TestCase):

    def test_positive_and_negative(self):
        self.assertEqual(_s16(0x00, 0x10), 16)
        self.assertEqual(_s16(0xFF, 0xF0), -16)
        self.assertEqual(_s16(0x80, 0x00), -32768)
        self.assertEqual(_s16(0x7F, 0xFF), 32767)


if __name__ == "__main__":
    unittest.main(verbosity=2)
