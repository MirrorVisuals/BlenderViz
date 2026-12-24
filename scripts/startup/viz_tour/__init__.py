# SPDX-FileCopyrightText: 2026 Mirror Visuals
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""BlenderViz: 360 Tour Editor.

An editor of its own (Editor Type menu > 360 Tour Editor) for web virtual tours made from panorama
images (2:1 equirectangular renders from any renderer), independent of the scene:

- **Import Folder** makes one Panorama node per image. Connecting two nodes makes a hotspot in
  each panorama pointing to the other.
- **360 View** (sidebar, header, or Tab on a node): look around the active panorama, drag hotspots
  and info points to where they belong, set the start view, double-click a hotspot to walk to it.
- **Floor Plan**: an image of your plan, with a pin per panorama and its north (the view direction
  that points up on the plan), for the minimap.
- **Preview** exports to a temporary folder and opens it in the web browser; **Export** writes the
  static site (``index.html``, ``tour.json``, ``panos/``, ``thumbs/``) to upload anywhere.

Angles follow the viewer: yaw 0 is the middle of the image, positive to the right; pitch positive up.
"""

import bpy
import os
import re
import json
import math
import uuid
import shutil
import subprocess
import threading
import functools
import webbrowser
import http.server
import socketserver

import blf
import gpu
from gpu_extras.batch import batch_for_shader
import nodeitems_utils
from nodeitems_utils import NodeCategory, NodeItem
from bpy.props import (StringProperty, BoolProperty, IntProperty, FloatProperty, EnumProperty,
                       FloatVectorProperty, PointerProperty, CollectionProperty)
from bpy.types import NodeTree, Node, NodeSocket, PropertyGroup, Operator, Panel

TREE = "VizTourTree"
NODE = "VizTourPanoramaNode"
SOCKET = "VizTourLinkSocket"
PSV = "5.15.1"
THREE = "0.185.1"
VIEWER_FILE = os.path.join(os.path.dirname(__file__), "viewer.html")
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".exr", ".hdr", ".bmp"}
HIT_PX = 16


# ─────────────────────────────────────────────────────────────────────────────
#  Data
# ─────────────────────────────────────────────────────────────────────────────

class VizTourHotspot(PropertyGroup):
    target: StringProperty(description="uid of the panorama this hotspot leads to")
    yaw: FloatProperty(subtype='ANGLE')
    pitch: FloatProperty(subtype='ANGLE')


class VizTourInfo(PropertyGroup):
    title: StringProperty(name="Title", default="Info")
    text: StringProperty(name="Text", description="Shown in the side panel (HTML allowed)")
    yaw: FloatProperty(subtype='ANGLE')
    pitch: FloatProperty(subtype='ANGLE')


def _redraw(self, context):
    for win in context.window_manager.windows:
        for area in win.screen.areas:
            if area.type == 'NODE_EDITOR':
                area.tag_redraw()


def _schedule_sync(self=None, context=None):
    """Sync on the next event loop turn: tree updates come while links are still being edited."""
    if not bpy.app.timers.is_registered(sync_all):
        bpy.app.timers.register(sync_all, first_interval=0.0)


class VizTourLinkSocket(NodeSocket):
    bl_idname = SOCKET
    bl_label = "Link"

    two_way: BoolProperty(name="Return", default=True, update=_schedule_sync,
                          description="Also put a hotspot in the connected panorama to come back here")

    def draw(self, context, layout, node, text):
        if not self.is_linked:
            layout.label(text="Connect" if self.is_output else "")
            return
        other = self.links[0].to_node if self.is_output else self.links[0].from_node
        name = other.name_shown() if other.bl_idname == NODE else other.name
        if self.is_output:
            row = layout.row(align=True)
            row.label(text="To " + name)
            row.prop(self, "two_way", text="", icon='ARROW_LEFTRIGHT' if self.two_way else 'FORWARD')
        else:
            layout.label(text="From " + name)

    @classmethod
    def draw_color_simple(cls):
        return (0.2, 0.6, 1.0, 1.0)


class VizTourTreeBase:
    @classmethod
    def poll(cls, context):
        return context.space_data.type == 'NODE_EDITOR' and context.space_data.tree_type == TREE


class VizTourPanoramaNode(VizTourTreeBase, Node):
    """A panorama of the tour. Connect two panoramas to put a hotspot in each, pointing to the other"""
    bl_idname = NODE
    bl_label = "Panorama"
    bl_icon = 'IMAGE_DATA'
    bl_width_default = 220

    uid: StringProperty()
    image: PointerProperty(type=bpy.types.Image, name="Image", update=_redraw)
    title: StringProperty(name="Title", description="Name in the viewer (defaults to the image name)")
    caption: StringProperty(name="Caption", description="Short text in the bottom bar")
    description: StringProperty(name="Description", description="Longer text (HTML allowed) in the side panel")
    start_yaw: FloatProperty(name="Start Yaw", subtype='ANGLE')
    start_pitch: FloatProperty(name="Start Pitch", subtype='ANGLE')
    north: FloatProperty(name="North", subtype='ANGLE',
                         description="View direction (yaw) that points up on the floor plan")
    pin: BoolProperty(name="On Plan")
    pin_x: FloatProperty(min=0, max=1, default=0.5)
    pin_y: FloatProperty(min=0, max=1, default=0.5, description="From the top of the plan")
    hotspots: CollectionProperty(type=VizTourHotspot)
    infos: CollectionProperty(type=VizTourInfo)
    info_index: IntProperty()

    @classmethod
    def poll(cls, ntree):
        return ntree.bl_idname == TREE

    def init(self, context):
        self.uid = uuid.uuid4().hex[:10]
        self.inputs.new(SOCKET, "In")
        self.outputs.new(SOCKET, "Out")

    def copy(self, node):
        self.uid = uuid.uuid4().hex[:10]
        self.hotspots.clear()

    def name_shown(self):
        return self.title or (bpy.path.display_name_from_filepath(self.image.filepath) if self.image else "Panorama")

    def draw_label(self):
        return self.name_shown()

    def draw_buttons(self, context, layout):
        if self.image:
            pv = self.image.preview_ensure()
            layout.template_icon(icon_value=pv.icon_id, scale=6.0)
        else:
            layout.template_ID(self, "image", open="image.open")
        row = layout.row(align=True)
        row.label(text="%d hotspots, %d info" % (len(self.hotspots), len(self.infos)))
        if self.pin:
            row.label(text="", icon='PINNED')

    def draw_buttons_ext(self, context, layout):
        layout.template_ID(self, "image", open="image.open")
        layout.prop(self, "title")
        layout.prop(self, "caption")
        layout.prop(self, "description")


def tour_nodes(tree):
    return [n for n in tree.nodes if n.bl_idname == NODE]


def node_by_uid(tree, uid):
    return next((n for n in tour_nodes(tree) if n.uid == uid), None)


def plan_direction(tree, a, b):
    """Yaw in panorama a towards panorama b, from their plan pins and a's north (None if unknown)."""
    if not (tree.plan_image and a.pin and b.pin):
        return None
    w, h = tree.plan_image.size
    dx = (b.pin_x - a.pin_x) * w
    dy = (b.pin_y - a.pin_y) * h
    if abs(dx) + abs(dy) < 1e-6:
        return None
    return a.north + math.atan2(dx, -dy)


def fix_sockets(node):
    """One socket per connection, plus one free socket at the end of the inputs and the outputs."""
    tree = node.id_data
    for socks, name in ((node.inputs, "In"), (node.outputs, "Out")):
        # Split sockets with several connections (files from before, or links made by scripts).
        for sock in list(socks):
            for l in list(sock.links)[1:]:
                new = socks.new(SOCKET, name)
                if sock.is_output:
                    new.two_way = sock.two_way
                    other = l.to_socket
                    tree.links.remove(l)
                    tree.links.new(new, other)
                else:
                    other = l.from_socket
                    tree.links.remove(l)
                    tree.links.new(other, new)
        for i in reversed(range(len(socks) - 1)):
            if not socks[i].is_linked:
                socks.remove(socks[i])
        if not socks or socks[-1].is_linked:
            socks.new(SOCKET, name)
        for s in socks:
            if s.link_limit != 1:
                s.link_limit = 1


def sync_all():
    for tree in bpy.data.node_groups:
        if tree.bl_idname == TREE:
            sync_hotspots(tree)
    _redraw(None, bpy.context)
    return None


def sync_hotspots(tree):
    """A hotspot in A to B for every connection A -> B; with Return on, also one in B back to A."""
    if not tree.kept:
        # Only an editor showing it uses a tour: without this a closed one is lost with the next save.
        tree.use_fake_user = tree.kept = True
    nodes = tour_nodes(tree)
    for n in nodes:
        fix_sockets(n)
    seen = set()
    for n in nodes:  # repair uids (appended or duplicated by other means)
        if not n.uid or n.uid in seen:
            n.uid = uuid.uuid4().hex[:10]
        seen.add(n.uid)
    neigh = {n.uid: set() for n in nodes}
    links = list(tree.links)
    for l in links:
        a, b, two_way = l.from_node, l.to_node, getattr(l.from_socket, "two_way", True)
        for _ in range(100):  # through reroutes, back to the panorama
            if a.bl_idname != "NodeReroute":
                break
            before = next((k for k in links if k.to_node == a), None)
            if before is None:
                break
            a, two_way = before.from_node, getattr(before.from_socket, "two_way", True)
        if a.bl_idname == NODE and b.bl_idname == NODE and a != b:
            neigh[a.uid].add(b.uid)
            if two_way:
                neigh[b.uid].add(a.uid)
    for n in nodes:
        want = neigh[n.uid]
        for i in reversed(range(len(n.hotspots))):
            if n.hotspots[i].target not in want:
                n.hotspots.remove(i)
        have = {h.target for h in n.hotspots}
        for k, uid in enumerate(sorted(want - have)):
            h = n.hotspots.add()
            h.target = uid
            other = node_by_uid(tree, uid)
            yaw = plan_direction(tree, n, other) if other else None
            h.yaw = yaw if yaw is not None else (len(n.hotspots) - 1) * 0.8
            h.pitch = -0.35


class VizTourTree(NodeTree):
    """Web virtual tours from panorama images: import a folder, connect panoramas, place hotspots in 360"""
    bl_idname = TREE
    bl_label = "360 Tour Editor"
    bl_icon = 'WORLD'

    view_mode: EnumProperty(name="View", items=[
        ('NODES', "Nodes", "Connect panoramas", 'NODETREE', 0),
        ('PANO', "360 View", "Look around the active panorama and place its hotspots", 'WORLD', 1),
        ('PLAN', "Floor Plan", "Pin panoramas on the floor plan", 'MESH_GRID', 2)], update=_redraw)
    view_yaw: FloatProperty(subtype='ANGLE')
    view_pitch: FloatProperty(subtype='ANGLE')
    view_fov: FloatProperty(default=math.radians(90), min=math.radians(20), max=math.radians(130), subtype='ANGLE')

    title: StringProperty(name="Tour Title", default="Virtual Tour")
    style: EnumProperty(name="Style", default='MODERN', update=_redraw, items=[
        ('MODERN', "Modern", "Glass rings with an accent core and a soft pulse, blurred bars"),
        ('CLASSIC', "Classic", "Walking arrows on dark discs, serif type, solid bars"),
        ('MINIMAL', "Minimal", "Thin rings and small dots, no boxes, quiet controls")])
    accent: FloatVectorProperty(name="Accent", subtype='COLOR_GAMMA', size=3, min=0, max=1, default=(0.13, 0.55, 1.0))
    logo: StringProperty(name="Logo", subtype='FILE_PATH')
    autorotate: BoolProperty(name="Autorotate", default=False)
    vr: BoolProperty(name="Gyroscope / VR", default=True)
    plan_image: PointerProperty(type=bpy.types.Image, name="Floor Plan", update=_redraw)
    output_dir: StringProperty(name="Output", subtype='DIR_PATH', default="//tour/")
    max_width: EnumProperty(name="Max Width", default='8192', items=[
        ('4096', "4K", ""), ('6144', "6K", ""), ('8192', "8K", ""), ('0', "Original", "")])
    quality: IntProperty(name="JPEG Quality", default=88, min=10, max=100, subtype='PERCENTAGE')
    port: IntProperty(name="Preview Port", default=8765, min=1024, max=65535)
    online_name: StringProperty(name="Web Name", description="Name of the tour online: it becomes the end of "
                                "its web address (defaults to the tour title)")
    repo_url: StringProperty(name="Own Repository", description="Optional: publish to this git repository "
                             "instead of one made for you on GitHub (you set up its web hosting yourself)")
    site_name: StringProperty(name="Client Site", description="Website the tour is published to: one per "
                              "client, with a home page listing its tours (empty: 'tours'). Pick one or type a "
                              "new name", search=lambda self, context, text: site_names(self, text))
    site_owner: StringProperty(name="Account", description="GitHub account or organisation the client site "
                               "belongs to (empty: the account you are signed in with)",
                               search=lambda self, context, text: [n for n in account_names() if text.lower() in n.lower()])
    use_existing: BoolProperty(name="Use Existing Repository", description="Allow publishing into a repository "
                               "this editor didn't make: the tour goes in its own folder, nothing else is touched")
    publish_home: StringProperty()
    publish_clash: BoolProperty()
    publish_status: StringProperty()
    tour_uid: StringProperty()
    kept: BoolProperty()
    tour_uid_name: StringProperty()  # the tree's name when it got the uid: a duplicate has another one
    publish_url: StringProperty()

    def update(self):
        _schedule_sync()


# ─────────────────────────────────────────────────────────────────────────────
#  Panorama projection
# ─────────────────────────────────────────────────────────────────────────────

def view_basis(yaw, pitch):
    cp, sp, cy, sy = math.cos(pitch), math.sin(pitch), math.cos(yaw), math.sin(yaw)
    f = (sy * cp, cy * cp, sp)
    r = (cy, -sy, 0.0)
    u = (r[1] * f[2] - r[2] * f[1], r[2] * f[0] - r[0] * f[2], r[0] * f[1] - r[1] * f[0])
    return f, r, u


def project(tree, region, yaw, pitch):
    """Region pixel of a direction, or None when behind the view."""
    f, r, u = view_basis(tree.view_yaw, tree.view_pitch)
    cp = math.cos(pitch)
    d = (math.sin(yaw) * cp, math.cos(yaw) * cp, math.sin(pitch))
    z = sum(a * b for a, b in zip(d, f))
    if z <= 1e-3:
        return None
    th = math.tan(tree.view_fov / 2)
    aspect = region.width / max(region.height, 1)
    x = sum(a * b for a, b in zip(d, r)) / z / (th * aspect)
    y = sum(a * b for a, b in zip(d, u)) / z / th
    return (x + 1) / 2 * region.width, (y + 1) / 2 * region.height


def unproject(tree, region, px, py):
    f, r, u = view_basis(tree.view_yaw, tree.view_pitch)
    th = math.tan(tree.view_fov / 2)
    aspect = region.width / max(region.height, 1)
    x = (px / region.width * 2 - 1) * th * aspect
    y = (py / region.height * 2 - 1) * th
    d = [f[i] + x * r[i] + y * u[i] for i in range(3)]
    ln = math.sqrt(sum(c * c for c in d))
    d = [c / ln for c in d]
    return math.atan2(d[0], d[1]), math.asin(max(-1.0, min(1.0, d[2])))


_shader = {}


def pano_shader():
    if "pano" not in _shader:
        iface = gpu.types.GPUStageInterfaceInfo("viz_tour_pano")
        iface.smooth('VEC2', "uvInterp")
        info = gpu.types.GPUShaderCreateInfo()
        info.push_constant('VEC4', "view")    # yaw, pitch, tan(fov / 2), aspect
        info.push_constant('FLOAT', "lod")
        info.sampler(0, 'FLOAT_2D', "image")
        info.vertex_in(0, 'VEC2', "pos")
        info.vertex_out(iface)
        info.fragment_out(0, 'VEC4', "FragColor")
        info.vertex_source("void main() { uvInterp = pos * 0.5 + 0.5; gl_Position = vec4(pos, 0.0, 1.0); }")
        info.fragment_source(
            "void main() {"
            "  float cp = cos(view.y), sp = sin(view.y), cy = cos(view.x), sy = sin(view.x);"
            "  vec3 f = vec3(sy * cp, cy * cp, sp);"
            "  vec3 r = vec3(cy, -sy, 0.0);"
            "  vec3 u = cross(r, f);"
            "  vec2 s = (uvInterp * 2.0 - 1.0) * vec2(view.z * view.w, view.z);"
            "  vec3 d = normalize(f + s.x * r + s.y * u);"
            "  float yaw = atan(d.x, d.y);"
            "  float pitch = asin(clamp(d.z, -1.0, 1.0));"
            "  vec2 uv = vec2(0.5 + yaw / 6.28318530718, 0.5 + pitch / 3.14159265359);"
            "  FragColor = vec4(textureLod(image, uv, lod).rgb, 1.0);"
            "}")
        sh = gpu.shader.create_from_info(info)
        _shader["pano"] = sh
        _shader["pano_batch"] = batch_for_shader(sh, 'TRI_FAN', {"pos": ((-1, -1), (1, -1), (1, 1), (-1, 1))})
    return _shader["pano"], _shader["pano_batch"]


def flat_shader():
    return gpu.shader.from_builtin('UNIFORM_COLOR')


def draw_disc(x, y, radius, color, segments=24):
    sh = flat_shader()
    pts = [(x, y)] + [(x + radius * math.cos(a * 2 * math.pi / segments),
                       y + radius * math.sin(a * 2 * math.pi / segments)) for a in range(segments + 1)]
    batch = batch_for_shader(sh, 'TRI_FAN', {"pos": pts})
    sh.uniform_float("color", color)
    batch.draw(sh)


def draw_ring(x, y, r_in, r_out, color, segments=32):
    sh = flat_shader()
    pts = []
    for a in range(segments + 1):
        c, s = math.cos(a * 2 * math.pi / segments), math.sin(a * 2 * math.pi / segments)
        pts += [(x + r_in * c, y + r_in * s), (x + r_out * c, y + r_out * s)]
    batch = batch_for_shader(sh, 'TRI_STRIP', {"pos": pts})
    sh.uniform_float("color", color)
    batch.draw(sh)


def draw_hotspot(style, x, y, accent):
    """The hotspot as the chosen viewer style draws it."""
    if style == 'CLASSIC':
        draw_disc(x, y, 27, (0.06, 0.06, 0.06, 0.65))
        draw_ring(x, y, 25, 27, (1, 1, 1, 1))
        sh = flat_shader()  # chevron pointing up
        pts = [(x - 9, y - 3), (x, y + 6), (x + 9, y - 3), (x + 9, y - 9), (x, y), (x - 9, y - 9)]
        batch = batch_for_shader(sh, 'TRIS', {"pos": [pts[0], pts[1], pts[5], pts[1], pts[4], pts[5],
                                                      pts[1], pts[2], pts[4], pts[2], pts[3], pts[4]]})
        sh.uniform_float("color", (1, 1, 1, 1))
        batch.draw(sh)
    elif style == 'MINIMAL':
        draw_ring(x, y, 12, 14, (1, 1, 1, 1))
    else:
        draw_disc(x, y, 23, (1, 1, 1, 0.22))
        draw_ring(x, y, 20, 23, (1, 1, 1, 1))
        draw_disc(x, y, 14, accent)


def draw_rect(x0, y0, x1, y1, color):
    sh = flat_shader()
    batch = batch_for_shader(sh, 'TRI_FAN', {"pos": ((x0, y0), (x1, y0), (x1, y1), (x0, y1))})
    sh.uniform_float("color", color)
    batch.draw(sh)


def draw_text(x, y, text, size=13, color=(1, 1, 1, 1), center=False, shadow=True):
    fid = 0
    blf.size(fid, size * bpy.context.preferences.system.ui_scale)
    w, h = blf.dimensions(fid, text)
    if center:
        x -= w / 2
    if shadow:
        blf.color(fid, 0, 0, 0, 0.8)
        blf.position(fid, x + 1, y - 1, 0)
        blf.draw(fid, text)
    blf.color(fid, *color)
    blf.position(fid, x, y, 0)
    blf.draw(fid, text)
    return w, h


# ─────────────────────────────────────────────────────────────────────────────
#  Drawing the views
# ─────────────────────────────────────────────────────────────────────────────

def plan_rect(tree, region):
    """Where the plan image is drawn: (x0, y0, w, h) in region pixels."""
    iw, ih = tree.plan_image.size
    pad = 30
    s = min((region.width - 2 * pad) / max(iw, 1), (region.height - 2 * pad - 30) / max(ih, 1))
    w, h = iw * s, ih * s
    return (region.width - w) / 2, (region.height - h) / 2 + 15, w, h


def pin_pixel(tree, region, node):
    x0, y0, w, h = plan_rect(tree, region)
    return x0 + node.pin_x * w, y0 + (1 - node.pin_y) * h


def draw_callback():
    context = bpy.context
    space, region = context.space_data, context.region
    if space is None or space.tree_type != TREE or not space.edit_tree or region.type != 'WINDOW':
        return
    tree = space.edit_tree
    if tree.bl_idname != TREE or tree.view_mode == 'NODES':
        return
    gpu.state.blend_set('ALPHA')
    draw_rect(0, 0, region.width, region.height, (0.09, 0.09, 0.09, 1))
    if tree.view_mode == 'PANO':
        draw_pano(tree, region, tree.nodes.active)
    else:
        draw_plan(tree, region)
    gpu.state.blend_set('NONE')


def draw_pano(tree, region, node):
    if node is None or node.bl_idname != NODE or not node.image:
        draw_text(region.width / 2, region.height / 2, "Select a panorama node with an image", 16, center=True)
        return
    img = node.image
    try:
        tex = gpu.texture.from_image(img)
    except Exception as ex:
        draw_text(region.width / 2, region.height / 2, "Can't load %s (%s)" % (img.name, ex), 14, center=True)
        return
    sh, batch = pano_shader()
    th = math.tan(tree.view_fov / 2)
    tex_per_rad = img.size[0] / (2 * math.pi)
    screen_per_rad = region.height / (2 * th)
    sh.bind()
    sh.uniform_float("view", (tree.view_yaw, tree.view_pitch, th, region.width / max(region.height, 1)))
    sh.uniform_float("lod", max(0.0, math.log2(max(tex_per_rad / screen_per_rad, 1e-6))))
    sh.uniform_sampler("image", tex)
    batch.draw(sh)

    accent = (*tree.accent, 1)
    for h in node.hotspots:
        p = project(tree, region, h.yaw, h.pitch)
        target = node_by_uid(tree, h.target)
        if p is None or target is None:
            continue
        draw_hotspot(tree.style, p[0], p[1], accent)
        draw_text(p[0], p[1] - 36, target.name_shown(), 13, center=True)
    for k, inf in enumerate(node.infos):
        p = project(tree, region, inf.yaw, inf.pitch)
        if p is None:
            continue
        draw_disc(p[0], p[1], 14, (1, 1, 1, 0.9) if k == node.info_index else (1, 1, 1, 0.5))
        draw_disc(p[0], p[1], 11, accent)
        draw_text(p[0], p[1] - 5, "i", 14, center=True, shadow=False)
        draw_text(p[0], p[1] + 20, inf.title, 12, center=True)

    # Start view frame: a small mark at the start direction.
    p = project(tree, region, node.start_yaw, node.start_pitch)
    if p:
        draw_text(p[0], p[1] - 4, "+ start", 11, (1, 0.85, 0.3, 1), center=True)
    p = project(tree, region, node.north, 0.0) if node.pin else None
    if p:
        draw_text(p[0], p[1] + 6, "N (plan up)", 11, (0.6, 1, 0.6, 1), center=True)
    draw_rect(0, 0, region.width, 26, (0, 0, 0, 0.55))
    draw_text(10, 8, "%s    Drag: look   Wheel: zoom   Drag a hotspot or info point to move it   "
              "Double-click a hotspot: go there   Tab / Esc: nodes" % node.name_shown(), 12)


def draw_plan(tree, region):
    if not tree.plan_image:
        draw_text(region.width / 2, region.height / 2, "Choose a Floor Plan image in the sidebar (Tour tab)", 16, center=True)
        return
    try:
        tex = gpu.texture.from_image(tree.plan_image)
    except Exception:
        return
    x0, y0, w, h = plan_rect(tree, region)
    from gpu_extras.presets import draw_texture_2d
    draw_texture_2d(tex, (x0, y0), w, h)
    active = tree.nodes.active
    for n in tour_nodes(tree):
        if not n.pin:
            continue
        x, y = pin_pixel(tree, region, n)
        is_active = n == active
        # View cone towards the panorama's start view, measured from plan-up via north.
        ang = n.start_yaw - n.north
        sh = flat_shader()
        pts = [(x, y)] + [(x + 34 * math.sin(ang + a), y + 34 * math.cos(ang + a)) for a in (-0.5, -0.25, 0, 0.25, 0.5)]
        batch = batch_for_shader(sh, 'TRI_FAN', {"pos": pts})
        sh.uniform_float("color", (1, 1, 1, 0.35))
        batch.draw(sh)
        draw_disc(x, y, 11 if is_active else 9, (1, 1, 1, 1))
        draw_disc(x, y, 8 if is_active else 6, (*tree.accent, 1))
        draw_text(x, y + 16, n.name_shown(), 12, center=True)
    draw_rect(0, 0, region.width, 26, (0, 0, 0, 0.55))
    draw_text(10, 8, "Click: pin the active panorama   Click a pin: make it active   Drag a pin: move it   "
              "Tab / Esc: nodes", 12)


# ─────────────────────────────────────────────────────────────────────────────
#  View operator (modal: navigation, dragging, placing)
# ─────────────────────────────────────────────────────────────────────────────

class VIZ_OT_tour_view(Operator):
    """Show the 360 view or the floor plan of the tour in this editor"""
    bl_idname = "viz_tour.view"
    bl_label = "Tour View"
    mode: EnumProperty(items=[('NODES', "Nodes", ""), ('PANO', "360 View", ""), ('PLAN', "Floor Plan", "")])

    @classmethod
    def poll(cls, context):
        s = context.space_data
        return s and s.type == 'NODE_EDITOR' and s.tree_type == TREE and s.edit_tree

    def invoke(self, context, event):
        tree = context.space_data.edit_tree
        tree.view_mode = self.mode
        if self.mode == 'NODES':
            return {'FINISHED'}
        node = tree.nodes.active
        if self.mode == 'PANO' and node and node.bl_idname == NODE:
            tree.view_yaw, tree.view_pitch = node.start_yaw, node.start_pitch
        self.area = context.area
        self.region = next(r for r in context.area.regions if r.type == 'WINDOW')
        self.tree = tree
        self.drag = None
        self.last = None
        self.moved = False
        context.window_manager.modal_handler_add(self)
        context.area.tag_redraw()
        return {'RUNNING_MODAL'}

    def inside(self, event):
        r = self.region
        return r.x <= event.mouse_x < r.x + r.width and r.y <= event.mouse_y < r.y + r.height

    def over_panel(self, event):
        for r in self.area.regions:
            if r.type != 'WINDOW' and r.width > 1 and r.height > 1 and \
                    r.x <= event.mouse_x < r.x + r.width and r.y <= event.mouse_y < r.y + r.height:
                return True
        return False

    def local(self, event):
        return event.mouse_x - self.region.x, event.mouse_y - self.region.y

    def hit(self, mx, my):
        tree = self.tree
        node = tree.nodes.active
        if tree.view_mode == 'PANO' and node and node.bl_idname == NODE:
            items = [("HOT", i, h.yaw, h.pitch) for i, h in enumerate(node.hotspots)]
            items += [("INFO", i, f.yaw, f.pitch) for i, f in enumerate(node.infos)]
            for kind, i, yaw, pitch in items:
                p = project(tree, self.region, yaw, pitch)
                if p and (p[0] - mx) ** 2 + (p[1] - my) ** 2 <= HIT_PX ** 2:
                    return kind, i
        elif tree.view_mode == 'PLAN' and tree.plan_image:
            for n in tour_nodes(tree):
                if n.pin:
                    x, y = pin_pixel(tree, self.region, n)
                    if (x - mx) ** 2 + (y - my) ** 2 <= HIT_PX ** 2:
                        return "PIN", n.name
        return None

    def modal(self, context, event):
        tree = self.tree
        try:
            mode = tree.view_mode
        except ReferenceError:
            return {'CANCELLED'}
        if mode == 'NODES' or self.area.type != 'NODE_EDITOR' or self.area.spaces.active.edit_tree != tree:
            self.area.tag_redraw()
            return {'FINISHED'}
        if self.drag is None and (not self.inside(event) or self.over_panel(event)):
            return {'PASS_THROUGH'}
        mx, my = self.local(event)
        node = tree.nodes.active

        if event.type in {'ESC', 'TAB'} and event.value == 'PRESS':
            tree.view_mode = 'NODES'
            self.area.tag_redraw()
            return {'FINISHED'}

        if event.type in {'WHEELUPMOUSE', 'WHEELDOWNMOUSE'} and mode == 'PANO':
            tree.view_fov = tree.view_fov * (0.9 if event.type == 'WHEELUPMOUSE' else 1.1)
            self.area.tag_redraw()
            return {'RUNNING_MODAL'}

        if event.type == 'LEFTMOUSE' and event.value == 'DOUBLE_CLICK' and mode == 'PANO':
            h = self.hit(mx, my)
            if h and h[0] == "HOT" and node:
                target = node_by_uid(tree, node.hotspots[h[1]].target)
                if target:
                    open_pano(tree, target, node)
                    self.area.tag_redraw()
            return {'RUNNING_MODAL'}

        if event.type == 'LEFTMOUSE' and event.value == 'PRESS':
            h = self.hit(mx, my)
            self.drag = h or ("LOOK", None)
            self.last = (mx, my)
            self.moved = False
            if h and h[0] == "INFO" and node:
                node.info_index = h[1]
            if h and h[0] == "PIN":
                tree.nodes.active = tree.nodes[h[1]]
            return {'RUNNING_MODAL'}

        if event.type == 'MOUSEMOVE' and self.drag:
            self.moved = True
            kind, i = self.drag
            if kind == "LOOK" and mode == 'PANO':
                k = tree.view_fov / max(self.region.height, 1)
                tree.view_yaw -= (mx - self.last[0]) * k
                tree.view_pitch = max(-1.5, min(1.5, tree.view_pitch - (my - self.last[1]) * k))
            elif kind in {"HOT", "INFO"} and node:
                yaw, pitch = unproject(tree, self.region, mx, my)
                item = node.hotspots[i] if kind == "HOT" else node.infos[i]
                item.yaw, item.pitch = yaw, pitch
            elif kind == "PIN":
                self.set_pin(tree.nodes[i], mx, my)
            self.last = (mx, my)
            self.area.tag_redraw()
            return {'RUNNING_MODAL'}

        if event.type == 'LEFTMOUSE' and event.value == 'RELEASE' and self.drag:
            kind = self.drag[0]
            if kind == "LOOK" and mode == 'PLAN' and not self.moved and node and node.bl_idname == NODE \
                    and tree.plan_image:
                self.set_pin(node, mx, my)
            if kind != "LOOK" or mode == 'PLAN':
                bpy.ops.ed.undo_push(message="Move tour item")
            self.drag = None
            self.area.tag_redraw()
            return {'RUNNING_MODAL'}

        if event.type in {'LEFTMOUSE', 'MOUSEMOVE', 'WHEELUPMOUSE', 'WHEELDOWNMOUSE', 'MIDDLEMOUSE'}:
            return {'RUNNING_MODAL'}
        return {'PASS_THROUGH'}

    def set_pin(self, node, mx, my):
        x0, y0, w, h = plan_rect(self.tree, self.region)
        node.pin = True
        node.pin_x = max(0.0, min(1.0, (mx - x0) / w))
        node.pin_y = max(0.0, min(1.0, 1 - (my - y0) / h))


# ─────────────────────────────────────────────────────────────────────────────
#  Editing operators
# ─────────────────────────────────────────────────────────────────────────────

def active_pano(context):
    s = context.space_data
    tree = s.edit_tree if s and s.type == 'NODE_EDITOR' else None
    n = tree.nodes.active if tree and tree.bl_idname == TREE else None
    return tree, (n if n and n.bl_idname == NODE else None)


class VIZ_OT_tour_import(Operator):
    """Make a Panorama node for every image in a folder (or the selected images)"""
    bl_idname = "viz_tour.import_folder"
    bl_label = "Import Panoramas"
    bl_options = {'REGISTER', 'UNDO'}

    directory: StringProperty(subtype='DIR_PATH')
    files: CollectionProperty(type=bpy.types.OperatorFileListElement)
    filter_image: BoolProperty(default=True, options={'HIDDEN'})
    filter_folder: BoolProperty(default=True, options={'HIDDEN'})

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        space = context.space_data
        tree = space.edit_tree if space.type == 'NODE_EDITOR' else None
        if tree is None or tree.bl_idname != TREE:
            tree = bpy.data.node_groups.new("360 Tour", TREE)
            tree.use_fake_user = tree.kept = True
            if space.type == 'NODE_EDITOR':
                space.node_tree = tree
        names = [f.name for f in self.files if f.name]
        if not names:
            names = sorted(f for f in os.listdir(self.directory)
                           if os.path.splitext(f)[1].lower() in IMAGE_EXT)
        existing = {bpy.path.abspath(n.image.filepath) for n in tour_nodes(tree) if n.image}
        count = len(tour_nodes(tree))
        added = 0
        for name in names:
            path = os.path.join(self.directory, name)
            if not os.path.isfile(path) or path in existing:
                continue
            img = bpy.data.images.load(path, check_existing=True)
            n = tree.nodes.new(NODE)
            n.image = img
            n.title = bpy.path.display_name_from_filepath(path)
            n.location = ((count % 4) * 280, -(count // 4) * 300)
            count += 1
            added += 1
            if img.size[0] and abs(img.size[0] / max(img.size[1], 1) - 2.0) > 0.05:
                self.report({'WARNING'}, "%s is %dx%d, not 2:1 equirectangular" % (name, *img.size))
        self.report({'INFO'}, "Imported %d panoramas" % added)
        return {'FINISHED'}


class VIZ_OT_tour_new(Operator):
    """Make a new, empty 360 tour"""
    bl_idname = "viz_tour.new"
    bl_label = "New Tour"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        tree = bpy.data.node_groups.new("360 Tour", TREE)
        tree.use_fake_user = tree.kept = True
        if context.space_data.type == 'NODE_EDITOR':
            context.space_data.node_tree = tree
        return {'FINISHED'}


class VIZ_OT_tour_set_view(Operator):
    """Use the current 360 view direction"""
    bl_idname = "viz_tour.set_view"
    bl_label = "Set From View"
    bl_options = {'REGISTER', 'UNDO'}
    what: EnumProperty(items=[('START', "Start View", "The view the panorama opens with"),
                              ('NORTH', "Plan North", "This view direction points up on the floor plan")])

    @classmethod
    def poll(cls, context):
        return active_pano(context)[1] is not None

    def execute(self, context):
        tree, node = active_pano(context)
        if self.what == 'START':
            node.start_yaw, node.start_pitch = tree.view_yaw, tree.view_pitch
        else:
            node.north = tree.view_yaw
        _redraw(self, context)
        return {'FINISHED'}


class VIZ_OT_tour_info_add(Operator):
    """Add an info point in the middle of the 360 view (drag it into place)"""
    bl_idname = "viz_tour.info_add"
    bl_label = "Add Info Point"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return active_pano(context)[1] is not None

    def execute(self, context):
        tree, node = active_pano(context)
        inf = node.infos.add()
        inf.title = "Info %d" % len(node.infos)
        if tree.view_mode == 'PANO':
            inf.yaw, inf.pitch = tree.view_yaw, tree.view_pitch
        else:
            inf.yaw, inf.pitch = node.start_yaw, node.start_pitch
        node.info_index = len(node.infos) - 1
        _redraw(self, context)
        return {'FINISHED'}


class VIZ_OT_tour_info_remove(Operator):
    bl_idname = "viz_tour.info_remove"
    bl_label = "Remove Info Point"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        n = active_pano(context)[1]
        return n is not None and 0 <= n.info_index < len(n.infos)

    def execute(self, context):
        node = active_pano(context)[1]
        node.infos.remove(node.info_index)
        node.info_index = max(0, node.info_index - 1)
        _redraw(self, context)
        return {'FINISHED'}


class VIZ_OT_tour_info_select(Operator):
    """Edit this info point (and look at it in the 360 view)"""
    bl_idname = "viz_tour.info_select"
    bl_label = "Select Info Point"
    index: IntProperty()

    def execute(self, context):
        tree, node = active_pano(context)
        if node and 0 <= self.index < len(node.infos):
            node.info_index = self.index
            if tree.view_mode == 'PANO':
                f = node.infos[self.index]
                tree.view_yaw, tree.view_pitch = f.yaw, f.pitch
        _redraw(self, context)
        return {'FINISHED'}


def connect(tree, a, b):
    sync_hotspots(tree)
    tree.links.new(a.outputs[-1], b.inputs[-1])
    sync_hotspots(tree)


_targets = []      # kept: Blender doesn't hold on to the texts of a menu made on the fly


def _target_items(self, context):
    global _targets
    tree, node = active_pano(context)
    if not node:
        return []
    have = {h.target for h in node.hotspots}
    _targets = [(n.uid, n.name_shown(), "") for n in tour_nodes(tree) if n != node and n.uid not in have]
    return _targets


class VIZ_OT_tour_hotspot_add(Operator):
    """Add a hotspot in this panorama to another one (the same as connecting the nodes)"""
    bl_idname = "viz_tour.hotspot_add"
    bl_label = "Add Hotspot"
    bl_options = {'REGISTER', 'UNDO'}
    bl_property = "target"
    target: EnumProperty(name="To", items=_target_items)

    @classmethod
    def poll(cls, context):
        return active_pano(context)[1] is not None

    def invoke(self, context, event):
        context.window_manager.invoke_search_popup(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        tree, node = active_pano(context)
        other = node_by_uid(tree, self.target)
        if other is None:
            return {'CANCELLED'}
        connect(tree, node, other)
        h = next((h for h in node.hotspots if h.target == other.uid), None)
        if h and tree.view_mode == 'PANO':  # put it in the middle of the view, to drag into place
            h.yaw, h.pitch = tree.view_yaw, tree.view_pitch
        _redraw(self, context)
        return {'FINISHED'}


class VIZ_OT_tour_hotspot_remove(Operator):
    """Remove this hotspot (and its connection)"""
    bl_idname = "viz_tour.hotspot_remove"
    bl_label = "Remove Hotspot"
    bl_options = {'REGISTER', 'UNDO'}
    index: IntProperty()

    def execute(self, context):
        tree, node = active_pano(context)
        if not node or not 0 <= self.index < len(node.hotspots):
            return {'CANCELLED'}
        target = node.hotspots[self.index].target
        for l in list(tree.links):
            if l.from_node == node and getattr(l.to_node, "uid", None) == target:
                tree.links.remove(l)
            elif l.to_node == node and getattr(l.from_node, "uid", None) == target:
                l.from_socket.two_way = False  # keep the way there, drop the way back
        sync_hotspots(tree)
        _redraw(self, context)
        return {'FINISHED'}


def open_pano(tree, node, came_from=None):
    """Make a panorama active; in the 360 view, look the way you would arrive."""
    tree.nodes.active = node
    for n in tree.nodes:
        n.select = n == node
    back = next((h for h in node.hotspots if h.target == came_from.uid), None) if came_from else None
    if back:
        tree.view_yaw, tree.view_pitch = back.yaw + math.pi, 0.0
    else:
        tree.view_yaw, tree.view_pitch = node.start_yaw, node.start_pitch


class VIZ_OT_tour_open(Operator):
    """Edit this panorama (stays in the 360 view)"""
    bl_idname = "viz_tour.open"
    bl_label = "Open Panorama"
    uid: StringProperty()
    walk: BoolProperty(description="Arrive as if walking through the hotspot")

    def execute(self, context):
        tree, node = active_pano(context)
        if tree is None:
            return {'CANCELLED'}
        target = node_by_uid(tree, self.uid)
        if target is None:
            return {'CANCELLED'}
        open_pano(tree, target, node if self.walk else None)
        _redraw(self, context)
        return {'FINISHED'}


class VIZ_OT_tour_goto(Operator):
    """Look at this hotspot in the 360 view"""
    bl_idname = "viz_tour.look_at"
    bl_label = "Look At"
    index: IntProperty()

    def execute(self, context):
        tree, node = active_pano(context)
        if node and 0 <= self.index < len(node.hotspots):
            h = node.hotspots[self.index]
            tree.view_yaw, tree.view_pitch = h.yaw, max(-1.2, h.pitch + 0.25)
            if tree.view_mode != 'PANO':
                bpy.ops.viz_tour.view('INVOKE_DEFAULT', mode='PANO')
                tree.view_yaw, tree.view_pitch = h.yaw, max(-1.2, h.pitch + 0.25)
        _redraw(self, context)
        return {'FINISHED'}


# ─────────────────────────────────────────────────────────────────────────────
#  Export and preview
# ─────────────────────────────────────────────────────────────────────────────

def slug(s):
    return re.sub(r"[^A-Za-z0-9_-]+", "-", s).strip("-").lower() or "pano"


def esc(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def color_hex(c):
    return "#%02x%02x%02x" % tuple(max(0, min(255, round(v * 255))) for v in c)


def save_view_jpeg(img, dst, quality):
    """Save an EXR or HDR image as the JPEG it looks like in the scene's view (its view transform, look
    and exposure)."""
    scene = bpy.context.scene
    settings = scene.render.image_settings
    keep = [(name, getattr(settings, name)) for name in
            ("media_type", "file_format", "color_mode", "color_depth", "quality", "color_management")]
    try:
        settings.media_type = 'IMAGE'
        settings.file_format = 'JPEG'
        settings.color_mode = 'RGB'
        settings.quality = quality
        settings.color_management = 'FOLLOW_SCENE'
        img.save_render(dst, scene=scene, quality=quality)
    finally:
        for name, value in keep:
            try:
                setattr(settings, name, value)
            except TypeError:
                pass
    if not os.path.isfile(dst):
        raise RuntimeError("could not write %s" % dst)


def write_jpeg(img_src, dst, max_w, quality, size=None):
    """Save an image file as JPEG, scaled down to max_w (or to `size`). Copies plain JPEGs untouched."""
    src = bpy.path.abspath(img_src.filepath) if img_src.filepath else ""
    w, h = img_src.size
    if size is None and src.lower().endswith((".jpg", ".jpeg")) and (not max_w or w <= max_w) and os.path.isfile(src):
        if not (os.path.isfile(dst) and os.path.samefile(src, dst)):
            shutil.copyfile(src, dst)
        return w, h
    if src and os.path.isfile(src):
        img = bpy.data.images.load(src, check_existing=False)
    else:
        img = img_src.copy()
    try:
        tw, th = size or ((max_w, max_w * h // max(w, 1)) if max_w and w > max_w else (w, h))
        if (tw, th) != tuple(img.size):
            img.scale(tw, th)
        if img.is_float and src.lower().endswith((".exr", ".hdr")):
            save_view_jpeg(img, dst, quality)
        else:
            img.file_format = 'JPEG'      # or it stays what the file was, whatever the name says
            img.save(filepath=dst, quality=quality)
        return tw, th
    finally:
        bpy.data.images.remove(img)


def export_tour(tree, outdir, report, uid=None):
    nodes = [n for n in tour_nodes(tree) if n.image]
    if not nodes:
        report({'ERROR'}, "No panoramas with images")
        return False
    # Exporting empties these folders: never the originals.
    pictures = [n.image for n in nodes] + ([tree.plan_image] if tree.plan_image else [])
    for img in pictures:
        path = bpy.path.abspath(img.filepath) if img.filepath else ""
        if not img.has_data and not img.packed_file and not os.path.isfile(path) or not img.size[0]:
            report({'ERROR'}, "The picture of %s is missing: %s" % (img.name, path))
            return False
        folder = os.path.normcase(os.path.realpath(os.path.dirname(path))) if path else ""
        if folder in {os.path.normcase(os.path.realpath(os.path.join(outdir, sub))) for sub in ("panos", "thumbs")}:
            report({'ERROR'}, "%s is inside the output folder: choose another output folder" % img.name)
            return False
    for sub in ("panos", "thumbs"):
        d = os.path.join(outdir, sub)
        if os.path.isdir(d):
            for f in os.listdir(d):
                if f.lower().endswith(".jpg"):
                    os.remove(os.path.join(d, f))
    for sub in ("", "panos", "thumbs"):
        os.makedirs(os.path.join(outdir, sub), exist_ok=True)
    open(os.path.join(outdir, ".nojekyll"), "w").close()
    ids, seen = {}, set()
    for n in nodes:
        base = nid = slug(n.name_shown())
        k = 2
        while nid in seen:
            nid, k = "%s-%d" % (base, k), k + 1
        seen.add(nid)
        ids[n.uid] = nid
    max_w = int(tree.max_width)
    accent = color_hex(tree.accent)

    plan = None
    if tree.plan_image:
        pw, ph = write_jpeg(tree.plan_image, os.path.join(outdir, "floorplan.jpg"), 4096, 90)
        plan = {"imageUrl": "floorplan.jpg", "size": {"width": pw, "height": ph}}

    start = tree.nodes.active if tree.nodes.active in nodes else nodes[0]
    out_nodes = []
    for n in [start] + [x for x in nodes if x != start]:
        nid = ids[n.uid]
        write_jpeg(n.image, os.path.join(outdir, "panos", nid + ".jpg"), max_w, tree.quality)
        write_jpeg(n.image, os.path.join(outdir, "thumbs", nid + ".jpg"), 0, 82, size=(512, 256))
        r5 = lambda v: round(v, 5)
        markers = [{"id": "info-%d" % k, "html": '<div class="tm-info">i</div>', "anchor": "center center",
                    "position": {"yaw": r5(f.yaw), "pitch": r5(f.pitch)}, "tooltip": esc(f.title),
                    "content": "<h2>%s</h2>%s" % (esc(f.title), f.text), "data": {"kind": "info"}}
                   for k, f in enumerate(n.infos)]
        node = {"id": nid, "panorama": "panos/%s.jpg" % nid, "thumbnail": "thumbs/%s.jpg" % nid,
                "name": n.name_shown(), "caption": n.caption or n.name_shown(),
                "description": n.description or None,
                "links": [{"nodeId": ids[h.target], "position": {"yaw": r5(h.yaw), "pitch": r5(h.pitch)}}
                          for h in n.hotspots if h.target in ids],
                "markers": markers,
                "data": {"startYaw": r5(n.start_yaw), "startPitch": r5(n.start_pitch), "north": r5(n.north)}}
        if plan:
            node["map"] = ({"x": round(n.pin_x * plan["size"]["width"], 1),
                            "y": round(n.pin_y * plan["size"]["height"], 1),
                            "color": accent, "tooltip": esc(n.name_shown())} if n.pin else False)
        out_nodes.append(node)

    tour = {"title": tree.title, "style": tree.style.lower(), "accent": accent, "autorotate": tree.autorotate, "vr": tree.vr,
            "logo": None, "nodes": out_nodes, "map": plan}
    if uid:
        tour["uid"] = uid
    logo = bpy.path.abspath(tree.logo) if tree.logo else ""
    if logo and os.path.isfile(logo):
        name = "logo" + os.path.splitext(logo)[1].lower()
        dst = os.path.join(outdir, name)
        if not (os.path.isfile(dst) and os.path.samefile(logo, dst)):
            shutil.copyfile(logo, dst)
        tour["logo"] = name
    with open(os.path.join(outdir, "tour.json"), "w", encoding="utf-8") as f:
        json.dump(tour, f, indent=1)
    with open(VIEWER_FILE, encoding="utf-8") as f:
        html = f.read()
    html = (html.replace("__TITLE__", esc(tree.title)).replace("__ACCENT__", accent)
            .replace("__PSV__", PSV).replace("__THREE__", THREE)
            .replace("__OGIMAGE__", out_nodes[0]["thumbnail"]))
    with open(os.path.join(outdir, "index.html"), "w", encoding="utf-8") as f:
        f.write(html)
    with open(os.path.join(outdir, "README.txt"), "w", encoding="utf-8") as f:
        f.write("Static virtual tour. Upload this whole folder to any web host.\n"
                "It must be served over http(s): opening index.html from disk will not load the panoramas.\n\n"
                "Link to one view:  index.html?node=<node id>\n"
                "Embed:  <iframe src=\"https://YOUR-HOST/tour/index.html\" width=\"100%\" height=\"600\" "
                "allow=\"fullscreen; gyroscope; accelerometer\" allowfullscreen></iframe>\n")
    report({'INFO'}, "Tour exported: %d panoramas -> %s" % (len(out_nodes), outdir))
    return True


class VIZ_OT_tour_export(Operator):
    """Write the tour as a static website to the output folder"""
    bl_idname = "viz_tour.export"
    bl_label = "Export Tour"

    @classmethod
    def poll(cls, context):
        return active_pano(context)[0] is not None

    def execute(self, context):
        tree = active_pano(context)[0]
        outdir = bpy.path.abspath(tree.output_dir)
        if not outdir or (tree.output_dir.startswith("//") and not bpy.data.filepath):
            self.report({'ERROR'}, "Choose an output folder (or save the file first for a relative one)")
            return {'CANCELLED'}
        return {'FINISHED'} if export_tour(tree, outdir, self.report) else {'CANCELLED'}


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()


_server = {"httpd": None, "dir": None}


def stop_server():
    if _server["httpd"]:
        _server["httpd"].shutdown()
        _server["httpd"].server_close()
        _server.update(httpd=None, dir=None)


def serve(outdir, port):
    if _server["dir"] != outdir:
        stop_server()
    if not _server["httpd"]:
        socketserver.TCPServer.allow_reuse_address = True
        httpd = socketserver.ThreadingTCPServer(("127.0.0.1", port), functools.partial(_QuietHandler, directory=outdir))
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        _server.update(httpd=httpd, dir=outdir)


REPO_NAME = "tours"


def pages_url(repo_url):
    """https://github.com/owner/repo(.git) or git@github.com:owner/repo.git -> https://owner.github.io/repo/"""
    m = re.match(r"(?:https://github\.com/|git@github\.com:)([^/]+)/([^/]+?)(?:\.git)?/?$", repo_url.strip())
    return "https://%s.github.io/%s/" % (m.group(1).lower(), m.group(2)) if m else ""


def git(root, *args, check=True):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    r = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, env=env,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if check and r.returncode:
        out = (r.stderr or r.stdout).strip()
        raise RuntimeError(out.splitlines()[-1] if out else "git %s failed" % args[0])
    return r


def sync_repo(root, repo_url, branch="main"):
    """Make `root` an exact copy of the repository (it is only a local mirror of what is online)."""
    os.makedirs(root, exist_ok=True)
    if not os.path.isdir(os.path.join(root, ".git")):
        git(root, "init", "-q", "-b", branch)
    if "origin" in git(root, "remote", check=False).stdout.split():
        git(root, "remote", "set-url", "origin", repo_url)
    else:
        git(root, "remote", "add", "origin", repo_url)
    if git(root, "fetch", "-q", "origin", branch, check=False).returncode == 0:
        git(root, "checkout", "-q", "-B", branch, "origin/" + branch)
        git(root, "reset", "-q", "--hard", "origin/" + branch)
        git(root, "clean", "-q", "-f", "-d")
        return True
    return False


INDEX_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>__SITE__</title>
<style>
body{margin:0;font:16px/1.4 system-ui,sans-serif;background:#111;color:#eee}
h1{font-weight:500;margin:32px 24px 8px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:20px;padding:24px}
.card{background:#1c1c1c;border-radius:10px;overflow:hidden}
.card:hover{outline:2px solid #3a8dff}
.card a{color:inherit;text-decoration:none;display:block}
img{width:100%;aspect-ratio:2/1;object-fit:cover;display:block;background:#222}
.row{display:flex;align-items:center;gap:8px;padding:10px 10px 10px 14px}
.row a{flex:1}
button{font:inherit;font-size:13px;color:#ddd;background:#2a2a2a;border:0;border-radius:6px;padding:6px 10px;cursor:pointer}
button:hover{background:#3a8dff;color:#fff}
dialog{background:#1c1c1c;color:#eee;border:0;border-radius:10px;width:min(560px,90vw);padding:20px}
dialog::backdrop{background:#000a}
textarea{width:100%;box-sizing:border-box;height:110px;background:#111;color:#ddd;border:1px solid #333;border-radius:6px;font:13px monospace;padding:8px}
.toast{position:fixed;left:50%;bottom:24px;transform:translateX(-50%);background:#3a8dff;color:#fff;padding:8px 16px;border-radius:6px;opacity:0;transition:opacity .2s}
.toast.on{opacity:1}
</style></head><body><h1>__SITE__</h1><div class="grid">
__CARDS__
</div>
<dialog id="dlg"><h3 style="margin-top:0">Embed this tour</h3>
<p style="color:#aaa;font-size:14px">Paste this code into a web page (website builders call it an HTML or embed block).</p>
<textarea id="code" readonly></textarea>
<p style="text-align:right;margin-bottom:0"><button id="close">Close</button> <button id="copy">Copy code</button></p></dialog>
<div class="toast" id="toast"></div>
<script>
const toast = t => { const e = document.getElementById('toast'); e.textContent = t; e.classList.add('on'); setTimeout(() => e.classList.remove('on'), 1600); };
const copy = async t => { try { await navigator.clipboard.writeText(t); } catch (e) { const a = document.createElement('textarea'); a.value = t; document.body.append(a); a.select(); document.execCommand('copy'); a.remove(); } };
const full = u => new URL(u, location.href).href;
document.querySelectorAll('.share').forEach(b => b.onclick = async () => {
  const url = full(b.dataset.u);
  if (navigator.share && matchMedia('(pointer:coarse)').matches) { try { await navigator.share({ title: b.dataset.t, url }); return; } catch (e) {} }
  await copy(url); toast('Link copied');
});
const dlg = document.getElementById('dlg'), code = document.getElementById('code');
document.querySelectorAll('.embed').forEach(b => b.onclick = () => {
  code.value = '<iframe src="' + full(b.dataset.u) + '" width="100%" height="600" style="border:0" allow="fullscreen; gyroscope; accelerometer; xr-spatial-tracking" allowfullscreen></iframe>';
  dlg.showModal(); code.select();
});
document.getElementById('copy').onclick = async () => { await copy(code.value); dlg.close(); toast('Embed code copied'); };
document.getElementById('close').onclick = () => dlg.close();
</script></body></html>
"""


def embed_code(url):
    return ('<iframe src="%s" width="100%%" height="600" style="border:0" '
            'allow="fullscreen; gyroscope; accelerometer; xr-spatial-tracking" allowfullscreen></iframe>' % url)


def site_title(repo_name):
    return "Virtual Tours" if repo_name == REPO_NAME else repo_name.replace("-", " ").replace("_", " ").title()


def write_index(root, title="Virtual Tours"):
    """Home page of the repository: a card per tour folder."""
    cards = []
    for d in sorted(os.listdir(root)):
        tj = os.path.join(root, d, "tour.json")
        if d.startswith(".") or not os.path.isfile(tj):
            continue
        with open(tj, encoding="utf-8") as f:
            t = json.load(f)
        thumb = t["nodes"][0]["thumbnail"] if t.get("nodes") else ""
        name = esc(t.get("title") or d)
        cards.append('<div class="card"><a href="%s/"><img src="%s/%s" alt="" loading="lazy"></a>'
                     '<div class="row"><a href="%s/">%s</a>'
                     '<button class="share" data-u="%s/" data-t="%s">Share</button>'
                     '<button class="embed" data-u="%s/">Embed</button></div></div>'
                     % (d, d, thumb, d, name, d, name, d))
    with open(os.path.join(root, "index.html"), "w", encoding="utf-8") as f:
        f.write(INDEX_HTML.replace("__CARDS__", "\n".join(cards)).replace("__SITE__", esc(title)))
    open(os.path.join(root, ".nojekyll"), "w").close()


def commit_push(root, message, branch="main"):
    git(root, "add", "-A")
    if not git(root, "diff", "--cached", "--quiet", check=False).returncode:
        return False
    ident = []
    if not git(root, "config", "user.email", check=False).stdout.strip():
        ident = ["-c", "user.name=Tour", "-c", "user.email=tour@localhost"]
    git(root, *ident, "commit", "-q", "-m", message)
    git(root, "push", "-q", "-u", "origin", "HEAD:" + branch)
    return True


class TourClash(RuntimeError):
    pass


def publish(root, repo_url, staging, name, tour_uid, message, remove=False, title="Virtual Tours",
            branch="main", subdir="", own_site=True, replace=False):
    """Put one tour into its folder of the tours repository (or take it out) and push.
    own_site: the repository is a tours site (gets the home page); otherwise only the tour folder changes."""
    sync_repo(root, repo_url, branch)
    site_root = os.path.join(root, subdir) if subdir else root
    os.makedirs(site_root, exist_ok=True)
    dst = os.path.join(site_root, name)
    tj = os.path.join(dst, "tour.json")
    if os.path.isfile(tj):
        with open(tj, encoding="utf-8") as f:
            other = json.load(f).get("uid")
        if other and other != tour_uid and not replace:
            raise TourClash("A tour called '%s' is already online. If it is this tour (published before "
                            "from another file or before saving), press Replace Online Tour. Otherwise "
                            "choose another Web Name (Tour Settings)" % name)
    elif os.path.isdir(dst) and os.listdir(dst):
        raise RuntimeError("The website has a folder called '%s' that is not a tour. Choose another Web Name "
                           "(Tour Settings)" % name)
    if os.path.isdir(dst):
        shutil.rmtree(dst)
    if not remove:
        shutil.copytree(staging, dst)
    if own_site:  # someone else's site: only the tour folder changes
        write_index(site_root, title)
    if not commit_push(root, message, branch):
        return "Online and up to date"
    return "Removed from the web" if remove else "Published"


def github_token(quiet=False):
    """The GitHub sign-in git keeps (its credential helper asks you to sign in the first time)."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    if quiet:
        env["GCM_INTERACTIVE"] = "never"
    r = subprocess.run(["git", "credential", "fill"], input="protocol=https\nhost=github.com\n\n",
                       capture_output=True, text=True, env=env, timeout=600,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    fields = dict(l.split("=", 1) for l in r.stdout.splitlines() if "=" in l)
    if r.returncode or not fields.get("password"):
        raise RuntimeError("GitHub sign-in was cancelled")
    return fields["password"], r.stdout


def github_api(token, method, path, body=None):
    import urllib.request
    import urllib.error
    req = urllib.request.Request("https://api.github.com" + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": "Bearer " + token, "User-Agent": "tour-editor",
                                          "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            data = r.read()
            return r.status, json.loads(data) if data else {}
    except urllib.error.HTTPError as ex:
        data = ex.read()
        try:
            return ex.code, json.loads(data)
        except ValueError:
            return ex.code, {}


_account = {"login": "", "orgs": [], "repos": [], "checking": False, "error": "", "checked": False}


def check_account_quietly():
    """Once per session: show who is signed in, without asking anyone to sign in."""
    if _account["checked"] or _account["checking"] or not shutil.which("git"):
        return
    _account.update(checked=True, checking=True)

    def work():
        try:
            github_signin(quiet=True)
        except Exception:
            pass
        _account["checking"] = False

    def poll():
        _redraw(None, bpy.context)
        return 0.5 if _account["checking"] else None

    threading.Thread(target=work, daemon=True).start()
    bpy.app.timers.register(poll, first_interval=0.5)


def account_names():
    names = [n for n in [_account["login"]] + _account["orgs"] if n]
    for owner, name, tour in _account["repos"]:  # also accounts that invited you to a repository
        if owner not in names:
            names.append(owner)
    return names


def site_names(tree, text):
    """Site suggestions for the chosen account: tour sites first, then its other repositories."""
    owner = (tree.site_owner.strip() or _account["login"]).lower()
    repos = [(n, t) for o, n, t in _account["repos"] if o.lower() == owner and text.lower() in n.lower()]
    repos.sort(key=lambda r: (not r[1], r[0].lower()))
    return [(n, "Tour site" if t else "Other repository (tick Use Existing Repository)") for n, t in repos]


def github_signin(quiet=False):
    token, cred = github_token(quiet)
    code, me = github_api(token, "GET", "/user")
    if code != 200:
        raise RuntimeError("GitHub sign-in did not work (%s)" % me.get("message", code))
    code, orgs = github_api(token, "GET", "/user/orgs")
    repos = []
    for page in range(1, 6):
        code_r, items = github_api(token, "GET", "/user/repos?per_page=100&page=%d"
                                   "&affiliation=owner,collaborator,organization_member" % page)
        if code_r != 200 or not items:
            break
        for r in items:
            owner = r["owner"]["login"]
            tour = (r.get("homepage") or "").rstrip("/") == site_home(owner, r["name"]).rstrip("/")
            repos.append((owner, r["name"], tour))
        if len(items) < 100:
            break
    _account.update(login=me["login"], orgs=[o["login"] for o in orgs] if code == 200 else [],
                    repos=repos, error="")
    subprocess.run(["git", "credential", "approve"], input=cred, text=True, capture_output=True,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))  # keep a new sign-in
    return token, me["login"]


def site_home(owner, repo_name):
    if repo_name.lower() == "%s.github.io" % owner.lower():
        return "https://%s.github.io/" % owner.lower()
    return "https://%s.github.io/%s/" % (owner.lower(), repo_name)


def github_repo(status, repo_name=REPO_NAME, owner="", use_existing=False):
    """Sign in; find or make the client's tours repository (public: free web hosting needs it)."""
    status("Signing in to GitHub...")
    token, login = github_signin()
    owner = owner or login
    home = site_home(owner, repo_name)
    info = {"token": token, "owner": owner, "repo": repo_name, "home": home, "branch": "main",
            "subdir": "", "own_site": True}
    code, repo = github_api(token, "GET", "/repos/%s/%s" % (owner, repo_name))
    if code == 404:
        status("Making the client site...")
        path = "/user/repos" if owner.lower() == login.lower() else "/orgs/%s/repos" % owner
        code, repo = github_api(token, "POST", path, {
            "name": repo_name, "description": site_title(repo_name), "homepage": home, "private": False,
            "has_issues": False, "has_wiki": False, "has_projects": False})
        if code not in (200, 201):
            raise RuntimeError("Could not make %s/%s (%s)" % (owner, repo_name, repo.get("message", code)))
        _account["repos"].append((owner, repo_name, True))
    elif code != 200:
        raise RuntimeError("Could not open %s/%s (%s)" % (owner, repo_name, repo.get("message", code)))
    elif (repo.get("homepage") or "").rstrip("/") != home.rstrip("/"):
        if not use_existing:
            raise RuntimeError("%s/%s already exists and wasn't made here: tick Use Existing Repository "
                               "(Tour Settings) to add the tour to it" % (owner, repo_name))
        info.update(own_site=False, branch=repo.get("default_branch") or "main")
        code, pages = github_api(token, "GET", "/repos/%s/%s/pages" % (owner, repo_name))
        if code == 200 and pages.get("source"):
            info.update(branch=pages["source"].get("branch") or info["branch"],
                        subdir=(pages["source"].get("path") or "/").strip("/"),
                        home=pages.get("html_url") or home)
    if not repo.get("permissions", {}).get("push", True):
        raise RuntimeError("Your account can't write to %s/%s" % (owner, repo_name))
    info["clone_url"] = repo["clone_url"]
    return info


def github_pages_on(info):
    token, owner, name = info["token"], info["owner"], info["repo"]
    code, pages = github_api(token, "GET", "/repos/%s/%s/pages" % (owner, name))
    if code == 404:
        code, pages = github_api(token, "POST", "/repos/%s/%s/pages" % (owner, name),
                                 {"source": {"branch": info["branch"], "path": "/" + info["subdir"]}})
        if code not in (200, 201, 409):
            raise RuntimeError("Uploaded, but could not turn on the website (%s)" % pages.get("message", code))
        return True
    return False


def online_name(tree):
    return slug(tree.online_name or tree.title or tree.name)


_busy = set()


def show_error(title, text, replace_tree=""):
    import textwrap

    def draw(menu, context):
        for line in textwrap.wrap(text, 70):
            menu.layout.label(text=line)
        if replace_tree:
            menu.layout.separator()
            op = menu.layout.operator("viz_tour.publish", text="Replace Online Tour", icon='FILE_REFRESH')
            op.replace, op.tree_name = True, replace_tree
    try:
        bpy.context.window_manager.popup_menu(draw, title=title, icon='ERROR')
    except Exception:
        print(title + ": " + text)


def ensure_tour_uid(tree):
    """Give the tour the id its online copy is known by. True when it got a new one: a duplicated tour
    keeps the id of the original, and must not overwrite that one online."""
    shared = tree.tour_uid and any(t != tree and t.bl_idname == TREE and t.tour_uid == tree.tour_uid
                                   for t in bpy.data.node_groups)
    new_uid = not tree.tour_uid or (shared and tree.tour_uid_name != tree.name)
    if new_uid:
        tree.tour_uid = uuid.uuid4().hex
    tree.tour_uid_name = tree.name
    return new_uid


def run_publish(tree, remove, replace=False):
    """Upload (or remove) this tour in a background thread; the sidebar shows progress."""
    new_uid = ensure_tour_uid(tree)
    name = online_name(tree)
    base = bpy.utils.user_resource('DATAFILES', path="tours", create=True)
    staging = os.path.join(base, "staging", name)
    if not remove:
        if os.path.isdir(staging):
            shutil.rmtree(staging)
        if not export_tour(tree, staging, lambda t, m: None, uid=tree.tour_uid):
            return False
    own = tree.repo_url.strip()
    site = re.sub(r"[^A-Za-z0-9._-]+", "-", tree.site_name.strip()).strip("-") or REPO_NAME
    owner, use_existing = tree.site_owner.strip(), tree.use_existing
    root = os.path.join(base, "repo-" + (slug(own) if own else "github-" + slug(owner or "me") + "-" + slug(site)))
    tree.publish_status = "Starting..."
    _busy.add(tree.name)
    tree_name, uid = tree.name, tree.tour_uid
    msg = ("Remove tour: %s" if remove else "Update tour: %s") % name
    state = {"status": "Starting...", "url": "", "home": "", "done": False}

    def status(text):
        state["status"] = text

    def work():
        try:
            if own:
                info = {"clone_url": own, "home": pages_url(own), "branch": "main", "subdir": "", "own_site": True}
            else:
                info = github_repo(status, site, owner, use_existing)
            home = info["home"]
            status("Removing..." if remove else "Uploading...")
            result = publish(root, info["clone_url"], staging, name, uid, msg, remove, site_title(site),
                             info["branch"], info["subdir"], info["own_site"], replace)
            if not own and not remove and github_pages_on(info):
                result = "Published. The first time takes a minute or two to appear"
            elif result == "Published":
                result += ". Updates appear in about a minute"
            if new_uid and not remove:
                result += ". Save the .blend file so later changes update this same tour"
            state["url"] = "" if remove or not home else home + name + "/"
            state["home"] = (home or "") if info["own_site"] else ""
            state["status"] = result
        except TourClash as ex:
            state["status"] = "Failed: %s" % ex
            state["clash"] = True
        except Exception as ex:
            state["status"] = "Failed: %s" % ex
        state["done"] = True

    def poll():
        t = bpy.data.node_groups.get(tree_name)
        if t:
            t.publish_status = state["status"]
            if state["done"]:
                t.publish_url = state["url"]
                if state["home"]:
                    t.publish_home = state["home"]
        _redraw(None, bpy.context)
        if state["done"]:
            _busy.discard(tree_name)
            if t:
                t.publish_clash = bool(state.get("clash"))
            if state["status"].startswith("Failed"):
                show_error("Publish failed", state["status"][8:], tree_name if state.get("clash") else "")
            return None
        return 0.5

    threading.Thread(target=work, daemon=True).start()
    bpy.app.timers.register(poll, first_interval=0.5)
    return True


class VIZ_OT_tour_publish(Operator):
    """Upload the tour to your tours website (GitHub: one repository for all your tours, a folder each)"""
    bl_idname = "viz_tour.publish"
    bl_label = "Publish Online"
    remove: BoolProperty(options={'SKIP_SAVE'})
    replace: BoolProperty(options={'SKIP_SAVE'})
    tree_name: StringProperty(options={'SKIP_SAVE', 'HIDDEN'})

    def tree(self, context):
        t = bpy.data.node_groups.get(self.tree_name) if self.tree_name else active_pano(context)[0]
        return t if t is not None and t.bl_idname == TREE else None

    @classmethod
    def poll(cls, context):
        tree = active_pano(context)[0]
        return tree is None or tree.name not in _busy

    @classmethod
    def description(cls, context, props):
        if props.replace:
            return "Overwrite the tour online with the same name with this one"
        return "Take this tour off the web (other tours stay)" if props.remove else cls.__doc__

    def invoke(self, context, event):
        tree = self.tree(context)
        if tree is None or tree.name in _busy:
            return {'CANCELLED'}
        if self.remove:
            return context.window_manager.invoke_confirm(
                self, event, title="Remove '%s' from the web?" % online_name(tree), confirm_text="Remove")
        if self.replace:
            return context.window_manager.invoke_confirm(
                self, event, title="Replace the online tour '%s' with this one?" % online_name(tree),
                confirm_text="Replace")
        return self.execute(context)

    def execute(self, context):
        if not shutil.which("git"):
            self.report({'ERROR'}, "Publishing needs Git: install it from git-scm.com, then try again")
            return {'CANCELLED'}
        tree = self.tree(context)
        if tree is None or tree.name in _busy:
            return {'CANCELLED'}
        if not run_publish(tree, self.remove, self.replace):
            self.report({'ERROR'}, "No panoramas with images")
            return {'CANCELLED'}
        return {'FINISHED'}


class VIZ_OT_tour_account(Operator):
    """Sign in to GitHub, or switch to another GitHub account"""
    bl_idname = "viz_tour.account"
    bl_label = "GitHub Account"
    switch: BoolProperty(options={'SKIP_SAVE'})

    @classmethod
    def description(cls, context, props):
        return ("Sign out of %s and sign in with another GitHub account" % _account["login"]) if props.switch \
            else "Sign in to GitHub (a free account) to publish tours"

    @classmethod
    def poll(cls, context):
        return not _account["checking"]

    def invoke(self, context, event):
        if self.switch:
            return context.window_manager.invoke_confirm(
                self, event, title="Sign out of %s?" % _account["login"], confirm_text="Switch Account")
        return self.execute(context)

    def execute(self, context):
        if not shutil.which("git"):
            self.report({'ERROR'}, "Publishing needs Git: install it from git-scm.com, then try again")
            return {'CANCELLED'}
        switch = self.switch
        _account.update(checking=True, error="")

        def work():
            try:
                if switch:  # forget the stored GitHub sign-in; the next one asks again
                    subprocess.run(["git", "credential", "reject"], input="protocol=https\nhost=github.com\n\n",
                                   text=True, capture_output=True,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    _account.update(login="", orgs=[], repos=[])
                github_signin()
            except Exception as ex:
                _account["error"] = str(ex)
            _account["checking"] = False

        def poll():
            _redraw(None, bpy.context)
            return 0.5 if _account["checking"] else None

        threading.Thread(target=work, daemon=True).start()
        bpy.app.timers.register(poll, first_interval=0.5)
        return {'FINISHED'}


class VIZ_OT_tour_copy(Operator):
    """Copy to the clipboard, to paste in an email, a chat or a web page"""
    bl_idname = "viz_tour.copy"
    bl_label = "Copy"
    url: StringProperty()
    embed: BoolProperty()

    @classmethod
    def description(cls, context, props):
        return ("Copy the code to put this tour in a web page (website builders call it an HTML or embed block)"
                if props.embed else "Copy the tour's link, to send to a client")

    def execute(self, context):
        context.window_manager.clipboard = embed_code(self.url) if self.embed else self.url
        self.report({'INFO'}, "Embed code copied" if self.embed else "Link copied")
        return {'FINISHED'}


class VIZ_OT_tour_open_url(Operator):
    """Open the published tour (GitHub Pages can take a minute to update)"""
    bl_idname = "viz_tour.open_url"
    bl_label = "Open Published Tour"
    url: StringProperty()

    def execute(self, context):
        webbrowser.open(self.url)
        return {'FINISHED'}


class VIZ_OT_tour_preview(Operator):
    """Export the tour to a temporary folder and open it in the web browser"""
    bl_idname = "viz_tour.preview"
    bl_label = "Preview in Browser"

    @classmethod
    def poll(cls, context):
        return active_pano(context)[0] is not None

    def execute(self, context):
        tree = active_pano(context)[0]
        outdir = os.path.join(bpy.app.tempdir or os.environ.get("TEMP", "."), "viz_tour_preview")
        if not export_tour(tree, outdir, self.report):
            return {'CANCELLED'}
        try:
            serve(outdir, tree.port)
        except OSError as ex:
            self.report({'ERROR'}, "Port %d is busy (%s): choose another Preview Port" % (tree.port, ex))
            return {'CANCELLED'}
        webbrowser.open("http://127.0.0.1:%d/index.html" % tree.port)
        return {'FINISHED'}


# ─────────────────────────────────────────────────────────────────────────────
#  UI
# ─────────────────────────────────────────────────────────────────────────────

class _TourPanel:
    bl_space_type = 'NODE_EDITOR'
    bl_region_type = 'UI'
    bl_category = "Tour"

    @classmethod
    def poll(cls, context):
        return context.space_data.tree_type == TREE


def draw_mode_buttons(layout, tree):
    row = layout.row(align=True)
    for mode, text, icon in (('NODES', "Nodes", 'NODETREE'), ('PANO', "360 View", 'WORLD'),
                             ('PLAN', "Floor Plan", 'MESH_GRID')):
        row.operator("viz_tour.view", text=text, icon=icon, depress=tree.view_mode == mode).mode = mode


def draw_wrapped(layout, text, context, icon='NONE'):
    import textwrap
    chars = max(20, int(context.region.width / (7 * context.preferences.system.ui_scale)) - 6)
    col = layout.column(align=True)
    for i, line in enumerate(textwrap.wrap(text, chars) or [""]):
        col.label(text=line, icon=icon if i == 0 else 'BLANK1')


class VIZ_PT_tour(_TourPanel, Panel):
    bl_label = "360 Tour"

    def draw(self, context):
        layout = self.layout
        tree = context.space_data.edit_tree
        if tree is None or tree.bl_idname != TREE:
            layout.operator("viz_tour.new", icon='ADD')
            layout.operator("viz_tour.import_folder", icon='FILE_FOLDER')
            return
        draw_mode_buttons(layout, tree)
        layout.operator("viz_tour.import_folder", icon='FILE_FOLDER')
        layout.separator()
        col = layout.column(align=True)
        col.scale_y = 1.3
        col.operator("viz_tour.preview", icon='WORLD')
        row = layout.row(align=True)
        row.prop(tree, "output_dir", text="")
        row.operator("viz_tour.export", text="Export", icon='EXPORT')
        box = layout.box()
        if tree.repo_url.strip():
            box.label(text="Own repository (Tour Settings)", icon='URL')
        else:
            if not _account["checked"]:
                bpy.app.timers.register(lambda: check_account_quietly(), first_interval=0.0)
            row = box.row(align=True)
            if _account["checking"]:
                row.label(text="Signing in...", icon='SORTTIME')
            elif _account["login"]:
                row.label(text=_account["login"], icon='USER')
                row.operator("viz_tour.account", text="Switch", icon='FILE_REFRESH').switch = True
            else:
                row.operator("viz_tour.account", text="Sign in to GitHub", icon='USER')
            if _account["error"]:
                draw_wrapped(box, _account["error"], context, 'ERROR')
            col = box.column(align=True)
            col.prop(tree, "site_owner", text="Account", placeholder=_account["login"] or "Your account")
            col.prop(tree, "site_name", text="Site", placeholder="tours")
        col = box.column()
        col.scale_y = 1.3
        col.operator("viz_tour.publish", text="Publish Online", icon='URL')
        if tree.publish_status:
            draw_wrapped(box, tree.publish_status, context,
                         'ERROR' if tree.publish_status.startswith("Failed") else 'INFO')
            if tree.publish_clash and tree.name not in _busy:
                box.operator("viz_tour.publish", text="Replace Online Tour", icon='FILE_REFRESH').replace = True
        if tree.publish_url and tree.name not in _busy:
            row = box.row(align=True)
            row.operator("viz_tour.open_url", text=tree.publish_url, icon='WORLD').url = tree.publish_url
            row.operator("viz_tour.publish", text="", icon='TRASH').remove = True
            row = box.row(align=True)
            row.operator("viz_tour.copy", text="Copy Link", icon='COPYDOWN').url = tree.publish_url
            op = row.operator("viz_tour.copy", text="Copy Embed Code", icon='FILE_SCRIPT')
            op.url, op.embed = tree.publish_url, True
        if tree.publish_home and tree.name not in _busy:
            box.operator("viz_tour.open_url", text="Client Home Page", icon='HOME').url = tree.publish_home


class VIZ_PT_tour_list(_TourPanel, Panel):
    bl_label = "Panoramas"

    def draw(self, context):
        tree = context.space_data.edit_tree
        if tree is None or tree.bl_idname != TREE:
            return
        col = self.layout.column(align=True)
        active = tree.nodes.active
        for n in sorted(tour_nodes(tree), key=lambda n: n.name_shown().lower()):
            col.operator("viz_tour.open", text=n.name_shown(), icon='IMAGE_DATA' if n.image else 'ERROR',
                         depress=n == active).uid = n.uid


class VIZ_PT_tour_pano(_TourPanel, Panel):
    bl_label = "Panorama"

    def draw(self, context):
        layout = self.layout
        tree, node = active_pano(context)
        if node is None:
            layout.label(text="Select a panorama node")
            return
        layout.template_ID(node, "image", open="image.open")
        layout.prop(node, "title")
        layout.prop(node, "caption")
        layout.prop(node, "description")
        row = layout.row(align=True)
        row.operator("viz_tour.set_view", text="Set Start View", icon='HIDE_OFF').what = 'START'
        row.operator("viz_tour.set_view", text="Set Plan North", icon='ORIENTATION_GIMBAL').what = 'NORTH'

        box = layout.box()
        row = box.row()
        row.label(text="Hotspots", icon='LINKED')
        row.operator("viz_tour.hotspot_add", text="", icon='ADD')
        for i, h in enumerate(node.hotspots):
            t = node_by_uid(tree, h.target)
            row = box.row(align=True)
            row.label(text=t.name_shown() if t else "?")
            row.operator("viz_tour.look_at", text="", icon='HIDE_OFF').index = i
            if t:
                op = row.operator("viz_tour.open", text="", icon='FORWARD')
                op.uid, op.walk = t.uid, True
            row.operator("viz_tour.hotspot_remove", text="", icon='X').index = i

        box = layout.box()
        row = box.row()
        row.label(text="Info Points", icon='INFO')
        row.operator("viz_tour.info_add", text="", icon='ADD')
        row.operator("viz_tour.info_remove", text="", icon='REMOVE')
        for i, f in enumerate(node.infos):
            box.operator("viz_tour.info_select", text=f.title, depress=i == node.info_index).index = i
        if 0 <= node.info_index < len(node.infos):
            f = node.infos[node.info_index]
            col = box.column(align=True)
            col.prop(f, "title")
            col.prop(f, "text")


class VIZ_PT_tour_settings(_TourPanel, Panel):
    bl_label = "Tour Settings"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        tree = context.space_data.edit_tree
        if tree is None or tree.bl_idname != TREE:
            return
        layout.prop(tree, "title")
        layout.prop(tree, "style", expand=True)
        layout.template_ID(tree, "plan_image", open="image.open", text="Plan")
        layout.prop(tree, "accent")
        layout.prop(tree, "logo")
        layout.prop(tree, "autorotate")
        layout.prop(tree, "vr")
        layout.prop(tree, "max_width")
        layout.prop(tree, "quality")
        layout.prop(tree, "port")
        layout.prop(tree, "online_name", placeholder=online_name(tree))
        layout.prop(tree, "use_existing")
        layout.prop(tree, "repo_url", placeholder="Optional, any git host")
        layout.label(text="The active node is the start panorama", icon='INFO')


def header_draw(self, context):
    s = context.space_data
    if s.tree_type != TREE or not s.edit_tree:
        return
    self.layout.separator()
    draw_mode_buttons(self.layout, s.edit_tree)
    self.layout.operator("viz_tour.preview", text="Preview", icon='WORLD')


class VizTourCategory(NodeCategory):
    @classmethod
    def poll(cls, context):
        return context.space_data.tree_type == TREE


node_categories = [VizTourCategory("VIZ_TOUR_NODES", "Tour", items=[NodeItem(NODE)])]

classes = (
    VizTourHotspot,
    VizTourInfo,
    VizTourLinkSocket,
    VizTourPanoramaNode,
    VizTourTree,
    VIZ_OT_tour_view,
    VIZ_OT_tour_import,
    VIZ_OT_tour_new,
    VIZ_OT_tour_set_view,
    VIZ_OT_tour_info_add,
    VIZ_OT_tour_info_remove,
    VIZ_OT_tour_info_select,
    VIZ_OT_tour_goto,
    VIZ_OT_tour_open,
    VIZ_OT_tour_hotspot_add,
    VIZ_OT_tour_hotspot_remove,
    VIZ_OT_tour_export,
    VIZ_OT_tour_preview,
    VIZ_OT_tour_publish,
    VIZ_OT_tour_open_url,
    VIZ_OT_tour_copy,
    VIZ_OT_tour_account,
    VIZ_PT_tour,
    VIZ_PT_tour_list,
    VIZ_PT_tour_pano,
    VIZ_PT_tour_settings,
)

_handle = []
_keymaps = []


@bpy.app.handlers.persistent
def _on_load(*args):
    """A file saved while publishing keeps "Uploading...": clear it, nothing is running now."""
    for t in bpy.data.node_groups:
        if t.bl_idname == TREE and t.publish_status.endswith("..."):
            t.publish_status = ""


def register():
    for c in classes:
        bpy.utils.register_class(c)
    nodeitems_utils.register_node_categories("VIZ_TOUR_NODES", node_categories)
    bpy.app.handlers.load_post.append(_on_load)
    bpy.types.NODE_HT_header.append(header_draw)
    _handle.append(bpy.types.SpaceNodeEditor.draw_handler_add(draw_callback, (), 'WINDOW', 'POST_PIXEL'))
    kc = bpy.context.window_manager.keyconfigs.addon
    if kc:
        km = kc.keymaps.new(name="Node Editor", space_type='NODE_EDITOR')
        kmi = km.keymap_items.new("viz_tour.view", 'TAB', 'PRESS', ctrl=True)
        kmi.properties.mode = 'PANO'
        _keymaps.append((km, kmi))


def unregister():
    stop_server()
    if _on_load in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_load)
    for km, kmi in _keymaps:
        km.keymap_items.remove(kmi)
    _keymaps.clear()
    for h in _handle:
        bpy.types.SpaceNodeEditor.draw_handler_remove(h, 'WINDOW')
    _handle.clear()
    bpy.types.NODE_HT_header.remove(header_draw)
    nodeitems_utils.unregister_node_categories("VIZ_TOUR_NODES")
    for c in reversed(classes):
        bpy.utils.unregister_class(c)
