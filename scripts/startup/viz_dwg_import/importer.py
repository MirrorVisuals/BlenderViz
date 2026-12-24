# SPDX-License-Identifier: GPL-3.0-or-later
"""Turn an ezdxf document into Blender objects."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from pathlib import Path

import bpy
from mathutils import Color, Matrix, Vector
from mathutils.geometry import delaunay_2d_cdt

import ezdxf
from ezdxf import colors as ezcolors
from ezdxf import path as ezpath
from ezdxf.math import Vec2, Vec3
from ezdxf.math.triangulation import mapbox_earcut_2d
from ezdxf.path import nesting

# --------------------------------------------------------------------------
# constants
# --------------------------------------------------------------------------

#: $INSUNITS code -> length of one drawing unit in metres.
INSUNITS_TO_METRES = {
    0: 0.0,  # unitless
    1: 0.0254, 2: 0.3048, 3: 1609.344, 4: 0.001, 5: 0.01, 6: 1.0, 7: 1000.0,
    8: 2.54e-8, 9: 2.54e-5, 10: 0.9144, 11: 1e-10, 12: 1e-9, 13: 1e-6,
    14: 0.1, 15: 10.0, 16: 100.0, 17: 1e9, 18: 1.495978707e11,
    19: 9.4607304725808e15, 20: 3.0856775814914e16,
}

INSUNITS_NAMES = {
    0: "unitless", 1: "inches", 2: "feet", 3: "miles", 4: "millimetres",
    5: "centimetres", 6: "metres", 7: "kilometres", 8: "microinches",
    9: "mils", 10: "yards", 11: "angstroms", 12: "nanometres", 13: "microns",
    14: "decimetres", 15: "decametres", 16: "hectometres", 17: "gigametres",
    18: "astronomical units", 19: "light years", 20: "parsecs",
}

#: Entities that ezdxf.path.make_path() understands.
PATH_TYPES = frozenset({"LINE", "ARC", "CIRCLE", "ELLIPSE", "SPLINE", "LWPOLYLINE", "HELIX"})
FACE_TYPES = frozenset({"SOLID", "TRACE", "3DFACE"})
HATCH_TYPES = frozenset({"HATCH", "MPOLYGON"})
TEXT_TYPES = frozenset({"TEXT", "MTEXT", "ATTRIB"})
DIM_TYPES = frozenset({"DIMENSION", "ARC_DIMENSION", "LARGE_RADIAL_DIMENSION"})
#: Silently ignored - these carry no geometry we can represent.
IGNORED_TYPES = frozenset({
    "VIEWPORT", "ATTDEF", "SEQEND", "VERTEX", "XLINE", "RAY",
    "ACAD_PROXY_ENTITY", "OLE2FRAME", "IMAGE", "WIPEOUT",
})

MAX_XREF_DEPTH = 4

#: Blocks with coordinates larger than this get an origin of their own.
MAX_LOCAL_COORDINATE = 10000.0

#: Height of the capitals of Blender's own font, at size 1. CAD measures text by it.
CAP_HEIGHT = 0.682
#: CAD's distance between lines, in text heights.
LINE_SPACING = 5.0 / 3.0


#: Hatch outlines with more points than this are filled by Blender's own triangulation: ezdxf's, in
#: Python, can take hours on them.
MAX_EARCUT_POINTS = 400


def _triangulate(paths, max_sagitta: float):
    """Like `ezdxf.path.triangulate`, but fast with detailed outlines."""
    for polygon in nesting.group_paths(ezpath.single_paths(paths)):
        rings = [Vec2.list(p.flattening(max_sagitta, 16)) for p in polygon]
        if sum(map(len, rings)) <= MAX_EARCUT_POINTS:
            yield from mapbox_earcut_2d(rings[0], rings[1:])
        else:
            yield from _triangulate_detailed(rings)


def _triangulate_detailed(rings):
    points: list[Vec2] = []
    edges: list[tuple[int, int]] = []
    for ring in rings:
        if len(ring) > 1 and ring[0].isclose(ring[-1]):
            ring = ring[:-1]
        if len(ring) < 3:
            continue
        first = len(points)
        points.extend(ring)
        edges.extend((i, i + 1) for i in range(first, len(points) - 1))
        edges.append((len(points) - 1, first))
    if not points:
        return
    # Blender's vectors are single precision: work near the origin, and return the original points.
    x0, y0 = min(p.x for p in points), min(p.y for p in points)
    size = max(max(p.x for p in points) - x0, max(p.y for p in points) - y0)
    if size <= 0.0:
        return
    coords = [Vector(((p.x - x0) / size, (p.y - y0) / size)) for p in points]
    # 2: triangles inside the outlines, without the holes.
    verts, _edges, faces, source, _oe, _of = delaunay_2d_cdt(coords, edges, [], 2, 1e-7, True)
    out = [points[ids[0]] if ids else Vec2(v.x * size + x0, v.y * size + y0) for v, ids in zip(verts, source)]
    for face in faces:
        yield tuple(out[i] for i in face)


# --------------------------------------------------------------------------
# settings / stats
# --------------------------------------------------------------------------


@dataclass
class Settings:
    geometry_type: str = "MESH"          # MESH | CURVE
    curve_precision: float = 0.5         # millimetres of the final result
    import_text: bool = True
    import_dimensions: bool = True
    import_hatches: bool = True
    import_points: bool = False
    block_mode: str = "INSTANCE"         # INSTANCE | EXPLODE
    resolve_xrefs: bool = True
    import_paperspace: bool = False
    unit_mode: str = "AUTO"              # AUTO | MANUAL
    manual_unit: str = "4"               # an $INSUNITS code
    global_scale: float = 1.0
    #: ORIGINAL keeps the drawing's own coordinates, RECENTRE moves each file
    #: to the origin, SHARED applies one offset across a whole batch.
    placement: str = "RECENTRE"
    #: Offset in Blender units, reused across files when placement is SHARED.
    shared_offset_world: tuple | None = None
    create_materials: bool = True
    hide_frozen_layers: bool = True


@dataclass
class Stats:
    curves: int = 0
    faces: int = 0
    texts: int = 0
    blocks: int = 0
    inserts: int = 0
    hatches: int = 0
    dimensions: int = 0
    xrefs: int = 0
    objects: int = 0
    skipped: dict = field(default_factory=dict)

    def skip(self, dxftype: str) -> None:
        self.skipped[dxftype] = self.skipped.get(dxftype, 0) + 1

    def summary(self) -> str:
        bits = [
            f"{value} {label}"
            for label, value in (
                ("curves", self.curves), ("faces", self.faces), ("texts", self.texts),
                ("block definitions", self.blocks), ("instances", self.inserts),
                ("hatches", self.hatches), ("dimensions", self.dimensions),
                ("xrefs", self.xrefs),
            )
            if value
        ]
        return ", ".join(bits) if bits else "no importable geometry"


# --------------------------------------------------------------------------
# geometry accumulation
# --------------------------------------------------------------------------


def _close(a, b, eps: float = 1e-9) -> bool:
    return abs(a[0] - b[0]) < eps and abs(a[1] - b[1]) < eps and abs(a[2] - b[2]) < eps


class MeshBucket:
    """Loose wires and faces destined for one mesh datablock."""

    __slots__ = ("verts", "edges", "faces")

    def __init__(self) -> None:
        self.verts: list[tuple[float, float, float]] = []
        self.edges: list[tuple[int, int]] = []
        self.faces: list[tuple[int, ...]] = []

    def __bool__(self) -> bool:
        return bool(self.verts)

    def add_polyline(self, points, closed: bool = False) -> bool:
        points = list(points)
        if len(points) < 2:
            return False
        base = len(self.verts)
        self.verts.extend(points)
        count = len(points)
        self.edges.extend((base + i, base + i + 1) for i in range(count - 1))
        if closed and count > 2 and not _close(points[0], points[-1]):
            self.edges.append((base + count - 1, base))
        return True

    def add_face(self, points) -> bool:
        cleaned: list[tuple[float, float, float]] = []
        for point in points:
            if not cleaned or not _close(cleaned[-1], point):
                cleaned.append(point)
        if len(cleaned) > 2 and _close(cleaned[0], cleaned[-1]):
            cleaned.pop()
        if len(cleaned) < 3:
            return False
        base = len(self.verts)
        self.verts.extend(cleaned)
        self.faces.append(tuple(range(base, base + len(cleaned))))
        return True


class CurveBucket:
    """Bezier sub-paths destined for one curve datablock."""

    __slots__ = ("splines",)

    def __init__(self) -> None:
        # (knots, closed); knot = [co, handle_left, handle_right]
        self.splines: list[tuple[list, bool]] = []

    def __bool__(self) -> bool:
        return bool(self.splines)


class Target:
    """Accumulators for one (layer, colour) pair inside a scope."""

    __slots__ = ("mesh", "curve", "rgb", "layer")

    def __init__(self, rgb, layer) -> None:
        self.mesh = MeshBucket()
        self.curve = CurveBucket()
        self.rgb = rgb
        self.layer = layer


class Scope:
    """A collection plus the accumulators feeding it.

    `world` scopes apply the recentre offset and the unit scale to every
    vertex.  Block scopes do not: their geometry stays in raw drawing units so
    that the instancing matrix can carry scale and placement.

    `inherit` is what the entities of a block take from the insert that shows
    it: its layer, for those on layer 0, and its color, for those colored
    "ByBlock".
    """

    __slots__ = ("collection", "targets", "world", "extra_objects", "inherit", "origin")

    def __init__(self, collection, world: bool, inherit: tuple | None = None) -> None:
        self.inherit = inherit
        # Block scopes: subtracted from their coordinates and put back by the
        # instances, for blocks drawn far from their base point (Blender's
        # coordinates are single precision).
        self.origin: Vec3 | None = None
        self.collection = collection
        self.targets: dict[tuple[str, tuple], Target] = {}
        self.world = world
        self.extra_objects: list[bpy.types.Object] = []


def _scene_linear(rgb) -> tuple:
    """0-255 sRGB -> the working space of the file's color management."""
    return tuple(Color([c / 255.0 for c in rgb]).from_srgb_to_scene_linear())


def _m44_to_matrix(m44) -> Matrix:
    """ezdxf Matrix44 (row vectors) -> mathutils Matrix (column vectors)."""
    return Matrix([list(m44.get_row(i)) for i in range(4)]).transposed()


# --------------------------------------------------------------------------
# importer
# --------------------------------------------------------------------------


class DXFImporter:
    def __init__(self, doc, settings: Settings, name: str, source_dir=None, convert_cb=None):
        self.doc = doc
        self.settings = settings
        self.name = name
        self.source_dir = Path(source_dir) if source_dir else None
        self.convert_cb = convert_cb          # callable(path) -> ezdxf document
        self.stats = Stats()
        self.messages: list[str] = []

        self.scale = 1.0
        self.offset = Vec3(0, 0, 0)
        #: The offset actually applied, in Blender units. None means none was.
        #: The operator hands this to the next file when placement is SHARED.
        self.applied_offset_world: tuple | None = None
        self.sagitta = 0.01

        self._materials: dict[tuple, bpy.types.Material] = {}
        self._layer_collections: dict[tuple, bpy.types.Collection] = {}
        self._block_collections: dict[tuple, bpy.types.Collection | None] = {}
        self._inheriting: dict[str, bool] = {}
        #: Collection name of a block -> the origin of its coordinates.
        self._origins: dict[str, Vec3] = {}
        self._layer_cache: dict[str, tuple] = {}
        self._building: set[str] = set()

        self.root: bpy.types.Collection | None = None
        self.block_root: bpy.types.Collection | None = None

    # -- public ------------------------------------------------------------

    def run(self, context) -> Stats:
        self._resolve_scale(context)
        self._resolve_offset()

        self.root = bpy.data.collections.new(self.name)
        context.scene.collection.children.link(self.root)

        # Record what was applied, so a later import can be lined up with this
        # one by hand and so nothing about the placement is hidden.
        offset = self.applied_offset_world or (0.0, 0.0, 0.0)
        self.root["dwg_offset"] = offset
        self.root["dwg_placement"] = self.settings.placement
        self.root["dwg_unit_scale"] = self.scale

        scope = Scope(self.root, world=True)
        self.process_entities(self.doc.modelspace(), scope, depth=0)

        if self.settings.import_paperspace:
            for layout in self.doc.layouts:
                if layout.name.lower() == "model":
                    continue
                sub = bpy.data.collections.new(f"Layout: {layout.name}")
                self.root.children.link(sub)
                layout_scope = Scope(sub, world=True)
                # Paper has coordinates of its own.
                offset, self.offset = self.offset, Vec3(0, 0, 0)
                self.process_entities(layout, layout_scope, depth=0)
                self.finalize(layout_scope)
                self.offset = offset

        self.finalize(scope)
        self._hide_block_root(context)
        return self.stats

    # -- setup -------------------------------------------------------------

    def _resolve_scale(self, context) -> None:
        settings = self.settings
        if settings.unit_mode == "MANUAL":
            code = int(settings.manual_unit)
        else:
            try:
                code = int(self.doc.header.get("$INSUNITS", 0) or 0)
            except (TypeError, ValueError):
                code = 0

        metres = INSUNITS_TO_METRES.get(code, 0.0)
        if not metres:
            metres = 1.0
            self.messages.append(
                "The drawing does not declare its units, so 1 drawing unit is being "
                "treated as 1 metre. Set the unit manually in the import options if "
                "the result comes in at the wrong size."
            )
        else:
            self.messages.append(f"Drawing units: {INSUNITS_NAMES.get(code, code)}.")

        scene_scale = getattr(context.scene.unit_settings, "scale_length", 1.0) or 1.0
        self.scale = metres * settings.global_scale / scene_scale

        precision_m = max(settings.curve_precision, 1e-4) / 1000.0
        self.sagitta = max(precision_m / max(abs(self.scale), 1e-12), 1e-12)

    def _header_extents(self):
        """Drawing extents from the header, or None if they are unusable.

        Plenty of real drawings carry the "never computed" sentinel
        (+/-1e20) or stale values, so this has to be checked, not trusted.
        """
        try:
            extmin = Vec3(self.doc.header.get("$EXTMIN", (0, 0, 0)))
            extmax = Vec3(self.doc.header.get("$EXTMAX", (0, 0, 0)))
        except Exception:
            return None
        values = (extmin.x, extmin.y, extmax.x, extmax.y)
        if not all(math.isfinite(v) and abs(v) < 1e19 for v in values):
            return None
        if extmax.x < extmin.x or extmax.y < extmin.y:
            return None
        # Left over from another state of the drawing?
        size = max(extmax.x - extmin.x, extmax.y - extmin.y)
        points = self._sample_points()
        outside = sum(
            not (extmin.x - size <= p.x <= extmax.x + size and extmin.y - size <= p.y <= extmax.y + size)
            for p in points
        )
        if outside * 2 > len(points):
            return None
        return extmin, extmax

    def _sample_points(self, count: int = 200) -> list:
        """A point of some of the entities, all over the drawing."""
        entities = list(self.doc.modelspace())
        points = []
        for entity in entities[::max(1, len(entities) // count)]:
            dxf = entity.dxf
            try:
                if entity.dxftype() == "LWPOLYLINE":
                    points.append(Vec3(entity[0][0], entity[0][1]))
                    continue
                for name in ("start", "center", "insert"):
                    if dxf.hasattr(name):
                        points.append(Vec3(dxf.get(name)))
                        break
            except Exception:
                continue
        return points

    def _measured_extents(self):
        """Fall back to measuring the model space itself."""
        try:
            from ezdxf import bbox

            box = bbox.extents(self.doc.modelspace(), fast=True)
        except Exception:
            return None
        if not getattr(box, "has_data", False):
            return None
        extmin, extmax = Vec3(box.extmin), Vec3(box.extmax)
        if not all(math.isfinite(v) for v in (extmin.x, extmin.y, extmax.x, extmax.y)):
            return None
        return extmin, extmax

    def _resolve_offset(self) -> None:
        """Decide how far to shift the drawing before building geometry.

        Three modes:

        ORIGINAL  keep the drawing's own coordinates, wherever they are.
        RECENTRE  move this drawing's own centre to the world origin.
        SHARED    apply one offset to every file in the batch, so drawings
                  that lined up in CAD still line up in Blender.

        The shared offset travels between files in *Blender units*, not drawing
        units, so a batch that mixes millimetre and metre files still aligns.
        """
        mode = self.settings.placement
        if mode == "ORIGINAL":
            return

        if mode == "SHARED" and self.settings.shared_offset_world is not None:
            world = Vec3(self.settings.shared_offset_world)
            scale = self.scale if abs(self.scale) > 1e-12 else 1.0
            self.offset = Vec3(world.x / scale, world.y / scale, world.z / scale)
            self.applied_offset_world = (world.x, world.y, world.z)
            return

        extents = self._header_extents() or self._measured_extents()
        if extents is None:
            return
        extmin, extmax = extents
        centre = (extmin + extmax) * 0.5

        # For a single drawing there is no point shifting one that is already
        # close to the origin.  A shared offset is always adopted, though, or
        # the first file in the batch would silently opt the rest out.
        if mode == "RECENTRE" and centre.magnitude * self.scale < 100.0:
            return

        self.offset = Vec3(centre.x, centre.y, 0.0)
        self.applied_offset_world = (
            self.offset.x * self.scale,
            self.offset.y * self.scale,
            0.0,
        )
        if mode == "RECENTRE":
            self.messages.append(
                f"Moved the drawing {self.offset.magnitude:.0f} drawing units to the origin "
                "to avoid floating point wobble. Use Placement > In Place to keep the "
                "drawing's own coordinates."
            )

    # -- appearance --------------------------------------------------------

    def layer_info(self, layer_name: str):
        cached = self._layer_cache.get(layer_name)
        if cached is not None:
            return cached
        rgb, visible = (255, 255, 255), True
        try:
            layer = self.doc.layers.get(layer_name)
        except Exception:
            layer = None
        if layer is not None:
            try:
                true_color = layer.rgb
            except Exception:
                true_color = None
            if true_color:
                rgb = tuple(int(c) for c in true_color)
            else:
                aci = abs(int(layer.color or 7))
                rgb = tuple(ezcolors.aci2rgb(aci if 0 < aci < 256 else 7))
            try:
                visible = layer.is_on() and not layer.is_frozen()
            except Exception:
                visible = True
        result = (rgb, visible)
        self._layer_cache[layer_name] = result
        return result

    @staticmethod
    def entity_layer(entity, scope: Scope) -> str:
        """The entity's layer. On layer 0 of a block it is the one of the insert."""
        layer = entity.dxf.get("layer", "0") or "0"
        return scope.inherit[0] if layer == "0" and scope.inherit else layer

    def entity_rgb(self, entity, scope: Scope) -> tuple:
        dxf = entity.dxf
        try:
            if dxf.hasattr("true_color"):
                return tuple(int(c) for c in ezcolors.int2rgb(dxf.true_color))
        except Exception:
            pass
        try:
            aci = int(dxf.get("color", 256))
        except Exception:
            aci = 256
        if aci == 0:
            # ByBlock: the color of the insert.
            return scope.inherit[1] if scope.inherit else tuple(ezcolors.aci2rgb(7))
        if not (0 < aci < 256):
            return self.layer_info(self.entity_layer(entity, scope))[0]
        return tuple(ezcolors.aci2rgb(aci))

    def inherit_from(self, entity, scope: Scope) -> tuple:
        """What the contents of a block take from this insert of it."""
        return self.entity_layer(entity, scope), self.entity_rgb(entity, scope)

    def process_contents(self, owner, entities, scope: Scope, depth: int) -> None:
        """Entities that stand for `owner` (an exploded insert, a dimension)."""
        before = scope.inherit
        scope.inherit = self.inherit_from(owner, scope)
        try:
            self.process_entities(entities, scope, depth)
        finally:
            scope.inherit = before

    def material_for(self, rgb):
        if not self.settings.create_materials:
            return None
        existing = self._materials.get(rgb)
        if existing is not None:
            return existing
        mat = bpy.data.materials.new(f"DWG {rgb[0]:02X}{rgb[1]:02X}{rgb[2]:02X}")
        linear = _scene_linear(rgb)
        mat.diffuse_color = (*linear, 1.0)
        if mat.node_tree is None:
            # Blender 5 gives every new material its nodes; `use_nodes` is
            # deprecated and goes away in 6.0, so only touch it if they are missing.
            mat.use_nodes = True
        principled = mat.node_tree.nodes.get("Principled BSDF")
        if principled is not None:
            try:
                principled.inputs["Base Color"].default_value = (*linear, 1.0)
                principled.inputs["Roughness"].default_value = 0.6
            except (KeyError, TypeError):
                pass
        self._materials[rgb] = mat
        return mat

    def scope_collection(self, scope, layer_name: str):
        """Where an object belongs inside a scope.

        World scopes get one collection per layer, which is how CAD users
        expect to navigate a drawing.  Block and xref scopes put everything
        straight into the block's own collection - nesting layer collections
        inside every block just clutters the outliner and makes the top-level
        layer names collide (".001", ".002" and so on).
        """
        if not scope.world:
            return scope.collection
        return self.layer_collection(scope.collection, layer_name)

    def layer_collection(self, parent, layer_name: str):
        key = (parent.name, layer_name)
        collection = self._layer_collections.get(key)
        if collection is not None:
            return collection
        collection = bpy.data.collections.new(layer_name or "0")
        parent.children.link(collection)
        if self.settings.hide_frozen_layers and not self.layer_info(layer_name)[1]:
            collection.hide_viewport = True
            collection.hide_render = True
        self._layer_collections[key] = collection
        return collection

    # -- coordinates -------------------------------------------------------

    def point(self, vec, scope: Scope):
        if not scope.world:
            vec = Vec3(vec)
            origin = scope.origin
            if origin is None:
                # The first point of the block.
                origin = scope.origin = vec if vec.magnitude > MAX_LOCAL_COORDINATE else Vec3(0, 0, 0)
            return (vec.x - origin.x, vec.y - origin.y, vec.z - origin.z)
        scale, offset = self.scale, self.offset
        return (
            (float(vec[0]) - offset.x) * scale,
            (float(vec[1]) - offset.y) * scale,
            (float(vec[2]) - offset.z) * scale,
        )

    def sagitta_for(self, _scope: Scope) -> float:
        # Block geometry is stored unscaled, so it needs the same tolerance in
        # drawing units either way.
        return self.sagitta

    def target_for(self, scope: Scope, entity) -> Target:
        layer = self.entity_layer(entity, scope)
        rgb = self.entity_rgb(entity, scope)
        key = (layer, rgb)
        target = scope.targets.get(key)
        if target is None:
            target = Target(rgb, layer)
            scope.targets[key] = target
        return target

    # -- dispatch ----------------------------------------------------------

    def process_entities(self, entities, scope: Scope, depth: int) -> None:
        settings = self.settings
        for entity in entities:
            try:
                dxftype = entity.dxftype()
            except Exception:
                continue
            try:
                if entity.dxf.get("invisible", 0):
                    continue  # e.g. the other states of a dynamic block
                if not scope.world and self.settings.hide_frozen_layers and \
                        not self.layer_info(self.entity_layer(entity, scope))[1]:
                    continue  # a block has no collection for each layer that could be hidden
                if dxftype in PATH_TYPES:
                    self.add_path_entity(entity, scope)
                elif dxftype == "POLYLINE":
                    self.add_polyline(entity, scope)
                elif dxftype in FACE_TYPES:
                    self.add_face_entity(entity, scope)
                elif dxftype == "MESH":
                    self.add_mesh_entity(entity, scope)
                elif dxftype in HATCH_TYPES:
                    if settings.import_hatches:
                        self.add_hatch(entity, scope)
                    else:
                        self.stats.skip(dxftype)
                elif dxftype in TEXT_TYPES:
                    if settings.import_text:
                        self.add_text(entity, scope)
                    else:
                        self.stats.skip(dxftype)
                elif dxftype in DIM_TYPES:
                    if settings.import_dimensions:
                        self.add_dimension(entity, scope, depth)
                    else:
                        self.stats.skip(dxftype)
                elif dxftype in ("LEADER", "MULTILEADER", "MLEADER"):
                    if settings.import_dimensions:
                        self.add_virtual(entity, scope, depth)
                    else:
                        self.stats.skip(dxftype)
                elif dxftype == "INSERT":
                    self.add_insert(entity, scope, depth)
                elif dxftype == "POINT":
                    if settings.import_points:
                        target = self.target_for(scope, entity)
                        target.mesh.verts.append(self.point(entity.dxf.location, scope))
                    else:
                        self.stats.skip(dxftype)
                elif dxftype in IGNORED_TYPES:
                    self.stats.skip(dxftype)
                else:
                    self.stats.skip(dxftype)
            except Exception as exc:  # one bad entity must not kill the import
                self.stats.skip(f"{dxftype} (error: {type(exc).__name__})")

    # -- geometry builders -------------------------------------------------

    def _emit_path(self, path, target: Target, world: Scope) -> None:
        if self.settings.geometry_type == "CURVE":
            for sub in path.sub_paths() if path.has_sub_paths else [path]:
                knots, closed = self._path_to_bezier(sub, world)
                if len(knots) >= 2:
                    target.curve.splines.append((knots, closed))
                    self.stats.curves += 1
            return
        sagitta = self.sagitta_for(world)
        for sub in path.sub_paths() if path.has_sub_paths else [path]:
            points = [self.point(v, world) for v in sub.flattening(sagitta, segments=4)]
            if target.mesh.add_polyline(points, closed=sub.is_closed):
                self.stats.curves += 1

    def _path_to_bezier(self, path, world: Scope):
        """Convert an ezdxf Path into Blender bezier knots."""
        pt = self.point
        start = pt(path.start, world)
        knots = [[start, list(start), list(start)]]
        for cmd in path.commands():
            ctype = cmd.type
            end = pt(cmd.end, world)
            if ctype == ezpath.Command.LINE_TO:
                knots[-1][2] = list(knots[-1][0])
                knots.append([end, list(end), list(end)])
            elif ctype == ezpath.Command.CURVE4_TO:
                knots[-1][2] = list(pt(cmd.ctrl1, world))
                knots.append([end, list(pt(cmd.ctrl2, world)), list(end)])
            elif ctype == ezpath.Command.CURVE3_TO:
                # elevate the quadratic to a cubic
                p0 = knots[-1][0]
                ctrl = pt(cmd.ctrl, world)
                c1 = [p0[i] + (2.0 / 3.0) * (ctrl[i] - p0[i]) for i in range(3)]
                c2 = [end[i] + (2.0 / 3.0) * (ctrl[i] - end[i]) for i in range(3)]
                knots[-1][2] = c1
                knots.append([end, c2, list(end)])
            elif ctype == ezpath.Command.MOVE_TO:
                knots.append([end, list(end), list(end)])

        closed = len(knots) > 2 and _close(knots[0][0], knots[-1][0])
        if closed:
            last = knots.pop()
            knots[0][1] = last[1]
        return knots, closed

    def add_path_entity(self, entity, scope: Scope) -> None:
        target = self.target_for(scope, entity)
        # Fast paths that skip the generic machinery entirely.
        dxftype = entity.dxftype()
        if dxftype == "LINE":
            start = self.point(entity.dxf.start, scope)
            end = self.point(entity.dxf.end, scope)
            if self.settings.geometry_type == "MESH":
                if target.mesh.add_polyline((start, end)):
                    self.stats.curves += 1
                return
        try:
            path = ezpath.make_path(entity)
        except (TypeError, ValueError):
            self.stats.skip(dxftype)
            return
        self._emit_path(path, target, scope)

    def add_polyline(self, entity, scope: Scope) -> None:
        target = self.target_for(scope, entity)
        world = scope
        if entity.is_poly_face_mesh or entity.is_polygon_mesh:
            added = 0
            try:
                for face in entity.faces():
                    points = [self.point(v.dxf.location, world) for v in face[:-1]] \
                        if hasattr(face, "__getitem__") else []
                    if len(points) >= 3 and target.mesh.add_face(points):
                        added += 1
            except Exception:
                added = 0
            if added:
                self.stats.faces += added
                return
            # fall through to wireframe if faces() gave us nothing
        try:
            path = ezpath.make_path(entity)
        except (TypeError, ValueError):
            points = [self.point(v.dxf.location, world) for v in entity.vertices]
            if target.mesh.add_polyline(points, closed=entity.is_closed):
                self.stats.curves += 1
            return
        self._emit_path(path, target, world)

    def add_face_entity(self, entity, scope: Scope) -> None:
        target = self.target_for(scope, entity)
        world = scope
        dxftype = entity.dxftype()
        dxf = entity.dxf
        corners = []
        if dxftype == "3DFACE":
            names = ("vtx0", "vtx1", "vtx2", "vtx3")
            corners = [dxf.get(n) for n in names if dxf.hasattr(n)]
        else:
            # SOLID / TRACE store the last two corners swapped
            ocs = entity.ocs()
            raw = [dxf.get(n) for n in ("vtx0", "vtx1", "vtx2", "vtx3") if dxf.hasattr(n)]
            if len(raw) == 4:
                raw = [raw[0], raw[1], raw[3], raw[2]]
            corners = [ocs.to_wcs(Vec3(v)) for v in raw]
        points = [self.point(v, world) for v in corners if v is not None]
        if target.mesh.add_face(points):
            self.stats.faces += 1

    def add_mesh_entity(self, entity, scope: Scope) -> None:
        target = self.target_for(scope, entity)
        world = scope
        try:
            vertices = list(entity.vertices)
            faces = list(entity.faces)
        except Exception:
            self.stats.skip("MESH")
            return
        added = 0
        for face in faces:
            points = [self.point(vertices[i], world) for i in face]
            if target.mesh.add_face(points):
                added += 1
        self.stats.faces += added

    def add_hatch(self, entity, scope: Scope) -> None:
        target = self.target_for(scope, entity)
        world = scope
        try:
            paths = list(ezpath.from_hatch_ocs(entity))
        except Exception:
            paths = []
        if not paths:
            return
        ocs = entity.ocs()
        elevation = paths[0].start.z
        added = 0
        try:
            triangles = _triangulate(paths, self.sagitta_for(world))
        except Exception:
            triangles = []
        for triangle in triangles:
            points = [
                self.point(ocs.to_wcs(Vec3(p.x, p.y, elevation)), world)
                for p in triangle
            ]
            if target.mesh.add_face(points):
                added += 1
        if added:
            self.stats.hatches += 1
            self.stats.faces += added

    # -- text --------------------------------------------------------------

    def add_text(self, entity, scope: Scope) -> None:
        dxftype = entity.dxftype()
        if dxftype == "MTEXT":
            body = entity.plain_text(split=False)
            height = float(entity.dxf.get("char_height", 1.0) or 1.0)
            end = None
            insert = Vec3(entity.dxf.get("insert", (0, 0, 0)))
            z_axis = Vec3(entity.dxf.get("extrusion", (0, 0, 1))).normalize()
            x_axis = Vec3(entity.get_text_direction())
            attachment = int(entity.dxf.get("attachment_point", 1) or 1)
            align_x = ("LEFT", "CENTER", "RIGHT")[(attachment - 1) % 3]
            align_y = ("TOP", "CENTER", "BOTTOM")[(attachment - 1) // 3]
        else:
            body = entity.plain_text() if hasattr(entity, "plain_text") else str(entity.dxf.get("text", ""))
            end = None
            height = float(entity.dxf.get("height", 1.0) or 1.0)
            rotation = float(entity.dxf.get("rotation", 0.0) or 0.0)
            insert, align_x, align_y, end = self._text_placement(entity)
            if end is not None:
                rotation = (end - insert).angle_deg
            z_axis = Vec3(entity.dxf.get("extrusion", (0, 0, 1))).normalize()
            x_axis = entity.ocs().to_wcs(Vec3.from_deg_angle(rotation))
        body = (body or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        if not body:
            return

        ocs = entity.ocs()
        world_insert = ocs.to_wcs(insert)

        curve = bpy.data.curves.new(name=body[:32] or "Text", type="FONT")
        curve.body = body
        curve.size = (height if height > 1e-9 else 1.0) / CAP_HEIGHT
        curve.align_x = align_x
        curve.align_y = align_y
        try:
            oblique = float(entity.dxf.get("oblique", 0.0) or 0.0)
            if oblique:
                curve.shear = max(-1.0, min(1.0, math.tan(math.radians(oblique))))
            width_factor = float(entity.dxf.get("width", 1.0) or 1.0)
        except Exception:
            width_factor = 1.0

        if dxftype == "MTEXT":
            curve.space_line = LINE_SPACING * CAP_HEIGHT * float(entity.dxf.get("line_spacing_factor", 1.0) or 1.0)
            # The lines break at the text's own width.
            box_width = float(entity.dxf.get("width", 0.0) or 0.0)
            if box_width > height:
                box = curve.text_boxes[0]
                box.width = box_width
                box.x = {"LEFT": 0.0, "CENTER": -0.5, "RIGHT": -1.0}[align_x] * box_width
            width_factor = 1.0

        obj = bpy.data.objects.new(body[:48] or "Text", curve)
        scale = self.scale if scope.world else 1.0
        location = self.point(world_insert, scope)
        height_factor = 1.0
        if end is not None:
            # From the first point to the second.
            text_width = max((v.co.x for v in obj.to_mesh().vertices), default=0.0)
            obj.to_mesh_clear()
            if text_width > 1e-9:
                width_factor = insert.distance(end) / text_width
                if entity.get_align_enum().name == "ALIGNED":
                    height_factor = width_factor
        if dxftype != "MTEXT":
            flags = int(entity.dxf.get("text_generation_flag", 0) or 0)
            if flags & 2:       # backwards
                width_factor = -width_factor
            if flags & 4:       # upside down
                height_factor = -height_factor
        x_axis = (x_axis - z_axis * z_axis.dot(x_axis)).normalize()
        y_axis = z_axis.cross(x_axis)
        axes = Matrix((x_axis.xyz, y_axis.xyz, z_axis.xyz)).transposed()
        matrix = (
            Matrix.Translation(location)
            @ axes.to_4x4()
            @ Matrix.Diagonal((scale * width_factor, scale * height_factor, scale, 1.0))
        )
        obj.matrix_world = matrix

        material = self.material_for(self.entity_rgb(entity, scope))
        if material is not None:
            obj.data.materials.append(material)
        obj.color = (*_scene_linear(self.entity_rgb(entity, scope)), 1.0)

        collection = self.scope_collection(scope, self.entity_layer(entity, scope))
        collection.objects.link(obj)
        scope.extra_objects.append(obj)
        self.stats.texts += 1
        self.stats.objects += 1

    @staticmethod
    def _text_placement(entity):
        """Return (insert_point, align_x, align_y, end_point or None) in OCS for TEXT/ATTRIB."""
        try:
            align, p1, p2 = entity.get_placement()
            name = align.name  # e.g. LEFT, MIDDLE_CENTER, BOTTOM_RIGHT
        except Exception:
            return Vec3(entity.dxf.get("insert", (0, 0, 0))), "LEFT", "BOTTOM_BASELINE", None

        if name in ("ALIGNED", "FIT") and p2 is not None:
            return Vec3(p1), "LEFT", "BOTTOM_BASELINE", Vec3(p2)
        if name == "MIDDLE":
            return Vec3(p1), "CENTER", "CENTER", None
        if "_" in name:
            vertical, horizontal = name.split("_", 1)
        else:
            vertical, horizontal = "BASELINE", name
        align_x = {"LEFT": "LEFT", "CENTER": "CENTER", "RIGHT": "RIGHT"}.get(horizontal, "LEFT")
        align_y = {
            "TOP": "TOP", "MIDDLE": "CENTER", "BOTTOM": "BOTTOM",
            "BASELINE": "BOTTOM_BASELINE",
        }.get(vertical, "BOTTOM_BASELINE")
        return Vec3(p1), align_x, align_y, None

    # -- dimensions & leaders ---------------------------------------------

    def add_dimension(self, entity, scope: Scope, depth: int) -> None:
        block = None
        try:
            block = entity.get_geometry_block()
        except Exception:
            block = None
        if block is None:
            self.add_virtual(entity, scope, depth)
            return
        before = self.stats.objects
        self.process_contents(entity, block, scope, depth + 1)
        self.stats.dimensions += 1
        _ = before

    def add_virtual(self, entity, scope: Scope, depth: int) -> None:
        try:
            virtual = list(entity.virtual_entities())
        except Exception:
            self.stats.skip(entity.dxftype())
            return
        self.process_contents(entity, virtual, scope, depth + 1)
        self.stats.dimensions += 1

    # -- blocks ------------------------------------------------------------

    def add_insert(self, entity, scope: Scope, depth: int) -> None:
        name = entity.dxf.get("name", "")
        if entity.mcount > 1:
            # Rows and columns of the block: one insert for each.
            for index, single in enumerate(entity.multi_insert()):
                self.add_insert(single, scope, depth)
            return
        if self.settings.block_mode == "EXPLODE" or depth >= MAX_XREF_DEPTH:
            try:
                self.process_contents(entity, entity.virtual_entities(), scope, depth + 1)
            except Exception:
                self.stats.skip("INSERT")
            if self.settings.import_text:
                self._insert_attribs(entity, scope)
            return

        block_collection = self.block_collection(name, depth, self.inherit_from(entity, scope))
        if block_collection is None:
            # nothing to instance (empty or unresolvable block)
            if self.settings.import_text:
                self._insert_attribs(entity, scope)
            return

        empty = bpy.data.objects.new(f"{name}", None)
        empty.instance_type = "COLLECTION"
        empty.instance_collection = block_collection
        empty.empty_display_size = 0.0

        # The place in double precision, only the axes in Blender's matrices.
        origin = self._origins.get(block_collection.name, Vec3(0, 0, 0))
        try:
            m44 = entity.matrix44()
            local = _m44_to_matrix(m44).to_3x3()
            place = m44.transform(origin)
        except Exception:
            local = Matrix.Identity(3)
            place = Vec3(entity.dxf.get("insert", (0, 0, 0))) + origin
        if scope.world:
            local = local * self.scale
        empty.matrix_world = Matrix.Translation(self.point(place, scope)) @ local.to_4x4()

        collection = self.scope_collection(scope, self.entity_layer(entity, scope))
        collection.objects.link(empty)
        scope.extra_objects.append(empty)
        self.stats.inserts += 1
        self.stats.objects += 1

        if self.settings.import_text:
            self._insert_attribs(entity, scope)

    def _insert_attribs(self, entity, scope: Scope) -> None:
        try:
            attribs = list(entity.attribs)
        except Exception:
            return
        for attrib in attribs:
            try:
                if attrib.is_invisible or attrib.dxf.get("invisible", 0):
                    continue
                self.add_text(attrib, scope)
            except Exception:
                self.stats.skip("ATTRIB")

    def block_collection(self, name: str, depth: int, inherit: tuple):
        # Another copy for inserts that give its contents other colors.
        key = (name, inherit if self._block_inherits(name) else None)
        if key in self._block_collections:
            return self._block_collections[key]
        if name in self._building:      # circular reference guard
            return None
        self._building.add(name)
        try:
            collection = self._build_block(name, depth, key[1])
        finally:
            self._building.discard(name)
        self._block_collections[key] = collection
        return collection

    def _block_inherits(self, name: str) -> bool:
        """Does something in the block take the layer or the color of its inserts?"""
        cached = self._inheriting.get(name)
        if cached is None:
            cached = False
            try:
                block = self.doc.blocks.get(name)
                if block is not None and not block.block_record.is_xref:
                    cached = any(
                        (entity.dxf.get("layer", "0") or "0") == "0" or entity.dxf.get("color", 256) == 0
                        for entity in block
                    )
            except Exception:
                cached = False
            self._inheriting[name] = cached
        return cached

    def _build_block(self, name: str, depth: int, inherit: tuple | None):
        try:
            block = self.doc.blocks.get(name)
        except Exception:
            block = None
        if block is None:
            return None

        is_xref = False
        try:
            is_xref = bool(block.block_record.is_xref)
        except Exception:
            is_xref = False

        entities = list(block)
        if is_xref and self.settings.resolve_xrefs and depth < MAX_XREF_DEPTH:
            resolved = self._load_xref(block, name, depth)
            if resolved is not None:
                return resolved
        if not entities:
            return None

        collection = bpy.data.collections.new(f"Block: {name}")
        self._block_container().children.link(collection)
        scope = Scope(collection, world=False, inherit=inherit)
        self.process_entities(entities, scope, depth + 1)
        self.finalize(scope)
        self._origins[collection.name] = scope.origin or Vec3(0, 0, 0)
        if not collection.objects and not collection.children:
            # nothing came out of it
            self._block_container().children.unlink(collection)
            bpy.data.collections.remove(collection)
            return None
        self.stats.blocks += 1
        return collection

    def _load_xref(self, block, name: str, depth: int):
        """Convert and import an externally referenced drawing."""
        if self.convert_cb is None or self.source_dir is None:
            self.messages.append(f"Xref '{name}' could not be resolved (no source folder).")
            return None
        raw_path = ""
        try:
            raw_path = str(block.block.dxf.get("xref_path", "") or "")
        except Exception:
            raw_path = ""
        if not raw_path:
            return None

        candidate = self._find_xref_file(raw_path)
        if candidate is None:
            self.messages.append(
                f"Xref '{name}' points at '{raw_path}', which is not next to the drawing - skipped."
            )
            return None

        try:
            xref_doc = self.convert_cb(candidate)
        except Exception as exc:
            self.messages.append(f"Xref '{candidate.name}' failed to convert: {exc}")
            return None

        collection = bpy.data.collections.new(f"Xref: {candidate.stem}")
        self._block_container().children.link(collection)

        sub = DXFImporter(
            xref_doc, self.settings, candidate.stem,
            source_dir=candidate.parent, convert_cb=self.convert_cb,
        )
        # An xref lives in the host drawing's coordinate system and units.
        sub.scale = 1.0
        sub.offset = Vec3(0, 0, 0)
        sub.sagitta = self.sagitta
        sub.root = collection
        sub.block_root = self.block_root
        sub._materials = self._materials
        scope = Scope(collection, world=False)
        sub.process_entities(xref_doc.modelspace(), scope, depth + 1)
        sub.finalize(scope)
        self._origins[collection.name] = scope.origin or Vec3(0, 0, 0)
        self.messages.extend(sub.messages)
        self.stats.xrefs += 1
        self.stats.objects += sub.stats.objects
        self.stats.curves += sub.stats.curves
        self.stats.faces += sub.stats.faces
        self.stats.texts += sub.stats.texts

        if not collection.objects and not collection.children:
            self._block_container().children.unlink(collection)
            bpy.data.collections.remove(collection)
            return None
        return collection

    def _find_xref_file(self, raw_path: str):
        raw = raw_path.replace("\\", "/")
        stem = Path(raw).name
        if not stem:
            return None
        candidates = []
        direct = Path(raw)
        if direct.is_absolute():
            candidates.append(direct)
        if self.source_dir is not None:
            candidates.append(self.source_dir / stem)
            candidates.append(self.source_dir / raw)
            candidates.append(self.source_dir / "Xrefs" / stem)
            candidates.append(self.source_dir / "xref" / stem)
        for candidate in candidates:
            try:
                if candidate.is_file():
                    return candidate
                for suffix in (".dwg", ".DWG", ".dxf", ".DXF"):
                    alt = candidate.with_suffix(suffix)
                    if alt.is_file():
                        return alt
            except OSError:
                continue
        return None

    def _block_container(self):
        if self.block_root is None:
            self.block_root = bpy.data.collections.new(f"{self.name} Blocks")
            (self.root or bpy.context.scene.collection).children.link(self.block_root)
        return self.block_root

    def _hide_block_root(self, context) -> None:
        """Keep block definitions out of the viewport; instances still show."""
        if self.block_root is None:
            return
        self.block_root.hide_render = True
        layer_collection = _find_layer_collection(context.view_layer.layer_collection, self.block_root)
        if layer_collection is not None:
            layer_collection.exclude = True

    # -- object creation ---------------------------------------------------

    def finalize(self, scope: Scope) -> None:
        for (layer, rgb), target in scope.targets.items():
            material = self.material_for(rgb)
            colour = (*_scene_linear(rgb), 1.0)
            collection = self.scope_collection(scope, layer)

            if target.mesh:
                mesh = bpy.data.meshes.new(f"{layer}")
                mesh.from_pydata(target.mesh.verts, target.mesh.edges, target.mesh.faces)
                mesh.validate(verbose=False)
                mesh.update()
                obj = bpy.data.objects.new(f"{layer}", mesh)
                if material is not None:
                    mesh.materials.append(material)
                obj.color = colour
                collection.objects.link(obj)
                self.stats.objects += 1

            if target.curve:
                curve = bpy.data.curves.new(f"{layer}", type="CURVE")
                curve.dimensions = "3D"
                for knots, closed in target.curve.splines:
                    spline = curve.splines.new("BEZIER")
                    spline.bezier_points.add(len(knots) - 1)
                    for point, (co, handle_left, handle_right) in zip(spline.bezier_points, knots):
                        point.co = co
                        point.handle_left = handle_left
                        point.handle_right = handle_right
                        point.handle_left_type = "FREE"
                        point.handle_right_type = "FREE"
                    spline.use_cyclic_u = closed
                obj = bpy.data.objects.new(f"{layer}", curve)
                if material is not None:
                    curve.materials.append(material)
                obj.color = colour
                collection.objects.link(obj)
                self.stats.objects += 1


def _find_layer_collection(root, collection):
    if root.collection == collection:
        return root
    for child in root.children:
        found = _find_layer_collection(child, collection)
        if found is not None:
            return found
    return None
