# SPDX-FileCopyrightText: 2026 Mirror Visuals
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Pack the chunks of a .3ds file. No Blender data here."""

import struct

from .common import NO_PARENT


MAX_SIZE = 0xFFFFFFFF  # Lengths are 32-bit.


class TooLarge(ValueError):
    def __init__(self):
        super().__init__("the file would be larger than 4 GB, which the format cannot hold. "
                         "Export a part of the scene with Selected Only, or lower the detail")


def chunk(cid, *parts):
    if sum(map(len, parts)) + 6 > MAX_SIZE:
        raise TooLarge
    data = b"".join(parts)
    return struct.pack("<HI", cid, len(data) + 6) + data


def text(s):
    return s.encode("cp1252", "replace").replace(b"?", b"_") + b"\0"


def floats(*v):
    return struct.pack("<%df" % len(v), *v)


def ushort(v):
    return struct.pack("<H", v)


def color(cid, rgb):
    return chunk(cid, chunk(0x0011, bytes(min(max(round(x * 255), 0), 255) for x in rgb)))


def percent(cid, v):
    return chunk(cid, chunk(0x0030, struct.pack("<h", min(max(round(v * 100), -32768), 32767))))


def track(cid, *v):
    """A track with one key, at frame 0."""
    return chunk(cid, struct.pack("<HIIIIH", 0, 0, 0, 1, 0, 0), floats(*v))


def node(tag, node_id, name, parent=NO_PARENT, *parts):
    return chunk(tag, chunk(0xB030, ushort(node_id)), chunk(0xB010, text(name), struct.pack("<HHH", 0, 0, parent)), *parts)


def keyframer(nodes):
    # The scene name must not be longer than 8 characters: some programs refuse the whole file.
    return chunk(0xB000, chunk(0xB00A, ushort(5), text("SCENE"), struct.pack("<I", 100)),
                 chunk(0xB008, struct.pack("<II", 0, 100)), chunk(0xB009, struct.pack("<I", 0)), *nodes)


def document(materials, objects, frames):
    editor = chunk(0x3D3D, chunk(0x3D3E, struct.pack("<I", 3)), *materials, chunk(0x0100, floats(1.0)), *objects)
    return chunk(0x4D4D, chunk(0x0002, struct.pack("<I", 3)), editor, frames)
