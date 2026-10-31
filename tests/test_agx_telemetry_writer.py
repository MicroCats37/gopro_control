"""Tests del writer, dedupe y API de historial de telemetría de la AGX.

Runner (stdlib):

    python -m unittest discover -s tests -p "test_*.py" -v
"""

import asyncio
import os
import tempfile
import unittest

from services.agx_core.telemetry_store import (
    DedupeCache,
    InfluxStore,
    WriterStats,
    _parse_flux_csv,
    build_points,
    normalize_sample,
)
from services.nx_gateway.sensor_bridge import enrich_sample

try:
    import fastapi  # noqa: F401

    FASTAPI_AVAILABLE = True
except ImportError:  # pragma: no cover - depende del entorno
    FASTAPI_AVAILABLE = False


SOURCE_NS = 1_793_482_000_123_456_789
NX_NS = SOURCE_NS + 2_000_000
AGX_NS = SOURCE_NS + 5_500_000


def make_sample(**overrides):
    sample = {
        "sample_id": "rpi-%d-7" % SOURCE_NS,
        "delivery_mode": "live",
        "timestamp": {
            "utc_ns": SOURCE_NS,
            "utc_iso": "2026-10-31T21:26:40.123456+00:00",
            "monotonic_ns": 123456789,
            "source_timestamp": 565873000,
            "timestamp_source": "system",
        },
        "position": {
            "lat": -12.0794,
            "lon": -77.0724,
            "alt_m": 90.4,
            "speed_mps": 0.01,
            "heading_deg": 0.0,
            "source": "zed_f9r",
            "method": "direct",
            "quality": {
                "valid": True,
                "fix_type": 3,
                "num_sv": 19,
                "h_acc_m": 1.4,
                "v_acc_m": None,
                "hdop": 0.8,
            },
        },
        "icm20948": {
            "available": True,
            "temp_c": 31.5,
            "accel_mps2": {"x": 0.1, "y": -0.2, "z": 9.8},
            "accel_g": {"x": 0.01, "y": -0.02, "z": 1.0},
            "gyro_dps": {"x": 0.0, "y": 0.0, "z": 0.01},
            "window": {
                "accel_z_mean": 1.0,
                "accel_z_rms": 1.01,
                "accel_z_peak": 1.04,
                "accel_z_peak_to_peak": 0.08,
                "window_s": 2.0,
                "window_samples": 200,
            },
        },
    }
    sample.update(overrides)
    return sample


class TimestampModelTests(unittest.TestCase):
    def test_source_timestamp_is_never_replaced_by_receipt(self):
        normalized = normalize_sample(
            enrich_sample(make_sample(), received_utc_ns=NX_NS)
        )
        self.assertEqual(normalized["source_utc_ns"], SOURCE_NS)
        self.assertEqual(normalized["utc_ns"], SOURCE_NS)
        self.assertEqual(normalized["nx_received_utc_ns"], NX_NS)
        self.assertEqual(normalized["monotonic_ns"], 123456789)
        self.assertEqual(normalized["timestamp_source"], "system")
        self.assertNotEqual(normalized["utc_ns"], NX_NS)

    def test_missing_source_timestamp_is_rejected(self):
        with self.assertRaises(ValueError):
            normalize_sample({"timestamp": {}})


class PointBuilderTests(unittest.TestCase):
    def test_all_measurements_use_source_timestamp(self):
        sample = enrich_sample(make_sample(), received_utc_ns=NX_NS)
        points = build_points(
            sample,
            agx_received_utc_ns=AGX_NS,
        )
        names = {point.measurement for point in points}
        self.assertEqual(
            names,
            {"gnss", "imu", "vibration", "system_latency"},
        )
        for point in points:
            self.assertEqual(point.timestamp_ns, SOURCE_NS)
            self.assertEqual(point.sample_id, sample["sample_id"])

    def test_latency_fields_are_derived_from_receipts(self):
        sample = enrich_sample(make_sample(), received_utc_ns=NX_NS)
        points = build_points(sample, agx_received_utc_ns=AGX_NS)
        latency = next(p for p in points if p.measurement == "system_latency")
        self.assertEqual(latency.fields["source_to_nx_ns"], NX_NS - SOURCE_NS)
        self.assertEqual(latency.fields["nx_to_agx_ns"], AGX_NS - NX_NS)
        self.assertEqual(
            latency.fields["source_to_agx_ns"],
            AGX_NS - SOURCE_NS,
        )
        self.assertEqual(latency.fields["agx_received_utc_ns"], AGX_NS)
        self.assertEqual(latency.fields["sample_id"], "rpi-%d-7" % SOURCE_NS)
        self.assertEqual(latency.fields["delivery_mode"], "live")

    def test_line_protocol_uses_ns_timestamp(self):
        points = build_points(
            enrich_sample(make_sample(), received_utc_ns=NX_NS),
            agx_received_utc_ns=AGX_NS,
        )
        lines = [point.to_line() for point in points]
        self.assertTrue(lines)
        for line in lines:
            self.assertTrue(line.endswith(" %d" % SOURCE_NS))
            self.assertNotIn("None", line)
        imu_line = next(line for line in lines if line.startswith("imu,"))
        self.assertIn("accel_x=", imu_line)
        self.assertIn("sensor=icm20948", imu_line)


class DedupeTests(unittest.TestCase):
    def test_replay_and_live_do_not_duplicate_logical_points(self):
        store = InfluxStore()
        sample = enrich_sample(make_sample(), received_utc_ns=NX_NS)
        first = store.prepare(sample, agx_received_utc_ns=AGX_NS)
        self.assertEqual(len(first), 4)
        store.commit(first)

        replay = dict(sample)
        replay["delivery_mode"] = "replay"
        second = store.prepare(replay, agx_received_utc_ns=AGX_NS + 1)
        self.assertEqual(second, [])
        self.assertEqual(store.stats.points_duplicate, 4)

    def test_cache_is_bounded(self):
        cache = DedupeCache(max_entries=2)
        self.assertTrue(cache.add(("a",)))
        self.assertTrue(cache.add(("b",)))
        self.assertFalse(cache.add(("a",)))
        self.assertTrue(cache.add(("c",)))
        self.assertEqual(len(cache), 2)


class FluxParsingTests(unittest.TestCase):
    def test_nanosecond_precision_is_preserved(self):
        csv_text = (
            ",result,table,_start,_stop,_time,_value,_field,_measurement,"
            "source,timestamp_source\n"
            ",_result,0,1970-01-01T00:00:00Z,2026-10-31T22:00:00Z,"
            "2026-10-31T21:26:40.123456789Z,1,valid,gnss,zed_f9r,system\n"
            ",_result,0,1970-01-01T00:00:00Z,2026-10-31T22:00:00Z,"
            "2026-10-31T21:26:40.123456789Z,-12.0794,lat,gnss,zed_f9r,system\n"
        )
        items = _parse_flux_csv(csv_text)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["source_utc_ns"], SOURCE_NS)
        self.assertEqual(items[0]["fields"]["valid"], 1)
        self.assertEqual(items[0]["fields"]["lat"], -12.0794)
        self.assertEqual(items[0]["tags"]["source"], "zed_f9r")


class NxEnvelopeTests(unittest.TestCase):
    def test_envelope_preserves_source_and_delivery_mode(self):
        enriched = enrich_sample(make_sample(), received_utc_ns=NX_NS)
        self.assertEqual(enriched["source_utc_ns"], SOURCE_NS)
        self.assertEqual(enriched["utc_ns"], SOURCE_NS)
        self.assertEqual(enriched["nx_received_utc_ns"], NX_NS)
        self.assertEqual(enriched["timestamp_source"], "system")
        self.assertEqual(enriched["monotonic_ns"], 123456789)
        self.assertEqual(enriched["delivery_mode"], "live")
        self.assertEqual(enriched["sample_id"], "rpi-%d-7" % SOURCE_NS)

    def test_bridge_errors_are_not_annotated(self):
        payload = {"bridge_error": True, "message": "down"}
        self.assertEqual(enrich_sample(payload, NX_NS), payload)


class FakeStore:
    enabled = True

    def __init__(self):
        self.stats = WriterStats()
        self.calls = []

    async def history(self, measurement, *, from_ns=None, to_ns=None, limit=500):
        self.calls.append((measurement, from_ns, to_ns, limit))
        return [
            {
                "source_utc_ns": SOURCE_NS,
                "measurement": measurement,
                "tags": {"source": "zed_f9r"},
                "fields": {"lat": -12.0794},
            }
        ]

    async def health(self):
        return {"enabled": True, "health": {"status": "pass"}}

    async def bucket_info(self):
        return {"name": "train_telemetry"}

    async def counts(self):
        return {"gnss": 1, "imu": 1, "vibration": 1, "system_latency": 1}


@unittest.skipUnless(FASTAPI_AVAILABLE, "fastapi no instalado")
class HistoryApiTests(unittest.TestCase):
    def setUp(self):
        from services.agx_core.app import app

        self.app = app
        self.fake = FakeStore()
        self.previous = app.state.telemetry_store
        app.state.telemetry_store = self.fake
        self.media_root = tempfile.mkdtemp(prefix="agx-media-")
        self.previous_media = os.environ.get("AGX_MEDIA_ROOT")
        os.environ["AGX_MEDIA_ROOT"] = self.media_root

    def tearDown(self):
        self.app.state.telemetry_store = self.previous
        if self.previous_media is None:
            os.environ.pop("AGX_MEDIA_ROOT", None)
        else:
            os.environ["AGX_MEDIA_ROOT"] = self.previous_media
        os.rmdir(self.media_root)

    def _request(self, url, **kwargs):
        import httpx

        async def scenario():
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://agx"
            ) as client:
                return await client.get(url, **kwargs)

        return asyncio.run(scenario())

    def test_history_is_chronological_and_filters(self):
        response = self._request(
            "/api/v1/history/gnss?from_ns=1&to_ns=2&limit=10"
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["measurement"], "gnss")
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["items"][0]["source_utc_ns"], SOURCE_NS)
        self.assertEqual(self.fake.calls, [("gnss", 1, 2, 10)])

    def test_unknown_measurement_is_404(self):
        response = self._request("/api/v1/history/nope")
        self.assertEqual(response.status_code, 404)

    def test_invalid_range_is_400(self):
        response = self._request("/api/v1/history/gnss?from_ns=5&to_ns=1")
        self.assertEqual(response.status_code, 400)

    def test_storage_status_reports_writer_and_influx(self):
        response = self._request("/api/v1/storage/status")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["bucket"]["name"], "train_telemetry")
        self.assertIn("samples_received", payload["writer"])
        self.assertTrue(payload["media"]["exists"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
