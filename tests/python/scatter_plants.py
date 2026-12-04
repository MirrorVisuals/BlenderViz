# SPDX-FileCopyrightText: 2026 BlenderViz
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""Loads real plants from a plant library .blend (assets) for the scatter stress test and renders."""

import bpy

LIBRARIES = [
    r"D:\Blender_Add-ons\GeoScatter\ASSETS-plant_library_for_b3.3+(cycles and eevee render)\geoscatter_plantlibrary.blend",
    r"D:\Blender_Add-ons\GeoScatter\Spring_grass_set_#1_asset manager\Spring_grass_set_#1\Spring grass set 1.blend",
]
KINDS = {
    "tree": ("tree", "pine", "oak", "birch", "maple", "palm", "beech", "spruce", "fir", "willow", "acer"),
    "bush": ("bush", "shrub", "hedge", "boxwood", "buxus", "laurel", "hydrangea"),
    "grass": ("grass", "lawn", "clump", "weed", "clover"),
    "flower": ("flower", "daisy", "tulip", "lavender", "fern", "rose", "poppy", "dandelion", "lupin"),
    "rock": ("rock", "stone", "pebble", "boulder"),
}


def load_plants(per_kind=3, log=print):
    """{kind: [objects]}: up to `per_kind` plants of each kind, appended (not in the view layer)."""
    import os
    chosen = {}
    coll = bpy.data.collections.get("Plant Library") or bpy.data.collections.new("Plant Library")
    for lib in LIBRARIES:
        if not os.path.exists(lib):
            log("plant library missing:", lib)
            continue
        with bpy.data.libraries.load(lib, assets_only=True) as (src, _dst):
            names = list(src.objects)
        if not names:
            with bpy.data.libraries.load(lib) as (src, _dst):
                names = list(src.objects)
        want = []
        for kind, keys in KINDS.items():
            have = len(chosen.get(kind, []))
            hits = [n for n in names if any(k in n.lower() for k in keys)
                    and not any(x in n.lower() for x in ("lod", "proxy", "low"))]
            for n in hits[:max(per_kind - have, 0)]:
                want.append((kind, n))
        if not want:
            continue
        with bpy.data.libraries.load(lib) as (_src, dst):
            dst.objects = [n for _k, n in want]
        for (kind, name), ob in zip(want, dst.objects):
            if ob is None:
                continue
            if ob.name not in coll.objects:
                coll.objects.link(ob)
            ob.location = (0.0, 0.0, 0.0)
            chosen.setdefault(kind, []).append(ob)
            faces = len(ob.data.polygons) if ob.type == 'MESH' else 0
            log("plant %-6s %-40s %s %d faces" % (kind, ob.name, ob.type, faces))
    # The library objects are only instanced: keep them out of the view and the render.
    if coll.name not in bpy.context.scene.collection.children:
        bpy.context.scene.collection.children.link(coll)
    coll.hide_viewport = True
    coll.hide_render = True
    return chosen


def load_named(groups, log=print):
    """{kind: [objects]} for {kind: [asset names]}, from whichever library has them."""
    import os
    coll = bpy.data.collections.get("Plant Library") or bpy.data.collections.new("Plant Library")
    chosen = {}
    for lib in LIBRARIES:
        if not os.path.exists(lib):
            continue
        with bpy.data.libraries.load(lib, assets_only=True) as (src, _dst):
            have = set(src.objects)
        want = [(k, n) for k, names in groups.items() for n in names
                if n in have and bpy.data.objects.get(n) is None]
        if not want:
            continue
        with bpy.data.libraries.load(lib) as (_src, dst):
            dst.objects = [n for _k, n in want]
        for (kind, name), ob in zip(want, dst.objects):
            if ob is None:
                continue
            coll.objects.link(ob)
            ob.location = (0.0, 0.0, 0.0)
            chosen.setdefault(kind, []).append(ob)
            log("plant %-6s %-40s %d faces, %.1f m tall" % (
                kind, ob.name, len(ob.data.polygons) if ob.type == 'MESH' else 0, ob.dimensions.z))
    if coll.name not in bpy.context.scene.collection.children:
        bpy.context.scene.collection.children.link(coll)
    coll.hide_viewport = True
    coll.hide_render = True
    return chosen
