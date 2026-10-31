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
import struct
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

REPO_ROOT = os.path.dirname(os.path.abspath(__file__))

from services.rpi_sensor_gateway.app import SensorGateway
from services.rpi_sensor_gateway.config import (
    Icm20948Config,
    NeoM8PConfig,
    ZedF9RConfig,
    load_config,
)
from services.rpi_sensor_gateway.sensors.icm20948 import Icm20948Sensor, _s16
from services.rpi_sensor_gateway.sensors.neo_m8p import NeoM8PSensor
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
    """Bus I2C simulado con un ICM-20948 en 0x69.

    ``z_g_series`` es la serie de aceleración del eje Z que el sensor devuelve
    en cada lectura (en g); el resto de ejes vale cero.
    """

    def __init__(self, z_g_series):
        self.z_g_series = list(z_g_series)
        self.writes = []
        self.index = 0
        self.closed = False

    def _last_write(self, register, default=0x00):
        for _address, reg, value in reversed(self.writes):
            if reg == register:
                return value
        return default

    def read_byte_data(self, address, register):
        if register == 0x00:
            return 0xEA
        if register in (0x19, 0x1A, 0x6B, 0x6C):
            return self._last_write(register)
        return 0x00

    def write_byte_data(self, address, register, value):
        self.writes.append((address, register, value))

    def read_i2c_block_data(self, address, register, length):
        z_g = self.z_g_series[self.index % len(self.z_g_series)]
        self.index += 1
        accel_z = int(round(z_g * ACCEL_LSB_PER_G))
        # Los registros de datos del ICM-20948 son big-endian.
        payload = b"".join(struct.pack(">h", value) for value in (
            0, 0, accel_z, 0, 0, 0, 0,
        ))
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

    def _start(self, z_g_series, read_rate_hz=200.0, window_s=60.0):
        self.bus = FakeIcmBus(z_g_series)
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
        self.assertEqual(status["bus"], 1)
        self.assertEqual(status["address"], "0x69")
        self.assertIsNone(status["error"])

    def test_configures_the_icm20948_registers_with_an_active_output_rate(self):
        sensor = self._start([1.0])
        self.assertTrue(wait_until(lambda: sensor.status()["sample_count"] >= 5))

        written = {reg: value for _address, reg, value in self.bus.writes}
        # El mapa de registros del ICM-20948 usa 0x19/0x1A (no 0x1C/0x1B).
        self.assertIn(0x19, written)
        self.assertIn(0x1A, written)
        # La tasa de salida (ODR) vive en los bits [7:5]: si vale 0 el sensor
        # no produce ninguna muestra.
        self.assertTrue(written[0x19] & 0xE0, "ODR del acelerometro inactivo")
        self.assertTrue(written[0x1A] & 0xE0, "ODR del giroscopio inactivo")
        # Rango: +-2 g (16384 LSB/g) y +-250 dps (131 LSB/dps).
        self.assertEqual(written[0x19] & 0x07, 0)
        self.assertEqual(written[0x1A] & 0x07, 0)
        # Despertar el sensor.
        self.assertEqual(written.get(0x6B) & 0x01, 1)

    def test_publishes_the_raw_values_without_filtering(self):
        sensor = self._start([1.0])
        self.assertTrue(wait_until(lambda: sensor.status()["sample_count"] >= 5))

        sample = sensor.status()["sample"]
        self.assertIsNotNone(sample)
        self.assertEqual(sample["accel_raw"], {"x": 0, "y": 0, "z": 16384})
        self.assertEqual(sample["gyro_raw"], {"x": 0, "y": 0, "z": 0})
        self.assertAlmostEqual(sample["accel_g"]["z"], 1.0, places=6)
        self.assertAlmostEqual(sample["accel_mps2"]["z"], 9.80665, places=4)
        self.assertAlmostEqual(sample["gyro_dps"]["z"], 0.0, places=6)
        self.assertEqual(sample["scale"]["accel_lsb_per_g"], 16384.0)
        self.assertEqual(sample["scale"]["gyro_lsb_per_dps"], 131.0)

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

class GatewayConfigDefaultsTest(unittest.TestCase):

    def setUp(self):
        self._saved = {name: os.environ.pop(name, None)
                       for name in ("ZED_F9R_PORT", "NEO_M8P_PORT")}

    def tearDown(self):
        for name, value in self._saved.items():
            if value is not None:
                os.environ[name] = value

    def test_zed_defaults_to_the_mini_uart(self):
        # El ZED-F9R esta cableado al mini UART (ttyS0). /dev/serial0 depende
        # de los alias del device tree (dtoverlay=uart1 los invierte), asi que
        # el default tiene que ser el nodo estable del dispositivo.
        self.assertEqual(load_config().zed.port, "/dev/ttyS0")
        self.assertEqual(load_config().zed.baud, 38400)

    def test_neo_candidates_include_the_secondary_uart(self):
        from services.rpi_sensor_gateway.config import NEO_M8P_CANDIDATE_PORTS

        self.assertIn("/dev/ttyAMA0", NEO_M8P_CANDIDATE_PORTS)
        self.assertIn("/dev/serial0", NEO_M8P_CANDIDATE_PORTS)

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
