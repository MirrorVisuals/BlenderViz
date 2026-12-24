# SPDX-FileCopyrightText: 2026 Mirror Visuals
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Shared by import and export: units, colors and node placement."""

import math
import unicodedata

from mathutils import Matrix, Quaternion, Vector

UNIT_METRES = {
    'METERS': 1.0, 'CENTIMETERS': 0.01, 'MILLIMETERS': 0.001, 'INCHES': 0.0254, 'FEET': 0.3048,
}

DUMMY = "$$$DUMMY"
NO_PARENT = 0xFFFF


def unit_scale(units, scene_length):
    """Blender units per file unit. ``scene_length`` is the scene's Unit Scale (or 1)."""
    return UNIT_METRES[units] / (scene_length if scene_length and scene_length > 0 else 1.0)


def to_linear(c):
    return tuple(x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4 for x in c)


def to_srgb(c):
    c = [min(max(x, 0.0), 1.0) for x in c]
    return tuple(x * 12.92 if x <= 0.0031308 else 1.055 * x ** (1 / 2.4) - 0.055 for x in c)


def rigid(m):
    """Location and rotation of a matrix, without scale, mirroring and skew."""
    rot = m.to_3x3()
    if abs(rot.determinant()) < 1e-20:
        return Matrix.Translation(m.translation)
    if rot.determinant() < 0:
        rot = rot * -1.0
    return Matrix.LocRotScale(m.translation, rot.normalized().to_quaternion(), None)


# The format turns the other way round an axis than Blender does.

def rotation_from_track(rot):
    axis = Vector(rot[1:])
    return Quaternion(axis, -rot[0]) if axis.length > 1e-9 else Quaternion()


def rotation_to_track(quat):
    axis, angle = quat.normalized().to_axis_angle()
    return (0.0, 0.0, 0.0, 1.0) if abs(angle) < 1e-9 else (-angle, *axis)


def aim(location, target, roll):
    """Matrix of a camera or spot light that looks from location to target.

    The roll is in degrees, and turns the other way round than in Blender.
    """
    direction = Vector(target) - Vector(location)
    if direction.length < 1e-9:
        direction = Vector((0.0, 0.0, -1.0))
    rot = direction.to_track_quat('-Z', 'Y') @ Quaternion((0.0, 0.0, 1.0), math.radians(-roll))
    return Matrix.LocRotScale(Vector(location), rot, None)


# The format stores Western European letters only. Greek and Cyrillic are spelled out.
_LETTERS = dict(zip("αβγδεζηθικλμνξοπρσςτυφχψω", (
    "a", "v", "g", "d", "e", "z", "i", "th", "i", "k", "l", "m", "n", "x", "o", "p", "r", "s", "s", "t", "y", "f",
    "ch", "ps", "o")))
_LETTERS.update(zip("абвгдежзийклмнопрстуфхцчшщъыьэюя", (
    "a", "b", "v", "g", "d", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s", "t", "u", "f", "kh",
    "ts", "ch", "sh", "sch", "", "y", "", "e", "yu", "ya")))


def western(name):
    """The name in letters the format can store."""
    out = []
    for c in unicodedata.normalize("NFC", name):
        try:
            c.encode("cp1252")
        except UnicodeEncodeError:
            plain = unicodedata.normalize("NFD", c)[0]
            new = _LETTERS.get(plain.lower())
            if new is None:
                new = plain if plain.isascii() else "_"
            c = new.capitalize() if plain != plain.lower() else new
        out.append(c)
    return "".join(out).replace("\0", "")
