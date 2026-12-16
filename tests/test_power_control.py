"""Power-control API tests. They never invoke a real wrapper or shutdown."""

import asyncio
import unittest
from unittest import mock

import httpx

import services.agx_core.app as agx_app
import services.nx_gateway.app as nx_app
from services.power_control import PowerScheduler


class PowerControlTestCase(unittest.TestCase):
    def setUp(self):
        agx_app.power_scheduler = PowerScheduler()
        nx_app.power_scheduler = PowerScheduler()

    @staticmethod
    def request(app, method, url, **kwargs):
        async def scenario():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.request(method, url, **kwargs)

        return asyncio.run(scenario())


class NXPowerControlTests(PowerControlTestCase):
    def test_requires_explicit_confirmation_before_running_wrapper(self):
        with mock.patch.object(
            nx_app.sensor_bridge,
            "health",
            new=mock.AsyncMock(return_value={"ok": True}),
        ), mock.patch("services.power_control.run_power_wrapper", new=mock.AsyncMock()) as wrapper:
            response = self.request(
                nx_app.app,
                "POST",
                "/api/v1/system/power/raspberry",
                json={"confirm": "NO", "reason": "test"},
            )

        self.assertEqual(response.status_code, 400)
        wrapper.assert_not_awaited()

    def test_does_not_schedule_an_unreachable_raspberry_without_force(self):
        with mock.patch.object(
            nx_app.sensor_bridge,
            "health",
            new=mock.AsyncMock(return_value={"ok": False, "message": "offline"}),
        ), mock.patch("services.power_control.run_power_wrapper", new=mock.AsyncMock()) as wrapper:
            response = self.request(
                nx_app.app,
                "POST",
                "/api/v1/system/power/raspberry",
                json={"confirm": "SHUTDOWN", "reason": "test"},
            )

        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json()["state"], "unreachable")
        wrapper.assert_not_awaited()

    def test_schedules_once_and_returns_existing_schedule(self):
        payload = {"confirm": "SHUTDOWN", "reason": "test"}

        with mock.patch.object(
            nx_app.sensor_bridge,
            "health",
            new=mock.AsyncMock(return_value={"ok": True}),
        ), mock.patch("services.power_control.run_power_wrapper", new=mock.AsyncMock()) as wrapper:
            first = self.request(
                nx_app.app,
                "POST",
                "/api/v1/system/power/raspberry",
                json=payload,
            )
            second = self.request(
                nx_app.app,
                "POST",
                "/api/v1/system/power/raspberry",
                json=payload,
            )

        self.assertEqual(first.status_code, 202, first.text)
        self.assertEqual(first.json()["state"], "scheduled")
        self.assertEqual(second.status_code, 202, second.text)
        self.assertEqual(second.json()["state"], "already_scheduled")
        wrapper.assert_awaited_once_with("/usr/local/sbin/nx-rpi-poweroff")


class AGXPowerControlTests(PowerControlTestCase):
    def test_schedules_agx_with_confirmation(self):
        with mock.patch("services.power_control.run_power_wrapper", new=mock.AsyncMock()) as wrapper:
            response = self.request(
                agx_app.app,
                "POST",
                "/api/v1/system/power/agx",
                json={"confirm": "SHUTDOWN", "reason": "test"},
            )

        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json()["state"], "scheduled")
        wrapper.assert_awaited_once_with("/usr/local/sbin/agx-poweroff")

    def test_forwards_raspberry_request_to_nx(self):
        with mock.patch.object(
            agx_app.nx,
            "request",
            new=mock.AsyncMock(return_value={"state": "scheduled"}),
        ) as request:
            response = self.request(
                agx_app.app,
                "POST",
                "/api/v1/system/power/raspberry",
                json={"confirm": "SHUTDOWN", "reason": "test"},
            )

        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json()["upstream"]["state"], "scheduled")
        self.assertEqual(request.await_args.kwargs["json_body"]["confirm"], "SHUTDOWN")
