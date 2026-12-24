"""BlenderViz people browser: every person in the user's people folders, ready to use.

People are listed straight from the folders (with the libraries' own pictures). The first time a
person is used it is converted and kept in "My People"; after that it loads from there. People
that exist only as .max files are converted by the application that made them, in the background.
"""
import copy
import glob
import os
import subprocess
import time

import bpy
import bpy.utils.previews
from bpy.props import EnumProperty, StringProperty, BoolProperty

import viz_people_library as L

_state = {"people": [], "by_id": {}, "scanned": 0.0, "items": [], "items_key": None}
_previews = None
_jobs = {}        # id -> {"proc", "out", "started", "entry", "action", "scatter"}
_errors = {}      # id -> message from the last failed conversion

KINDS = (("ALL", "All", ""), ("posed", "Posed", ""), ("rigged", "Rigged", ""), ("animated", "Animated", ""))


# ---------------------------------------------------------------- scanning and previews

OWN = "This File"     # source name of people that are in the file and bring their own motions


def _own_rig(col):
    """The rig of a person that brings its own walk (an NLA track named Walk), as the people of the
    BlenderViz online library do."""
    arm = next((o for o in col.objects if o.type == 'ARMATURE'), None)
    if arm is None or arm.get("people_real") or any(o != arm and o.parent != arm for o in col.objects):
        return None                 # a collection that merely has a person in it
    if arm.animation_data and any(t.name == "Walk" and t.strips for t in arm.animation_data.nla_tracks):
        return arm
    return None


def own_people():
    """People already in this file that bring their own motions: ready to walk, stand and sit
    without a people folder."""
    key = (bpy.data.filepath, len(bpy.data.collections), len(bpy.data.armatures))
    names = _state.get("own", ())
    if _state.get("own_key") != key or any(n not in bpy.data.collections for n in names):
        names = tuple(sorted(c.name for c in bpy.data.collections if _own_rig(c))) if len(bpy.data.armatures) else ()
        _state["own"], _state["own_key"] = names, key
    return [{"id": "own_" + L._slug(n), "key": n, "name": n, "format": "own", "kind": "rigged", "files": {},
             "folder": "", "root": "", "source": OWN} for n in names]


def people(rescan=False):
    if rescan or not _state["scanned"]:
        folders = L.load_settings().get("folders", [])
        found, clips, skipped = L.scan(folders) if folders else ([], [], [])
        _state["people"] = found
        _state["clips"] = clips
        _state["scanned"] = time.time()
        _state["items_key"] = None
    out = own_people() + _state["people"]
    _state["by_id"] = {e["id"]: e for e in out}
    return out


def _pcoll():
    global _previews
    if _previews is None:
        _previews = bpy.utils.previews.new()
    return _previews


def _icon(entry):
    if entry["format"] == "own":
        col = bpy.data.collections.get(entry["key"])
        return col.preview.icon_id if col is not None and col.preview else 'USER'
    pc = _pcoll()
    key = entry["id"]
    if key not in pc:
        path = L.find_thumbnail(entry)
        if not path:
            return 'USER'
        pc.load(key, path, 'IMAGE')
    return pc[key].icon_id


def cached_blend(entry):
    if entry["format"] == "own":
        return None
    path = os.path.join(L.library_dir(), entry["id"] + ".blend")
    if os.path.exists(path) and os.path.getmtime(path) >= os.path.getmtime(entry["files"]["render"]):
        return path
    return None


def _filtered(wm):
    text = wm.people_filter.lower().split()
    src = wm.people_source
    kind = wm.people_kind
    out = []
    for e in people():
        if src != "ALL" and e["source"] != src:
            continue
        if kind != "ALL" and e["kind"] != kind:
            continue
        hay = (e["key"] + " " + e["source"] + " " + e["kind"]).lower()
        if text and not all(t in hay for t in text):
            continue
        out.append(e)
    return out


def _source_items(self, context):
    srcs = sorted({e["source"] for e in people()})
    _state["src_items"] = [("ALL", "All Folders", "")] + [(s, s, "") for s in srcs]
    return _state["src_items"]


def _pick_items(self, context):
    wm = context.window_manager
    key = (wm.people_filter, wm.people_source, wm.people_kind, _state["scanned"], len(_jobs), tuple(e["id"] for e in own_people()))
    if _state["items_key"] != key:
        items = []
        for i, e in enumerate(_filtered(wm)):
            note = {"max": "converted on first use (.max)"}.get(e["format"], "")
            if cached_blend(e):
                note = "in My People"
            desc = "%s, %s, from %s. %s" % (e["key"], e["kind"], e["source"], note)
            items.append((e["id"], e["key"], desc, _icon(e), i))
        if not items:
            items = [("NONE", "No people", "Add a people folder, or change the filter", 'INFO', 0)]
        _state["items"] = items
        _state["items_key"] = key
    return _state["items"]


def selected(context):
    return _state["by_id"].get(context.window_manager.people_pick)


# ---------------------------------------------------------------- getting a person into the file

def _append_collection(path):
    with bpy.data.libraries.load(path, link=False) as (src, dst):
        dst.collections = list(src.collections)
    col = dst.collections[0] if dst.collections else None
    if col is not None and col.asset_data:
        col.asset_clear()
    return col


def _loaded(entry):
    if entry["format"] == "own":
        col = bpy.data.collections.get(entry["key"])
        return col if col is not None and _own_rig(col) else None
    for c in bpy.data.collections:
        if c.get("people_id") == entry["id"] and c.library is None:
            return c
    return None


def convert(context, entry):
    """Convert one person (not .max) in this session, save it to My People, return the collection."""
    win = context.window
    keep = win.scene if win else None
    tmp = bpy.data.scenes.new("_people_import") if win else None
    if win:
        win.scene = tmp       # import out of sight; without a window (background) the current scene is used
    try:
        objs, arm = L.import_person(entry)
        thumb = L.find_thumbnail(entry)
        col = L.make_asset(entry, objs, arm, preview_png=thumb)
        if not thumb:
            try:
                col.asset_generate_preview()
            except Exception:
                pass
        lib = L.library_dir()
        L.write_catalogs(lib, [L.catalog_of(entry)])
        path = os.path.join(lib, entry["id"] + ".blend")
        bpy.data.libraries.write(path, {col}, path_remap='ABSOLUTE', compress=True)
        col.asset_clear()
        col["people_id"] = entry["id"]
        return col
    finally:
        if win:
            win.scene = keep
            bpy.data.scenes.remove(tmp)


def get_person(context, entry):
    """The person's collection in this file: already here, from My People, or converted now."""
    col = _loaded(entry)
    if col:
        return col
    if entry["format"] == "own":
        raise ValueError("%s is no longer in this file" % entry["key"])
    path = cached_blend(entry)
    if path:
        col = _append_collection(path)
        if col is not None:
            col["people_id"] = entry["id"]
            L.fit_images(L.people_images(list(col.all_objects)))
            return col
    return convert(context, entry)


def _max_batch():
    s = L.load_settings()
    if s.get("max_batch") and os.path.exists(s["max_batch"]):
        return s["max_batch"]
    found = sorted(glob.glob(r"C:\Program Files\Autodesk\3ds Max 20*\3dsmaxbatch.exe"), reverse=True)
    return found[0] if found else None


def start_max_conversion(entry, action, scatter_name=""):
    exe = _max_batch()
    if not exe:
        raise RuntimeError("Converting .max people needs the application that made them, and it was not found")
    out = bpy.utils.user_resource('DATAFILES', path=os.path.join("blenderviz_people", "converted"), create=True)
    script = os.path.join(os.path.dirname(__file__), "viz_people_export.ms")
    fbx = os.path.join(out, entry["id"] + ".fbx")
    for f in (fbx, fbx + ".log"):
        if os.path.exists(f):
            os.remove(f)
    args = [exe, script, "-mxsString", "file:%s" % entry["files"]["render"], "-mxsString", "dst:%s" % out,
            "-mxsString", "name:%s" % entry["id"]]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
    _jobs[entry["id"]] = {"proc": proc, "fbx": fbx, "started": time.time(), "entry": entry,
                          "action": action, "scatter": scatter_name}


def converted_entry(entry, fbx):
    """The .max person as its exported FBX (same id, so it lands in the same place in My People)."""
    e = copy.deepcopy(entry)
    e["format"] = "fbx"
    e["files"] = {"render": fbx}
    e["folder"] = os.path.dirname(fbx)
    e["source_folder"] = entry["folder"]   # textures are looked for next to the original file too
    return e


def place(context, col, action, scatter_name=""):
    """Put the person in the scene at the cursor, or add it to a scatter."""
    if action == 'SCATTER':
        import viz_scatter as vs
        ob = bpy.data.objects.get(scatter_name) if scatter_name else vs.current_scatter(context)[0]
        mod = vs.scatter_modifier(ob) if ob else None
        if mod is None:
            raise RuntimeError("No scatter selected")
        mod.item_add(collection=col)
        try:
            if any(vs._item_faces(i) > vs.HEAVY_FACES for i in mod.scatter_items):
                mod.display_mode = 'PROXY'
        except Exception:
            pass
        return ob
    inst = bpy.data.objects.new(col.name, None)
    inst.instance_type = 'COLLECTION'
    inst.instance_collection = col
    inst.empty_display_size = 0.25
    context.collection.objects.link(inst)
    inst.location = context.scene.cursor.location
    for o in context.selected_objects:
        o.select_set(False)
    inst.select_set(True)
    context.view_layer.objects.active = inst
    return inst


# ---------------------------------------------------------------- operators

class PEOPLE_OT_browser_refresh(bpy.types.Operator):
    """Look through the people folders again"""
    bl_idname = "people.browser_refresh"
    bl_label = "Refresh"

    def execute(self, context):
        people(rescan=True)
        if _previews is not None:
            _previews.clear()
        self.report({'INFO'}, "%d people" % len(_state["people"]))
        return {'FINISHED'}


class PEOPLE_OT_add_person(bpy.types.Operator):
    """Add the selected person (converted the first time it is used)"""
    bl_idname = "people.add_person"
    bl_label = "Add Person"
    bl_options = {'REGISTER', 'UNDO'}

    action: EnumProperty(items=(('SCENE', "Add to Scene", "Place the person at the 3D cursor"),
                                ('SCATTER', "Add to Scatter", "Add the person as an item of the selected scatter")))

    @classmethod
    def description(cls, context, props):
        if props.action == 'SCATTER':
            return "Add the selected person as an item of the selected scatter (converted the first time it is used)"
        return "Place the selected person at the 3D cursor (converted the first time it is used)"

    @classmethod
    def poll(cls, context):
        return selected(context) is not None

    def execute(self, context):
        e = selected(context)
        scatter_name = ""
        if self.action == 'SCATTER':
            import viz_scatter as vs
            ob = vs.current_scatter(context)[0]
            if ob is None:
                self.report({'WARNING'}, "Select a scatter first"); return {'CANCELLED'}
            scatter_name = ob.name
        if e["format"] == "max" and not _loaded(e) and not cached_blend(e):
            if e["id"] in _jobs:
                self.report({'INFO'}, "Still converting %s" % e["key"]); return {'CANCELLED'}
            try:
                start_max_conversion(e, self.action, scatter_name)
            except Exception as ex:
                self.report({'ERROR'}, str(ex)); return {'CANCELLED'}
            _ensure_timer()
            self.report({'INFO'}, "Converting %s, it appears when ready" % e["key"])
            return {'FINISHED'}
        try:
            t = time.time()
            col = get_person(context, e)
            place(context, col, self.action, scatter_name)
        except Exception as ex:
            _errors[e["id"]] = str(ex)
            self.report({'ERROR'}, "%s: %s" % (e["key"], ex)); return {'CANCELLED'}
        _errors.pop(e["id"], None)
        _state["items_key"] = None
        self.report({'INFO'}, "Added %s (%.1f s)" % (e["key"], time.time() - t))
        return {'FINISHED'}


def _poll_jobs():
    """Timer: finish .max conversions as they complete."""
    for pid, job in list(_jobs.items()):
        if job["proc"].poll() is None:
            if time.time() - job["started"] > 600:
                job["proc"].kill()
                _errors[pid] = "conversion took too long"; _jobs.pop(pid)
            continue
        _jobs.pop(pid)
        if not os.path.exists(job["fbx"]):
            msg = "conversion failed"
            try:
                with open(job["fbx"] + ".log", encoding="utf-8", errors="replace") as f:
                    msg = f.read().strip() or msg
            except OSError:
                pass
            _errors[pid] = msg
            continue
        ctx = bpy.context
        try:
            win = ctx.window_manager.windows[0]
            with ctx.temp_override(window=win):
                col = convert(bpy.context, converted_entry(job["entry"], job["fbx"]))
                if job["action"] == 'SCATTER':
                    place(bpy.context, col, 'SCATTER', job["scatter"])
                else:
                    with bpy.context.temp_override(window=win, scene=win.scene):
                        place(bpy.context, col, 'SCENE')
            _errors.pop(pid, None)
        except Exception as ex:
            _errors[pid] = str(ex)
        _state["items_key"] = None
    for w in bpy.context.window_manager.windows:
        for a in w.screen.areas:
            if a.type == 'VIEW_3D':
                a.tag_redraw()
    return 1.0 if _jobs else None


def _ensure_timer():
    if not bpy.app.timers.is_registered(_poll_jobs):
        bpy.app.timers.register(_poll_jobs, first_interval=1.0)


# ---------------------------------------------------------------- panel

class VIEW3D_PT_people(bpy.types.Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "People"
    bl_label = "People"

    def draw(self, context):
        layout = self.layout
        wm = context.window_manager
        s = L.load_settings()
        if not s.get("folders") and not own_people():
            layout.label(text="Add people from the Asset Browser,", icon='INFO')
            layout.label(text="or a folder with people", icon='BLANK1')
            layout.operator(L.PEOPLE_OT_add_folder.bl_idname, icon='ADD')
            return
        row = layout.row(align=True)
        row.prop(wm, "people_filter", text="", icon='VIEWZOOM')
        row.operator(PEOPLE_OT_browser_refresh.bl_idname, text="", icon='FILE_REFRESH')
        row = layout.row(align=True)
        row.prop(wm, "people_source", text="")
        row.prop(wm, "people_kind", text="")
        layout.template_icon_view(wm, "people_pick", show_labels=True, scale=7.0, scale_popup=5.0)
        e = selected(context)
        if e:
            box = layout.box()
            col = box.column(align=True)
            col.label(text=e["key"], icon='USER')
            if e["id"] in _jobs:
                col.label(text="Converting... %d s" % (time.time() - _jobs[e["id"]]["started"]), icon='TIME')
            elif e["id"] in _errors:
                col.label(text=_errors[e["id"]][:60], icon='ERROR')
            elif _loaded(e) or cached_blend(e):
                col.label(text="%s, ready" % e["kind"].capitalize(), icon='CHECKMARK')
            elif e["format"] == "max":
                col.label(text="%s, converts on first use (.max)" % e["kind"].capitalize(), icon='IMPORT')
            else:
                col.label(text="%s, converts on first use" % e["kind"].capitalize(), icon='IMPORT')
            row = box.row(align=True)
            row.operator(PEOPLE_OT_add_person.bl_idname, text="Add to Scene", icon='ADD').action = 'SCENE'
            try:
                import viz_scatter as vs
                has_scatter = vs.current_scatter(context)[0] is not None
            except Exception:
                has_scatter = False
            sub = row.row(align=True)
            sub.enabled = has_scatter
            sub.operator(PEOPLE_OT_add_person.bl_idname, text="Add to Scatter", icon='OUTLINER_OB_POINTCLOUD').action = 'SCATTER'
        try:
            import viz_people_retarget
            viz_people_retarget.draw_motion(layout, context)
        except Exception:
            pass
        if _jobs:
            layout.label(text="Converting %d .max %s" % (len(_jobs), "person" if len(_jobs) == 1 else "people"), icon='TIME')
        layout.label(text="%d people" % len(people()), icon='COMMUNITY')


class VIEW3D_PT_people_folders(bpy.types.Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "People"
    bl_label = "Folders"
    bl_parent_id = "VIEW3D_PT_people"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        s = L.load_settings()
        col = layout.column(align=True)
        for i, d in enumerate(s.get("folders", [])):
            row = col.row(align=True)
            row.label(text=d, icon='FILE_FOLDER')
            row.operator(L.PEOPLE_OT_remove_folder.bl_idname, text="", icon='X').index = i
        col.operator(L.PEOPLE_OT_add_folder.bl_idname, icon='ADD')
        layout.separator()
        job = L._job
        if job["proc"] is not None:
            st = job["state"]
            row = layout.row(align=True)
            done, total = st.get("done", 0), max(1, st.get("total", 0))
            row.progress(factor=done / total, text="%d / %d  %s" % (done, st.get("total", 0), st.get("name", "")))
            row.operator(L.PEOPLE_OT_cancel_build.bl_idname, text="", icon='CANCEL')
        else:
            layout.operator(L.PEOPLE_OT_build_library.bl_idname, text="Convert All Now", icon='FILE_REFRESH')
        layout.operator(L.PEOPLE_OT_open_library.bl_idname, icon='FILEBROWSER')
        layout.separator()
        row = layout.row(align=True)
        row.label(text="Textures", icon='TEXTURE')
        row.prop(context.window_manager, "people_texture_size", expand=True)
        layout.operator(L.PEOPLE_OT_fit_textures.bl_idname, icon='FILE_REFRESH')
        layout.operator(L.PEOPLE_OT_save_export_script.bl_idname, icon='SCRIPT')


def _changed(self, context):
    _state["items_key"] = None


def _tex_get(self):
    keys = [k for k, _, _ in L.TEXTURE_SIZES]
    return keys.index(L.texture_size())


def _tex_set(self, value):
    L.set_texture_size(L.TEXTURE_SIZES[value][0])


classes = (PEOPLE_OT_browser_refresh, PEOPLE_OT_add_person, VIEW3D_PT_people, VIEW3D_PT_people_folders)


def register():
    WM = bpy.types.WindowManager
    WM.people_filter = StringProperty(name="Search", description="Show people whose name contains these words",
                                      update=_changed, options={'TEXTEDIT_UPDATE'})
    WM.people_source = EnumProperty(name="Folder", items=_source_items, update=_changed)
    WM.people_kind = EnumProperty(name="Kind", items=KINDS, update=_changed)
    WM.people_pick = EnumProperty(name="Person", items=_pick_items)
    WM.people_texture_size = EnumProperty(
        name="Texture Size", items=L.TEXTURE_SIZES, get=_tex_get, set=_tex_set,
        description="Largest texture size for people added from now on. Smaller textures keep files light; "
                    "the originals are never changed")
    for c in classes:
        bpy.utils.register_class(c)


def unregister():
    global _previews
    for c in reversed(classes):
        bpy.utils.unregister_class(c)
    WM = bpy.types.WindowManager
    for p in ("people_filter", "people_source", "people_kind", "people_pick", "people_texture_size"):
        delattr(WM, p)
    if _previews is not None:
        bpy.utils.previews.remove(_previews); _previews = None
