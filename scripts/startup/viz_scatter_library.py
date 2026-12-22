# SPDX-License-Identifier: GPL-2.0-or-later
"""
Scatter library - ready-made scatter setups and the models they use.

A setup is one or more scatters (layers) saved with their settings and items: "Meadow" is grass,
flowers and a few rocks, each layer its own scatter. Applying a setup makes those scatters on the
selected surface; applying it to a scatter only copies the settings.

Models come from Poly Haven (CC0, https://polyhaven.com), downloaded through its API the first
time a setup needs them and kept in a cache for every later file, so BlenderViz stays small.
Setups the user saves keep their own items in a .blend next to the setup, so they work offline.
"""

import json
import os
import threading
import urllib.request

import bpy

USER_AGENT = "BlenderViz/5.2 (scatter library; https://github.com/MirrorVisuals/BlenderViz)"
API = "https://api.polyhaven.com"
RESOLUTION = "1k"

# Curated Poly Haven models: id -> (name, kind). Kinds group them in the library.
MODELS = {
    "grass_medium_01": ("Medium Grass 01", "Grass"),
    "grass_medium_02": ("Medium Grass 02", "Grass"),
    "grass_bermuda_01": ("Bermuda Grass", "Grass"),
    "dandelion_01": ("Dandelion", "Flowers"),
    "celandine_01": ("Celandine", "Flowers"),
    "periwinkle_plant": ("Periwinkle", "Flowers"),
    "shrub_sorrel_01": ("Wood Sorrel", "Flowers"),
    "nettle_plant": ("Nettle", "Ground Cover"),
    "weed_plant_02": ("Weed", "Ground Cover"),
    "fern_02": ("Fern", "Ground Cover"),
    "moss_01": ("Moss", "Ground Cover"),
    "shrub_01": ("Small Shrub 01", "Ground Cover"),
    "shrub_03": ("Small Shrub 03", "Ground Cover"),
    "shrub_04": ("Small Shrub 04", "Ground Cover"),
    "shrub_02": ("Shrub", "Shrubs"),
    "fir_sapling": ("Fir Sapling", "Shrubs"),
    "fir_sapling_medium": ("Young Fir", "Trees"),
    "pine_sapling_small": ("Pine Sapling", "Shrubs"),
    "tree_small_02": ("Small Tree", "Trees"),
    "island_tree_01": ("Island Tree 01", "Trees"),
    "island_tree_02": ("Island Tree 02", "Trees"),
    "island_tree_03": ("Island Tree 03", "Trees"),
    "fir_tree_01": ("Fir Tree", "Trees"),
    "pine_tree_01": ("Pine Tree", "Trees"),
    "jacaranda_tree": ("Jacaranda", "Trees"),
    "boulder_01": ("Boulder", "Rocks"),
    "rock_07": ("Rock 07", "Rocks"),
    "rock_09": ("Rock 09", "Rocks"),
    "stone_01": ("Stone", "Rocks"),
    "rock_moss_set_01": ("Mossy Rocks 01", "Rocks"),
    "rock_moss_set_02": ("Mossy Rocks 02", "Rocks"),
    "namaqualand_boulder_02": ("Desert Boulder", "Rocks"),
    "namaqualand_stones_01": ("Desert Stones", "Rocks"),
    "dead_tree_trunk": ("Dead Trunk", "Debris"),
    "tree_stump_01": ("Tree Stump 01", "Debris"),
    "tree_stump_02": ("Tree Stump 02", "Debris"),
    "dry_branches_medium_01": ("Dry Branches", "Debris"),
    "root_cluster_01": ("Roots", "Debris"),
    "bark_debris_01": ("Bark Debris", "Debris"),
}
KINDS = ("Grass", "Flowers", "Ground Cover", "Shrubs", "Trees", "Rocks", "Debris")


# ---------------------------------------------------------------------------
# Model cache
# ---------------------------------------------------------------------------

def cache_dir():
    path = bpy.utils.user_resource('DATAFILES', path="blenderviz_nature", create=True)
    return path


def model_dir(model_id):
    return os.path.join(cache_dir(), model_id)


def model_blend(model_id):
    """The model's .blend in the cache, or None when it is not downloaded."""
    folder = model_dir(model_id)
    if not os.path.exists(os.path.join(folder, ".complete")):
        return None
    for name in os.listdir(folder):
        if name.endswith(".blend"):
            return os.path.join(folder, name)
    return None


def _get(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def model_files(model_id):
    """[(relative path, url, size)] of the model's .blend and its textures."""
    files = json.loads(_get("%s/files/%s" % (API, model_id)))
    blend = files["blend"].get(RESOLUTION) or next(iter(files["blend"].values()))
    blend = blend["blend"]
    out = [(os.path.basename(blend["url"]), blend["url"], blend["size"])]
    for rel, info in blend.get("include", {}).items():
        out.append((rel, info["url"], info["size"]))
    return out


def download_model(model_id, progress=None):
    """Download a model into the cache (blocking). progress(done_bytes, total_bytes) is called
    as it goes. Returns the path of its .blend."""
    path = model_blend(model_id)
    if path:
        return path
    files = model_files(model_id)
    total = sum(f[2] for f in files)
    done = 0
    folder = model_dir(model_id)
    for rel, url, size in files:
        dest = os.path.normpath(os.path.join(folder, rel))
        if not dest.startswith(os.path.normpath(folder)):
            continue  # Never write outside the model's folder.
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        data = _get(url, timeout=300)
        tmp = dest + ".part"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, dest)
        done += size
        if progress:
            progress(done, total)
    with open(os.path.join(folder, ".complete"), "w") as f:
        f.write(json.dumps({"id": model_id, "resolution": RESOLUTION, "files": len(files)}))
    return model_blend(model_id)


def download_size(model_ids):
    """Bytes still to download for these models (asks Poly Haven, so it needs the network)."""
    total = 0
    for model_id in model_ids:
        if model_blend(model_id) is None:
            total += sum(f[2] for f in model_files(model_id))
    return total


# ---------------------------------------------------------------------------
# Models in the file
# ---------------------------------------------------------------------------

LIBRARY_COLLECTION = "Scatter Library"


def library_collection(scene):
    """The hidden collection that holds the items the library brought into the file."""
    coll = bpy.data.collections.get(LIBRARY_COLLECTION)
    if coll is None:
        coll = bpy.data.collections.new(LIBRARY_COLLECTION)
    if scene is not None and coll.name not in scene.collection.children:
        scene.collection.children.link(coll)
    coll.hide_viewport = True
    coll.hide_render = True
    return coll


def _variant_of(model_id, name):
    """'grass_medium_01_mid_a_LOD0' -> ('mid_a', 0); 'fir_sapling_b' -> ('b', None)."""
    rest = name[len(model_id):].lstrip("_") if name.startswith(model_id) else name
    lod = None
    head, sep, tail = rest.rpartition("_LOD")
    if sep and tail.isdigit():
        rest, lod = head, int(tail)
    elif rest.startswith("LOD") and rest[3:].isdigit():
        rest, lod = "", int(rest[3:])
    return rest, lod


# Parts of a model, not whole plants: Poly Haven files keep the pieces their geometry-nodes
# generators assemble (a tree's trunk, leaf cards, twigs) and copies of the variants for them.
PART_WORDS = ("geonodes", "geometry", "trunk", "leaves", "leaf", "twig", "needle", "branch", "tip")


def _is_part(variant):
    words = variant.split("_")
    return variant.endswith("_geo") or variant == "geo" or \
        any(w.startswith(p) for w in words for p in PART_WORDS)


def model_variants(model_id, names):
    """{variant: (full name, LOD stand-in name or None)} from the object names in a model's file.
    Skips Poly Haven's geometry-nodes generators, the parts they use and their copies."""
    groups = {}
    for name in names:
        variant, lod = _variant_of(model_id, name)
        if _is_part(variant):
            continue
        groups.setdefault(variant, {})[lod] = name
    out = {}
    for variant, lods in groups.items():
        main = lods.get(None) if None in lods else lods.get(min(lods))
        stand_in = None
        others = sorted(k for k in lods if k not in (None, 0))
        if others:
            stand_in = lods[2] if 2 in lods else lods[others[-1]]
        out[variant] = (main, stand_in)
    return out


def load_model(model_id, scene, variants=None):
    """Bring a downloaded model into the file: [(object, LOD object or None)] for its variants
    (all of them, or the names given). Objects already brought in are used again."""
    path = model_blend(model_id)
    if path is None:
        raise RuntimeError("Model %s is not downloaded" % model_id)
    with bpy.data.libraries.load(path, link=False) as (src, _dst):
        names = list(src.objects)
    found = model_variants(model_id, names)
    wanted = [v for v in found if variants in (None, "*") or v in variants]
    have = {}
    for ob in bpy.data.objects:
        if ob.get("scatter_model") == model_id:
            have[(ob.get("scatter_variant"), bool(ob.get("scatter_lod")))] = ob
    load = []
    for v in wanted:
        main, lod = found[v]
        if (v, False) not in have:
            load.append(main)
        if lod and (v, True) not in have:
            load.append(lod)
    coll = library_collection(scene)
    if load:
        role = {}
        for v in wanted:
            main, lod = found[v]
            role[main] = (v, False)
            if lod:
                role[lod] = (v, True)
        with bpy.data.libraries.load(path, link=False) as (_src, dst):
            dst.objects = list(load)  # Blender turns this list's names into the objects.
        # The appended objects come back in the order they were asked for.
        for name, ob in zip(load, dst.objects):
            if ob is None:
                continue
            v, is_lod = role[name]
            ob["scatter_model"] = model_id
            ob["scatter_variant"] = v
            ob["scatter_lod"] = is_lod
            have[(v, is_lod)] = ob
            ob.location = (0.0, 0.0, 0.0)
            ob.parent = None
            if ob.name not in coll.objects:
                coll.objects.link(ob)
    return [(have[(v, False)], have.get((v, True))) for v in wanted if (v, False) in have]


# ---------------------------------------------------------------------------
# Setups
# ---------------------------------------------------------------------------

SETUP_VERSION = 1
BUILTIN_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "viz_scatter_setups")

# Settings a setup does not keep: the scatter's own state, not how it scatters.
SKIP_SETTINGS = {
    "name", "show_viewport", "show_render", "show_in_editmode", "show_on_cage", "show_expanded",
    "is_active", "use_pin_to_last", "use_apply_on_spline", "use_custom", "is_editing",
}


def user_setups_dir():
    return bpy.utils.user_resource('DATAFILES', path="scatter_setups", create=True)


def _slug(name):
    keep = "".join(c.lower() if c.isalnum() else "_" for c in name).strip("_")
    return "_".join(p for p in keep.split("_") if p) or "setup"


def list_setups():
    """[setup] from the built-in and the user's folder; each has 'path' and 'builtin' added."""
    out = []
    for folder, builtin in ((BUILTIN_DIR, True), (user_setups_dir(), False)):
        if not os.path.isdir(folder):
            continue
        for name in sorted(os.listdir(folder)):
            if not name.endswith(".json"):
                continue
            path = os.path.join(folder, name)
            try:
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict) or not data.get("layers"):
                continue
            data["path"] = path
            data["builtin"] = builtin
            # Short and stable: list choices in Blender have a length limit, paths do not.
            data["key"] = ("builtin:" if builtin else "user:") + os.path.splitext(name)[0]
            data.setdefault("name", os.path.splitext(name)[0])
            out.append(data)
    return out


def setup_models(setup):
    """Poly Haven model ids a setup uses."""
    ids = []
    for layer in setup["layers"]:
        for item in layer.get("items", []):
            mid = item.get("model")
            if mid and mid not in ids:
                ids.append(mid)
    return ids


def missing_models(setup):
    return [m for m in setup_models(setup) if model_blend(m) is None]


def settings_of(mod):
    out = {}
    for prop in mod.bl_rna.properties:
        pid = prop.identifier
        if prop.is_readonly or pid in SKIP_SETTINGS or pid.startswith("active_") or \
                prop.type in {'POINTER', 'COLLECTION'}:
            continue
        value = getattr(mod, pid)
        if getattr(prop, "is_array", False) or (prop.type in {'FLOAT', 'INT', 'BOOLEAN'} and
                                                getattr(prop, "array_length", 0) > 0):
            value = list(value)
        out[pid] = value
    return out


def apply_settings(mod, settings):
    for pid, value in settings.items():
        if pid in SKIP_SETTINGS or not hasattr(mod, pid):
            continue
        try:
            setattr(mod, pid, value)
        except (TypeError, ValueError, AttributeError):
            pass  # A setting from a newer or older BlenderViz.


def layer_of(ob, mod):
    """A scatter as a setup layer (items as model references or object names)."""
    import viz_scatter as vs
    items = []
    for it in mod.scatter_items:
        spec = {"probability": it.probability, "scale": it.scale, "z_offset": it.z_offset,
                "collision_radius": it.collision_radius, "cast_shadows": it.cast_shadows,
                "disabled": it.use_disabled, "use_direction": it.use_direction,
                "direction": it.direction}
        if it.object is not None and it.object.get("scatter_model"):
            spec["model"] = it.object["scatter_model"]
            spec["variants"] = [it.object.get("scatter_variant", "")]
        elif it.object is not None:
            spec["object"] = it.object.name
            if it.lod_object is not None:
                spec["lod_object"] = it.lod_object.name
        elif it.collection is not None:
            spec["collection"] = it.collection.name
        else:
            continue
        items.append(spec)
    rules = [{"input": r.input, "target": r.target, "input_from": r.input_from,
              "input_to": r.input_to, "value_from": r.value_from, "value_to": r.value_to,
              "noise_size": r.noise_size, "enabled": r.enabled}
             for r in mod.scatter_rules if r.input != 'OBJECT']
    layer = {"name": ob.name, "items": items, "settings": settings_of(mod), "rules": rules}
    pattern = vs.current_pattern(mod)
    if pattern not in {'NONE', 'IMAGE'}:
        layer["pattern"] = pattern
    return layer


def _items_for(context, spec, setup):
    """[(object or collection, LOD object)] for one item of a setup layer."""
    if spec.get("model"):
        pairs = load_model(spec["model"], context.scene, spec.get("variants", "*"))
        return pairs
    blend = os.path.splitext(setup["path"])[0] + ".blend"
    for key, attr in (("object", "objects"), ("collection", "collections")):
        name = spec.get(key)
        if not name:
            continue
        tag = "%s|%s" % (os.path.basename(blend), name)
        existing = next((d for d in getattr(bpy.data, attr) if d.get("scatter_setup_item") == tag), None)
        if existing is None and os.path.exists(blend):
            want = [name] + ([spec["lod_object"]] if spec.get("lod_object") and key == "object" else [])
            with bpy.data.libraries.load(blend, link=False) as (src, dst):
                setattr(dst, attr, [n for n in want if n in getattr(src, attr)])
            got = [d for d in getattr(dst, attr) if d is not None]
            coll = library_collection(context.scene)
            for d in got:
                if key == "object" and d.name not in coll.objects:
                    coll.objects.link(d)
                elif key == "collection" and d.name not in coll.children:
                    coll.children.link(d)
            if got:
                existing = got[0]
                existing["scatter_setup_item"] = tag
                if len(got) > 1:
                    got[1]["scatter_setup_item"] = tag + "|lod"
        if existing is None:
            return []
        lod = None
        if key == "object":
            lod = next((d for d in bpy.data.objects if d.get("scatter_setup_item") == tag + "|lod"), None)
        return [(existing, lod)]
    return []


def apply_setup(context, setup, surfaces=(), curves=()):
    """Make a setup's scatters on the surfaces (meshes) and include areas (curves). The models
    must be downloaded. Returns the new scatter objects."""
    import viz_scatter as vs
    scene = context.scene
    parent = context.collection or scene.collection
    group = bpy.data.collections.new(setup.get("name", "Setup"))
    parent.children.link(group)
    made = {}
    for layer in setup["layers"]:
        name = "%s %s" % (setup.get("name", "Setup"), layer.get("name", "Layer"))
        ob = bpy.data.objects.new(name, bpy.data.meshes.new(name))
        group.objects.link(ob)
        mod = ob.modifiers.new("Scatter", 'SCATTER')
        for s in surfaces:
            mod.surface_add(object=s)
        for c in curves:
            mod.area_add(object=c, mode='INCLUDE')
        apply_settings(mod, layer.get("settings", {}))
        for spec in layer.get("items", []):
            pairs = _items_for(context, spec, setup)
            # Probability is a weight in percent (the items' weights are normalized).
            share = spec.get("probability", 100.0) / max(len(pairs), 1)
            for thing, lod in pairs:
                if isinstance(thing, bpy.types.Collection):
                    mod.item_add(collection=thing)
                else:
                    mod.item_add(object=thing)
                it = mod.scatter_items[len(mod.scatter_items) - 1]
                it.probability = share
                it.scale = spec.get("scale", 1.0)
                it.z_offset = spec.get("z_offset", 0.0)
                it.collision_radius = spec.get("collision_radius", 0.0)
                it.cast_shadows = spec.get("cast_shadows", True)
                it.use_disabled = spec.get("disabled", False)
                it.direction = spec.get("direction", it.direction)
                it.use_direction = spec.get("use_direction", False)
                if lod is not None:
                    it.lod_object = lod
        for rule in layer.get("rules", []):
            try:
                index = mod.rule_add(input=rule["input"], target=rule["target"])
            except (TypeError, KeyError):
                continue
            r = mod.scatter_rules[index]
            for key in ("input_from", "input_to", "value_from", "value_to", "noise_size", "enabled"):
                if key in rule:
                    setattr(r, key, rule[key])
        if layer.get("pattern") in vs.PATTERNS:
            mod.distribution_map = vs.pattern_image(layer["pattern"])
        if any(vs._item_faces(i) > vs.HEAVY_FACES for i in mod.scatter_items):
            mod.display_mode = 'PROXY'
        made[layer.get("name")] = (ob, mod, layer)
    for ob, mod, layer in made.values():
        for avoid in layer.get("avoid", []):
            other = made.get(avoid.get("layer") if isinstance(avoid, dict) else avoid)
            if other is None:
                continue
            mod.avoid_add(object=other[0])
            if isinstance(avoid, dict) and "margin" in avoid:
                mod.scatter_avoids[len(mod.scatter_avoids) - 1].margin = avoid["margin"]
    objects = [v[0] for v in made.values()]
    if objects:
        for o in context.selected_objects:
            o.select_set(False)
        for o in objects:
            o.select_set(True)
        context.view_layer.objects.active = objects[0]
        vs._remember(scene, objects[0])
    return objects


def save_setup(context, name, description, scatters, thumbnail=None):
    """Save scatters as a setup in the user's folder; items that are not library models are saved
    in a .blend next to it. Returns the setup's path."""
    folder = user_setups_dir()
    slug = _slug(name)
    path = os.path.join(folder, slug + ".json")
    import viz_scatter as vs
    layers, local = [], set()
    for ob in scatters:
        mod = vs.scatter_modifier(ob)
        if mod is None:
            continue
        layer = layer_of(ob, mod)
        layer["avoid"] = [{"layer": a.object.name, "margin": a.margin}
                          for a in mod.scatter_avoids if a.object in scatters]
        layers.append(layer)
        for it in mod.scatter_items:
            if it.object is not None and not it.object.get("scatter_model"):
                local.add(it.object)
                if it.lod_object is not None:
                    local.add(it.lod_object)
            elif it.collection is not None:
                local.add(it.collection)
    setup = {"version": SETUP_VERSION, "name": name, "description": description,
             "layers": layers}
    blend = os.path.join(folder, slug + ".blend")
    if local:
        bpy.data.libraries.write(blend, local, fake_user=True, compress=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(setup, f, indent=1)
    if thumbnail:
        _save_thumbnail(thumbnail, os.path.join(folder, slug + ".png"))
    _reload_previews()
    return path


def _save_thumbnail(source, dest, size=256):
    """A square, small copy of an image file."""
    import numpy as np
    img = bpy.data.images.load(source, check_existing=False)
    try:
        w, h = img.size
        px = np.empty(w * h * 4, dtype=np.float32)
        img.pixels.foreach_get(px)
        px = px.reshape(h, w, 4)
        s = min(w, h)
        x0, y0 = (w - s) // 2, (h - s) // 2
        square = np.ascontiguousarray(px[y0:y0 + s, x0:x0 + s])
        out = bpy.data.images.new("scatter_thumbnail", s, s, alpha=False)
        out.pixels.foreach_set(square.ravel())
        out.scale(size, size)
        out.filepath_raw = dest
        out.file_format = 'PNG'
        out.save()
        bpy.data.images.remove(out)
    finally:
        bpy.data.images.remove(img)


# ---------------------------------------------------------------------------
# Previews
# ---------------------------------------------------------------------------

_previews = None
_setups_cache = []


def _reload_previews():
    global _previews, _setups_cache
    from bpy.utils import previews
    if _previews is not None:
        previews.remove(_previews)
    _previews = previews.new()
    _setups_cache = list_setups()
    for s in _setups_cache:
        png = os.path.splitext(s["path"])[0] + ".png"
        if os.path.exists(png):
            preview = _previews.load(s["key"], png, 'IMAGE')
            preview.image_size[:]  # Read the image now, so the first draw shows it.


def setups():
    if _previews is None:
        _reload_previews()
    return _setups_cache


def _setup_items(_self, _context):
    items = []
    for i, s in enumerate(setups()):
        icon = _previews[s["key"]].icon_id if s["key"] in _previews else 0
        label = s["name"] + ("" if s["builtin"] else " (yours)")
        items.append((s["key"], label, s.get("description", ""), icon, i))
    return items or [("NONE", "No setups", "", 0, 0)]


def selected_setup(context):
    key = context.window_manager.scatter_setup
    return next((s for s in setups() if s["key"] == key), None)


# ---------------------------------------------------------------------------
# Downloads (in a thread; the operator polls it with a timer)
# ---------------------------------------------------------------------------

class DownloadJob:
    def __init__(self, model_ids):
        self.ids = list(model_ids)
        self.done_bytes = 0
        self.total_bytes = 0
        self.current = ""
        self.error = None
        self.finished = False
        self.cancel = False
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.thread.start()

    def _run(self):
        try:
            sizes = {}
            for m in self.ids:
                sizes[m] = sum(f[2] for f in model_files(m))
            self.total_bytes = sum(sizes.values())
            base = 0
            for m in self.ids:
                if self.cancel:
                    break
                self.current = MODELS.get(m, (m,))[0]
                download_model(m, lambda done, _total, b=base: setattr(self, "done_bytes", b + done))
                base += sizes[m]
                self.done_bytes = base
        except Exception as ex:  # Network errors: shown in the panel.
            self.error = str(ex)
        self.finished = True

    @property
    def fraction(self):
        return self.done_bytes / self.total_bytes if self.total_bytes else 0.0


_job = None


def job():
    return _job


def _redraw_ui():
    wm = bpy.context.window_manager
    for win in wm.windows:
        for area in win.screen.areas:
            if area.type == 'VIEW_3D':
                area.tag_redraw()


# ---------------------------------------------------------------------------
# Operators
# ---------------------------------------------------------------------------

from bpy.props import BoolProperty, EnumProperty, StringProperty  # noqa: E402
from bpy.types import Menu, Operator  # noqa: E402


def _mb(n):
    return "%.0f MB" % (n / 1e6) if n >= 1e6 else "%.1f MB" % (n / 1e6)


class _Downloading:
    """Download the models an operator needs in a thread, then call its finish()."""

    def download_then_finish(self, context, missing):
        global _job
        if not missing:
            return self.finish(context)
        if bpy.app.background:
            for m in missing:
                download_model(m)
            return self.finish(context)
        if _job is not None and not _job.finished:
            self.report({'WARNING'}, "A download is already running")
            return {'CANCELLED'}
        _job = DownloadJob(missing)
        _job.start()
        wm = context.window_manager
        self._timer = wm.event_timer_add(0.25, window=context.window)
        wm.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        if event.type == 'ESC' and event.value == 'PRESS':
            _job.cancel = True
        if event.type != 'TIMER':
            return {'PASS_THROUGH'}
        _redraw_ui()
        if not _job.finished:
            return {'PASS_THROUGH'}
        context.window_manager.event_timer_remove(self._timer)
        if _job.error:
            self.report({'ERROR'}, "Download failed: %s" % _job.error)
            return {'CANCELLED'}
        if _job.cancel:
            self.report({'INFO'}, "Download stopped")
            return {'CANCELLED'}
        return self.finish(context)

    def ask_size(self, missing):
        try:
            self.size_text = _mb(download_size(missing))
        except Exception as ex:
            self.size_text = "size unknown (%s)" % ex


class SCATTER_OT_setup_apply(_Downloading, Operator):
    """Make the setup's scatters on the selected surface (mesh) or inside the selected curves, """ \
        """downloading the models it needs the first time"""
    bl_idname = "scatter.setup_apply"
    bl_label = "Scatter Setup"
    bl_options = {'REGISTER', 'UNDO'}

    setup: StringProperty(options={'HIDDEN', 'SKIP_SAVE'},
                          description="Key of the setup (builtin:meadow, user:my_setup)")

    def _gather(self, context):
        import viz_scatter as vs
        sel = list(context.selected_objects)
        self.surfaces = [o.name for o in sel if o.type == 'MESH' and vs.scatter_modifier(o) is None]
        self.curves = [o.name for o in sel if o.type == 'CURVE']
        key = self.setup or context.window_manager.scatter_setup
        self.data = next((s for s in setups() if s["key"] == key), None)

    def invoke(self, context, event):
        self._gather(context)
        if self.data is None:
            return {'CANCELLED'}
        if not self.surfaces and not self.curves:
            self.report({'WARNING'}, "Select the surface (a mesh) or curves to scatter in")
            return {'CANCELLED'}
        self.missing = missing_models(self.data)
        if self.missing:
            self.ask_size(self.missing)
            return context.window_manager.invoke_props_dialog(self, title="Download Models",
                                                              confirm_text="Download and Scatter")
        return self.execute(context)

    def draw(self, context):
        col = self.layout.column()
        col.label(text="%d models from Poly Haven (%s, free CC0)." % (len(self.missing), self.size_text),
                  icon='IMPORT')
        col.label(text="They are kept for later files.")

    def execute(self, context):
        if not hasattr(self, "data"):
            self._gather(context)
            if self.data is None:
                return {'CANCELLED'}
        return self.download_then_finish(context, missing_models(self.data))

    def finish(self, context):
        surfaces = [bpy.data.objects[n] for n in self.surfaces if n in bpy.data.objects]
        curves = [bpy.data.objects[n] for n in self.curves if n in bpy.data.objects]
        made = apply_setup(context, self.data, surfaces, curves)
        self.report({'INFO'}, "%s: %d scatter%s" % (self.data["name"], len(made),
                                                    "" if len(made) == 1 else "s"))
        _redraw_ui()
        return {'FINISHED'}


def _layer_items(_self, context):
    s = selected_setup(context)
    global _layer_cache
    _layer_cache = [(str(i), l.get("name", "Layer"), "") for i, l in enumerate(s["layers"])] if s else []
    return _layer_cache or [("0", "-", "")]


_layer_cache = []


class SCATTER_OT_setup_apply_settings(Operator):
    """Copy the settings of one layer of the setup to this scatter (its items stay)"""
    bl_idname = "scatter.setup_apply_settings"
    bl_label = "Apply Settings"
    bl_options = {'REGISTER', 'UNDO'}

    layer: EnumProperty(name="Layer", items=_layer_items)

    @classmethod
    def poll(cls, context):
        import viz_scatter as vs
        return vs.current_scatter(context)[1] is not None and selected_setup(context) is not None

    def invoke(self, context, event):
        if len(selected_setup(context)["layers"]) > 1:
            return context.window_manager.invoke_props_dialog(self)
        return self.execute(context)

    def execute(self, context):
        import viz_scatter as vs
        _ob, mod = vs.current_scatter(context)
        layer = selected_setup(context)["layers"][int(self.layer)]
        apply_settings(mod, layer.get("settings", {}))
        if layer.get("pattern") in vs.PATTERNS:
            mod.distribution_map = vs.pattern_image(layer["pattern"])
        return {'FINISHED'}


class SCATTER_OT_setup_save(Operator):
    """Save the selected scatters (or this one) as a setup: their settings and items"""
    bl_idname = "scatter.setup_save"
    bl_label = "Save Setup"

    name: StringProperty(name="Name", default="My Setup")
    description: StringProperty(name="Description")
    use_thumbnail: BoolProperty(name="Thumbnail from the Viewport", default=True)

    @classmethod
    def poll(cls, context):
        import viz_scatter as vs
        return vs.current_scatter(context)[1] is not None

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        import tempfile
        import viz_scatter as vs
        scatters = [o for o in context.selected_objects if vs.scatter_modifier(o) is not None]
        if not scatters:
            scatters = [vs.current_scatter(context)[0]]
        thumb = None
        if self.use_thumbnail and context.screen:
            area = next((a for a in context.screen.areas if a.type == 'VIEW_3D'), None)
            if area is not None:
                thumb = os.path.join(tempfile.gettempdir(), "scatter_setup_thumb.png")
                try:
                    with context.temp_override(area=area):
                        bpy.ops.screen.screenshot_area(filepath=thumb)
                except RuntimeError:
                    thumb = None
        path = save_setup(context, self.name, self.description, scatters, thumb)
        context.window_manager.scatter_setup = "user:" + os.path.splitext(os.path.basename(path))[0]
        self.report({'INFO'}, "Saved setup %s" % self.name)
        return {'FINISHED'}


class SCATTER_OT_setup_delete(Operator):
    """Delete this setup of yours"""
    bl_idname = "scatter.setup_delete"
    bl_label = "Delete Setup"

    @classmethod
    def poll(cls, context):
        s = selected_setup(context)
        return s is not None and not s["builtin"]

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        base = os.path.splitext(selected_setup(context)["path"])[0]
        for ext in (".json", ".png", ".blend"):
            if os.path.exists(base + ext):
                os.remove(base + ext)
        _reload_previews()
        return {'FINISHED'}


class SCATTER_OT_setup_folder(Operator):
    """Open the folder of your setups"""
    bl_idname = "scatter.setup_folder"
    bl_label = "Open Setups Folder"

    def execute(self, context):
        bpy.ops.wm.path_open(filepath=user_setups_dir())
        return {'FINISHED'}


class SCATTER_OT_setup_refresh(Operator):
    """Read the setups again (after copying setups into the folder)"""
    bl_idname = "scatter.setup_refresh"
    bl_label = "Refresh Setups"

    def execute(self, context):
        _reload_previews()
        return {'FINISHED'}


class SCATTER_OT_library_cancel(Operator):
    """Stop the download"""
    bl_idname = "scatter.library_cancel"
    bl_label = "Stop Download"

    def execute(self, context):
        if _job is not None:
            _job.cancel = True
        return {'FINISHED'}


class SCATTER_OT_library_add_model(_Downloading, Operator):
    """Add a model from the library (all its variants) as items of this scatter, downloading it """ \
        """from Poly Haven the first time"""
    bl_idname = "scatter.library_add_model"
    bl_label = "Add Library Model"
    bl_options = {'REGISTER', 'UNDO'}

    model: StringProperty(options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        import viz_scatter as vs
        return vs.current_scatter(context)[1] is not None

    def execute(self, context):
        import viz_scatter as vs
        if self.model not in MODELS:
            return {'CANCELLED'}
        self.scatter_name = vs.current_scatter(context)[0].name
        return self.download_then_finish(context, [] if model_blend(self.model) else [self.model])

    def finish(self, context):
        import viz_scatter as vs
        ob = bpy.data.objects.get(self.scatter_name)
        mod = vs.scatter_modifier(ob)
        if mod is None:
            return {'CANCELLED'}
        pairs = load_model(self.model, context.scene)
        for main, lod in pairs:
            mod.item_add(object=main)
            it = mod.scatter_items[len(mod.scatter_items) - 1]
            it.probability = 100.0 / max(len(pairs), 1)
            if lod is not None:
                it.lod_object = lod
        if any(vs._item_faces(i) > vs.HEAVY_FACES for i in mod.scatter_items):
            mod.display_mode = 'PROXY'
        self.report({'INFO'}, "Added %s (%d variants)" % (MODELS[self.model][0], len(pairs)))
        return {'FINISHED'}


class SCATTER_MT_library_models(Menu):
    bl_label = "Add from Library"

    def draw(self, context):
        layout = self.layout
        row = layout.row()
        for kind in KINDS:
            col = row.column()
            col.label(text=kind)
            for mid, (name, k) in MODELS.items():
                if k != kind:
                    continue
                ready = model_blend(mid) is not None
                op = col.operator("scatter.library_add_model", text=name,
                                  icon='CHECKMARK' if ready else 'IMPORT')
                op.model = mid
        layout.separator()
        layout.operator("wm.url_open", text="Models: Powered by Poly Haven (CC0)",
                        icon='URL').url = "https://polyhaven.com"


# ---------------------------------------------------------------------------
# Panel
# ---------------------------------------------------------------------------

def _wrap(layout, text, width=40):
    line = ""
    for word in text.split():
        if len(line) + len(word) + 1 > width:
            layout.label(text=line)
            line = word
        else:
            line = (line + " " + word).strip()
    if line:
        layout.label(text=line)


def draw_library(layout, context):
    """The Library section, drawn by the Scatter panel under New Scatter (always at the top)."""
    import viz_scatter as vs
    wm = context.window_manager
    box = layout.box()
    row = box.row()
    row.prop(wm, "scatter_show_library", text="Library", emboss=False,
             icon='DOWNARROW_HLT' if wm.scatter_show_library else 'RIGHTARROW')
    if not wm.scatter_show_library:
        return
    box.template_icon_view(wm, "scatter_setup", show_labels=True, scale=6.0, scale_popup=5.0)
    s = selected_setup(context)
    if s is None:
        box.label(text="No setups yet")
        return
    col = box.column(align=True)
    if s.get("description"):
        chars = int(context.region.width / (6.5 * context.preferences.system.ui_scale)) - 4
        _wrap(col, s["description"], max(chars, 16))
    col.label(text="Layers: " + ", ".join(l.get("name", "?") for l in s["layers"]),
              icon='OUTLINER_OB_POINTCLOUD')
    missing = missing_models(s)
    if missing:
        col.label(text="%d model%s to download (once)" % (len(missing), "" if len(missing) == 1 else "s"),
                  icon='IMPORT')
    j = job()
    if j is not None and not j.finished:
        row = box.row(align=True)
        row.progress(factor=j.fraction, type='BAR',
                     text="%s %d%%" % (j.current, round(j.fraction * 100)))
        row.operator("scatter.library_cancel", text="", icon='X')
    elif j is not None and j.error:
        box.label(text="Download failed: %s" % j.error[:60], icon='ERROR')
    row = box.row(align=True)
    row.scale_y = 1.3
    row.operator("scatter.setup_apply", icon='ADD')
    if vs.current_scatter(context)[1] is not None:
        row.operator("scatter.setup_apply_settings", icon='PRESET')
    row = box.row(align=True)
    row.operator("scatter.setup_save", icon='FILE_TICK')
    row.operator("scatter.setup_folder", text="", icon='FILE_FOLDER')
    row.operator("scatter.setup_refresh", text="", icon='FILE_REFRESH')
    if not s["builtin"]:
        row.operator("scatter.setup_delete", text="", icon='TRASH')
    row = box.row()
    row.alignment = 'RIGHT'
    row.operator("wm.url_open", text="Models: Powered by Poly Haven", icon='URL',
                 emboss=False).url = "https://polyhaven.com"


classes = (
    SCATTER_OT_setup_apply,
    SCATTER_OT_setup_apply_settings,
    SCATTER_OT_setup_save,
    SCATTER_OT_setup_delete,
    SCATTER_OT_setup_folder,
    SCATTER_OT_setup_refresh,
    SCATTER_OT_library_cancel,
    SCATTER_OT_library_add_model,
    SCATTER_MT_library_models,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.WindowManager.scatter_setup = EnumProperty(
        name="Setup", description="Ready-made scatter setups and the ones you saved",
        items=_setup_items)
    bpy.types.WindowManager.scatter_show_library = BoolProperty(
        name="Show Library", description="Show the setups library", default=True)
    import viz_scatter as vs
    vs.library_draw = draw_library


def unregister():
    global _previews
    import viz_scatter as vs
    vs.library_draw = None
    del bpy.types.WindowManager.scatter_show_library
    del bpy.types.WindowManager.scatter_setup
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
    if _previews is not None:
        from bpy.utils import previews
        previews.remove(_previews)
        _previews = None
