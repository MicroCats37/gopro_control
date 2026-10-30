import asyncio # importamos asyncio para manejar la concurrencia y asincronía en Python
from pathlib import Path # importamos Path para manejar rutas de archivos y directorios

# importamos WiredGoPro para manejar la conexión con la GoPro HERO10
from open_gopro import WiredGoPro 
# importamos constants y proto para manejar constantes y estructuras de datos de la GoPro HERO10
from open_gopro.models import constants, proto 

# =========================================================
# CONFIGURACIÓN
# =========================================================

# Tiempo de grabación en segundos
TIEMPO_GRABACION = 5

# Directorio donde está este script
BASE_DIR = Path(__file__).resolve().parent

# Carpeta donde se descargarán los videos
CARPETA_VIDEOS = BASE_DIR / "videos_gopro"


# =========================================================
# PROGRAMA PRINCIPAL
# =========================================================

async def main():

    # Crear carpeta si no existe
    CARPETA_VIDEOS.mkdir(parents=True, exist_ok=True)

    print("==========================================")
    print("      GOPRO HERO10 + NVIDIA JETSON")
    print("==========================================")

    print("\nBuscando GoPro por USB...")

    try:

        async with WiredGoPro() as gopro:

            print("✅ GoPro conectada")
            print("IP detectada:", gopro.ip_address)

            # =================================================
            # 1. CONSULTAR ESTADO
            # =================================================

            print("\n1. Consultando estado de la cámara...")

            estado = await gopro.http_command.get_camera_state()

            print("Estado:", estado.status)

            if not estado.ok:

                print("❌ No se pudo comunicar con la GoPro.")
                return

            print("✅ Comunicación correcta")

            # =================================================
            # 2. ACTIVAR MODO VIDEO
            # =================================================

            print("\n2. Activando modo VIDEO...")

            preset = await gopro.http_command.load_preset_group(
                group=proto.EnumPresetGroup.PRESET_GROUP_ID_VIDEO
            )

            print("Preset VIDEO:", preset.status)

            if not preset.ok:

                print("❌ No se pudo activar VIDEO.")
                return

            print("✅ Modo VIDEO activo")

            await asyncio.sleep(2)

            # =================================================
            # 3. LISTAR ARCHIVOS ANTES DE GRABAR
            # =================================================

            print("\n3. Leyendo archivos existentes en la SD...")

            media_antes = await gopro.http_command.get_media_list()

            if not media_antes.ok or media_antes.data is None:

                print("❌ No se pudo acceder a la SD.")
                return

            archivos_antes = set(
                media_antes.data.files
            )

            print(
                f"✅ Archivos antes de grabar: "
                f"{len(archivos_antes)}"
            )

            # =================================================
            # 4. INICIAR GRABACIÓN
            # =================================================

            print("\n4. 🔴 Iniciando grabación...")

            inicio = await gopro.http_command.set_shutter(
                shutter=constants.Toggle.ENABLE
            )

            print("Shutter START:", inicio.status)

            if not inicio.ok:

                print("❌ La GoPro rechazó START.")
                return

            print("🔴 GRABANDO...")

            # =================================================
            # 5. GRABACIÓN
            # =================================================

            for segundo in range(TIEMPO_GRABACION):

                print(
                    f"   Grabando... "
                    f"{segundo + 1}/{TIEMPO_GRABACION} s"
                )

                await asyncio.sleep(1)

            # =================================================
            # 6. DETENER GRABACIÓN
            # =================================================

            print("\n5. ⏹ Deteniendo grabación...")

            fin = await gopro.http_command.set_shutter(
                shutter=constants.Toggle.DISABLE
            )

            print("Shutter STOP:", fin.status)

            if not fin.ok:

                print("❌ No se pudo detener la grabación.")
                return

            print("✅ Grabación terminada")

            # =================================================
            # 7. BUSCAR NUEVO VIDEO
            # =================================================

            print("\n6. Buscando nuevo video en la SD...")

            video_nuevo = None

            for intento in range(15):

                await asyncio.sleep(1)

                try:

                    media_despues = (
                        await gopro.http_command.get_media_list()
                    )

                except Exception as error:

                    print(
                        f"   Intento {intento + 1}: "
                        f"esperando SD... {error}"
                    )

                    continue

                if (
                    not media_despues.ok
                    or media_despues.data is None
                ):

                    print(
                        f"   Intento {intento + 1}: "
                        "SD todavía no disponible..."
                    )

                    continue

                archivos_despues = set(
                    media_despues.data.files
                )

                nuevos = (
                    archivos_despues
                    - archivos_antes
                )

                print(
                    f"   Intento {intento + 1}: "
                    f"{len(nuevos)} archivo(s) nuevo(s)"
                )

                if nuevos:

                    video_nuevo = max(
                        nuevos,
                        key=lambda archivo:
                        int(archivo.creation_timestamp)
                    )

                    break

            # =================================================
            # 8. VALIDAR VIDEO NUEVO
            # =================================================

            if video_nuevo is None:

                print("\n❌ No apareció ningún video nuevo.")
                return

            print("\n==========================================")
            print("✅ NUEVO VIDEO DETECTADO")
            print("==========================================")

            print(
                "Archivo GoPro:",
                video_nuevo.filename
            )

            print(
                "Timestamp:",
                video_nuevo.creation_timestamp
            )

            # =================================================
            # 9. PREPARAR ARCHIVO LOCAL
            # =================================================

            # GoPro:
            # 100GOPRO/GX010603.MP4
            #
            # Jetson:
            # videos_gopro/GX010603.MP4

            nombre_archivo = Path(
                video_nuevo.filename
            ).name

            destino = (
                CARPETA_VIDEOS
                / nombre_archivo
            )

            destino.parent.mkdir(
                parents=True,
                exist_ok=True
            )

            print("\n7. Preparando descarga...")

            print(
                "Origen:",
                video_nuevo.filename
            )

            print(
                "Destino:",
                destino
            )

            # =================================================
            # 10. DESCARGAR VIDEO
            # =================================================

            print("\n⬇ Descargando video...")

            try:

                descarga = (
                    await gopro.http_command.download_file(
                        camera_file=video_nuevo.filename,
                        local_file=destino
                    )
                )

            except Exception as error:

                print("\n❌ Error durante la descarga:")
                print(type(error).__name__)
                print(error)

                return

            print(
                "Estado descarga:",
                descarga.status
            )

            # =================================================
            # 11. COMPROBAR VIDEO
            # =================================================

            if descarga.ok:

                print("\n==========================================")
                print("✅ VIDEO DESCARGADO CORRECTAMENTE")
                print("==========================================")

                if destino.exists():

                    bytes_archivo = destino.stat().st_size

                    mb = (
                        bytes_archivo
                        / 1024
                        / 1024
                    )

                    print("\nArchivo:")
                    print(destino)

                    print(
                        f"\nTamaño: {mb:.2f} MB"
                    )

                    print(
                        "✅ Archivo confirmado en disco."
                    )

                else:

                    print(
                        "⚠ La descarga respondió SUCCESS, "
                        "pero no encuentro el archivo."
                    )

            else:

                print("❌ La descarga falló.")

    except Exception as error:

        print("\n==========================================")
        print("❌ ERROR GENERAL")
        print("==========================================")

        print(type(error).__name__)
        print(error)


# =========================================================
# EJECUCIÓN
# =========================================================

if __name__ == "__main__":

    asyncio.run(main())
