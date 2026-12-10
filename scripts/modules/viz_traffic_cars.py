# SPDX-FileCopyrightText: 2026 BlenderViz
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""Profiles of the modelled traffic cars, lofted into meshes by _viz_traffic.car_body.

Each car is described by its side view (roof line and bottom line along the length, from the
front), its plan view (half width), its beltline (bottom of the side windows), a cross-section
template, the axles and the light zones. Distances in metres, x measured from the front bumper.
"""

import array

# Cross-section templates, as (fraction, width fraction): the side from the top of the wheel arch to
# the beltline, then the glasshouse from the beltline to the roof.
_SIDE = ((0.0, 0.97), (0.25, 1.0), (0.7, 1.0), (1.0, 0.90))
_GLASS = ((0.0, 0.86), (0.15, 0.805), (0.27, 0.79), (0.43, 0.76), (0.59, 0.745), (0.745, 0.70),
          (0.84, 0.65), (0.90, 0.50), (0.94, 0.30), (1.0, 0.0))

# Zones: (material, x from, x to, z from, z to, |y| / half width from, to).
# 2 headlight, 3 rear light, 4 indicator (left or right by side).

EV_SEDAN = {
    "length": 4.72, "roof": 1.443, "crown": 0.035, "well": 0.30,
    "glass_from": 1.14, "glass_to": 4.15,
    "wheel_radius": 0.3226, "track": 1.584, "tyre_width": 0.235,
    "axles": (0.868, 3.743),
    "mirror_x": 1.28, "mirror_z": 1.0,
    "top": ((0.0, 0.58), (0.04, 0.65), (0.15, 0.70), (0.40, 0.76), (0.80, 0.83), (1.14, 0.94),
            (1.40, 1.10), (1.70, 1.27), (2.00, 1.38), (2.30, 1.43), (2.72, 1.443), (3.10, 1.443),
            (3.50, 1.385), (3.90, 1.25), (4.20, 1.13), (4.45, 1.085), (4.66, 1.07), (4.72, 1.0)),
    "bottom": ((0.0, 0.26), (0.15, 0.20), (0.45, 0.165), (0.9, 0.154), (3.9, 0.154), (4.4, 0.18),
               (4.65, 0.24), (4.72, 0.30)),
    "half_width": ((0.0, 0.20), (0.06, 0.50), (0.18, 0.74), (0.40, 0.87), (0.80, 0.924),
                   (1.10, 0.924), (1.60, 0.905), (2.50, 0.900), (3.30, 0.920), (3.75, 0.924),
                   (4.20, 0.89), (4.50, 0.80), (4.66, 0.60), (4.72, 0.30)),
    "belt": ((0.0, 0.94), (1.14, 0.94), (2.0, 0.965), (3.0, 0.995), (4.15, 1.04), (4.72, 1.04)),
    "side_section": _SIDE, "glass_section": _GLASS,
    "zones": (
        (4, 0.08, 0.30, 0.60, 0.68, 0.90, 1.01),
        (2, 0.04, 0.42, 0.60, 0.71, 0.52, 1.01),
        (4, 4.60, 4.73, 0.76, 0.84, 0.80, 1.01),
        (3, 4.40, 4.73, 0.88, 1.06, 0.45, 1.01),
    ),
}


def _scaled(base, length, width, height, clearance, axles, wheel_radius, track, tyre_width, **extra):
    """A car derived from another: stretched to new outside dimensions."""
    sx = length / base["length"]
    sw = width / 2 / max(w for _, w in base["half_width"])
    sz_top = height / base["roof"]
    dz = clearance - min(z for _, z in base["bottom"])
    d = dict(base)
    d.update(length=length, roof=height, axles=axles, wheel_radius=wheel_radius, track=track,
             tyre_width=tyre_width)
    d["top"] = tuple((x * sx, z * sz_top) for x, z in base["top"])
    d["bottom"] = tuple((x * sx, z + dz) for x, z in base["bottom"])
    d["half_width"] = tuple((x * sx, w * sw) for x, w in base["half_width"])
    d["belt"] = tuple((x * sx, z * sz_top) for x, z in base["belt"])
    d["glass_from"] = base["glass_from"] * sx
    d["glass_to"] = base["glass_to"] * sx
    d["mirror_x"] = base["mirror_x"] * sx
    d["mirror_z"] = base["mirror_z"] * sz_top
    d["zones"] = tuple((m, x0 * sx, x1 * sx, z0 * sz_top, z1 * sz_top, r0, r1)
                       for m, x0, x1, z0, z1, r0, r1 in base["zones"])
    d.update(extra)
    return d


# The crossover: the sedan's shape at crossover size, with a fuller tail (a hatch, not a fastback).
EV_CROSSOVER = _scaled(
    EV_SEDAN, length=4.75, width=1.92, height=1.624, clearance=0.167, axles=(0.874, 3.764),
    wheel_radius=0.356, track=1.636, tyre_width=0.255)
EV_CROSSOVER["top"] = tuple(
    (x, z) for x, z in EV_CROSSOVER["top"] if x < 3.0) + (
    (3.15, 1.624), (3.55, 1.60), (3.95, 1.50), (4.30, 1.36), (4.55, 1.27), (4.70, 1.24), (4.75, 1.15))

MODELS = {"ev sedan": EV_SEDAN, "ev crossover": EV_CROSSOVER}


def build(kind):
    """(co, loop_start, corner_verts, material_index) as arrays, for a modelled car kind."""
    import _viz_traffic
    co, ls, cv, mi = _viz_traffic.car_body(MODELS[kind])
    return array.array('f', co), array.array('i', ls), array.array('i', cv), array.array('i', mi)


def fill_mesh(me, kind):
    """Write a modelled car into an empty mesh, through attributes (the fast path)."""
    co, ls, cv, mi = build(kind)
    nv, nf, nc = len(co) // 3, len(ls), len(cv)
    me.vertices.add(nv)
    me.loops.add(nc)
    me.polygons.add(nf)
    me.attributes["position"].data.foreach_set("vector", co)
    me.attributes[".corner_vert"].data.foreach_set("value", cv)
    me.polygons.foreach_set("loop_start", ls)
    mat = me.attributes.new("material_index", 'INT', 'FACE')
    mat.data.foreach_set("value", mi)
    me.update()
    me.validate(clean_customdata=False)
    me.shade_smooth()
    return me
