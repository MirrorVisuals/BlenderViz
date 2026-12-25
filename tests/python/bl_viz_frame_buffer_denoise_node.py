# SPDX-FileCopyrightText: 2026 Mirror Visuals
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""BlenderViz: a scene with a Denoise node in its compositor. The Denoise setting of the render also counts for the node
in the interactive render, not in a final render, and dragging in the Light Mix shows pictures on the way.

Opens a window for about half a minute (not for background mode):
blender --factory-startup --python tests/python/bl_viz_frame_buffer_denoise_node.py
Ends with "RESULT: ALL PASSED".
"""

import os
import sys
import tempfile
import time
import traceback

import bpy
import numpy as np
import OpenImageIO

TMP = tempfile.mkdtemp(prefix="viz_frame_buffer_denoise_node_")
failed = []
finished = [0]
scene = bpy.context.scene
window = bpy.context.window
bpy.context.preferences.view.show_splash = False
area = max(window.screen.areas, key=lambda a: a.width * a.height)


def check(name, ok, info=""):
    print("%s: %s (%s)" % ("PASS" if ok else "FAIL", name, info), flush=True)
    if not ok:
        failed.append(name)


def noise():
    """Difference between neighbor pixels in the middle of the Image Editor."""
    filepath = os.path.join(TMP, "shot_%d.png" % time.perf_counter_ns())
    with bpy.context.temp_override(window=window, area=area):
        bpy.ops.screen.screenshot_area(filepath=filepath)
    image = OpenImageIO.ImageInput.open(filepath)
    pixels = image.read_image("float")
    image.close()
    os.remove(filepath)
    h, w = pixels.shape[:2]
    middle = pixels[int(h * .4):int(h * .6), int(w * .4):int(w * .6), :3].mean(2)
    return float(np.abs(np.diff(middle, axis=1)).mean())


def rendered():
    yield 1.0
    start = time.perf_counter()
    while bpy.app.is_job_running('RENDER') and time.perf_counter() - start < 60:
        yield .1
    yield 1.5


def toggle():
    with bpy.context.temp_override(window=window, area=area):
        bpy.ops.render.interactive()


def run():
    for ob in list(bpy.data.objects):
        bpy.data.objects.remove(ob)
    scene.render.engine = 'CYCLES'
    scene.cycles.samples = 2
    scene.cycles.use_adaptive_sampling = False
    scene.cycles.use_denoising = False
    scene.render.resolution_x, scene.render.resolution_y = 1600, 1200
    scene.render.compositor_device = 'CPU'
    scene.world.node_tree.nodes["Background"].inputs[1].default_value = 0
    # A wall in the light of a large lamp is noisy.
    bpy.ops.mesh.primitive_plane_add(size=20)
    bpy.ops.object.light_add(type='AREA', location=(0, 0, 2))
    lamp = bpy.context.object
    lamp.data.size = 8
    lamp.data.energy = 300
    lamp.visible_camera = False
    bpy.ops.object.camera_add(location=(0, 0, 8))
    scene.camera = bpy.context.object

    tree = bpy.data.node_groups.new("Compositor", 'CompositorNodeTree')
    tree.interface.new_socket("Image", in_out='OUTPUT', socket_type='NodeSocketColor')
    layers = tree.nodes.new('CompositorNodeRLayers')
    denoise = tree.nodes.new('CompositorNodeDenoise')
    output = tree.nodes.new('NodeGroupOutput')
    tree.links.new(layers.outputs["Image"], denoise.inputs["Image"])
    tree.links.new(denoise.outputs["Image"], output.inputs["Image"])
    scene.compositing_node_group = tree
    area.type = 'IMAGE_EDITOR'
    yield 1.0

    toggle()
    area.spaces.active.image = bpy.data.images["Render Result"]
    yield from rendered()
    noisy = noise()
    check("not denoised with Denoise off", noisy > .02, "%.4f" % noisy)

    bpy.app.handlers.composite_post.append(lambda *args: finished.__setitem__(0, finished[0] + 1))
    group = scene.view_layers[0].lightgroups[0]
    for i in range(60):
        group.mix_value = 1 - i * .01
        yield .02
    count = finished[0]
    check("dragging in the Light Mix shows pictures on the way", count >= 3, count)
    group.mix_value = 1
    yield 1.5
    value = noise()
    check("still not denoised after mixing", value > .02, "%.4f" % value)

    scene.cycles.use_denoising = True
    yield from rendered()
    value = noise()
    check("denoised with Denoise on", value < noisy * .4, "%.4f" % value)
    scene.cycles.use_denoising = False
    yield from rendered()
    toggle()
    yield .5
    group.mix_value = .95
    yield 1.5
    value = noise()
    check("not denoised by mixing after it was stopped", value > .02, "%.4f" % value)

    # A final render uses the nodes as they are.
    with bpy.context.temp_override(window=window, area=area):
        bpy.ops.render.render('EXEC_DEFAULT')
    yield 1.5
    value = noise()
    check("the node denoises a final render", value < noisy * .4, "%.4f" % value)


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
