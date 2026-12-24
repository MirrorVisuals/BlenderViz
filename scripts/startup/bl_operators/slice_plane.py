# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""
Slice Plane, as in other DCCs.

A Plane empty (Add > Empty > Plane, or the Add Slice Plane tool in Object Mode) is a helper for
an infinite plane. In Edit Mode, Mesh > Slice cuts the selected geometry of every object in Edit
Mode with it. The empty's location is a point on the plane and its local Z axis (the line drawn
from its center) is the plane's normal: "Above" is the side the line points to.

The planes used are the selected Plane empties, or every visible Plane empty when none is
selected. The plane is infinite: the size of the empty is only for display.
"""

import bpy
import bmesh
from bpy.types import Operator
from bpy.props import BoolProperty, EnumProperty, FloatProperty

# Temporary layer that marks the geometry to cut, so that a second plane cuts the pieces that the
# first plane made from the selection (they are not all selected after a cut).
LAYER_NAME = "__slice_plane_region"


def is_slice_plane(ob):
    return ob.type == 'EMPTY' and ob.empty_display_type == 'PLANE'


def slice_planes(context):
    """The Plane empties to cut with, as (name, world point, world normal)."""
    planes = [ob for ob in context.selected_objects if is_slice_plane(ob)]
    if not planes:
        planes = [ob for ob in context.visible_objects if is_slice_plane(ob)]
    result = []
    for ob in sorted(planes, key=lambda ob: ob.name):
        matrix = ob.matrix_world
        normal = matrix.to_3x3().col[2]
        if normal.length < 1e-8:
            continue
        result.append((ob.name, matrix.translation.copy(), normal.normalized()))
    return result


def _region_layers(bm):
    return (
        bm.verts.layers.int.get(LAYER_NAME) or bm.verts.layers.int.new(LAYER_NAME),
        bm.edges.layers.int.get(LAYER_NAME) or bm.edges.layers.int.new(LAYER_NAME),
        bm.faces.layers.int.get(LAYER_NAME) or bm.faces.layers.int.new(LAYER_NAME),
    )


def _remove_region_layers(bm):
    for seq in (bm.verts, bm.edges, bm.faces):
        layer = seq.layers.int.get(LAYER_NAME)
        if layer is not None:
            seq.layers.int.remove(layer)


def _connected_loops(edges):
    """The edges in connected groups: usually one closed loop each."""
    edges_of_vert = {}
    for edge in edges:
        for vert in edge.verts:
            edges_of_vert.setdefault(vert, []).append(edge)
    loops = []
    done = set()
    for start in edges:
        if start in done:
            continue
        done.add(start)
        loop = [start]
        for edge in loop:  # Grows while walking.
            for vert in edge.verts:
                for other in edges_of_vert[vert]:
                    if other not in done:
                        done.add(other)
                        loop.append(other)
        loops.append(loop)
    return loops


class _CutLoop:
    """A loop of cut edges, in the 2D space of the plane."""

    def __init__(self, edges, axis_x, axis_y, origin):
        def flat(vert):
            co = vert.co - origin
            return (co.dot(axis_x), co.dot(axis_y))
        self.edges = edges
        self.segments = [(flat(e.verts[0]), flat(e.verts[1])) for e in edges]
        points = [p for segment in self.segments for p in segment]
        self.points = list(dict.fromkeys(points))
        self.min = (min(p[0] for p in points), min(p[1] for p in points))
        self.max = (max(p[0] for p in points), max(p[1] for p in points))
        self.eps = 1e-5 * max(self.max[0] - self.min[0], self.max[1] - self.min[1])

    def overlaps(self, other):
        """The bounds overlap or touch."""
        eps = max(self.eps, other.eps)
        return all(self.min[i] <= other.max[i] + eps and other.min[i] <= self.max[i] + eps for i in (0, 1))

    def locate(self, point):
        """1 inside, 0 on the loop, -1 outside."""
        x, y = point
        inside = False
        for (ax, ay), (bx, by) in self.segments:
            dx, dy = bx - ax, by - ay
            length_2 = dx * dx + dy * dy
            t = ((x - ax) * dx + (y - ay) * dy) / length_2 if length_2 > 0.0 else 0.0
            t = min(max(t, 0.0), 1.0)
            if (ax + dx * t - x) ** 2 + (ay + dy * t - y) ** 2 <= self.eps * self.eps:
                return 0
            if (ay > y) != (by > y) and x < ax + dx * (y - ay) / dy:
                inside = not inside
        return 1 if inside else -1

    def contains(self, other):
        eps = self.eps
        if any(other.min[i] < self.min[i] - eps or other.max[i] > self.max[i] + eps for i in (0, 1)):
            return False
        # Points on the loop don't tell: pieces side by side share a border.
        return next((side == 1 for side in map(self.locate, other.points) if side), False)


def _fill_batches(edges, plane_co, plane_no):
    """
    The cut edges in batches to fill one after the other. Pieces that touch have borders in the
    same place, which can't be filled together. A loop goes with the holes inside it.
    """
    loops = _connected_loops(edges)
    if len(loops) == 1:
        return [edges]
    axis_x = plane_no.orthogonal().normalized()
    axis_y = plane_no.cross(axis_x)
    loops = [_CutLoop(loop, axis_x, axis_y, plane_co) for loop in loops]

    # Only the loops with overlapping bounds have to be compared: sweep along X.
    order = sorted(range(len(loops)), key=lambda i: loops[i].min[0])
    near = [[] for _ in loops]
    active = []
    for i in order:
        active = [j for j in active if loops[j].max[0] + max(loops[j].eps, loops[i].eps) >= loops[i].min[0]]
        for j in active:
            if loops[i].overlaps(loops[j]):
                near[i].append(j)
                near[j].append(i)
        active.append(i)

    parents = [[j for j in near[i] if loops[j].contains(loops[i])] for i in range(len(loops))]
    # An odd number of loops around it: a hole, of the innermost one of them.
    regions = {i: [i] for i in range(len(loops)) if len(parents[i]) % 2 == 0}
    region_of = {i: i for i in regions}
    for i in range(len(loops)):
        if i not in regions:
            parent = max(parents[i], key=lambda j: len(parents[j]))
            if parent not in regions:
                parent = i
                regions[i] = []
            regions[parent].append(i)
            region_of[i] = parent

    batches = []
    batch_of = {}
    for region, members in regions.items():
        taken = {batch_of.get(region_of[j]) for i in members for j in near[i] if region_of[j] != region}
        index = next(k for k in range(len(batches) + 1) if k not in taken)
        if index == len(batches):
            batches.append([])
        batch_of[region] = index
        for i in members:
            batches[index].extend(loops[i].edges)
    return batches


def _fill_cut(bm, edges, plane_co, plane_no, layers, *, split):
    """Close the cut. After a split each side is a loop of its own, and gets its own cap."""
    vert_layer, edge_layer, face_layer = layers
    sides = [(edges, plane_no)]
    if split:
        above, below = [], []
        for edge in edges:
            face = next(iter(edge.link_faces), None)
            if face is not None:
                height = (face.calc_center_median() - plane_co).dot(plane_no)
                (above if height > 0.0 else below).append(edge)
        # The caps face away from their side.
        sides = [(above, -plane_no), (below, plane_no)]
    before = set(bm.faces)
    for side_edges, normal in sides:
        if not side_edges:
            continue
        filled = []
        for batch in _fill_batches(side_edges, plane_co, plane_no):
            filled += bmesh.ops.triangle_fill(
                bm, use_beauty=True, use_dissolve=True, edges=batch, normal=normal,
            )["geom"]
        # The fill can miss slivers between points that are almost on a line.
        around = {e for e in side_edges if e.is_valid}
        around.update(e for f in filled if isinstance(f, bmesh.types.BMFace) and f.is_valid for e in f.edges)
        gaps = [e for e in around if len(e.link_faces) == 1]
        if gaps:
            filled += bmesh.ops.holes_fill(bm, edges=gaps, sides=0)["faces"]
        # With "use_dissolve" some of the returned faces have been dissolved already.
        faces = [ele for ele in filled if isinstance(ele, bmesh.types.BMFace) and ele.is_valid]
        if faces:
            # This invalidates the Python references to the faces (they can be flipped).
            bmesh.ops.face_attribute_fill(bm, faces=faces, use_normals=True, use_data=True)
    for face in bm.faces:
        if face not in before and all(v[vert_layer] == 2 for v in face.verts):
            # 2 marks the fill faces, to select them at the end.
            face[face_layer] = 2
            # The next plane can run along an edge inside the fill.
            for edge in face.edges:
                edge[edge_layer] = 1


def slice_bmesh(bm, matrix_world, planes, *, mode='SLICE', use_fill=False, threshold=0.0001):
    """
    Cut the selected geometry of ``bm`` with world space ``planes`` (point, normal).
    Afterwards the cut edges (and filled faces) are selected, as with Bisect.
    Returns the number of cut edges.
    """
    vert_layer, edge_layer, face_layer = _region_layers(bm)
    for seq, layer in ((bm.verts, vert_layer), (bm.edges, edge_layer), (bm.faces, face_layer)):
        for ele in seq:
            ele[layer] = 1 if ele.select else 0

    matrix_inv = matrix_world.inverted_safe()
    # Normals go from world to local space with the transpose of the 3x3 matrix.
    matrix_normal = matrix_world.to_3x3().transposed()
    clear_inner = mode == 'REMOVE_BELOW'
    clear_outer = mode == 'REMOVE_ABOVE'

    cut_edges = []
    for co, no in planes:
        co_local = matrix_inv @ co
        no_local = matrix_normal @ no
        if no_local.length < 1e-12:
            continue
        no_local.normalize()

        geom = (
            [v for v in bm.verts if v[vert_layer]] +
            [e for e in bm.edges if e[edge_layer]] +
            [f for f in bm.faces if f[face_layer]]
        )
        if not geom:
            break
        result = bmesh.ops.bisect_plane(
            bm,
            geom=geom,
            dist=threshold,
            plane_co=co_local,
            plane_no=no_local,
            clear_inner=clear_inner,
            clear_outer=clear_outer,
        )
        new_cut_edges = [ele for ele in result["geom_cut"] if isinstance(ele, bmesh.types.BMEdge)]
        for ele in result["geom_cut"]:
            if isinstance(ele, bmesh.types.BMVert):
                # 2 marks the vertices of this cut, to find the fill faces below.
                ele[vert_layer] = 2
            else:
                ele[edge_layer] = 1

        if mode == 'SPLIT' and new_cut_edges:
            # Before filling, so that each side gets its own cap. The new vertices and edges copy
            # the marks of the ones they are split from.
            split = bmesh.ops.split_edges(bm, edges=new_cut_edges)
            new_cut_edges = [e for e in dict.fromkeys(new_cut_edges + split["edges"]) if e.is_valid]
        cut_edges += new_cut_edges

        if use_fill and new_cut_edges:
            layers = (vert_layer, edge_layer, face_layer)
            _fill_cut(bm, new_cut_edges, co_local, no_local, layers, split=mode == 'SPLIT')
        if mode == 'SPLIT':
            for vert in bm.verts:
                if vert[vert_layer] == 2:
                    vert[vert_layer] = 1
        for ele in result["geom_cut"]:
            if isinstance(ele, bmesh.types.BMVert) and ele.is_valid:
                ele[vert_layer] = 1

    # Planes in the same place cut the same edges: each one once.
    cut_edges = [e for e in dict.fromkeys(cut_edges) if e.is_valid]

    # The selection history must only hold selected elements (Edit Mode asserts on this), and the
    # elements clicked before the cut are no longer selected.
    bm.select_history.clear()
    for seq in (bm.verts, bm.edges, bm.faces):
        for ele in seq:
            ele.select = False
    for edge in cut_edges:
        edge.select = True
    for face in bm.faces:
        if face[face_layer] == 2:
            face.select = True
    bm.select_flush_mode()

    # Last: removing a layer invalidates the Python references to the elements.
    _remove_region_layers(bm)
    return len(cut_edges)


class MESH_OT_slice_plane(Operator):
    """Cut the selected geometry with the Plane empties (the selected ones, or all visible ones """ \
        """when none is selected). The plane is infinite, its normal points to the "Above" side"""
    bl_idname = "mesh.slice_plane"
    bl_label = "Slice"
    bl_options = {'REGISTER', 'UNDO'}

    mode: EnumProperty(
        name="Mode",
        items=(
            ('SLICE', "Slice", "Add edges where the plane cuts the geometry"),
            ('SPLIT', "Split", "Cut and split the geometry into two parts along the plane"),
            ('REMOVE_ABOVE', "Remove Above", "Cut and remove the geometry on the side the plane's normal points to"),
            ('REMOVE_BELOW', "Remove Below", "Cut and remove the geometry behind the plane"),
        ),
        default='SLICE',
    )
    use_fill: BoolProperty(
        name="Fill",
        description="Fill in the cut",
    )
    threshold: FloatProperty(
        name="Axis Threshold",
        description="Preserves the existing geometry along the cut plane",
        min=0.00001,
        max=1.0,
        default=0.0001,
        precision=5,
        step=0.1,
        subtype='DISTANCE',
    )

    @classmethod
    def poll(cls, context):
        return context.mode == 'EDIT_MESH'

    def execute(self, context):
        planes = slice_planes(context)
        if not planes:
            self.report({'ERROR'}, "No Plane empty to slice with, add one with Add > Empty > Plane")
            return {'CANCELLED'}

        plane_geometry = [(co, no) for _name, co, no in planes]
        total = 0
        for ob in context.objects_in_mode_unique_data:
            if ob.type != 'MESH':
                continue
            mesh = ob.data
            bm = bmesh.from_edit_mesh(mesh)
            if not any(v.select for v in bm.verts):
                continue
            total += slice_bmesh(
                bm,
                ob.matrix_world,
                plane_geometry,
                mode=self.mode,
                use_fill=self.use_fill,
                threshold=self.threshold,
            )
            bmesh.update_edit_mesh(mesh, loop_triangles=True, destructive=True)

        if total == 0 and self.mode in {'SLICE', 'SPLIT'}:
            self.report({'WARNING'}, "The plane does not cut the selected geometry")
        return {'FINISHED'}


classes = (
    MESH_OT_slice_plane,
)
