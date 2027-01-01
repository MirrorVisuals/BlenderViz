# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""BlenderViz: Light Bake for real-time engines (experimental).

Bakes the light of every light group on its own with Cycles, all objects in one atlas, and exports
the meshes with the matching UV map. An engine multiplies each picture by a slider and adds them up,
so lights can still be dimmed and switched although they are baked.

The bake runs in a second Blender, in the background, on a temporary copy of the file. The open
scene is never changed.
"""

import json
import math
import os
import queue
import shutil
import subprocess
import tempfile
import threading

import bpy
from bpy.props import BoolProperty, EnumProperty, IntProperty, PointerProperty, StringProperty
from bpy.types import Operator, Panel, PropertyGroup

UV_LIGHT = "Light"
UV_RENDER = "_Render"
TAG = "LIGHT_BAKE "
SMART_ANGLE = math.radians(66)
MAX_FACES_TOTAL = 2000000
GEOMETRY = {'MESH', 'CURVE', 'SURFACE', 'FONT'}


class LightBakeError(Exception):
    pass


# -----------------------------------------------------------------------------
# Node helpers


def _nodes(tree):
    """All nodes of a tree, with those inside of groups. Yields (tree, node)."""
    for node in tree.nodes:
        yield tree, node
        if node.type == 'GROUP' and node.node_tree:
            yield from _nodes(node.node_tree)


def _groups_single_user(tree):
    for node in tree.nodes:
        if node.type == 'GROUP' and node.node_tree:
            node.node_tree = node.node_tree.copy()
            _groups_single_user(node.node_tree)


def _material_copy(mat):
    mat = mat.copy()
    if mat.node_tree:
        _groups_single_user(mat.node_tree)
    return mat


def _emission_sockets(mat):
    """(tree, socket) of every strength that makes the material glow."""
    if not (mat and mat.node_tree):
        return []
    result = []
    for tree, node in _nodes(mat.node_tree):
        if node.type == 'EMISSION':
            sock, color = node.inputs["Strength"], node.inputs["Color"]
        elif node.type == 'BSDF_PRINCIPLED':
            sock, color = node.inputs["Emission Strength"], node.inputs["Emission Color"]
        else:
            continue
        if not color.is_linked and max(color.default_value[:3]) <= 0.0:
            continue
        if sock.is_linked or sock.default_value != 0.0:
            result.append((tree, sock))
    return result


def _is_glass(mat):
    """Clear materials have no diffuse light to bake."""
    if not (mat and mat.node_tree):
        return False
    glass = solid = False
    for _tree, node in _nodes(mat.node_tree):
        if node.type == 'BSDF_PRINCIPLED':
            sock = node.inputs["Transmission Weight"]
            if not sock.is_linked and sock.default_value > 0.5:
                glass = True
            else:
                solid = True
        elif node.type in {'BSDF_GLASS', 'BSDF_REFRACTION'}:
            glass = True
        elif node.type in {'BSDF_DIFFUSE', 'BSDF_METALLIC', 'BSDF_GLOSSY', 'EMISSION', 'SUBSURFACE_SCATTERING'}:
            solid = True
    return glass and not solid


# -----------------------------------------------------------------------------
# Light groups


def _object_group(ob):
    if ob.lightgroup:
        return ob.lightgroup
    if ob.type == 'LIGHT':
        return "Sun" if ob.data.type == 'SUN' else "Lights"
    return "Emission"


def _is_portal(ob):
    return ob.data.type == 'AREA' and ob.data.cycles.is_portal


def scene_groups(scene):
    """Name of every light group that gives light, with the names of its lights."""
    groups = {}
    glows = {}

    def is_glowing(mat):
        if mat not in glows:
            glows[mat] = bool(_emission_sockets(mat))
        return glows[mat]

    for ob in scene.objects:
        if ob.hide_render:
            continue
        if ob.type == 'LIGHT':
            if not _is_portal(ob):
                groups.setdefault(_object_group(ob), []).append(ob.name)
        elif ob.type in GEOMETRY:
            if any(is_glowing(slot.material) for slot in ob.material_slots):
                groups.setdefault(_object_group(ob), []).append(ob.name)
    if scene.world:
        groups.setdefault(scene.world.lightgroup or "World", []).append(scene.world.name)
    return groups


# -----------------------------------------------------------------------------
# The bake, in the background Blender


def _say(step, total, text):
    print(TAG + json.dumps({"step": step, "total": total, "text": text}), flush=True)


def _active(objects):
    bpy.ops.object.select_all(action='DESELECT')
    for ob in objects:
        ob.hide_set(False)
        ob.select_set(True)
    bpy.context.view_layer.objects.active = objects[0]


def _copies(scene, settings):
    """Plain mesh copies of the objects to bake, and why others were left out."""
    depsgraph = bpy.context.evaluated_depsgraph_get()
    instancers = {inst.parent.original for inst in depsgraph.object_instances if inst.is_instance and inst.parent}
    sources, left_out = [], {}
    for ob in bpy.context.view_layer.objects:
        if ob.type not in GEOMETRY or ob.hide_render or not ob.visible_get():
            continue
        if settings.objects == 'SELECTED' and not ob.select_get():
            continue
        if ob.display_type in {'BOUNDS', 'WIRE'} and not ob.material_slots:
            continue
        mats = [slot.material for slot in ob.material_slots]
        if ob in instancers:
            left_out[ob.name] = "has instances"
            continue
        if mats and all(_is_glass(mat) for mat in mats):
            left_out[ob.name] = "glass"
            continue
        # Counted before the copy, with millions of faces the layout of the atlas needs all memory.
        if ob.type == 'MESH' and len(ob.evaluated_get(depsgraph).data.polygons) > settings.max_faces:
            left_out[ob.name] = "too many faces"
            continue
        sources.append(ob)

    collection = bpy.data.collections.new("Light Bake")
    scene.collection.children.link(collection)
    result = []
    faces = 0
    for ob in sources:
        mesh = bpy.data.meshes.new_from_object(
            ob.evaluated_get(depsgraph), preserve_all_data_layers=True, depsgraph=depsgraph)
        if not mesh.polygons or len(mesh.polygons) > settings.max_faces:
            if mesh.polygons:
                left_out[ob.name] = "too many faces"
            bpy.data.meshes.remove(mesh)
            continue
        faces += len(mesh.polygons)
        if faces > MAX_FACES_TOTAL:
            raise LightBakeError(
                "More than %d million faces. Lower Max Faces, or bake selected objects" % (MAX_FACES_TOTAL // 1000000))
        # Materials linked to the object are not in the mesh.
        mesh.materials.clear()
        for slot in ob.material_slots:
            mesh.materials.append(slot.material)
        result.append((ob, mesh))

    copies = []
    for ob, mesh in result:
        name = ob.name
        group = _object_group(ob)
        matrix = ob.matrix_world.copy()
        ob.hide_render = True
        ob.name = name + "_source"
        copy = bpy.data.objects.new(name, mesh)
        copy.matrix_world = matrix
        collection.objects.link(copy)
        copies.append((copy, group))
    return copies, left_out


def _light_uvs(objects, size):
    import bmesh
    import numpy as np
    for ob in objects:
        layers = ob.data.uv_layers
        render = next((uv.name for uv in layers if uv.active_render), None)
        old = layers.get(UV_LIGHT)
        if old and old.name != render:
            layers.remove(old)
        while len(layers) > 6:
            layers.remove(next(uv for uv in reversed(layers) if uv.name != render))
        if render is None:
            layers.new(name=UV_RENDER, do_init=False)
        else:
            layers.active = layers[render]
            layers.new(name=UV_RENDER, do_init=True)
        layers.active = layers.new(name=UV_LIGHT + "_Bake", do_init=False)
        layers[UV_RENDER].active_render = True

    # Laid out on copies that are split at sharp corners. Faces on both sides of a corner that happen
    # to touch in the UV map count as one island otherwise: no gap, and light bleeds around the corner.
    # Splitting keeps the order of the face corners, so the UVs can be copied back.
    parts = []
    for ob in objects:
        part = bpy.data.objects.new("part", ob.data.copy())
        # In world size: the UV operators do not look at the scale of objects.
        part.data.transform(ob.matrix_world)
        bm = bmesh.new()
        bm.from_mesh(part.data)
        sharp = [e for e in bm.edges if len(e.link_faces) > 2 or e.calc_face_angle(0.0) > SMART_ANGLE]
        bmesh.ops.split_edges(bm, edges=sharp)
        bm.to_mesh(part.data)
        bm.free()
        bpy.context.scene.collection.objects.link(part)
        parts.append(part)

    _active(parts)
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.mesh.reveal(select=False)
    bpy.ops.mesh.select_all(action='SELECT')
    bpy.ops.uv.smart_project(
        angle_limit=SMART_ANGLE, island_margin=0.0, area_weight=0.0, scale_to_bounds=False)
    bpy.ops.uv.select_all(action='SELECT')
    # The same size of texels everywhere.
    bpy.ops.uv.average_islands_scale()
    bpy.ops.uv.pack_islands(
        shape_method='AABB', margin_method='FRACTION', margin=4.0 / size, rotate=True, rotate_method='AXIS_ALIGNED')
    bpy.ops.object.mode_set(mode='OBJECT')
    for ob, part in zip(objects, parts):
        uvs = np.empty(len(ob.data.loops) * 2, np.float32)
        part.data.uv_layers[UV_LIGHT + "_Bake"].uv.foreach_get("vector", uvs)
        ob.data.uv_layers[UV_LIGHT + "_Bake"].uv.foreach_set("vector", uvs)
        mesh = part.data
        bpy.data.objects.remove(part)
        bpy.data.meshes.remove(mesh)


def _joined(copies, image):
    """One object to bake, so that Cycles loads the scene once per group and not once per object."""
    scene = bpy.context.scene
    materials = {}

    def bake_material(mat, group):
        key = (mat, group if _emission_sockets(mat) else None)
        if key not in materials:
            if mat is None:
                new = bpy.data.materials.new("Light Bake")
            else:
                new = _material_copy(mat)
            if new.node_tree is None:
                new.use_nodes = True
            # Metal has no diffuse light. Engines need the light that arrives there for reflections.
            for tree, node in list(_nodes(new.node_tree)):
                if node.type == 'BSDF_PRINCIPLED':
                    sock = node.inputs["Metallic"]
                    for link in list(sock.links):
                        tree.links.remove(link)
                    sock.default_value = 0.0
            node = new.node_tree.nodes.new("ShaderNodeTexImage")
            node.image = image
            new.node_tree.nodes.active = node
            materials[key] = new
        return materials[key]

    parts = []
    for ob, group in copies:
        part = bpy.data.objects.new("part", ob.data.copy())
        part.data.transform(ob.matrix_world)
        if ob.matrix_world.determinant() < 0.0:
            part.data.flip_normals()
        scene.collection.objects.link(part)
        mats = list(part.data.materials) or [None]
        index = None
        if part.data.materials:
            index = [0] * len(part.data.polygons)
            part.data.polygons.foreach_get("material_index", index)
        part.data.materials.clear()
        for mat in mats:
            part.data.materials.append(bake_material(mat, group))
        if index:
            part.data.polygons.foreach_set("material_index", index)
        parts.append(part)
        ob.hide_render = True
    _active(parts)
    if len(parts) > 1:
        bpy.ops.object.join()
    joined = bpy.context.view_layer.objects.active
    joined.name = "Light Bake Joined"
    joined.data.uv_layers.active = joined.data.uv_layers[UV_LIGHT + "_Bake"]
    joined.data.uv_layers[UV_RENDER].active_render = True

    glowing = {}
    for (_mat, group), new in materials.items():
        if group is not None:
            glowing.setdefault(group, []).append(new)
    return joined, glowing


def _pixels(image):
    import numpy as np
    width, height = image.size
    data = np.empty(width * height * 4, np.float32)
    image.pixels.foreach_get(data)
    return data.reshape(height, width, 4)[:, :, :3].copy()


def _shift(array, y, x):
    """Like `numpy.roll`, without coming back in at the other side."""
    import numpy as np
    result = np.zeros_like(array)
    h, w = array.shape[:2]
    result[max(y, 0):h + min(y, 0), max(x, 0):w + min(x, 0)] = \
        array[max(-y, 0):h + min(-y, 0), max(-x, 0):w + min(-x, 0)]
    return result


_AROUND = ((0, 1), (1, 0), (0, -1), (-1, 0), (1, 1), (-1, -1), (1, -1), (-1, 1))


def _clean(light, covered, denoise):
    """Less noise with the edges of shadows kept, then spread into the gaps of the atlas."""
    import numpy as np
    light = np.where(covered[..., None], np.maximum(light, 0.0), 0.0).astype(np.float32)
    if denoise:
        # Single bright texels: not brighter than twice the second brightest around them.
        lum = light.mean(-1)
        first = np.zeros_like(lum)
        second = np.zeros_like(lum)
        for y, x in _AROUND:
            near = _shift(lum, y, x)
            second = np.maximum(second, np.minimum(near, first))
            first = np.maximum(first, near)
        limit = np.where(second > 0.0, 2.0 * second, lum)
        light *= np.minimum(1.0, limit / np.maximum(lum, 1e-9))[..., None]

        log = np.log(light.mean(-1) + 0.004)
        total = np.zeros_like(light)
        weight = np.zeros_like(log)
        for y in range(-2, 3):
            for x in range(-2, 3):
                near = _shift(log, y, x)
                w = np.exp(-(x * x + y * y) / 4.5 - ((near - log) / 0.28) ** 2) * _shift(covered, y, x)
                total += _shift(light, y, x) * w[..., None]
                weight += w
        light = np.where(covered[..., None], total / np.maximum(weight, 1e-6)[..., None], 0.0)
    filled = covered.copy()
    for _ in range(6):
        total = np.zeros_like(light)
        weight = np.zeros(filled.shape, np.float32)
        for y, x in _AROUND:
            near = _shift(filled, y, x)
            total += _shift(light, y, x) * near[..., None]
            weight += near
        new = ~filled & (weight > 0)
        light[new] = total[new] / weight[new][:, None]
        filled |= new
    return light


def _save(light, path):
    import numpy as np
    height, width = light.shape[:2]
    image = bpy.data.images.new("Light Bake Save", width, height, float_buffer=True)
    data = np.ones((height, width, 4), np.float32)
    data[:, :, :3] = light
    image.pixels.foreach_set(data.ravel())
    settings = bpy.context.scene.render.image_settings
    if hasattr(settings, "media_type"):
        settings.media_type = 'IMAGE'
    settings.file_format = 'OPEN_EXR'
    settings.color_mode = 'RGB'
    settings.color_depth = '16'
    settings.exr_codec = 'ZIP'
    image.save_render(path, scene=bpy.context.scene)
    bpy.data.images.remove(image)


def _export(objects, settings, out):
    """The meshes with two UV maps: their own first, the light second."""
    import addon_utils
    for ob in objects:
        layers = ob.data.uv_layers
        for name in [uv.name for uv in layers if uv.name not in {UV_RENDER, UV_LIGHT + "_Bake"}]:
            layers.remove(layers[name])
        layers[UV_LIGHT + "_Bake"].name = UV_LIGHT
        layers[UV_RENDER].name = "UVMap"
        layers.active = layers["UVMap"]
        ob.hide_render = False
    _active(objects)
    if settings.file_format == 'FBX':
        addon_utils.enable("io_scene_fbx")
        path = os.path.join(out, "meshes.fbx")
        bpy.ops.export_scene.fbx(
            filepath=path, use_selection=True, object_types={'MESH'}, mesh_smooth_type='FACE', bake_anim=False,
            add_leaf_bones=False)
    else:
        addon_utils.enable("io_scene_gltf2")
        path = os.path.join(out, "meshes.glb")
        bpy.ops.export_scene.gltf(
            filepath=path, use_selection=True, export_format='GLB', export_animations=False)
    return os.path.basename(path)


def _bake_child(out):
    import re
    scene = bpy.context.scene
    settings = scene.viz_light_bake
    size = int(settings.resolution)

    groups = scene_groups(scene)
    if not groups:
        raise LightBakeError("The scene has no lights")
    total = len(groups) + 3
    _say(0, total, "Preparing objects")
    copies, left_out = _copies(scene, settings)
    if not copies:
        raise LightBakeError("No objects to bake")
    objects = [ob for ob, _group in copies]
    _light_uvs(objects, size)

    image = bpy.data.images.new("Light Bake", size, size, float_buffer=True)
    joined, glowing = _joined(copies, image)

    # What stays in the scene without being baked can glow too: one material copy per group.
    shared = {}
    for ob in scene.objects:
        if ob.hide_render or ob.type not in GEOMETRY or ob == joined:
            continue
        for slot in ob.material_slots:
            if _emission_sockets(slot.material):
                key = (slot.material, _object_group(ob))
                if key not in shared:
                    shared[key] = _material_copy(slot.material)
                    glowing.setdefault(key[1], []).append(shared[key])
                slot.link = 'OBJECT'
                slot.material = shared[key]

    lights = [ob for ob in scene.objects if ob.type == 'LIGHT' and not ob.hide_render and not _is_portal(ob)]
    world = scene.world
    black = bpy.data.worlds.new("Light Bake Black")
    black.color = (0.0, 0.0, 0.0)
    black.use_nodes = True
    for node in black.node_tree.nodes:
        if node.type == 'BACKGROUND':
            node.inputs["Strength"].default_value = 0.0

    emission = {}
    for group, mats in glowing.items():
        for mat in mats:
            for tree, sock in _emission_sockets(mat):
                source = sock.links[0].from_socket if sock.is_linked else None
                emission.setdefault(group, []).append((tree, sock, source, sock.default_value))

    def show_only(name):
        for ob in lights:
            ob.hide_render = _object_group(ob) != name
        scene.world = world if world and (world.lightgroup or "World") == name else black
        for group, items in emission.items():
            for tree, sock, source, value in items:
                for link in list(sock.links):
                    tree.links.remove(link)
                sock.default_value = value if group == name else 0.0
                if source and group == name:
                    tree.links.new(source, sock)

    scene.render.engine = 'CYCLES'
    cycles = scene.cycles
    cycles.use_adaptive_sampling = False
    cycles.use_denoising = False
    cycles.film_exposure = 1.0
    scene.render.use_simplify = False
    common = dict(margin=0, use_clear=True, target='IMAGE_TEXTURES', use_selected_to_active=False)
    _active([joined])

    # Texels that belong to a surface: a room without lamps is dark, not a gap. An object space
    # normal is stored as 0.5 + 0.5 n and is never black.
    _say(1, total, "Finding the surfaces")
    cycles.samples = 1
    show_only(None)
    bpy.ops.object.bake(type='NORMAL', normal_space='OBJECT', **common)
    covered = _pixels(image).sum(-1) > 0.01
    if not covered.any():
        raise LightBakeError("The objects have no surface to bake")

    cycles.samples = settings.samples
    written = []
    used = set()
    for i, (name, members) in enumerate(groups.items()):
        _say(2 + i, total, "Baking " + name)
        show_only(name)
        suns = [ob for ob in lights if ob.data.type == 'SUN' and _object_group(ob) == name]
        indirect = bool(settings.sun_indirect and suns and len(suns) == len(members))
        bpy.ops.object.bake(
            type='DIFFUSE', pass_filter={'INDIRECT'} if indirect else {'DIRECT', 'INDIRECT'}, **common)
        light = _clean(_pixels(image), covered, settings.use_denoise)
        base = re.sub(r"[^\w\-]+", "_", name) or "Group"
        file, number = base, 1
        while file.lower() in used:
            number += 1
            file = "%s_%d" % (base, number)
        used.add(file.lower())
        file = "light_%s.exr" % file
        _save(light, os.path.join(out, file))
        written.append({
            "name": name, "file": file, "lights": members, "indirect_only": indirect,
            "mean": round(float(light[covered].mean()), 6), "max": round(float(light.max()), 4),
        })

    _say(total - 1, total, "Exporting meshes")
    bpy.data.objects.remove(joined)
    meshes = _export(objects, settings, out)
    info = {
        "version": 1,
        "about": "surface light = base colour * sum(slider * picture). Linear Rec.709, light already divided by pi.",
        "meshes": meshes, "uv_channel": 1, "resolution": size, "samples": settings.samples,
        "covered": round(float(covered.mean()), 4), "groups": written, "objects": [ob.name for ob in objects],
        "not_baked": left_out,
    }
    with open(os.path.join(out, "light_bake.json"), "w", encoding="utf-8") as fh:
        json.dump(info, fh, indent=1, ensure_ascii=False)
    print(TAG + json.dumps({"done": True, "groups": len(written), "left_out": len(left_out)}), flush=True)


def child_main(out):
    """Called by the background Blender."""
    import traceback
    try:
        _bake_child(out)
    except Exception as ex:
        traceback.print_exc()
        print(TAG + json.dumps({"error": str(ex) or type(ex).__name__}), flush=True)
        os._exit(1)


# -----------------------------------------------------------------------------
# User interface


class VizLightBakeSettings(PropertyGroup):
    objects: EnumProperty(
        name="Objects",
        items=(
            ('VISIBLE', "Visible", "All visible objects"),
            ('SELECTED', "Selected", "Selected objects. The others still give shadow and bounce light"),
        ),
        default='VISIBLE',
    )
    resolution: EnumProperty(
        name="Resolution",
        description="Size of the picture all objects share",
        items=tuple((str(n), "%d px" % n, "") for n in (512, 1024, 2048, 4096, 8192)),
        default='2048',
    )
    max_faces: IntProperty(
        name="Max Faces",
        description="Objects with more faces are not baked and not exported. They still give shadow and bounce light",
        default=50000, min=1,
    )
    samples: IntProperty(name="Samples", description="Cycles samples per texel and light group", default=256, min=1)
    use_denoise: BoolProperty(name="Denoise", description="Reduce noise, edges of shadows are kept", default=True)
    sun_indirect: BoolProperty(
        name="Sun: Bounce Light Only",
        description="Leave out the direct light of suns, for engines that draw the sun and its shadow in real time. "
        "Only for light groups that hold nothing but suns",
        default=False,
    )
    file_format: EnumProperty(
        name="Meshes",
        items=(
            ('FBX', "FBX", "For Unreal Engine and Unity"),
            ('GLB', "glTF", "For the web and Godot"),
        ),
        default='FBX',
    )
    directory: StringProperty(
        name="Folder", description="Folder for the pictures and meshes", subtype='DIR_PATH', default="//light_bake/")


class RENDER_OT_viz_light_bake(Operator):
    bl_idname = "render.viz_light_bake"
    bl_label = "Bake Light Groups"
    bl_description = (
        "Bake the light of every light group into its own picture with Cycles, and export the meshes with "
        "the UV map for it. Runs in the background, the scene is not changed"
    )
    _running = None

    @classmethod
    def poll(cls, context):
        if cls._running:
            return False
        if context.mode != 'OBJECT':
            cls.poll_message_set("Only in Object Mode")
            return False
        return True

    def _start(self, context):
        settings = context.scene.viz_light_bake
        if settings.directory.startswith("//") and not bpy.data.filepath:
            raise LightBakeError("Save the file first, or choose a folder")
        if not scene_groups(context.scene):
            raise LightBakeError("The scene has no lights")
        self.out = bpy.path.abspath(settings.directory)
        try:
            os.makedirs(self.out, exist_ok=True)
        except OSError as ex:
            raise LightBakeError("Cannot write to the folder: " + str(ex))
        self.temp = tempfile.mkdtemp(prefix="light_bake_")
        path = os.path.join(self.temp, "scene.blend")
        bpy.ops.wm.save_as_mainfile(filepath=path, copy=True, compress=False)
        args = [bpy.app.binary_path, "--background"]
        if bpy.app.factory_startup:
            args.append("--factory-startup")
        args.append(
            "--enable-autoexec" if context.preferences.filepaths.use_scripts_auto_execute else "--disable-autoexec")
        args += [path, "--python-exit-code", "1", "--python-expr",
                 "import viz_light_bake; viz_light_bake.child_main(%r)" % self.out]
        self.process = subprocess.Popen(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.lines = queue.Queue()
        self.log = []
        self.result = None
        threading.Thread(target=self._read, args=(self.process.stdout, self.lines), daemon=True).start()
        RENDER_OT_viz_light_bake._running = {"text": "Starting", "factor": 0.0}

    @staticmethod
    def _read(stream, lines):
        for line in stream:
            lines.put(line.rstrip())
        lines.put(None)

    def _take(self, line):
        if not line.startswith(TAG):
            self.log.append(line)
            del self.log[:-40]
            return
        data = json.loads(line[len(TAG):])
        if "step" in data:
            self._running.update(text=data["text"], factor=data["step"] / data["total"])
        else:
            self.result = data

    def _finish(self):
        self.process.wait()
        self.process.stdout.close()
        RENDER_OT_viz_light_bake._running = None
        shutil.rmtree(self.temp, ignore_errors=True)
        if self.result and self.result.get("done"):
            text = "%d light groups baked to %s" % (self.result["groups"], self.out)
            if self.result["left_out"]:
                text += ". %d glass, scatter or very dense objects not baked, see light_bake.json" % self.result["left_out"]
            self.report({'INFO'}, text)
            return {'FINISHED'}
        print("\n".join(self.log))
        self.report({'ERROR'}, "Light Bake: " + (self.result or {}).get("error", "stopped, see the console"))
        return {'CANCELLED'}

    def execute(self, context):
        """Without a window, or from a script: wait until it is done."""
        try:
            self._start(context)
        except LightBakeError as ex:
            self.report({'ERROR'}, str(ex))
            return {'CANCELLED'}
        while (line := self.lines.get()) is not None:
            self._take(line)
        return self._finish()

    def invoke(self, context, _event):
        try:
            self._start(context)
        except LightBakeError as ex:
            self.report({'ERROR'}, str(ex))
            return {'CANCELLED'}
        self._cancel = False
        wm = context.window_manager
        self.timer = wm.event_timer_add(0.25, window=context.window)
        wm.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        if event.type != 'TIMER':
            return {'PASS_THROUGH'}
        if self._running.get("cancel"):
            self.cancel(context)
            self.report({'INFO'}, "Light Bake stopped")
            return {'CANCELLED'}
        ended = False
        while not self.lines.empty():
            line = self.lines.get()
            if line is None:
                ended = True
                break
            self._take(line)
        for window in context.window_manager.windows:
            for area in window.screen.areas:
                if area.type == 'PROPERTIES':
                    area.tag_redraw()
        if not ended:
            return {'PASS_THROUGH'}
        context.window_manager.event_timer_remove(self.timer)
        return self._finish()

    def cancel(self, context):
        """Stop, also when Blender closes or opens another file."""
        self.process.kill()
        self.process.wait()
        context.window_manager.event_timer_remove(self.timer)
        RENDER_OT_viz_light_bake._running = None
        shutil.rmtree(self.temp, ignore_errors=True)


class RENDER_OT_viz_light_bake_stop(Operator):
    bl_idname = "render.viz_light_bake_stop"
    bl_label = "Stop"
    bl_description = "Stop the Light Bake. Pictures already written stay in the folder"

    def execute(self, _context):
        if RENDER_OT_viz_light_bake._running:
            RENDER_OT_viz_light_bake._running["cancel"] = True
        return {'FINISHED'}


class RENDER_PT_viz_light_bake(Panel):
    bl_label = "Light Bake for Real Time (Experimental)"
    bl_space_type = 'PROPERTIES'
    bl_region_type = 'WINDOW'
    bl_context = "render"
    bl_options = {'DEFAULT_CLOSED'}
    bl_order = 100

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        settings = context.scene.viz_light_bake
        running = RENDER_OT_viz_light_bake._running

        col = layout.column()
        col.enabled = not running
        col.row().prop(settings, "objects", expand=True)
        col.prop(settings, "resolution")
        col.prop(settings, "samples")
        col.prop(settings, "max_faces")
        col.prop(settings, "use_denoise")
        col.prop(settings, "sun_indirect")
        col.row().prop(settings, "file_format", expand=True)
        col.prop(settings, "directory")

        if running:
            row = layout.row(align=True)
            row.progress(text=running["text"], factor=running["factor"])
            row.operator("render.viz_light_bake_stop", text="", icon='X')
        else:
            count = len(scene_groups(context.scene))
            layout.operator("render.viz_light_bake", text="Bake %d Light Groups" % count, icon='RENDER_STILL')


classes = (
    VizLightBakeSettings,
    RENDER_OT_viz_light_bake,
    RENDER_OT_viz_light_bake_stop,
    RENDER_PT_viz_light_bake,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.viz_light_bake = PointerProperty(type=VizLightBakeSettings)


def unregister():
    del bpy.types.Scene.viz_light_bake
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
