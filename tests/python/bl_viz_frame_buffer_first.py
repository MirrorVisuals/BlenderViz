# SPDX-FileCopyrightText: 2026 Mirror Visuals
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""BlenderViz: a restart while the first interactive render still loads the scene. The objects that were not loaded yet
stayed missing in the next renders, and only the World showed.

Opens a window for about a minute (not for background mode):
blender --factory-startup --python tests/python/bl_viz_frame_buffer_first.py
Ends with "RESULT: ALL PASSED". GPU=1 renders with the GPU, GPU_TYPE is its type (CUDA).
"""

import math
import os
import sys
import tempfile
import time
import traceback

import bpy
import OpenImageIO
from bl_operators import render_interactive

TMP = tempfile.mkdtemp(prefix="viz_frame_buffer_first_")
failed = []
scene = bpy.context.scene
window = bpy.context.window
bpy.context.preferences.view.show_splash = False
area = max(window.screen.areas, key=lambda a: a.width * a.height)


def check(name, ok, info=""):
    print("%s: %s (%s)" % ("PASS" if ok else "FAIL", name, info), flush=True)
    if not ok:
        failed.append(name)


def brightness():
    filepath = os.path.join(TMP, "shot_%d.png" % time.perf_counter_ns())
    with bpy.context.temp_override(window=window, area=area):
        bpy.ops.screen.screenshot_area(filepath=filepath)
    image = OpenImageIO.ImageInput.open(filepath)
    pixels = image.read_image("float")
    image.close()
    os.remove(filepath)
    h, w = pixels.shape[:2]
    return float(pixels[int(h * .45):int(h * .55), int(w * .45):int(w * .55), :3].mean())


def toggle():
    with bpy.context.temp_override(window=window, area=area):
        bpy.ops.render.interactive()


def run():
    for ob in list(bpy.data.objects):
        bpy.data.objects.remove(ob)
    scene.render.engine = 'CYCLES'
    scene.cycles.samples = 4
    scene.cycles.use_denoising = False
    scene.render.resolution_x, scene.render.resolution_y = 320, 180
    scene.render.threads_mode = 'FIXED'
    if os.environ.get("GPU"):
        prefs = bpy.context.preferences.addons["cycles"].preferences
        prefs.compute_device_type = os.environ.get("GPU_TYPE", 'CUDA')
        prefs.get_devices()
        for device in prefs.devices:
            device.use = device.type == prefs.compute_device_type
        scene.cycles.device = 'GPU'
    # A white World behind a black wall of many objects, that take a while to load.
    background = scene.world.node_tree.nodes["Background"]
    background.inputs[0].default_value = (1, 1, 1, 1)
    background.inputs[1].default_value = 5
    black = bpy.data.materials.new("Black")
    black.node_tree.nodes.clear()
    output = black.node_tree.nodes.new('ShaderNodeOutputMaterial')
    shader = black.node_tree.nodes.new('ShaderNodeEmission')
    shader.inputs[1].default_value = 0
    black.node_tree.links.new(shader.outputs[0], output.inputs[0])
    count = 20
    size = 10 / count
    bpy.ops.mesh.primitive_grid_add(x_subdivisions=100, y_subdivisions=100, size=size, rotation=(math.pi / 2, 0, 0))
    first = bpy.context.object
    first.data.materials.append(black)
    for i in range(count * count):
        # Each with its own mesh.
        ob = first.copy()
        ob.data = first.data.copy()
        ob.location = ((i % count + .5) * size - 5, 5, (i // count + .5) * size - 5)
        scene.collection.objects.link(ob)
    bpy.data.objects.remove(first)
    camera = bpy.data.objects.new("Camera", bpy.data.cameras.new("Camera"))
    camera.rotation_euler = (math.pi / 2, 0, 0)
    scene.collection.objects.link(camera)
    scene.camera = camera
    area.type = 'IMAGE_EDITOR'
    yield 1.0

    for i in range(16):
        # Another number of threads makes the renderer start from nothing.
        scene.render.threads = 8 + i
        delay = i * .025
        toggle()
        area.spaces.active.image = bpy.data.images["Render Result"]
        yield delay
        # Start again without a change that the renderer sees, as when light groups were made: with one, it looks at
        # all objects again anyway.
        render_interactive._set_dirty(scene)
        start = time.perf_counter()
        yield .6
        while bpy.app.is_job_running('RENDER') and time.perf_counter() - start < 15:
            yield .1
        yield .4
        value = brightness()
        check("everything is there, started again after %.2f s" % delay, value < .1, "brightness %.3f" % value)
        toggle()
        yield .3


steps = run()


def tick():
    try:
        return next(steps)
    except StopIteration:
        pass
    except Exception:
        traceback.print_exc()
        failed.append("exception")
    print("RESULT: %s" % ("FAILED: " + ", ".join(failed) if failed else "ALL PASSED"), flush=True)
    sys.stdout.flush()
    # No session recovery file: it would replace the one of the user.
    os._exit(1 if failed else 0)


if bpy.app.background:
    print("RESULT: needs a window, not run")
    sys.exit(1)
bpy.app.timers.register(tick, first_interval=1.0)
