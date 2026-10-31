"""Parser GPMF (GoPro Metadata Format) en Python puro (solo stdlib).

Formato
-------

GPMF es una jerarquía de estructuras KLV:

    +--------+--------+--------+----------+---------+
    | FourCC | Type   | Struct | Repeat   | Payload |
    | 4 bytes| 1 byte | 1 byte | 2 bytes  | n bytes |
    +--------+--------+--------+----------+---------+

* ``FourCC``: clave de 4 caracteres ASCII (``DEVC``, ``STRM``, ``ACCL``...).
* ``Type``: 0x00 indica estructura anidada; el resto son códigos ASCII
  (``'s'`` int16, ``'L'`` uint64, ``'f'`` float32, ``'c'`` string...).
* ``Structure Size``: tamaño en bytes de un elemento del payload.
* ``Repeat Count``: número de elementos del payload (big endian).
* ``Payload``: ``Structure Size * Repeat Count`` bytes, alineados a 4 bytes.

Reglas observadas en los ficheros reales de GoPro (HERO10, firmware H21)
-----------------------------------------------------------------------

1. Los valores numéricos son BIG ENDIAN. Es el punto que más confunde: el
   mismo stream mezcla enteros big endian (``SCAL``, ``DVID``, ``TSMP``) con
   cadenas ASCII.
2. Cada KLV está alineado a 4 bytes: si ``Structure Size * Repeat Count`` no
   es múltiplo de 4, el payload se rellena con NULs hasta el siguiente
   múltiplo de 4. Ejemplo real: ``STNM`` con ``Structure Size`` 13 ocupa 16
   bytes ("Accelerometer" + 3 NULs).
3. En un contenedor anidado (``Type`` 0x00) ``Structure Size`` vale 1 y
   ``Repeat Count`` es el número de BYTES del payload anidado.
4. El factor de escala ``SCAL`` divide al valor crudo
   (``ACCL``: 4096 / 417 = 9.82 m/s2, la gravedad medida en reposo).
5. ``STMP`` es un int64 big endian con el desplazamiento en microsegundos del
   primer sample del stream respecto al inicio de su bloque; ``TSMP`` es el
   número de items del stream (verificado: coincide con el ``Repeat Count``
   de la clave de datos en todos los streams de un HERO10 real).
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

__all__ = [
    "GpmfDevice",
    "GpmfStream",
    "KLV",
    "GpmfError",
    "parse_gpmf",
    "parse_klv",
    "payload_length",
]

NESTED = 0x00

# Tipo -> (nombre, ancho en bytes, con signo).
# Se incluyen los códigos canónicos del spec GPMF y los códigos ASCII que
# GoPro usa en los ficheros reales.
_TYPE_TABLE: dict[int, tuple[str, int, bool]] = {
    0x00: ("nested", 0, False),
    0x01: ("uint8", 1, False),      # 'b'
    0x02: ("uint16", 2, False),     # 'S'
    0x03: ("uint32", 4, False),     # 'I'
    0x04: ("int32", 4, True),       # 'i'
    0x05: ("float32", 4, True),     # 'f'
    0x06: ("string", 1, False),     # 'U'
    0x07: ("binary", 1, False),     # 'B'
    0x08: ("int64", 8, True),       # 'L'
    0x09: ("uint64", 8, False),     # 'q'
    0x0A: ("int8", 1, True),        # 'c'
    0x0B: ("float64", 8, True),     # 'd'
    0x3F: ("complex", 0, False),    # '?'
    0x46: ("string", 1, False),     # 'F' (metadatos ASCII de GoPro)
    0x47: ("int32", 4, True),       # 'G' (estructura GPS)
    0x49: ("uint32", 4, False),     # 'I'
    0x4A: ("int64", 8, True),       # 'J' (timestamp / UTC)
    0x4C: ("uint64", 8, False),     # 'L'
    0x4E: ("int32", 4, True),       # 'N' (cuaternion)
    0x53: ("uint16", 2, False),     # 'S'
    0x55: ("string", 1, False),     # 'U'
    0x62: ("uint8", 1, False),      # 'b'
    0x63: ("string", 1, False),     # 'c'
    0x64: ("float64", 8, True),     # 'd'
    0x66: ("float32", 4, True),     # 'f'
    0x69: ("int32", 4, True),       # 'i'
    0x6C: ("int64", 8, True),       # 'l'
    0x71: ("uint64", 8, False),     # 'q'
    0x73: ("int16", 2, True),       # 's'
}

# Estructuras compuestas conocidas (clave GPMF -> campos).
# El orden de los campos es el que GoPro escribe en el payload.
_STRUCT_LAYOUTS: dict[str, tuple[tuple[str, str], ...]] = {
    "GPS5": (
        ("lat", "int32"),
        ("lon", "int32"),
        ("alt", "int32"),
        ("speed2d", "int32"),
        ("speed3d", "int32"),
    ),
    "ACCL": (("x", "int16"), ("y", "int16"), ("z", "int16")),
    "GYRO": (("x", "int16"), ("y", "int16"), ("z", "int16")),
    "GRAV": (("x", "int16"), ("y", "int16"), ("z", "int16")),
    "CORI": (("x", "int16"), ("y", "int16"), ("z", "int16"), ("w", "int16")),
    "IORI": (("x", "int16"), ("y", "int16"), ("z", "int16"), ("w", "int16")),
}

_SCALAR_WIDTHS = {
    "int8": 1,
    "uint8": 1,
    "int16": 2,
    "uint16": 2,
    "int32": 4,
    "uint32": 4,
    "int64": 8,
    "uint64": 8,
    "float32": 4,
    "float64": 8,
}

_STRUCT_CODES = {
    "int8": ">b",
    "uint8": ">B",
    "int16": ">h",
    "uint16": ">H",
    "int32": ">i",
    "uint32": ">I",
    "int64": ">q",
    "uint64": ">Q",
    "float32": ">f",
    "float64": ">d",
}


class GpmfError(ValueError):
    """Payload GPMF inválido o truncado."""


def payload_length(structure_size: int, repeat_count: int) -> int:
    """Longitud real del payload de un KLV, alineada a 4 bytes.

    GoPro alinea cada registro KLV a 4 bytes; el relleno va con NULs dentro
    del payload y no forma parte de los valores.
    """
    raw = structure_size * repeat_count
    return (raw + 3) // 4 * 4


@dataclass(frozen=True)
class KLV:
    """Un registro KLV ya parseado."""

    key: str
    type_byte: int
    structure_size: int
    repeat_count: int
    offset: int
    payload: bytes
    children: tuple["KLV", ...] = ()

    @property
    def type_name(self) -> str:
        return _TYPE_TABLE.get(self.type_byte, ("unknown", 0, False))[0]

    def values(self) -> list[Any]:
        """Valores del payload decodificados (listas para los anidados)."""
        return decode_payload(self.key, self.type_byte, self.structure_size,
                              self.repeat_count, self.payload)

    def child(self, key: str) -> "KLV | None":
        for item in self.children:
            if item.key == key:
                return item
        return None

    def children_with_key(self, key: str) -> list["KLV"]:
        return [item for item in self.children if item.key == key]


def _resolve_type(type_byte: int, structure_size: int) -> tuple[str, int, bool]:
    """Nombre, ancho y signo del tipo, resolviendo los casos de GoPro.

    GoPro escribe la clave ``'L'`` (0x4C) con ``Structure Size`` 4 para
    valores de 32 bits; y ``'l'`` (0x6C) con 4 bytes para enteros con signo.
    """
    name, width, signed = _TYPE_TABLE.get(type_byte, ("unknown", 0, False))
    if width == 8 and structure_size == 4:
        if name == "uint64":
            return "uint32", 4, False
        if name == "int64":
            return "int32", 4, True
    return name, width, signed


def decode_payload(
    key: str,
    type_byte: int,
    structure_size: int,
    repeat_count: int,
    payload: bytes,
) -> list[Any]:
    """Decodifica el payload de un KLV en una lista de valores.

    Para estructuras anidadas devuelve la lista de KLV hijos. Para cadenas
    devuelve cadenas (sin NULs). Para estructuras compuestas conocidas
    (GPS5, ACCL, GYRO...) devuelve listas de diccionarios con un campo por
    eje.
    """
    if type_byte == NESTED:
        return list(parse_klv(payload, 0, len(payload)))

    name, width, signed = _resolve_type(type_byte, structure_size)

    if name in ("string", "binary"):
        if name == "binary":
            return [payload[structure_size * i:structure_size * (i + 1)]
                    for i in range(repeat_count)]
        return [
            payload[structure_size * i:structure_size * (i + 1)]
            .split(b"\x00")[0]
            .decode("utf-8", errors="replace")
            for i in range(repeat_count)
        ]

    if name == "complex":
        # Los registros '?' no llevan payload propio: su contenido son los
        # KLV que les siguen en el stream.
        return []

    if width == 0:
        # Tipo no documentado: si el payload es texto ASCII se conserva como
        # cadena (GoPro usa codigos propios para algunos metadatos), si no se
        # descarta sin inventar valores.
        if name == "unknown" and payload and all(
            32 <= byte < 127 or byte == 0 for byte in payload
        ):
            text = payload.split(b"\x00")[0].decode("ascii", errors="replace")
            return [text] * max(repeat_count, 1)
        return []

    layout = _STRUCT_LAYOUTS.get(key)
    if layout is not None:
        decoded = _decode_struct(layout, structure_size, payload, repeat_count)
        if decoded is not None:
            return decoded
        # El fichero usa una estructura distinta a la conocida: se decodifica
        # de forma generica en lugar de fallar.

    if key == "GPS9":
        # GPS9 no aparece en los ficheros analizados (solo GPS5). Se decodifica
        # de forma generica como campos int32: los cinco primeros son
        # lat/lon/alt/speed2d/speed3d (1e7/1e7/1e3/1e3/1e2) y el resto se
        # expone con nombres genericos, sin inventar semantica.
        return _decode_int32_fields(structure_size, payload, repeat_count)

    if structure_size % width != 0:
        raise GpmfError(
            f"estructura invalida para {key}: {structure_size} bytes con "
            f"elementos de {width} bytes"
        )

    sub_values = structure_size // width
    code = _STRUCT_CODES[name]
    values: list[Any] = []
    for i in range(repeat_count):
        chunk = payload[i * structure_size:(i + 1) * structure_size]
        for j in range(sub_values):
            raw = chunk[j * width:(j + 1) * width]
            values.append(struct.unpack(code, raw)[0])
    return values


def _decode_int32_fields(
    structure_size: int,
    payload: bytes,
    repeat_count: int,
) -> list[dict[str, Any]]:
    """Decodifica una estructura de campos int32 con nombres conocidos o genericos."""
    if structure_size % 4 != 0:
        raise GpmfError(
            f"estructura GPS9 invalida: {structure_size} bytes no es multiplo de 4"
        )
    known = ("lat", "lon", "alt", "speed2d", "speed3d")
    samples = []
    for i in range(repeat_count):
        chunk = payload[i * structure_size:(i + 1) * structure_size]
        item: dict[str, Any] = {}
        for index in range(structure_size // 4):
            value = struct.unpack(">i", chunk[index * 4:index * 4 + 4])[0]
            name = known[index] if index < len(known) else f"field_{index}"
            item[name] = value
        samples.append(item)
    return samples


def _decode_struct(
    layout: Sequence[tuple[str, str]],
    structure_size: int,
    payload: bytes,
    repeat_count: int,
) -> list[dict[str, Any]] | None:
    """Decodifica una estructura compuesta (ejes, cuaterniones, GPS5).

    Devuelve ``None`` si el ``structure_size`` del fichero no encaja con la
    estructura conocida, para que el llamante use la decodificacion generica.
    """
    fields = []
    for name, kind in layout:
        width = _SCALAR_WIDTHS[kind]
        fields.append((name, kind, width))
    expected = sum(width for _, _, width in fields)
    if expected != structure_size:
        return None

    codes = {
        "int16": ">h",
        "uint16": ">H",
        "int32": ">i",
        "uint32": ">I",
        "int64": ">q",
        "uint64": ">Q",
        "float32": ">f",
        "float64": ">d",
    }
    samples = []
    for i in range(repeat_count):
        chunk = payload[i * structure_size:(i + 1) * structure_size]
        item: dict[str, Any] = {}
        offset = 0
        for name, kind, width in fields:
            item[name] = struct.unpack(codes[kind], chunk[offset:offset + width])[0]
            offset += width
        samples.append(item)
    return samples


def parse_klv(data: bytes, offset: int = 0, end: int | None = None) -> list[KLV]:
    """Parsea una secuencia de KLV a partir de ``data[offset:end]``."""
    if end is None:
        end = len(data)
    if end <= offset:
        raise GpmfError("payload GPMF vacio: no hay ningun registro KLV")

    nodes: list[KLV] = []
    pos = offset
    while pos < end:
        if pos + 8 > end:
            raise GpmfError(f"cabecera KLV truncada en el offset {pos}")
        fourcc = data[pos:pos + 4]
        if not all(32 <= b < 127 for b in fourcc):
            raise GpmfError(
                f"FourCC invalido {fourcc!r} en el offset {pos}"
            )
        type_byte = data[pos + 4]
        structure_size = data[pos + 5]
        repeat_count = struct.unpack(">H", data[pos + 6:pos + 8])[0]
        length = payload_length(structure_size, repeat_count)
        start = pos + 8
        stop = start + length
        if stop > end:
            raise GpmfError(
                f"payload truncado en {fourcc.decode()} (offset {pos}): "
                f"se necesitan {length} bytes y solo hay {end - start}"
            )

        payload = data[start:stop]
        children: tuple[KLV, ...] = ()
        if type_byte == NESTED and payload:
            children = tuple(parse_klv(payload, 0, len(payload)))

        nodes.append(
            KLV(
                key=fourcc.decode("ascii"),
                type_byte=type_byte,
                structure_size=structure_size,
                repeat_count=repeat_count,
                offset=pos,
                payload=payload,
                children=children,
            )
        )
        pos = stop

    if pos != end:
        raise GpmfError(f"payload desalineado: {pos} != {end}")

    return nodes


@dataclass
class GpmfStream:
    """Un stream ``STRM`` de un dispositivo GoPro."""

    name: str
    stmp_us: int | None = None
    tsmp: int | None = None
    order: str | None = None
    unit: str | None = None
    scales: list[float] = field(default_factory=list)
    data_key: str | None = None
    samples: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def scaled_samples(self) -> list[dict[str, float]]:
        """Muestras con los valores ya escalados a unidades físicas."""
        return self.samples

    def sample_count(self) -> int:
        return len(self.samples)


@dataclass
class GpmfDevice:
    """Un bloque ``DEVC`` con sus streams."""

    device_id: int | None = None
    device_name: str | None = None
    streams: list[GpmfStream] = field(default_factory=list)

    def stream(self, name: str) -> GpmfStream | None:
        for item in self.streams:
            if item.name == name:
                return item
        return None

    def streams_by_data_key(self, data_key: str) -> list[GpmfStream]:
        return [s for s in self.streams if s.data_key == data_key]


def _decode_stream(strm: KLV) -> GpmfStream:
    """Convierte un KLV ``STRM`` en :class:`GpmfStream`."""
    name_klv = strm.child("STNM")
    name = ""
    if name_klv is not None:
        values = name_klv.values()
        name = values[0] if values else ""

    stream = GpmfStream(name=name)

    stmp = strm.child("STMP")
    if stmp is not None:
        values = stmp.values()
        stream.stmp_us = int(values[0]) if values else None

    tsmp = strm.child("TSMP")
    if tsmp is not None:
        values = tsmp.values()
        stream.tsmp = int(values[0]) if values else None

    orin = strm.child("ORIN")
    if orin is not None:
        values = orin.values()
        stream.order = values[0] if values else None

    siun = strm.child("SIUN")
    if siun is not None:
        values = siun.values()
        stream.unit = values[0] if values else None

    scal = strm.child("SCAL")
    if scal is not None:
        stream.scales = [float(v) for v in scal.values()]

    # Metadatos que se conservan tal cual (calidad GPS, unidad, etc.).
    for child in strm.children:
        if child.key in ("STMP", "TSMP", "STNM", "ORIN", "SIUN", "SCAL"):
            continue
        values = child.values()
        if child.key == "SCAL":
            continue
        if child.type_byte == NESTED:
            continue
        if values and all(isinstance(v, (int, float, str)) for v in values):
            stream.metadata[child.key] = values[0] if len(values) == 1 else values

    # La clave de datos es la última con payload de muestras.
    data_key = None
    samples: list[dict[str, Any]] = []
    for child in strm.children:
        if child.key in ("STMP", "TSMP", "STNM", "ORIN", "SIUN", "SCAL"):
            continue
        if child.type_byte == NESTED or child.repeat_count == 0:
            continue
        decoded = child.values()
        if not decoded:
            continue
        if isinstance(decoded[0], dict):
            data_key = child.key
            samples = decoded
    stream.data_key = data_key
    stream.samples = _apply_scales(samples, stream.scales)
    return stream


def _apply_scales(
    samples: list[dict[str, Any]],
    scales: list[float],
) -> list[dict[str, Any]]:
    """Aplica ``SCAL`` a los valores crudos de cada sample.

    ``SCAL`` es un factor divisor: el valor fisico es ``crudo / SCAL``.
    Cuando hay menos factores que campos, se reutilizan ciclicamente.
    """
    if not scales:
        return samples
    out = []
    for sample in samples:
        scaled = {}
        for index, (field_name, raw) in enumerate(sample.items()):
            divisor = scales[index % len(scales)]
            scaled[field_name] = raw / divisor if divisor else raw
        out.append(scaled)
    return out


def parse_gpmf(data: bytes) -> list[GpmfDevice]:
    """Parsea un payload GPMF completo (varios bloques ``DEVC``)."""
    devices: list[GpmfDevice] = []
    for node in parse_klv(data):
        if node.key != "DEVC":
            continue
        device = GpmfDevice()
        dvid = node.child("DVID")
        if dvid is not None:
            values = dvid.values()
            device.device_id = int(values[0]) if values else None
        dvnm = node.child("DVNM")
        if dvnm is not None:
            values = dvnm.values()
            device.device_name = values[0] if values else None
        for child in node.children:
            if child.key == "STRM":
                device.streams.append(_decode_stream(child))
        devices.append(device)
    return devices


def iter_samples(
    devices: Iterable[GpmfDevice],
    data_key: str,
) -> Iterable[tuple[GpmfDevice, GpmfStream, dict[str, Any]]]:
    """Itera las muestras de una clave de datos en todos los dispositivos."""
    for device in devices:
        for stream in device.streams:
            if stream.data_key != data_key:
                continue
            for sample in stream.samples:
                yield device, stream, sample
