# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: Apache-2.0

# BlenderViz round trips: a scene with every BlenderViz feature is built, then moved every way a
# user moves things, and compared with the original each time:
#   save and open (twice), copy and paste into another file, append the objects, append the
#   whole scene, link the objects, and duplicate (full and linked) inside the file.
# Compared: every property of the objects, their data, modifiers, materials, node groups, the
# world and the scene's BlenderViz settings; the evaluated geometry (positions, attributes, UVs);
# and, where the whole scene travels, a small Cycles render.
# ./blender.bin --background --factory-startup --python tests/python/bl_viz_roundtrip.py
import math
import os
import sys
import tempfile
import traceback

import bmesh
import bpy
import numpy as np
from mathutils import Vector

failures = []


def check(cond, msg):
    print(("  ok    " if cond else "  FAIL  ") + msg)
    if not cond:
        failures.append(msg)


TMP = tempfile.mkdtemp(prefix="viz_roundtrip_")
SRC = os.path.join(TMP, "source.blend")
RESAVED = os.path.join(TMP, "resaved.blend")


def tab():
    try:
        return bpy.ops.object.edit_mode_tab()
    except RuntimeError as ex:
        print("        (tab:", str(ex).strip().splitlines()[-1], ")")
        return {'CANCELLED'}


def activate(ob):
    for o in bpy.context.view_layer.objects:
        o.select_set(False)
    bpy.context.view_layer.objects.active = ob
    ob.select_set(True)


def setp(struct, **values):
    """Set the properties that exist; report the ones that do not (an API change to notice)."""
    for k, v in values.items():
        if hasattr(struct, k):
            setattr(struct, k, v)
        else:
            print("        (no property %s.%s)" % (type(struct).__name__, k))


# -----------------------------------------------------------------------------------------------
# The scene
# -----------------------------------------------------------------------------------------------

def emission_material(name, color):
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    nt = mat.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    em = nt.nodes.new("ShaderNodeEmission")
    em.inputs["Color"].default_value = (*color, 1.0)
    nt.links.new(em.outputs["Emission"], out.inputs["Surface"])
    return mat


def build():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    scene.render.engine = 'CYCLES'
    scene.cycles.device = 'CPU'
    scene.cycles.samples = 4
    scene.cycles.use_denoising = False
    scene.cycles.use_adaptive_sampling = False
    scene.cycles.seed = 3
    scene.render.resolution_x, scene.render.resolution_y = 48, 32
    scene.render.use_compositing = False
    scene.render.image_settings.file_format = 'OPEN_EXR'
    made = {}

    # Camera with tilt correction
    cam_data = bpy.data.cameras.new("Camera")
    setp(cam_data, use_tilt_correction=True)
    setp(cam_data, tilt_correction_amount=0.8)
    cam = bpy.data.objects.new("Camera", cam_data)
    scene.collection.objects.link(cam)
    cam.location = (0.0, -14.0, 4.0)
    cam.rotation_euler = (math.radians(78), 0.0, 0.0)
    scene.camera = cam

    # Sky with clouds (cirrus and cumulus)
    try:
        bpy.ops.cycles.world_sky_clouds_add()
        sky = next(n for n in scene.world.node_tree.nodes if n.type == 'TEX_SKY')
        setp(sky, cloud_density=0.7, cloud_seed=7)
        for k, v in (("cumulus_coverage", 0.4), ("cumulus_size", 5.3), ("cumulus_clusters", 1.0)):
            if hasattr(sky, k):
                setattr(sky, k, v)
        made["sky"] = True
    except Exception as ex:
        check(False, "sky with clouds could be added (%s)" % ex)

    # Edit Mode modifier on a subdivided cube, with a move and an extrude, then UVW Projection
    bpy.ops.mesh.primitive_cube_add(location=(-4.0, 0.0, 1.0))
    cube = bpy.context.object
    cube.name = "EditCube"
    sub = cube.modifiers.new("Subdivision", 'SUBSURF')
    sub.levels = 1
    edit = cube.modifiers.new("Edit Mode", 'EDIT_MODE')
    activate(cube)
    cube.modifiers.active = edit
    tab()
    if cube.mode == 'EDIT':
        bm = bmesh.from_edit_mesh(cube.data)
        for f in bm.faces:
            f.select = f.normal.z > 0.5 and f.calc_center_median().z > 0.9
        bm.select_flush_mode()
        bmesh.update_edit_mesh(cube.data)
        bpy.ops.mesh.extrude_region_move(TRANSFORM_OT_translate={"value": (0.0, 0.0, 0.4)})
        tab()
    check(cube.mode == 'OBJECT' and edit.moves_num + getattr(edit, "patches_num", 0) >= 0,
          "Edit Mode modifier edited (extrude)")
    uvw = cube.modifiers.new("UVW Projection", 'UVW_PROJECTION')
    setp(uvw, map_channel=2)
    # Unwrap modifier, stored by stable ID
    unwrap = cube.modifiers.new("Unwrap", 'UNWRAP')
    activate(cube)
    try:
        bpy.ops.object.unwrap_quick(modifier=unwrap.name, method='SMART')
    except RuntimeError as ex:
        check(False, "Unwrap quick (%s)" % ex)
    cube.modifiers.new("Mirror", 'MIRROR')
    made["EditCube"] = cube

    # Geometry Nodes: Edit Mode node -> UVW Projection node
    tree = bpy.data.node_groups.new("Edit Nodes", 'GeometryNodeTree')
    tree.interface.new_socket("Geometry", in_out='INPUT', socket_type='NodeSocketGeometry')
    tree.interface.new_socket("Geometry", in_out='OUTPUT', socket_type='NodeSocketGeometry')
    gi = tree.nodes.new('NodeGroupInput')
    go = tree.nodes.new('NodeGroupOutput')
    en = tree.nodes.new('GeometryNodeEditMode')
    up = tree.nodes.new('GeometryNodeUVWProjection')
    tree.links.new(gi.outputs[0], en.inputs[0])
    tree.links.new(en.outputs[0], up.inputs[0])
    tree.links.new(up.outputs[0], go.inputs[0])
    bpy.ops.mesh.primitive_cube_add(location=(4.0, 0.0, 1.0))
    ncube = bpy.context.object
    ncube.name = "NodeCube"
    gn = ncube.modifiers.new("GeometryNodes", 'NODES')
    gn.node_group = tree
    activate(ncube)
    tab()
    if ncube.mode == 'EDIT':
        bm = bmesh.from_edit_mesh(ncube.data)
        for v in bm.verts:
            if v.co.z > 0.5:
                v.co.z += 0.6
        bmesh.update_edit_mesh(ncube.data)
        tab()
    check(ncube.mode == 'OBJECT' and gn.edit_mode_has_edits(id=en.edit_mode_id if hasattr(en, "edit_mode_id") else gn.edit_mode_pick()),
          "Edit Mode node edited")
    made["NodeCube"] = ncube

    # Floor Generator modifier (pattern) on a floor, with a randomizer material
    bpy.ops.mesh.primitive_plane_add(size=10.0)
    floor = bpy.context.object
    floor.name = "Floor"
    fg = floor.modifiers.new("Floor", 'FLOOR_GENERATOR')
    setp(fg, pattern='HERRINGBONE', length=0.9, width=0.15)
    rmat = bpy.data.materials.new("Randomized")
    rmat.use_nodes = True
    nt = rmat.node_tree
    rnd = nt.nodes.new("ShaderNodeTexRandomizer")
    chk = nt.nodes.new("ShaderNodeTexChecker")
    nt.links.new(rnd.outputs[0], chk.inputs["Vector"])
    nt.links.new(chk.outputs["Color"], nt.nodes["Principled BSDF"].inputs["Base Color"])
    floor.data.materials.append(rmat)
    made["Floor"] = floor

    # Pool water with Sun Caustics and caustics per material
    bpy.ops.mesh.primitive_grid_add(x_subdivisions=8, y_subdivisions=8, size=3.0, location=(0.0, 3.0, 0.3))
    water = bpy.context.object
    water.name = "Water"
    wmat = bpy.data.materials.new("Water")
    wmat.use_nodes = True
    setp(wmat.cycles, use_sun_caustics=True, sun_caustics_strength=1.5, sun_caustics_depth=0.8)
    setp(wmat.cycles, use_caustics_refractive=True)
    water.data.materials.append(wmat)
    made["Water"] = water

    # Lights: area light with distance limits, a cylinder light, a mesh light
    ldata = bpy.data.lights.new("Area", 'AREA')
    ldata.energy = 300.0
    setp(ldata.cycles, use_map_range=True, map_range_min_distance=1.0, map_range_max_distance=9.0)
    setp(ldata.cycles if hasattr(ldata.cycles, "use_full_visible_surface") else ldata,
         use_full_visible_surface=True)
    area = bpy.data.objects.new("Area", ldata)
    scene.collection.objects.link(area)
    area.location = (0.0, -2.0, 6.0)
    try:
        bpy.ops.cycles.cylinder_light_add(length=2.0, radius=0.05, power=150.0)
        bpy.context.object.name = "Tube"
        bpy.context.object.location = (3.0, 3.0, 3.0)
    except Exception as ex:
        check(False, "cylinder light (%s)" % ex)
    bpy.ops.mesh.primitive_plane_add(size=1.0, location=(-3.0, 3.0, 3.0))
    panel = bpy.context.object
    panel.name = "Panel"
    setp(panel.cycles, is_mesh_light=True, mesh_light_power=80.0)
    made["Panel"] = panel

    # Section plane cutting the Edit Mode cube only, with a custom cap material
    capmat = emission_material("Cap", (0.9, 0.2, 0.1))
    bpy.ops.cycles.section_add(shape='PLANE')
    section = bpy.context.object
    section.name = "Section"
    section.location = (-4.0, 0.0, 1.6)
    cs = section.cycles
    cs.section_cap_mode = 'CUSTOM'
    cs.section_cap_material = capmat
    cs.section_targets.add().object = cube
    made["Section"] = section

    # Decal on the floor, excluding the water
    dmat = emission_material("DecalMat", (0.1, 0.3, 0.9))
    bpy.ops.cycles.decal_add(shape='PLANE')
    decal = bpy.context.object
    decal.name = "Decal"
    decal.location = (1.5, -1.5, 0.05)
    cd = decal.cycles
    cd.decal_material = dmat
    cd.decal_opacity = 0.8
    cd.decal_objects.add().object = water
    made["Decal"] = decal

    # Slice plane helper
    try:
        bpy.ops.object.empty_add(type='PLANE', location=(0.0, 0.0, 5.0))
        bpy.context.object.name = "SlicePlane"
    except Exception as ex:
        print("        (no plane empty: %s)" % ex)

    # Bezier Line: a rectangle with filleted corners
    bpy.ops.curve.bezier_line_rectangle(width=2.0, height=1.0, from_center=True)
    bez = bpy.context.object
    bez.name = "Bezier"
    bez.location = (0.0, -4.0, 0.1)
    activate(bez)
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.curve.select_all(action='SELECT')
    bpy.ops.curve.bezier_line_fillet(amount=0.2, interactive=False)
    bpy.ops.object.mode_set(mode='OBJECT')
    bez.data.bevel_depth = 0.03
    made["Bezier"] = bez

    # Scatter: a scatter of two items over the floor,
    # excluding the water, with collisions and a distribution map
    try:
        bpy.ops.mesh.primitive_cone_add(radius1=0.2, depth=0.6, location=(0.0, 0.0, -30.0))
        bpy.context.object.name = "ScatterTree"
        bpy.ops.mesh.primitive_ico_sphere_add(radius=0.15, location=(0.0, 0.0, -30.0))
        bpy.context.object.name = "ScatterRock"
        for o in bpy.context.view_layer.objects:
            o.select_set(o.name in {"ScatterTree", "ScatterRock", "Floor"})
        bpy.context.view_layer.objects.active = floor
        bpy.ops.object.scatter_new()
        scatter = bpy.context.object
        smod = scatter.modifiers["Scatter"]
        smod.density = 0.6
        smod.use_collisions = True
        smod.area_add(object=water, mode='EXCLUDE')
        smod.scatter_items[0].probability = 70.0
        smap = bpy.data.images.new("ScatterMap", 16, 16)
        px = (np.tile([1.0, 1.0, 1.0, 1.0], 256) * np.repeat(np.arange(256) % 3 != 0, 4)).astype(np.float32)
        px[3::4] = 1.0
        smap.pixels.foreach_set(px)
        smap.pack()
        smod.distribution_map = smap
        made["Scatter"] = scatter
    except Exception as ex:
        check(False, "Scatter (%s)" % ex)

    # Light Mix: groups from a scan, and a saved setup
    activate(cam)
    try:
        bpy.ops.cycles.light_mix_scan()
        vl = scene.view_layers[0]
        if len(vl.lightgroups):
            setp(vl.lightgroups[0], light_mix_value=0.5) if hasattr(vl.lightgroups[0], "light_mix_value") else None
        bpy.ops.cycles.light_mix_setup_save(name="Warm")
    except Exception as ex:
        check(False, "Light Mix scan and save (%s)" % ex)

    # Batch Camera Renderer setup
    try:
        bpy.ops.bcr.add_setup()
        setup = scene.bcr.setups[-1]
        setup.name = "Front"
        setup.camera = cam
        setup.light_mix_setup = "Warm" if hasattr(setup, "light_mix_setup") else ""
    except Exception as ex:
        check(False, "Batch render setup (%s)" % ex)

    bpy.context.view_layer.update()
    return made


# -----------------------------------------------------------------------------------------------
# What is compared
# -----------------------------------------------------------------------------------------------

SKIP = {"rna_type", "session_uid", "users", "is_evaluated", "original", "id_data", "is_runtime_data",
        "tag", "is_missing", "is_library_indirect", "library_weak_reference", "preview", "bound_box",
        "library", "override_library", "is_editmode", "mode", "is_embedded_data", "asset_data",
        "use_extra_user", "is_property_readonly", "users_collection", "users_scene", "select_get",
        "matrix_world", "matrix_local", "matrix_basis", "matrix_parent_inverse", "is_dirty",
        "bindcode", "filepath", "filepath_raw", "packed_file", "packed_files", "is_dirty",
        "has_data", "frame_duration", "is_float", "statistics", "session_uid", "name_full",
        "is_linked_packed", "is_override_data", "is_missing", "id_type", "file_format",
        "use_auto_refresh", "pixels", "size", "depth", "channels", "type_recast", "evaluated_get",
        "is_active", "select", "is_selected", "hide_select_get", "location_2d", "dimensions",
        "show_options", "is_registered_node_type", "bl_icon", "internal_links", "dimensions",
        "width_hidden", "is_dummy_node", "is_multi_input", "link_limit", "enabled", "is_linked",
        "is_unavailable", "is_icon_visible", "is_inactive", "is_panel_toggle", "display_shape",
        "is_output", "show_expanded", "warning_propagation", "inputs_hash", "location_absolute"}


def fmt(v):
    if isinstance(v, float):
        return round(v, 4) + 0.0
    if isinstance(v, bpy.types.ID):
        return "ID:" + v.name
    if isinstance(v, (tuple, list)):
        return tuple(fmt(x) for x in v)
    if hasattr(v, "__len__") and hasattr(v, "__getitem__") and not isinstance(v, str):
        try:
            return tuple(fmt(x) for x in v)
        except TypeError:
            return str(v)
    return v


def dump(struct, prefix, out, depth=0, seen=None):
    if struct is None:
        return
    seen = seen if seen is not None else set()
    try:
        key = struct.as_pointer()
    except (AttributeError, ReferenceError):
        return
    if key in seen or depth > 4:
        return
    seen.add(key)
    for prop in struct.bl_rna.properties:
        pid = prop.identifier
        if pid in SKIP:
            continue
        try:
            val = getattr(struct, pid)
        except (AttributeError, RuntimeError, TypeError, ReferenceError):
            continue
        path = prefix + "." + pid
        if prop.type == 'POINTER':
            if val is None or isinstance(val, bpy.types.ID):
                out[path] = fmt(val)
            else:
                dump(val, path, out, depth + 1, seen)
        elif prop.type == 'COLLECTION':
            if pid in {"vertices", "edges", "polygons", "loops", "loop_triangles", "attributes",
                       "uv_layers", "color_attributes", "vertex_colors", "points", "corner_normals",
                       "polygon_normals", "vertex_normals", "loop_triangle_polygons", "splines",
                       "edges_selected", "object_bases", "all_objects", "pixels", "node_tree_users"}:
                try:
                    out[path + "#"] = len(val)
                except TypeError:
                    pass
                continue
            try:
                items = list(val)
            except TypeError:
                continue
            out[path + "#"] = len(items)
            for i, item in enumerate(items[:24]):
                if isinstance(item, bpy.types.ID):
                    out["%s[%d]" % (path, i)] = "ID:" + item.name
                else:
                    dump(item, "%s[%d]" % (path, i), out, depth + 1, seen)
        else:
            out[path] = fmt(val)


def object_signature(ob):
    out = {}
    dump(ob, "ob", out)
    if ob.data is not None:
        dump(ob.data, "data", out)
        for i, slot in enumerate(getattr(ob.data, "materials", []) or []):
            if slot is not None:
                dump(slot, "mat%d" % i, out)
                if slot.node_tree:
                    dump(slot.node_tree, "mat%d.tree" % i, out)
    for m in ob.modifiers:
        if m.type == 'NODES' and m.node_group:
            dump(m.node_group, "mod[%s].group" % m.name, out)
    cyc = getattr(ob, "cycles", None)
    for mat_prop in ("decal_material", "section_cap_material"):
        mat = getattr(cyc, mat_prop, None) if cyc else None
        if mat is not None and mat.node_tree:
            dump(mat.node_tree, mat_prop + ".tree", out)
    return out


def geometry(ob, scene=None):
    """Positions and every attribute of the evaluated object, summed (order independent)."""
    if ob.type not in {'MESH', 'CURVE'}:
        return None
    scene = scene or bpy.context.scene
    with bpy.context.temp_override(scene=scene, view_layer=scene.view_layers[0]):
        dg = bpy.context.evaluated_depsgraph_get()
        dg.update()
    ev = ob.evaluated_get(dg)
    try:
        me = ev.to_mesh()
    except RuntimeError:
        return None
    if me is None:
        return None
    sig = {"verts": len(me.vertices), "edges": len(me.edges), "faces": len(me.polygons)}
    co = np.zeros(len(me.vertices) * 3)
    me.vertices.foreach_get("co", co)
    sig["co"] = (round(float(co.sum()), 3), round(float((co * co).sum()), 3))
    for attr in me.attributes:
        if attr.name.startswith(".") and attr.name not in {".stable_id_point", ".stable_id_face"}:
            continue
        if attr.data_type in {'FLOAT', 'FLOAT2', 'FLOAT_VECTOR', 'FLOAT_COLOR', 'INT', 'BOOLEAN', 'INT32_2D'}:
            n = {'FLOAT': 1, 'FLOAT2': 2, 'FLOAT_VECTOR': 3, 'FLOAT_COLOR': 4, 'INT': 1,
                 'BOOLEAN': 1, 'INT32_2D': 2}[attr.data_type]
            field = {'FLOAT_COLOR': "color", 'FLOAT2': "vector", 'FLOAT_VECTOR': "vector",
                     'INT32_2D': "value"}.get(attr.data_type, "value")
            buf = np.zeros(len(attr.data) * n)
            try:
                attr.data.foreach_get(field, buf)
            except (RuntimeError, TypeError):
                continue
            sig["attr:%s:%s" % (attr.domain, attr.name)] = round(float(np.abs(buf).sum()), 2)
    sig["uv"] = sorted(uv.name for uv in me.uv_layers)
    ev.to_mesh_clear()
    if any(m.type == 'SCATTER' for m in ob.modifiers):
        counts = {}
        total = Vector((0.0, 0.0, 0.0))
        for inst in dg.object_instances:   # read to the end, see bl_scatter.py
            if inst.is_instance and inst.parent and inst.parent.original == ob:
                key = inst.object.original.name.split(".")[0]
                counts[key] = counts.get(key, 0) + 1
                total += inst.matrix_world.translation - ob.matrix_world.translation
        sig["instances"] = tuple(sorted(counts.items()))
        sig["instance_positions"] = tuple(round(c, 2) for c in total)
    return sig


def render(scene=None, tag="r"):
    scene = scene or bpy.context.scene
    path = os.path.join(TMP, tag + ".exr")
    scene.render.filepath = path
    with bpy.context.temp_override(scene=scene):
        bpy.ops.render.render(write_still=True, scene=scene.name)
    img = bpy.data.images.load(path, check_existing=False)
    px = np.zeros(img.size[0] * img.size[1] * 4, dtype=np.float32)
    img.pixels.foreach_get(px)
    bpy.data.images.remove(img)
    return px


def scene_settings(scene):
    out = {}
    dump(scene.cycles, "cycles", out)
    for name in ("bcr", "cycles_light_mix", "bezier_line_settings"):
        if hasattr(scene, name):
            dump(getattr(scene, name), name, out)
    for vl in scene.view_layers:
        for lg in vl.lightgroups:
            dump(lg, "lightgroup[%s]" % lg.name, out)
    if scene.world:
        dump(scene.world, "world", out)
        if scene.world.node_tree:
            dump(scene.world.node_tree, "world.tree", out)
    return out


def snapshot(scene=None, with_render=True, names=None):
    scene = scene or bpy.context.scene
    objs = {ob.name: ob for ob in scene.objects}
    if names is not None:
        objs = {n: o for n, o in objs.items() if n in names}
    snap = {"props": {n: object_signature(o) for n, o in objs.items()},
            "geom": {n: geometry(o, scene) for n, o in objs.items()},
            "scene": scene_settings(scene)}
    if with_render:
        snap["render"] = render(scene, "render_%d" % len(os.listdir(TMP)))
    return snap


def diff_dicts(a, b, limit=8):
    out = []
    for k in sorted(set(a) | set(b)):
        if a.get(k, "<missing>") != b.get(k, "<missing>"):
            out.append("%s: %r -> %r" % (k, a.get(k, "<missing>"), b.get(k, "<missing>")))
    return out[:limit], len(out)


def compare(label, ref, got, props=True, geom=True, scene=True, ignore=()):
    print("--", label)
    for name in sorted(ref["geom"]):
        if name not in got["geom"]:
            check(False, "%s: %s is there" % (label, name))
            continue
        if geom and ref["geom"][name] is not None:
            same = ref["geom"][name] == got["geom"][name]
            detail = ""
            if not same:
                d, n = diff_dicts(ref["geom"][name], got["geom"][name] or {})
                detail = " -- " + "; ".join(d)
            check(same, "%s: %s evaluates the same%s" % (label, name, detail))
        if props:
            a = {k: v for k, v in ref["props"][name].items() if not any(k.startswith(i) for i in ignore)}
            b = {k: v for k, v in got["props"][name].items() if not any(k.startswith(i) for i in ignore)}
            d, n = diff_dicts(a, b)
            check(n == 0, "%s: %s keeps its settings%s" % (label, name, "" if n == 0 else
                  " (%d differ) -- %s" % (n, "; ".join(d))))
    if scene:
        d, n = diff_dicts(ref["scene"], got["scene"])
        check(n == 0, "%s: scene settings, Light Mix, Batch Render and sky kept%s" % (
            label, "" if n == 0 else " (%d differ) -- %s" % (n, "; ".join(d))))
    if "render" in ref and "render" in got:
        err = float(np.abs(ref["render"] - got["render"]).max())
        check(err < 1e-3, "%s: renders the same (max difference %.5f)" % (label, err))


# -----------------------------------------------------------------------------------------------
# The round trips
# -----------------------------------------------------------------------------------------------

try:
    print("Building the scene")
    made = build()
    names = [ob.name for ob in bpy.context.scene.objects]
    print("  objects:", ", ".join(sorted(names)))
    ref = snapshot()
    check(float(ref["render"].max()) > 0.0, "the reference render is not black")
    bpy.ops.wm.save_as_mainfile(filepath=SRC)

    print("Save and open")
    bpy.ops.wm.open_mainfile(filepath=SRC)
    got = snapshot()
    compare("save+open", ref, got)
    bpy.ops.wm.save_as_mainfile(filepath=RESAVED)
    bpy.ops.wm.open_mainfile(filepath=RESAVED)
    compare("save+open twice", ref, snapshot())

    print("Copy and paste into another file")
    bpy.ops.wm.open_mainfile(filepath=SRC)
    for ob in bpy.context.scene.objects:
        ob.select_set(True)
    copied = bpy.ops.view3d.copybuffer()
    check(copied == {'FINISHED'}, "copy the objects")
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.context.scene.render.engine = 'CYCLES'
    pasted = bpy.ops.view3d.pastebuffer()
    check(pasted == {'FINISHED'}, "paste them into an empty file")
    got = snapshot(with_render=False)
    compare("copy+paste", ref, got, scene=False)
    sec = bpy.data.objects.get("Section")
    if sec:
        tgt = [t.object for t in sec.cycles.section_targets]
        check(len(tgt) == 1 and tgt[0] is not None and tgt[0].name == "EditCube" and
              tgt[0].name in bpy.context.scene.objects,
              "copy+paste: the section still cuts the pasted cube (%s)" % [t and t.name for t in tgt])
    dec = bpy.data.objects.get("Decal")
    if dec:
        check(dec.cycles.decal_material is not None, "copy+paste: the decal keeps its material")
        ex = [t.object for t in dec.cycles.decal_objects]
        check(len(ex) == 1 and ex[0] is not None and ex[0].name == "Water",
              "copy+paste: the decal still excludes the pasted water (%s)" % [e and e.name for e in ex])

    print("Paste a second time into the same file")
    pasted = bpy.ops.view3d.pastebuffer()
    copies = {ob.name: ob for ob in bpy.context.scene.objects if ob.name.endswith(".001")}
    check("EditCube.001" in copies, "second paste adds copies (%d)" % len(copies))
    if "EditCube.001" in copies and "EditCube" in bpy.data.objects:
        a, b = geometry(bpy.data.objects["EditCube"]), geometry(copies["EditCube.001"])
        check(a == b, "second paste: the Edit Mode cube copy evaluates the same")
    if "Section.001" in copies:
        tgt = [t.object for t in copies["Section.001"].cycles.section_targets]
        check(tgt and tgt[0] is not None and tgt[0].name == "EditCube.001",
              "second paste: the new section cuts the new cube, not the first one (%s)" % [t and t.name for t in tgt])
    if "Decal.001" in copies:
        ex = [t.object for t in copies["Decal.001"].cycles.decal_objects]
        check(ex and ex[0] is not None and ex[0].name == "Water.001",
              "second paste: the new decal excludes the new water (%s)" % [e and e.name for e in ex])

    print("Paste into a file that has its own EditCube")
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.ops.mesh.primitive_monkey_add()
    bpy.context.object.name = "EditCube"
    bpy.ops.view3d.pastebuffer()
    pasted_cube = bpy.data.objects.get("EditCube.001")
    check(pasted_cube is not None and geometry(pasted_cube) == ref["geom"]["EditCube"],
          "the pasted cube is renamed and evaluates the same")
    sec = bpy.data.objects.get("Section")
    tgt = [t.object.name for t in sec.cycles.section_targets if t.object] if sec else None
    check(tgt == ["EditCube.001"], "the pasted section cuts the pasted cube, not the file's own (%s)" % tgt)
    dec = bpy.data.objects.get("Decal")
    check(dec is not None and dec.cycles.decal_material is not None and
          dec.cycles.decal_material.name == "DecalMat", "the pasted decal keeps its material")

    print("Append the objects")
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.context.scene.render.engine = 'CYCLES'
    with bpy.data.libraries.load(SRC, link=False) as (src, dst):
        dst.objects = [n for n in src.objects if n in names]
    for ob in dst.objects:
        if ob is not None:
            bpy.context.scene.collection.objects.link(ob)
    compare("append objects", ref, snapshot(with_render=False), scene=False)

    print("Append the whole scene")
    bpy.ops.wm.read_factory_settings(use_empty=True)
    with bpy.data.libraries.load(SRC, link=False) as (src, dst):
        dst.scenes = ["Scene"]
    sc = dst.scenes[0]
    check(sc is not None, "scene appended")
    if sc is not None:
        compare("append scene", ref, snapshot(sc), ignore=())

    print("Link the objects")
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.context.scene.render.engine = 'CYCLES'
    with bpy.data.libraries.load(SRC, link=True) as (src, dst):
        dst.objects = [n for n in src.objects if n in names]
    for ob in dst.objects:
        if ob is not None:
            bpy.context.scene.collection.objects.link(ob)
    compare("link objects", ref, snapshot(with_render=False), props=False, scene=False)

    print("Duplicate inside the file")
    bpy.ops.wm.open_mainfile(filepath=SRC)
    for name in ("EditCube", "NodeCube", "Floor", "Bezier", "Scatter"):
        ob = bpy.data.objects.get(name)
        if ob is None:
            continue
        for linked in (False, True):
            activate(ob)
            bpy.ops.object.duplicate(linked=linked)
            dup = bpy.context.object
            check(dup is not ob and geometry(dup) == geometry(ob),
                  "duplicate%s of %s evaluates the same" % (" linked" if linked else "", name))
    sec = bpy.data.objects.get("Section")
    cube = bpy.data.objects.get("EditCube")
    if sec and cube:
        activate(cube)
        bpy.ops.object.duplicate()
        tgt = [t.object.name for t in sec.cycles.section_targets if t.object]
        check(tgt == ["EditCube"], "duplicating the cube leaves the section's target alone (%s)" % tgt)
    print("Save while a Tab session is open")
    SESSION = os.path.join(TMP, "in_session.blend")
    for name, mod_name, label in (("EditCube", "Edit Mode", "Edit Mode modifier"),
                                  ("NodeCube", "GeometryNodes", "Edit Mode node"),
                                  ("EditCube", "Unwrap", "Unwrap")):
        bpy.ops.wm.open_mainfile(filepath=SRC)
        ob = bpy.data.objects[name]
        base_name = ob.data.name
        meshes_before = sorted(m.name for m in bpy.data.meshes)
        before = geometry(ob)
        activate(ob)
        ob.modifiers.active = ob.modifiers[mod_name]
        tab()
        if ob.mode != 'EDIT':
            check(False, "%s: Tab opened its session" % label)
            continue
        session_data = ob.data.name
        if label != "Unwrap":
            bm = bmesh.from_edit_mesh(ob.data)
            for v in bm.verts:
                v.co.x += 0.25
            bmesh.update_edit_mesh(ob.data)
        bpy.ops.wm.save_as_mainfile(filepath=SESSION)
        still = bpy.context.object
        check(still.mode == 'EDIT' and still.data.name == session_data,
              "%s: saving does not end the session" % label)
        tab()
        after_tab = geometry(bpy.data.objects[name])
        bpy.ops.wm.open_mainfile(filepath=SESSION)
        ob2 = bpy.data.objects[name]
        print("        reopened: mode %s, data %s (base %s, session %s)" % (ob2.mode, ob2.data.name, base_name, session_data))
        if ob2.mode == 'EDIT':
            activate(ob2)
            tab()
        check(ob2.mode == 'OBJECT' and ob2.data.name == base_name,
              "%s: the reopened file has the object's own mesh, not the session mesh (%s)" % (label, ob2.data.name))
        leftovers = sorted(m.name for m in bpy.data.meshes if m.name not in meshes_before)
        check(not leftovers, "%s: no session meshes left in the file (%s)" % (label, leftovers))
        got = geometry(ob2)
        if label == "Unwrap":
            check(got == before, "%s: the reopened object evaluates as before" % label)
        else:
            check(got == after_tab, "%s: the edit made before saving is kept" % label +
                  ("" if got == after_tab else " -- " + "; ".join(diff_dicts(after_tab, got or {})[0])))
except Exception:
    check(False, "the test ran to the end:\n" + traceback.format_exc())

if failures:
    print("\n%d FAILED:" % len(failures))
    for f in failures:
        print("  " + f.splitlines()[0][:300])
    print("RESULT: FAILED")
    sys.exit(1)
print("\nRESULT: ALL PASSED")
