# SPDX-FileCopyrightText: 2026 Mirror Visuals
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""BlenderViz: Light Mix in the interactive render. The light groups are made without scanning, and each light can be
mixed and turned off while it renders and when it is finished, also with denoising and with compositing.

Opens a window for about half a minute (not for background mode):
blender --factory-startup --python tests/python/bl_viz_frame_buffer_light_mix.py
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
import OpenImageIO

TMP = tempfile.mkdtemp(prefix="viz_frame_buffer_light_mix_")
failed = []
scene = bpy.context.scene
renders = [0]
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
    # Not as an image of the file: adding one renders the scene again, which hides a mix that does not show.
    image = OpenImageIO.ImageInput.open(filepath)
    pixels = image.read_image("float")
    image.close()
    os.remove(filepath)
    h, w = pixels.shape[:2]
    color = pixels[int(h * .48):int(h * .52), int(w * .48):int(w * .52), :3].mean((0, 1))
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


def add_compositing():
    """Compositing as in files for final images: the render is denoised by a node."""
    tree = bpy.data.node_groups.new("Compositing", 'CompositorNodeTree')
    tree.interface.new_socket("Image", in_out='OUTPUT', socket_type='NodeSocketColor')
    layers = tree.nodes.new('CompositorNodeRLayers')
    denoise = tree.nodes.new('CompositorNodeDenoise')
    output = tree.nodes.new('NodeGroupOutput')
    tree.links.new(layers.outputs["Image"], denoise.inputs["Image"])
    tree.links.new(denoise.outputs["Image"], output.inputs["Image"])
    scene.compositing_node_group = tree
    return tree


def toggle():
    with bpy.context.temp_override(window=window, area=area):
        bpy.ops.render.interactive()


def add_light(name, color):
    light = bpy.data.lights.new(name, 'POINT')
    light.color = color
    light.energy = 400
    light.shadow_soft_size = .5
    ob = bpy.data.objects.new(name, light)
    ob.location = (0, 1, 1)
    scene.collection.objects.link(ob)
    return ob


def run():
    for ob in list(bpy.data.objects):
        bpy.data.objects.remove(ob)
    layer = bpy.context.view_layer
    scene.render.engine = 'CYCLES'
    scene.cycles.use_denoising = True
    scene.render.resolution_x, scene.render.resolution_y = 480, 270
    scene.world.node_tree.nodes["Background"].inputs[1].default_value = .05
    bpy.ops.mesh.primitive_plane_add(size=20, location=(0, 5, 0), rotation=(math.pi / 2, 0, 0))
    camera = bpy.data.objects.new("Camera", bpy.data.cameras.new("Camera"))
    camera.rotation_euler = (math.pi / 2, 0, 0)
    scene.collection.objects.link(camera)
    scene.camera = camera
    red, blue = add_light("Red", (1, 0, 0)), add_light("Blue", (0, 0, 1))
    red.data.energy = 1200
    # A small lamp behind the camera, with a material that emits green light.
    bpy.ops.mesh.primitive_uv_sphere_add(radius=.3, location=(0, -2, 1))
    lamp = bpy.context.object
    material = bpy.data.materials.new("Glow")
    shader = material.node_tree.nodes["Principled BSDF"]
    shader.inputs["Emission Color"].default_value = (0, 1, 0, 1)
    shader.inputs["Emission Strength"].default_value = 300
    lamp.data.materials.append(material)

    area.type = 'IMAGE_EDITOR'
    yield .5
    for denoise in (False, True):
        for samples, state in ((4096, "rendering"), (8, "finished")):
            info = "%s, Denoise Light Groups %s" % (state, "on" if denoise else "off")
            scene.cycles.samples = samples
            layer.use_light_mix_denoise = denoise
            toggle()
            yield 1.5
            area.spaces.active.image = bpy.data.images["Render Result"]
            groups = layer.lightgroups
            if not denoise and samples > 8:
                check("light groups are made without scanning", layer.use_light_mix and
                      sorted(g.name for g in groups) == ["Blue", "Emissive", "Red", "World"], [g.name for g in groups])
                check("emissive objects have their own", lamp.lightgroup == "Emissive", lamp.lightgroup)
            for group in groups:
                group.mix_value = 0
            yield from shows("all off, " + info, "black")
            for name, color in (("Red", "red"), ("Blue", "blue"), ("Emissive", "green")):
                groups[name].mix_value = 1
                yield from shows("only %s, %s" % (name, info), color)
                groups[name].mix_value = 0
            yield from shows("all off again, " + info, "black")
            toggle()
            yield .4

    # The finished picture is the composited one: a mix has to composite it again, without rendering again.
    layer.use_light_mix_denoise = False
    tree = add_compositing()
    scene.cycles.samples = 8
    for denoise in (False, True):
        scene.cycles.use_denoising = denoise
        info = "composited, Denoise %s" % ("on" if denoise else "off")
        for group in layer.lightgroups:
            group.mix_value = 1
        toggle()
        yield 1.0
        for _i in range(100):
            if not bpy.app.is_job_running('RENDER'):
                break
            yield .1
        yield 1.0
        count = renders[0]
        for group in layer.lightgroups:
            group.mix_value = 0
        yield from shows("all off, " + info, "black")
        for name, color in (("Red", "red"), ("Blue", "blue"), ("Emissive", "green")):
            layer.lightgroups[name].mix_value = 1
            yield from shows("only %s, %s" % (name, info), color)
            layer.lightgroups[name].mix_value = 0
        yield from shows("all off again, " + info, "black")
        check("mixing does not render again, " + info, count > 0 and renders[0] == count, (count, renders[0]))
        toggle()
        yield .4
    scene.compositing_node_group = None
    bpy.data.node_groups.remove(tree)

    scene.cycles.samples = 64
    toggle()
    yield 1.0
    added = add_light("Added", (0, 1, 0))
    yield from shows("a light added while it renders", "green")
    check("it has a light group", added.lightgroup == "Added" and "Added" in layer.lightgroups, added.lightgroup)
    layer.lightgroups["Added"].mix_value = 0
    yield from shows("and can be turned off", "black")
    toggle()
    yield .4

    scene.cycles.samples = 8
    bpy.ops.render.render('INVOKE_DEFAULT')
    yield 1.5
    yield from shows("final render, all off", "black")
    layer.lightgroups["Blue"].mix_value = 1
    yield from shows("final render, only Blue", "blue")


def count_render(*_args):
    renders[0] += 1


bpy.app.handlers.render_pre.append(count_render)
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
