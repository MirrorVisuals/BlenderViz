# SPDX-FileCopyrightText: 2026 Mirror Visuals
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""BlenderViz: the interactive render follows the camera of the scene, also when cameras are animated or
bound to timeline markers. The final render still follows the animation and the markers.

Opens a window for about half a minute (not for background mode):
blender --factory-startup --python tests/python/bl_viz_frame_buffer_camera.py
Ends with "RESULT: ALL PASSED".
"""

import math
import os
import sys
import tempfile
import time
import traceback

import bpy
import numpy as np

TMP = tempfile.mkdtemp(prefix="viz_frame_buffer_camera_")
failed = []
scene = bpy.context.scene
window = bpy.context.window
bpy.context.preferences.view.show_splash = False
area = max(window.screen.areas, key=lambda a: a.width * a.height)


def check(name, ok, info=""):
    print("%s: %s (%s)" % ("PASS" if ok else "FAIL", name, info), flush=True)
    if not ok:
        failed.append(name)


def picture():
    """Colour of the wall in the middle of the Image Editor."""
    filepath = os.path.join(TMP, "shot_%d.png" % time.perf_counter_ns())
    with bpy.context.temp_override(window=window, area=area):
        bpy.ops.screen.screenshot_area(filepath=filepath)
    image = bpy.data.images.load(filepath)
    w, h = image.size
    pixels = np.empty(w * h * 4, dtype=np.float32)
    image.pixels.foreach_get(pixels)
    bpy.data.images.remove(image)
    os.remove(filepath)
    color = pixels.reshape(h, w, 4)[int(h * .48):int(h * .52), int(w * .48):int(w * .52), :3].mean((0, 1))
    top = int(color.argmax())
    return ("red", "green", "blue")[top] if color[top] > np.sort(color)[1] + .15 else "none"


def shows(name, color, limit=5.0):
    start = time.perf_counter()
    while True:
        seen = picture()
        if seen == color or time.perf_counter() - start > limit:
            break
        yield .1
    # It has to stay, not only pass by.
    yield .6
    seen = picture()
    check(name, seen == color, "%s, expected %s" % (seen, color))


def add_camera(name, x):
    ob = bpy.data.objects.new(name, bpy.data.cameras.new(name))
    ob.location = (x, 0, 0)
    ob.rotation_euler = (math.pi / 2, 0, 0)
    scene.collection.objects.link(ob)
    return ob


def toggle():
    with bpy.context.temp_override(window=window, area=area):
        bpy.ops.render.interactive()


def run():
    for ob in list(bpy.data.objects):
        bpy.data.objects.remove(ob)
    scene.render.engine = 'CYCLES'
    scene.cycles.samples = 16
    scene.render.resolution_x, scene.render.resolution_y = 480, 270
    for x, name, color in ((0, "Red", (1, 0, 0, 1)), (10, "Green", (0, 1, 0, 1)), (20, "Blue", (0, 0, 1, 1))):
        bpy.ops.mesh.primitive_plane_add(size=6, location=(x, 5, 0), rotation=(math.pi / 2, 0, 0))
        material = bpy.data.materials.new(name)
        nodes = material.node_tree.nodes
        nodes.clear()
        emission = nodes.new('ShaderNodeEmission')
        emission.inputs[0].default_value = color
        output = nodes.new('ShaderNodeOutputMaterial')
        material.node_tree.links.new(emission.outputs[0], output.inputs[0])
        bpy.context.object.data.materials.append(material)

    animated = add_camera("Animated", 0)
    animated.keyframe_insert("location", frame=1)
    animated.location.x = 10
    animated.keyframe_insert("location", frame=20)
    still = add_camera("Still", 20)
    parent = bpy.data.objects.new("Parent", None)
    parent.keyframe_insert("location", frame=1)
    scene.collection.objects.link(parent)
    child = add_camera("Child", 0)
    child.parent = parent
    scene.timeline_markers.new("a", frame=0).camera = animated
    scene.camera = animated
    scene.frame_set(1)

    area.type = 'IMAGE_EDITOR'
    yield .5
    toggle()
    yield 1.5
    area.spaces.active.image = bpy.data.images["Render Result"]
    yield from shows("animated camera", "red")
    animated.location.x = 20
    yield from shows("animated camera moved", "blue")
    animated.location.x = 10
    yield from shows("moved again", "green")
    scene.frame_set(20)
    yield from shows("another frame", "green")
    animated.location.x = 20
    yield from shows("moved at that frame", "blue")
    scene.frame_set(1)
    yield from shows("back at the first frame", "red")
    scene.camera = still
    yield from shows("other camera than the marker", "blue")
    check("the scene keeps that camera", scene.camera == still, scene.camera.name)
    scene.camera = child
    yield from shows("camera with an animated parent", "red")
    parent.location.x = 10
    yield from shows("parent moved", "green")
    parent.location.x = 0
    scene.camera = animated
    animated.location.x = 20
    yield from shows("back to the first camera, moved", "blue")
    toggle()
    yield .5

    scene.camera = still
    bpy.ops.render.render('INVOKE_DEFAULT')
    yield 1.0
    yield from shows("final render: animation and marker", "red")

    scene.camera = still
    toggle()
    yield from shows("interactive after a final render", "blue")
    scene.camera = animated
    animated.location.x = 10
    yield from shows("and the animated camera moved", "green")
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
