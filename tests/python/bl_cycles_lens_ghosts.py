# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""
Ghosts of the physical lens (Ghost Pass): small apertures, render regions and light groups.

./blender.bin --background --factory-startup --python tests/python/bl_cycles_lens_ghosts.py
"""

import math
import os
import sys

import bpy
import numpy as np
import OpenImageIO as oiio

WIDTH, HEIGHT = 480, 270
failed = []


def check(ok, text):
    print(("PASSED: " if ok else "FAILED: ") + text)
    if not ok:
        failed.append(text)


bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene
scene.render.engine = 'CYCLES'
scene.cycles.device = 'CPU'
scene.cycles.samples = 64
scene.cycles.use_adaptive_sampling = False
scene.cycles.use_denoising = False
scene.render.resolution_x, scene.render.resolution_y = WIDTH, HEIGHT
scene.render.resolution_percentage = 100
world = bpy.data.worlds.new("World")
world.color = (0.0, 0.0, 0.0)
world.use_nodes = True
world.node_tree.nodes["Background"].inputs["Strength"].default_value = 0.0
scene.world = world
view_layer = scene.view_layers[0]


def lamp(name, location, color):
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    bsdf = mat.node_tree.nodes["Principled BSDF"]
    bsdf.inputs["Base Color"].default_value = (0.0, 0.0, 0.0, 1.0)
    bsdf.inputs["Specular IOR Level"].default_value = 0.0
    bsdf.inputs["Emission Color"].default_value = (*color, 1.0)
    bsdf.inputs["Emission Strength"].default_value = 3000.0
    bpy.ops.mesh.primitive_uv_sphere_add(radius=0.15, location=location)
    ob = bpy.context.active_object
    ob.data.materials.append(mat)
    view_layer.lightgroups.add(name=name)
    ob.lightgroup = name
    return ob


lamp("A", (2.0, 15.0, 1.6), (1.0, 0.9, 0.8))
lamp("B", (-1.2, 15.0, 0.9), (0.4, 0.6, 1.0))

cam_data = bpy.data.cameras.new("Camera")
cam = bpy.data.objects.new("Camera", cam_data)
scene.collection.objects.link(cam)
cam.rotation_euler = (math.radians(90.0), 0.0, 0.0)
cam_data.lens = 50.0
cam_data.dof.focus_distance = 15.0
cam_data.dof.aperture_blades = 6
scene.camera = cam
lens = cam_data.cycles_lens
lens.use_lens = True
lens.design = '1'
lens.coating = '0'
lens.flare_method = '1'
lens.use_dispersion = False

num_renders = 0


def render(flare):
    """Passes of a render: name -> (height, width, 3), top row first."""
    global num_renders
    num_renders += 1
    lens.use_flare = flare
    settings = scene.render.image_settings
    settings.media_type = 'MULTI_LAYER_IMAGE'
    settings.file_format = 'OPEN_EXR_MULTILAYER'
    settings.color_depth = '32'
    path = os.path.join(bpy.app.tempdir, "lens_ghosts_%d.exr" % num_renders)
    scene.render.filepath = path
    bpy.ops.render.render(write_still=True)
    passes = {}
    file = oiio.ImageInput.open(path)
    index = 0
    while file.seek_subimage(index, 0):
        spec = file.spec()
        pixels = file.read_image(index, 0, 0, spec.nchannels, "float")
        for name in ("Combined", "Combined_A", "Combined_B"):
            channels = [n for c in "RGB" for n, full in enumerate(spec.channelnames)
                        if full.endswith("." + name + "." + c)]
            if len(channels) == 3:
                passes[name] = pixels[:, :, channels]
        index += 1
    file.close()
    return passes


def ghosts():
    """The light the ghost pass adds, and the image without it."""
    without = render(False)
    full = render(True)
    return {name: full[name] - without[name] for name in full}, without


# With the ghosts, small aperture against a large one: both the image and the ghosts get their
# light through the same opening, so the share of the ghosts stays about the same.
share = {}
for fstop in (4.0, 11.0, 22.0):
    cam_data.dof.aperture_fstop = fstop
    added, plain = ghosts()
    share[fstop] = added["Combined"].sum() / plain["Combined"].sum()
    if fstop == 11.0:
        added_11 = added
print("Ghost share:", share)
check(share[4.0] > 0.001, "Ghosts at f/4")
for fstop in (11.0, 22.0):
    check(0.4 < share[fstop] / share[4.0] < 2.5, "As much ghost light at f/%d as at f/4" % fstop)

# Light Mix rebuilds the image from the light groups, so they need the ghosts too.
total = added_11["Combined"]
groups = added_11["Combined_A"] + added_11["Combined_B"]
check(added_11["Combined_A"].sum() > 0.0 and added_11["Combined_B"].sum() > 0.0,
      "Each light group has its ghosts")
check(abs(groups.sum() / total.sum() - 1.0) < 0.05, "Ghosts of the light groups add up")

# A render region shows the same ghosts at the same place. Both lamps are inside of it.
scene.render.use_border = True
scene.render.use_crop_to_border = False
scene.render.border_min_x, scene.render.border_max_x = 0.2, 1.0
scene.render.border_min_y, scene.render.border_max_y = 0.2, 1.0
cam_data.dof.aperture_fstop = 11.0
region = ghosts()[0]["Combined"]
x0, y1 = round(0.2 * WIDTH), HEIGHT - round(0.2 * HEIGHT)
a, b = total[2:y1 - 2, x0 + 2:-2].sum(axis=2), region[2:y1 - 2, x0 + 2:-2].sum(axis=2)
difference = np.abs(a - b).sum() / a.sum()
print("Region difference:", difference)
check(difference < 0.15, "Same ghosts in a render region")

print("RESULT: " + ("ALL PASSED" if not failed else "%d FAILED" % len(failed)))
sys.exit(1 if failed else 0)
