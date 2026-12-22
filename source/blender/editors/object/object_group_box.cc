/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup edobj
 *
 * Group boxes: an Empty with box display that owns its member objects (by parenting).
 * A closed group is picked as a whole when clicking any member; an open group lets
 * members be picked one by one. Double-click opens, Escape closes, Explode removes it.
 */

#include "BLI_listbase.hh"
#include "BLI_listbase_iterator.hh"
#include "BLI_math_matrix_c.hh"
#include "BLI_math_matrix.hh"
#include "BLI_set.hh"
#include "BLI_vector.hh"

#include <algorithm>

#include "BKE_context.hh"
#include "BKE_idprop.hh"
#include "BKE_layer.hh"
#include "BKE_main.hh"
#include "BKE_object.hh"
#include "BKE_object_types.hh"
#include "BKE_report.hh"

#include "DEG_depsgraph.hh"
#include "DEG_depsgraph_build.hh"
#include "DEG_depsgraph_query.hh"

#include "DNA_layer_types.h"
#include "DNA_object_types.h"
#include "DNA_scene_types.h"
#include "DNA_view3d_types.h"

#include "ED_object.hh"
#include "ED_screen.hh"

#include "RNA_access.hh"
#include "RNA_define.hh"

#include "WM_api.hh"
#include "WM_types.hh"

#include "object_intern.hh"

namespace blender::ed::object {

static constexpr const char *GROUP_PROP = "viz_group";

static IDProperty *group_prop_get(const Object *ob)
{
  IDProperty *props = IDP_ID_system_properties_get(const_cast<ID *>(&ob->id));
  if (props == nullptr) {
    return nullptr;
  }
  return IDP_GetPropertyTypeFromGroup(props, GROUP_PROP, IDP_INT);
}

bool group_box_is(const Object *ob)
{
  return BKE_object_is_group_box(ob);
}

/** Store the box, in the group's local space. */
static void group_box_bounds_set(Object *group, const float3 &min, const float3 &max)
{
  BKE_object_group_box_bounds_set(group, min, max);
}

bool group_box_is_open(const Object *ob)
{
  const IDProperty *prop = group_box_is(ob) ? group_prop_get(ob) : nullptr;
  return prop && IDP_int_get(prop) != 0;
}

static void group_box_set_open(Object *ob, const bool open)
{
  IDProperty *prop = group_prop_get(ob);
  if (prop == nullptr) {
    IDProperty *props = IDP_ID_system_properties_ensure(&ob->id);
    IDP_AddToGroup(props, bke::idprop::create(GROUP_PROP, open ? 1 : 0).release());
  }
  else {
    prop->data.val = open ? 1 : 0;
  }
}

Object *group_box_pick_redirect(Object *ob)
{
  Vector<Object *, 8> chain;
  for (Object *o = ob; o; o = o->parent) {
    chain.append(o);
  }
  for (int i = chain.size() - 1; i >= 0; i--) {
    if (group_box_is(chain[i]) && !group_box_is_open(chain[i])) {
      return chain[i];
    }
  }
  return ob;
}

void group_box_members_add(Main *bmain, Vector<Object *> &objects)
{
  Set<Object *> groups;
  for (Object *ob : objects) {
    if (group_box_is(ob)) {
      groups.add(ob);
    }
  }
  if (groups.is_empty()) {
    return;
  }
  Set<Object *> present(objects.as_span());
  for (Object &ob : bmain->objects) {
    if (present.contains(&ob)) {
      continue;
    }
    for (Object *p = ob.parent; p; p = p->parent) {
      if (groups.contains(p)) {
        objects.append(&ob);
        present.add(&ob);
        break;
      }
    }
  }
}

/* -------------------------------------------------------------------- */
/** \name Bounds
 * \{ */

/** Box members: every descendant that is not a group box itself (nested boxes follow theirs). */
static Vector<Object *> members_get(const Main &bmain,
                                   const Scene *scene, ViewLayer *view_layer, Span<Object *> roots)
{
  Vector<Object *> result;
  BKE_view_layer_synced_ensure(bmain, scene, view_layer);
  for (Base &base : *BKE_view_layer_object_bases_get(view_layer)) {
    Object *ob = base.object;
    if (group_box_is(ob)) {
      continue;
    }
    for (Object *root : roots) {
      if (ob == root || BKE_object_is_child_recursive(root, ob)) {
        result.append(ob);
        break;
      }
    }
  }
  return result;
}

/** Bounds of `members` in the space of the matrix `frame`. */
static void local_bounds(Depsgraph *depsgraph,
                         Span<Object *> members,
                         const float4x4 &frame,
                         float3 &r_min,
                         float3 &r_max)
{
  const float4x4 frame_inv = math::invert(frame);
  float3 lo(FLT_MAX), hi(-FLT_MAX);
  auto add = [&](const float3 &world) {
    const float3 p = math::transform_point(frame_inv, world);
    lo = math::min(lo, p);
    hi = math::max(hi, p);
  };
  for (Object *ob : members) {
    const float4x4 &mat = ob->object_to_world();
    const Object *ob_eval = DEG_get_evaluated(depsgraph, ob);
    const std::optional<Bounds<float3>> bounds = BKE_object_boundbox_get(ob_eval ? ob_eval : ob);
    if (!bounds) {
      add(mat.location());
      continue;
    }
    for (int i = 0; i < 8; i++) {
      const float3 c((i & 1) ? bounds->max.x : bounds->min.x,
                     (i & 2) ? bounds->max.y : bounds->min.y,
                     (i & 4) ? bounds->max.z : bounds->min.z);
      add(math::transform_point(mat, c));
    }
  }
  if (lo.x > hi.x) {
    lo = hi = float3(0.0f);
  }
  /* Keep flat groups pickable. */
  const float3 pad = math::max(float3(0.005f) - (hi - lo) * 0.5f, float3(0.0f));
  r_min = lo - pad;
  r_max = hi + pad;
}

/** Set an object's world matrix, keeping its current parent. */
static void world_matrix_set(Object *ob, const float4x4 &world)
{
  BKE_object_apply_mat4(ob, world.ptr(), false, ob->parent != nullptr);
  ob->runtime->object_to_world = world;
  DEG_id_tag_update(&ob->id, ID_RECALC_TRANSFORM);
}

/** Parent `ob` to `parent` (or none), at the world transform `world`. */
static void parent_keep_world(Object *ob, Object *parent, const float4x4 &world)
{
  ob->parent = parent;
  ob->partype = PAROBJECT;
  ob->parsubstr[0] = '\0';
  if (parent) {
    copy_m4_m4(ob->parentinv, math::invert(parent->object_to_world()).ptr());
  }
  else {
    unit_m4(ob->parentinv);
  }
  BKE_object_apply_mat4(ob, world.ptr(), false, false);
  DEG_id_tag_update(&ob->id, ID_RECALC_TRANSFORM);
}

/** World matrix of a child of `parent`. Children in excluded collections are not evaluated: theirs is
 * made from their transform channels. */
static float4x4 child_world_matrix(ViewLayer *view_layer, Object *child, const Object *parent)
{
  if (BKE_view_layer_base_find(view_layer, child)) {
    return child->object_to_world();
  }
  float4x4 local;
  BKE_object_to_mat4(child, local.ptr());
  return parent->object_to_world() * float4x4(child->parentinv) * local;
}

/** Fit the box to its members again. The origin and the members stay where they are. */
static void group_box_refit(const Main &bmain,
                            Depsgraph *depsgraph,
                            const Scene *scene,
                            ViewLayer *view_layer,
                            Object *group)
{
  const Vector<Object *> roots = {group};
  Vector<Object *> members = members_get(bmain, scene, view_layer, roots);
  members.remove_if([&](Object *ob) { return ob == group; });
  if (members.is_empty()) {
    return;
  }
  float3 min, max;
  local_bounds(depsgraph, members, group->object_to_world(), min, max);
  group_box_bounds_set(group, min, max);
}

/** Move the group's origin to `origin` (world space), keeping the box and the members. */
static void group_box_origin_move(Main &bmain, Object *group, const float3 &origin)
{
  const float4x4 old_world = group->object_to_world();
  float4x4 new_world = old_world;
  new_world.location() = origin;
  const float4x4 delta = math::invert(new_world) * old_world;

  /* All children, also the ones in collections that are excluded from the view layer. */
  for (Object &child : bmain.objects) {
    if (child.parent == group) {
      const float4x4 parentinv(child.parentinv);
      copy_m4_m4(child.parentinv, (delta * parentinv).ptr());
      DEG_id_tag_update(&child.id, ID_RECALC_TRANSFORM);
    }
  }
  float3 min, max;
  if (BKE_object_group_box_bounds(group, min, max)) {
    group_box_bounds_set(group,
                         math::transform_point(delta, min),
                         math::transform_point(delta, max));
  }
  world_matrix_set(group, new_world);
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Group
 * \{ */

static bool group_box_object_mode_poll(bContext *C)
{
  return ED_operator_objectmode(C);
}

static wmOperatorStatus group_box_make_exec(bContext *C, wmOperator *op)
{
  Main *bmain = CTX_data_main(C);
  Scene *scene = CTX_data_scene(C);
  ViewLayer *view_layer = CTX_data_view_layer(C);
  Depsgraph *depsgraph = CTX_data_ensure_evaluated_depsgraph(C);

  Vector<Object *> selected;
  CTX_DATA_BEGIN (C, Object *, ob, selected_editable_objects) {
    selected.append(ob);
  }
  CTX_DATA_END;
  if (selected.is_empty()) {
    BKE_report(op->reports, RPT_WARNING, "Select the objects to group");
    return OPERATOR_CANCELLED;
  }

  /* Roots: selected objects without a selected ancestor. */
  Vector<Object *> roots;
  for (Object *ob : selected) {
    bool has_selected_ancestor = false;
    for (Object *p = ob->parent; p; p = p->parent) {
      if (selected.contains(p)) {
        has_selected_ancestor = true;
        break;
      }
    }
    if (!has_selected_ancestor) {
      roots.append(ob);
    }
  }

  /* Keep the group where the roots were when they share a parent (e.g. inside an open group). */
  Object *common_parent = roots[0]->parent;
  for (Object *ob : roots) {
    if (ob->parent != common_parent) {
      common_parent = nullptr;
      break;
    }
  }

  /* The origin starts at the box center, aligned with the parent (or the world). */
  float4x4 frame = float4x4::identity();
  if (common_parent) {
    const float3x3 axes = math::normalize(float3x3(common_parent->object_to_world()));
    frame = float4x4(axes);
  }
  const Vector<Object *> members = members_get(*bmain, scene, view_layer, roots);
  float3 min, max;
  local_bounds(depsgraph, members, frame, min, max);
  const float3 center = (min + max) * 0.5f;
  float4x4 world = frame;
  world.location() = math::transform_point(frame, center);

  View3D *v3d = CTX_wm_view3d(C);
  const ushort local_view_bits = (v3d && v3d->localvd) ? v3d->local_view_uid : 0;
  const float zero[3] = {0.0f, 0.0f, 0.0f};
  Object *group = add_type(C, OB_EMPTY, "Group", zero, zero, false, local_view_bits);
  /* Without this build the group shows as a plain cube Empty. */
  group->empty_drawtype = OB_CUBE;
  group->empty_drawsize = std::clamp(math::reduce_max(max - min) * 0.1f, 0.05f, 1.0f);
  group_box_set_open(group, false);
  group_box_bounds_set(group, min - center, max - center);

  group->runtime->object_to_world = float4x4::identity();
  if (common_parent) {
    group->parent = common_parent;
    group->partype = PAROBJECT;
    copy_m4_m4(group->parentinv, math::invert(common_parent->object_to_world()).ptr());
  }
  BKE_object_apply_mat4(group, world.ptr(), false, false);
  group->runtime->object_to_world = world;

  for (Object *ob : roots) {
    parent_keep_world(ob, group, ob->object_to_world());
  }

  DEG_id_tag_update(&group->id, ID_RECALC_TRANSFORM);
  DEG_relations_tag_update(bmain);
  WM_event_add_notifier(C, NC_SCENE | ND_OB_SELECT, scene);
  WM_event_add_notifier(C, NC_OBJECT | ND_PARENT, nullptr);
  WM_event_add_notifier(C, NC_OBJECT | ND_TRANSFORM, nullptr);
  return OPERATOR_FINISHED;
}

void OBJECT_OT_group_box_make(wmOperatorType *ot)
{
  ot->name = "Group";
  ot->description = "Group the selected objects in a box, picked as one object until opened";
  ot->idname = "OBJECT_OT_group_box_make";

  ot->exec = group_box_make_exec;
  ot->poll = group_box_object_mode_poll;

  ot->flag = OPTYPE_REGISTER | OPTYPE_UNDO;
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Open
 * \{ */

static Object *group_box_to_open(bContext *C)
{
  Object *ob = CTX_data_active_object(C);
  if (ob == nullptr) {
    return nullptr;
  }
  Object *group = group_box_pick_redirect(ob);
  return (group_box_is(group) && !group_box_is_open(group)) ? group : nullptr;
}

static void group_box_open(bContext *C, Object *group)
{
  group_box_set_open(group, true);
  DEG_id_tag_update(&group->id, ID_RECALC_SYNC_TO_EVAL);
  WM_event_add_notifier(C, NC_OBJECT | ND_DRAW, group);
}

static wmOperatorStatus group_box_open_exec(bContext *C, wmOperator * /*op*/)
{
  Object *group = group_box_to_open(C);
  if (group == nullptr) {
    return OPERATOR_CANCELLED | OPERATOR_PASS_THROUGH;
  }
  group_box_open(C, group);
  return OPERATOR_FINISHED;
}

static wmOperatorStatus group_box_open_invoke(bContext *C, wmOperator *op, const wmEvent *event)
{
  Object *group = group_box_to_open(C);
  if (group == nullptr) {
    return OPERATOR_CANCELLED | OPERATOR_PASS_THROUGH;
  }
  group_box_open(C, group);
  if (RNA_boolean_get(op->ptr, "select")) {
    /* Pick the member under the cursor, now that the box is open. */
    PointerRNA ptr = WM_operator_properties_create("VIEW3D_OT_select");
    RNA_boolean_set(&ptr, "deselect_all", true);
    WM_operator_name_call(C, "VIEW3D_OT_select", wm::OpCallContext::InvokeDefault, &ptr, event);
    WM_operator_properties_free(&ptr);
  }
  return OPERATOR_FINISHED;
}

void OBJECT_OT_group_box_open(wmOperatorType *ot)
{
  ot->name = "Open Group";
  ot->description = "Open the group so its objects can be picked and edited one by one";
  ot->idname = "OBJECT_OT_group_box_open";

  ot->exec = group_box_open_exec;
  ot->invoke = group_box_open_invoke;
  ot->poll = group_box_object_mode_poll;

  ot->flag = OPTYPE_REGISTER | OPTYPE_UNDO;

  PropertyRNA *prop = RNA_def_boolean(
      ot->srna, "select", false, "Select", "Select the object under the cursor after opening");
  RNA_def_property_flag(prop, PROP_SKIP_SAVE);
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Close
 * \{ */

static bool group_box_any_open(const Main &bmain, const Scene *scene, ViewLayer *view_layer)
{
  BKE_view_layer_synced_ensure(bmain, scene, view_layer);
  for (Base &base : *BKE_view_layer_object_bases_get(view_layer)) {
    if (group_box_is_open(base.object)) {
      return true;
    }
  }
  return false;
}

static bool group_box_close_poll(bContext *C)
{
  return ED_operator_objectmode(C) &&
         group_box_any_open(*CTX_data_main(C), CTX_data_scene(C), CTX_data_view_layer(C));
}

static wmOperatorStatus group_box_close_exec(bContext *C, wmOperator * /*op*/)
{
  Main *bmain = CTX_data_main(C);
  Scene *scene = CTX_data_scene(C);
  ViewLayer *view_layer = CTX_data_view_layer(C);
  Depsgraph *depsgraph = CTX_data_ensure_evaluated_depsgraph(C);

  /* The innermost open group around the active object, or every open group. */
  Object *target = nullptr;
  for (Object *o = CTX_data_active_object(C); o; o = o->parent) {
    if (group_box_is_open(o)) {
      target = o;
      break;
    }
  }

  Vector<Object *> to_close;
  BKE_view_layer_synced_ensure(*bmain, scene, view_layer);
  for (Base &base : *BKE_view_layer_object_bases_get(view_layer)) {
    Object *ob = base.object;
    if (group_box_is_open(ob) &&
        (target == nullptr || ob == target || BKE_object_is_child_recursive(target, ob)))
    {
      to_close.append(ob);
    }
  }
  if (to_close.is_empty()) {
    return OPERATOR_CANCELLED | OPERATOR_PASS_THROUGH;
  }

  /* Innermost first, so outer boxes fit the refitted inner ones. */
  const auto depth = [](const Object *ob) {
    int count = 0;
    for (const Object *p = ob->parent; p; p = p->parent) {
      count++;
    }
    return count;
  };
  std::stable_sort(to_close.begin(), to_close.end(), [&](const Object *a, const Object *b) {
    return depth(a) > depth(b);
  });
  for (Object *group : to_close) {
    group_box_refit(*bmain, depsgraph, scene, view_layer, group);
    group_box_set_open(group, false);
  }

  /* Select what was closed, like leaving a group in other apps. */
  Object *select = target ? target : to_close.last();
  BKE_view_layer_base_deselect_all(*bmain, scene, view_layer);
  if (Base *base = BKE_view_layer_base_find(view_layer, select)) {
    base_select(base, BA_SELECT);
    base_activate(C, base);
  }

  DEG_relations_tag_update(bmain);
  WM_event_add_notifier(C, NC_SCENE | ND_OB_SELECT, scene);
  WM_event_add_notifier(C, NC_OBJECT | ND_TRANSFORM, nullptr);
  return OPERATOR_FINISHED;
}

void OBJECT_OT_group_box_close(wmOperatorType *ot)
{
  ot->name = "Close Group";
  ot->description = "Close the open group and fit its box to its objects";
  ot->idname = "OBJECT_OT_group_box_close";

  ot->exec = group_box_close_exec;
  ot->poll = group_box_close_poll;

  ot->flag = OPTYPE_REGISTER | OPTYPE_UNDO;
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Explode
 * \{ */

static bool group_box_explode_poll(bContext *C)
{
  if (!ED_operator_objectmode(C)) {
    return false;
  }
  bool found = false;
  CTX_DATA_BEGIN (C, Object *, ob, selected_editable_objects) {
    if (group_box_is(ob)) {
      found = true;
    }
  }
  CTX_DATA_END;
  return found;
}

static wmOperatorStatus group_box_explode_exec(bContext *C, wmOperator * /*op*/)
{
  Main *bmain = CTX_data_main(C);
  Scene *scene = CTX_data_scene(C);
  ViewLayer *view_layer = CTX_data_view_layer(C);
  CTX_data_ensure_evaluated_depsgraph(C);

  Vector<Object *> groups;
  CTX_DATA_BEGIN (C, Object *, ob, selected_editable_objects) {
    if (group_box_is(ob)) {
      groups.append(ob);
    }
  }
  CTX_DATA_END;
  if (groups.is_empty()) {
    return OPERATOR_CANCELLED;
  }

  Vector<Object *> freed_children;
  BKE_view_layer_synced_ensure(*bmain, scene, view_layer);
  for (Object *group : groups) {
    /* All children, also the ones in collections that are excluded from the view layer. */
    for (Object &child : bmain->objects) {
      if (child.parent == group) {
        Object *new_parent = group->parent;
        while (new_parent && groups.contains(new_parent)) {
          new_parent = new_parent->parent;
        }
        parent_keep_world(&child, new_parent, child_world_matrix(view_layer, &child, group));
        freed_children.append(&child);
      }
    }
  }

  BKE_view_layer_base_deselect_all(*bmain, scene, view_layer);
  for (Object *group : groups) {
    freed_children.remove_if([&](Object *ob) { return ob == group; });
    base_free_and_unlink(bmain, scene, group);
  }
  BKE_view_layer_synced_ensure(*bmain, scene, view_layer);
  for (Object *child : freed_children) {
    if (Base *base = BKE_view_layer_base_find(view_layer, child)) {
      base_select(base, BA_SELECT);
    }
  }

  DEG_relations_tag_update(bmain);
  WM_event_add_notifier(C, NC_SCENE | ND_OB_SELECT, scene);
  WM_event_add_notifier(C, NC_SCENE | ND_OB_ACTIVE, scene);
  WM_event_add_notifier(C, NC_OBJECT | ND_PARENT, nullptr);
  return OPERATOR_FINISHED;
}

void OBJECT_OT_group_box_explode(wmOperatorType *ot)
{
  ot->name = "Explode";
  ot->description = "Remove the selected groups, keeping their objects where they are";
  ot->idname = "OBJECT_OT_group_box_explode";

  ot->exec = group_box_explode_exec;
  ot->poll = group_box_explode_poll;

  ot->flag = OPTYPE_REGISTER | OPTYPE_UNDO;
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Set Origin
 * \{ */

enum {
  GROUP_ORIGIN_BOX_CENTER = 0,
  GROUP_ORIGIN_BOTTOM_CENTER = 1,
  GROUP_ORIGIN_CURSOR = 2,
};

static wmOperatorStatus group_box_origin_set_exec(bContext *C, wmOperator *op)
{
  Main *bmain = CTX_data_main(C);
  Scene *scene = CTX_data_scene(C);
  ViewLayer *view_layer = CTX_data_view_layer(C);
  Depsgraph *depsgraph = CTX_data_ensure_evaluated_depsgraph(C);
  const int type = RNA_enum_get(op->ptr, "type");

  Vector<Object *> groups;
  CTX_DATA_BEGIN (C, Object *, ob, selected_editable_objects) {
    if (group_box_is(ob)) {
      groups.append(ob);
    }
  }
  CTX_DATA_END;
  if (groups.is_empty()) {
    BKE_report(op->reports, RPT_WARNING, "Select a group");
    return OPERATOR_CANCELLED;
  }

  for (Object *group : groups) {
    group_box_refit(*bmain, depsgraph, scene, view_layer, group);
    float3 min, max;
    if (!BKE_object_group_box_bounds(group, min, max)) {
      continue;
    }
    float3 local = (min + max) * 0.5f;
    if (type == GROUP_ORIGIN_BOTTOM_CENTER) {
      local.z = min.z;
    }
    float3 origin = math::transform_point(group->object_to_world(), local);
    if (type == GROUP_ORIGIN_CURSOR) {
      origin = float3(scene->cursor.location);
    }
    group_box_origin_move(*bmain, group, origin);
  }

  WM_event_add_notifier(C, NC_OBJECT | ND_TRANSFORM, nullptr);
  return OPERATOR_FINISHED;
}

void OBJECT_OT_group_box_origin_set(wmOperatorType *ot)
{
  static const EnumPropertyItem types[] = {
      {GROUP_ORIGIN_BOX_CENTER, "BOX_CENTER", 0, "Box Center", "Origin in the middle of the box"},
      {GROUP_ORIGIN_BOTTOM_CENTER,
       "BOTTOM_CENTER",
       0,
       "Bottom Center",
       "Origin in the middle of the bottom of the box"},
      {GROUP_ORIGIN_CURSOR, "CURSOR", 0, "3D Cursor", "Origin at the 3D cursor"},
      {0, nullptr, 0, nullptr, nullptr},
  };

  ot->name = "Set Group Origin";
  ot->description = "Move the origin of the selected groups, keeping their objects in place";
  ot->idname = "OBJECT_OT_group_box_origin_set";

  ot->invoke = WM_menu_invoke;
  ot->exec = group_box_origin_set_exec;
  ot->poll = group_box_explode_poll;

  ot->flag = OPTYPE_REGISTER | OPTYPE_UNDO;

  ot->prop = RNA_def_enum(ot->srna, "type", types, GROUP_ORIGIN_BOX_CENTER, "Type", "");
}

/** \} */

}  // namespace blender::ed::object
