"""Minimal Mapbox Vector Tile (MVT v2) decoder, LineStrings only.

Both inputs this package reads are MVT: OpenFreeMap's OpenMapTiles road layer
(to build the graph) and TomTom's traffic flow tiles (live speeds). Decoding
them needs ~100 lines of protobuf reading, so no extra dependency is added.
Coordinates stay in tile units (0..extent, origin top-left, y down); points
outside 0..extent come from the tile's buffer.
"""

from __future__ import annotations

import gzip
import zlib
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Tuple

Line = List[Tuple[int, int]]


@dataclass
class Feature:
    properties: Dict[str, Any]
    lines: List[Line] = field(default_factory=list)


@dataclass
class Layer:
    name: str
    extent: int
    features: List[Feature]


def _varint(buf: bytes, pos: int) -> Tuple[int, int]:
    result = shift = 0
    while True:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, pos
        shift += 7


def _fields(buf: bytes) -> Iterator[Tuple[int, int, Any]]:
    """Yields (field_number, wire_type, value); length-delimited values as bytes."""

    pos, end = 0, len(buf)
    while pos < end:
        key, pos = _varint(buf, pos)
        num, wire = key >> 3, key & 7
        if wire == 0:
            val, pos = _varint(buf, pos)
        elif wire == 1:
            val, pos = buf[pos : pos + 8], pos + 8
        elif wire == 2:
            ln, pos = _varint(buf, pos)
            val, pos = buf[pos : pos + ln], pos + ln
        elif wire == 5:
            val, pos = buf[pos : pos + 4], pos + 4
        else:
            raise ValueError(f"unsupported protobuf wire type {wire}")
        yield num, wire, val


def _packed(buf: bytes) -> List[int]:
    out, pos = [], 0
    while pos < len(buf):
        v, pos = _varint(buf, pos)
        out.append(v)
    return out


def _zigzag(n: int) -> int:
    return (n >> 1) ^ -(n & 1)


def _value(buf: bytes) -> Any:
    import struct

    for num, wire, val in _fields(buf):
        if num == 1:
            return val.decode("utf-8", "replace")
        if num == 2:
            return struct.unpack("<f", val)[0]
        if num == 3:
            return struct.unpack("<d", val)[0]
        if num == 4:  # int64
            return val - (1 << 64) if val >= 1 << 63 else val
        if num == 5:  # uint64
            return val
        if num == 6:  # sint64
            return _zigzag(val)
        if num == 7:
            return bool(val)
    return None


def _lines(geometry: List[int]) -> List[Line]:
    lines: List[Line] = []
    x = y = 0
    i = 0
    current: Line = []
    while i < len(geometry):
        cmd, count = geometry[i] & 7, geometry[i] >> 3
        i += 1
        if cmd == 7:  # ClosePath (polygons only)
            continue
        for _ in range(count):
            x += _zigzag(geometry[i])
            y += _zigzag(geometry[i + 1])
            i += 2
            if cmd == 1:  # MoveTo starts a new line
                if len(current) > 1:
                    lines.append(current)
                current = [(x, y)]
            else:  # LineTo
                current.append((x, y))
    if len(current) > 1:
        lines.append(current)
    return lines


def _layer(buf: bytes) -> Layer:
    name, extent = "", 4096
    keys: List[str] = []
    values: List[Any] = []
    raw_features: List[bytes] = []
    for num, _, val in _fields(buf):
        if num == 1:
            name = val.decode("utf-8", "replace")
        elif num == 2:
            raw_features.append(val)
        elif num == 3:
            keys.append(val.decode("utf-8", "replace"))
        elif num == 4:
            values.append(_value(val))
        elif num == 5:
            extent = val
    features = []
    for raw in raw_features:
        tags: List[int] = []
        geom_type, geometry = 0, []
        for num, wire, val in _fields(raw):
            if num == 2:
                tags = _packed(val) if wire == 2 else [val]
            elif num == 3:
                geom_type = val
            elif num == 4:
                geometry = _packed(val)
        if geom_type != 2:  # LINESTRING only
            continue
        props = {keys[tags[j]]: values[tags[j + 1]] for j in range(0, len(tags) - 1, 2)}
        features.append(Feature(props, _lines(geometry)))
    return Layer(name, extent, features)


def decode(data: bytes) -> Dict[str, Layer]:
    """Decodes a (possibly gzip/zlib-compressed) tile into its line layers."""

    if data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
    elif data[:1] == b"\x78":
        try:
            data = zlib.decompress(data)
        except zlib.error:
            pass
    layers: Dict[str, Layer] = {}
    for num, _, val in _fields(data):
        if num == 3:
            layer = _layer(val)
            layers[layer.name] = layer
    return layers
