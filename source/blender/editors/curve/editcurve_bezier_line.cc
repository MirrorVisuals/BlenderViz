/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup edcurve
 *
 * BlenderViz: Bezier Line, draw a spline directly, as the 3ds Bezier Line tool.
 *
 * Points are placed with the same snapping cursor as the Add tools (the grid on the surface or
 * the placement plane, the scene's snap settings, Ctrl to toggle snapping), so placing a point
 * costs no more than moving the Add tool. Segments are straight. The finished spline is turned
 * into a curve object with the Bezier Line settings (origin, alignment to the surface object,
 * parenting...) by `bezier_line_make_object` (`editcurve_bezier_object.cc`).
 */

#include <string>

#include "MEM_guardedalloc.h"

#include "BLI_kdopbvh.hh"
#include "BLI_math_vector_c.hh"
#include "BLI_math_vector.hh"
#include "BLI_math_vector_types.hh"
#include "BLI_vector.hh"

#include "BLT_translation.hh"

#include "BKE_context.hh"
#include "BKE_lib_id.hh"
#include "BKE_report.hh"
#include "BKE_screen.hh"
#include "BKE_wm_runtime.hh"

#include "DEG_depsgraph.hh"
#include "DEG_depsgraph_query.hh"

#include "DNA_object_types.h"
#include "DNA_scene_types.h"
#include "DNA_screen_types.h"
#include "DNA_userdef_types.h"

#include "WM_api.hh"
#include "WM_types.hh"

#include "ED_screen.hh"
#include "ED_undo.hh"
#include "ED_space_api.hh"
#include "ED_transform_snap_object_context.hh"
#include "ED_view3d.hh"

#include "GPU_immediate.hh"
#include "GPU_state.hh"

#include "RNA_access.hh"
#include "RNA_define.hh"

#include "UI_interface_icons.hh"
#include "UI_resources.hh"

#include "curve_intern.hh"
#include "editcurve_bezier.hh"

namespace blender {

/** Clicking within this many pixels of the first point closes the spline. */
#define BEZIER_LINE_CLOSE_RADIUS_PX 12.0f
/** Points closer than this (in world units) are the same point. */
#define BEZIER_LINE_SAME_POINT 1e-5f

struct BezierLinePoint {
  float3 co;
  /** Name of the object the point was placed on, empty in empty space. */
  std::string object;
  float3 normal;
  bool has_normal;
  /** The way Surface Offset lifts the point, zero in empty space. */
  float3 lift;
};

struct BezierLineData {
  ARegion *region;
  void *draw_handle;
  V3DSnapCursorState *snap_state;

  Vector<BezierLinePoint> points;
  /** Where the next point goes (the snapping cursor). */
  float3 cursor;
  /** The next point would land on the first point. */
  bool near_first;
  /** ... and there are enough points: a click closes the spline. */
  bool hover_first;
  bool from_tool;
  /** Shift is held: the next segment is straight along an axis. */
  bool straight;
};

/** Shift: the segment from the last point goes straight along the nearer of the placement plane's
 * two directions (not its normal: the cursor may be on another surface than the last point), as the
 * line tools of other DCCs do. */
static float3 bezier_line_straight(const float3 &from,
                                   const float3 &to,
                                   const float omat[3][3],
                                   const int plane_axis)
{
  const float3 d = to - from;
  int best = -1;
  float best_len = 0.0f;
  for (int i = 0; i < 3; i++) {
    if (i == plane_axis) {
      continue;
    }
    float3 axis = float3(omat[i]);
    if (normalize_v3(axis) == 0.0f) {
      continue;
    }
    const float len = dot_v3v3(d, axis);
    if (best < 0 || fabsf(len) > fabsf(best_len)) {
      best = i;
      best_len = len;
    }
  }
  if (best < 0) {
    return to;
  }
  float3 axis = float3(omat[best]);
  normalize_v3(axis);
  return from + axis * best_len;
}

static void bezier_line_cursor_update(bContext *C, BezierLineData *mld, const int2 &mval)
{
  ED_view3d_cursor_snap_data_update(mld->snap_state, C, mld->region, mval);
  const V3DSnapCursorData *snap_data = ED_view3d_cursor_snap_data_get();
  mld->cursor = float3(snap_data->loc);
  const wmWindow *win = CTX_wm_window(C);
  const wmEvent *eventstate = win ? win->runtime->eventstate : nullptr;
  mld->straight = eventstate && (eventstate->modifier & KM_SHIFT) && !mld->points.is_empty();
  if (mld->straight) {
    mld->cursor = bezier_line_straight(mld->points.last().co,
                                       mld->cursor,
                                       snap_data->plane_omat,
                                       CTX_data_scene(C)->toolsettings->plane_axis);
  }

  /* Over the first point: the mouse, or with Shift the point the straight segment ends at (it may
   * line up exactly with the first point), or a snap that lands on it. */
  mld->near_first = false;
  if (!mld->points.is_empty()) {
    float2 first_px, at_px = float2(mval);
    if (mld->straight) {
      ED_view3d_project_float_global(mld->region, mld->cursor, at_px, V3D_PROJ_TEST_NOP);
    }
    if (ED_view3d_project_float_global(
            mld->region, mld->points.first().co, first_px, V3D_PROJ_TEST_NOP) == V3D_PROJ_RET_OK)
    {
      const float radius = BEZIER_LINE_CLOSE_RADIUS_PX * UI_SCALE_FAC;
      mld->near_first = len_squared_v2v2(first_px, at_px) <= radius * radius;
    }
    if (math::distance(mld->cursor, mld->points.first().co) < BEZIER_LINE_SAME_POINT) {
      mld->near_first = true;
    }
  }
  mld->hover_first = mld->near_first && mld->points.size() >= 3;
}

/** The object under the mouse and its surface normal, to place the spline in its space. */
static void bezier_line_point_surface(bContext *C,
                                  BezierLineData *mld,
                                  const int2 &mval,
                                  BezierLinePoint &r_point)
{
  r_point.object.clear();
  r_point.has_normal = false;

  Depsgraph *depsgraph = CTX_data_ensure_evaluated_depsgraph(C);
  View3D *v3d = CTX_wm_view3d(C);
  Scene *scene = CTX_data_scene(C);
  float ray_start[3], ray_normal[3];
  if (!ED_view3d_win_to_ray_clipped(
          depsgraph, mld->region, v3d, float2(mval), ray_start, ray_normal, true))
  {
    return;
  }

  ed::transform::SnapObjectContext *sctx = ED_view3d_cursor_snap_context_ensure(scene);
  ed::transform::SnapObjectParams params{};
  params.snap_target_select = SCE_SNAP_TARGET_ALL;
  params.edit_mode_type = ed::transform::SNAP_GEOM_FINAL;
  params.occlusion_test = ed::transform::SNAP_OCCLUSION_AS_SEEM;

  float ray_depth = BVH_RAYCAST_DIST_MAX;
  float loc[3], nor[3], obmat[4][4];
  int index;
  const Object *ob_eval = nullptr;
  if (ed::transform::snap_object_project_ray_ex(sctx,
                                                depsgraph,
                                                v3d,
                                                &params,
                                                ray_start,
                                                ray_normal,
                                                &ray_depth,
                                                loc,
                                                nor,
                                                &index,
                                                &ob_eval,
                                                obmat) &&
      ob_eval)
  {
    const Object *ob = DEG_get_original(ob_eval);
    r_point.object = ob->id.name + 2;
    if (normalize_v3_v3(r_point.normal, nor) > 0.0f) {
      r_point.has_normal = true;
    }
  }
}

static void bezier_line_draw(const bContext * /*C*/, ARegion *region, void *arg)
{
  BezierLineData *mld = static_cast<BezierLineData *>(arg);
  if (region != mld->region || mld->points.is_empty()) {
    return;
  }

  Vector<float3> line;
  for (const BezierLinePoint &point : mld->points) {
    line.append(point.co);
  }
  line.append(mld->hover_first ? mld->points.first().co : mld->cursor);

  GPU_blend(GPU_BLEND_ALPHA);
  GPU_depth_test(GPU_DEPTH_NONE);

  float viewport[4];
  GPU_viewport_size_get_f(viewport);

  GPUVertFormat *format = immVertexFormat();
  const uint pos = GPU_vertformat_attr_add(format, "pos", gpu::VertAttrType::SFLOAT_32_32_32);

  /* The spline: straight segments, anti-aliased. */
  immBindBuiltinProgram(GPU_SHADER_3D_POLYLINE_UNIFORM_COLOR);
  immUniform2fv("viewportSize", &viewport[2]);
  immUniform1f("lineWidth", 2.0f * U.pixelsize);
  immUniform1i("lineSmooth", 1);
  if (line.size() >= 3) {
    immUniformColor4f(0.10f, 0.85f, 1.0f, 1.0f);
    immBegin(GPU_PRIM_LINE_STRIP, line.size() - 1);
    for (const int i : line.index_range().drop_back(1)) {
      immVertex3fv(pos, line[i]);
    }
    immEnd();
  }
  /* The segment still being drawn. */
  immUniformColor4f(1.0f, 0.70f, 0.15f, 0.9f);
  immBegin(GPU_PRIM_LINES, 2);
  immVertex3fv(pos, line[line.size() - 2]);
  immVertex3fv(pos, line.last());
  immEnd();
  immUnbindProgram();

  /* The points, the first one marked: clicking it closes the spline. */
  GPU_program_point_size(true);
  immBindBuiltinProgram(GPU_SHADER_3D_POINT_UNIFORM_SIZE_UNIFORM_COLOR_AA);
  immUniform1f("size", 7.0f * U.pixelsize);
  if (mld->points.size() >= 2) {
    immUniformColor4f(0.95f, 0.95f, 0.95f, 1.0f);
    immBegin(GPU_PRIM_POINTS, mld->points.size() - 1);
    for (const int i : mld->points.index_range().drop_front(1)) {
      immVertex3fv(pos, mld->points[i].co);
    }
    immEnd();
  }
  immUniform1f("size", (mld->hover_first ? 11.0f : 8.0f) * U.pixelsize);
  immUniformColor4f(1.0f, 0.35f, 0.35f, 1.0f);
  immBegin(GPU_PRIM_POINTS, 1);
  immVertex3fv(pos, mld->points.first().co);
  immEnd();
  immUnbindProgram();
  GPU_program_point_size(false);

  GPU_blend(GPU_BLEND_NONE);
}

static void bezier_line_status(bContext *C, const BezierLineData *mld)
{
  WorkspaceStatus status(C);
  status.item(IFACE_("Point"), ICON_MOUSE_LMB);
  status.item(IFACE_("Snap Toggle"), ICON_EVENT_CTRL);
  status.item(IFACE_("Straight"), ICON_EVENT_SHIFT);
  if (!mld->points.is_empty()) {
    status.item(IFACE_("Remove Last Point"), ICON_EVENT_BACKSPACE);
  }
  if (mld->points.size() >= 3) {
    status.item(IFACE_("Close"), ICON_EVENT_C);
  }
  status.item(IFACE_("Finish"), ICON_MOUSE_RMB, ICON_EVENT_RETURN);
  status.item(IFACE_("Cancel"), ICON_EVENT_ESC);
}

static void bezier_line_exit(bContext *C, wmOperator *op)
{
  BezierLineData *mld = static_cast<BezierLineData *>(op->customdata);
  if (mld == nullptr) {
    return;
  }
  ED_region_draw_cb_exit(mld->region->runtime->type, mld->draw_handle);
  ED_view3d_cursor_snap_state_free(mld->snap_state);
  ED_workspace_status_text(C, nullptr);
  ED_region_tag_redraw(mld->region);
  MEM_delete(mld);
  op->customdata = nullptr;
}

/** Make the curve object, with the Bezier Line settings, in Python. */
static bool bezier_line_commit(bContext *C, wmOperator *op, BezierLineData *mld, const bool cyclic)
{
  if (mld->points.size() < 2) {
    return false;
  }
  BezierLineSpline spline;
  spline.knots.cyclic = cyclic;
  const float offset = bezier_line_settings_get(C).surface_offset;
  for (const BezierLinePoint &point : mld->points) {
    Knot k;
    k.co = k.hl = k.hr = point.co + point.lift * offset;
    k.hlt = k.hrt = HD_VECT;
    k.sel = true;
    spline.knots.knots.append(k);
  }

  /* The object it belongs to: whichever one most of it was drawn on (ties: the first). */
  Main *bmain = CTX_data_main(C);
  Vector<std::string> names;
  Vector<int> counts;
  for (const BezierLinePoint &point : mld->points) {
    if (point.object.empty()) {
      continue;
    }
    const int64_t i = names.first_index_of_try(point.object);
    if (i < 0) {
      names.append(point.object);
      counts.append(1);
    }
    else {
      counts[i]++;
    }
  }
  std::string anchor_name;
  int best = 0;
  for (const int i : names.index_range()) {
    if (counts[i] > best) {
      best = counts[i];
      anchor_name = names[i];
    }
  }
  if (!anchor_name.empty()) {
    spline.anchor = id_cast<Object *>(BKE_libblock_find_name(bmain, ID_OB, anchor_name.c_str()));
  }
  /* The average surface normal of the points on that object. */
  float3 normal(0.0f);
  bool has_normal = false;
  for (const BezierLinePoint &point : mld->points) {
    if (point.has_normal && (anchor_name.empty() || point.object == anchor_name)) {
      normal += point.normal;
      has_normal = true;
    }
  }
  if (has_normal && math::length_squared(normal) > 1e-12f) {
    spline.normal = math::normalize(normal);
  }

  Object *ob = bezier_line_make_object(C, spline, op->reports);
  if (ob) {
    ED_undo_push(C, "Bezier Line");
  }
  return ob != nullptr;
}

static bool bezier_line_continuous(bContext *C)
{
  return bezier_line_settings_get(C).continuous;
}

static wmOperatorStatus bezier_line_finish(bContext *C, wmOperator *op, bool cyclic)
{
  BezierLineData *mld = static_cast<BezierLineData *>(op->customdata);
  /* Points that ended on the first point (placed there, then finished with Enter): closed. */
  while (mld->points.size() >= 2 &&
         math::distance(mld->points.last().co, mld->points.first().co) < BEZIER_LINE_SAME_POINT)
  {
    mld->points.remove_last();
    cyclic = true;
  }
  if (mld->points.size() < 3) {
    cyclic = false;
  }
  const bool created = bezier_line_commit(C, op, mld, cyclic);
  mld->points.clear();
  mld->hover_first = false;
  ED_view3d_cursor_snap_state_prevpoint_set(mld->snap_state, nullptr);
  ED_region_tag_redraw(mld->region);

  /* With the tool, the next click starts the next line. From the menu, Keep Tool Active. */
  if (!mld->from_tool && bezier_line_continuous(C)) {
    bezier_line_status(C, mld);
    return OPERATOR_RUNNING_MODAL;
  }
  bezier_line_exit(C, op);
  return created ? OPERATOR_FINISHED : OPERATOR_CANCELLED;
}

static void bezier_line_add_point(bContext *C, BezierLineData *mld, const int2 &mval)
{
  BezierLinePoint point;
  point.co = mld->cursor;
  bezier_line_point_surface(C, mld, mval, point);
  /* A straight segment stays level with the point it starts from, whatever is under the mouse. */
  point.lift = mld->straight     ? mld->points.last().lift :
               point.has_normal ? point.normal :
                                  float3(0.0f);
  mld->points.append(std::move(point));
  /* Snapping relative to the last point (Perpendicular) and its line to the cursor. */
  ED_view3d_cursor_snap_state_prevpoint_set(mld->snap_state, mld->points.last().co);
  ED_region_tag_redraw(mld->region);
}

static bool bezier_line_is_navigation(const wmEvent *event)
{
  const int type = event->type;
  return ISMOUSE_WHEEL(type) || ISMOUSE_GESTURE(type) || ISNDOF(type) || type == MIDDLEMOUSE ||
         (type >= EVT_PAD0 && type <= EVT_PAD9) ||
         ELEM(type, EVT_PADPERIOD, EVT_PADSLASHKEY, EVT_PADMINUS, EVT_PADPLUSKEY, EVT_HOMEKEY);
}

static wmOperatorStatus bezier_line_modal(bContext *C, wmOperator *op, const wmEvent *event)
{
  BezierLineData *mld = static_cast<BezierLineData *>(op->customdata);

  if (bezier_line_is_navigation(event)) {
    return OPERATOR_PASS_THROUGH;
  }

  const int2 mval = int2(event->xy) - int2(mld->region->winrct.xmin, mld->region->winrct.ymin);
  const bool inside = mval.x >= 0 && mval.y >= 0 && mval.x < mld->region->winx &&
                      mval.y < mld->region->winy;

  if (ISMOUSE_MOTION(event->type) ||
      ELEM(event->type, EVT_LEFTCTRLKEY, EVT_RIGHTCTRLKEY, EVT_LEFTSHIFTKEY, EVT_RIGHTSHIFTKEY))
  {
    if (inside) {
      bezier_line_cursor_update(C, mld, mval);
      ED_region_tag_redraw(mld->region);
    }
    return OPERATOR_RUNNING_MODAL;
  }

  if (event->val != KM_PRESS) {
    return OPERATOR_RUNNING_MODAL;
  }

  switch (event->type) {
    case LEFTMOUSE: {
      if (!inside) {
        break;
      }
      bezier_line_cursor_update(C, mld, mval);
      if (mld->hover_first) {
        return bezier_line_finish(C, op, true);
      }
      if (mld->near_first) {
        /* One or two points so far: a point on the first one would only double it. */
        break;
      }
      bezier_line_add_point(C, mld, mval);
      bezier_line_status(C, mld);
      break;
    }
    case EVT_BACKSPACEKEY:
    case EVT_DELKEY: {
      if (!mld->points.is_empty()) {
        mld->points.remove_last();
        ED_view3d_cursor_snap_state_prevpoint_set(
            mld->snap_state, mld->points.is_empty() ? nullptr : &mld->points.last().co.x);
        bezier_line_cursor_update(C, mld, mval);
        bezier_line_status(C, mld);
        ED_region_tag_redraw(mld->region);
      }
      break;
    }
    case EVT_CKEY: {
      if (mld->points.size() >= 3) {
        return bezier_line_finish(C, op, true);
      }
      break;
    }
    case RIGHTMOUSE:
    case EVT_RETKEY:
    case EVT_PADENTER:
    case EVT_SPACEKEY: {
      if (mld->points.size() >= 2) {
        return bezier_line_finish(C, op, false);
      }
      bezier_line_exit(C, op);
      return OPERATOR_CANCELLED;
    }
    case EVT_ESCKEY: {
      if (!mld->points.is_empty()) {
        mld->points.clear();
        ED_view3d_cursor_snap_state_prevpoint_set(mld->snap_state, nullptr);
        bezier_line_status(C, mld);
        ED_region_tag_redraw(mld->region);
        break;
      }
      bezier_line_exit(C, op);
      return OPERATOR_CANCELLED;
    }
    default:
      break;
  }
  return OPERATOR_RUNNING_MODAL;
}

static wmOperatorStatus bezier_line_invoke(bContext *C, wmOperator *op, const wmEvent *event)
{
  ARegion *region = CTX_wm_region(C);
  if (region == nullptr || region->regiontype != RGN_TYPE_WINDOW) {
    /* From the sidebar or a menu of the 3D viewport: draw in its main region. */
    ScrArea *area = CTX_wm_area(C);
    region = area ? BKE_area_find_region_type(area, RGN_TYPE_WINDOW) : nullptr;
  }
  if (region == nullptr || region->regiondata == nullptr || CTX_wm_view3d(C) == nullptr) {
    BKE_report(op->reports, RPT_WARNING, "Bezier Line needs a 3D viewport");
    return OPERATOR_CANCELLED;
  }

  BezierLineData *mld = MEM_new<BezierLineData>(__func__);
  mld->region = region;
  mld->from_tool = RNA_boolean_get(op->ptr, "from_tool");
  mld->snap_state = ED_view3d_cursor_snap_state_create();
  mld->snap_state->draw_point = true;
  mld->snap_state->draw_plane = true;
  mld->draw_handle = ED_region_draw_cb_activate(
      region->runtime->type, bezier_line_draw, mld, REGION_DRAW_POST_VIEW);
  op->customdata = mld;

  const int2 mval = int2(event->xy) - int2(region->winrct.xmin, region->winrct.ymin);
  bezier_line_cursor_update(C, mld, mval);
  if (mld->from_tool && event->type == LEFTMOUSE && event->val == KM_PRESS) {
    /* A click with the Bezier Line tool: that click is the first point. */
    bezier_line_add_point(C, mld, mval);
  }

  bezier_line_status(C, mld);
  WM_event_add_modal_handler(C, op);
  ED_region_tag_redraw(region);
  return OPERATOR_RUNNING_MODAL;
}

static void bezier_line_cancel(bContext *C, wmOperator *op)
{
  bezier_line_exit(C, op);
}

static bool bezier_line_poll(bContext *C)
{
  if (CTX_data_mode_enum(C) != CTX_MODE_OBJECT) {
    CTX_wm_operator_poll_msg_set(C, "Only available in Object Mode");
    return false;
  }
  return ED_operator_view3d_active(C);
}

void CURVE_OT_bezier_line_draw(wmOperatorType *ot)
{
  ot->name = "Bezier Line";
  ot->idname = "CURVE_OT_bezier_line_draw";
  ot->description =
      "Draw a spline directly, as the line tools of other DCCs: click to place points (straight "
      "segments) with the snapping cursor of the Add tools, Ctrl to toggle snapping, Shift for a "
      "straight segment along an axis, the first "
      "point or C to close, right-click or Enter to finish";

  ot->invoke = bezier_line_invoke;
  ot->modal = bezier_line_modal;
  ot->cancel = bezier_line_cancel;
  ot->poll = bezier_line_poll;

  ot->flag = OPTYPE_BLOCKING;

  PropertyRNA *prop = RNA_def_boolean(
      ot->srna,
      "from_tool",
      false,
      "From Tool",
      "Started by a click with the Bezier Line tool: the click places the first point");
  RNA_def_property_flag(prop, PROP_HIDDEN | PROP_SKIP_SAVE);
}

}  // namespace blender
