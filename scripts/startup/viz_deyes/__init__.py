# SPDX-FileCopyrightText: 2027 Blender Authors
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""BlenderViz: DEYES denoiser for animations (experimental).

Renders the animation with few samples and the passes DEYES reads, cleans albedo and normal with Open
Image Denoise (they are noisy in fog, depth of field and grass), then runs DEYES on the whole sequence.
Everything happens in a second Blender, in the background, on a temporary copy of the file.

DEYES is a separate download with its own licenses and its own Python, see README.md. `run.py` is the
part that runs there. It knows nothing about Blender, so other renderers can use it too.
"""

import json
import os
import queue
import shutil
import subprocess
import tempfile
import threading

import bpy
from bpy.props import BoolProperty, EnumProperty, IntProperty, PointerProperty, StringProperty
from bpy.types import Operator, Panel, PropertyGroup

from .run import TAG, say

MAX_INDEX = 32767
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class DeyesError(Exception):
    pass


# -----------------------------------------------------------------------------
# Where DEYES is


def _config_path():
    return os.path.join(bpy.utils.user_resource('CONFIG'), "viz_deyes.json")


def _get_folder(_self):
    try:
        with open(_config_path(), encoding="utf-8") as fh:
            return str(json.load(fh).get("folder", ""))
    except (OSError, ValueError, AttributeError):
        return ""


def _set_folder(_self, value):
    path = _config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"folder": value}, fh)


def find_deyes(folder, model):
    """-> (folder with the package `deyes`, its Python)"""
    folder = os.path.abspath(bpy.path.abspath(folder)) if folder else ""
    code = next((p for p in (folder, os.path.join(folder, "code"))
                 if folder and os.path.isfile(os.path.join(p, "deyes", "denoiser.py"))), None)
    if code is None:
        raise DeyesError("Choose the folder of DEYES")
    if not os.path.isfile(os.path.join(code, "weights", "deyes_%s.pt" % model)):
        raise DeyesError("DEYES has no weights/deyes_%s.pt" % model)
    for base in (code, os.path.dirname(code)):
        for env in ("venv", ".venv"):
            for python in (("Scripts", "python.exe"), ("bin", "python3")):
                path = os.path.join(base, env, *python)
                if os.path.isfile(path):
                    return code, path
    raise DeyesError("DEYES has no Python environment (venv)")


# -----------------------------------------------------------------------------
# Checks


def problem(scene):
    """What makes DEYES impossible, or None."""
    if scene.render.engine != 'CYCLES':
        return "Only for Cycles"
    if not scene.camera:
        return "The scene has no camera"
    cameras = {scene.camera} | {m.camera for m in scene.timeline_markers if m.camera}
    if any(cam.type != 'CAMERA' or cam.data.type != 'PERSP' for cam in cameras):
        return "Only for perspective cameras"
    if scene.frame_step != 1:
        return "Set the frame step to 1"
    return None


def notes(scene):
    """What is different from a normal render."""
    result = []
    if scene.render.use_motion_blur:
        result.append("Rendered without motion blur")
    if scene.render.film_transparent:
        result.append("Rendered with the sky, not transparent")
    if scene.render.use_border:
        result.append("The whole picture is rendered, not the region")
    if scene.render.use_compositing and scene.compositing_node_group:
        result.append("Compositing is not applied")
    return result


# -----------------------------------------------------------------------------
# Render, in the background Blender


def _nodes(scene, layer, folder):
    """Compositor: every layer `run.py` reads in one file, albedo and normal cleaned."""
    tree = scene.compositing_node_group = bpy.data.node_groups.new("DEYES", "CompositorNodeTree")
    link = tree.links.new
    render = tree.nodes.new("CompositorNodeRLayers")
    render.scene, render.layer = scene, layer.name

    def math(kind, operation, a, b):
        node = tree.nodes.new(kind)
        node.operation = operation
        for sock, value in zip(node.inputs, (a, b)):
            if isinstance(value, bpy.types.NodeSocket):
                link(value, sock)
            else:
                sock.default_value = value
        return node.outputs[0]

    def clean(image, hdr):
        node = tree.nodes.new("CompositorNodeDenoise")
        node.inputs["HDR"].default_value = hdr
        node.inputs["Quality"].default_value = "High"
        link(image, node.inputs["Image"])
        return node.outputs[0]

    # DEYES learned an albedo that includes rough reflections. Cycles has them in a pass of their own.
    rough = math("ShaderNodeMath", 'GREATER_THAN', render.outputs["Denoising Roughness"], 0.075 ** 0.5)
    scale = tree.nodes.new("ShaderNodeVectorMath")
    scale.operation = 'SCALE'
    link(render.outputs["Denoising Specular Albedo"], scale.inputs[0])
    link(rough, scale.inputs["Scale"])
    albedo = math("ShaderNodeVectorMath", 'ADD', render.outputs["Denoising Albedo"], scale.outputs[0])
    albedo = math("ShaderNodeVectorMath", 'MINIMUM', albedo, (1.0, 1.0, 1.0))
    # The filter takes no negative values: -1..1 to 0..2 and back.
    normal = math("ShaderNodeVectorMath", 'ADD', render.outputs["Normal"], (1.0, 1.0, 1.0))
    normal = math("ShaderNodeVectorMath", 'SUBTRACT', clean(normal, True), (1.0, 1.0, 1.0))

    out = tree.nodes.new("CompositorNodeOutputFile")
    out.format.media_type = 'MULTI_LAYER_IMAGE'
    out.format.file_format = 'OPEN_EXR_MULTILAYER'
    out.format.color_depth = '32'
    out.format.exr_codec = 'ZIP'
    out.directory = folder
    out.file_name = "frame_####"
    for name, kind, source in (
            ("Color", 'RGBA', render.outputs["Image"]), ("Albedo", 'RGBA', clean(albedo, False)),
            ("Normal", 'VECTOR', normal), ("Position", 'VECTOR', render.outputs["Position"]),
            ("Depth", 'FLOAT', render.outputs["Depth"]), ("Motion", 'VECTOR', render.outputs["Vector"]),
            ("Object", 'FLOAT', render.outputs["Object Index"])):
        out.file_output_items.new(kind, name)
        link(source, out.inputs[name])


def _prepare(scene, layer, samples, folder):
    render, cycles = scene.render, scene.cycles
    render.use_motion_blur = False
    render.film_transparent = False
    render.use_border = False
    render.use_sequencer = False
    render.use_compositing = True
    for other in scene.view_layers:
        other.use = other == layer
    layer.use_pass_z = layer.use_pass_normal = layer.use_pass_position = True
    layer.use_pass_vector = layer.use_pass_object_index = True
    layer.cycles.denoising_store_passes = True
    cycles.use_denoising = False
    cycles.samples = samples
    cycles.time_limit = 0.0
    cycles.use_adaptive_sampling = False
    cycles.use_animated_seed = True      # The same noise in every frame would stay in the picture.
    cycles.filter_width = min(cycles.filter_width, 1.0)      # DEYES learned narrow pixel filters.
    _nodes(scene, layer, folder)


def _uses_object_index():
    """A material that reads the object index would look different with new numbers."""
    trees = [m.node_tree for m in bpy.data.materials if m.node_tree] + list(bpy.data.node_groups)
    return any(
        node.type == 'OBJECT_INFO' and node.outputs["Object Index"].is_linked for tree in trees for node in tree.nodes)


def _numbered(scene):
    """Own number for every object, so each surface can be followed to where it was a frame before."""
    if _uses_object_index():
        return {}
    objects = [ob for ob in scene.objects if ob.type not in {'EMPTY', 'LIGHT', 'CAMERA', 'ARMATURE'} and not ob.hide_render]
    for ob in bpy.data.objects:
        ob.pass_index = 0
    result = {}
    for i, ob in enumerate(objects[:MAX_INDEX], 1):
        ob.pass_index = i
        result[i] = ob
    return result


def _matrices(objects):
    graph = bpy.context.evaluated_depsgraph_get()
    return {i: ob.evaluated_get(graph).matrix_world.copy() for i, ob in objects.items()}


def _rows(matrix):
    return [list(row) for row in matrix]


def _render(scene, layer, samples, folder, total):
    os.makedirs(folder, exist_ok=True)
    frames = range(scene.frame_start, scene.frame_end + 1)
    names = {f: os.path.join(folder, "frame_%04d" % f) for f in frames}
    keep = set()
    if not scene.render.use_overwrite:
        keep = {f for f in frames if all(os.path.exists(names[f] + end) for end in (".exr", ".json"))}
    for name in os.listdir(folder):      # Older frames, also of a longer render, would mix with the new ones.
        stem, end = os.path.splitext(name)
        if stem.startswith("frame_") and end in {".exr", ".json"} and not (
                stem[6:].isdigit() and int(stem[6:]) in keep):
            os.remove(os.path.join(folder, name))
    _prepare(scene, layer, samples, folder)
    objects = _numbered(scene)
    size = scene.render.resolution_percentage / 100
    width, height = int(scene.render.resolution_x * size), int(scene.render.resolution_y * size)
    last = None
    for n, f in enumerate(frames):
        if f in keep:
            last = None
            continue
        say(text="Rendering", done=n, total=total)
        if last is None and n:
            scene.frame_set(f - 1)
            last = _matrices(objects)
        scene.frame_set(f)
        now = _matrices(objects)
        moves = {
            i: _rows(last[i] @ m.inverted()) for i, m in now.items()
            if last and last[i] != m and abs(m.determinant()) > 1e-12}
        last = now
        camera = scene.camera.evaluated_get(bpy.context.evaluated_depsgraph_get())
        info = {
            "camera": scene.camera.name, "matrix": _rows(camera.matrix_world.normalized()),
            "projection": _rows(camera.calc_matrix_camera(
                bpy.context.evaluated_depsgraph_get(), x=width, y=height,
                scale_x=scene.render.pixel_aspect_x, scale_y=scene.render.pixel_aspect_y)),
            "samples": samples, "moves": moves,
        }
        bpy.ops.render.render(write_still=False, scene=scene.name, layer=layer.name)
        if not os.path.exists(names[f] + ".exr"):
            raise DeyesError("Frame %d was not written" % f)
        with open(names[f] + ".json", "w", encoding="utf-8") as fh:      # Last: marks a complete frame.
            json.dump(info, fh)


def _denoise(code, python, frames, output, model, first, total):
    args = [python, "-u", os.path.join(os.path.dirname(os.path.abspath(__file__)), "run.py"), code, frames, output, model]
    env = {k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "PYTHONHOME"}}
    env["VIZ_DEYES_PIPE"] = "1"
    process = subprocess.Popen(
        args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
        errors="replace", env=env, creationflags=NO_WINDOW)
    result = {}
    for line in process.stdout:
        if not line.startswith(TAG):
            print(line, end="", flush=True)
            continue
        data = json.loads(line[len(TAG):])
        if "done" in data:
            say(text=data["text"], done=first + data["done"], total=total)
        else:
            result = data
    process.wait()
    if "finished" not in result:
        raise DeyesError(result.get("error", "DEYES stopped"))
    return result


def _pictures(scene, source, target, first, total):
    """PNG with the colour management of the scene."""
    os.makedirs(target, exist_ok=True)
    settings = scene.render.image_settings
    settings.media_type = 'IMAGE'
    settings.file_format = 'PNG'
    settings.color_mode = 'RGB'
    settings.color_depth = '8'
    names = sorted(n for n in os.listdir(source) if n.startswith("deyes_") and n.endswith(".exr"))
    for n, name in enumerate(names):
        say(text="Saving PNG", done=first + n, total=total)
        image = bpy.data.images.load(os.path.join(source, name))
        image.save_render(os.path.join(target, name[:-4] + ".png"), scene=scene)
        bpy.data.images.remove(image)


def _child(job):
    scene = bpy.data.scenes[job["scene"]]
    bpy.context.window.scene = scene
    layer = scene.view_layers[job["layer"]]
    bpy.context.window.view_layer = layer
    settings = scene.viz_deyes
    out = job["out"]
    frames, denoised, png = (os.path.join(out, name) for name in ("frames", "denoised", "png"))
    count = scene.frame_end - scene.frame_start + 1
    if not job["render"]:
        from .run import frame_numbers
        count = len(frame_numbers(frames)) if os.path.isdir(frames) else 0
        if not count:
            raise DeyesError("No rendered frames in " + frames)
    start = count if job["render"] else 0
    total = start + count * (2 if settings.use_png else 1)
    if job["render"]:
        _render(scene, layer, settings.samples, frames, total)
        scene.render.use_persistent_data = False      # Gives the graphics memory back before DEYES needs it.
    for folder in (denoised, png):
        for name in os.listdir(folder) if os.path.isdir(folder) else ():
            if name.startswith("deyes_") and name.endswith((".exr", ".png")):
                os.remove(os.path.join(folder, name))
    result = _denoise(job["code"], job["python"], frames, denoised, settings.model, start, total)
    if settings.use_png:
        _pictures(scene, denoised, png, start + count, total)
    say(finished=count, memory=result["memory"], device=result["device"])


def child_main(path):
    """Called by the background Blender."""
    import traceback
    try:
        with open(path, encoding="utf-8") as fh:
            _child(json.load(fh))
    except Exception as ex:
        traceback.print_exc()
        say(error=str(ex) or type(ex).__name__)
        os._exit(1)


# -----------------------------------------------------------------------------
# User interface


class VizDeyesSettings(PropertyGroup):
    samples: IntProperty(
        name="Samples", description="Cycles samples per pixel. DEYES is made for 4 to 64", default=16, min=1, max=4096)
    model: EnumProperty(
        name="Model",
        items=(
            ('default', "Best", "Reads three frames before and after. Needs about 8 GB of graphics memory in Full HD, 14 GB in 2560 x 1440"),
            ('interactive', "Light", "Only reads the frame before. Faster, and for 4K, where it needs about 20 GB"),
        ),
        default='default',
    )
    use_png: BoolProperty(
        name="Save PNG Too", description="Also save every frame as PNG, with the color management of the scene", default=True)
    directory: StringProperty(
        name="Folder", description="Folder for the rendered and the clean frames", subtype='DIR_PATH', default="//deyes/")
    folder: StringProperty(
        name="DEYES", description="Folder of DEYES, with the weights and its Python environment. The same for all files",
        subtype='DIR_PATH', get=_get_folder, set=_set_folder)


class RENDER_OT_viz_deyes(Operator):
    bl_idname = "render.viz_deyes"
    bl_label = "Render and Denoise Animation"
    bl_description = (
        "Render the frame range with few samples and clean it with DEYES. Runs in the background, the scene is "
        "not changed. With Overwrite off in the output settings, frames that are there are kept")
    _running = None

    render: BoolProperty(name="Render", description="Off: only denoise the frames rendered before", default=True,
                         options={'SKIP_SAVE'})

    @classmethod
    def description(cls, _context, properties):
        return cls.bl_description if properties.render else "Denoise the frames in the folder again, without rendering"

    @classmethod
    def poll(cls, context):
        if cls._running:
            return False
        text = problem(context.scene)
        if text:
            cls.poll_message_set(text)
        return not text

    def _start(self, context):
        settings = context.scene.viz_deyes
        if settings.directory.startswith("//") and not bpy.data.filepath:
            raise DeyesError("Save the file first, or choose a folder")
        code, python = find_deyes(settings.folder, settings.model)
        self.out = os.path.abspath(bpy.path.abspath(settings.directory))
        try:
            os.makedirs(self.out, exist_ok=True)
        except OSError as ex:
            raise DeyesError("Cannot write to the folder: " + str(ex))
        self.temp = tempfile.mkdtemp(prefix="viz_deyes_")
        path, job = os.path.join(self.temp, "scene.blend"), os.path.join(self.temp, "job.json")
        with open(job, "w", encoding="utf-8") as fh:
            json.dump({"scene": context.scene.name, "layer": context.view_layer.name, "out": self.out, "code": code,
                       "python": python, "render": self.render}, fh)
        bpy.ops.wm.save_as_mainfile(filepath=path, copy=True, compress=False)
        args = [bpy.app.binary_path, "--background"]
        if bpy.app.factory_startup:
            args.append("--factory-startup")
        args.append(
            "--enable-autoexec" if context.preferences.filepaths.use_scripts_auto_execute else "--disable-autoexec")
        args += [path, "--python-exit-code", "1", "--python-expr", "import viz_deyes; viz_deyes.child_main(%r)" % job]
        self.process = subprocess.Popen(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
        self.lines = queue.Queue()
        self.log = []
        self.result = {}
        threading.Thread(target=self._read, args=(self.process.stdout, self.lines), daemon=True).start()
        RENDER_OT_viz_deyes._running = {"text": "Starting", "factor": 0.0}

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
        if "done" in data:
            self._running.update(text=data["text"], factor=data["done"] / max(data["total"], 1))
        else:
            self.result = data

    def _end(self):
        self.process.wait()
        RENDER_OT_viz_deyes._running = None
        shutil.rmtree(self.temp, ignore_errors=True)

    def _finish(self):
        self._end()
        self.process.stdout.close()
        if "finished" in self.result:
            text = "%d frames denoised, in %s" % (self.result["finished"], self.out)
            if self.result["device"] == "cpu":
                text += ". DEYES found no graphics card and used the processor"
            self.report({'INFO'}, text)
            return {'FINISHED'}
        print("\n".join(self.log))
        self.report({'ERROR'}, "DEYES: " + self.result.get("error", "stopped, see the console"))
        return {'CANCELLED'}

    def execute(self, context):
        """Without a window, or from a script: wait until it is done."""
        try:
            self._start(context)
        except DeyesError as ex:
            self.report({'ERROR'}, str(ex))
            return {'CANCELLED'}
        while (line := self.lines.get()) is not None:
            self._take(line)
        return self._finish()

    def invoke(self, context, _event):
        try:
            self._start(context)
        except DeyesError as ex:
            self.report({'ERROR'}, str(ex))
            return {'CANCELLED'}
        self.timer = context.window_manager.event_timer_add(0.25, window=context.window)
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        if event.type != 'TIMER':
            return {'PASS_THROUGH'}
        if self._running.get("cancel"):
            self.cancel(context)
            self.report({'INFO'}, "DEYES stopped")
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
        """Stop, also when Blender closes or opens another file. DEYES ends with the background Blender."""
        self.process.kill()
        self._end()
        context.window_manager.event_timer_remove(self.timer)


class RENDER_OT_viz_deyes_stop(Operator):
    bl_idname = "render.viz_deyes_stop"
    bl_label = "Stop"
    bl_description = "Stop DEYES. Frames already written stay in the folder"

    def execute(self, _context):
        if RENDER_OT_viz_deyes._running:
            RENDER_OT_viz_deyes._running["cancel"] = True
        return {'FINISHED'}


class RENDER_PT_viz_deyes(Panel):
    bl_label = "DEYES Animation Denoiser (Experimental)"
    bl_space_type = 'PROPERTIES'
    bl_region_type = 'WINDOW'
    bl_context = "render"
    bl_options = {'DEFAULT_CLOSED'}
    bl_order = 101

    @classmethod
    def poll(cls, context):
        return context.engine == 'CYCLES'

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        scene = context.scene
        settings = scene.viz_deyes
        running = RENDER_OT_viz_deyes._running

        col = layout.column()
        col.enabled = not running
        col.prop(settings, "samples")
        col.row().prop(settings, "model", expand=True)
        col.prop(settings, "use_png")
        col.prop(settings, "directory")
        col.prop(settings, "folder")

        if running:
            row = layout.row(align=True)
            row.progress(text=running["text"], factor=running["factor"])
            row.operator("render.viz_deyes_stop", text="", icon='X')
            return
        try:
            find_deyes(settings.folder, settings.model)
            missing = None
        except DeyesError as ex:
            missing = str(ex)
        text = problem(scene) or missing
        if text:
            layout.label(text=text, icon='ERROR')
        else:
            for text in notes(scene):
                layout.label(text=text, icon='INFO')
        col = layout.column(align=True)
        col.enabled = not missing
        count = scene.frame_end - scene.frame_start + 1
        col.operator("render.viz_deyes", text="Render and Denoise %d Frames" % count, icon='RENDER_ANIMATION')
        col.operator("render.viz_deyes", text="Denoise Again", icon='FILE_REFRESH').render = False


classes = (
    VizDeyesSettings,
    RENDER_OT_viz_deyes,
    RENDER_OT_viz_deyes_stop,
    RENDER_PT_viz_deyes,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.viz_deyes = PointerProperty(type=VizDeyesSettings)


def unregister():
    del bpy.types.Scene.viz_deyes
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
