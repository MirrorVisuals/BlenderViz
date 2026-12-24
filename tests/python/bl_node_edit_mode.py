# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: Apache-2.0

# Edit Mode node: Tab edits the node's result, the edits are stored per object in the Geometry
# Nodes modifier, and Tab never adds an Edit Mode modifier when the node is there.
# ./blender.bin --background --factory-startup --python tests/python/bl_node_edit_mode.py
import sys
import bpy
import bmesh
import os
import tempfile

failures = []


def check(cond, msg):
    print(("  ok    " if cond else "  FAIL  ") + msg)
    if not cond:
        failures.append(msg)


def tab():
    try:
        return bpy.ops.object.edit_mode_tab()
    except RuntimeError as ex:
        print("        (reported:", str(ex).strip().splitlines()[-1], ")")
        return {'CANCELLED'}


def evaluated(ob):
    bpy.context.view_layer.update()
    dg = bpy.context.evaluated_depsgraph_get()
    ev = ob.evaluated_get(dg)
    me = ev.to_mesh()
    info = {"verts": len(me.vertices), "faces": len(me.polygons),
            "max_z": round(max(v.co.z for v in me.vertices), 4)}
    ev.to_mesh_clear()
    return info


def make_tree():
    tree = bpy.data.node_groups.new("Edit Mode Tree", 'GeometryNodeTree')
    tree.interface.new_socket("Geometry", in_out='INPUT', socket_type='NodeSocketGeometry')
    tree.interface.new_socket("Geometry", in_out='OUTPUT', socket_type='NodeSocketGeometry')
    nodes = tree.nodes
    group_in = nodes.new('NodeGroupInput')
    group_out = nodes.new('NodeGroupOutput')
    edit = nodes.new('GeometryNodeEditMode')
    transform = nodes.new('GeometryNodeTransform')
    transform.inputs["Translation"].default_value = (0.0, 0.0, 1.0)
    tree.links.new(group_in.outputs[0], edit.inputs[0])
    tree.links.new(edit.outputs[0], transform.inputs[0])
    tree.links.new(transform.outputs[0], group_out.inputs[0])
    return tree


def add_nodes_modifier(ob, tree):
    mod = ob.modifiers.new("GeometryNodes", 'NODES')
    mod.node_group = tree
    ob.modifiers.active = mod
    return mod


def select_only(ob, pred):
    bm = bmesh.from_edit_mesh(ob.data)
    for v in bm.verts:
        v.select_set(False)
    n = 0
    for f in bm.faces:
        f.select_set(pred(f))
        n += pred(f)
    bm.select_flush_mode()
    bmesh.update_edit_mesh(ob.data)
    return n


bpy.ops.wm.read_factory_settings(use_empty=True)
tree = make_tree()

bpy.ops.mesh.primitive_cube_add()
ob = bpy.context.active_object
base = ob.data
base_co = [tuple(v.co) for v in base.vertices]
mod = add_nodes_modifier(ob, tree)

bpy.ops.mesh.primitive_cube_add(location=(4.0, 0.0, 0.0))
other = bpy.context.active_object
other_mod = add_nodes_modifier(other, tree)

plain = evaluated(ob)
check(plain["verts"] == 8 and plain["max_z"] == 2.0, "the node passes the cube through (no edits yet)")
node_id = mod.edit_mode_pick()
check(node_id != -1, "Tab finds the Edit Mode node in the active Geometry Nodes modifier")

print("Move the top of the cube in the node's session")
bpy.context.view_layer.objects.active = ob
tab()
check(ob.mode == 'EDIT' and ob.data != base, "Tab enters Edit Mode on a session mesh")
check(not any(m.type == 'EDIT_MODE' for m in ob.modifiers), "no Edit Mode modifier was added")
check(mod.edit_mode_session_get() == node_id, "the node is the one being edited")
bm = bmesh.from_edit_mesh(ob.data)
check(len(bm.verts) == 8, "the session edits the mesh arriving at the node (8 vertices)")
for v in bm.verts:
    if v.co.z > 0.5:
        v.co.z += 0.5
bmesh.update_edit_mesh(ob.data)
tab()
check(ob.mode == 'OBJECT' and ob.data == base, "Tab leaves: original mesh back")
check([tuple(v.co) for v in base.vertices] == base_co, "base mesh untouched")
check(mod.edit_mode_session_get() == -1, "session ended")
check(mod.edit_mode_has_edits(id=node_id), "edits stored in the Geometry Nodes modifier")
moved = evaluated(ob)
check(moved["max_z"] == 2.5, "the move applies before the nodes after it (top at 1.5 + 1 = 2.5)")
check(evaluated(other)["max_z"] == 2.0 and not other_mod.edit_mode_has_edits(id=node_id),
      "another object using the same node group keeps its own (no) edits")

print("Extrude the top face")
tab()
select_only(ob, lambda f: f.normal.z > 0.5)
bpy.ops.mesh.extrude_region_move(TRANSFORM_OT_translate={"value": (0.0, 0.0, 0.5)})
tab()
ext = evaluated(ob)
check(ext["verts"] == 12 and ext["faces"] == 10 and ext["max_z"] == 3.0,
      f"topology edit stored ({ext['verts']} vertices, {ext['faces']} faces, top at {ext['max_z']})")

print("Save and reload")
path = os.path.join(tempfile.gettempdir(), "edit_mode_node_check.blend")
bpy.ops.wm.save_as_mainfile(filepath=path)
bpy.ops.wm.open_mainfile(filepath=path)
ob = bpy.data.objects["Cube"]
mod = ob.modifiers["GeometryNodes"]
check(evaluated(ob) == ext, "edits survive save and reload")
other = bpy.data.objects["Cube.001"]
check(evaluated(other)["max_z"] == 2.0, "the other object still has no edits after reload")

print("Which node Tab edits")
tree = mod.node_group
first = next(n for n in tree.nodes if n.bl_idname == 'GeometryNodeEditMode')
transform = next(n for n in tree.nodes if n.bl_idname == 'GeometryNodeTransform')
group_out = next(n for n in tree.nodes if n.bl_idname == 'NodeGroupOutput')
second = tree.nodes.new('GeometryNodeEditMode')
tree.links.new(transform.outputs[0], second.inputs[0])
tree.links.new(second.outputs[0], group_out.inputs[0])
tree.nodes.active = first
first_id = mod.edit_mode_pick()
tree.nodes.active = second
second_id = mod.edit_mode_pick()
tree.nodes.active = transform
check(first_id != second_id and first_id == node_id, "the active Edit Mode node is picked")
check(mod.edit_mode_pick() == second_id, "otherwise the one closest to the output")
second.mute = True
check(mod.edit_mode_pick() == first_id, "a muted Edit Mode node is skipped")
second.mute = False

print("Edit and Reset buttons")
bpy.context.view_layer.objects.active = ob
bpy.ops.object.edit_mode_node_edit(modifier=mod.name, node_id=second_id)
check(ob.mode == 'EDIT' and mod.edit_mode_session_get() == second_id, "Edit starts a session on that node")
tab()
check(ob.mode == 'OBJECT', "Tab leaves it")
bpy.ops.object.edit_mode_node_reset(modifier=mod.name, node_id=node_id)
check(not mod.edit_mode_has_edits(id=node_id), "Reset removes the stored edits")
check(evaluated(ob)["verts"] == 8 and evaluated(ob)["max_z"] == 2.0, "the node passes the cube through again")

print("Without Edit Mode nodes Tab behaves as before")
bpy.ops.mesh.primitive_cube_add(location=(-4.0, 0.0, 0.0))
plain_ob = bpy.context.active_object
plain_tree = bpy.data.node_groups.new("Plain Tree", 'GeometryNodeTree')
plain_tree.interface.new_socket("Geometry", in_out='INPUT', socket_type='NodeSocketGeometry')
plain_tree.interface.new_socket("Geometry", in_out='OUTPUT', socket_type='NodeSocketGeometry')
gi = plain_tree.nodes.new('NodeGroupInput')
go = plain_tree.nodes.new('NodeGroupOutput')
plain_tree.links.new(gi.outputs[0], go.inputs[0])
add_nodes_modifier(plain_ob, plain_tree)
tab()
check(plain_ob.mode == 'EDIT' and not any(m.type == 'EDIT_MODE' for m in plain_ob.modifiers),
      "no Edit Mode modifier or node: Blender's usual Edit Mode, nothing is added")
tab()
check(plain_ob.mode == 'OBJECT', "Tab leaves that level")

print("Removing the node")
bpy.context.view_layer.objects.active = ob
tab()
check(ob.mode == 'EDIT',
      "the second node was edited with 12 points arriving, now 8 (first node reset): found by ID, Tab edits it")
tab()
bpy.ops.object.edit_mode_node_reset(modifier=mod.name, node_id=second_id)
tab()
check(ob.mode == 'EDIT', "after resetting it, the second node can be edited again")
bm = bmesh.from_edit_mesh(ob.data)
for v in bm.verts:
    v.co.z += 0.25
bmesh.update_edit_mesh(ob.data)
tab()
check(evaluated(ob)["max_z"] == 2.25, "Tab edits the node closest to the output (moved up 0.25)")
group_in = next(n for n in tree.nodes if n.bl_idname == 'NodeGroupInput')
tree.nodes.remove(first)
tree.links.new(group_in.outputs[0], transform.inputs[0])
info = evaluated(ob)
check(info["verts"] == 8 and info["max_z"] == 2.25,
      "removing the first node: the other node's edits still apply (no crash)")

print("More points before the node, without stable IDs: the edits pause")
grid_tree = bpy.data.node_groups.new("Grid Tree", 'GeometryNodeTree')
grid_tree.interface.new_socket("Geometry", in_out='INPUT', socket_type='NodeSocketGeometry')
grid_tree.interface.new_socket("Geometry", in_out='OUTPUT', socket_type='NodeSocketGeometry')
grid = grid_tree.nodes.new('GeometryNodeMeshGrid')
grid.inputs["Vertices X"].default_value = 10
grid.inputs["Vertices Y"].default_value = 10
grid_edit = grid_tree.nodes.new('GeometryNodeEditMode')
grid_out = grid_tree.nodes.new('NodeGroupOutput')
grid_tree.links.new(grid.outputs["Mesh"], grid_edit.inputs[0])
grid_tree.links.new(grid_edit.outputs[0], grid_out.inputs[0])
bpy.ops.mesh.primitive_cube_add(location=(0.0, 6.0, 0.0))
grid_ob = bpy.context.active_object
grid_mod = add_nodes_modifier(grid_ob, grid_tree)
tab()
bm = bmesh.from_edit_mesh(grid_ob.data)
corner = max(bm.verts, key=lambda v: v.co.x + v.co.y * 1.001)
corner.co.z += 1.0
bm.normal_update()
bmesh.update_edit_mesh(grid_ob.data)
tab()
check(evaluated(grid_ob)["max_z"] == 1.0, "10 x 10 grid: the corner is raised")
grid.inputs["Vertices X"].default_value = 12
grid.inputs["Vertices Y"].default_value = 12
info = evaluated(grid_ob)
check(info["verts"] == 144 and info["max_z"] == 0.0,
      "12 x 12 grid: the edit pauses instead of raising another point")
tab()
check(grid_ob.mode == 'OBJECT', "Tab refuses to edit while the edits are paused")
grid.inputs["Vertices X"].default_value = 10
grid.inputs["Vertices Y"].default_value = 10
check(evaluated(grid_ob)["max_z"] == 1.0, "back to 10 x 10: the edit applies again")
bpy.ops.object.edit_mode_node_reset(modifier=grid_mod.name, node_id=grid_mod.edit_mode_pick())
grid.inputs["Vertices X"].default_value = 12
tab()
check(grid_ob.mode == 'EDIT', "after Reset the node can be edited at the new size")
tab()

print("Selected edges drive a Bevel node")
bevel_tree = bpy.data.node_groups.new("Bevel Tree", 'GeometryNodeTree')
bevel_tree.interface.new_socket("Geometry", in_out='INPUT', socket_type='NodeSocketGeometry')
bevel_tree.interface.new_socket("Geometry", in_out='OUTPUT', socket_type='NodeSocketGeometry')
b_in = bevel_tree.nodes.new('NodeGroupInput')
b_edit = bevel_tree.nodes.new('GeometryNodeEditMode')
b_bevel = bevel_tree.nodes.new('GeometryNodeMeshBevel')
b_out = bevel_tree.nodes.new('NodeGroupOutput')
bevel_tree.links.new(b_in.outputs[0], b_edit.inputs[0])
bevel_tree.links.new(b_edit.outputs["Geometry"], b_bevel.inputs["Mesh"])
bevel_tree.links.new(b_edit.outputs["Selected Edges"], b_bevel.inputs["Selection"])
bevel_tree.links.new(b_bevel.outputs["Mesh"], b_out.inputs[0])
bpy.ops.mesh.primitive_cube_add(location=(0.0, -6.0, 0.0))
bevel_ob = bpy.context.active_object
add_nodes_modifier(bevel_ob, bevel_tree)
check(evaluated(bevel_ob)["verts"] == 8, "nothing selected yet: the Bevel node bevels nothing")
tab()
bm = bmesh.from_edit_mesh(bevel_ob.data)
bm.select_mode = {'EDGE'}
for v in bm.verts:
    v.select_set(False)
for e in bm.edges:
    e.select_set(False)
edge = next(e for e in bm.edges if all(v.co.z > 0.5 and v.co.x > 0.5 for v in e.verts))
edge.select_set(True)
bm.select_flush_mode()
bm.normal_update()
bmesh.update_edit_mesh(bevel_ob.data)
tab()
info = evaluated(bevel_ob)
check(info["verts"] == 10 and info["faces"] == 7,
      f"one edge selected in the node: only it is bevelled ({info['verts']} points, {info['faces']} faces)")

print("Edit Mode after a Bevel node (Bevel copies the IDs of the points it splits)")
chain_tree = bpy.data.node_groups.new("Bevel Chain", 'GeometryNodeTree')
chain_tree.interface.new_socket("Geometry", in_out='INPUT', socket_type='NodeSocketGeometry')
chain_tree.interface.new_socket("Geometry", in_out='OUTPUT', socket_type='NodeSocketGeometry')
c_in = chain_tree.nodes.new('NodeGroupInput')
c_first = chain_tree.nodes.new('GeometryNodeEditMode')
c_bevel = chain_tree.nodes.new('GeometryNodeMeshBevel')
c_second = chain_tree.nodes.new('GeometryNodeEditMode')
c_out = chain_tree.nodes.new('NodeGroupOutput')
chain_tree.links.new(c_in.outputs[0], c_first.inputs[0])
chain_tree.links.new(c_first.outputs["Geometry"], c_bevel.inputs["Mesh"])
chain_tree.links.new(c_bevel.outputs["Mesh"], c_second.inputs[0])
chain_tree.links.new(c_second.outputs["Geometry"], c_out.inputs[0])
bpy.ops.mesh.primitive_cube_add(location=(0.0, -12.0, 0.0))
chain_ob = bpy.context.active_object
add_nodes_modifier(chain_ob, chain_tree)
chain_tree.nodes.active = c_first
tab()
select_only(chain_ob, lambda f: f.normal.z > 0.5)
bpy.ops.mesh.extrude_region_move(TRANSFORM_OT_translate={"value": (0.0, 0.0, 0.5)})
tab()
check(chain_ob.mode == 'OBJECT', "first node: top face extruded (it now gives the mesh IDs)")
bevelled = evaluated(chain_ob)
chain_tree.nodes.active = c_second
tab()
check(chain_ob.mode == 'EDIT', "second node, after the Bevel, can be edited")
select_only(chain_ob, lambda f: f.normal.z > 0.99 and f.calc_center_median().z > 1.4)
bpy.ops.mesh.delete(type='FACE')
tab()
after = evaluated(chain_ob)
check(chain_ob.mode == 'OBJECT' and after["faces"] == bevelled["faces"] - 1,
      f"a face deleted after the Bevel ({bevelled['faces']} -> {after['faces']} faces)")
tab()
tab()
check(chain_ob.mode == 'OBJECT' and evaluated(chain_ob) == after, "editing it again and leaving: no crash")

print("A session survives saving and reloading the file")
chain_name = chain_ob.name
tab()
session_id = chain_ob.modifiers["GeometryNodes"].edit_mode_session_get()
check(session_id != -1, "editing the node again")
path = os.path.join(tempfile.gettempdir(), "edit_mode_node_session_check.blend")
bpy.ops.wm.save_as_mainfile(filepath=path)
bpy.ops.wm.open_mainfile(filepath=path)
chain_ob = bpy.data.objects[chain_name]
bpy.context.view_layer.objects.active = chain_ob
check(chain_ob.modifiers["GeometryNodes"].edit_mode_session_get() == session_id,
      "the node is still the one being edited after reload")
tab()
check(chain_ob.mode == 'OBJECT' and chain_ob.modifiers["GeometryNodes"].edit_mode_session_get() == -1,
      "Tab leaves the session")
check(evaluated(chain_ob) == after, "the result is the same as before")

print()
print("RESULT:", "ALL PASSED" if not failures else f"{len(failures)} FAILED")
for f in failures:
    print("  -", f)
# A non-zero exit code makes the test fail when run by CTest.
sys.exit(1 if failures else 0)
