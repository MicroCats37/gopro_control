"""Pruebas del gateway de sensores de la Raspberry.

Se ejecutan con la biblioteca estándar, sin dependencias externas::

    python3 test_rpi_sensor_gateway.py
    # o con pytest:
    pytest -q test_rpi_sensor_gateway.py

Cubren la lógica determinista: selección de posición, estadísticas de
vibración, almacén SQLite con WAL y store-and-forward, forma del payload de
telemetría y defaults del bridge de la NX.
"""

import asyncio
import json
import os
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unittest

_TEST_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = (
    _TEST_DIR
    if os.path.isdir(os.path.join(_TEST_DIR, "services"))
    else os.path.dirname(_TEST_DIR)
)
sys.path.insert(0, REPO_ROOT)

from services.rpi_sensor_gateway.app import SensorGateway, create_app
from services.rpi_sensor_gateway.config import (
    Icm20948Config,
    NeoM8PConfig,
    ZedF9RConfig,
    load_config,
)
from services.rpi_sensor_gateway.sensors.icm20948 import Icm20948Sensor, _s16
from services.rpi_sensor_gateway.sensors.neo_m8p import NeoM8PSensor
from services.rpi_sensor_gateway.storage.sqlite_store import (
    SqliteStore,
    StorageWriteBlocked,
)
from services.rpi_sensor_gateway.telemetry.clock import (
    ClockSyncMonitor,
    parse_chrony_tracking,
)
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
    make_sample_id,
    normalize_sample,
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

    def test_a_fix_of_the_real_zed_period_is_still_valid(self):
        # El ZED-F9R entrega NAV-PVT cada ~6 s (medido: 0,167 Hz), asi que un
        # fix de 6 s es el caso normal y no debe descartarse por caducado.
        six_seconds_old = make_fix(age_s=6.0)
        position = build_position(six_seconds_old, None)
        self.assertEqual(position["source"], PositionSource.ZED_F9R.value)
        self.assertTrue(position["quality"]["valid"])
        self.assertEqual(position["lat"], -12.0794825)

    def test_a_frozen_fix_is_rejected(self):
        # Un fix congelado (minutos sin refrescar) si se descarta.
        frozen = make_fix(age_s=30.0)
        position = build_position(frozen, None)
        self.assertEqual(position["source"], PositionSource.UNAVAILABLE.value)
        self.assertFalse(position["quality"]["valid"])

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
            now = time_now_ns()
            store.store(now, 2, "zed_f9r", {"a": 1}, delivered=True)
            # Dentro de la ventana de retención: no se borra nada.
            self.assertEqual(store.purge_expired(now_ns=now), 0)
            self.assertEqual(store.count(), 1)
            # Pasada la ventana: se borra.
            self.assertEqual(store.purge_expired(now_ns=now + 5_000_000_000), 1)
            self.assertEqual(store.count(), 0)
        finally:
            store.close()

    def test_purge_never_deletes_pending_samples(self):
        store = SqliteStore(os.path.join(self.tmp.name, "pending.db"), retention_seconds=1.0)
        store.open()
        try:
            now = time_now_ns()
            store.store(now, 2, "zed_f9r", {"a": 1}, delivered=False)
            store.store(now, 3, "zed_f9r", {"a": 2}, delivered=True)
            self.assertEqual(store.purge_expired(now_ns=now + 5_000_000_000), 1)
            self.assertEqual(store.count(), 1)
            self.assertEqual(store.count(delivered=False), 1)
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


# ---------------------------------------------------------------------------
# Historial local y estado del almacén
# ---------------------------------------------------------------------------

class SqliteHistoryTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "telemetry.db")
        self.store = SqliteStore(self.path, retention_seconds=3600.0)
        self.store.open()

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _seed(self):
        # Insertadas desordenadas a propósito: el historial ordena por utc_ns.
        for utc_ns, source in (
            (50, "zed_f9r"),
            (10, "neo_m8p_backup"),
            (30, "zed_f9r"),
            (20, "none"),
            (40, "zed_f9r"),
        ):
            self.store.store(
                utc_ns,
                utc_ns + 1000,
                source,
                {"timestamp": {"utc_ns": utc_ns}},
                delivered=False,
            )

    def test_history_orders_by_utc_ns_ascending(self):
        self._seed()
        records = self.store.history()
        self.assertEqual([record.utc_ns for record in records], [10, 20, 30, 40, 50])

    def test_history_filters_by_range_source_and_limit(self):
        self._seed()
        self.assertEqual(
            [r.utc_ns for r in self.store.history(from_ns=20, to_ns=40)],
            [20, 30, 40],
        )
        self.assertEqual(
            [r.utc_ns for r in self.store.history(source="zed_f9r")],
            [30, 40, 50],
        )
        self.assertEqual(
            [r.utc_ns for r in self.store.history(limit=2)],
            [10, 20],
        )
        self.assertEqual(
            [r.utc_ns for r in self.store.history(from_ns=35)],
            [40, 50],
        )
        self.assertEqual(
            [r.utc_ns for r in self.store.history(to_ns=30)],
            [10, 20, 30],
        )

    def test_storage_status_snapshot(self):
        empty = self.store.storage_status()
        self.assertTrue(empty["wal"])
        self.assertEqual(empty["database_path"], self.path)
        self.assertEqual(empty["total_records"], 0)
        self.assertEqual(empty["pending_records"], 0)
        self.assertEqual(empty["delivered_records"], 0)
        self.assertIsNone(empty["oldest_utc_ns"])
        self.assertIsNone(empty["newest_utc_ns"])
        self.assertGreaterEqual(empty["db_size_bytes"], 0)

        self._seed()
        oldest = self.store.history(limit=1)[0]
        self.store.mark_delivered([oldest.id])

        status = self.store.storage_status()
        for key in (
            "wal",
            "database_path",
            "total_records",
            "pending_records",
            "delivered_records",
            "oldest_utc_ns",
            "newest_utc_ns",
            "db_size_bytes",
        ):
            self.assertIn(key, status)
        self.assertEqual(status["total_records"], 5)
        self.assertEqual(status["pending_records"], 4)
        self.assertEqual(status["delivered_records"], 1)
        self.assertEqual(status["oldest_utc_ns"], 10)
        self.assertEqual(status["newest_utc_ns"], 50)
        self.assertGreater(status["db_size_bytes"], 0)

    def test_pending_reads_do_not_mark_delivered(self):
        self._seed()
        before = self.store.storage_status()
        records = self.store.pending(2)
        self.assertEqual(len(records), 2)
        after = self.store.storage_status()
        self.assertEqual(before["pending_records"], after["pending_records"])
        self.assertEqual(before["delivered_records"], after["delivered_records"])


# ---------------------------------------------------------------------------
# Retención, límite de DB y seguridad de disco
# ---------------------------------------------------------------------------

class RetentionAndDiskSafetyTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "retention.db")
        self.store = SqliteStore(self.path, retention_seconds=3600.0)
        self.store.open()
        self.now = time_now_ns()

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _seed(self, count, delivered, utc_ns, payload_size=0):
        payload = {"pad": "x" * payload_size}
        ids = []
        for index in range(count):
            ids.append(
                self.store.store(
                    utc_ns + index,
                    utc_ns + index,
                    "zed_f9r",
                    dict(payload, index=index),
                    delivered=delivered,
                )
            )
        return ids

    def _disk(self, free_percent):
        total = 100
        free = free_percent
        return {
            "disk_total_bytes": total,
            "disk_used_bytes": total - free,
            "disk_free_bytes": free,
            "disk_free_percent": free_percent,
        }

    def test_age_cleanup_deletes_only_old_delivered(self):
        old = self.now - 7200 * 1_000_000_000
        recent = self.now - 10 * 1_000_000_000
        self._seed(3, True, old)
        self._seed(2, False, old)
        self._seed(2, True, recent)

        result = self.store.run_cleanup(now_ns=self.now)

        self.assertEqual(result["deleted_by_age"], 3)
        self.assertEqual(result["pending_deleted"], 0)
        self.assertEqual(self.store.count(delivered=False), 2)
        self.assertEqual(self.store.count(delivered=True), 2)
        self.assertEqual(self.store.count(), 4)

    def test_batch_cleanup_uses_small_transactions(self):
        self.store.batch_size = 4
        self.store.retention_seconds = 1.0
        old = self.now - 7200 * 1_000_000_000
        self._seed(10, True, old)

        result = self.store.run_cleanup(now_ns=self.now)

        self.assertEqual(result["deleted_by_age"], 10)
        self.assertGreaterEqual(result["batches"], 3)
        self.assertEqual(self.store.count(), 0)

    def test_size_cleanup_deletes_oldest_delivered_but_not_pending(self):
        self.store.retention_seconds = 0.0
        self.store.max_db_mb = 0.01
        self._seed(10, True, self.now - 1000, payload_size=4000)
        self._seed(5, False, self.now - 1000, payload_size=4000)

        result = self.store.run_cleanup(now_ns=self.now)

        self.assertGreater(result["deleted_by_size"], 0)
        self.assertEqual(result["pending_deleted"], 0)
        self.assertEqual(self.store.count(delivered=False), 5)
        self.assertEqual(self.store.count(delivered=True), 0)
        self.assertEqual(result["storage_state"], "critical")
        self.assertTrue(result["disk_full_risk"])

    def test_storage_state_degraded_and_critical_by_disk(self):
        self.store.retention_seconds = 0.0
        self._seed(3, True, self.now)

        self.store._disk_snapshot = lambda: self._disk(15.0)
        status = self.store.storage_status()
        self.assertEqual(status["storage_state"], "degraded")
        self.assertTrue(status["disk_full_risk"])
        self.assertEqual(status["disk_free_percent"], 15.0)

        self.store._disk_snapshot = lambda: self._disk(5.0)
        status = self.store.storage_status()
        self.assertEqual(status["storage_state"], "critical")
        self.assertTrue(status["disk_full_risk"])

    def test_disk_pressure_cleanup_never_touches_pending(self):
        self.store.retention_seconds = 0.0
        self.store.batch_size = 2
        self._seed(6, True, self.now)
        self._seed(3, False, self.now)
        self.store._disk_snapshot = lambda: self._disk(5.0)

        result = self.store.run_cleanup(now_ns=self.now)

        self.assertGreater(result["deleted_by_disk"], 0)
        self.assertEqual(result["pending_deleted"], 0)
        self.assertEqual(self.store.count(delivered=False), 3)
        self.assertEqual(result["storage_state"], "critical")
        self.assertTrue(result["disk_full_risk"])

    def test_no_delivered_under_disk_pressure_is_critical(self):
        self.store.retention_seconds = 0.0
        self._seed(3, False, self.now)
        self.store._disk_snapshot = lambda: self._disk(5.0)

        result = self.store.run_cleanup(now_ns=self.now)

        self.assertEqual(result["deleted_rows"], 0)
        self.assertEqual(result["storage_state"], "critical")
        self.assertTrue(result["disk_full_risk"])
        self.assertEqual(self.store.count(delivered=False), 3)

    def test_wal_checkpoint_truncates_after_significant_cleanup(self):
        self.store.retention_seconds = 1.0
        self.store.batch_size = 50
        old = self.now - 7200 * 1_000_000_000
        self._seed(100, True, old, payload_size=2000)

        result = self.store.run_cleanup(now_ns=self.now)

        self.assertEqual(result["deleted_by_age"], 100)
        self.assertIsNotNone(result["checkpoint"])
        self.assertIn("truncate", result["checkpoint"])
        self.assertEqual(result["checkpoint"]["truncate"]["busy"], 0)
        self.assertLessEqual(os.path.getsize(self.path + "-wal"), 4096)

    def test_cleanup_exception_resets_active_and_keeps_store_usable(self):
        self.store.retention_seconds = 0.0
        self.store.max_db_mb = 0.0001
        self._seed(1, True, self.now)

        def boom(*_args, **_kwargs):
            raise RuntimeError("cleanup boom")

        self.store._delete_delivered_batch = boom
        result = self.store.run_cleanup(now_ns=self.now)

        self.assertIn("cleanup boom", result["error"])
        self.assertFalse(self.store.cleanup_active)
        self.assertIsNotNone(self.store.cleanup_last_error)

        del self.store._delete_delivered_batch
        new_id = self.store.store(self.now, self.now, "zed_f9r", {"ok": 1})
        self.assertGreater(new_id, 0)

    def test_cleanup_skips_when_already_active(self):
        self.store.cleanup_active = True
        try:
            result = self.store.run_cleanup(now_ns=self.now)
        finally:
            self.store.cleanup_active = False
        self.assertTrue(result["skipped"])
        self.assertEqual(result["deleted_rows"], 0)

    def test_storage_status_exposes_all_safety_fields(self):
        self._seed(2, True, self.now)

        status = self.store.storage_status()

        for key in (
            "storage_state",
            "disk_full_risk",
            "db_size_bytes",
            "wal_size_bytes",
            "sqlite_page_count",
            "sqlite_freelist_count",
            "disk_total_bytes",
            "disk_free_bytes",
            "disk_free_percent",
            "retention_seconds",
            "max_db_mb",
            "min_free_disk_percent",
            "critical_free_disk_percent",
            "total_records",
            "delivered_records",
            "pending_records",
            "cleanup_last_run",
            "cleanup_last_deleted_rows",
            "cleanup_total_deleted_rows",
            "cleanup_active",
        ):
            self.assertIn(key, status)
        self.assertIn(status["storage_state"], ("ok", "degraded", "critical"))
        self.assertEqual(status["max_db_mb"], 2048.0)
        self.assertEqual(status["min_free_disk_percent"], 20.0)
        self.assertEqual(status["critical_free_disk_percent"], 10.0)
        self.assertFalse(status["cleanup_active"])

    def test_store_writes_progress_during_cleanup(self):
        self.store.retention_seconds = 1.0
        self.store.batch_size = 1
        old = self.now - 7200 * 1_000_000_000
        self._seed(50, True, old)

        errors = []

        def writer():
            for index in range(50):
                try:
                    self.store.store(
                        self.now,
                        self.now,
                        "zed_f9r",
                        {"live": index},
                        delivered=False,
                    )
                except Exception as exc:  # pragma: no cover - fallo inesperado
                    errors.append(exc)

        thread = threading.Thread(target=writer)
        thread.start()
        try:
            result = self.store.run_cleanup(now_ns=self.now)
        finally:
            thread.join()

        self.assertEqual(errors, [])
        self.assertEqual(result["deleted_by_age"], 50)
        self.assertEqual(self.store.count(delivered=False), 50)

    def test_replay_coexists_with_cleanup(self):
        self.store.retention_seconds = 1.0
        old = self.now - 7200 * 1_000_000_000
        self._seed(2, True, old)
        pending_ids = self._seed(2, False, old)

        self.store.run_cleanup(now_ns=self.now)

        pending = self.store.pending()
        self.assertEqual([record.id for record in pending], pending_ids)
        self.store.mark_delivered([record.id for record in pending])
        self.assertEqual(self.store.count(delivered=False), 0)
        self.assertEqual(self.store.count(delivered=True), 2)


# ---------------------------------------------------------------------------
# Fail-safe de disco: bloqueo de escritura y recuperación de espacio
# ---------------------------------------------------------------------------

class DiskFailSafeTest(unittest.TestCase):
    """auto_vacuum incremental, bloqueo de escritura y vacuum acotado."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "fail_safe.db")
        self.store = SqliteStore(self.path, retention_seconds=1.0)
        self.store.open()
        self.addCleanup(self.store.close)
        self.now = time_now_ns()

    def _disk(self, free_percent):
        total = 100
        free = free_percent
        return {
            "disk_total_bytes": total,
            "disk_used_bytes": total - free,
            "disk_free_bytes": free,
            "disk_free_percent": free_percent,
        }

    def _seed(self, count, delivered, utc_ns, payload_size=0):
        payload = {"pad": "x" * payload_size}
        ids = []
        for index in range(count):
            ids.append(
                self.store.store(
                    utc_ns + index,
                    utc_ns + index,
                    "zed_f9r",
                    dict(payload, index=index),
                    delivered=delivered,
                )
            )
        return ids

    def test_new_database_enables_incremental_auto_vacuum(self):
        conn = sqlite3.connect(self.path)
        try:
            mode = conn.execute("PRAGMA auto_vacuum").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(mode, 2, "las bases nuevas deben usar INCREMENTAL")
        self.assertEqual(self.store._sqlite_snapshot()["auto_vacuum"], 2)

    def test_an_existing_database_is_not_reconfigured(self):
        legacy = os.path.join(self.tmp.name, "legacy.db")
        conn = sqlite3.connect(legacy)
        try:
            conn.execute("CREATE TABLE legacy_marker (id INTEGER PRIMARY KEY)")
            conn.commit()
        finally:
            conn.close()

        store = SqliteStore(legacy, retention_seconds=1.0)
        store.open()
        self.addCleanup(store.close)
        # Cambiar auto_vacuum en una base con datos exigiría un VACUUM completo.
        self.assertEqual(store._sqlite_snapshot()["auto_vacuum"], 0)
        vacuum = store._incremental_vacuum()
        self.assertEqual(vacuum["skipped"], "auto_vacuum_not_incremental")
        self.assertEqual(vacuum["reclaimed_pages"], 0)

    def test_store_refuses_writes_under_critical_disk(self):
        self.store._disk_snapshot = lambda: self._disk(5.0)
        before = self.store.count()

        with self.assertRaises(StorageWriteBlocked):
            self.store.store(1, 2, "zed_f9r", {"a": 1})

        # No se insertó nada: el rechazo ocurre antes de tocar SQLite.
        self.assertEqual(self.store.count(), before)
        status = self.store.storage_status()
        self.assertTrue(status["writes_blocked"])
        self.assertEqual(status["storage_state"], "critical")

    def test_writes_resume_only_at_or_above_the_minimum(self):
        self.store._disk_snapshot = lambda: self._disk(5.0)
        with self.assertRaises(StorageWriteBlocked):
            self.store.store(1, 2, "zed_f9r", {"a": 1})

        # Entre crítico (10 %) y mínimo (20 %) el bloqueo se mantiene.
        self.store._disk_snapshot = lambda: self._disk(15.0)
        with self.assertRaises(StorageWriteBlocked):
            self.store.store(2, 3, "zed_f9r", {"a": 2})
        self.assertTrue(self.store.storage_status()["writes_blocked"])

        # A partir del mínimo se desbloquea y vuelve a escribir.
        self.store._disk_snapshot = lambda: self._disk(20.0)
        new_id = self.store.store(3, 4, "zed_f9r", {"a": 3})
        self.assertGreater(new_id, 0)
        status = self.store.storage_status()
        self.assertFalse(status["writes_blocked"])
        self.assertEqual(self.store.count(), 1)

    def test_blocking_never_deletes_pending_rows(self):
        self.store._disk_snapshot = lambda: self._disk(50.0)
        pending_ids = self._seed(3, False, self.now)
        self._seed(2, True, self.now)

        self.store._disk_snapshot = lambda: self._disk(5.0)
        with self.assertRaises(StorageWriteBlocked):
            self.store.store(self.now, self.now, "zed_f9r", {"a": 1})

        result = self.store.run_cleanup(now_ns=self.now + 10_000_000_000)

        self.assertEqual(result["pending_deleted"], 0)
        self.assertEqual(self.store.count(delivered=False), 3)
        self.assertEqual(
            [record.id for record in self.store.pending()],
            pending_ids,
        )

    def test_incremental_vacuum_is_bounded_after_delivered_deletion(self):
        self.store._disk_snapshot = lambda: self._disk(60.0)
        self.store.batch_size = 50
        old = self.now - 7200 * 1_000_000_000
        self._seed(300, True, old, payload_size=4000)
        self._seed(3, False, old, payload_size=4000)
        # Tope pequeño para comprobar que el vacuum está acotado.
        self.store.max_incremental_vacuum_pages = 2

        result = self.store.run_cleanup(now_ns=self.now)

        self.assertEqual(result["deleted_by_age"], 300)
        self.assertEqual(result["pending_deleted"], 0)
        vacuum = result["vacuum"]
        self.assertIsNotNone(vacuum)
        self.assertIsNone(vacuum["error"])
        self.assertGreaterEqual(vacuum["freelist_before"], 2)
        self.assertEqual(vacuum["reclaimed_pages"], 2)
        self.assertEqual(
            vacuum["freelist_after"], vacuum["freelist_before"] - 2
        )
        # El checkpoint del WAL se conserva.
        self.assertIsNotNone(result["checkpoint"])
        self.assertIn("truncate", result["checkpoint"])
        # Las pendientes siguen intactas.
        self.assertEqual(self.store.count(delivered=False), 3)


# ---------------------------------------------------------------------------
# Contrato determinista y endpoints HTTP/WS
# ---------------------------------------------------------------------------

class SampleIdContractTest(unittest.TestCase):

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

    def test_make_sample_id_is_deterministic(self):
        self.assertEqual(make_sample_id(1700000000000000000, 1), "rpi-1700000000000000000-1")
        self.assertEqual(
            make_sample_id(1700000000000000000, 1),
            make_sample_id(1700000000000000000, 1),
        )

    def test_every_sample_gets_a_unique_monotonic_id(self):
        first = self.gateway.build_sample()
        second = self.gateway.build_sample()

        for sample in (first, second):
            self.assertRegex(sample["sample_id"], r"^rpi-\d+-\d+$")
            utc_part, sequence_part = sample["sample_id"][4:].rsplit("-", 1)
            self.assertEqual(int(utc_part), sample["timestamp"]["utc_ns"])
            self.assertGreater(int(sequence_part), 0)

        self.assertNotEqual(first["sample_id"], second["sample_id"])
        first_sequence = int(first["sample_id"].rsplit("-", 1)[1])
        second_sequence = int(second["sample_id"].rsplit("-", 1)[1])
        self.assertEqual(second_sequence, first_sequence + 1)

    def test_normalize_fills_missing_blocks_and_derives_the_id(self):
        sample = normalize_sample({"timestamp": {"utc_ns": 42}}, fallback_sequence=9)
        self.assertEqual(sample["sample_id"], "rpi-42-9")
        self.assertEqual(sample["position"], {})
        for key in ("zed_f9r", "neo_m8p", "icm20948"):
            self.assertEqual(sample[key], {"available": False, "reason": "no_data"})

    def test_normalize_keeps_an_existing_sample_id(self):
        sample = normalize_sample({"sample_id": "rpi-7-3"})
        self.assertEqual(sample["sample_id"], "rpi-7-3")
        self.assertIn("timestamp", sample)


class ApiEndpointsTest(unittest.TestCase):

    def setUp(self):
        from fastapi.testclient import TestClient

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        config = load_config()
        object.__setattr__(
            config,
            "sqlite_path",
            os.path.join(self.tmp.name, "api.db"),
        )
        self.application = create_app(config)
        self.gateway = self.application.state.gateway

        async def fake_start():
            self.gateway.store.open()

        async def fake_stop():
            self.gateway.store.close()

        # En estas pruebas no se arrancan los sensores reales.
        self.gateway.start = fake_start
        self.gateway.stop = fake_stop

        self.client_context = TestClient(self.application)
        self.client = self.client_context.__enter__()
        self.addCleanup(self.client_context.__exit__, None, None, None)

    def _seed(self):
        for utc_ns, source in (
            (50, "zed_f9r"),
            (10, "neo_m8p_backup"),
            (30, "zed_f9r"),
            (20, "none"),
            (40, "zed_f9r"),
        ):
            self.gateway.store.store(
                utc_ns,
                utc_ns + 1000,
                source,
                {"timestamp": {"utc_ns": utc_ns}},
                delivered=False,
            )

    def test_health_and_storage_status(self):
        health = self.client.get("/health")
        self.assertEqual(health.status_code, 200)
        self.assertTrue(health.json()["ok"])

        status = self.client.get("/storage/status")
        self.assertEqual(status.status_code, 200)
        body = status.json()
        for key in (
            "wal",
            "database_path",
            "total_records",
            "pending_records",
            "delivered_records",
            "oldest_utc_ns",
            "newest_utc_ns",
            "db_size_bytes",
        ):
            self.assertIn(key, body)
        self.assertTrue(body["wal"])

    def test_health_exposes_storage_safety_fields(self):
        body = self.client.get("/health").json()
        for key in (
            "storage_state",
            "disk_free_percent",
            "disk_full_risk",
            "cleanup_active",
            "pending_records",
        ):
            self.assertIn(key, body)
        self.assertEqual(body["storage_state"], "ok")
        self.assertFalse(body["cleanup_active"])
        self.assertFalse(body["disk_full_risk"])
        self.assertTrue(body["ok"])

    def test_health_stays_ok_while_cleanup_is_active(self):
        self.gateway.store.cleanup_active = True
        try:
            body = self.client.get("/health").json()
        finally:
            self.gateway.store.cleanup_active = False
        self.assertTrue(body["ok"])
        self.assertEqual(body["storage_state"], "ok")
        self.assertTrue(body["cleanup_active"])

    def test_health_reports_critical_disk(self):
        self.gateway.store._disk_snapshot = lambda: {
            "disk_total_bytes": 100,
            "disk_used_bytes": 95,
            "disk_free_bytes": 5,
            "disk_free_percent": 5.0,
        }
        body = self.client.get("/health").json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["storage_state"], "critical")
        self.assertTrue(body["disk_full_risk"])

    def test_storage_status_exposes_safety_fields_over_http(self):
        body = self.client.get("/storage/status").json()
        for key in (
            "storage_state",
            "disk_full_risk",
            "sqlite_page_count",
            "sqlite_freelist_count",
            "disk_free_percent",
            "max_db_mb",
            "min_free_disk_percent",
            "critical_free_disk_percent",
            "cleanup_last_run",
            "cleanup_last_deleted_rows",
            "cleanup_total_deleted_rows",
            "cleanup_active",
        ):
            self.assertIn(key, body)

    def test_latest_returns_503_without_samples(self):
        response = self.client.get("/telemetry/latest")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"], "no_samples")

    def test_latest_normalizes_a_legacy_sample(self):
        self.gateway.store.store(
            50, 1050, "zed_f9r", {"timestamp": {"utc_ns": 50}}, delivered=False)
        response = self.client.get("/telemetry/latest")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["sample_id"], "rpi-50-1")
        for key in ("position", "zed_f9r", "neo_m8p", "icm20948"):
            self.assertIn(key, body)

    def test_history_returns_utc_ordered_items(self):
        self._seed()
        response = self.client.get("/telemetry/history")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["count"], 5)
        self.assertEqual(
            [item["timestamp"]["utc_ns"] for item in body["items"]],
            [10, 20, 30, 40, 50],
        )
        for item in body["items"]:
            self.assertRegex(item["sample_id"], r"^rpi-\d+-\d+$")

    def test_history_filters_and_limits(self):
        self._seed()
        ranged = self.client.get("/telemetry/history", params={
            "from_ns": 20, "to_ns": 40}).json()
        self.assertEqual(ranged["count"], 3)

        by_source = self.client.get("/telemetry/history", params={
            "source": "zed_f9r"}).json()
        self.assertEqual(by_source["count"], 3)

        limited = self.client.get("/telemetry/history", params={"limit": 2}).json()
        self.assertEqual(limited["count"], 2)
        self.assertEqual(limited["limit"], 2)

    def test_history_rejects_an_inverted_range(self):
        response = self.client.get("/telemetry/history", params={
            "from_ns": 20, "to_ns": 10})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "invalid_range")

    def test_history_limit_bounds(self):
        for limit in (0, 5001):
            response = self.client.get("/telemetry/history", params={"limit": limit})
            self.assertEqual(response.status_code, 422, "limit=%s" % limit)

    def test_storage_pending_is_read_only(self):
        self._seed()
        before = self.client.get("/storage/status").json()

        first = self.client.get("/storage/pending", params={"limit": 2})
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["count"], 2)
        self.assertEqual(len(first.json()["items"]), 2)

        after = self.client.get("/storage/status").json()
        self.assertEqual(before["pending_records"], after["pending_records"])
        self.assertEqual(before["delivered_records"], after["delivered_records"])

        second = self.client.get("/storage/pending", params={"limit": 2}).json()
        self.assertEqual(second["count"], 2)
        self.assertEqual(first.json()["items"][0]["id"], second["items"][0]["id"])

    def test_ws_replays_before_it_streams_live(self):
        self._seed()
        with self.client.websocket_connect("/ws/telemetry") as websocket:
            replayed = [websocket.receive_json() for _ in range(5)]
            for message in replayed:
                self.assertEqual(message["delivery_mode"], "replay")
                self.assertRegex(message["sample_id"], r"^rpi-\d+-\d+$")
            # El replay conserva el orden de inserción (stream), no utc_ns:
            # el historial es el que ordena por utc_ns.
            self.assertEqual(
                [message["timestamp"]["utc_ns"] for message in replayed],
                [50, 10, 30, 20, 40],
            )

            live_sample = self.gateway.build_sample()
            self.client.portal.call(self.gateway._publish, live_sample)
            live = websocket.receive_json()
            self.assertEqual(live["delivery_mode"], "live")
            self.assertEqual(live["sample_id"], live_sample["sample_id"])

        status = self.client.get("/storage/status").json()
        self.assertEqual(status["pending_records"], 0)
        self.assertEqual(status["delivered_records"], 6)

    def test_ws_drains_a_backlog_larger_than_one_batch(self):
        total = 1201
        for index in range(total):
            self.gateway.store.store(
                1000 + index,
                2000 + index,
                "zed_f9r",
                {"timestamp": {"utc_ns": 1000 + index}},
                delivered=False,
            )

        with self.client.websocket_connect("/ws/telemetry") as websocket:
            replayed = [websocket.receive_json() for _ in range(total)]
            self.assertTrue(
                all(message["delivery_mode"] == "replay" for message in replayed)
            )
            self.assertEqual(
                [message["timestamp"]["utc_ns"] for message in replayed],
                [1000 + index for index in range(total)],
            )

            live_sample = self.gateway.build_sample()
            self.client.portal.call(self.gateway._publish, live_sample)
            live = websocket.receive_json()
            self.assertEqual(live["delivery_mode"], "live")

        status = self.client.get("/storage/status").json()
        self.assertEqual(status["pending_records"], 0)
        self.assertEqual(status["delivered_records"], total + 1)
        self.assertGreaterEqual(self.gateway.replay_batches, 3)


class GatewayWriteBlockTest(unittest.TestCase):
    """El lazo de muestreo sobrevive a un bloqueo de escritura por disco."""

    def setUp(self):
        from fastapi.testclient import TestClient

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        config = load_config()
        object.__setattr__(
            config,
            "sqlite_path",
            os.path.join(self.tmp.name, "blocked.db"),
        )
        self.application = create_app(config)
        self.gateway = self.application.state.gateway

        async def fake_start():
            self.gateway.store.open()

        async def fake_stop():
            self.gateway.store.close()

        self.gateway.start = fake_start
        self.gateway.stop = fake_stop

        self.client_context = TestClient(self.application)
        self.client = self.client_context.__enter__()
        self.addCleanup(self.client_context.__exit__, None, None, None)

    def test_publish_survives_a_blocked_write_without_a_traceback(self):
        self.gateway.store._disk_snapshot = lambda: {
            "disk_total_bytes": 100,
            "disk_used_bytes": 95,
            "disk_free_bytes": 5,
            "disk_free_percent": 5.0,
        }
        sample = self.gateway.build_sample()

        with self.assertLogs("rpi_sensor_gateway", level="WARNING") as captured:
            self.client.portal.call(self.gateway._publish, sample)

        self.assertEqual(self.gateway.store_errors, 1)
        self.assertEqual(self.gateway.published, 1)
        self.assertEqual(self.gateway.store.count(), 0)
        self.assertTrue(
            all(record.exc_info is None for record in captured.records),
            "un bloqueo de escritura no debe volcar un traceback",
        )

        health = self.client.get("/health").json()
        self.assertTrue(health["writes_blocked"])
        self.assertFalse(health["ok"])
        self.assertEqual(health["storage_state"], "critical")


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
        self.assertTrue(
            {"utc_ns", "utc_iso", "monotonic_ns", "source_utc_ns",
             "source_timestamp", "timestamp_source"}.issubset(timing.keys())
        )
        self.assertIsInstance(timing["utc_ns"], int)
        self.assertIsInstance(timing["source_utc_ns"], int)
        self.assertEqual(timing["source_utc_ns"], timing["utc_ns"])
        self.assertIsInstance(timing["monotonic_ns"], int)
        self.assertTrue(timing["utc_iso"].endswith("+00:00"))
        self.assertIn(
            timing["timestamp_source"],
            ("zed_gnss", "neo_gnss", "agx_synced_system", "system_holdover", "system"),
        )

    def test_position_block(self):
        position = self.gateway.build_sample()["position"]
        self.assertEqual(
            set(position.keys()),
            {"lat", "lon", "alt_m", "speed_mps", "heading_deg", "source", "method", "quality"},
        )

    def test_system_timestamp_when_no_gnss_utc(self):
        timing = self.gateway.build_sample()["timestamp"]
        self.assertIn(
            timing["timestamp_source"],
            (
                TimestampSource.AGX_SYNCED_SYSTEM.value,
                TimestampSource.SYSTEM_HOLDOVER.value,
                TimestampSource.SYSTEM.value,
            ),
        )
        self.assertIn("clock_sync", timing)
        self.assertEqual(timing["source_utc_ns"], timing["utc_ns"])

    def test_payload_is_json_serialisable(self):
        blob = json.dumps(self.gateway.build_sample())
        self.assertIn('"zed_f9r"', blob)
        self.assertIn('"neo_m8p"', blob)
        self.assertIn('"icm20948"', blob)


class TimestampHierarchyTest(unittest.TestCase):

    SYNCED = """\
Reference ID    : 0A2B0001 (10.43.0.1)
Stratum         : 5
System time     : 0.000078831 seconds slow of NTP time
RMS offset      : 0.011102344 seconds
Leap status     : Normal
"""

    HOLDOVER = """\
Reference ID    : 00000000 ()
Stratum         : 0
System time     : 12.5 seconds fast of NTP time
RMS offset      : 20.0 seconds
Leap status     : Not synchronised
"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = load_config()
        object.__setattr__(
            self.config,
            "sqlite_path",
            os.path.join(self.tmp.name, "timing.db"),
        )
        self.gateway = SensorGateway(self.config)

    def _timing(self, zed=None, neo=None, tracking=None):
        self.gateway.clock = ClockSyncMonitor(
            refresh_s=0.0,
            runner=lambda: tracking,
        )
        return self.gateway._build_timing(zed, neo)

    def test_zed_utc_has_priority_and_never_uses_reception_time(self):
        zed = make_fix()
        timing = self._timing(zed=zed, neo=make_fix(utc_ns=1793600000_000000000))
        self.assertEqual(timing.timestamp_source, TimestampSource.ZED_GNSS)
        self.assertEqual(timing.utc_anchor_ns, zed["utc_ns"])
        self.assertEqual(
            timing.utc_ns, zed["utc_ns"] + int(zed["age_s"] * 1_000_000_000)
        )
        self.assertEqual(timing.source_utc_ns, timing.utc_ns)
        self.assertEqual(timing.source_timestamp, zed["source_timestamp"])

    def test_gnss_utc_is_advanced_with_monotonic_age_for_10hz_samples(self):
        first = self._timing(zed=make_fix(age_s=0.1))
        second = self._timing(zed=make_fix(age_s=0.2))
        self.assertEqual(first.timestamp_source, TimestampSource.ZED_GNSS)
        self.assertEqual(
            first.utc_ns,
            make_fix()["utc_ns"] + 100_000_000,
        )
        self.assertEqual(
            second.utc_ns - first.utc_ns,
            100_000_000,
        )
        self.assertEqual(first.utc_anchor_ns, make_fix()["utc_ns"])
        self.assertEqual(first.to_dict()["source_utc_ns"], first.utc_ns)

    def test_gnss_timestamps_never_go_backwards(self):
        first = self._timing(zed=make_fix(age_s=0.9))
        second = self._timing(zed=make_fix(age_s=0.0))
        self.assertGreater(second.utc_ns, first.utc_ns)

    def test_neo_utc_is_the_fallback_when_the_zed_has_no_utc(self):
        zed = make_fix(utc_ns=None, utc_valid=False)
        neo = make_fix(utc_ns=1793611111_000000000)
        timing = self._timing(zed=zed, neo=neo)
        self.assertEqual(timing.timestamp_source, TimestampSource.NEO_GNSS)
        self.assertEqual(timing.utc_anchor_ns, neo["utc_ns"])
        self.assertEqual(
            timing.utc_ns, neo["utc_ns"] + int(neo["age_s"] * 1_000_000_000)
        )
        self.assertEqual(timing.source_utc_ns, timing.utc_ns)

    def test_synced_system_clock_is_explicit(self):
        timing = self._timing(tracking=self.SYNCED)
        self.assertEqual(
            timing.timestamp_source, TimestampSource.AGX_SYNCED_SYSTEM
        )
        self.assertEqual(timing.to_dict()["clock_sync"]["status"], "synced")
        self.assertEqual(timing.source_utc_ns, timing.utc_ns)

    def test_unsynchronised_clock_is_reported_as_holdover(self):
        timing = self._timing(tracking=self.HOLDOVER)
        self.assertEqual(
            timing.timestamp_source, TimestampSource.SYSTEM_HOLDOVER
        )
        self.assertEqual(timing.to_dict()["clock_sync"]["status"], "holdover")

    def test_chrony_output_is_parsed(self):
        state = parse_chrony_tracking(self.SYNCED)
        self.assertIsNotNone(state)
        self.assertTrue(state.synchronized)
        self.assertEqual(state.reference, "10.43.0.1")
        self.assertEqual(state.stratum, 5)
        self.assertEqual(state.timestamp_source, "agx_synced_system")

    def test_unavailable_chrony_falls_back_to_legacy_system(self):
        timing = self._timing(tracking=None)
        self.assertEqual(timing.timestamp_source, TimestampSource.SYSTEM)
        self.assertEqual(
            timing.to_dict()["clock_sync"]["evidence"], "chronyc_unavailable"
        )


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


# ---------------------------------------------------------------------------
# Utilidades para simular hardware en las pruebas del ICM-20948
# ---------------------------------------------------------------------------

#: Escalas del ICM-20948 con ACCEL_CONFIG = +-2 g y GYRO_CONFIG = +-250 dps.
ACCEL_LSB_PER_G = 16384.0


def nmea_sentence(body):
    """Frase NMEA con su checksum correcto."""

    checksum = 0
    for byte in body.encode("ascii"):
        checksum ^= byte
    return ("$%s*%02X\r\n" % (body, checksum)).encode("ascii")


def ubx_frame(cls, mid, payload=b""):
    """Trama UBX con su checksum de Fletcher correcto."""

    head = bytes([0xB5, 0x62, cls, mid, len(payload) & 0xFF, (len(payload) >> 8) & 0xFF])
    ck_a = 0
    ck_b = 0
    for byte in head[2:] + payload:
        ck_a = (ck_a + byte) & 0xFF
        ck_b = (ck_b + ck_a) & 0xFF
    return head + payload + bytes([ck_a, ck_b])


def wait_until(predicate, timeout=10.0, interval=0.02):
    """Espera a que ``predicate`` sea cierto; devuelve si lo fue."""

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class FakeIcmBus:
    """Bus I2C simulado con un ICM-20948 (o MPU) en 0x69.

    ``z_g_series`` es la serie de aceleración del eje Z que el sensor devuelve
    en cada lectura (en g); el resto de ejes vale cero. El registro de banco
    del ICM-20948 se emula para comprobar la secuencia de configuración.
    """

    def __init__(self, z_g_series, who_am_i=0xEA, temp_raw=5056):
        self.z_g_series = list(z_g_series)
        self.who_am_i = who_am_i
        self.temp_raw = temp_raw
        self.writes = []
        self.index = 0
        self.bank = 0
        self.closed = False

    def _last_write(self, register, default=0x00):
        for _address, reg, value in reversed(self.writes):
            if reg == register:
                return value
        return default

    def read_byte_data(self, address, register):
        if register == 0x00:
            return self.who_am_i
        if register == 0x7F:
            return self.bank
        if register in (0x06, 0x07, 0x19, 0x1A, 0x6B, 0x6C):
            return self._last_write(register)
        return 0x00

    def write_byte_data(self, address, register, value):
        self.writes.append((address, register, value))
        if register == 0x7F:
            self.bank = value

    def read_i2c_block_data(self, address, register, length):
        z_g = self.z_g_series[self.index % len(self.z_g_series)]
        self.index += 1
        accel_z = int(round(z_g * ACCEL_LSB_PER_G))
        # Los registros de datos son big-endian.
        if self.who_am_i == 0xEA:
            # ICM-20948: accel(6), giroscopio(6), temperatura(2).
            values = (0, 0, accel_z, 0, 0, 0, self.temp_raw)
        else:
            # MPU-6050: accel(6), temperatura(2), giroscopio(6).
            values = (0, 0, accel_z, self.temp_raw, 0, 0, 0)
        payload = b"".join(struct.pack(">h", value) for value in values)
        return payload[:length]

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()
        return False


class FakeSmbus2:
    """Módulo ``smbus2`` simulado que devuelve siempre el mismo bus."""

    def __init__(self, bus):
        self.SMBus = lambda bus_no: bus


class FakeSerialModule:
    """Módulo ``serial`` simulado que registra los puertos que se abren."""

    def __init__(self, opened):
        self._opened = opened

    def Serial(self, port=None, **kwargs):
        self._opened.append(port)
        raise OSError("este puerto no se debe abrir: ya lo usa el ZED-F9R")


class FakeNmeaSentence:
    """Frase NMEA ya parseada."""

    def __init__(self, **fields):
        for key, value in fields.items():
            setattr(self, key, value)


class FakePynmea2Module:
    """``pynmea2`` tal y como está instalado en la Raspberry (1.18.0).

    Esa versión **no** expone ninguna clase ``NMEAReader``: solo ``parse`` y
    ``ParseError``. Es el mismo enfoque que usa ``train_navigation``.
    """

    class ParseError(Exception):
        pass

    @staticmethod
    def parse(raw_line):
        if not raw_line.startswith("$GNGGA"):
            raise FakePynmea2Module.ParseError("frase no soportada")
        return FakeNmeaSentence(
            sentence_type="GGA",
            gps_qual=1,
            num_sats=12,
            latitude=41.7988867,
            longitude=-12.0794598,
            altitude=90.4,
            horizontal_dilution=0.99,
            timestamp="13:59:57",
        )


class FakeNmeaStream:
    """Puerto serie simulado que emite frases NMEA."""

    def __init__(self, sentences):
        self.buffer = b"".join(sentences)
        self.lines = list(sentences)
        self.position = 0

    def read(self, size=1):
        chunk = self.buffer[self.position:self.position + size]
        self.position += len(chunk)
        return chunk

    def readline(self):
        if not self.lines:
            return b""
        return self.lines.pop(0)

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()
        return False


class FakeSerialWithNmea:
    """Módulo ``serial`` simulado que entrega frases NMEA."""

    def __init__(self, sentences):
        self.sentences = sentences
        self.opened = []

    def Serial(self, port=None, **kwargs):
        self.opened.append(port)
        return FakeNmeaStream(self.sentences)


# ---------------------------------------------------------------------------
# ICM-20948: identificacion, configuracion y lectura en crudo
# ---------------------------------------------------------------------------

class Icm20948DriverTest(unittest.TestCase):

    def setUp(self):
        self._real_smbus2 = sys.modules.get("smbus2")
        self.bus = FakeIcmBus([1.0])
        sys.modules["smbus2"] = FakeSmbus2(self.bus)

    def tearDown(self):
        if self._real_smbus2 is None:
            sys.modules.pop("smbus2", None)
        else:
            sys.modules["smbus2"] = self._real_smbus2

    def _start(self, z_g_series, read_rate_hz=200.0, window_s=60.0, who_am_i=0xEA):
        self.bus = FakeIcmBus(z_g_series, who_am_i=who_am_i)
        sys.modules["smbus2"] = FakeSmbus2(self.bus)
        sensor = Icm20948Sensor(
            candidate_buses=(1,),
            candidate_addresses=(0x69,),
            read_rate_hz=read_rate_hz,
            window_s=window_s,
        )
        sensor.start()
        self.addCleanup(sensor.stop)
        return sensor

    def test_identifies_the_icm20948_by_who_am_i_0xea(self):
        sensor = self._start([1.0])
        self.assertTrue(wait_until(lambda: sensor.status()["sample_count"] >= 5))

        status = sensor.status()
        self.assertTrue(status["available"])
        self.assertEqual(status["who_am_i"], "0xEA")
        self.assertEqual(status["profile"], "icm20948")
        self.assertEqual(status["model"], "ICM-20948")
        self.assertEqual(status["bus"], 1)
        self.assertEqual(status["address"], "0x69")
        self.assertIsNone(status["error"])
        self.assertGreaterEqual(status["reads"], status["successful_reads"])
        self.assertEqual(status["read_errors"], 0)
        self.assertEqual(status["error_rate"], 0.0)
        self.assertEqual(status["recovery_count"], 0)
        self.assertGreater(status["actual_sample_rate"], 0.0)

    def test_configures_the_icm20948_registers_with_an_active_output_rate(self):
        sensor = self._start([1.0])
        self.assertTrue(wait_until(lambda: sensor.status()["sample_count"] >= 5))

        written = {reg: value for _address, reg, value in self.bus.writes}
        # El ICM-20948 usa registros por bancos: PWR_MGMT_1/2 en el banco 0.
        self.assertEqual(written.get(0x06), 0x01)
        self.assertEqual(written.get(0x07), 0x00)
        # Se configura el banco 2 con divisores de ODR no nulos y se vuelve
        # al banco 0 para leer los datos.
        bank_writes = [value for _a, reg, value in self.bus.writes if reg == 0x7F]
        self.assertIn(0x20, bank_writes)
        self.assertEqual(bank_writes[-1], 0x00)
        self.assertTrue(written.get(0x00, 0) > 0, "divisor del giroscopio inactivo")
        self.assertTrue(written.get(0x04, 0) > 0, "divisor del acelerometro inactivo")
        self.assertEqual(written.get(0x0D), 0x01)
        # Rango: +-2 g (16384 LSB/g) y +-250 dps (131 LSB/dps).
        self.assertEqual(written.get(0x07), 0x00)

        status = sensor.status()
        self.assertGreater(status["accel_odr_hz"], 0.0)
        self.assertGreater(status["gyro_odr_hz"], 0.0)
        self.assertIsNotNone(status["accel_smplrt_div"])
        self.assertIsNotNone(status["gyro_smplrt_div"])

    def test_publishes_the_raw_values_without_filtering(self):
        sensor = self._start([1.0])
        self.assertTrue(wait_until(lambda: sensor.status()["sample_count"] >= 5))

        sample = sensor.status()["sample"]
        self.assertIsNotNone(sample)
        self.assertEqual(sample["profile"], "icm20948")
        self.assertEqual(sample["accel_raw"], {"x": 0, "y": 0, "z": 16384})
        self.assertEqual(sample["gyro_raw"], {"x": 0, "y": 0, "z": 0})
        self.assertAlmostEqual(sample["accel_g"]["z"], 1.0, places=6)
        self.assertAlmostEqual(sample["accel_mps2"]["z"], 9.80665, places=4)
        self.assertAlmostEqual(sample["gyro_dps"]["z"], 0.0, places=6)
        self.assertAlmostEqual(sample["temp_c"], 5056 / 333.87 + 21.0, places=4)
        self.assertEqual(sample["scale"]["accel_lsb_per_g"], 16384.0)
        self.assertEqual(sample["scale"]["gyro_lsb_per_dps"], 131.0)

    def test_supports_the_mpu_linear_register_map(self):
        sensor = self._start([1.0], who_am_i=0x12)
        self.assertTrue(wait_until(lambda: sensor.status()["sample_count"] >= 5))

        status = sensor.status()
        self.assertEqual(status["who_am_i"], "0x12")
        self.assertEqual(status["profile"], "mpu")
        self.assertEqual(status["model"], "MPU-6050/ICM-20689")

        written = {reg: value for _address, reg, value in self.bus.writes}
        self.assertIn(0x6B, written)
        self.assertIn(0x19, written)
        self.assertIn(0x1A, written)
        self.assertNotIn(0x7F, written)
        self.assertEqual(written[0x6B], 0x01)
        self.assertTrue(written[0x19] & 0xE0)
        self.assertTrue(written[0x1A] & 0xE0)

        sample = status["sample"]
        self.assertEqual(sample["profile"], "mpu")
        self.assertEqual(sample["accel_raw"]["z"], 16384)
        self.assertAlmostEqual(
            sample["temp_c"], 5056 / 340.0 + 36.53, places=4
        )

    def test_computes_the_vibration_statistics_of_the_z_axis(self):
        sensor = self._start([0.0, 1.5])
        self.assertTrue(wait_until(
            lambda: sensor.status()["sample_count"] >= 20
            and sensor.status()["sample_count"] % 2 == 0
        ))

        stats = sensor.status()["window"]
        self.assertEqual(stats["window_samples"], sensor.status()["sample_count"])
        self.assertAlmostEqual(stats["accel_z_mean"], 0.75, places=6)
        self.assertAlmostEqual(stats["accel_z_rms"], (1.125 ** 0.5), places=5)
        self.assertAlmostEqual(stats["accel_z_peak"], 1.5, places=6)
        self.assertAlmostEqual(stats["accel_z_peak_to_peak"], 1.5, places=6)
        self.assertEqual(stats["accel_z_unit"], "g")
        self.assertTrue(stats["raw_available"])

    def test_measures_the_sample_rate(self):
        sensor = self._start([1.0], read_rate_hz=100.0)
        self.assertTrue(wait_until(lambda: sensor.status()["sample_count"] >= 30))

        rate = sensor.status()["sample_rate_hz"]
        self.assertGreater(rate, 50.0)
        self.assertLess(rate, 150.0)


# ---------------------------------------------------------------------------
# NEO-M8P: deteccion de protocolo con checksum y exclusion de puertos
# ---------------------------------------------------------------------------

class NeoM8PProtocolSniffTest(unittest.TestCase):

    def test_accepts_a_nmea_sentence_with_a_valid_checksum(self):
        from services.rpi_sensor_gateway.sensors.neo_m8p import sniff_protocol

        body = "GNGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,"
        self.assertEqual(sniff_protocol(nmea_sentence(body)), "nmea")

    def test_rejects_a_nmea_sentence_with_a_broken_checksum(self):
        from services.rpi_sensor_gateway.sensors.neo_m8p import sniff_protocol

        sentence = bytearray(nmea_sentence(
            "GNGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,"))
        sentence[-3] = ord("0") if sentence[-3] != ord("0") else ord("1")
        self.assertIsNone(sniff_protocol(bytes(sentence)))

    def test_accepts_a_ubx_frame_with_a_valid_checksum(self):
        from services.rpi_sensor_gateway.sensors.neo_m8p import sniff_protocol

        self.assertEqual(sniff_protocol(ubx_frame(0x01, 0x07, b"\x00" * 92)), "ubx")

    def test_rejects_the_ubx_sync_bytes_without_a_valid_frame(self):
        from services.rpi_sensor_gateway.sensors.neo_m8p import sniff_protocol

        self.assertIsNone(sniff_protocol(b"\xb5\x62not a real frame"))

    def test_rejects_random_bytes(self):
        from services.rpi_sensor_gateway.sensors.neo_m8p import sniff_protocol

        self.assertIsNone(sniff_protocol(b"random bytes 0123456789"))

    def test_rejects_an_empty_buffer(self):
        from services.rpi_sensor_gateway.sensors.neo_m8p import sniff_protocol

        self.assertIsNone(sniff_protocol(b""))


class ZedF9RConfigPayloadTest(unittest.TestCase):

    def test_cfg_prt_enables_ubx_and_preserves_the_baud(self):
        from services.rpi_sensor_gateway.sensors.zed_f9r import cfg_prt_payload

        payload = cfg_prt_payload(38400)
        self.assertEqual(len(payload), 20)
        self.assertEqual(payload[0], 0x01)  # UART1
        self.assertEqual(payload[4:8], (0x000008C0).to_bytes(4, "little"))
        self.assertEqual(payload[8:12], (38400).to_bytes(4, "little"))
        self.assertEqual(payload[12:14], (0x0003).to_bytes(2, "little"))
        self.assertEqual(payload[14:16], (0x0003).to_bytes(2, "little"))

    def test_cfg_msg_enables_the_message_on_uart1(self):
        from services.rpi_sensor_gateway.sensors.zed_f9r import cfg_msg_payload

        payload = cfg_msg_payload(0x01, 0x07)
        self.assertEqual(payload, bytes([0x01, 0x07, 0x00, 0x01, 0, 0, 0, 0]))


class DeviceResolutionTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.target = os.path.join(self.tmp.name, "ttyZ")
        self.alias = os.path.join(self.tmp.name, "serialZ")
        self.other = os.path.join(self.tmp.name, "ttyY")
        open(self.target, "wb").close()
        open(self.other, "wb").close()
        os.symlink(self.target, self.alias)

    def tearDown(self):
        self.tmp.cleanup()

    def test_two_aliases_of_the_same_uart_are_the_same_device(self):
        from services.rpi_sensor_gateway.sensors.neo_m8p import same_device

        self.assertTrue(same_device(self.target, self.alias))

    def test_different_uarts_are_different_devices(self):
        from services.rpi_sensor_gateway.sensors.neo_m8p import same_device

        self.assertFalse(same_device(self.target, self.other))


class NeoM8PNmeaReadingTest(unittest.TestCase):
    """El lector NMEA debe funcionar con el ``pynmea2`` de la Raspberry.

    En la Raspberry esta instalado ``pynmea2`` 1.18.0, que **no** expone
    ninguna clase ``NMEAReader``: solo ``parse`` y ``ParseError``. Es el
    mismo enfoque que usa el ``train_navigation`` ya validado.
    """

    def setUp(self):
        self._real_serial = sys.modules.get("serial")
        self._real_pynmea2 = sys.modules.get("pynmea2")
        self.sentences = [nmea_sentence(
            "GNGGA,135957.00,-1204.7672,S,07747.9332,W,1,12,0.99,90.4,M,45.0,M,,")]
        sys.modules["serial"] = FakeSerialWithNmea(self.sentences)
        sys.modules["pynmea2"] = FakePynmea2Module

    def tearDown(self):
        for name, value in (("serial", self._real_serial),
                            ("pynmea2", self._real_pynmea2)):
            if value is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value

    def test_reads_a_gga_sentence_without_a_pynmea2_reader_class(self):
        sensor = NeoM8PSensor(port="/dev/ttyFake0", baud=9600)
        sensor.start()
        self.addCleanup(sensor.stop)

        self.assertTrue(wait_until(lambda: sensor.fix() is not None))
        fix = sensor.fix()
        self.assertTrue(fix["valid"])
        self.assertTrue(fix["available"])
        self.assertAlmostEqual(fix["lat"], 41.7988867, places=6)
        self.assertAlmostEqual(fix["lon"], -12.0794598, places=6)
        self.assertEqual(fix["num_sv"], 12)
        self.assertEqual(fix["fix_type"], 3)
        self.assertIsNone(sensor.status()["error"])


class NeoM8PUartExclusionTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.target = os.path.join(self.tmp.name, "ttyZ")
        self.alias = os.path.join(self.tmp.name, "serialZ")
        open(self.target, "wb").close()
        os.symlink(self.target, self.alias)
        self.opened = []
        self._real_serial = sys.modules.get("serial")
        sys.modules["serial"] = FakeSerialModule(self.opened)

    def tearDown(self):
        if self._real_serial is None:
            sys.modules.pop("serial", None)
        else:
            sys.modules["serial"] = self._real_serial
        self.tmp.cleanup()

    def test_never_opens_the_uart_already_used_by_the_zed(self):
        sensor = NeoM8PSensor(
            candidate_ports=(self.alias,),
            exclude_ports=(self.target,),
        )
        sensor.start()
        self.addCleanup(sensor.stop)

        self.assertTrue(wait_until(
            lambda: any("EXCLUIDO" in attempt for attempt in sensor.status()["attempts"])))
        self.assertEqual(self.opened, [], "el UART del ZED-F9R no se debe abrir")


# ---------------------------------------------------------------------------
# Defaults del gateway y unidad de systemd
# ---------------------------------------------------------------------------

class MonVerIdentificationTest(unittest.TestCase):

    def test_zed_f9r_is_identified_by_mon_ver_not_by_port_name(self):
        from services.rpi_sensor_gateway.sensors.zed_f9r import _parse_mon_ver

        message = type("MonVer", (), {
            "swVersion": b"EXT CORE 1.00 (500086)\x00",
            "hwVersion": b"00190000\x00",
            "extension_01": b"ROM BASE 0x118B2060\x00",
            "extension_02": b"FWVER=HPS 1.00\x00",
            "extension_03": b"PROTVER=33.00\x00",
            "extension_04": b"MOD=ZED-F9R\x00",
        })()
        parsed = _parse_mon_ver(message)
        self.assertEqual(parsed["model"], "ZED-F9R")
        self.assertEqual(parsed["firmware"], "HPS 1.00")
        self.assertEqual(parsed["protocol_version"], "33.00")

    def test_neo_parser_reads_the_same_identity(self):
        from services.rpi_sensor_gateway.sensors.neo_m8p import _parse_mon_ver

        message = type("MonVer", (), {
            "swVersion": b"ROM CORE 3.01 (107888)\x00",
            "hwVersion": b"00080000\x00",
            "extension_01": b"MOD=NEO-M8P-2\x00",
            "extension_02": b"PROTVER=18.00\x00",
        })()
        parsed = _parse_mon_ver(message)
        self.assertEqual(parsed["model"], "NEO-M8P-2")
        self.assertEqual(parsed["protocol_version"], "18.00")


class GatewayConfigDefaultsTest(unittest.TestCase):

    def setUp(self):
        self._saved = {name: os.environ.pop(name, None)
                       for name in (
                           "ZED_F9R_PORT",
                           "NEO_M8P_PORT",
                           "RPI_TELEMETRY_RETENTION_SECONDS",
                           "RETENTION_SECONDS",
                           "RPI_TELEMETRY_MAX_DB_MB",
                           "RPI_MIN_FREE_DISK_PERCENT",
                           "RPI_CRITICAL_FREE_DISK_PERCENT",
                           "RPI_RETENTION_CHECK_INTERVAL_SECONDS",
                           "RPI_RETENTION_BATCH_SIZE",
                       )}

    def tearDown(self):
        for name, value in self._saved.items():
            if value is not None:
                os.environ[name] = value

    def test_zed_defaults_to_the_pl011_uart(self):
        # En esta Pi uart1 esta en GPIO 32/33 y el PL011 queda en 14/15 como
        # /dev/ttyAMA0. La identidad se confirma con UBX-MON-VER.
        self.assertEqual(load_config().zed.port, "/dev/ttyAMA0")
        self.assertEqual(load_config().zed.baud, 38400)

    def test_retention_env_var_has_priority_over_the_legacy_name(self):
        os.environ["RETENTION_SECONDS"] = "3600"
        os.environ["RPI_TELEMETRY_RETENTION_SECONDS"] = "43200"
        self.assertEqual(load_config().retention_seconds, 43200.0)

    def test_legacy_retention_name_still_works(self):
        os.environ["RETENTION_SECONDS"] = "1800"
        self.assertEqual(load_config().retention_seconds, 1800.0)

    def test_disk_safety_defaults(self):
        config = load_config()
        self.assertEqual(config.max_db_mb, 2048.0)
        self.assertEqual(config.min_free_disk_percent, 20.0)
        self.assertEqual(config.critical_free_disk_percent, 10.0)
        self.assertEqual(config.retention_check_interval_seconds, 60.0)
        self.assertEqual(config.retention_batch_size, 2000)

    def test_disk_safety_env_overrides(self):
        os.environ["RPI_TELEMETRY_MAX_DB_MB"] = "512"
        os.environ["RPI_MIN_FREE_DISK_PERCENT"] = "25"
        os.environ["RPI_CRITICAL_FREE_DISK_PERCENT"] = "12"
        os.environ["RPI_RETENTION_CHECK_INTERVAL_SECONDS"] = "30"
        os.environ["RPI_RETENTION_BATCH_SIZE"] = "500"

        config = load_config()
        self.assertEqual(config.max_db_mb, 512.0)
        self.assertEqual(config.min_free_disk_percent, 25.0)
        self.assertEqual(config.critical_free_disk_percent, 12.0)
        self.assertEqual(config.retention_check_interval_seconds, 30.0)
        self.assertEqual(config.retention_batch_size, 500)

    def test_critical_free_percent_never_exceeds_minimum(self):
        os.environ["RPI_MIN_FREE_DISK_PERCENT"] = "8"
        os.environ["RPI_CRITICAL_FREE_DISK_PERCENT"] = "15"
        config = load_config()
        self.assertEqual(config.min_free_disk_percent, 8.0)
        self.assertEqual(config.critical_free_disk_percent, 8.0)

    def test_invalid_percentages_fall_back_to_defaults(self):
        os.environ["RPI_MIN_FREE_DISK_PERCENT"] = "150"
        os.environ["RPI_CRITICAL_FREE_DISK_PERCENT"] = "-5"
        config = load_config()
        self.assertEqual(config.min_free_disk_percent, 20.0)
        self.assertEqual(config.critical_free_disk_percent, 10.0)

    def test_neo_candidates_include_both_uarts_and_their_aliases(self):
        from services.rpi_sensor_gateway.config import NEO_M8P_CANDIDATE_PORTS

        for port in ("/dev/ttyAMA0", "/dev/ttyS0", "/dev/serial0", "/dev/serial1"):
            self.assertIn(port, NEO_M8P_CANDIDATE_PORTS)

    def test_icm_candidates_cover_bus_1_and_address_0x69(self):
        from services.rpi_sensor_gateway.config import (
            ICM20948_CANDIDATE_ADDRESSES,
            ICM20948_CANDIDATE_BUSES,
        )

        self.assertIn(1, ICM20948_CANDIDATE_BUSES)
        self.assertIn(0x69, ICM20948_CANDIDATE_ADDRESSES)

    def test_the_gateway_uses_the_shared_candidate_lists(self):
        from services.rpi_sensor_gateway import app as app_module
        from services.rpi_sensor_gateway.config import (
            ICM20948_CANDIDATE_BUSES,
            NEO_M8P_CANDIDATE_PORTS,
        )

        self.assertIs(app_module.NEO_M8P_CANDIDATE_PORTS, NEO_M8P_CANDIDATE_PORTS)
        self.assertIs(app_module.ICM20948_CANDIDATE_BUSES, ICM20948_CANDIDATE_BUSES)


class SystemdUnitTest(unittest.TestCase):

    def _unit_path(self):
        return os.path.join(
            REPO_ROOT, "services", "rpi_sensor_gateway", "rpi-sensor-gateway.service")

    def test_the_unit_file_ships_with_the_service(self):
        self.assertTrue(os.path.exists(self._unit_path()))

    def test_the_unit_runs_the_gateway_as_pi_with_automatic_restart(self):
        with open(self._unit_path()) as handle:
            content = handle.read()
        self.assertIn("User=pi", content)
        self.assertIn("WorkingDirectory=/home/pi/rpi_sensor_gateway", content)
        self.assertIn("Restart=always", content)
        self.assertIn("services.rpi_sensor_gateway.app:app", content)
        self.assertIn("--host 0.0.0.0", content)
        self.assertIn("--port 9000", content)
        self.assertIn("WantedBy=multi-user.target", content)

    def test_the_unit_carries_the_retention_and_disk_safety_env(self):
        with open(self._unit_path()) as handle:
            content = handle.read()
        for line in (
            "Environment=RPI_TELEMETRY_RETENTION_SECONDS=43200",
            "Environment=RPI_TELEMETRY_MAX_DB_MB=2048",
            "Environment=RPI_MIN_FREE_DISK_PERCENT=20",
            "Environment=RPI_CRITICAL_FREE_DISK_PERCENT=10",
            "Environment=RPI_RETENTION_CHECK_INTERVAL_SECONDS=60",
            "Environment=RPI_RETENTION_BATCH_SIZE=2000",
        ):
            self.assertIn(line, content)


if __name__ == "__main__":
    unittest.main(verbosity=2)
