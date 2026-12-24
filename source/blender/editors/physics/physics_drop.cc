/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup editor_physics
 * \brief Physics drop: let objects fall onto the scene and settle.
 *
 * Both operators run a temporary Bullet world that lives only while the operator runs. The
 * scene's own rigid body world is not touched, nothing is cached or baked, and the result is
 * just the new object transforms (one undo step).
 *
 * - #OBJECT_OT_physics_drop: the selected objects fall onto everything else that is visible.
 * - #OBJECT_OT_physics_drop_spray: click and drag in the viewport to drop copies (linked
 *   duplicates) of the selected objects at the cursor.
 */

#include <fmt/format.h>

#include "MEM_guardedalloc.h"

#include "DNA_mesh_types.h"
#include "DNA_object_types.h"
#include "DNA_scene_types.h"
#include "DNA_screen_types.h"
#include "DNA_space_types.h"
#include "DNA_userdef_types.h"
#include "DNA_view3d_types.h"

#include "BLI_kdopbvh.hh"
#include "BLI_map.hh"
#include "BLI_math_geom_c.hh"
#include "BLI_math_matrix_c.hh"
#include "BLI_math_matrix.hh"
#include "BLI_math_rotation_c.hh"
#include "BLI_math_vector_c.hh"
#include "BLI_math_vector.hh"
#include "BLI_rand.hh"
#include "BLI_rect.hh"
#include "BLI_set.hh"
#include "BLI_time.hh"
#include "BLI_vector.hh"

#include "BLT_translation.hh"

#include "BKE_context.hh"
#include "BKE_layer.hh"
#include "BKE_mesh.hh"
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
#include "ED_screen.hh"
#include "ED_space_api.hh"
#include "ED_transform_snap_object_context.hh"
#include "ED_view3d.hh"

#include "GPU_immediate.hh"
#include "GPU_immediate_util.hh"
#include "GPU_state.hh"

#include "UI_resources.hh"

#ifdef WITH_BULLET
#  include "RBI_api.h"
#endif

#include "physics_intern.hh"

namespace blender {

/* -------------------------------------------------------------------- */
/** \name Settings
 * \{ */

enum eDropShape {
  DROP_SHAPE_CONVEX_HULL = 0,
  DROP_SHAPE_BOX = 1,
  DROP_SHAPE_SPHERE = 2,
};

static const EnumPropertyItem drop_shape_items[] = {
    {DROP_SHAPE_CONVEX_HULL,
     "CONVEX_HULL",
     ICON_MESH_ICOSPHERE,
     "Convex Hull",
     "Collide with the convex hull of the object (good for most props)"},
    {DROP_SHAPE_BOX, "BOX", ICON_MESH_CUBE, "Box", "Collide with the bounding box"},
    {DROP_SHAPE_SPHERE, "SPHERE", ICON_MESH_UVSPHERE, "Sphere", "Collide as a sphere (rolls)"},
    {0, nullptr, 0, nullptr, nullptr},
};

enum eDropRotation {
  DROP_ROTATION_KEEP = 0,
  DROP_ROTATION_YAW = 1,
  DROP_ROTATION_FULL = 2,
};

static const EnumPropertyItem drop_rotation_items[] = {
    {DROP_ROTATION_KEEP, "KEEP", 0, "Keep", "Copies start with the rotation of their source"},
    {DROP_ROTATION_YAW, "YAW", 0, "Random Turn", "Copies start turned randomly around Z"},
    {DROP_ROTATION_FULL, "FULL", 0, "Random", "Copies start at any rotation"},
    {0, nullptr, 0, nullptr, nullptr},
};

enum eDropMethod {
  DROP_METHOD_SPRAY = 0,
  DROP_METHOD_CLICK = 1,
};

static const EnumPropertyItem drop_method_items[] = {
    {DROP_METHOD_SPRAY,
     "SPRAY",
     ICON_BRUSH_DATA,
     "Spray",
     "Hold the mouse button to spray copies over the brush circle"},
    {DROP_METHOD_CLICK, "CLICK", ICON_RESTRICT_SELECT_OFF, "Click", "One copy per click"},
    {0, nullptr, 0, nullptr, nullptr},
};

static void physics_drop_common_props(wmOperatorType *ot)
{
  RNA_def_enum(ot->srna,
               "shape",
               drop_shape_items,
               DROP_SHAPE_CONVEX_HULL,
               "Shape",
               "Collision shape of the falling objects");
  RNA_def_float(ot->srna,
                "friction",
                0.6f,
                0.0f,
                FLT_MAX,
                "Friction",
                "How much the objects resist sliding",
                0.0f,
                1.0f);
  RNA_def_float(ot->srna,
                "bounciness",
                0.0f,
                0.0f,
                FLT_MAX,
                "Bounciness",
                "How much the objects bounce off surfaces",
                0.0f,
                1.0f);
  RNA_def_float(ot->srna,
                "time_limit",
                10.0f,
                0.1f,
                120.0f,
                "Time Limit",
                "Stop the simulation after this many seconds",
                0.5f,
                30.0f);
}

/** \} */

#ifdef WITH_BULLET

/* -------------------------------------------------------------------- */
/** \name Physics World
 * \{ */

/** Bullet works best with fixed sub-steps, small enough for thin surfaces. */
static constexpr float DROP_SUB_STEP = 1.0f / 240.0f;
/** Simulation step of the non-interactive (exec) drop. */
static constexpr float DROP_EXEC_STEP = 1.0f / 60.0f;
/** Hull input is sub-sampled to this many points, a hull never needs more. */
static constexpr int DROP_HULL_POINTS_MAX = 4096;
/** Velocities below these count as settled. */
static constexpr float DROP_SETTLE_LINEAR = 0.02f;
static constexpr float DROP_SETTLE_ANGULAR = 0.05f;
/** Simulated seconds all bodies have to stay settled before the drop ends by itself. */
static constexpr float DROP_SETTLE_TIME = 0.5f;

struct DropBody {
  /** Original object. */
  Object *ob = nullptr;
  rbCollisionShape *shape = nullptr;
  rbRigidBody *body = nullptr;
  /** Shape center in the object's scaled local space: the body sits there. */
  float3 center = float3(0.0f);
  float3 scale = float3(1.0f);
  /** True for copies made by the spray, they are removed again on cancel. */
  bool spawned = false;
  /** Fell past everything there is to land on. */
  bool lost = false;
  /** Radius around the shape center. */
  float radius = 0.0f;

  /* Transform before the drop, restored on cancel. */
  float3 orig_loc;
  float3 orig_rot;
  float4 orig_quat;
  float3 orig_rot_axis;
  float orig_rot_angle;
  float3 orig_scale;
};

/** Source object of the spray. */
struct DropTemplate {
  Object *ob = nullptr;
  /** Object space points of the evaluated geometry (unscaled, sub-sampled). */
  Vector<float3> points;
};

struct PhysicsDrop {
  rbDynamicsWorld *world = nullptr;
  rbCollisionShape *ground_shape = nullptr;
  rbRigidBody *ground_body = nullptr;
  /** Direction of the fall, and how far along it the ground goes. */
  float3 down = float3(0.0f, 0.0f, -1.0f);
  float ground_end = -FLT_MAX;
  Vector<DropBody> bodies;

  int shape_type = DROP_SHAPE_CONVEX_HULL;
  float friction = 0.6f;
  float bounciness = 0.0f;
  float time_limit = 10.0f;

  /** Simulated time, and how long all bodies have been settled. */
  float time = 0.0f;
  float settled_time = 0.0f;

  /* Modal state. */
  wmTimer *timer = nullptr;
  ScrArea *area = nullptr;
  ARegion *region = nullptr;

  /* Spray. */
  Vector<DropTemplate> templates;
  ed::transform::SnapObjectContext *snap_context = nullptr;
  RandomNumberGenerator rng;
  void *draw_handle = nullptr;
  int method = DROP_METHOD_SPRAY;
  bool spraying = false;
  float2 mval = float2(0.0f);
  float spray_accum = 0.0f;
  float lift = 0.0f;
  /** Brush radius in pixels. */
  float brush_size = 60.0f;
  float rate = 10.0f;
  int rotation = DROP_ROTATION_FULL;
  float random_scale = 0.0f;

  /* Brush resize (F key). */
  bool resizing = false;
  float resize_start_size = 0.0f;
  float resize_start_x = 0.0f;
};

static void drop_settings_from_op(PhysicsDrop &pd, wmOperator *op)
{
  pd.shape_type = RNA_enum_get(op->ptr, "shape");
  pd.friction = RNA_float_get(op->ptr, "friction");
  pd.bounciness = RNA_float_get(op->ptr, "bounciness");
  pd.time_limit = RNA_float_get(op->ptr, "time_limit");
}

static void drop_world_create(PhysicsDrop &pd, const Scene *scene)
{
  float3 gravity(0.0f, 0.0f, -9.81f);
  if (scene->physics_settings.flag & PHYS_GLOBAL_GRAVITY) {
    gravity = float3(scene->physics_settings.gravity);
  }
  if (math::length_squared(gravity) < 1e-6f) {
    gravity = float3(0.0f, 0.0f, -9.81f);
  }
  pd.down = math::normalize(gravity);
  pd.world = RB_dworld_new(gravity);
  RB_dworld_set_solver_iterations(pd.world, 10);
  RB_dworld_set_split_impulse(pd.world, true);
}

/** The object of \a map that \a ob is, or that it is parented to (at any level). */
template<typename T> static const T *drop_find_root(const Map<const Object *, T> &map, const Object *ob)
{
  for (; ob; ob = ob->parent) {
    if (const T *found = map.lookup_ptr(ob)) {
      return found;
    }
  }
  return nullptr;
}

/**
 * Merge every visible mesh (instances included) that is not dropped into one static triangle
 * mesh in world space. One shape keeps the broad-phase small, also for large scatters.
 */
static void drop_ground_create(PhysicsDrop &pd,
                               Depsgraph *depsgraph,
                               const Map<const Object *, int> &dropped)
{
  Vector<float3> positions;
  Vector<int3> tris;

  DEGObjectIterSettings deg_iter_settings = {nullptr};
  deg_iter_settings.depsgraph = depsgraph;
  deg_iter_settings.flags = DEG_ITER_OBJECT_FLAG_LINKED_DIRECTLY |
                            DEG_ITER_OBJECT_FLAG_LINKED_VIA_SET | DEG_ITER_OBJECT_FLAG_VISIBLE |
                            DEG_ITER_OBJECT_FLAG_DUPLI;
  DEG_OBJECT_ITER_BEGIN (&deg_iter_settings, ob_eval) {
    const bool is_dupli = data_.dupli_object_current != nullptr;
    const Object *owner = is_dupli ? DEG_get_original(data_.dupli_parent) :
                                     DEG_get_original(ob_eval);
    /* Children fall with their parent. */
    if (drop_find_root(dropped, owner)) {
      continue;
    }
    const Mesh *mesh = BKE_object_get_evaluated_mesh(ob_eval);
    if (mesh == nullptr || mesh->faces_num == 0) {
      continue;
    }
    const float4x4 &obmat = ob_eval->object_to_world();
    const int offset = int(positions.size());
    for (const float3 &co : mesh->vert_positions()) {
      positions.append(math::transform_point(obmat, co));
    }
    const Span<int> corner_verts = mesh->corner_verts();
    for (const int3 &tri : mesh->corner_tris()) {
      tris.append(int3(corner_verts[tri[0]] + offset,
                       corner_verts[tri[1]] + offset,
                       corner_verts[tri[2]] + offset));
    }
  }
  DEG_OBJECT_ITER_END;

  if (tris.is_empty()) {
    return;
  }

  for (const float3 &co : positions) {
    pd.ground_end = std::max(pd.ground_end, math::dot(co, pd.down));
  }

  rbMeshData *mesh_data = RB_trimesh_data_new(int(tris.size()), int(positions.size()));
  RB_trimesh_add_vertices(mesh_data,
                          reinterpret_cast<float *>(positions.data()),
                          int(positions.size()),
                          sizeof(float3));
  for (const int i : tris.index_range()) {
    RB_trimesh_add_triangle_indices(mesh_data, i, UNPACK3(tris[i]));
  }
  RB_trimesh_finish(mesh_data);

  pd.ground_shape = RB_shape_new_trimesh(mesh_data);
  RB_shape_set_margin(pd.ground_shape, 0.0f);

  const float3 zero(0.0f);
  const float4 unit_quat(1.0f, 0.0f, 0.0f, 0.0f);
  pd.ground_body = RB_body_new(pd.ground_shape, zero, unit_quat);
  RB_body_set_mass(pd.ground_body, 0.0f);
  RB_body_set_friction(pd.ground_body, pd.friction);
  RB_body_set_restitution(pd.ground_body, pd.bounciness);
  RB_dworld_add_body(pd.world, pd.ground_body, 1);
}

/**
 * Points that describe the shape of each object (for the hull and the bounds), in its own space:
 * its geometry, what it instances, and with \a children all that is parented to it.
 */
static Array<Vector<float3>> drop_objects_points(Depsgraph *depsgraph,
                                                 const Map<const Object *, int> &index_by_object,
                                                 const bool children)
{
  Array<Vector<float3>> points(index_by_object.size());
  Array<float4x4> local_from_world(index_by_object.size());
  for (const auto item : index_by_object.items()) {
    local_from_world[item.value] = math::invert(item.key->object_to_world());
  }

  DEGObjectIterSettings deg_iter_settings = {nullptr};
  deg_iter_settings.depsgraph = depsgraph;
  deg_iter_settings.flags = DEG_ITER_OBJECT_FLAG_LINKED_DIRECTLY |
                            DEG_ITER_OBJECT_FLAG_LINKED_VIA_SET | DEG_ITER_OBJECT_FLAG_VISIBLE |
                            DEG_ITER_OBJECT_FLAG_DUPLI;
  DEG_OBJECT_ITER_BEGIN (&deg_iter_settings, ob_eval) {
    const bool is_dupli = data_.dupli_object_current != nullptr;
    const Object *owner = is_dupli ? DEG_get_original(data_.dupli_parent) :
                                     DEG_get_original(ob_eval);
    const int *index = children ? drop_find_root(index_by_object, owner) :
                                  index_by_object.lookup_ptr(owner);
    if (index == nullptr) {
      continue;
    }
    Vector<float3> &result = points[*index];
    const float4x4 to_local = local_from_world[*index] * ob_eval->object_to_world();
    const Mesh *mesh = BKE_object_get_evaluated_mesh(ob_eval);
    /* Bounds are enough for the parts of something with very many of them. */
    if (mesh && mesh->verts_num > 0 && result.size() < DROP_HULL_POINTS_MAX * 16) {
      const Span<float3> positions = mesh->vert_positions();
      const int step = std::max(1, int(positions.size()) / DROP_HULL_POINTS_MAX);
      for (int i = 0; i < positions.size(); i += step) {
        result.append(math::transform_point(to_local, positions[i]));
      }
    }
    else if (const std::optional<Bounds<float3>> bounds = BKE_object_boundbox_get(ob_eval)) {
      for (int i = 0; i < 8; i++) {
        result.append(math::transform_point(to_local,
                                            float3((i & 1) ? bounds->max.x : bounds->min.x,
                                                   (i & 2) ? bounds->max.y : bounds->min.y,
                                                   (i & 4) ? bounds->max.z : bounds->min.z)));
      }
    }
  }
  DEG_OBJECT_ITER_END;

  for (Vector<float3> &all : points) {
    if (all.size() <= DROP_HULL_POINTS_MAX) {
      continue;
    }
    /* Always keep the outermost points. */
    int outermost[6] = {0, 0, 0, 0, 0, 0};
    for (const int i : all.index_range()) {
      for (int axis = 0; axis < 3; axis++) {
        if (all[i][axis] < all[outermost[axis]][axis]) {
          outermost[axis] = i;
        }
        if (all[i][axis] > all[outermost[axis + 3]][axis]) {
          outermost[axis + 3] = i;
        }
      }
    }
    Vector<float3> kept;
    for (const int i : outermost) {
      kept.append(all[i]);
    }
    const int step = int(all.size()) / DROP_HULL_POINTS_MAX + 1;
    for (int i = 0; i < all.size(); i += step) {
      kept.append(all[i]);
    }
    all = std::move(kept);
  }
  return points;
}

/**
 * Add a falling body for \a ob, which is placed at \a obmat.
 * \return false when the object has no shape to collide with.
 */
static bool drop_body_add(PhysicsDrop &pd,
                          Object *ob,
                          const Span<float3> points,
                          const float4x4 &obmat,
                          const bool spawned)
{
  if (points.is_empty()) {
    return false;
  }

  float3 loc, size;
  float rmat[3][3];
  float4 quat;
  mat4_to_loc_rot_size(loc, rmat, size, obmat.ptr());
  mat3_normalized_to_quat(quat, rmat);

  /* The scale goes into the shape, so the body itself is rigid. */
  Vector<float3> scaled(points.size());
  float3 min(FLT_MAX), max(-FLT_MAX);
  for (const int i : points.index_range()) {
    scaled[i] = points[i] * size;
    math::min_max(scaled[i], min, max);
  }
  const float3 center = math::midpoint(min, max);
  const float3 extent = math::max(max - min, float3(1e-4f));
  for (float3 &co : scaled) {
    co -= center;
  }
  const float margin = std::clamp(0.1f * math::reduce_min(extent), 0.001f, 0.04f);

  rbCollisionShape *shape = nullptr;
  switch (pd.shape_type) {
    case DROP_SHAPE_BOX:
      shape = RB_shape_new_box(extent.x * 0.5f, extent.y * 0.5f, extent.z * 0.5f);
      break;
    case DROP_SHAPE_SPHERE:
      shape = RB_shape_new_sphere(math::reduce_add(extent) / 6.0f);
      break;
    case DROP_SHAPE_CONVEX_HULL:
    default: {
      bool can_embed = true;
      shape = RB_shape_new_convex_hull(reinterpret_cast<const float *>(scaled.data()),
                                       sizeof(float3),
                                       int(scaled.size()),
                                       margin,
                                       &can_embed);
      break;
    }
  }
  RB_shape_set_margin(shape, margin);

  float3 body_loc = center;
  mul_qt_v3(quat, body_loc);
  body_loc += loc;

  DropBody db;
  db.ob = ob;
  db.shape = shape;
  db.center = center;
  db.scale = size;
  db.spawned = spawned;
  db.radius = math::length(extent) * 0.5f;
  db.orig_loc = float3(ob->loc);
  db.orig_rot = float3(ob->rot);
  db.orig_quat = float4(ob->quat);
  db.orig_rot_axis = float3(ob->rotAxis);
  db.orig_rot_angle = ob->rotAngle;
  db.orig_scale = float3(ob->scale);

  db.body = RB_body_new(shape, body_loc, quat);
  /* Mass from the volume, so big things push small things and not the other way round. */
  RB_body_set_mass(db.body, std::max(extent.x * extent.y * extent.z * 100.0f, 0.001f));
  RB_body_set_friction(db.body, pd.friction);
  RB_body_set_restitution(db.body, pd.bounciness);
  RB_body_set_damping(db.body, 0.04f, 0.1f);
  RB_body_set_sleep_thresh(db.body, DROP_SETTLE_LINEAR, DROP_SETTLE_ANGULAR);
  RB_dworld_add_body(pd.world, db.body, 1);

  pd.bodies.append(db);
  pd.settled_time = 0.0f;
  return true;
}

/** Write the simulated transform back to the object. */
static void drop_body_apply(const DropBody &db)
{
  float3 loc;
  float4 quat;
  RB_body_get_position(db.body, loc);
  RB_body_get_orientation(db.body, quat);

  float3 offset = db.center;
  mul_qt_v3(quat, offset);
  loc -= offset;

  float mat[4][4];
  loc_quat_size_to_mat4(mat, loc, quat, db.scale);
  BKE_object_apply_mat4(db.ob, mat, true, true);
  DEG_id_tag_update(&db.ob->id, ID_RECALC_TRANSFORM);
}

static void drop_body_restore(const DropBody &db)
{
  Object *ob = db.ob;
  copy_v3_v3(ob->loc, db.orig_loc);
  copy_v3_v3(ob->rot, db.orig_rot);
  copy_v4_v4(ob->quat, db.orig_quat);
  copy_v3_v3(ob->rotAxis, db.orig_rot_axis);
  ob->rotAngle = db.orig_rot_angle;
  copy_v3_v3(ob->scale, db.orig_scale);
  DEG_id_tag_update(&ob->id, ID_RECALC_TRANSFORM);
}

/** Step the world by \a dt seconds and write the transforms back. */
static void drop_step(PhysicsDrop &pd, const float dt)
{
  RB_dworld_step_simulation(pd.world, dt, int(dt / DROP_SUB_STEP) + 2, DROP_SUB_STEP);
  pd.time += dt;

  bool settled = true;
  for (DropBody &db : pd.bodies) {
    if (db.lost) {
      continue;
    }
    float3 position;
    RB_body_get_position(db.body, position);
    if (math::dot(position, pd.down) - db.radius > pd.ground_end) {
      /* Nothing below any more: it would fall forever. Copies are removed at the end. */
      db.lost = true;
      if (!db.spawned) {
        drop_body_restore(db);
      }
      continue;
    }
    float3 lin, ang;
    RB_body_get_linear_velocity(db.body, lin);
    RB_body_get_angular_velocity(db.body, ang);
    if (math::length(lin) > DROP_SETTLE_LINEAR || math::length(ang) > DROP_SETTLE_ANGULAR) {
      settled = false;
    }
    drop_body_apply(db);
  }
  pd.settled_time = settled ? pd.settled_time + dt : 0.0f;
}

static bool drop_is_done(const PhysicsDrop &pd)
{
  return pd.settled_time >= DROP_SETTLE_TIME || pd.time >= pd.time_limit;
}

static void drop_world_free(PhysicsDrop &pd)
{
  for (DropBody &db : pd.bodies) {
    RB_dworld_remove_body(pd.world, db.body);
    RB_body_delete(db.body);
    RB_shape_delete(db.shape);
  }
  pd.bodies.clear();
  if (pd.ground_body) {
    RB_dworld_remove_body(pd.world, pd.ground_body);
    RB_body_delete(pd.ground_body);
    RB_shape_delete(pd.ground_shape);
    pd.ground_body = nullptr;
    pd.ground_shape = nullptr;
  }
  if (pd.world) {
    RB_dworld_delete(pd.world);
    pd.world = nullptr;
  }
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Modal Helpers (shared by both operators)
 * \{ */

static void drop_exit(bContext *C, wmOperator *op)
{
  PhysicsDrop *pd = static_cast<PhysicsDrop *>(op->customdata);
  if (pd == nullptr) {
    return;
  }
  if (pd->timer) {
    WM_event_timer_remove(CTX_wm_manager(C), CTX_wm_window(C), pd->timer);
  }
  if (pd->snap_context) {
    ed::transform::snap_object_context_destroy(pd->snap_context);
  }
  if (pd->draw_handle) {
    ED_region_draw_cb_exit(pd->region->runtime->type, pd->draw_handle);
  }
  drop_world_free(*pd);
  ED_workspace_status_text(C, nullptr);
  if (pd->region) {
    ED_region_tag_redraw(pd->region);
  }
  MEM_delete(pd);
  op->customdata = nullptr;
}

/** Remove the copies made by the spray, all of them or only those that fell past everything. */
static void drop_remove_spawned(bContext *C, PhysicsDrop &pd, const bool only_lost)
{
  Main *bmain = CTX_data_main(C);
  Scene *scene = CTX_data_scene(C);
  Vector<Object *> objects;
  for (const DropBody &db : pd.bodies) {
    if (db.spawned && (db.lost || !only_lost)) {
      objects.append(db.ob);
    }
  }
  /* Free the bodies before the objects they point to. */
  drop_world_free(pd);
  if (objects.is_empty()) {
    return;
  }
  for (Object *ob : objects) {
    ed::object::base_free_and_unlink(bmain, scene, ob);
  }
  DEG_relations_tag_update(bmain);
  WM_event_add_notifier(C, NC_SCENE | ND_OB_ACTIVE, scene);
}

static void drop_cancel(bContext *C, wmOperator *op)
{
  PhysicsDrop *pd = static_cast<PhysicsDrop *>(op->customdata);
  if (pd) {
    for (const DropBody &db : pd->bodies) {
      if (!db.spawned) {
        drop_body_restore(db);
      }
    }
    drop_remove_spawned(C, *pd, false);
  }
  WM_event_add_notifier(C, NC_OBJECT | ND_TRANSFORM, nullptr);
  drop_exit(C, op);
}

static wmOperatorStatus drop_finish(bContext *C, wmOperator *op)
{
  if (PhysicsDrop *pd = static_cast<PhysicsDrop *>(op->customdata)) {
    int left = 0;
    for (const DropBody &db : pd->bodies) {
      left += db.lost && !db.spawned;
    }
    if (left > 0) {
      BKE_reportf(op->reports,
                  RPT_WARNING,
                  "%d object(s) with nothing below them stayed where they were",
                  left);
    }
    drop_remove_spawned(C, *pd, true);
  }
  drop_exit(C, op);
  WM_event_add_notifier(C, NC_OBJECT | ND_TRANSFORM, nullptr);
  return OPERATOR_FINISHED;
}

/**
 * The operator can be started from the sidebar, then the event region is not the viewport.
 * Find the main viewport region of the area.
 */
static bool drop_modal_begin(bContext *C, wmOperator *op, PhysicsDrop *pd)
{
  pd->area = CTX_wm_area(C);
  if (pd->area == nullptr || pd->area->spacetype != SPACE_VIEW3D) {
    BKE_report(op->reports, RPT_ERROR, "Run the physics drop from a 3D Viewport");
    return false;
  }
  pd->region = BKE_area_find_region_type(pd->area, RGN_TYPE_WINDOW);
  if (pd->region == nullptr) {
    return false;
  }
  pd->timer = WM_event_timer_add(CTX_wm_manager(C), CTX_wm_window(C), TIMER, 1.0 / 60.0);
  WM_event_add_modal_handler(C, op);
  return true;
}

static bool drop_event_is_navigation(const wmEvent *event)
{
  return ISMOUSE_WHEEL(event->type) || event->type == MIDDLEMOUSE ||
         ISNDOF(event->type) || ELEM(event->type, EVT_PAD0, EVT_PAD1, EVT_PAD3, EVT_PAD7);
}

static float drop_timer_delta(const PhysicsDrop &pd)
{
  /* Real time keeps the fall natural; clamp so a slow frame does not make a jump. */
  return std::clamp(float(pd.timer->time_delta), 1.0f / 240.0f, 1.0f / 20.0f);
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Drop Selected Operator
 * \{ */

/** Selected objects that should fall: children of dropped objects follow their parent. */
static Vector<Object *> drop_selected_objects(bContext *C)
{
  Set<const Object *> selected;
  CTX_DATA_BEGIN (C, Object *, ob, selected_editable_objects) {
    selected.add(ob);
  }
  CTX_DATA_END;

  Vector<Object *> objects;
  CTX_DATA_BEGIN (C, Object *, ob, selected_editable_objects) {
    bool parent_dropped = false;
    for (const Object *parent = ob->parent; parent; parent = parent->parent) {
      if (selected.contains(parent)) {
        parent_dropped = true;
        break;
      }
    }
    if (!parent_dropped) {
      objects.append(ob);
    }
  }
  CTX_DATA_END;
  return objects;
}

static PhysicsDrop *drop_selected_init(bContext *C, wmOperator *op)
{
  Depsgraph *depsgraph = CTX_data_ensure_evaluated_depsgraph(C);
  const Scene *scene = CTX_data_scene(C);

  const Vector<Object *> objects = drop_selected_objects(C);
  Map<const Object *, int> dropped;
  for (const int i : objects.index_range()) {
    dropped.add(objects[i], i);
  }
  const Array<Vector<float3>> points = drop_objects_points(depsgraph, dropped, true);

  PhysicsDrop *pd = MEM_new<PhysicsDrop>(__func__);
  drop_settings_from_op(*pd, op);
  drop_world_create(*pd, scene);
  drop_ground_create(*pd, depsgraph, dropped);

  for (const int i : objects.index_range()) {
    drop_body_add(*pd, objects[i], points[i], objects[i]->object_to_world(), false);
  }

  if (pd->bodies.is_empty() || pd->ground_body == nullptr) {
    BKE_report(op->reports,
               RPT_WARNING,
               pd->bodies.is_empty() ? "No selected object with geometry to drop" :
                                       "Nothing to land on");
    drop_world_free(*pd);
    MEM_delete(pd);
    return nullptr;
  }
  return pd;
}

static bool physics_drop_poll(bContext *C)
{
  return ED_operator_objectmode(C) && CTX_data_active_object(C) != nullptr;
}

static wmOperatorStatus physics_drop_exec(bContext *C, wmOperator *op)
{
  PhysicsDrop *pd = drop_selected_init(C, op);
  if (pd == nullptr) {
    return OPERATOR_CANCELLED;
  }
  while (!drop_is_done(*pd)) {
    drop_step(*pd, DROP_EXEC_STEP);
  }
  op->customdata = pd;
  return drop_finish(C, op);
}

static void physics_drop_status(bContext *C)
{
  WorkspaceStatus status(C);
  status.item(IFACE_("Confirm"), ICON_EVENT_RETURN, ICON_MOUSE_LMB);
  status.item(IFACE_("Cancel"), ICON_EVENT_ESC, ICON_MOUSE_RMB);
}

static wmOperatorStatus physics_drop_invoke(bContext *C, wmOperator *op, const wmEvent * /*event*/)
{
  PhysicsDrop *pd = drop_selected_init(C, op);
  if (pd == nullptr) {
    return OPERATOR_CANCELLED;
  }
  op->customdata = pd;
  if (!drop_modal_begin(C, op, pd)) {
    drop_cancel(C, op);
    return OPERATOR_CANCELLED;
  }
  physics_drop_status(C);
  return OPERATOR_RUNNING_MODAL;
}

static wmOperatorStatus physics_drop_modal(bContext *C, wmOperator *op, const wmEvent *event)
{
  PhysicsDrop *pd = static_cast<PhysicsDrop *>(op->customdata);

  if (event->type == TIMER && event->customdata == pd->timer) {
    drop_step(*pd, drop_timer_delta(*pd));
    WM_event_add_notifier(C, NC_OBJECT | ND_TRANSFORM, nullptr);
    if (drop_is_done(*pd)) {
      return drop_finish(C, op);
    }
    return OPERATOR_RUNNING_MODAL;
  }
  if (drop_event_is_navigation(event)) {
    return OPERATOR_PASS_THROUGH;
  }
  if (event->val == KM_PRESS) {
    if (ELEM(event->type, EVT_RETKEY, EVT_PADENTER, EVT_SPACEKEY, LEFTMOUSE)) {
      return drop_finish(C, op);
    }
    if (ELEM(event->type, EVT_ESCKEY, RIGHTMOUSE)) {
      drop_cancel(C, op);
      return OPERATOR_CANCELLED;
    }
  }
  return OPERATOR_RUNNING_MODAL;
}

static void physics_drop_cancel(bContext *C, wmOperator *op)
{
  drop_cancel(C, op);
}

#endif /* WITH_BULLET */

void OBJECT_OT_physics_drop(wmOperatorType *ot)
{
  ot->name = "Drop Selected";
  ot->idname = "OBJECT_OT_physics_drop";
  ot->description =
      "Let the selected objects fall with physics until they rest on the surfaces below";

#ifdef WITH_BULLET
  ot->invoke = physics_drop_invoke;
  ot->exec = physics_drop_exec;
  ot->modal = physics_drop_modal;
  ot->cancel = physics_drop_cancel;
  ot->poll = physics_drop_poll;
#endif

  ot->flag = OPTYPE_REGISTER | OPTYPE_UNDO | OPTYPE_BLOCKING;

  physics_drop_common_props(ot);
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Spray Copies Operator
 * \{ */

#ifdef WITH_BULLET

/** Surface under \a mval; falls back to the ground plane (Z = 0). */
static bool drop_spray_hit(
    bContext *C, PhysicsDrop &pd, const float2 &mval, float3 &r_loc, float3 &r_normal)
{
  Depsgraph *depsgraph = CTX_data_ensure_evaluated_depsgraph(C);
  const View3D *v3d = reinterpret_cast<const View3D *>(pd.area->spacedata.first());

  float3 ray_start, ray_dir;
  if (!ED_view3d_win_to_ray_clipped(depsgraph, pd.region, v3d, mval, ray_start, ray_dir, true)) {
    return false;
  }

  ed::transform::SnapObjectParams params = {};
  params.snap_target_select = SCE_SNAP_TARGET_ALL;
  params.edit_mode_type = ed::transform::SNAP_GEOM_FINAL;
  params.occlusion_test = ed::transform::SNAP_OCCLUSION_ALWAYS;
  float ray_depth = BVH_RAYCAST_DIST_MAX;
  if (ed::transform::snap_object_project_ray(pd.snap_context,
                                             depsgraph,
                                             v3d,
                                             &params,
                                             ray_start,
                                             ray_dir,
                                             &ray_depth,
                                             r_loc,
                                             r_normal))
  {
    /* Always place on the side facing the view. */
    if (math::dot(r_normal, ray_dir) > 0.0f) {
      r_normal = -r_normal;
    }
    return true;
  }

  const float4 ground_plane(0.0f, 0.0f, 1.0f, 0.0f);
  float lambda;
  if (isect_ray_plane_v3(ray_start, ray_dir, ground_plane, &lambda, true) && lambda > 0.0f) {
    r_loc = ray_start + ray_dir * lambda;
    r_normal = float3(0.0f, 0.0f, 1.0f);
    return true;
  }
  return false;
}

/**
 * Place one copy of a random source object on the surface under \a mval: its lowest point
 * (along the surface normal) touches the surface, then physics lets it settle.
 * \param check_spacing: Skip the copy when it would start inside an earlier one.
 */
static bool drop_spray_spawn_at(bContext *C,
                                PhysicsDrop &pd,
                                const float2 &mval,
                                const bool check_spacing)
{
  float3 hit, normal;
  if (!drop_spray_hit(C, pd, mval, hit, normal)) {
    return false;
  }

  const DropTemplate &tmpl = pd.templates[pd.rng.get_int32(int(pd.templates.size()))];

  /* Start transform: the source's rotation and scale, randomized. */
  float3 src_loc, src_size;
  float src_rmat[3][3];
  float4 quat;
  mat4_to_loc_rot_size(src_loc, src_rmat, src_size, tmpl.ob->object_to_world().ptr());
  mat3_normalized_to_quat(quat, src_rmat);

  if (pd.rotation == DROP_ROTATION_YAW) {
    float4 yaw;
    axis_angle_to_quat(yaw, normal, pd.rng.get_float() * float(M_PI * 2.0));
    mul_qt_qtqt(quat, yaw, quat);
  }
  else if (pd.rotation == DROP_ROTATION_FULL) {
    float4 turn;
    axis_angle_to_quat(turn, pd.rng.get_unit_float3(), pd.rng.get_float() * float(M_PI * 2.0));
    mul_qt_qtqt(quat, turn, quat);
  }
  const float size_factor = std::max(
      1.0f + pd.random_scale * (pd.rng.get_float() * 2.0f - 1.0f), 0.01f);
  const float3 size = src_size * size_factor;

  /* Lowest point along the normal and the center, of the rotated and scaled shape. */
  float lowest = FLT_MAX;
  float3 min(FLT_MAX), max(-FLT_MAX);
  for (const float3 &co : tmpl.points) {
    float3 p = co * size;
    mul_qt_v3(quat, p);
    lowest = std::min(lowest, math::dot(p, normal));
    math::min_max(p, min, max);
  }
  const float3 center = math::midpoint(min, max);
  const float body_radius = math::length(max - min) * 0.5f;

  const float gap = 0.002f + pd.lift;
  const float3 loc = hit + normal * (gap - lowest);

  if (check_spacing) {
    const float3 new_center = loc + center;
    for (const DropBody &db : pd.bodies) {
      if (!db.spawned) {
        continue;
      }
      float3 other;
      RB_body_get_position(db.body, other);
      if (math::distance(other, new_center) < body_radius * 0.9f) {
        return false;
      }
    }
  }

  Main *bmain = CTX_data_main(C);
  Scene *scene = CTX_data_scene(C);
  ViewLayer *view_layer = CTX_data_view_layer(C);
  BKE_view_layer_synced_ensure(*bmain, scene, view_layer);
  Base *base = BKE_view_layer_base_find(view_layer, tmpl.ob);
  if (base == nullptr) {
    return false;
  }

  float mat[4][4];
  loc_quat_size_to_mat4(mat, loc, quat, size);

  Base *new_base = ed::object::add_duplicate(bmain, scene, view_layer, base, eDupli_ID_Flags(0));
  if (new_base == nullptr) {
    return false;
  }
  Object *ob = new_base->object;
  BKE_object_apply_mat4(ob, mat, false, true);
  DEG_id_tag_update(&ob->id, ID_RECALC_TRANSFORM);
  DEG_relations_tag_update(bmain);

  /* Use the requested matrix: the object's own is evaluated later. */
  drop_body_add(pd, ob, tmpl.points, float4x4(mat), true);
  return true;
}

/** One copy somewhere in the brush circle. A few tries in case a spot is taken. */
static void drop_spray_spawn(bContext *C, PhysicsDrop &pd)
{
  for (int attempt = 0; attempt < 6; attempt++) {
    const float angle = pd.rng.get_float() * float(M_PI * 2.0);
    const float dist = pd.brush_size * std::sqrt(pd.rng.get_float());
    const float2 mval = pd.mval + float2(std::cos(angle), std::sin(angle)) * dist;
    if (drop_spray_spawn_at(C, pd, mval, true)) {
      return;
    }
  }
}

static float drop_brush_draw_size(const PhysicsDrop &pd)
{
  return pd.method == DROP_METHOD_SPRAY ? pd.brush_size : 6.0f;
}

static void drop_spray_draw(const bContext * /*C*/, ARegion * /*region*/, void *arg)
{
  const PhysicsDrop &pd = *static_cast<const PhysicsDrop *>(arg);
  const float radius = drop_brush_draw_size(pd);

  GPUVertFormat *format = immVertexFormat();
  const uint pos = GPU_vertformat_attr_add(format, "pos", gpu::VertAttrType::SFLOAT_32_32);
  immBindBuiltinProgram(GPU_SHADER_3D_UNIFORM_COLOR);
  GPU_blend(GPU_BLEND_ALPHA);
  GPU_line_smooth(true);

  /* Dark outline under a light line, readable on any background. */
  immUniformColor4f(0.0f, 0.0f, 0.0f, 0.5f);
  imm_draw_circle_wire_2d(pos, pd.mval.x, pd.mval.y, radius + 1.0f, 64);
  immUniformColor4f(1.0f, 1.0f, 1.0f, pd.spraying ? 1.0f : 0.8f);
  imm_draw_circle_wire_2d(pos, pd.mval.x, pd.mval.y, radius, 64);
  if (pd.method == DROP_METHOD_SPRAY) {
    imm_draw_circle_wire_2d(pos, pd.mval.x, pd.mval.y, 2.0f, 12);
  }

  GPU_line_smooth(false);
  GPU_blend(GPU_BLEND_NONE);
  immUnbindProgram();
}

static void physics_drop_spray_status(bContext *C, const PhysicsDrop &pd)
{
  WorkspaceStatus status(C);
  if (pd.resizing) {
    status.item(IFACE_("Confirm Size"), ICON_MOUSE_LMB, ICON_EVENT_F);
    status.item(IFACE_("Cancel Size"), ICON_EVENT_ESC, ICON_MOUSE_RMB);
    return;
  }
  status.item(pd.method == DROP_METHOD_SPRAY ? IFACE_("Spray") : IFACE_("Place"),
              ICON_MOUSE_LMB);
  status.item(pd.method == DROP_METHOD_SPRAY ? IFACE_("Switch to Click") :
                                               IFACE_("Switch to Spray"),
              ICON_EVENT_TAB);
  if (pd.method == DROP_METHOD_SPRAY) {
    status.item(IFACE_("Brush Size"), ICON_EVENT_F);
    status.item(IFACE_("Brush Size"), ICON_EVENT_CTRL, ICON_MOUSE_MMB_SCROLL);
  }
  status.item(IFACE_("Confirm"), ICON_EVENT_RETURN);
  status.item(IFACE_("Cancel"), ICON_EVENT_ESC, ICON_MOUSE_RMB);
  int spawned = 0;
  for (const DropBody &db : pd.bodies) {
    spawned += db.spawned;
  }
  status.item(fmt::format("{}: {}", IFACE_("Copies"), spawned), ICON_NONE);
}

/** Keep brush size and method for the next time (the panel reads the scene settings). */
static void drop_spray_store_settings(bContext *C, wmOperator *op, const PhysicsDrop &pd)
{
  RNA_float_set(op->ptr, "brush_size", pd.brush_size);
  RNA_enum_set(op->ptr, "method", pd.method);

  Scene *scene = CTX_data_scene(C);
  PointerRNA scene_ptr = RNA_id_pointer_create(&scene->id);
  if (RNA_struct_find_property(&scene_ptr, "physics_drop") == nullptr) {
    return;
  }
  PointerRNA settings = RNA_pointer_get(&scene_ptr, "physics_drop");
  if (settings.data == nullptr) {
    return;
  }
  if (RNA_struct_find_property(&settings, "brush_size")) {
    RNA_float_set(&settings, "brush_size", pd.brush_size);
  }
  if (RNA_struct_find_property(&settings, "method")) {
    RNA_enum_set(&settings, "method", pd.method);
  }
}

static bool physics_drop_spray_poll(bContext *C)
{
  return ED_operator_objectmode(C) && CTX_wm_area(C) &&
         CTX_wm_area(C)->spacetype == SPACE_VIEW3D && CTX_data_active_object(C) != nullptr;
}

static wmOperatorStatus physics_drop_spray_invoke(bContext *C,
                                                  wmOperator *op,
                                                  const wmEvent *event)
{
  Depsgraph *depsgraph = CTX_data_ensure_evaluated_depsgraph(C);
  const Scene *scene = CTX_data_scene(C);

  PhysicsDrop *pd = MEM_new<PhysicsDrop>(__func__);
  drop_settings_from_op(*pd, op);
  pd->method = RNA_enum_get(op->ptr, "method");
  pd->lift = RNA_float_get(op->ptr, "lift");
  pd->brush_size = RNA_float_get(op->ptr, "brush_size");
  pd->rate = RNA_float_get(op->ptr, "rate");
  pd->rotation = RNA_enum_get(op->ptr, "rotation");
  pd->random_scale = RNA_float_get(op->ptr, "random_scale");
  pd->rng.seed(uint32_t(BLI_time_now_seconds() * 1000.0));

  Vector<Object *> sources;
  Map<const Object *, int> source_index;
  CTX_DATA_BEGIN (C, Object *, ob, selected_editable_objects) {
    if (source_index.add(ob, int(sources.size()))) {
      sources.append(ob);
    }
  }
  CTX_DATA_END;
  /* The copies are made without the children. */
  Array<Vector<float3>> source_points = drop_objects_points(depsgraph, source_index, false);
  for (const int i : sources.index_range()) {
    if (!source_points[i].is_empty()) {
      pd->templates.append({sources[i], std::move(source_points[i])});
    }
  }
  if (pd->templates.is_empty()) {
    BKE_report(op->reports, RPT_WARNING, "Select the objects to spray (with geometry)");
    MEM_delete(pd);
    return OPERATOR_CANCELLED;
  }

  /* The sources stay where they are and are part of the ground. */
  drop_world_create(*pd, scene);
  drop_ground_create(*pd, depsgraph, {});
  pd->snap_context = ed::transform::snap_object_context_create();

  op->customdata = pd;
  if (!drop_modal_begin(C, op, pd)) {
    drop_cancel(C, op);
    return OPERATOR_CANCELLED;
  }
  pd->mval = float2(event->xy[0] - pd->region->winrct.xmin,
                    event->xy[1] - pd->region->winrct.ymin);
  pd->draw_handle = ED_region_draw_cb_activate(
      pd->region->runtime->type, drop_spray_draw, pd, REGION_DRAW_POST_PIXEL);
  ED_region_tag_redraw(pd->region);
  physics_drop_spray_status(C, *pd);
  return OPERATOR_RUNNING_MODAL;
}

/** Brush resize with the F key: horizontal mouse movement changes the size. */
static wmOperatorStatus drop_spray_modal_resize(bContext *C,
                                                PhysicsDrop &pd,
                                                const wmEvent *event)
{
  if (ISMOUSE_MOTION(event->type)) {
    const float x = float(event->xy[0] - pd.region->winrct.xmin);
    pd.brush_size = std::clamp(pd.resize_start_size + (x - pd.resize_start_x), 2.0f, 2000.0f);
  }
  else if (event->val == KM_PRESS) {
    if (ELEM(event->type, LEFTMOUSE, EVT_FKEY, EVT_RETKEY, EVT_PADENTER, EVT_SPACEKEY)) {
      pd.resizing = false;
    }
    else if (ELEM(event->type, EVT_ESCKEY, RIGHTMOUSE)) {
      pd.brush_size = pd.resize_start_size;
      pd.resizing = false;
    }
  }
  ED_region_tag_redraw(pd.region);
  physics_drop_spray_status(C, pd);
  return OPERATOR_RUNNING_MODAL;
}

static wmOperatorStatus physics_drop_spray_modal(bContext *C,
                                                 wmOperator *op,
                                                 const wmEvent *event)
{
  PhysicsDrop *pd = static_cast<PhysicsDrop *>(op->customdata);

  if (event->type == TIMER && event->customdata == pd->timer) {
    const float dt = drop_timer_delta(*pd);
    if (pd->spraying) {
      pd->spray_accum += dt * pd->rate;
      while (pd->spray_accum >= 1.0f) {
        drop_spray_spawn(C, *pd);
        pd->spray_accum -= 1.0f;
      }
      physics_drop_spray_status(C, *pd);
    }
    if (!pd->bodies.is_empty()) {
      drop_step(*pd, dt);
      WM_event_add_notifier(C, NC_OBJECT | ND_TRANSFORM, nullptr);
    }
    return OPERATOR_RUNNING_MODAL;
  }

  if (pd->resizing) {
    return drop_spray_modal_resize(C, *pd, event);
  }

  if (ISMOUSE_MOTION(event->type)) {
    pd->mval = float2(event->xy[0] - pd->region->winrct.xmin,
                      event->xy[1] - pd->region->winrct.ymin);
    ED_region_tag_redraw(pd->region);
    return OPERATOR_RUNNING_MODAL;
  }

  /* Ctrl + wheel and the bracket keys change the brush size, like the paint brushes. */
  const bool size_up = (event->type == WHEELUPMOUSE && (event->modifier & KM_CTRL)) ||
                       (event->type == EVT_RIGHTBRACKETKEY && event->val == KM_PRESS);
  const bool size_down = (event->type == WHEELDOWNMOUSE && (event->modifier & KM_CTRL)) ||
                         (event->type == EVT_LEFTBRACKETKEY && event->val == KM_PRESS);
  if (size_up || size_down) {
    pd->brush_size = std::clamp(pd->brush_size * (size_up ? 1.15f : 1.0f / 1.15f), 2.0f, 2000.0f);
    ED_region_tag_redraw(pd->region);
    return OPERATOR_RUNNING_MODAL;
  }

  if (drop_event_is_navigation(event)) {
    return OPERATOR_PASS_THROUGH;
  }

  if (event->type == LEFTMOUSE) {
    if (event->val == KM_PRESS) {
      /* Ignore clicks outside the viewport (sidebar, header). */
      if (!BLI_rcti_isect_pt_v(&pd->region->winrct, event->xy)) {
        return OPERATOR_RUNNING_MODAL;
      }
      if (pd->method == DROP_METHOD_CLICK) {
        drop_spray_spawn_at(C, *pd, pd->mval, false);
      }
      else {
        pd->spraying = true;
        pd->spray_accum = 0.0f;
        drop_spray_spawn(C, *pd);
      }
      ED_region_tag_redraw(pd->region);
      physics_drop_spray_status(C, *pd);
    }
    else if (event->val == KM_RELEASE) {
      pd->spraying = false;
      ED_region_tag_redraw(pd->region);
    }
    return OPERATOR_RUNNING_MODAL;
  }

  if (event->val == KM_PRESS) {
    switch (event->type) {
      case EVT_TABKEY:
        pd->method = pd->method == DROP_METHOD_SPRAY ? DROP_METHOD_CLICK : DROP_METHOD_SPRAY;
        pd->spraying = false;
        ED_region_tag_redraw(pd->region);
        physics_drop_spray_status(C, *pd);
        return OPERATOR_RUNNING_MODAL;
      case EVT_FKEY:
        if (pd->method == DROP_METHOD_SPRAY) {
          pd->resizing = true;
          pd->spraying = false;
          pd->resize_start_size = pd->brush_size;
          pd->resize_start_x = pd->mval.x;
          physics_drop_spray_status(C, *pd);
        }
        return OPERATOR_RUNNING_MODAL;
      case EVT_RETKEY:
      case EVT_PADENTER:
      case EVT_SPACEKEY:
        drop_spray_store_settings(C, op, *pd);
        return drop_finish(C, op);
      case EVT_ESCKEY:
      case RIGHTMOUSE:
        drop_spray_store_settings(C, op, *pd);
        drop_cancel(C, op);
        return OPERATOR_CANCELLED;
      default:
        break;
    }
  }
  return OPERATOR_RUNNING_MODAL;
}

#endif /* WITH_BULLET */

void OBJECT_OT_physics_drop_spray(wmOperatorType *ot)
{
  ot->name = "Spray Copies";
  ot->idname = "OBJECT_OT_physics_drop_spray";
  ot->description =
      "Spray copies of the selected objects onto the surface under the brush (or place one per "
      "click), they settle with physics";

#ifdef WITH_BULLET
  ot->invoke = physics_drop_spray_invoke;
  ot->modal = physics_drop_spray_modal;
  ot->cancel = physics_drop_cancel;
  ot->poll = physics_drop_spray_poll;
#endif

  ot->flag = OPTYPE_UNDO | OPTYPE_BLOCKING;

  physics_drop_common_props(ot);
  RNA_def_enum(ot->srna,
               "method",
               drop_method_items,
               DROP_METHOD_SPRAY,
               "Method",
               "Spray copies over the brush, or place one per click (Tab switches)");
  RNA_def_float(ot->srna,
                "brush_size",
                60.0f,
                2.0f,
                2000.0f,
                "Brush Size",
                "Radius of the spray brush in pixels (F, Ctrl Wheel or [ ] change it)",
                5.0f,
                500.0f);
  RNA_def_float_distance(ot->srna,
                         "lift",
                         0.0f,
                         0.0f,
                         FLT_MAX,
                         "Lift",
                         "Start the copies this far above the surface, 0 places them on it",
                         0.0f,
                         2.0f);
  RNA_def_float(ot->srna,
                "rate",
                10.0f,
                0.1f,
                200.0f,
                "Rate",
                "Copies per second while the mouse button is held",
                1.0f,
                50.0f);
  RNA_def_enum(ot->srna,
               "rotation",
               drop_rotation_items,
               DROP_ROTATION_FULL,
               "Rotation",
               "Start rotation of the copies");
  RNA_def_float_factor(ot->srna,
                       "random_scale",
                       0.0f,
                       0.0f,
                       0.9f,
                       "Random Scale",
                       "Vary the size of the copies by up to this fraction",
                       0.0f,
                       0.9f);
}

/** \} */

}  // namespace blender
