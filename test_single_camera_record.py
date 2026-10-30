import argparse
import asyncio
import json

from open_gopro import WiredGoPro
from open_gopro.models import constants, proto
from open_gopro.models.constants.statuses import StatusId


def dump_response(label, response):
    print(f"\n=== {label} ===")
    print("ok:", response.ok)
    print("status:", response.status)
    try:
        print("data:", response.data)
    except Exception:
        pass


async def main(serial: str, seconds: float):
    print("=== PRUEBA INDIVIDUAL DE GRABACIÓN ===")
    print("Serial:", serial)

    gopro = WiredGoPro(serial=serial)
    await gopro.open()

    try:
        print("IP:", gopro.ip_address)

        state = await gopro.http_command.get_camera_state()
        dump_response("ESTADO INICIAL", state)

        data = state.data or {}
        print("recording inicial:", bool(data.get(StatusId.ENCODING, False)))
        print("duración inicial:", data.get(StatusId.VIDEO_ENCODING_DURATION, 0))

        # Diagnóstico del modo webcam/preview. En algunas HERO10 el canal USB
        # puede quedar en un estado intermedio que permite leer estado pero
        # rechaza shutter. Normalizamos START -> STOP antes de probar grabación.
        try:
            webcam_status = await gopro.http_command.webcam_status()
            dump_response("WEBCAM STATUS INICIAL", webcam_status)

            webcam_start = await gopro.http_command.webcam_start()
            dump_response("WEBCAM START", webcam_start)
            await asyncio.sleep(1.5)

            webcam_stop = await gopro.http_command.webcam_stop()
            dump_response("WEBCAM STOP", webcam_stop)
            await asyncio.sleep(2.0)

            webcam_status = await gopro.http_command.webcam_status()
            dump_response("WEBCAM STATUS FINAL", webcam_status)
        except Exception as exc:
            print("\nWEBCAM NORMALIZATION EXCEPTION:", type(exc).__name__, str(exc))

        preset = await gopro.http_command.load_preset_group(
            group=proto.EnumPresetGroup.PRESET_GROUP_ID_VIDEO
        )
        dump_response("PRESET VIDEO", preset)
        await asyncio.sleep(1.0)

        before = await gopro.http_command.get_camera_state()
        dump_response("ESTADO ANTES DE SHUTTER", before)

        start = await gopro.http_command.set_shutter(
            shutter=constants.Toggle.ENABLE
        )
        dump_response("SHUTTER ENABLE", start)

        await asyncio.sleep(1.0)
        after_start = await gopro.http_command.get_camera_state()
        dump_response("ESTADO DESPUÉS DE SHUTTER", after_start)
        started = bool((after_start.data or {}).get(StatusId.ENCODING, False))
        print("recording confirmado:", started)

        if not started:
            print("\nRESULTADO: la cámara recibió comandos pero NO entró en grabación.")
            return

        print(f"\nGrabando durante {seconds:.1f} s...")
        await asyncio.sleep(seconds)

        stop = await gopro.http_command.set_shutter(
            shutter=constants.Toggle.DISABLE
        )
        dump_response("SHUTTER DISABLE", stop)

        await asyncio.sleep(1.0)
        final_state = await gopro.http_command.get_camera_state()
        dump_response("ESTADO FINAL", final_state)
        stopped = not bool((final_state.data or {}).get(StatusId.ENCODING, False))
        print("grabación detenida confirmada:", stopped)

    finally:
        await gopro.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Diagnóstico de grabación para una GoPro específica por serial"
    )
    parser.add_argument("--serial", required=True)
    parser.add_argument("--seconds", type=float, default=5.0)
    args = parser.parse_args()
    asyncio.run(main(args.serial, args.seconds))
