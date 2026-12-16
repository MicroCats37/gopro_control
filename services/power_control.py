"""Shared safeguards for privileged host power-control routes.

The routes only invoke root-owned wrappers. They never run ``systemctl`` or
SSH directly, keeping privilege and credential setup outside application code.
"""

import asyncio
from dataclasses import dataclass


async def run_power_wrapper(wrapper: str) -> None:
    try:
        process = await asyncio.create_subprocess_exec(
            "sudo",
            "-n",
            wrapper,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("sudo no está disponible para programar el apagado") from exc

    _, stderr = await process.communicate()
    if process.returncode != 0:
        detail = stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(detail or f"el wrapper de apagado falló ({process.returncode})")


@dataclass(frozen=True)
class ScheduledPoweroff:
    target: str
    state: str


class PowerScheduler:
    """Prevents duplicate scheduling inside one running API process."""

    def __init__(self) -> None:
        self._scheduled: set[str] = set()
        self._lock = asyncio.Lock()

    async def schedule(self, target: str, wrapper: str) -> ScheduledPoweroff:
        async with self._lock:
            if target in self._scheduled:
                return ScheduledPoweroff(target=target, state="already_scheduled")

            await run_power_wrapper(wrapper)
            self._scheduled.add(target)
            return ScheduledPoweroff(target=target, state="scheduled")
