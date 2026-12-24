/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup edobj
 *
 * Clone and Align: copy the source objects onto each destination object, aligning position,
 * orientation and scale to it (one clone set per destination).
 *
 * Interactive use: select the sources, run the operator, click the destinations in the viewport
 * (click again to remove one), then Enter to apply. The redo panel holds the align options.
 * Scripted use: pass `sources` and `destinations` as newline separated object names. With
 * neither given, the active object is the source and the other selected objects the destinations.
 */

#include <string>

#include <fmt/format.h>

#include "DNA_collection_types.h"
#include "DNA_object_types.h"
#include "DNA_scene_types.h"
#include "DNA_userdef_types.h"

#include "BLI_listbase.hh"
#include "BLI_rect.hh"
#include "BLI_map.hh"
#include "BLI_math_matrix_c.hh"
#include "BLI_math_euler.hh"
#include "BLI_math_matrix.hh"
#include "BLI_math_rotation.hh"
#include "BLI_set.hh"
#include "BLI_string_ref.hh"
#include "BLI_vector.hh"

#include "BLT_translation.hh"

#include "BKE_collection.hh"
#include "BKE_context.hh"
#include "BKE_layer.hh"
#include "BKE_lib_id.hh"
#include "BKE_lib_remap.hh"
#include "BKE_main.hh"
#include "BKE_object.hh"
#include "BKE_report.hh"
#include "BKE_screen.hh"

#include "DEG_depsgraph.hh"
#include "DEG_depsgraph_build.hh"
#include "DEG_depsgraph_query.hh"

#include "RNA_access.hh"
#include "RNA_define.hh"

#include "WM_api.hh"
#include "WM_types.hh"

#include "ED_object.hh"
#include "ED_outliner.hh"
#include "ED_screen.hh"
#include "ED_space_api.hh"
#include "ED_view3d.hh"

#include "GPU_immediate.hh"
#include "GPU_immediate_util.hh"
#include "GPU_state.hh"

#include "UI_interface_c.hh"
#include "UI_interface_icons.hh"
#include "UI_interface_layout.hh"
#include "UI_resources.hh"

#include "object_intern.hh"

namespace blender::ed::object {

/* -------------------------------------------------------------------- */
/** \name Options
 * \{ */

enum {
  CLONE_ALIGN_COPY = 0,
  CLONE_ALIGN_INSTANCE = 1,
};

enum {
  CLONE_ALIGN_POINT_PIVOT = 0,
  CLONE_ALIGN_POINT_CENTER = 1,
};

enum {
  CLONE_ALIGN_DEST_KEEP = 0,
  CLONE_ALIGN_DEST_HIDE = 1,
  CLONE_ALIGN_DEST_DELETE = 2,
};

static const EnumPropertyItem clone_type_items[] = {
    {CLONE_ALIGN_COPY,
     "COPY",
     0,
     "Copy",
     "Independent copies (object data copied as set in the Duplicate Data preferences)"},
    {CLONE_ALIGN_INSTANCE,
     "INSTANCE",
     0,
     "Instance",
     "Linked copies that share the object data of the source"},
    {0, nullptr, 0, nullptr, nullptr},
};

static const EnumPropertyItem point_items[] = {
    {CLONE_ALIGN_POINT_PIVOT, "PIVOT", 0, "Pivot Point", "Object origin"},
    {CLONE_ALIGN_POINT_CENTER, "CENTER", 0, "Center", "Center of the bounding box"},
    {0, nullptr, 0, nullptr, nullptr},
};

static const EnumPropertyItem destination_action_items[] = {
    {CLONE_ALIGN_DEST_KEEP, "KEEP", 0, "Keep", "Leave the destination objects as they are"},
    {CLONE_ALIGN_DEST_HIDE, "HIDE", 0, "Hide", "Hide the destination objects in the viewport"},
    {CLONE_ALIGN_DEST_DELETE,
     "DELETE",
     0,
     "Delete",
     "Delete the destination objects (replace them with the clones)"},
    {0, nullptr, 0, nullptr, nullptr},
};

struct CloneAlignSettings {
  int clone_type;
  bool with_children;
  bool link_to_destination;
  int source_point;
  int destination_point;
  bool align_position[3];
  float3 position_offset;
  bool align_orientation[3];
  float3 rotation_offset;
  bool match_scale[3];
  int destination_action;
};

static CloneAlignSettings clone_align_settings_get(wmOperator *op)
{
  CloneAlignSettings s;
  s.clone_type = RNA_enum_get(op->ptr, "clone_type");
  s.with_children = RNA_boolean_get(op->ptr, "with_children");
  s.link_to_destination = RNA_boolean_get(op->ptr, "link_to_destination");
  s.source_point = RNA_enum_get(op->ptr, "source_point");
  s.destination_point = RNA_enum_get(op->ptr, "destination_point");
  RNA_boolean_get_array(op->ptr, "align_position", s.align_position);
  RNA_float_get_array(op->ptr, "position_offset", s.position_offset);
  RNA_boolean_get_array(op->ptr, "align_orientation", s.align_orientation);
  RNA_float_get_array(op->ptr, "rotation_offset", s.rotation_offset);
  RNA_boolean_get_array(op->ptr, "match_scale", s.match_scale);
  s.destination_action = RNA_enum_get(op->ptr, "destination_action");
  return s;
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Helpers
 * \{ */

static Vector<std::string> names_split(const std::string &text)
{
  Vector<std::string> names;
  size_t start = 0;
  while (start <= text.size()) {
    size_t end = text.find('\n', start);
    if (end == std::string::npos) {
      end = text.size();
    }
    if (end > start) {
      names.append(text.substr(start, end - start));
    }
    start = end + 1;
  }
  return names;
}

static std::string names_join(const Span<Object *> objects)
{
  std::string text;
  for (const Object *ob : objects) {
    if (!text.empty()) {
      text += '\n';
    }
    text += ob->id.name + 2;
  }
  return text;
}

static Vector<Object *> objects_from_names(Main *bmain, const std::string &text)
{
  Vector<Object *> objects;
  for (const std::string &name : names_split(text)) {
    Object *ob = reinterpret_cast<Object *>(BKE_libblock_find_name(bmain, ID_OB, name.c_str()));
    if (ob && !objects.contains(ob)) {
      objects.append(ob);
    }
  }
  return objects;
}

/** World space bounding box center, or the origin when the object has no geometry. */
static float3 object_world_center(const Depsgraph *depsgraph, Object *ob)
{
  const Object *ob_eval = DEG_get_evaluated(depsgraph, ob);
  const Object *ob_use = ob_eval ? ob_eval : ob;
  if (const std::optional<Bounds<float3>> bounds = BKE_object_boundbox_get(ob_use)) {
    return math::transform_point(ob->object_to_world(), math::midpoint(bounds->min, bounds->max));
  }
  return ob->object_to_world().location();
}

static void world_bounds_extend(const Depsgraph *depsgraph,
                                Object *ob,
                                float3 &r_min,
                                float3 &r_max)
{
  const Object *ob_eval = DEG_get_evaluated(depsgraph, ob);
  const Object *ob_use = ob_eval ? ob_eval : ob;
  const float4x4 &mat = ob->object_to_world();
  if (const std::optional<Bounds<float3>> bounds = BKE_object_boundbox_get(ob_use)) {
    for (int i = 0; i < 8; i++) {
      const float3 corner((i & 1) ? bounds->max.x : bounds->min.x,
                          (i & 2) ? bounds->max.y : bounds->min.y,
                          (i & 4) ? bounds->max.z : bounds->min.z);
      const float3 p = math::transform_point(mat, corner);
      r_min = math::min(r_min, p);
      r_max = math::max(r_max, p);
    }
  }
  else {
    r_min = math::min(r_min, mat.location());
    r_max = math::max(r_max, mat.location());
  }
}

/**
 * Location, rotation and scale in world space. A mirrored matrix can be split in several ways:
 * take the axis the object itself is mirrored on, so its rotation is the one it shows and things
 * placed on it do not come out turned over.
 */
static void object_world_loc_rot_scale(const Object *ob,
                                       const float4x4 &world,
                                       float3 &r_loc,
                                       float3x3 &r_rot,
                                       float3 &r_scale)
{
  math::Quaternion rot;
  math::to_loc_rot_scale_safe<true>(world, r_loc, rot, r_scale);
  r_rot = math::from_rotation<float3x3>(rot);
  if (!math::is_negative(world)) {
    return;
  }
  /* All three axes are negated here. */
  int axis = 0;
  int mirrored = 0;
  for (int i = 0; i < 3; i++) {
    if (ob->scale[i] * ob->dscale[i] < 0.0f) {
      axis = i;
      mirrored++;
    }
  }
  if (mirrored == 3) {
    return;
  }
  if (mirrored != 1) {
    /* Mirrored by a parent. */
    axis = 0;
  }
  for (int i = 0; i < 3; i++) {
    if (i != axis) {
      r_rot[i] = -r_rot[i];
      r_scale[i] = -r_scale[i];
    }
  }
}

/** Objects that lose their parent stay where they are. */
static void unparent_from_deleted(const Span<Object *> objects,
                                  const Span<float4x4> worlds,
                                  const Span<Object *> deleted)
{
  for (const int i : objects.index_range()) {
    Object *ob = objects[i];
    if (ob->parent && deleted.contains(ob->parent)) {
      ob->parent = nullptr;
      BKE_object_apply_mat4(ob, worlds[i].ptr(), false, false);
      DEG_id_tag_update(&ob->id, ID_RECALC_TRANSFORM);
    }
  }
}

static bool object_in_set(const Object *ob, const Set<Object *> &set)
{
  return set.contains(const_cast<Object *>(ob));
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Exec
 * \{ */

static wmOperatorStatus clone_align_exec(bContext *C, wmOperator *op)
{
  Main *bmain = CTX_data_main(C);
  Scene *scene = CTX_data_scene(C);
  ViewLayer *view_layer = CTX_data_view_layer(C);
  Depsgraph *depsgraph = CTX_data_ensure_evaluated_depsgraph(C);
  const CloneAlignSettings s = clone_align_settings_get(op);

  Vector<Object *> sources = objects_from_names(bmain, RNA_string_get(op->ptr, "sources"));
  Vector<Object *> destinations = objects_from_names(bmain,
                                                     RNA_string_get(op->ptr, "destinations"));

  /* Without names: the active object onto the other selected objects. */
  if (sources.is_empty() && destinations.is_empty() &&
      RNA_string_get(op->ptr, "destination_collection").empty())
  {
    Object *active = CTX_data_active_object(C);
    if (active) {
      sources.append(active);
      CTX_DATA_BEGIN (C, Object *, ob, selected_objects) {
        if (ob != active) {
          destinations.append(ob);
        }
      }
      CTX_DATA_END;
    }
  }

  /* Every object in the destination collection (and its children). */
  const std::string collection_name = RNA_string_get(op->ptr, "destination_collection");
  if (!collection_name.empty()) {
    Collection *collection = reinterpret_cast<Collection *>(
        BKE_libblock_find_name(bmain, ID_GR, collection_name.c_str()));
    if (collection == nullptr) {
      BKE_reportf(op->reports, RPT_ERROR, "No collection \"%s\"", collection_name.c_str());
      return OPERATOR_CANCELLED;
    }
    FOREACH_COLLECTION_OBJECT_RECURSIVE_BEGIN (collection, ob) {
      if (!destinations.contains(ob)) {
        destinations.append(ob);
      }
    }
    FOREACH_COLLECTION_OBJECT_RECURSIVE_END;
  }

  if (sources.is_empty()) {
    BKE_report(op->reports, RPT_ERROR, "No source objects");
    return OPERATOR_CANCELLED;
  }

  /* Everything that gets cloned: the sources and (optionally) their children. */
  BKE_view_layer_synced_ensure(*bmain, scene, view_layer);
  Set<Object *> clone_set;
  Vector<Object *> clone_list;
  for (Object *ob : sources) {
    if (clone_set.add(ob)) {
      clone_list.append(ob);
    }
  }
  if (s.with_children) {
    for (Base &base : *BKE_view_layer_object_bases_get(view_layer)) {
      if (clone_set.contains(base.object)) {
        continue;
      }
      for (Object *src : sources) {
        if (BKE_object_is_child_recursive(src, base.object)) {
          clone_set.add(base.object);
          clone_list.append(base.object);
          break;
        }
      }
    }
  }

  /* Roots are placed; the others follow their cloned parent. */
  Vector<Object *> roots;
  for (Object *ob : clone_list) {
    if (!(ob->parent && object_in_set(ob->parent, clone_set))) {
      roots.append(ob);
    }
  }

  destinations.remove_if([&](Object *ob) { return clone_set.contains(ob); });
  if (destinations.is_empty()) {
    BKE_report(op->reports, RPT_ERROR, "No destination objects (sources can't be destinations)");
    return OPERATOR_CANCELLED;
  }

  /* The objects to hide or delete afterwards: a group goes with its members. */
  Vector<Object *> destinations_all = destinations;
  group_box_members_add(bmain, destinations_all);
  destinations_all.remove_if([&](Object *ob) { return clone_set.contains(ob); });

  /* The source frame: its center, rotated like the active source (or the first root). */
  Object *ref_ob = roots.first();
  if (Object *active = CTX_data_active_object(C)) {
    if (roots.contains(active)) {
      ref_ob = active;
    }
  }
  float3 center(0.0f);
  if (s.source_point == CLONE_ALIGN_POINT_CENTER) {
    float3 min(FLT_MAX), max(-FLT_MAX);
    for (Object *ob : clone_list) {
      world_bounds_extend(depsgraph, ob, min, max);
    }
    center = math::midpoint(min, max);
  }
  else {
    for (Object *ob : roots) {
      center += ob->object_to_world().location();
    }
    center /= float(roots.size());
  }

  float3 ref_loc, ref_scale;
  float3x3 ref_rot;
  object_world_loc_rot_scale(ref_ob, ref_ob->object_to_world(), ref_loc, ref_rot, ref_scale);
  const math::EulerXYZ ref_eul = math::to_euler(ref_rot);
  const float4x4 source_frame = math::from_loc_rot<float4x4>(center, ref_eul);
  const float4x4 source_frame_inv = math::invert(source_frame);

  const bool orient_all = s.align_orientation[0] && s.align_orientation[1] &&
                          s.align_orientation[2];
  float3 rot_offset = s.rotation_offset;
  float3 pos_offset = s.position_offset;
  for (int i = 0; i < 3; i++) {
    if (!s.align_orientation[i]) {
      rot_offset[i] = 0.0f;
    }
    if (!s.align_position[i]) {
      pos_offset[i] = 0.0f;
    }
  }
  const float3x3 rot_offset_mat = math::from_rotation<float3x3>(math::EulerXYZ(rot_offset));

  const eDupli_ID_Flags dupflag = (s.clone_type == CLONE_ALIGN_INSTANCE) ?
                                      eDupli_ID_Flags(0) :
                                      eDupli_ID_Flags(U.dupflag);

  Vector<Object *> new_roots;
  Vector<float4x4> new_worlds;
  for (Object *dest : destinations) {
    /* Destination frame. */
    float3 dest_loc, dest_scale;
    float3x3 dest_rot;
    object_world_loc_rot_scale(dest, dest->object_to_world(), dest_loc, dest_rot, dest_scale);
    const math::EulerXYZ dest_eul = math::to_euler(dest_rot);
    const float3 dest_point = (s.destination_point == CLONE_ALIGN_POINT_CENTER) ?
                                  object_world_center(depsgraph, dest) :
                                  dest_loc;

    float3x3 new_rot;
    if (orient_all) {
      new_rot = dest_rot * rot_offset_mat;
    }
    else {
      const float3 dest_eul_v = float3(dest_eul);
      const float3 ref_eul_v = float3(ref_eul);
      float3 eul;
      for (int i = 0; i < 3; i++) {
        eul[i] = s.align_orientation[i] ? dest_eul_v[i] + rot_offset[i] : ref_eul_v[i];
      }
      new_rot = math::from_rotation<float3x3>(math::EulerXYZ(eul));
    }

    /* Offsets are in the destination's local axes. */
    float3 target = dest_point + dest_rot * pos_offset;
    for (int i = 0; i < 3; i++) {
      if (!s.align_position[i]) {
        target[i] = center[i];
      }
    }
    float4x4 new_frame = float4x4(new_rot);
    new_frame.location() = target;
    const float4x4 delta = new_frame * source_frame_inv;

    /* Duplicate the whole set, then point the copies at each other. */
    Map<Object *, Object *> old_to_new;
    for (Object *ob : clone_list) {
      BKE_view_layer_synced_ensure(*bmain, scene, view_layer);
      Base *base = BKE_view_layer_base_find(view_layer, ob);
      if (base == nullptr) {
        continue;
      }
      Base *base_new = add_duplicate(bmain, scene, view_layer, base, dupflag);
      if (base_new) {
        old_to_new.add(ob, base_new->object);
      }
    }
    for (const auto item : old_to_new.items()) {
      item.key->id.newid = &item.value->id;
    }
    for (Object *ob_new : old_to_new.values()) {
      BKE_libblock_relink_to_newid(bmain, &ob_new->id, 0);
    }
    BKE_main_id_newptr_and_tag_clear(bmain);

    for (Object *ob : roots) {
      Object *ob_new = old_to_new.lookup_default(ob, nullptr);
      if (ob_new == nullptr) {
        continue;
      }
      float4x4 world = delta * ob->object_to_world();

      /* Match scale per axis. */
      if (s.match_scale[0] || s.match_scale[1] || s.match_scale[2]) {
        float3 loc, scale;
        float3x3 rot;
        object_world_loc_rot_scale(ob, world, loc, rot, scale);
        for (int i = 0; i < 3; i++) {
          if (s.match_scale[i]) {
            scale[i] = dest_scale[i];
          }
        }
        for (int i = 0; i < 3; i++) {
          world[i] = float4(rot[i] * scale[i], 0.0f);
        }
      }

      if (s.link_to_destination && s.destination_action != CLONE_ALIGN_DEST_DELETE) {
        ob_new->parent = dest;
        ob_new->partype = PAROBJECT;
        ob_new->parsubstr[0] = '\0';
        invert_m4_m4(ob_new->parentinv, dest->object_to_world().ptr());
      }
      BKE_object_apply_mat4(ob_new, world.ptr(), false, true);
      DEG_id_tag_update(&ob_new->id, ID_RECALC_TRANSFORM);
      new_roots.append(ob_new);
      new_worlds.append(world);
    }
  }

  if (new_roots.is_empty()) {
    BKE_report(op->reports, RPT_ERROR, "Nothing could be cloned (sources not in this view layer)");
    return OPERATOR_CANCELLED;
  }

  /* Destinations. */
  if (s.destination_action == CLONE_ALIGN_DEST_DELETE) {
    /* A destination can be the parent of a source. */
    unparent_from_deleted(new_roots, new_worlds, destinations_all);
    Vector<float4x4> root_worlds;
    for (const Object *ob : roots) {
      root_worlds.append(ob->object_to_world());
    }
    unparent_from_deleted(roots, root_worlds, destinations_all);
    for (Object *dest : destinations_all) {
      base_free_and_unlink(bmain, scene, dest);
    }
  }

  /* Select the new clones. */
  BKE_view_layer_synced_ensure(*bmain, scene, view_layer);
  for (Base &base : *BKE_view_layer_object_bases_get(view_layer)) {
    base_select(&base, BA_DESELECT);
    if (s.destination_action == CLONE_ALIGN_DEST_HIDE && destinations_all.contains(base.object)) {
      base.flag |= BASE_HIDDEN;
    }
  }
  if (s.destination_action == CLONE_ALIGN_DEST_HIDE) {
    BKE_view_layer_need_resync_tag(view_layer);
    BKE_view_layer_synced_ensure(*bmain, scene, view_layer);
  }
  Base *last = nullptr;
  for (Object *ob : new_roots) {
    if (Base *base = BKE_view_layer_base_find(view_layer, ob)) {
      base_select(base, BA_SELECT);
      last = base;
    }
  }
  if (last) {
    base_activate(C, last);
  }

  BKE_reportf(op->reports,
              RPT_INFO,
              "Cloned %d object(s) onto %d destination(s)",
              int(roots.size()),
              int(destinations.size()));

  ED_outliner_select_sync_from_object_tag(C);
  DEG_relations_tag_update(bmain);
  DEG_id_tag_update(&scene->id, ID_RECALC_SYNC_TO_EVAL | ID_RECALC_SELECT | ID_RECALC_BASE_FLAGS);
  WM_event_add_notifier(C, NC_SCENE | ND_OB_SELECT, scene);
  WM_event_add_notifier(C, NC_SCENE | ND_OB_VISIBLE, scene);
  WM_event_add_notifier(C, NC_SCENE | ND_LAYER_CONTENT, scene);
  WM_event_add_notifier(C, NC_OBJECT | ND_TRANSFORM, nullptr);
  return OPERATOR_FINISHED;
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Interactive Destination Picking
 * \{ */

struct CloneAlignPick {
  Vector<Object *> sources;
  ARegion *region = nullptr;
  void *draw_handle = nullptr;
  /** Left button held in the viewport. */
  bool pressed = false;
  bool dragging = false;
  int2 press_mval;
  int2 mval;
};

/** The destinations are the selected objects other than the sources. */
static Vector<Object *> clone_align_pick_destinations(bContext *C, const CloneAlignPick &pick)
{
  Main *bmain = CTX_data_main(C);
  Scene *scene = CTX_data_scene(C);
  ViewLayer *view_layer = CTX_data_view_layer(C);
  Vector<Object *> destinations;
  BKE_view_layer_synced_ensure(*bmain, scene, view_layer);
  for (Base &base : *BKE_view_layer_object_bases_get(view_layer)) {
    if ((base.flag & BASE_SELECTED) && !pick.sources.contains(base.object)) {
      destinations.append(base.object);
    }
  }
  return destinations;
}

static void clone_align_status(bContext *C, const CloneAlignPick &pick)
{
  const std::string text = fmt::format(
      fmt::runtime(IFACE_("Clone and Align: {} source(s), {} destination(s). Click or drag a box "
                          "to pick (Ctrl: remove), Outliner works too. Enter: apply, Esc: "
                          "cancel")),
      pick.sources.size(),
      clone_align_pick_destinations(C, pick).size());
  ED_area_status_text(CTX_wm_area(C), text.c_str());
}

static void clone_align_draw(const bContext * /*C*/, ARegion * /*region*/, void *arg)
{
  const CloneAlignPick &pick = *static_cast<const CloneAlignPick *>(arg);
  if (!pick.dragging) {
    return;
  }
  GPUVertFormat *format = immVertexFormat();
  const uint pos = GPU_vertformat_attr_add(format, "pos", gpu::VertAttrType::SFLOAT_32_32);
  immBindBuiltinProgram(GPU_SHADER_3D_UNIFORM_COLOR);
  GPU_blend(GPU_BLEND_ALPHA);
  const float x1 = pick.press_mval.x, y1 = pick.press_mval.y;
  const float x2 = pick.mval.x, y2 = pick.mval.y;
  immUniformColor4f(1.0f, 1.0f, 1.0f, 0.08f);
  immRectf(pos, min_ff(x1, x2), min_ff(y1, y2), max_ff(x1, x2), max_ff(y1, y2));
  immUniformColor4f(0.0f, 0.0f, 0.0f, 0.6f);
  imm_draw_box_wire_2d(pos, x1 - 1.0f, y1 - 1.0f, x2 + 1.0f, y2 + 1.0f);
  immUniformColor4f(1.0f, 1.0f, 1.0f, 0.9f);
  imm_draw_box_wire_2d(pos, x1, y1, x2, y2);
  GPU_blend(GPU_BLEND_NONE);
  immUnbindProgram();
}

static void clone_align_pick_exit(bContext *C, wmOperator *op)
{
  CloneAlignPick *pick = static_cast<CloneAlignPick *>(op->customdata);
  ED_area_status_text(CTX_wm_area(C), nullptr);
  if (pick) {
    if (pick->draw_handle) {
      ED_region_draw_cb_exit(pick->region->runtime->type, pick->draw_handle);
    }
    ED_region_tag_redraw(pick->region);
  }
  MEM_delete(pick);
  op->customdata = nullptr;
}

static void clone_align_selection_changed(bContext *C)
{
  Scene *scene = CTX_data_scene(C);
  ED_outliner_select_sync_from_object_tag(C);
  DEG_id_tag_update(&scene->id, ID_RECALC_SELECT);
  WM_event_add_notifier(C, NC_SCENE | ND_OB_SELECT, scene);
}

/** Select only \a objects. */
static void clone_align_select_only(bContext *C, const Span<Object *> objects)
{
  Main *bmain = CTX_data_main(C);
  Scene *scene = CTX_data_scene(C);
  ViewLayer *view_layer = CTX_data_view_layer(C);
  BKE_view_layer_synced_ensure(*bmain, scene, view_layer);
  for (Base &base : *BKE_view_layer_object_bases_get(view_layer)) {
    base_select(&base, objects.contains(base.object) ? BA_SELECT : BA_DESELECT);
  }
  clone_align_selection_changed(C);
}

static void clone_align_cancel(bContext *C, wmOperator *op)
{
  CloneAlignPick *pick = static_cast<CloneAlignPick *>(op->customdata);
  if (pick) {
    /* Back to the source selection. */
    clone_align_select_only(C, pick->sources);
  }
  clone_align_pick_exit(C, op);
}

static Vector<Object *> clone_align_selected_sources(bContext *C)
{
  Vector<Object *> sources;
  CTX_DATA_BEGIN (C, Object *, ob, selected_editable_objects) {
    sources.append(ob);
  }
  CTX_DATA_END;
  return sources;
}

static wmOperatorStatus clone_align_invoke(bContext *C, wmOperator *op, const wmEvent * /*event*/)
{
  /* Destinations given (script or a collection): no picking. */
  if (!RNA_string_get(op->ptr, "destinations").empty() ||
      !RNA_string_get(op->ptr, "destination_collection").empty())
  {
    return clone_align_exec(C, op);
  }

  const Vector<Object *> sources = clone_align_selected_sources(C);
  if (sources.is_empty()) {
    BKE_report(op->reports, RPT_ERROR, "Select the source objects first");
    return OPERATOR_CANCELLED;
  }

  /* Destinations from a collection: ask for it. */
  if (RNA_boolean_get(op->ptr, "use_collection_dialog")) {
    RNA_string_set(op->ptr, "sources", names_join(sources).c_str());
    return WM_operator_props_dialog_popup(C, op, 360, IFACE_("Clone and Align to Collection"));
  }

  ARegion *region = CTX_wm_region(C);
  if (CTX_wm_region_view3d(C) == nullptr || region == nullptr) {
    return clone_align_exec(C, op);
  }

  CloneAlignPick *pick = MEM_new<CloneAlignPick>(__func__);
  pick->sources = sources;
  pick->region = region;
  pick->draw_handle = ED_region_draw_cb_activate(
      region->runtime->type, clone_align_draw, pick, REGION_DRAW_POST_PIXEL);

  /* The selection shows the destinations while picking. */
  clone_align_select_only(C, {});

  op->customdata = pick;
  clone_align_status(C, *pick);
  WM_event_add_modal_handler(C, op);
  return OPERATOR_RUNNING_MODAL;
}

/**
 * Object under the cursor. Lights, cameras and empties are small on screen, so the object whose
 * origin is nearest to the cursor (within a few pixels) wins over the geometry pick.
 */
static Base *clone_align_pick_base(bContext *C, const ARegion *region, const int2 mval)
{
  Main *bmain = CTX_data_main(C);
  Scene *scene = CTX_data_scene(C);
  ViewLayer *view_layer = CTX_data_view_layer(C);
  const View3D *v3d = CTX_wm_view3d(C);

  const float radius = 20.0f * UI_SCALE_FAC;
  float best_dist = radius;
  Base *best = nullptr;
  BKE_view_layer_synced_ensure(*bmain, scene, view_layer);
  for (Base &base : *BKE_view_layer_object_bases_get(view_layer)) {
    if (!(base.flag & BASE_SELECTABLE) || !BKE_base_is_visible(v3d, &base)) {
      continue;
    }
    if (ELEM(base.object->type, OB_MESH, OB_CURVES_LEGACY, OB_SURF, OB_FONT, OB_CURVES)) {
      /* Geometry is picked by its surface below. */
      continue;
    }
    float2 co;
    if (ED_view3d_project_float_global(region,
                                       base.object->object_to_world().location(),
                                       co,
                                       V3D_PROJ_TEST_CLIP_DEFAULT) != V3D_PROJ_RET_OK)
    {
      continue;
    }
    const float dist = math::distance(co, float2(mval));
    if (dist < best_dist) {
      best_dist = dist;
      best = &base;
    }
  }
  if (best) {
    return best;
  }
  const int mval_i[2] = {mval.x, mval.y};
  Base *base = ED_view3d_give_base_under_cursor(C, mval_i);
  if (base == nullptr) {
    return nullptr;
  }
  /* A closed group is picked as one object. */
  Base *group_base = BKE_view_layer_base_find(view_layer, group_box_pick_redirect(base->object));
  return group_base ? group_base : base;
}

/** Objects whose origin or bounding box center falls inside the box. */
static void clone_align_pick_box(bContext *C, const CloneAlignPick &pick, const bool deselect)
{
  Main *bmain = CTX_data_main(C);
  Scene *scene = CTX_data_scene(C);
  ViewLayer *view_layer = CTX_data_view_layer(C);
  const View3D *v3d = CTX_wm_view3d(C);
  Depsgraph *depsgraph = CTX_data_ensure_evaluated_depsgraph(C);

  rctf rect;
  BLI_rctf_init(&rect,
                min_ff(pick.press_mval.x, pick.mval.x),
                max_ff(pick.press_mval.x, pick.mval.x),
                min_ff(pick.press_mval.y, pick.mval.y),
                max_ff(pick.press_mval.y, pick.mval.y));

  BKE_view_layer_synced_ensure(*bmain, scene, view_layer);
  for (Base &base : *BKE_view_layer_object_bases_get(view_layer)) {
    if (!(base.flag & BASE_SELECTABLE) || !BKE_base_is_visible(v3d, &base) ||
        pick.sources.contains(base.object))
    {
      continue;
    }
    const float3 points[2] = {base.object->object_to_world().location(),
                              object_world_center(depsgraph, base.object)};
    for (const float3 &p : points) {
      float2 co;
      if (ED_view3d_project_float_global(pick.region, p, co, V3D_PROJ_TEST_CLIP_DEFAULT) ==
              V3D_PROJ_RET_OK &&
          BLI_rctf_isect_pt_v(&rect, co))
      {
        /* A closed group is picked as one object. */
        Object *target = group_box_pick_redirect(base.object);
        Base *target_base = target == base.object ? &base :
                                                    BKE_view_layer_base_find(view_layer, target);
        if (target_base && !pick.sources.contains(target)) {
          base_select(target_base, deselect ? BA_DESELECT : BA_SELECT);
        }
        break;
      }
    }
  }
}

static wmOperatorStatus clone_align_apply(bContext *C, wmOperator *op)
{
  CloneAlignPick *pick = static_cast<CloneAlignPick *>(op->customdata);
  const Vector<Object *> destinations = clone_align_pick_destinations(C, *pick);
  if (destinations.is_empty()) {
    BKE_report(op->reports,
               RPT_WARNING,
               "No destinations picked (or use Clone and Align to Collection)");
    return OPERATOR_RUNNING_MODAL;
  }
  RNA_string_set(op->ptr, "sources", names_join(pick->sources).c_str());
  RNA_string_set(op->ptr, "destinations", names_join(destinations).c_str());
  clone_align_pick_exit(C, op);
  return clone_align_exec(C, op);
}

static wmOperatorStatus clone_align_modal(bContext *C, wmOperator *op, const wmEvent *event)
{
  CloneAlignPick *pick = static_cast<CloneAlignPick *>(op->customdata);
  const rcti &winrct = pick->region->winrct;
  const bool in_region = BLI_rcti_isect_pt_v(&winrct, event->xy);
  const int2 mval(event->xy[0] - winrct.xmin, event->xy[1] - winrct.ymin);

  switch (event->type) {
    case MOUSEMOVE: {
      if (!pick->pressed) {
        /* The Outliner and other editors change the selection: keep the count current. */
        clone_align_status(C, *pick);
        return OPERATOR_PASS_THROUGH;
      }
      pick->mval = mval;
      if (!pick->dragging &&
          math::distance(float2(pick->mval), float2(pick->press_mval)) >
              float(WM_event_drag_threshold(event)))
      {
        pick->dragging = true;
      }
      ED_region_tag_redraw(pick->region);
      return OPERATOR_RUNNING_MODAL;
    }
    case LEFTMOUSE: {
      if (event->val == KM_PRESS) {
        if (!in_region) {
          /* Outliner, properties, header: let them handle it. */
          return OPERATOR_PASS_THROUGH;
        }
        pick->pressed = true;
        pick->dragging = false;
        pick->press_mval = pick->mval = mval;
        return OPERATOR_RUNNING_MODAL;
      }
      if (event->val != KM_RELEASE || !pick->pressed) {
        return OPERATOR_PASS_THROUGH;
      }
      pick->pressed = false;
      pick->mval = mval;
      if (pick->dragging) {
        pick->dragging = false;
        clone_align_pick_box(C, *pick, event->modifier & KM_CTRL);
      }
      else if (Base *base = clone_align_pick_base(C, pick->region, mval)) {
        if (!pick->sources.contains(base->object)) {
          const bool selected = base->flag & BASE_SELECTED;
          base_select(base, (selected || (event->modifier & KM_CTRL)) ? BA_DESELECT : BA_SELECT);
        }
      }
      ED_region_tag_redraw(pick->region);
      clone_align_selection_changed(C);
      clone_align_status(C, *pick);
      return OPERATOR_RUNNING_MODAL;
    }
    case EVT_RETKEY:
    case EVT_PADENTER:
    case EVT_SPACEKEY: {
      if (event->val != KM_PRESS) {
        return OPERATOR_RUNNING_MODAL;
      }
      return clone_align_apply(C, op);
    }
    case RIGHTMOUSE: {
      if (event->val != KM_PRESS || !in_region) {
        return OPERATOR_PASS_THROUGH;
      }
      return clone_align_apply(C, op);
    }
    case EVT_ESCKEY: {
      clone_align_cancel(C, op);
      return OPERATOR_CANCELLED;
    }
    default:
      /* Navigation and everything else. */
      return OPERATOR_PASS_THROUGH;
  }
}

static bool clone_align_poll(bContext *C)
{
  return ED_operator_objectmode(C);
}

static void clone_align_ui(bContext *C, wmOperator *op)
{
  ui::Layout &layout = *op->layout;
  layout.use_property_split_set(true);
  layout.use_property_decorate_set(false);
  PointerRNA *ptr = op->ptr;

  PointerRNA main_ptr = RNA_main_pointer_create(CTX_data_main(C));
  layout.prop_search(ptr,
                     "destination_collection",
                     &main_ptr,
                     "collections",
                     IFACE_("Destination Collection"),
                     ICON_OUTLINER_COLLECTION);
  layout.separator();

  ui::Layout &col = layout.column(false);
  col.prop(ptr, "clone_type", UI_ITEM_NONE, std::nullopt, ICON_NONE);
  col.prop(ptr, "with_children", UI_ITEM_NONE, std::nullopt, ICON_NONE);
  col.prop(ptr, "link_to_destination", UI_ITEM_NONE, std::nullopt, ICON_NONE);
  col.prop(ptr, "destination_action", UI_ITEM_NONE, std::nullopt, ICON_NONE);

  layout.separator();
  ui::Layout &pos = layout.column(false);
  pos.prop(ptr, "align_position", ui::ITEM_R_TOGGLE, std::nullopt, ICON_NONE);
  pos.prop(ptr, "source_point", UI_ITEM_NONE, std::nullopt, ICON_NONE);
  pos.prop(ptr, "destination_point", UI_ITEM_NONE, std::nullopt, ICON_NONE);
  pos.prop(ptr, "position_offset", UI_ITEM_NONE, std::nullopt, ICON_NONE);

  layout.separator();
  ui::Layout &rot = layout.column(false);
  rot.prop(ptr, "align_orientation", ui::ITEM_R_TOGGLE, std::nullopt, ICON_NONE);
  rot.prop(ptr, "rotation_offset", UI_ITEM_NONE, std::nullopt, ICON_NONE);

  layout.separator();
  layout.prop(ptr, "match_scale", ui::ITEM_R_TOGGLE, std::nullopt, ICON_NONE);
}

void OBJECT_OT_clone_align(wmOperatorType *ot)
{
  ot->name = "Clone and Align";
  ot->description =
      "Clone the selected objects onto destination objects (click, box, Outliner or a "
      "collection), aligning position, "
      "orientation and scale to each destination";
  ot->idname = "OBJECT_OT_clone_align";

  ot->invoke = clone_align_invoke;
  ot->modal = clone_align_modal;
  ot->exec = clone_align_exec;
  ot->cancel = clone_align_cancel;
  ot->poll = clone_align_poll;
  ot->ui = clone_align_ui;

  ot->flag = OPTYPE_REGISTER | OPTYPE_UNDO;

  PropertyRNA *prop;
  prop = RNA_def_string(
      ot->srna, "sources", nullptr, 0, "Sources", "Source object names, one per line");
  RNA_def_property_flag(prop, PROP_HIDDEN | PROP_SKIP_SAVE);
  prop = RNA_def_string(ot->srna,
                        "destinations",
                        nullptr,
                        0,
                        "Destinations",
                        "Destination object names, one per line");
  RNA_def_property_flag(prop, PROP_HIDDEN | PROP_SKIP_SAVE);

  prop = RNA_def_string(ot->srna,
                        "destination_collection",
                        nullptr,
                        MAX_ID_NAME - 2,
                        "Destination Collection",
                        "Every object in this collection is a destination too");
  RNA_def_property_flag(prop, PROP_SKIP_SAVE);
  prop = RNA_def_boolean(ot->srna,
                         "use_collection_dialog",
                         false,
                         "Collection Dialog",
                         "Ask for the destination collection instead of picking objects");
  RNA_def_property_flag(prop, PROP_HIDDEN | PROP_SKIP_SAVE);

  RNA_def_enum(ot->srna, "clone_type", clone_type_items, CLONE_ALIGN_COPY, "Clone", "");
  RNA_def_boolean(ot->srna,
                  "with_children",
                  true,
                  "With Children",
                  "Clone the children of the sources too (groups clone with their members)");
  RNA_def_boolean(ot->srna,
                  "link_to_destination",
                  false,
                  "Link to Destination",
                  "Parent each clone to its destination");
  RNA_def_enum(ot->srna,
               "destination_action",
               destination_action_items,
               CLONE_ALIGN_DEST_KEEP,
               "Destinations",
               "What to do with the destination objects afterwards");

  static const bool all_true[3] = {true, true, true};
  static const bool all_false[3] = {false, false, false};

  prop = RNA_def_boolean_array(ot->srna,
                               "align_position",
                               3,
                               all_true,
                               "Align Position",
                               "World axes on which the clones move to the destination");
  RNA_def_property_subtype(prop, PROP_XYZ);
  RNA_def_enum(ot->srna,
               "source_point",
               point_items,
               CLONE_ALIGN_POINT_PIVOT,
               "Source Point",
               "Point of the sources that goes onto the destination (the center of all sources "
               "when there are several)");
  RNA_def_enum(ot->srna,
               "destination_point",
               point_items,
               CLONE_ALIGN_POINT_PIVOT,
               "Destination Point",
               "Point of the destination the clones go to");
  RNA_def_float_translation(ot->srna,
                            "position_offset",
                            3,
                            nullptr,
                            -FLT_MAX,
                            FLT_MAX,
                            "Position Offset",
                            "Offset from the destination point, in the destination's local axes",
                            -1000.0f,
                            1000.0f);

  prop = RNA_def_boolean_array(ot->srna,
                               "align_orientation",
                               3,
                               all_true,
                               "Align Orientation",
                               "Axes on which the clones take the destination's rotation");
  RNA_def_property_subtype(prop, PROP_XYZ);
  RNA_def_float_rotation(ot->srna,
                         "rotation_offset",
                         3,
                         nullptr,
                         -FLT_MAX,
                         FLT_MAX,
                         "Rotation Offset",
                         "Rotation away from the destination's orientation, about its local axes",
                         -M_PI * 2,
                         M_PI * 2);

  prop = RNA_def_boolean_array(ot->srna,
                               "match_scale",
                               3,
                               all_false,
                               "Match Scale",
                               "Axes on which the clones take the destination's scale");
  RNA_def_property_subtype(prop, PROP_XYZ);
}

/** \} */

}  // namespace blender::ed::object
