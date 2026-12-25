# SPDX-FileCopyrightText: 2026 Mirror Visuals
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""BlenderViz: quick restarts of the interactive render. In a slow scene the first picture after a change
is at a lower resolution, and a render that is stopped to start the next one doesn't write its passes. Every
edit still has to show, the picture may not flash, and a render stopped by the user has a full result.

Opens a window for about a minute (not for background mode), renders on the CPU, or on the GPU with GPU=1:
blender --factory-startup --python tests/python/bl_viz_frame_buffer_restart.py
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

TMP = tempfile.mkdtemp(prefix="viz_frame_buffer_restart_")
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
    if color.max() < .02:
        return "black"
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


def toggle():
    with bpy.context.temp_override(window=window, area=area):
        bpy.ops.render.interactive()


def stop():
    toggle()
    start = time.perf_counter()
    while bpy.app.is_job_running('RENDER') and time.perf_counter() - start < 20:
        yield .05


def passes():
    """The mean of each pass of the result."""
    import OpenImageIO as oiio
    filepath = os.path.join(TMP, "result_%d.exr" % time.perf_counter_ns())
    settings = scene.render.image_settings
    settings.media_type = 'MULTI_LAYER_IMAGE'
    settings.file_format = 'OPEN_EXR_MULTILAYER'
    bpy.data.images["Render Result"].save_render(filepath)
    file = oiio.ImageInput.open(filepath)
    values = {}
    # Each pass is a part of the file.
    part = 0
    while file.seek_subimage(part, 0):
        spec = file.spec()
        pixels = file.read_image(part, 0, 0, spec.nchannels, "float")
        middle = pixels[int(spec.height * .4):int(spec.height * .6), int(spec.width * .4):int(spec.width * .6)]
        values.update({name: float(middle[..., k].mean()) for k, name in enumerate(spec.channelnames)})
        size = (spec.width, spec.height)
        part += 1
    file.close()
    os.remove(filepath)
    return values, size


def result_is(name, channel, all_passes):
    values, size = passes()
    color = {c: next(v for n, v in values.items() if n.endswith("Combined." + c)) for c in "RGB"}
    others = [v for c, v in color.items() if c != channel]
    check(name, color[channel] > .3 and max(others) < .1 and size == (SIZE, SIZE), "%s %s" % (color, size))
    if all_passes:
        depth = [v for n, v in values.items() if ".Depth." in n]
        check(name + ", depth pass", bool(depth) and abs(depth[0] - 5) < .2, depth or sorted(values))


SIZE = 2400


def run():
    for ob in list(bpy.data.objects):
        bpy.data.objects.remove(ob)
    scene.render.engine = 'CYCLES'
    scene.world = None
    scene.cycles.samples = 4096
    scene.cycles.use_denoising = False
    if os.environ.get("GPU"):
        prefs = bpy.context.preferences.addons["cycles"].preferences
        prefs.compute_device_type = os.environ.get("GPU_TYPE", 'CUDA')
        prefs.get_devices()
        for device in prefs.devices:
            device.use = device.type == prefs.compute_device_type
        scene.cycles.device = 'GPU'
    scene.render.resolution_x = scene.render.resolution_y = SIZE
    bpy.context.view_layer.use_pass_z = True

    bpy.ops.mesh.primitive_plane_add(size=9, location=(0, 5, 0), rotation=(math.pi / 2, 0, 0))
    wall = bpy.context.object
    material = bpy.data.materials.new("Wall")
    nodes = material.node_tree.nodes
    nodes.clear()
    emission = nodes.new('ShaderNodeEmission')
    color = emission.inputs[0]
    output = nodes.new('ShaderNodeOutputMaterial')
    material.node_tree.links.new(emission.outputs[0], output.inputs[0])
    wall.data.materials.append(material)
    color.default_value = (1, 0, 0, 1)

    # Lit by a lamp: the colour of the lamp shows.
    bpy.ops.mesh.primitive_plane_add(size=9, location=(30, 5, 0), rotation=(math.pi / 2, 0, 0))
    lit = bpy.context.object
    lamp = bpy.data.objects.new("Lamp", bpy.data.lights.new("Lamp", 'POINT'))
    lamp.location = (30, 0, 0)
    lamp.data.energy = 3000
    lamp.data.color = (0, 1, 0)
    scene.collection.objects.link(lamp)

    # Animated, as only that is evaluated again for the frame.
    camera = bpy.data.objects.new("Camera", bpy.data.cameras.new("Camera"))
    camera.rotation_euler = (math.pi / 2, 0, 0)
    scene.collection.objects.link(camera)
    scene.camera = camera
    camera.keyframe_insert("location", frame=1)
    strength = emission.inputs[1]
    strength.default_value = 1
    strength.keyframe_insert("default_value", frame=1)
    strength.default_value = 0
    strength.keyframe_insert("default_value", frame=20)
    scene.frame_set(1)

    area.type = 'IMAGE_EDITOR'
    yield .5
    toggle()
    yield 3
    area.spaces.active.image = bpy.data.images["Render Result"]
    with bpy.context.temp_override(
            window=window, area=area, region=next(r for r in area.regions if r.type == 'WINDOW')):
        bpy.ops.image.view_all(fit_view=True)
    yield from shows("start", "red")
    color.default_value = (0, 0, 1, 1)
    yield from shows("material changed", "blue")
    wall.location.x = 60
    yield from shows("object moved away", "black")
    wall.location.x = 0
    yield from shows("object moved back", "blue")
    scene.frame_set(20)
    yield from shows("material animated to black", "black")
    scene.frame_set(1)
    yield from shows("back at the first frame", "blue")
    camera.location.x = 30
    yield from shows("lamp", "green")
    lamp.data.color = (1, 0, 0)
    yield from shows("colour of the lamp changed", "red")
    lamp.hide_render = True
    yield from shows("lamp hidden", "black")
    lamp.hide_render = False
    yield from shows("lamp shown", "red")
    lit.scale = (.001, .001, .001)
    yield from shows("object scaled", "black")
    lit.scale = (1, 1, 1)
    yield from shows("object scaled back", "red")
    camera.location.x = 0
    yield from shows("camera moved back", "blue")

    # Many changes: the picture stays blue.
    seen = {}
    start = time.perf_counter()
    while time.perf_counter() - start < 6:
        camera.location.x = .5 * math.sin(time.perf_counter() * 3)
        now = picture()
        seen[now] = seen.get(now, 0) + 1
        yield .02
    check("no flashes while dragging", set(seen) == {"blue"}, seen)
    camera.location.x = 0
    yield 4
    yield from stop()
    result_is("stopped by the user", "B", True)

    # Stopped at different moments after a change: at the lower resolution, or before the first picture.
    toggle()
    yield 2.5
    for k, delay in enumerate((.05, .15, .3, .5, .8, 1.5)):
        channel, value = (("R", (1, 0, 0, 1)), ("G", (0, 1, 0, 1)))[k % 2]
        color.default_value = value
        start = time.perf_counter()
        while not scene.render.render_has_pixels and time.perf_counter() - start < .1:
            yield .01
        yield .25
        while not scene.render.render_has_pixels and time.perf_counter() - start < 10:
            yield .005
        yield delay
        yield from stop()
        result_is("stopped %.2f s after the first picture" % delay, channel, False)
        toggle()
        yield 2.0
    yield from stop()

    # Paused right after a change: the change still shows, and the Light Mix works on it.
    toggle()
    yield 2.0
    group = bpy.context.view_layer.lightgroups["Emissive"]
    for k in range(6):
        channel, name, value = (("R", "red", (1, 0, 0, 1)), ("G", "green", (0, 1, 0, 1)))[k % 2]
        color.default_value = value
        yield .01 + .03 * k
        scene.render.render_pause = True
        yield from shows("paused right after a change", name)
        group.mix_value = 0.0
        yield from shows("Light Mix while paused", "black")
        group.mix_value = 1.0
        yield from shows("Light Mix while paused, back", name)
        scene.render.render_pause = False
        yield .5
    yield from stop()

    # The final render is not affected.
    scene.render.resolution_percentage = 100
    scene.cycles.samples = 2
    color.default_value = (0, 0, 1, 1)
    bpy.ops.render.render('INVOKE_DEFAULT')
    yield 1.0
    while bpy.app.is_job_running('RENDER'):
        yield .1
    result_is("final render", "B", True)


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
