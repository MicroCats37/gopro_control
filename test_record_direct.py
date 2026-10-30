import asyncio

from open_gopro import WiredGoPro
from open_gopro.models import constants
from open_gopro.models import proto


async def main():

    print("=== CONECTANDO GOPRO ===")

    gopro = WiredGoPro()

    await gopro.open()

    try:

        print("")
        print("=== GOPRO CONECTADA ===")
        print("IP:", gopro.ip_address)


        # =====================================================
        # 1. Consultar estado Webcam
        # =====================================================

        print("")
        print("=== WEBCAM STATUS INICIAL ===")

        webcam_status = (
            await gopro.http_command.webcam_status()
        )

        print("OK:", webcam_status.ok)
        print("STATUS:", webcam_status.status)
        print("DATA:", webcam_status.data)


        # =====================================================
        # 2. Normalización recomendada por GoPro
        # =====================================================
        #
        # GoPro documenta un problema en USB donde Webcam puede
        # quedar aparentemente IDLE aunque internamente no esté
        # completamente liberado.
        #
        # Workaround:
        #
        # Webcam START
        #     ↓
        # Webcam STOP
        #

        print("")
        print("=== NORMALIZANDO WEBCAM ===")

        webcam_start = (
            await gopro.http_command.webcam_start()
        )

        print(
            "WEBCAM START:",
            webcam_start.ok,
            webcam_start.status,
        )

        await asyncio.sleep(1.5)


        webcam_stop = (
            await gopro.http_command.webcam_stop()
        )

        print(
            "WEBCAM STOP:",
            webcam_stop.ok,
            webcam_stop.status,
        )

        await asyncio.sleep(1.5)


        # =====================================================
        # 3. Estado después de normalizar
        # =====================================================

        print("")
        print("=== WEBCAM STATUS FINAL ===")

        webcam_status = (
            await gopro.http_command.webcam_status()
        )

        print("OK:", webcam_status.ok)
        print("STATUS:", webcam_status.status)
        print("DATA:", webcam_status.data)


        # =====================================================
        # 4. Garantizar preset VIDEO
        # =====================================================

        print("")
        print("=== CARGANDO PRESET VIDEO ===")

        preset = (
            await gopro.http_command.load_preset_group(
                group=(
                    proto.EnumPresetGroup
                    .PRESET_GROUP_ID_VIDEO
                )
            )
        )

        print(
            "PRESET:",
            preset.ok,
            preset.status,
        )

        await asyncio.sleep(1)


        # =====================================================
        # 5. START RECORD
        # =====================================================

        print("")
        print("=== START RECORD ===")

        start = (
            await gopro.http_command.set_shutter(
                shutter=constants.Toggle.ENABLE
            )
        )

        print(
            "START:",
            start.ok,
            start.status,
        )


        if not start.ok:
            print("")
            print(
                "La GoPro todavía rechazó "
                "el comando shutter."
            )

            return


        # =====================================================
        # 6. Grabar 5 segundos
        # =====================================================

        print("")
        print("GRABANDO 5 SEGUNDOS...")

        await asyncio.sleep(5)


        # =====================================================
        # 7. STOP RECORD
        # =====================================================

        print("")
        print("=== STOP RECORD ===")

        stop = (
            await gopro.http_command.set_shutter(
                shutter=constants.Toggle.DISABLE
            )
        )

        print(
            "STOP:",
            stop.ok,
            stop.status,
        )


    finally:

        print("")
        print("=== CERRANDO CONEXIÓN ===")

        await gopro.close()


if __name__ == "__main__":
    asyncio.run(main())
