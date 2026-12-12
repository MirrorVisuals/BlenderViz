# SPDX-FileCopyrightText: 2026 Mirror Visuals
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""BlenderViz: 360 Tour.

3D Viewport sidebar, Tour tab. Tour cameras are rendered as equirectangular panoramas (Cycles) and
written out as a static web tour (``index.html``, ``tour.json``, ``panos/``, ``thumbs/``):

- navigation hotspots between panoramas, placed on the floor under the target camera, for cameras
  closer than the link distance that can see each other;
- info points (objects in the "Tour Info" collection) and highlights (meshes in "Tour Highlights");
- a floor plan (top-down section render with cut walls filled, or an image of your own) shown as a
  minimap with the view direction;
- gallery, fullscreen, hide markers, autorotate, gyroscope / VR, accent colour and logo.

The geometry (line of sight, hotspot and marker positions, wall section) is the C++ module
``_viz_tour``; this file is the UI and drives the renders. Panoramas are world aligned: yaw 0 looks
along +Y. The data is kept in ``Scene.viz_tour`` and ``Object.viz_tour``.
"""

import bpy
import os
import re
import json
import math
import shutil
import threading
import functools
import webbrowser
import http.server
import socketserver
import numpy as np
from mathutils import Vector, Matrix, Euler
from bpy.props import (StringProperty, BoolProperty, IntProperty, FloatProperty,
                       EnumProperty, FloatVectorProperty, PointerProperty)
from bpy.types import PropertyGroup, Operator, Panel

import _viz_tour

INFO_COLL = "Tour Info"
HL_COLL = "Tour Highlights"
PSV = "5.15.1"
THREE = "0.185.1"
VIEWER_FILE = os.path.join(os.path.dirname(__file__), "viewer.html")


# ─────────────────────────────────────────────────────────────────────────────
#  Properties
# ─────────────────────────────────────────────────────────────────────────────

class VIZ_TourObjectProps(PropertyGroup):
    include: BoolProperty(name="In Tour", description="Render this camera as a tour panorama")
    order: IntProperty(name="Order", description="Position in the tour (lowest = start view)")
    title: StringProperty(name="Title", description="Name shown in the viewer (defaults to the object name)")
    caption: StringProperty(name="Caption", description="Short text in the bottom bar")
    description: StringProperty(name="Description", description="Longer text (HTML allowed) in the side panel")


class VIZ_TourSceneProps(PropertyGroup):
    output_dir: StringProperty(name="Output", subtype='DIR_PATH', default="//tour/")
    tour_title: StringProperty(name="Tour Title", default="Virtual Tour")
    resolution: EnumProperty(name="Resolution", default='4096', items=[
        ('1024', "1K (preview)", ""), ('2048', "2K", ""), ('4096', "4K", ""),
        ('6144', "6K", ""), ('8192', "8K", "")])
    samples: IntProperty(name="Samples", default=0, min=0, description="Cycles samples (0 = keep the scene's)")
    img_format: EnumProperty(name="Format", default='JPEG', items=[('JPEG', "JPEG", ""), ('WEBP', "WebP", "")])
    quality: IntProperty(name="Quality", default=88, min=10, max=100, subtype='PERCENTAGE')
    skip_existing: BoolProperty(name="Skip Existing Renders", default=False,
                                description="Re-export without rendering panoramas that already exist")

    link_distance: FloatProperty(name="Link Distance", default=8.0, min=0.1, unit='LENGTH',
                                 description="Cameras closer than this get a navigation hotspot")
    line_of_sight: BoolProperty(name="Line of Sight", default=True,
                                description="Only link cameras (and show markers) that can see each other")
    floor_hotspots: BoolProperty(name="Hotspots on Floor", default=True,
                                 description="Place hotspots on the floor below the target camera")
    info_distance: FloatProperty(name="Info Distance", default=12.0, min=0.1, unit='LENGTH',
                                 description="Info points and highlights show in panoramas within this range")

    floorplan: EnumProperty(name="Floor Plan", default='AUTO', items=[
        ('NONE', "None", ""), ('AUTO', "Auto (top section)", "Render a top-down section of the scene"),
        ('IMAGE', "Image", "Use your own plan image")])
    plan_cut: FloatProperty(name="Cut Offset", default=-0.4, unit='LENGTH',
                            description="Section plane height relative to the average camera height "
                                        "(-0.4 with 1.6 m cameras = 1.2 m cut, shows doors and windows)")
    plan_size: IntProperty(name="Plan Pixels", default=1600, min=256)
    plan_image: StringProperty(name="Plan Image", subtype='FILE_PATH')
    plan_min: FloatVectorProperty(name="Image Min XY", size=2, unit='LENGTH',
                                  description="World XY at the image's bottom-left corner")
    plan_max: FloatVectorProperty(name="Image Max XY", size=2, default=(10, 10), unit='LENGTH',
                                  description="World XY at the image's top-right corner")

    accent: FloatVectorProperty(name="Accent", subtype='COLOR_GAMMA', size=3, min=0, max=1,
                                default=(0.13, 0.55, 1.0))
    logo: StringProperty(name="Logo", subtype='FILE_PATH')
    autorotate: BoolProperty(name="Autorotate", default=False)
    vr: BoolProperty(name="Gyroscope / VR", default=True)
    port: IntProperty(name="Preview Port", default=8765, min=1024, max=65535)


# ─────────────────────────────────────────────────────────────────────────────
#  Helpers
# ─────────────────────────────────────────────────────────────────────────────

def slug(s):
    return re.sub(r"[^A-Za-z0-9_-]+", "-", s).strip("-").lower() or "node"


def esc(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def color_hex(c):
    return "#%02x%02x%02x" % tuple(max(0, min(255, round(v * 255))) for v in c)


def tour_cameras(scene):
    cams = [o for o in scene.objects if o.type == 'CAMERA' and o.viz_tour.include]
    return sorted(cams, key=lambda o: (o.viz_tour.order, o.name))


def coll_objects(name):
    c = bpy.data.collections.get(name)
    return list(c.all_objects) if c else []


def gather_triangles(context, skip):
    """World-space triangles of everything that renders (instances too), except `skip`.
    Returns (float32 tris (n, 9), int32 instance index per triangle)."""
    dg = context.evaluated_depsgraph_get()
    cache, chunks, ids = {}, [], []
    for k, inst in enumerate(dg.object_instances):
        ob = inst.object
        orig = (inst.instance_object if inst.is_instance else ob).original
        if ob.type not in {'MESH', 'CURVE', 'SURFACE', 'FONT', 'META'} or orig in skip or orig.hide_render:
            continue
        key = (ob.original.name, ob.data.as_pointer() if ob.data else 0)
        local = cache.get(key)
        if local is None:
            try:
                me = ob.to_mesh()
            except RuntimeError:
                continue
            if me is None:
                continue
            me.calc_loop_triangles()
            co = np.empty(len(me.vertices) * 3, np.float32)
            me.vertices.foreach_get("co", co)
            idx = np.empty(len(me.loop_triangles) * 3, np.int32)
            me.loop_triangles.foreach_get("vertices", idx)
            local = co.reshape(-1, 3)[idx].reshape(-1, 3, 3)
            ob.to_mesh_clear()
            cache[key] = local
        if not len(local):
            continue
        m = np.array(inst.matrix_world, np.float32)
        chunks.append((local @ m[:3, :3].T + m[:3, 3]).reshape(-1, 9))
        ids.append(np.full(len(local), k, np.int32))
    if not chunks:
        return np.zeros((0, 9), np.float32), np.zeros(0, np.int32)
    return np.ascontiguousarray(np.concatenate(chunks), np.float32), np.concatenate(ids)


# ─────────────────────────────────────────────────────────────────────────────
#  Rendering
# ─────────────────────────────────────────────────────────────────────────────

def render_panoramas(context, cams, ids, outdir, props, report):
    scene = context.scene
    r = scene.render
    ims = r.image_settings
    saved = {"engine": r.engine, "rx": r.resolution_x, "ry": r.resolution_y, "pct": r.resolution_percentage,
             "fp": r.filepath, "media": ims.media_type, "fmt": ims.file_format, "q": ims.quality,
             "cm": ims.color_mode, "cam": scene.camera, "samples": scene.cycles.samples}
    hl = coll_objects(HL_COLL)
    hl_hidden = {o: o.hide_render for o in hl}
    ext = ".jpg" if props.img_format == 'JPEG' else ".webp"
    w = int(props.resolution)
    try:
        r.engine = 'CYCLES'
        r.resolution_x, r.resolution_y, r.resolution_percentage = w, w // 2, 100
        ims.media_type = 'IMAGE'
        ims.file_format = props.img_format
        ims.color_mode = 'RGB'
        ims.quality = props.quality
        if props.samples > 0:
            scene.cycles.samples = props.samples
        for o in hl:
            o.hide_render = True
        for n, (cam, nid) in enumerate(zip(cams, ids)):
            path = os.path.join(outdir, "panos", nid + ext)
            if not (props.skip_existing and os.path.exists(path)):
                d = cam.data
                keep = (cam.matrix_world.copy(), d.type, d.panorama_type, d.latitude_min, d.latitude_max,
                        d.longitude_min, d.longitude_max, d.shift_x, d.shift_y)
                try:
                    d.type, d.panorama_type = 'PANO', 'EQUIRECTANGULAR'
                    d.latitude_min, d.latitude_max = -math.pi / 2, math.pi / 2
                    d.longitude_min, d.longitude_max = -math.pi, math.pi
                    d.shift_x = d.shift_y = 0.0
                    # Level and world aligned: the image centre looks along +Y, up is +Z.
                    cam.matrix_world = Matrix.Translation(keep[0].translation) @ \
                        Euler((math.pi / 2, 0, 0)).to_matrix().to_4x4()
                    scene.camera = cam
                    r.filepath = path
                    report({'INFO'}, "Rendering %d/%d: %s" % (n + 1, len(cams), cam.name))
                    bpy.ops.render.render(write_still=True)
                finally:
                    (cam.matrix_world, d.type, d.panorama_type, d.latitude_min, d.latitude_max,
                     d.longitude_min, d.longitude_max, d.shift_x, d.shift_y) = keep
            make_thumb(path, os.path.join(outdir, "thumbs", nid + ".jpg"))
    finally:
        r.engine = saved["engine"]
        r.resolution_x, r.resolution_y, r.resolution_percentage = saved["rx"], saved["ry"], saved["pct"]
        r.filepath = saved["fp"]
        ims.media_type = saved["media"]
        ims.file_format, ims.quality, ims.color_mode = saved["fmt"], saved["q"], saved["cm"]
        scene.camera = saved["cam"]
        scene.cycles.samples = saved["samples"]
        for o, h in hl_hidden.items():
            o.hide_render = h
    return ext


def make_thumb(src, dst):
    if not os.path.exists(src):
        return
    img = bpy.data.images.load(src, check_existing=False)
    try:
        img.scale(512, 256)
        img.save(filepath=dst, quality=82)
    finally:
        bpy.data.images.remove(img)


def render_floorplan(context, cams, tris, tri_obj, outdir, props):
    """Top-down orthographic section. Returns (file, w, h, minx, miny, maxx, maxy)."""
    scene = context.scene
    hl = set(coll_objects(HL_COLL))
    cut = sum(c.matrix_world.translation.z for c in cams) / len(cams) + props.plan_cut
    # Frame the plan on what the cut passes through (walls), so ground planes and terrain
    # around the building don't shrink it; everything if nothing is cut.
    z = tris[:, 2::3]
    crossing = tris[(z.min(1) < cut) & (z.max(1) > cut)] if len(tris) else tris
    src = crossing if len(crossing) else tris
    xy = src.reshape(-1, 3)[:, :2] if len(src) else np.zeros((0, 2), np.float32)
    eyes = np.array([c.matrix_world.translation[:2] for c in cams], np.float32)
    xy = np.concatenate([xy, eyes])
    minx, miny = xy.min(0)
    maxx, maxy = xy.max(0)
    pad = 0.05 * max(maxx - minx, maxy - miny, 1.0)
    minx, miny, maxx, maxy = float(minx - pad), float(miny - pad), float(maxx + pad), float(maxy + pad)
    ww, hh = maxx - minx, maxy - miny
    if ww >= hh:
        W, H = props.plan_size, max(16, round(props.plan_size * hh / ww))
    else:
        W, H = max(16, round(props.plan_size * ww / hh)), props.plan_size

    # Cut walls: filled section from the C++ module, just under the camera's clip plane.
    fill = np.frombuffer(_viz_tour.section(tris, tri_obj, cut), np.float32).reshape(-1, 2)
    caps_me = bpy.data.meshes.new("_viz_tour_caps")
    if len(fill):
        co = np.column_stack([fill, np.full(len(fill), cut - 0.002, np.float32)])
        caps_me.vertices.add(len(co))
        caps_me.vertices.foreach_set("co", co.ravel())
        nt = len(co) // 3
        caps_me.loops.add(len(co))
        caps_me.loops.foreach_set("vertex_index", np.arange(len(co), dtype=np.int32))
        caps_me.polygons.add(nt)
        caps_me.polygons.foreach_set("loop_start", np.arange(0, len(co), 3, dtype=np.int32))
        caps_me.update()
    capmat = bpy.data.materials.new("_viz_tour_caps")
    capmat.diffuse_color = (0.02, 0.02, 0.02, 1)
    caps_me.materials.append(capmat)
    caps = bpy.data.objects.new("_viz_tour_caps", caps_me)
    scene.collection.objects.link(caps)

    cd = bpy.data.cameras.new("_viz_tour_plan")
    cd.type, cd.ortho_scale, cd.clip_start, cd.clip_end = 'ORTHO', max(ww, hh), 0.001, 10000
    co = bpy.data.objects.new("_viz_tour_plan", cd)
    scene.collection.objects.link(co)
    co.location = ((minx + maxx) / 2, (miny + maxy) / 2, cut)
    r, ims, sh = scene.render, scene.render.image_settings, scene.display.shading
    saved = (r.engine, r.resolution_x, r.resolution_y, r.resolution_percentage, r.filepath, r.film_transparent,
             ims.media_type, ims.file_format, ims.color_mode, scene.camera, sh.color_type, sh.light)
    hidden = {o: o.hide_render for o in hl}
    path = os.path.join(outdir, "floorplan.png")
    try:
        for o in hl:
            o.hide_render = True
        sh.color_type, sh.light = 'MATERIAL', 'FLAT'
        r.engine = 'BLENDER_WORKBENCH'
        r.resolution_x, r.resolution_y, r.resolution_percentage = W, H, 100
        r.film_transparent = True
        ims.media_type = 'IMAGE'
        ims.file_format, ims.color_mode = 'PNG', 'RGBA'
        scene.camera = co
        r.filepath = path
        bpy.ops.render.render(write_still=True)
    finally:
        (r.engine, r.resolution_x, r.resolution_y, r.resolution_percentage, r.filepath, r.film_transparent,
         ims.media_type, ims.file_format, ims.color_mode, scene.camera, sh.color_type, sh.light) = saved
        for o, h in hidden.items():
            o.hide_render = h
        bpy.data.objects.remove(co)
        bpy.data.cameras.remove(cd)
        bpy.data.objects.remove(caps)
        bpy.data.meshes.remove(caps_me)
        bpy.data.materials.remove(capmat)
    return "floorplan.png", W, H, minx, miny, maxx, maxy


def image_floorplan(outdir, props):
    src = bpy.path.abspath(props.plan_image)
    if not os.path.isfile(src):
        return None
    name = "floorplan" + os.path.splitext(src)[1].lower()
    shutil.copyfile(src, os.path.join(outdir, name))
    img = bpy.data.images.load(src, check_existing=False)
    W, H = img.size
    bpy.data.images.remove(img)
    return name, W, H, props.plan_min[0], props.plan_min[1], props.plan_max[0], props.plan_max[1]


# ─────────────────────────────────────────────────────────────────────────────
#  Tour data
# ─────────────────────────────────────────────────────────────────────────────

def build_tour(context, cams, ids, ext, plan, tris, props):
    dg = context.evaluated_depsgraph_get()
    infos = coll_objects(INFO_COLL)
    hl_objs = [o for o in coll_objects(HL_COLL) if o.type == 'MESH']

    hl_co, hl_sizes, hl_obj = [], [], []
    for k, o in enumerate(hl_objs):
        ev = o.evaluated_get(dg)
        me = ev.to_mesh()
        for p in me.polygons:
            hl_co += [c for v in p.vertices for c in (o.matrix_world @ me.vertices[v].co)]
            hl_sizes.append(len(p.vertices))
            hl_obj.append(k)
        ev.to_mesh_clear()

    eyes = np.array([c.matrix_world.translation[:] for c in cams], np.float32)
    info_co = np.array([o.matrix_world.translation[:] for o in infos], np.float32).reshape(-1, 3)
    links, node_infos, node_hl = _viz_tour.solve(
        tris, eyes, info_co, np.array(hl_co, np.float32), np.array(hl_sizes, np.int32),
        np.array(hl_obj, np.int32), props.link_distance, props.info_distance,
        props.line_of_sight, props.floor_hotspots)

    accent = color_hex(props.accent)
    nodes = []
    for i, (cam, nid) in enumerate(zip(cams, ids)):
        t = cam.viz_tour
        markers = []
        for k, (yaw, pitch) in node_infos[i]:
            o = infos[k]
            title = o.viz_tour.title or o.name
            markers.append({"id": "info-%d" % k, "html": '<div class="tm-info">i</div>', "anchor": "center center",
                            "position": {"yaw": yaw, "pitch": pitch}, "tooltip": esc(title),
                            "content": "<h2>%s</h2>%s" % (esc(title), o.viz_tour.description or ""),
                            "data": {"kind": "info"}})
        for k, shapes in sorted(node_hl[i].items()):
            o = hl_objs[k]
            title = o.viz_tour.title or o.name
            markers.append({"id": "hl-%d" % k, "polygon": [[list(p) for p in s] for s in shapes],
                            "tooltip": esc(title),
                            "content": "<h2>%s</h2>%s" % (esc(title), o.viz_tour.description or ""),
                            "svgStyle": {"fill": "var(--tm-accent-a)", "stroke": "var(--tm-accent)",
                                         "strokeWidth": "2px"},
                            "data": {"kind": "highlight"}})
        fwd = cam.matrix_world.to_3x3() @ Vector((0, 0, -1))
        node = {"id": nid, "panorama": "panos/%s%s" % (nid, ext), "thumbnail": "thumbs/%s.jpg" % nid,
                "name": t.title or cam.name, "caption": t.caption or t.title or cam.name,
                "description": t.description or None,
                "links": [{"nodeId": ids[j], "position": {"yaw": y, "pitch": p}} for j, (y, p) in links[i]],
                "markers": markers,
                "data": {"startYaw": round(math.atan2(fwd.x, fwd.y), 5),
                         "startPitch": round(math.atan2(fwd.z, math.hypot(fwd.x, fwd.y)), 5)}}
        if plan:
            _f, W, H, minx, miny, maxx, maxy = plan
            e = eyes[i]
            node["map"] = {"x": round(float(e[0] - minx) / (maxx - minx) * W, 1),
                           "y": round(float(maxy - e[1]) / (maxy - miny) * H, 1),
                           "color": accent, "tooltip": esc(node["name"])}
        nodes.append(node)

    return {"title": props.tour_title, "accent": accent, "autorotate": props.autorotate, "vr": props.vr,
            "logo": None, "nodes": nodes,
            "map": {"imageUrl": plan[0], "size": {"width": plan[1], "height": plan[2]}} if plan else None}


def write_site(outdir, tour, props):
    logo = bpy.path.abspath(props.logo) if props.logo else ""
    if logo and os.path.isfile(logo):
        name = "logo" + os.path.splitext(logo)[1].lower()
        shutil.copyfile(logo, os.path.join(outdir, name))
        tour["logo"] = name
    with open(os.path.join(outdir, "tour.json"), "w", encoding="utf-8") as f:
        json.dump(tour, f, indent=1)
    with open(VIEWER_FILE, encoding="utf-8") as f:
        html = f.read()
    html = (html.replace("__TITLE__", esc(tour["title"])).replace("__ACCENT__", tour["accent"])
            .replace("__PSV__", PSV).replace("__THREE__", THREE)
            .replace("__OGIMAGE__", tour["nodes"][0]["thumbnail"] if tour["nodes"] else ""))
    with open(os.path.join(outdir, "index.html"), "w", encoding="utf-8") as f:
        f.write(html)
    with open(os.path.join(outdir, "README.txt"), "w", encoding="utf-8") as f:
        f.write("Static virtual tour. Upload this whole folder to any web host.\n"
                "It must be served over http(s): opening index.html from disk will not load the panoramas.\n\n"
                "Link to one view:  index.html?node=<node id>\n"
                "Embed:  <iframe src=\"https://YOUR-HOST/tour/index.html\" width=\"100%\" height=\"600\" "
                "allow=\"fullscreen; gyroscope; accelerometer\" allowfullscreen></iframe>\n")


def run_export(context, report, render=True):
    props = context.scene.viz_tour
    cams = tour_cameras(context.scene)
    if not cams:
        report({'ERROR'}, "No tour cameras: select cameras and press Add Selected")
        return None
    outdir = bpy.path.abspath(props.output_dir)
    if not outdir:
        report({'ERROR'}, "Set an output folder (save the file first for relative paths)")
        return None
    for sub in ("", "panos", "thumbs"):
        os.makedirs(os.path.join(outdir, sub), exist_ok=True)
    ids, seen = [], set()
    for c in cams:
        base = nid = slug(c.viz_tour.title or c.name)
        k = 2
        while nid in seen:
            nid, k = "%s-%d" % (base, k), k + 1
        seen.add(nid)
        ids.append(nid)

    ext = ".jpg" if props.img_format == 'JPEG' else ".webp"
    if render:
        ext = render_panoramas(context, cams, ids, outdir, props, report)
    else:
        missing = [i for i in ids if not os.path.exists(os.path.join(outdir, "panos", i + ext))]
        if missing:
            report({'WARNING'}, "Panoramas not rendered yet: " + ", ".join(missing))

    tris, tri_obj = gather_triangles(context, set(coll_objects(INFO_COLL)) | set(coll_objects(HL_COLL)))
    plan = None
    if props.floorplan == 'AUTO':
        plan = render_floorplan(context, cams, tris, tri_obj, outdir, props)
    elif props.floorplan == 'IMAGE':
        plan = image_floorplan(outdir, props)
        if not plan:
            report({'WARNING'}, "Plan image not found: no minimap")

    tour = build_tour(context, cams, ids, ext, plan, tris, props)
    write_site(outdir, tour, props)
    nlinks = sum(len(n["links"]) for n in tour["nodes"]) // 2
    report({'INFO'}, "Tour exported: %d panoramas, %d hotspot links -> %s" % (len(cams), nlinks, outdir))
    return outdir


# ─────────────────────────────────────────────────────────────────────────────
#  Operators
# ─────────────────────────────────────────────────────────────────────────────

class VIZ_OT_tour_render(Operator):
    bl_idname = "viz_tour.render_export"
    bl_label = "Render & Export Tour"
    bl_description = "Render every tour camera as a 360 panorama and export the web tour"

    def execute(self, context):
        return {'FINISHED'} if run_export(context, self.report, render=True) else {'CANCELLED'}


class VIZ_OT_tour_export(Operator):
    bl_idname = "viz_tour.export_only"
    bl_label = "Update Tour"
    bl_description = "Rebuild hotspots, info points, highlights, plan and viewer without rendering the panoramas"

    def execute(self, context):
        return {'FINISHED'} if run_export(context, self.report, render=False) else {'CANCELLED'}


class VIZ_OT_tour_add_cams(Operator):
    bl_idname = "viz_tour.add_selected"
    bl_label = "Add Selected Cameras"
    bl_description = "Add the selected cameras to the tour"

    def execute(self, context):
        cams = tour_cameras(context.scene)
        nxt = (max(c.viz_tour.order for c in cams) + 1) if cams else 0
        for o in sorted(context.selected_objects, key=lambda o: o.name):
            if o.type == 'CAMERA' and not o.viz_tour.include:
                o.viz_tour.include, o.viz_tour.order = True, nxt
                nxt += 1
        return {'FINISHED'}


class VIZ_OT_tour_remove_cam(Operator):
    bl_idname = "viz_tour.remove_cam"
    bl_label = "Remove from Tour"
    name: StringProperty()

    def execute(self, context):
        o = bpy.data.objects.get(self.name)
        if o:
            o.viz_tour.include = False
        return {'FINISHED'}


class VIZ_OT_tour_move(Operator):
    bl_idname = "viz_tour.move_cam"
    bl_label = "Move"
    bl_description = "Change the order of the panoramas (the first is the start view)"
    name: StringProperty()
    step: IntProperty()

    def execute(self, context):
        cams = tour_cameras(context.scene)
        i = next((k for k, c in enumerate(cams) if c.name == self.name), None)
        j = None if i is None else i + self.step
        if j is not None and 0 <= j < len(cams):
            cams[i], cams[j] = cams[j], cams[i]
        for k, c in enumerate(cams):
            c.viz_tour.order = k
        return {'FINISHED'}


class VIZ_OT_tour_add_marker(Operator):
    bl_idname = "viz_tour.add_marker"
    bl_label = "Add Tour Marker"
    bl_description = "Add an info point or a highlight area at the 3D cursor"
    kind: EnumProperty(items=[('INFO', "Info Point", ""), ('HL', "Highlight", "")])

    def execute(self, context):
        cname = INFO_COLL if self.kind == 'INFO' else HL_COLL
        coll = bpy.data.collections.get(cname)
        if not coll:
            coll = bpy.data.collections.new(cname)
            context.scene.collection.children.link(coll)
        if self.kind == 'INFO':
            o = bpy.data.objects.new("Info", None)
            o.empty_display_type, o.empty_display_size = 'SPHERE', 0.15
        else:
            me = bpy.data.meshes.new("Highlight")
            s = 0.5
            me.from_pydata([(-s, 0, -s), (s, 0, -s), (s, 0, s), (-s, 0, s)], [], [(0, 1, 2, 3)])
            o = bpy.data.objects.new("Highlight", me)
            o.display_type = 'WIRE'
            o.hide_render = True
        o.location = context.scene.cursor.location
        coll.objects.link(o)
        for s in context.selected_objects:
            s.select_set(False)
        o.select_set(True)
        context.view_layer.objects.active = o
        return {'FINISHED'}


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


_server = {"httpd": None, "dir": None}


def stop_server():
    if _server["httpd"]:
        _server["httpd"].shutdown()
        _server["httpd"].server_close()
        _server.update(httpd=None, dir=None)


class VIZ_OT_tour_preview(Operator):
    bl_idname = "viz_tour.preview"
    bl_label = "Preview in Browser"
    bl_description = "Serve the tour folder on this computer and open it in the web browser"

    def execute(self, context):
        props = context.scene.viz_tour
        outdir = bpy.path.abspath(props.output_dir)
        if not os.path.isfile(os.path.join(outdir, "index.html")):
            self.report({'ERROR'}, "Export the tour first")
            return {'CANCELLED'}
        if _server["dir"] != outdir:
            stop_server()
        if not _server["httpd"]:
            socketserver.TCPServer.allow_reuse_address = True
            try:
                httpd = socketserver.ThreadingTCPServer(
                    ("127.0.0.1", props.port), functools.partial(_QuietHandler, directory=outdir))
            except OSError as ex:
                self.report({'ERROR'}, "Port %d is busy (%s): pick another port" % (props.port, ex))
                return {'CANCELLED'}
            httpd.daemon_threads = True
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            _server.update(httpd=httpd, dir=outdir)
        webbrowser.open("http://127.0.0.1:%d/index.html" % props.port)
        return {'FINISHED'}


# ─────────────────────────────────────────────────────────────────────────────
#  UI
# ─────────────────────────────────────────────────────────────────────────────

class _TourPanel:
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Tour"


class VIZ_PT_tour(_TourPanel, Panel):
    bl_label = "360 Tour"

    def draw(self, context):
        p = context.scene.viz_tour
        layout = self.layout
        layout.prop(p, "tour_title")
        layout.prop(p, "output_dir")
        box = layout.box()
        row = box.row()
        row.label(text="Panoramas", icon='CAMERA_DATA')
        row.operator("viz_tour.add_selected", text="Add Selected", icon='ADD')
        cams = tour_cameras(context.scene)
        if not cams:
            box.label(text="Select cameras, then Add Selected")
        for k, c in enumerate(cams):
            r = box.row(align=True)
            r.label(text="%d. %s" % (k + 1, c.viz_tour.title or c.name), icon='HOME' if k == 0 else 'NONE')
            op = r.operator("viz_tour.move_cam", text="", icon='TRIA_UP')
            op.name, op.step = c.name, -1
            op = r.operator("viz_tour.move_cam", text="", icon='TRIA_DOWN')
            op.name, op.step = c.name, 1
            r.operator("viz_tour.remove_cam", text="", icon='X').name = c.name
        col = layout.column(align=True)
        col.scale_y = 1.4
        col.operator("viz_tour.render_export", icon='RENDER_STILL')
        r = layout.row(align=True)
        r.operator("viz_tour.export_only", icon='FILE_REFRESH')
        r.operator("viz_tour.preview", icon='WORLD')


class VIZ_PT_tour_item(_TourPanel, Panel):
    bl_label = "Selected Item"
    bl_parent_id = "VIZ_PT_tour"

    def draw(self, context):
        layout = self.layout
        o = context.active_object
        r = layout.row(align=True)
        r.operator("viz_tour.add_marker", text="Info Point", icon='INFO').kind = 'INFO'
        r.operator("viz_tour.add_marker", text="Highlight", icon='MESH_PLANE').kind = 'HL'
        if o is None:
            return
        if o.type == 'CAMERA':
            layout.prop(o.viz_tour, "include")
        elif o in coll_objects(INFO_COLL):
            layout.label(text="Info point", icon='INFO')
        elif o in coll_objects(HL_COLL):
            layout.label(text="Highlight area", icon='MESH_PLANE')
        else:
            layout.label(text="Select a camera, info point or highlight")
            return
        layout.prop(o.viz_tour, "title")
        if o.type == 'CAMERA':
            layout.prop(o.viz_tour, "caption")
        layout.prop(o.viz_tour, "description")


class VIZ_PT_tour_render(_TourPanel, Panel):
    bl_label = "Render"
    bl_parent_id = "VIZ_PT_tour"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        p = context.scene.viz_tour
        layout = self.layout
        layout.prop(p, "resolution")
        layout.prop(p, "samples")
        layout.row().prop(p, "img_format", expand=True)
        layout.prop(p, "quality")
        layout.prop(p, "skip_existing")


class VIZ_PT_tour_hotspots(_TourPanel, Panel):
    bl_label = "Hotspots"
    bl_parent_id = "VIZ_PT_tour"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        p = context.scene.viz_tour
        layout = self.layout
        layout.prop(p, "link_distance")
        layout.prop(p, "info_distance")
        layout.prop(p, "line_of_sight")
        layout.prop(p, "floor_hotspots")


class VIZ_PT_tour_plan(_TourPanel, Panel):
    bl_label = "Floor Plan"
    bl_parent_id = "VIZ_PT_tour"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        p = context.scene.viz_tour
        layout = self.layout
        layout.prop(p, "floorplan", text="")
        if p.floorplan == 'AUTO':
            layout.prop(p, "plan_cut")
            layout.prop(p, "plan_size")
        elif p.floorplan == 'IMAGE':
            layout.prop(p, "plan_image")
            layout.prop(p, "plan_min")
            layout.prop(p, "plan_max")


class VIZ_PT_tour_viewer(_TourPanel, Panel):
    bl_label = "Viewer"
    bl_parent_id = "VIZ_PT_tour"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        p = context.scene.viz_tour
        layout = self.layout
        layout.prop(p, "accent")
        layout.prop(p, "logo")
        layout.prop(p, "autorotate")
        layout.prop(p, "vr")
        layout.prop(p, "port")


classes = (
    VIZ_TourObjectProps,
    VIZ_TourSceneProps,
    VIZ_OT_tour_render,
    VIZ_OT_tour_export,
    VIZ_OT_tour_add_cams,
    VIZ_OT_tour_remove_cam,
    VIZ_OT_tour_move,
    VIZ_OT_tour_add_marker,
    VIZ_OT_tour_preview,
    VIZ_PT_tour,
    VIZ_PT_tour_item,
    VIZ_PT_tour_render,
    VIZ_PT_tour_hotspots,
    VIZ_PT_tour_plan,
    VIZ_PT_tour_viewer,
)


def register():
    for c in classes:
        bpy.utils.register_class(c)
    bpy.types.Object.viz_tour = PointerProperty(type=VIZ_TourObjectProps)
    bpy.types.Scene.viz_tour = PointerProperty(type=VIZ_TourSceneProps)


def unregister():
    stop_server()
    del bpy.types.Scene.viz_tour
    del bpy.types.Object.viz_tour
    for c in reversed(classes):
        bpy.utils.unregister_class(c)
