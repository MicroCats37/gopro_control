import argparse
import asyncio
import json

from multi_gopro_manager import MultiGoProManager


def show(title: str, data):
    print(f"\n=== {title} ===")
    print(json.dumps(data, indent=2, ensure_ascii=False, default=str))


async def main(record_seconds: float | None):
    manager = MultiGoProManager()

    try:
        show("Conectando todas las cámaras", await manager.connect_all())
        show("Estado inicial", await manager.get_state_all())

        if record_seconds is None:
            print(
                "\nPrueba no destructiva completada. "
                "Usa --record-seconds N para probar grabación simultánea."
            )
            return

        if record_seconds <= 0:
            raise ValueError("--record-seconds debe ser mayor que 0")

        show("Iniciando grabación simultánea", await manager.start_recording_all())
        print(f"\nGrabando durante {record_seconds:.1f} s...")
        await asyncio.sleep(record_seconds)
        show("Estado durante grabación", await manager.get_state_all())
        show("Deteniendo grabación simultánea", await manager.stop_recording_all())
        await asyncio.sleep(1)
        show("Estado final", await manager.get_state_all())

    finally:
        show("Desconexión", await manager.disconnect_all())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Valida control simultáneo de varias GoPro por serial."
    )
    parser.add_argument(
        "--record-seconds",
        type=float,
        default=None,
        help="Si se especifica, inicia grabación simultánea durante N segundos.",
    )
    args = parser.parse_args()
    asyncio.run(main(args.record_seconds))
