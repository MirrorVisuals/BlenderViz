# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""
Edit Mode stack, phase 3: Tab edits an Edit Mode modifier level instead of the base mesh.

When the active modifier is a UVW Projection, Tab edits its gizmo instead (see uvw_projection.py); when it is
an Unwrap, Tab edits its UVs (see unwrap.py).
Leaving a level stores its face selection, which is passed up the stack (e.g. to a UVW Projection
with Selected Faces Only).

Tab picks a level:
- the active modifier, if it is an Edit Mode;
- otherwise the nearest Edit Mode below the active modifier;
- otherwise the topmost Edit Mode;
- otherwise (no Edit Mode modifier or node placed) Tab is Blender's usual Edit Mode on the mesh,
  so nothing changes for objects that do not use the Edit Mode stack.

Entering a level starts a session: the object temporarily uses a copy of the mesh as it arrives
at that level (with the level's moves applied), and the modifiers up to and including the level
are hidden because their result is already in that copy. Modifiers above stay visible, which
shows the end result. Clicking another Edit Mode while editing, then Tab (or its Edit Level
button), records the current level and switches to that one. Tab over a modifier panel acts on
that modifier. Tab again records how far each vertex moved as moves of the level and puts the
original mesh back. The base mesh is never edited.

Edit Mode nodes: when the active modifier is a Geometry Nodes modifier with Edit Mode nodes, Tab
edits one of them (the active node if it is one, otherwise the one closest to the output) and never
adds an Edit Mode modifier. Its edits are stored per object in the Geometry Nodes modifier. The
session edits the node's result; the modifiers below are hidden, and while editing the node
outputs the edited mesh, so the nodes after it and the modifiers above show the result.

Any tool can be used. Moves of existing vertices become moves; topology changes become the
level's patch: removed elements and new geometry anchored to the vertices of the mesh below, so
it follows when the mesh below is deformed. If the topology below changes (e.g. a Subdivision
level), the patch pauses; such a level cannot be edited until the mesh below matches again.
"""

import bmesh
import bpy
from bpy.app.handlers import persistent
from bpy.app.translations import pgettext_rpt as rpt_
from bpy.types import Operator
from bpy.props import IntProperty, StringProperty

KEY_MESH = "_edit_mode_mesh"
KEY_INPUT = "_edit_mode_input"
KEY_MODIFIER = "_edit_mode_modifier"
KEY_HIDDEN = "_edit_mode_hidden"
# The same modifiers by their persistent UID: names can change while editing.
KEY_MODIFIER_UID = "_edit_mode_modifier_uid"
KEY_HIDDEN_UIDS = "_edit_mode_hidden_uids"
# Nested node ID of the Edit Mode node being edited (sessions on a node, see below).
KEY_NODE = "_edit_mode_node"
# Number of material slots of the session mesh when the session started.
KEY_SLOTS = "_edit_mode_slots"

SELECTION_GROUP = "Edit Mode Selection"

# Tab on an object without an Edit Mode modifier or node: False is Blender's usual Edit Mode on
# the mesh; True adds an Edit Mode modifier, so the base mesh is never edited directly.
AUTO_ADD = False

# Session ID attributes (see MOD_edit_mode.hh).
VERT_LO, VERT_HI = "edit_mode_vertex_id_lo", "edit_mode_vertex_id_hi"
FACE_LO, FACE_HI = "edit_mode_face_id_lo", "edit_mode_face_id_hi"

# Above this size the selection is not tracked, so editing stays responsive; operations are then
# not logged and the level falls back to pausing when the mesh below changes.
CAPTURE_MAX_FACES = 200000


# -----------------------------------------------------------------------------
# Operation capture (phase 4b)
#
# While a level is edited, extrude / inset / bevel are logged with their settings and the IDs of
# the faces or edges they used. The C++ side keeps the log only if replaying it explains the edit.

_capture = {}


def _modal_running():
    wm = bpy.context.window_manager
    return any(len(win.modal_operators) for win in wm.windows)


def _snapshot(ob, cap):
    """Remember the current selection as session IDs (the selection an operation will use)."""
    bm = bmesh.from_edit_mesh(ob.data)
    if len(bm.faces) > CAPTURE_MAX_FACES:
        cap["faces"], cap["edges"], cap["enabled"] = [], [], False
        return
    fl, fh = bm.faces.layers.int.get(FACE_LO), bm.faces.layers.int.get(FACE_HI)
    vl, vh = bm.verts.layers.int.get(VERT_LO), bm.verts.layers.int.get(VERT_HI)
    if None in (fl, fh, vl, vh):
        cap["faces"], cap["edges"] = [], []
        return
    cap["faces"] = [(f[fl], f[fh]) for f in bm.faces if f.select]
    cap["edges"] = [((e.verts[0][vl], e.verts[0][vh]), (e.verts[1][vl], e.verts[1][vh]))
                    for e in bm.edges if e.select]


def _extrude_offset(ob):
    """Offset of an extrusion just made: copies of a vertex (same session ID) that are selected,
    minus the copy left behind. None if the offset is not the same for all of them."""
    bm = bmesh.from_edit_mesh(ob.data)
    vl, vh = bm.verts.layers.int.get(VERT_LO), bm.verts.layers.int.get(VERT_HI)
    if vl is None or vh is None:
        return None
    base = {}
    for v in bm.verts:
        if not v.select:
            base[(v[vl], v[vh])] = v.co.copy()
    offsets = []
    for v in bm.verts:
        if v.select:
            b = base.get((v[vl], v[vh]))
            if b is not None:
                offsets.append(v.co - b)
    if not offsets:
        return None
    mean = sum(offsets, offsets[0] * 0.0) / len(offsets)
    if any((o - mean).length > 1e-5 for o in offsets):
        return None
    return mean


_EXTRUDE_OPS = {
    "MESH_OT_extrude_region_move",
    "MESH_OT_extrude_context_move",
    "VIEW3D_OT_edit_mesh_extrude_move_normal",
}

_OFFSET_TYPES = {'OFFSET': 0, 'WIDTH': 1, 'DEPTH': 2, 'PERCENT': 3, 'ABSOLUTE': 4}
_MITERS = {'SHARP': 0, 'PATCH': 1, 'ARC': 2}
_VMESH = {'ADJ': 0, 'CUTOFF': 1}
_FACE_STRENGTH = {'NONE': 0, 'NEW': 1, 'AFFECTED': 2, 'ALL': 3}


def _op_props(op):
    return op.properties


def _entry_from_operator(op, ob, cap):
    """A log entry {kind, params, faces | edges}, or None for operations that are not logged."""
    idname = op.bl_idname
    if idname in _EXTRUDE_OPS:
        if not cap["faces"]:
            return None
        return {"kind": "EXTRUDE", "faces": list(cap["faces"]), "params": None, "op": op}
    if idname == "MESH_OT_inset":
        p = _op_props(op)
        if not cap["faces"]:
            return None
        return {"kind": "INSET", "faces": list(cap["faces"]), "op": op, "params": None}
    if idname == "MESH_OT_bevel":
        p = _op_props(op)
        if p.affect != 'EDGES' or p.profile_type != 'SUPERELLIPSE' or p.harden_normals:
            return None
        if not cap["edges"]:
            return None
        return {"kind": "BEVEL", "edges": list(cap["edges"]), "op": op, "params": None}
    return None


def _refresh_params(entry, ob):
    """Read (or re-read after Adjust Last Operation) the settings of a logged operation."""
    p = _op_props(entry["op"])
    if entry["kind"] == "EXTRUDE":
        offset = _extrude_offset(ob)
        entry["params"] = None if offset is None else [offset.x, offset.y, offset.z]
    elif entry["kind"] == "INSET":
        entry["params"] = [float(p.use_individual), p.thickness, p.depth, float(p.use_even_offset),
                           float(p.use_relative_offset), float(p.use_interpolate),
                           float(p.use_boundary), float(p.use_outset), float(p.use_edge_rail)]
    else:
        offset = p.offset_pct if p.offset_type == 'PERCENT' else p.offset
        entry["params"] = [offset, _OFFSET_TYPES[p.offset_type], p.segments, 0, p.profile,
                           float(p.clamp_overlap), float(p.loop_slide), _MITERS[p.miter_outer],
                           _MITERS[p.miter_inner], p.spread, _VMESH[p.vmesh_method],
                           float(p.mark_seam), float(p.mark_sharp), p.material,
                           _FACE_STRENGTH[p.face_strength_mode]]


def _signature(op):
    try:
        return tuple(str(getattr(op.properties, k)) for k in op.properties.bl_rna.properties.keys()
                     if k != "rna_type")
    except Exception:
        return None


@persistent
def _edit_mode_depsgraph_update(_scene, depsgraph):
    try:
        ob = bpy.context.view_layer.objects.active
    except Exception:
        return
    if ob is None or ob.mode != 'EDIT' or KEY_MESH not in ob:
        return
    if KEY_NODE in ob:
        _node_session_selection_update(ob, depsgraph)
    cap = _capture.get(ob.session_uid)
    if cap is None or not cap["enabled"]:
        return
    for op in bpy.context.window_manager.operators:
        ptr = op.as_pointer()
        entry = cap["by_ptr"].get(ptr)
        if entry is not None:
            sig = _signature(op)
            if sig != entry["sig"]:  # Adjusted with Adjust Last Operation.
                entry["sig"] = sig
                _refresh_params(entry, ob)
            continue
        if ptr in cap["seen"]:
            continue
        cap["seen"].add(ptr)
        entry = _entry_from_operator(op, ob, cap)
        if entry is not None:
            entry["sig"] = _signature(op)
            _refresh_params(entry, ob)
            cap["entries"].append(entry)
            cap["by_ptr"][ptr] = entry
    if not _modal_running():
        _snapshot(ob, cap)


def _node_session_selection_update(ob, depsgraph):
    """While an Edit Mode node is edited, its selection outputs show the Edit Mode selection.
    Selecting only redraws, so ask for the node tree to run again when the mesh changed without
    a geometry update (a selection change)."""
    for update in depsgraph.updates:
        if update.id.original == ob.data:
            if not update.is_updated_geometry:
                ob.data.update_tag()
            return


def _start_capture(ob):
    cap = {"seen": {op.as_pointer() for op in bpy.context.window_manager.operators},
           "by_ptr": {}, "entries": [], "faces": [], "edges": [], "enabled": True}
    _capture[ob.session_uid] = cap
    _snapshot(ob, cap)


def _capture_text(ob):
    cap = _capture.pop(ob.session_uid, None)
    if not cap or not cap["enabled"]:
        return ""
    lines = []
    for e in cap["entries"]:
        if e["params"] is None:
            return ""  # An operation that cannot be replayed: log nothing.
        params = ",".join(repr(float(x)) for x in e["params"])
        if e["kind"] == "BEVEL":
            elems = ",".join("{}:{}:{}:{}".format(a[0], a[1], b[0], b[1]) for a, b in e["edges"])
            lines.append("BEVEL params={} edges={}".format(params, elems))
        else:
            elems = ",".join("{}:{}".format(lo, hi) for lo, hi in e["faces"])
            lines.append("{} params={} faces={}".format(e["kind"], params, elems))
    return "".join(line + "\n" for line in lines)


def _ensure_handler():
    handlers = bpy.app.handlers.depsgraph_update_post
    for fn in list(handlers):
        if getattr(fn, "__name__", "") == "_edit_mode_depsgraph_update":
            handlers.remove(fn)
    handlers.append(_edit_mode_depsgraph_update)


_ensure_handler()


def classic_toggle():
    """The normal Tab behaviour. Objects without an Edit Mode (empties, cameras...) are ignored,
    as with the default keymap."""
    try:
        return bpy.ops.object.mode_set(mode='EDIT', toggle=True)
    except (TypeError, RuntimeError):
        return {'PASS_THROUGH'}


def in_session(ob):
    return ob is not None and KEY_MESH in ob


def modifier_from_uid(ob, uid):
    return next((mod for mod in ob.modifiers if mod.persistent_uid == uid), None)


def session_modifier(ob, key_uid=KEY_MODIFIER_UID, key_name=KEY_MODIFIER):
    """The modifier being edited, or None if it was removed."""
    if key_uid in ob:
        return modifier_from_uid(ob, ob[key_uid])
    return ob.modifiers.get(ob[key_name])  # Saved by an earlier version while editing.


def show_hidden_modifiers(ob, key_uids=KEY_HIDDEN_UIDS, key_names=KEY_HIDDEN):
    """Show the modifiers again that the session has hidden."""
    if key_uids in ob:
        mods = [modifier_from_uid(ob, uid) for uid in ob[key_uids]]
    else:
        mods = [ob.modifiers.get(name) for name in ob[key_names]]
    for mod in mods:
        if mod is not None:
            mod.show_viewport = True


def locked_reason(ob, mod):
    """Why the edits stored in `mod` cannot be changed here (they would be lost), or None."""
    if ob.library is not None:
        return rpt_("This object is linked from another file: make it local to edit it")
    if ob.override_library is not None and mod.is_override_data:
        return rpt_("The edits of this level come from the linked file and cannot be changed in a library "
                    "override: make the object local, or add a new modifier for your own edits")
    return None


def pick_level(ob):
    mods = ob.modifiers
    active = mods.active
    if active is not None:
        if active.type == 'EDIT_MODE':
            return active
        index = mods.find(active.name)
        for mod in reversed(mods[:index]):
            if mod.type == 'EDIT_MODE':
                return mod
    for mod in reversed(mods[:]):
        if mod.type == 'EDIT_MODE':
            return mod
    return None


def evaluated_copy(context, ob):
    depsgraph = context.evaluated_depsgraph_get()
    depsgraph.update()
    return bpy.data.meshes.new_from_object(
        ob.evaluated_get(depsgraph), preserve_all_data_layers=True, depsgraph=depsgraph)


def enter_edit_mode_only(context, ob):
    """Enter Edit Mode on `ob` alone, without pulling other selected meshes in."""
    others = [o for o in context.selected_objects if o != ob]
    for o in others:
        o.select_set(False)
    ob.select_set(True)
    context.view_layer.objects.active = ob
    try:
        bpy.ops.object.mode_set(mode='EDIT')
    finally:
        for o in others:
            o.select_set(True)


def start_session(context, ob, level):
    """Returns an error message if the level cannot be edited, else None."""
    if reason := locked_reason(ob, level):
        return reason
    # The level finds its elements by ID: also after the mesh of the object is edited.
    ob.stable_ids_ensure()
    mods = ob.modifiers[:]
    k = mods.index(level)
    visible = {mod.name: mod.show_viewport for mod in mods}

    # The mesh as it arrives at the level.
    for mod in mods[k:]:
        mod.show_viewport = False
    input_mesh = evaluated_copy(context, ob)
    try:
        level.session_check(input=input_mesh, base=ob.data)
    except RuntimeError as ex:
        bpy.data.meshes.remove(input_mesh)
        for mod in mods:
            mod.show_viewport = visible[mod.name]
        return str(ex).strip()

    # The level's current result (its patch and moves applied) is what gets edited.
    level.show_viewport = True
    session_mesh = evaluated_copy(context, ob)
    level.session_prepare(input=input_mesh, mesh=session_mesh)
    input_mesh.name = ob.data.name + " (Edit Mode input)"

    # While editing, the session mesh replaces everything up to and including the level.
    for mod in mods[:k + 1]:
        mod.show_viewport = False
    for mod in mods[k + 1:]:
        mod.show_viewport = visible[mod.name]

    original = ob.data
    session_mesh.name = original.name + " (Edit Mode)"
    ob[KEY_MESH] = original
    ob[KEY_INPUT] = input_mesh
    ob[KEY_MODIFIER] = level.name
    ob[KEY_MODIFIER_UID] = level.persistent_uid
    ob[KEY_HIDDEN] = [mod.name for mod in mods[:k + 1] if visible[mod.name]]
    ob[KEY_HIDDEN_UIDS] = [mod.persistent_uid for mod in mods[:k + 1] if visible[mod.name]]
    ob[KEY_SLOTS] = len(session_mesh.materials)
    ob.data = session_mesh
    ob.modifiers.active = level

    try:
        enter_edit_mode_only(context, ob)
    except RuntimeError as ex:
        end_session(ob)
        return str(ex).strip()
    _start_capture(ob)
    return None


def node_tab_target(ob):
    """What Tab edits in the active Geometry Nodes modifier: ('EDIT_MODE' or 'UVW_PROJECTION', modifier,
    nested node ID), or None. The active node of the node tree decides when it is an Edit Mode or
    UVW Projection node; otherwise an Edit Mode node, else a UVW Projection node (closest to the output)."""
    mod = ob.modifiers.active
    if mod is None or mod.type != 'NODES' or not mod.show_viewport or mod.node_group is None:
        return None
    active_node = mod.node_group.nodes.active
    kind = getattr(active_node, "bl_idname", "")
    if kind == 'GeometryNodeUVWProjection' and not active_node.mute:
        node_id = mod.uvw_projection_pick()
        if node_id != -1:
            return 'UVW_PROJECTION', mod, node_id
    node_id = mod.edit_mode_pick()
    if node_id != -1:
        return 'EDIT_MODE', mod, node_id
    node_id = mod.uvw_projection_pick()
    if node_id != -1:
        return 'UVW_PROJECTION', mod, node_id
    return None


def start_node_session(context, ob, mod, node_id):
    """Edit the result of an Edit Mode node. Returns an error message, or None."""
    if reason := locked_reason(ob, mod):
        return reason
    ob.stable_ids_ensure()
    mods = ob.modifiers[:]
    k = mods.index(mod)

    # The mesh arriving at the node and its result, kept by the node while the object evaluates.
    mod.edit_mode_capture_request(id=node_id)
    depsgraph = context.evaluated_depsgraph_get()
    depsgraph.update()
    try:
        input_mesh, session_mesh = mod.edit_mode_capture_take(id=node_id)
    except RuntimeError as ex:
        return str(ex).strip()
    try:
        mod.edit_mode_session_check(id=node_id, input=input_mesh, base=ob.data)
    except RuntimeError as ex:
        bpy.data.meshes.remove(input_mesh)
        bpy.data.meshes.remove(session_mesh)
        return str(ex).strip()
    mod.edit_mode_session_prepare(input=input_mesh, mesh=session_mesh)

    original = ob.data
    if len(session_mesh.materials) == 0:
        for material in original.materials:
            session_mesh.materials.append(material)
    input_mesh.name = original.name + " (Edit Mode input)"
    session_mesh.name = original.name + " (Edit Mode)"

    # The modifiers below are in the node's input already. The Geometry Nodes modifier stays: the
    # node outputs the edited mesh, so the nodes after it run on it.
    hidden = [m for m in mods[:k] if m.show_viewport]
    for m in mods[:k]:
        m.show_viewport = False

    ob[KEY_MESH] = original
    ob[KEY_INPUT] = input_mesh
    ob[KEY_MODIFIER] = mod.name
    ob[KEY_MODIFIER_UID] = mod.persistent_uid
    ob[KEY_HIDDEN] = [m.name for m in hidden]
    ob[KEY_HIDDEN_UIDS] = [m.persistent_uid for m in hidden]
    ob[KEY_SLOTS] = len(session_mesh.materials)
    ob[KEY_NODE] = node_id
    ob.data = session_mesh
    mod.edit_mode_session_set(id=node_id)
    ob.modifiers.active = mod

    try:
        enter_edit_mode_only(context, ob)
    except RuntimeError as ex:
        end_session(ob)
        return str(ex).strip()
    _start_capture(ob)
    return None


def end_session(ob):
    """Put the original mesh and modifier visibility back."""
    session_mesh = ob.data
    input_mesh = ob.get(KEY_INPUT)
    if KEY_NODE in ob:
        mod = session_modifier(ob)
        if mod is not None and mod.type == 'NODES':
            mod.edit_mode_session_set(id=-1)
    ob.data = ob[KEY_MESH]
    show_hidden_modifiers(ob)
    _capture.pop(ob.session_uid, None)
    for key in (KEY_MESH, KEY_INPUT, KEY_MODIFIER, KEY_MODIFIER_UID, KEY_HIDDEN, KEY_HIDDEN_UIDS, KEY_NODE,
                KEY_SLOTS):
        if key in ob:
            del ob[key]
    for mesh in (session_mesh, input_mesh):
        if mesh is not None and mesh.users == 0:
            bpy.data.meshes.remove(mesh)


def _keep_material_slots(ob):
    """Material slots changed in the session belong to the original mesh too: the level only stores
    the slot of each face."""
    session, original = ob.data, ob[KEY_MESH]
    count = ob.get(KEY_SLOTS)
    materials = list(session.materials)
    if count is None or original is None or original.library:
        return
    if count == len(original.materials):
        if materials == list(original.materials):
            return
        while len(original.materials) > len(materials):
            original.materials.pop()
        for i, material in enumerate(materials):
            if i < len(original.materials):
                original.materials[i] = material
            else:
                original.materials.append(material)
        return
    # Modifiers below add materials of their own, after the ones of the mesh: the new slots go
    # between them.
    added = materials[count:]
    if not added:
        return
    base = len(original.materials)
    for material in added:
        original.materials.append(material)
    for polygon in session.polygons:
        index = polygon.material_index
        if index >= count:
            polygon.material_index = base + index - count
        elif index >= base:
            polygon.material_index = index + len(added)


def _uvs_changed(ob):
    """UVs edited in the session, when that can be told: with the topology of the input."""
    session, before = ob.data, ob[KEY_INPUT]
    if before is None or len(session.loops) != len(before.loops) or not session.loops:
        return False
    import numpy as np

    def read(items, attribute, size, dtype):
        values = np.empty(len(items) * size, dtype=dtype)
        items.foreach_get(attribute, values)
        return values

    if not np.array_equal(read(session.loops, "vertex_index", 1, np.int32),
                          read(before.loops, "vertex_index", 1, np.int32)):
        return False
    if [uv.name for uv in session.uv_layers] != [uv.name for uv in before.uv_layers]:
        return True
    return any(
        not np.allclose(read(a.uv, "vector", 2, np.float32), read(b.uv, "vector", 2, np.float32), atol=1e-5)
        for a, b in zip(session.uv_layers, before.uv_layers))


def commit_session(context, ob, report=None):
    """Record the session as moves. Returns an error message, or None."""
    if ob.mode == 'EDIT':
        bpy.ops.object.mode_set(mode='OBJECT')
    if report is not None and _uvs_changed(ob):
        report({'WARNING'}, rpt_("UV changes in an Edit Mode level are not kept: use an Unwrap modifier above it"))
    _keep_material_slots(ob)
    level = session_modifier(ob)
    if KEY_NODE in ob:
        if level is None or level.type != 'NODES':
            end_session(ob)
            return None  # The modifier was removed while editing: nothing to record into.
        try:
            level.edit_mode_session_commit(
                id=ob[KEY_NODE], input=ob[KEY_INPUT], mesh=ob.data, operations=_capture_text(ob),
                base=ob[KEY_MESH])
        except RuntimeError as ex:
            return str(ex).strip()
        end_session(ob)
        return None
    if level is None or level.type != 'EDIT_MODE':
        end_session(ob)
        return None  # The level was removed while editing: nothing to record into.
    try:
        level.session_commit(
            input=ob[KEY_INPUT], mesh=ob.data, operations=_capture_text(ob), base=ob[KEY_MESH])
    except RuntimeError as ex:
        return str(ex).strip()
    end_session(ob)
    # The level's vertex selection is written into this vertex group, so modifiers above that
    # take a vertex group (Solidify, Smooth, Displace...) can work on the selection.
    if SELECTION_GROUP not in ob.vertex_groups:
        ob.vertex_groups.new(name=SELECTION_GROUP)
    return None


def _node_editor_tab_node_active(context, ob):
    """The node editor shows the active Geometry Nodes modifier of `ob`, at its top level, and its
    active node is an Edit Mode or UVW Projection node."""
    space = context.space_data
    if ob is None or ob.type != 'MESH' or getattr(space, "type", None) != 'NODE_EDITOR':
        return False
    mod = ob.modifiers.active
    if mod is None or mod.type != 'NODES' or mod.node_group is None:
        return False
    tree = space.edit_tree
    if tree is None or tree != mod.node_group or space.node_tree != mod.node_group:
        return False
    node = tree.nodes.active
    return (node is not None and node.bl_idname in {'GeometryNodeEditMode', 'GeometryNodeUVWProjection'} and
            not node.mute)


class OBJECT_OT_edit_mode_tab(Operator):
    """Edit the active Edit Mode level (Tab). Moves are stored in the modifier, """ \
        """the base mesh is never edited"""
    bl_idname = "object.edit_mode_tab"
    bl_label = "Toggle Edit Mode Level"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        from bl_operators import unwrap, uvw_projection
        ob = context.active_object
        in_viewport = context.area is None or context.area.type == 'VIEW_3D'

        # In the node editor Tab enters node groups. It edits an Edit Mode node (or the gizmo of a
        # UVW Projection node) only when that is the active node of the Geometry Nodes modifier's tree,
        # and leaves a session.
        if context.area is not None and context.area.type == 'NODE_EDITOR':
            busy = ob is not None and (in_session(ob) or unwrap.in_session(ob) or uvw_projection.is_gizmo(ob))
            if not busy and not _node_editor_tab_node_active(context, ob):
                return {'PASS_THROUGH'}

        # Tab on a UVW Projection gizmo returns to the object (the gizmo is like a sub-object).
        # Tab over another UVW Projection's panel switches to that map's gizmo.
        if uvw_projection.is_gizmo(ob):
            _owner, editing = uvw_projection.owner_of(ob)
            owner = uvw_projection.finish_gizmo_edit(context, ob)
            hovered = getattr(context, "modifier", None)
            if (owner is not None and hovered is not None and hovered.id_data == owner and
                    hovered.type == 'UVW_PROJECTION' and hovered != editing):
                uvw_projection.start_gizmo_edit(context, owner, hovered)
            return {'FINISHED'}

        # Tab in an Unwrap session stores the UVs.
        if unwrap.in_session(ob):
            warning = unwrap.commit_session(context, ob)
            if warning:
                self.report({'WARNING'}, warning)
            return {'FINISHED'}

        # Tab over a modifier panel in the Properties editor acts on that modifier.
        hovered = getattr(context, "modifier", None)
        if ob is not None and hovered is not None and hovered.id_data == ob:
            ob.modifiers.active = hovered

        # Tab on a UVW Projection edits its gizmo.
        active = ob.modifiers.active if ob is not None and hasattr(ob, "modifiers") else None
        if (active is not None and active.type == 'UVW_PROJECTION' and not in_session(ob) and
                context.mode == 'OBJECT'):
            uvw_projection.start_gizmo_edit(context, ob, active)
            return {'FINISHED'}

        # Tab on an Unwrap edits its UVs.
        if (active is not None and active.type == 'UNWRAP' and not in_session(ob) and
                context.mode == 'OBJECT' and ob.type == 'MESH'):
            if reason := locked_reason(ob, active):
                self.report({'ERROR'}, reason)
                return {'CANCELLED'}
            unwrap.start_session(context, ob, active)
            return {'FINISHED'}

        if in_session(ob):
            # Clicking another Edit Mode in the stack while editing, then Tab, switches levels.
            active = ob.modifiers.active
            switch_to = None
            if active is not None and active.type == 'EDIT_MODE' and active != session_modifier(ob):
                switch_to = active.name
            error = commit_session(context, ob, self.report)
            if error:
                self.report({'ERROR'}, error)
                if ob.mode != 'EDIT':
                    enter_edit_mode_only(context, ob)
                return {'CANCELLED'}
            if switch_to is not None:
                error = start_session(context, ob, ob.modifiers[switch_to])
                if error:
                    self.report({'ERROR'}, error)
            return {'FINISHED'}

        # Everything that is not a mesh in Object Mode behaves as before. Outside the 3D Viewport
        # Tab had no meaning, so leave it alone there.
        if ob is None or ob.type != 'MESH' or context.mode != 'OBJECT':
            if not in_viewport:
                return {'PASS_THROUGH'}
            return classic_toggle()

        # An Edit Mode or UVW Projection node in the active Geometry Nodes modifier (only ever added by
        # hand): edit it, or the gizmo of the UVW Projection.
        target = node_tab_target(ob)
        if target is not None:
            kind, mod, node_id = target
            if kind == 'UVW_PROJECTION':
                uvw_projection.start_gizmo_edit(context, ob, mod, node_id)
                return {'FINISHED'}
            error = start_node_session(context, ob, mod, node_id)
            if error:
                self.report({'ERROR'}, error)
                return {'CANCELLED'}
            return {'FINISHED'}

        level = pick_level(ob)
        if level is None:
            if not AUTO_ADD or ob.library or ob.data.library:
                if ob.data.library and not in_viewport:
                    return {'PASS_THROUGH'}
                return classic_toggle()
            level = ob.modifiers.new("Edit Mode", 'EDIT_MODE')
        error = start_session(context, ob, level)
        if error:
            self.report({'ERROR'}, error)
            return {'CANCELLED'}
        return {'FINISHED'}


class OBJECT_OT_edit_mode_session_discard(Operator):
    """Leave the Edit Mode session without recording anything"""
    bl_idname = "object.edit_mode_session_discard"
    bl_label = "Discard Edit Mode Session"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return in_session(context.active_object)

    def execute(self, context):
        ob = context.active_object
        if ob.mode == 'EDIT':
            bpy.ops.object.mode_set(mode='OBJECT')
        end_session(ob)
        return {'FINISHED'}


class OBJECT_OT_edit_mode_level_edit(Operator):
    """Edit this Edit Mode level"""
    bl_idname = "object.edit_mode_level_edit"
    bl_label = "Edit Level"
    bl_options = {'REGISTER', 'UNDO'}

    modifier: StringProperty(name="Modifier")

    def execute(self, context):
        ob = context.active_object
        if ob is None or ob.type != 'MESH':
            return {'CANCELLED'}
        mod = ob.modifiers.get(self.modifier)
        if mod is None or mod.type != 'EDIT_MODE':
            return {'CANCELLED'}
        if in_session(ob):
            if session_modifier(ob) == mod:
                return {'CANCELLED'}  # Already editing this level.
            error = commit_session(context, ob, self.report)
            if error:
                self.report({'ERROR'}, error)
                if ob.mode != 'EDIT':
                    enter_edit_mode_only(context, ob)
                return {'CANCELLED'}
        if context.mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')
        ob.modifiers.active = mod
        error = start_session(context, ob, mod)
        if error:
            self.report({'ERROR'}, error)
            return {'CANCELLED'}
        return {'FINISHED'}


class OBJECT_OT_edit_mode_node_edit(Operator):
    """Edit the mesh at this Edit Mode node (the edits are stored in this modifier)"""
    bl_idname = "object.edit_mode_node_edit"
    bl_label = "Edit at This Node"
    bl_options = {'REGISTER', 'UNDO'}

    modifier: StringProperty(name="Modifier")
    node_id: IntProperty(name="Node ID")

    def execute(self, context):
        ob = context.active_object
        if ob is None or ob.type != 'MESH':
            return {'CANCELLED'}
        mod = ob.modifiers.get(self.modifier)
        if mod is None or mod.type != 'NODES':
            return {'CANCELLED'}
        if in_session(ob):
            if ob.get(KEY_NODE) == self.node_id and session_modifier(ob) == mod:
                return {'CANCELLED'}  # Already editing this node.
            error = commit_session(context, ob, self.report)
            if error:
                self.report({'ERROR'}, error)
                if ob.mode != 'EDIT':
                    enter_edit_mode_only(context, ob)
                return {'CANCELLED'}
        if context.mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')
        ob.modifiers.active = mod
        error = start_node_session(context, ob, mod, self.node_id)
        if error:
            self.report({'ERROR'}, error)
            return {'CANCELLED'}
        return {'FINISHED'}


class OBJECT_OT_edit_mode_node_reset(Operator):
    """Remove the edits stored for this Edit Mode node"""
    bl_idname = "object.edit_mode_node_reset"
    bl_label = "Reset Edit Mode Node"
    bl_options = {'REGISTER', 'UNDO'}

    modifier: StringProperty(name="Modifier")
    node_id: IntProperty(name="Node ID")

    def execute(self, context):
        ob = context.active_object
        mod = ob.modifiers.get(self.modifier) if ob is not None else None
        if mod is None or mod.type != 'NODES':
            return {'CANCELLED'}
        if in_session(ob) and ob.get(KEY_NODE) == self.node_id and session_modifier(ob) == mod:
            self.report({'ERROR'}, rpt_("Leave the Edit Mode session (Tab) before resetting this node"))
            return {'CANCELLED'}
        if reason := locked_reason(ob, mod):
            self.report({'ERROR'}, reason)
            return {'CANCELLED'}
        mod.edit_mode_reset(id=self.node_id)
        return {'FINISHED'}


# Attributes that describe the history of a mesh rather than the mesh itself. A collapsed mesh
# has no history: its elements keep their stable IDs, but not their parents or footprints.
_HISTORY_ATTRIBUTES = (
    ".stable_parent_point", ".stable_parent_edge", ".stable_parent_face", ".stable_subd_uv",
    VERT_LO, VERT_HI, FACE_LO, FACE_HI,
)


class OBJECT_OT_edit_mode_collapse_to(Operator):
    """Bake this modifier and all modifiers below it into the mesh. """ \
        """Stable IDs are kept, so Edit Mode levels above keep finding their elements"""
    bl_idname = "object.edit_mode_collapse_to"
    bl_label = "Collapse to Here"
    bl_options = {'REGISTER', 'UNDO'}

    modifier: StringProperty(name="Modifier")

    @classmethod
    def poll(cls, context):
        ob = context.active_object
        if ob is None or ob.type != 'MESH' or context.mode != 'OBJECT':
            return False
        if in_session(ob) or "_unwrap_mesh" in ob:
            cls.poll_message_set("Leave the Edit Mode or Unwrap level first (Tab)")
            return False
        return True

    def execute(self, context):
        ob = context.active_object
        mods = ob.modifiers[:]
        level = ob.modifiers.get(self.modifier)
        if level is None:
            self.report({'ERROR'}, rpt_("Modifier not found"))
            return {'CANCELLED'}
        k = mods.index(level)
        for m in mods[:k + 1]:
            if reason := locked_reason(ob, m):
                self.report({'ERROR'}, reason)
                return {'CANCELLED'}
        disabled = [m.name for m in mods[:k + 1] if not m.show_viewport]

        # Evaluate up to and including the modifier, as shown in the viewport.
        visible = {m.name: m.show_viewport for m in mods}
        for m in mods[k + 1:]:
            m.show_viewport = False
        collapsed = evaluated_copy(context, ob)
        for m in mods[k + 1:]:
            m.show_viewport = visible[m.name]

        for name in _HISTORY_ATTRIBUTES:
            attr = collapsed.attributes.get(name)
            if attr is not None:
                collapsed.attributes.remove(attr)

        original = ob.data
        had_shape_keys = original.shape_keys is not None
        ob.data = collapsed
        for m in mods[:k + 1]:
            ob.modifiers.remove(m)
        ob.stable_ids_mesh_replaced(len(original.vertices))
        name = original.name
        if original.users == 0:
            bpy.data.meshes.remove(original)
        collapsed.name = name

        if disabled:
            self.report({'WARNING'}, rpt_("Disabled modifiers were removed without effect: {:s}").format(
                ", ".join(disabled)))
        if had_shape_keys:
            self.report({'WARNING'}, rpt_("Shape keys of the original mesh are not part of the collapsed mesh"))
        return {'FINISHED'}


classes = (
    OBJECT_OT_edit_mode_tab,
    OBJECT_OT_edit_mode_session_discard,
    OBJECT_OT_edit_mode_node_edit,
    OBJECT_OT_edit_mode_node_reset,
    OBJECT_OT_edit_mode_level_edit,
    OBJECT_OT_edit_mode_collapse_to,
)
