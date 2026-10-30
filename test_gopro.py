import asyncio
from open_gopro import WiredGoPro


async def main():

    print("Buscando GoPro por USB...")

    try:

        async with WiredGoPro() as gopro:

            print("✅ GoPro conectada")
            print("IP detectada:", gopro.ip_address)

            print("\nConsultando estado...")

            estado = await gopro.http_command.get_camera_state()

            print("Estado:", estado.status)
            print("OK:", estado.ok)

            if estado.ok:
                print("\n✅ Comunicación GoPro ↔ Jetson correcta")
            else:
                print("\n❌ La GoPro respondió, pero con error")

    except Exception as error:

        print("\n❌ Error:")
        print(type(error).__name__)
        print(error)


if __name__ == "__main__":
    asyncio.run(main())
