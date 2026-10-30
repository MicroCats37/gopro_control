import asyncio

from open_gopro import WiredGoPro
from open_gopro.models import constants


STREAM_PORT = 8554
STREAM_SECONDS = 300


async def main():

    print("Conectando con GoPro...")

    async with WiredGoPro() as gopro:

        print("✅ GoPro conectada")
        print("IP GoPro:", gopro.ip_address)

        print(
            f"\n▶ Iniciando Preview Stream "
            f"por UDP:{STREAM_PORT}..."
        )

        response = await gopro.http_command.set_preview_stream(
            mode=constants.Toggle.ENABLE,
            port=STREAM_PORT
        )

        print("Respuesta START:", response.status)

        if not response.ok:
            print("❌ No se pudo iniciar el stream.")
            return

        print("✅ Stream iniciado")
        print(
            f"Se mantendrá activo durante "
            f"{STREAM_SECONDS} segundos."
        )

        try:
            for second in range(STREAM_SECONDS):

                print(
                    f"\rStreaming... "
                    f"{second + 1}/{STREAM_SECONDS}s",
                    end="",
                    flush=True
                )

                await asyncio.sleep(1)

        finally:

            print("\n\n⏹ Deteniendo stream...")

            response = (
                await gopro.http_command.set_preview_stream(
                    mode=constants.Toggle.DISABLE
                )
            )

            print("Respuesta STOP:", response.status)


if __name__ == "__main__":
    asyncio.run(main())
