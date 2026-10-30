import argparse
import asyncio
import ipaddress
import json
import subprocess
from dataclasses import dataclass

import httpx
from open_gopro import WiredGoPro


@dataclass
class UsbGoProLink:
    interface: str
    host_ip: str
    camera_ip: str
    network: str


def _ipv4_interfaces() -> list[dict]:
    """Return IPv4 interface information using iproute2 JSON output."""
    result = subprocess.run(
        ["ip", "-j", "-4", "addr", "show"],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)


def discover_usb_links() -> list[UsbGoProLink]:
    """
    Discover GoPro USB/NCM links from the host side.

    On the wired GoPro links observed in this project, Linux receives .52 and
    the camera HTTP server is reachable at .51 on the same /24 subnet.
    We only treat private 172.16.0.0/12 Ethernet interfaces as candidates and
    exclude Docker's default 172.17.0.0/16 network.
    """
    links: list[UsbGoProLink] = []

    for iface in _ipv4_interfaces():
        name = iface.get("ifname", "")
        if name in {"lo", "docker0", "eth1"}:
            continue

        for addr in iface.get("addr_info", []):
            if addr.get("family") != "inet":
                continue

            local = addr.get("local")
            prefixlen = addr.get("prefixlen")
            if not local or prefixlen is None:
                continue

            ip = ipaddress.ip_address(local)
            if not ip.is_private or not ip in ipaddress.ip_network("172.16.0.0/12"):
                continue

            network = ipaddress.ip_network(f"{local}/{prefixlen}", strict=False)
            if network == ipaddress.ip_network("172.17.0.0/16"):
                continue

            # GoPro wired HTTP endpoint is normally .51 while the Linux host
            # side is .52 on each camera-specific subnet.
            camera_ip = str(network.network_address + 51)
            links.append(
                UsbGoProLink(
                    interface=name,
                    host_ip=local,
                    camera_ip=camera_ip,
                    network=str(network),
                )
            )

    return links


async def probe_http(link: UsbGoProLink) -> dict:
    url = f"http://{link.camera_ip}:8080/gopro/camera/state"
    try:
        async with httpx.AsyncClient(timeout=3.0, trust_env=False) as client:
            response = await client.get(url)
        return {
            "interface": link.interface,
            "host_ip": link.host_ip,
            "camera_ip": link.camera_ip,
            "network": link.network,
            "http_status": response.status_code,
            "reachable": response.is_success,
        }
    except Exception as exc:
        return {
            "interface": link.interface,
            "host_ip": link.host_ip,
            "camera_ip": link.camera_ip,
            "network": link.network,
            "reachable": False,
            "error": f"{type(exc).__name__}: {exc}",
        }


async def test_serial(serial: str) -> dict:
    """Open one specific GoPro by serial suffix and query its state."""
    try:
        async with WiredGoPro(serial=serial) as gopro:
            state = await gopro.http_command.get_camera_state()
            return {
                "serial": serial,
                "ip": str(gopro.ip_address),
                "ok": state.ok,
                "status": str(state.status),
            }
    except Exception as exc:
        return {
            "serial": serial,
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
        }


async def main(serials: list[str]) -> None:
    print("=== Diagnostico multi-GoPro USB ===")
    links = discover_usb_links()

    if not links:
        print("No se detectaron interfaces USB GoPro candidatas.")
    else:
        print(f"Interfaces candidatas: {len(links)}")
        results = await asyncio.gather(*(probe_http(link) for link in links))
        for result in results:
            print(
                f"- {result['interface']}: host={result['host_ip']} "
                f"camera={result['camera_ip']} network={result['network']}"
            )
            if result.get("reachable"):
                print(f"  HTTP OK ({result['http_status']})")
            else:
                print(f"  Sin respuesta: {result.get('error', result.get('http_status'))}")

    if serials:
        print("\n=== Prueba Open GoPro por serial ===")
        serial_results = await asyncio.gather(*(test_serial(s) for s in serials))
        for result in serial_results:
            if result.get("ok"):
                print(
                    f"- serial {result['serial']}: OK, "
                    f"ip={result['ip']}, status={result['status']}"
                )
            else:
                print(
                    f"- serial {result['serial']}: ERROR: "
                    f"{result.get('error', result.get('status'))}"
                )
    else:
        print(
            "\nPara probar camaras concretas en paralelo, agrega --serial con "
            "al menos los ultimos 3 digitos de cada numero de serie."
        )
        print("Ejemplo: python test_multi_gopro.py --serial 123 --serial 456")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Diagnostico no destructivo de varias GoPro por USB"
    )
    parser.add_argument(
        "--serial",
        action="append",
        default=[],
        help="Ultimos 3+ digitos del numero de serie GoPro; se puede repetir",
    )
    args = parser.parse_args()
    asyncio.run(main(args.serial))
