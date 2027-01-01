# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""
BlenderViz Light Bake: one picture per light group, right brightness, scene unchanged.

./blender.bin --background --factory-startup --python tests/python/bl_viz_light_bake.py
"""

import json
import math
import os
import sys
import tempfile
import unittest

import bpy
import numpy as np


def material(name, color=(0.5, 0.5, 0.5), **inputs):
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    node = next(n for n in mat.node_tree.nodes if n.type == 'BSDF_PRINCIPLED')
    node.inputs["Base Color"].default_value = (*color, 1.0)
    node.inputs["Specular IOR Level"].default_value = 0.0
    for key, value in inputs.items():
        node.inputs[key.replace("_", " ")].default_value = value
    return mat


def add(op, mat, **kwargs):
    op(**kwargs)
    ob = bpy.context.object
    ob.data.materials.append(mat)
    return ob


def lamp(name, kind, energy, location, group=""):
    data = bpy.data.lights.new(name, kind)
    data.energy = energy
    ob = bpy.data.objects.new(name, data)
    ob.location = location
    bpy.context.collection.objects.link(ob)
    ob.lightgroup = group
    return ob


def state():
    """What must be the same after a bake."""
    return (
        sorted(ob.name for ob in bpy.data.objects), sorted(m.name for m in bpy.data.meshes),
        sorted(m.name for m in bpy.data.materials), sorted(i.name for i in bpy.data.images),
        [(ob.name, ob.hide_render, ob.select_get(), [uv.name for uv in getattr(ob.data, "uv_layers", ())])
         for ob in bpy.context.scene.objects],
        bpy.context.scene.render.engine, bpy.data.filepath,
    )


class LightBakeTest(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.scene = bpy.context.scene
        self.scene.cycles.device = 'CPU'
        self.temp = tempfile.TemporaryDirectory()
        self.settings = self.scene.viz_light_bake
        self.settings.directory = self.temp.name
        self.settings.resolution = '512'
        self.settings.samples = 32

    def tearDown(self):
        self.temp.cleanup()

    def bake(self):
        before = state()
        self.assertEqual(bpy.ops.render.viz_light_bake(), {'FINISHED'})
        self.assertEqual(state(), before)
        with open(os.path.join(self.temp.name, "light_bake.json"), encoding="utf-8") as fh:
            info = json.load(fh)
        pictures = {}
        for group in info["groups"]:
            image = bpy.data.images.load(os.path.join(self.temp.name, group["file"]))
            data = np.empty(image.size[0] * image.size[1] * 4, np.float32)
            image.pixels.foreach_get(data)
            pictures[group["name"]] = data.reshape(image.size[1], image.size[0], 4)[:, :, :3]
        return info, pictures

    def load_meshes(self, info):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        path = os.path.join(self.temp.name, info["meshes"])
        if path.endswith(".fbx"):
            bpy.ops.import_scene.fbx(filepath=path)
        else:
            bpy.ops.import_scene.gltf(filepath=path)
        return {ob.name: ob for ob in bpy.data.objects if ob.type == 'MESH'}

    def light_at(self, picture, ob, point):
        """Light of a picture at a point of a mesh, through its second UV map."""
        from mathutils import Vector
        from mathutils.geometry import barycentric_transform, intersect_point_tri
        mesh = ob.data
        local = ob.matrix_world.inverted() @ Vector(point)
        _hit, location, _normal, _index = ob.closest_point_on_mesh(local)
        mesh.calc_loop_triangles()
        best = None
        for tri in mesh.loop_triangles:
            a, b, c = (mesh.vertices[i].co for i in tri.vertices)
            uvs = [mesh.uv_layers[1].data[i].uv.to_3d() for i in tri.loops]
            uv = barycentric_transform(location, a, b, c, *uvs)
            hit = intersect_point_tri(location, a, b, c)
            if hit is not None and (hit - location).length < 1e-4:
                best = uv
        self.assertIsNotNone(best)
        h, w = picture.shape[:2]
        x, y = int(best.x * w), int(best.y * h)
        return picture[y - 1:y + 2, x - 1:x + 2].mean((0, 1))

    def test_brightness_and_groups(self):
        """Direct light as calculated by hand, each lamp only in its own picture."""
        floor = add(bpy.ops.mesh.primitive_plane_add, material("Floor"), size=4)
        lamp("Left", 'POINT', 100.0, (-1, 0, 2), "Left Lamp")
        lamp("Right", 'POINT', 50.0, (1, 0, 2), "Right/Lamp")
        for ob in bpy.data.objects:
            if ob.type == 'LIGHT':
                ob.data.shadow_soft_size = 0.01
        info, pictures = self.bake()
        self.assertEqual(set(pictures), {"Left Lamp", "Right/Lamp"})
        meshes = self.load_meshes(info)
        floor = meshes["Floor"] if "Floor" in meshes else next(iter(meshes.values()))
        self.assertEqual(len(floor.data.uv_layers), 2)
        for x in (-1.0, 0.0, 1.0):
            for name, lamp_x, power in (("Left Lamp", -1, 100.0), ("Right/Lamp", 1, 50.0)):
                d2 = (x - lamp_x) ** 2 + 4.0
                # Power over the sphere, times the cosine, divided by pi.
                expect = power / (4 * math.pi * d2) * (2.0 / math.sqrt(d2)) / math.pi
                got = self.light_at(pictures[name], floor, (x, 0, 0))
                self.assertAlmostEqual(float(got.mean()) / expect, 1.0, delta=0.06, msg="%s at %s" % (name, x))

    def test_sources(self):
        """Glowing meshes, suns and the world are groups of their own. Glass stays out, metal gets light."""
        add(bpy.ops.mesh.primitive_plane_add, material("Floor"), size=6).name = "Floor"
        metal = add(bpy.ops.mesh.primitive_cube_add, material("Metal", Metallic=1.0), size=1, location=(0, 0, 0.5))
        metal.name = "Metal"
        glass = add(bpy.ops.mesh.primitive_cube_add, material("Glass", Transmission_Weight=1.0), size=0.3, location=(2, 2, 1))
        glass.name = "Glass"
        glow = material("Glow", Emission_Strength=20.0)
        next(n for n in glow.node_tree.nodes if n.type == 'BSDF_PRINCIPLED').inputs["Emission Color"].default_value = (1, 0, 0, 1)
        add(bpy.ops.mesh.primitive_cube_add, glow, size=0.3, location=(-1.5, 0, 1)).name = "Glow"
        # The same material on an object of another group.
        other = add(bpy.ops.mesh.primitive_cube_add, glow, size=0.3, location=(1.5, 0, 1))
        other.name = "Other"
        other.lightgroup = "Other Glow"
        dense = add(bpy.ops.mesh.primitive_grid_add, material("Dense Mat"), x_subdivisions=40, y_subdivisions=40, size=1,
                    location=(2, -2, 0.5))
        dense.name = "Dense"
        self.settings.max_faces = 1000
        # A strength with a black colour gives no light.
        black = next(n for n in dense.active_material.node_tree.nodes if n.type == 'BSDF_PRINCIPLED')
        black.inputs["Emission Color"].default_value = (0, 0, 0, 1)
        black.inputs["Emission Strength"].default_value = 1.0
        dense.lightgroup = "Nothing"
        lamp("Sun", 'SUN', 3.0, (0, 0, 5))
        self.scene.world = world = bpy.data.worlds.new("World")
        world.use_nodes = True
        self.settings.file_format = 'GLB'
        info, pictures = self.bake()
        self.assertEqual(set(pictures), {"Emission", "Other Glow", "Sun", "World"})
        self.assertEqual(info["not_baked"], {"Glass": "glass", "Dense": "too many faces"})
        for name in ("Emission", "Other Glow"):
            red, green, blue = pictures[name].reshape(-1, 3).mean(0)
            self.assertGreater(red, 1e-3)
            self.assertLess(max(green, blue), red * 0.01)
        meshes = self.load_meshes(info)
        self.assertEqual(set(meshes), {"Floor", "Metal", "Glow", "Other"})
        sun = pictures["Sun"]
        self.assertAlmostEqual(float(self.light_at(sun, meshes["Metal"], (0.1, 0.1, 1.0)).mean()), 3.0 / math.pi, delta=0.06)
        # Each glowing cube lights its own side of the floor more.
        for name, x in (("Emission", -1.5), ("Other Glow", 1.5)):
            near = self.light_at(pictures[name], meshes["Floor"], (x, 0.6, 0.0))[0]
            far = self.light_at(pictures[name], meshes["Floor"], (-x, 0.6, 0.0))[0]
            self.assertGreater(near, far * 3)

    def test_sun_bounce_only(self):
        add(bpy.ops.mesh.primitive_plane_add, material("Floor"), size=4)
        lamp("Sun", 'SUN', 3.0, (0, 0, 5))
        self.settings.sun_indirect = True
        info, pictures = self.bake()
        self.assertTrue(info["groups"][0]["indirect_only"])
        self.assertLess(float(pictures["Sun"].max()), 0.01)

    def test_atlas(self):
        """Modifiers, mirrored and linked objects each get their own place in the atlas."""
        mat = material("Mat")
        cube = add(bpy.ops.mesh.primitive_cube_add, mat, size=1, location=(0, 0, 0.5))
        cube.modifiers.new("Array", 'ARRAY').count = 2
        mirrored = bpy.data.objects.new("Mirrored", cube.data)
        mirrored.location = (-2, 0, 0.5)
        mirrored.scale = (-1, 1, 1)
        bpy.context.collection.objects.link(mirrored)
        lamp("Sun", 'SUN', math.pi, (0, 0, 5))
        info, pictures = self.bake()
        meshes = self.load_meshes(info)
        self.assertEqual(len(meshes["Cube"].data.polygons), 12)
        size = info["resolution"]
        count = np.zeros((size, size), np.int32)
        for ob in meshes.values():
            for poly in ob.data.polygons:
                uv = np.array([ob.data.uv_layers[1].data[i].uv for i in poly.loop_indices])
                self.assertTrue((uv >= 0).all() and (uv <= 1).all())
                x0, y0 = np.floor(uv.min(0) * size).astype(int)
                x1, y1 = np.ceil(uv.max(0) * size).astype(int)
                count[y0:y1, x0:x1] += 1
        self.assertEqual(count.max(), 1, "islands overlap")
        for name, x in (("Cube", 0.1), ("Mirrored", -2.1)):
            top = self.light_at(pictures["Sun"], meshes[name], (x, 0.1, 1.0))
            self.assertAlmostEqual(float(top.mean()), 1.0, delta=0.05, msg=name)

    def test_texel_size(self):
        """Scaled objects get as many texels per metre as the others."""
        mat = material("Mat")
        big = add(bpy.ops.mesh.primitive_cube_add, mat, size=4)
        big.name = "Plain"
        for name, size, scale, x in (("Centimetres", 200.0, 0.01, 6), ("Stretched", 1.0, 3.0, 12)):
            ob = add(bpy.ops.mesh.primitive_cube_add, mat, size=size, location=(x, 0, 0))
            ob.name = name
            ob.scale = (scale, scale, scale)
        lamp("Sun", 'SUN', 3.0, (0, 0, 5))
        info, _pictures = self.bake()
        density = {}
        for name, ob in self.load_meshes(info).items():
            area = flat = 0.0
            ob.data.transform(ob.matrix_world)
            ob.data.calc_loop_triangles()
            for tri in ob.data.loop_triangles:
                a, b, c = (ob.data.uv_layers[1].data[i].uv for i in tri.loops)
                flat += abs((b - a).cross(c - a)) / 2
                a, b, c = (ob.data.vertices[i].co for i in tri.vertices)
                area += (b - a).cross(c - a).length / 2
            density[name] = flat / area
        self.assertEqual(set(density), {"Plain", "Centimetres", "Stretched"})
        self.assertLess(max(density.values()) / min(density.values()), 1.02, density)

    def test_selected_and_errors(self):
        floor = add(bpy.ops.mesh.primitive_plane_add, material("Floor"), size=4)
        add(bpy.ops.mesh.primitive_cube_add, material("Box"), size=1, location=(0, 0, 2))
        with self.assertRaisesRegex(RuntimeError, "no lights"):
            bpy.ops.render.viz_light_bake()
        lamp("Sun", 'SUN', math.pi, (0, 0, 5))
        bpy.ops.object.select_all(action='DESELECT')
        self.settings.objects = 'SELECTED'
        with self.assertRaisesRegex(RuntimeError, "No objects"):
            bpy.ops.render.viz_light_bake()
        floor.select_set(True)
        info, pictures = self.bake()
        self.assertEqual(info["objects"], [floor.name])
        meshes = self.load_meshes(info)
        plane = next(iter(meshes.values()))
        # The box was not baked, its shadow is there.
        self.assertLess(float(self.light_at(pictures["Sun"], plane, (0.1, 0.1, 0)).mean()), 0.3)
        self.assertGreater(float(self.light_at(pictures["Sun"], plane, (1.5, 1.5, 0)).mean()), 0.9)


if __name__ == "__main__":
    sys.argv = [__file__] + (sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else [])
    unittest.main()
