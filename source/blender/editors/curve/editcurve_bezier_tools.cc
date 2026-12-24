/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup edcurve
 *
 * BlenderViz: edit tools for Bezier splines in curve Edit Mode, used with the Bezier Line tool.
 *
 * - Outline: a parallel copy of the selected splines (C: centred, E: close the ends).
 * - Refine: click a segment to insert a point without changing the shape.
 * - Fillet / Chamfer (Ctrl+B): round or cut the selected corner points, dragged like Bevel
 *   (cursor wraps, Shift for precision, type a value, C switches fillet and chamfer, M switches
 *   radius and distance), adjusted afterwards in the Adjust Last Operation panel.
 *
 * Splines are read into a list of knots (one per bezier point), changed with plain cubic math and
 * written back in place, so the shape of the parts that are not touched stays exactly the same.
 */

#include <algorithm>
#include <array>
#include <cmath>
#include <string>

#include "MEM_guardedalloc.h"

#include "BLI_array.hh"
#include "BLI_listbase.hh"
#include "BLI_listbase_iterator.hh"
#include "BLI_math_axis_angle.hh"
#include "BLI_math_rotation.hh"
#include "BLI_math_matrix.hh"
#include "BLI_math_rotation_c.hh"
#include "BLI_math_vector_c.hh"
#include "BLI_math_vector.hh"
#include "BLI_math_vector_types.hh"
#include "BLI_string.hh"
#include "BLI_utildefines.hh"
#include "BLI_vector.hh"

#include "BLT_translation.hh"

#include "BKE_context.hh"
#include "BKE_curve.hh"
#include "BKE_idprop.hh"
#include "BKE_layer.hh"
#include "BKE_report.hh"
#include "BKE_screen.hh"
#include "BKE_unit.hh"

#include "DEG_depsgraph.hh"

#include "DNA_curve_types.h"
#include "DNA_object_types.h"
#include "DNA_scene_types.h"
#include "DNA_screen_types.h"
#include "DNA_userdef_types.h"

#include "WM_api.hh"
#include "WM_types.hh"

#include "ED_curve.hh"
#include "ED_numinput.hh"
#include "ED_screen.hh"
#include "ED_space_api.hh"
#include "ED_view3d.hh"

#include "GPU_immediate.hh"
#include "GPU_immediate_util.hh"
#include "GPU_state.hh"

#include "RNA_access.hh"
#include "RNA_define.hh"

#include "UI_interface_icons.hh"
#include "UI_resources.hh"

#include "curve_intern.hh"
#include "editcurve_bezier.hh"

namespace blender {

/* -------------------------------------------------------------------- */
/** \name Knots and cubic segments
 * \{ */

/** Handles closer to straight than this count as a straight segment. */
#define BEZIER_TOOLS_LINEAR_TOL 1e-4f
/** Samples for arc length along one segment. */
#define BEZIER_TOOLS_LENGTH_SAMPLES 64

float3 cubic_at(const Cubic &p, const float t)
{
  const float s = 1.0f - t;
  return p[0] * (s * s * s) + p[1] * (3.0f * s * s * t) + p[2] * (3.0f * s * t * t) +
         p[3] * (t * t * t);
}

static float3 cubic_tangent(const Cubic &p, const float t)
{
  const float s = 1.0f - t;
  return (p[1] - p[0]) * (3.0f * s * s) + (p[2] - p[1]) * (6.0f * s * t) +
         (p[3] - p[2]) * (3.0f * t * t);
}

/** Direction at the start of a segment, also when the handle there has no length. Not normalized. */
static float3 cubic_start_direction(const Cubic &p)
{
  for (const int i : IndexRange(1, 3)) {
    const float3 d = p[i] - p[0];
    if (math::length_squared(d) >= 1e-16f) {
      return d;
    }
  }
  return float3(0.0f);
}

/** Direction at the end of a segment, also when the handle there has no length. Not normalized. */
static float3 cubic_end_direction(const Cubic &p)
{
  for (const int i : {2, 1, 0}) {
    const float3 d = p[3] - p[i];
    if (math::length_squared(d) >= 1e-16f) {
      return d;
    }
  }
  return float3(0.0f);
}

/** Direction at parameter `t`, with the ends as above. Not normalized. */
static float3 cubic_direction(const Cubic &p, const float t)
{
  if (t <= 0.0f) {
    return cubic_start_direction(p);
  }
  if (t >= 1.0f) {
    return cubic_end_direction(p);
  }
  return cubic_tangent(p, t);
}

/** De Casteljau split, exactly preserving the shape. */
static void cubic_split(const Cubic &p, const float t, Cubic &r_left, Cubic &r_right)
{
  const float3 a = math::interpolate(p[0], p[1], t);
  const float3 b = math::interpolate(p[1], p[2], t);
  const float3 c = math::interpolate(p[2], p[3], t);
  const float3 d = math::interpolate(a, b, t);
  const float3 e = math::interpolate(b, c, t);
  const float3 f = math::interpolate(d, e, t);
  r_left = {p[0], a, d, f};
  r_right = {f, e, c, p[3]};
}

/** The sub-curve between two parameters, as its own cubic. */
static Cubic cubic_slice(Cubic p, float u0, float u1)
{
  if (u1 <= u0) {
    const float3 point = cubic_at(p, u0);
    return {point, point, point, point};
  }
  Cubic left, right;
  if (u0 > 0.0f) {
    cubic_split(p, u0, left, right);
    p = right;
    u1 = (u1 - u0) / (1.0f - u0);
  }
  if (u1 < 1.0f) {
    cubic_split(p, u1, left, right);
    p = left;
  }
  return p;
}

static float cubic_length(const Cubic &p, const int samples = BEZIER_TOOLS_LENGTH_SAMPLES)
{
  float total = 0.0f;
  float3 prev = p[0];
  for (int i = 1; i <= samples; i++) {
    const float3 cur = cubic_at(p, float(i) / samples);
    total += math::distance(prev, cur);
    prev = cur;
  }
  return total;
}

/** Parameter where the arc length measured from the start reaches `target`. */
static float cubic_param_at_length(const Cubic &p,
                                   const float target,
                                   const int samples = BEZIER_TOOLS_LENGTH_SAMPLES)
{
  if (target <= 0.0f) {
    return 0.0f;
  }
  float total = 0.0f;
  float3 prev = p[0];
  for (int i = 1; i <= samples; i++) {
    const float3 cur = cubic_at(p, float(i) / samples);
    const float step = math::distance(prev, cur);
    if (total + step >= target) {
      const float frac = step > 1e-12f ? (target - total) / step : 0.0f;
      return std::min(1.0f, (float(i - 1) + frac) / samples);
    }
    total += step;
    prev = cur;
  }
  return 1.0f;
}

/** True when both handles lie on the line between the two points. (Parallel handles are not enough:
 * those of an S shaped segment are parallel too.) */
static bool cubic_is_linear(const Cubic &p)
{
  const float3 chord = p[3] - p[0];
  const float len = math::length(chord);
  if (len < 1e-8f) {
    return math::distance_squared(p[1], p[0]) < 1e-16f &&
           math::distance_squared(p[2], p[3]) < 1e-16f;
  }
  const float3 dir = chord / len;
  for (const float3 &handle : {p[1], p[2]}) {
    const float3 d = handle - p[0];
    const float along = math::dot(d, dir);
    if (math::length(d - dir * along) > BEZIER_TOOLS_LINEAR_TOL * len ||
        along < -BEZIER_TOOLS_LINEAR_TOL * len ||
        along > (1.0f + BEZIER_TOOLS_LINEAR_TOL) * len)
    {
      return false;
    }
  }
  return true;
}

static SplineKnots read_nurb(const Nurb &nu)
{
  SplineKnots spline;
  spline.cyclic = (nu.flagu & CU_NURB_CYCLIC) != 0;
  for (const int i : IndexRange(nu.pntsu)) {
    const BezTriple &bezt = nu.bezt[i];
    Knot k;
    k.hl = float3(bezt.vec[0]);
    k.co = float3(bezt.vec[1]);
    k.hr = float3(bezt.vec[2]);
    k.hlt = bezt.h1;
    k.hrt = bezt.h2;
    k.sel = (bezt.f2 & SELECT) != 0;
    k.hide = bezt.hide != 0;
    k.radius = bezt.radius;
    k.tilt = bezt.tilt;
    k.weight = bezt.weight;
    spline.knots.append(k);
  }
  return spline;
}

Vector<Segment> knot_segments(const Span<Knot> knots, const bool cyclic)
{
  const int n = knots.size();
  Vector<Segment> segs;
  if (n < 2) {
    return segs;
  }
  auto handle_right = [&](const int i) {
    const Knot &k = knots[i];
    if (k.hrt != HD_VECT) {
      return k.hr;
    }
    const bool has_next = cyclic || i < n - 1;
    return has_next ? k.co + (knots[(i + 1) % n].co - k.co) / 3.0f : k.co;
  };
  auto handle_left = [&](const int i) {
    const Knot &k = knots[i];
    if (k.hlt != HD_VECT) {
      return k.hl;
    }
    const bool has_prev = cyclic || i > 0;
    return has_prev ? k.co + (knots[(i - 1 + n) % n].co - k.co) / 3.0f : k.co;
  };
  for (const int i : IndexRange(cyclic ? n : n - 1)) {
    const int j = (i + 1) % n;
    segs.append({i, j, {knots[i].co, handle_right(i), handle_left(j), knots[j].co}});
  }
  return segs;
}

void tessellate_knots(const Span<Knot> knots,
                             const bool cyclic,
                             const int resolution,
                             Vector<Vector<float3>> &r_lines)
{
  for (const Segment &seg : knot_segments(knots, cyclic)) {
    Vector<float3> line;
    for (const int s : IndexRange(resolution + 1)) {
      line.append(cubic_at(seg.p, float(s) / resolution));
    }
    r_lines.append(std::move(line));
  }
}

/**
 * Shape keys find their points by address. Points that stay where they were keep their place in the
 * other shape keys, the others are new to them.
 */
static void move_shape_key_points(Curve *cu, const Nurb *nu, const Span<BezTriple> new_points)
{
  if (cu->editnurb == nullptr || cu->editnurb->keyindex == nullptr) {
    return;
  }
  CVKeyIndexMap &map = *cu->editnurb->keyindex;
  int next = 0;
  for (const int i : IndexRange(nu->pntsu)) {
    const BezTriple &old_point = nu->bezt[i];
    if (!map.contains(&old_point)) {
      continue;
    }
    int found = next;
    while (found < new_points.size() &&
           !compare_v3v3(new_points[found].vec[1], old_point.vec[1], 1e-6f))
    {
      found++;
    }
    if (found < new_points.size()) {
      map.add_overwrite(&new_points[found], map.pop(&old_point));
      next = found + 1;
    }
    else {
      BKE_curve_editNurb_keyIndex_delCV(&map, &old_point);
    }
  }
}

/** Replace the points of a bezier spline in place (Edit Mode data). */
static void write_nurb(Curve *cu, Nurb *nu, const SplineKnots &spline)
{
  const int n = spline.knots.size();
  BezTriple *bezt = MEM_new_array_zeroed<BezTriple>(n, __func__);
  for (const int i : IndexRange(n)) {
    const Knot &k = spline.knots[i];
    BezTriple &b = bezt[i];
    copy_v3_v3(b.vec[0], k.hl);
    copy_v3_v3(b.vec[1], k.co);
    copy_v3_v3(b.vec[2], k.hr);
    b.h1 = eBezTriple_Handle(k.hlt);
    b.h2 = eBezTriple_Handle(k.hrt);
    b.radius = k.radius;
    b.tilt = k.tilt;
    b.weight = k.weight;
    const eBezTriple_Flag flag = k.sel ? eBezTriple_Flag(SELECT) : eBezTriple_Flag(0);
    b.f1 = b.f2 = b.f3 = flag;
    b.hide = k.hide;
  }
  move_shape_key_points(cu, nu, Span<BezTriple>(bezt, n));
  MEM_delete(nu->bezt);
  nu->bezt = bezt;
  nu->pntsu = n;
  SET_FLAG_FROM_TEST(nu->flagu, spline.cyclic, CU_NURB_CYCLIC);
  BKE_nurb_handles_calc(nu);
}

static bool nurb_has_selection(const Nurb &nu)
{
  for (const int i : IndexRange(nu.pntsu)) {
    if (nu.bezt[i].f2 & SELECT) {
      return true;
    }
  }
  return false;
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Fillet and chamfer
 * \{ */

void FilletInfo::add(const FilletInfo &o)
{
  selected += o.selected;
  endpoints += o.endpoints;
  straight += o.straight;
  tiny += o.tiny;
  filleted += o.filleted;
  clamped += o.clamped;
  zero_amount = zero_amount || o.zero_amount;
}

/** A circular arc from `p_a` to `p_b`, tangent to `t_a` and `t_b`, as positions and tangents split
 * so no piece exceeds 90 degrees, and the handle length of the pieces. */
static bool arc_samples(const float3 &p_a,
                        const float3 &t_a,
                        const float3 &p_b,
                        const float3 &t_b,
                        Vector<std::pair<float3, float3>> &r_samples,
                        float &r_handle)
{
  const float chord_len = math::distance(p_a, p_b);
  if (chord_len < 1e-9f) {
    return false;
  }
  const float alpha = std::acos(std::clamp(math::dot(t_a, t_b), -1.0f, 1.0f));
  if (alpha < 1e-5f) {
    return false;
  }
  float3 normal = math::cross(t_a, t_b);
  if (math::length_squared(normal) < 1e-16f) {
    return false;
  }
  normal = math::normalize(normal);

  const float radius = chord_len / (2.0f * std::sin(alpha / 2.0f));
  const float3 center = p_a + math::normalize(math::cross(normal, t_a)) * radius;
  const float3 start_vec = p_a - center;

  /* 90.001 degrees is one arc. */
  const int count = std::max(1, int(std::ceil(alpha / float(M_PI_2) - 1e-4f)));
  const float beta = alpha / count;
  r_handle = (4.0f / 3.0f) * std::tan(beta / 4.0f) * radius;
  r_samples.clear();
  for (const int j : IndexRange(count + 1)) {
    float3 vec;
    rotate_normalized_v3_v3v3fl(vec, start_vec, normal, beta * j);
    r_samples.append({center + vec, math::normalize(math::cross(normal, vec))});
  }
  return true;
}

/** Round or cut every selected corner. Returns false when nothing changed. */
bool fillet_knots(const SplineKnots &in,
                         const float amount,
                         const bool chamfer,
                         const bool use_radius,
                         SplineKnots &r_out,
                         FilletInfo &r_info,
                         const int samples)
{
  const float limit = 0.999f;
  const Span<Knot> knots = in.knots;
  const bool cyclic = in.cyclic;
  const int n = knots.size();
  for (const Knot &k : knots) {
    r_info.selected += k.sel;
  }
  r_info.zero_amount = amount <= 0.0f;
  if (n < 3 || amount <= 0.0f) {
    return false;
  }

  /* Segment `i` goes from knot `i` to knot `i + 1`. */
  const Vector<Segment> segs = knot_segments(knots, cyclic);
  Array<bool> has_seg(n, false);
  Array<Cubic> seg_p(n);
  Array<float> seg_len(n, 0.0f);
  for (const Segment &seg : segs) {
    has_seg[seg.i] = true;
    seg_p[seg.i] = seg.p;
    seg_len[seg.i] = cubic_length(seg.p, samples);
  }

  /* The trim distance wanted at each corner. */
  Array<float> desired(n, 0.0f);
  bool any = false;
  for (const int i : IndexRange(n)) {
    if (!knots[i].sel) {
      continue;
    }
    const int prev_i = (i - 1 + n) % n;
    if ((!cyclic && (i == 0 || i == n - 1)) || !has_seg[prev_i] || !has_seg[i]) {
      r_info.endpoints++;
      continue;
    }
    const float3 t_in = cubic_end_direction(seg_p[prev_i]);
    const float3 t_out = cubic_start_direction(seg_p[i]);
    if (math::length_squared(t_in) < 1e-16f || math::length_squared(t_out) < 1e-16f) {
      r_info.straight++;
      continue;
    }
    const float alpha = std::acos(
        std::clamp(math::dot(math::normalize(t_in), math::normalize(t_out)), -1.0f, 1.0f));
    if (alpha < 1e-5f || alpha > float(M_PI) - 1e-5f) {
      r_info.straight++;
      continue;
    }
    const float distance = use_radius ? amount * std::tan(alpha / 2.0f) : amount;
    if (distance <= 1e-9f) {
      r_info.tiny++;
      continue;
    }
    desired[i] = distance;
    any = true;
  }
  if (!any) {
    return false;
  }

  /* Each segment is shared by the fillets at its two ends: split it only when both want room;
   * a lone corner may use nearly all of it. */
  Array<float> factor(n, 1.0f);
  for (const int i : IndexRange(n)) {
    if (!has_seg[i]) {
      continue;
    }
    const int j = (i + 1) % n;
    const float total = desired[i] + desired[j];
    const float room = seg_len[i] * limit;
    if (total > room && total > 1e-12f) {
      const float share = room / total;
      factor[i] = std::min(factor[i], share);
      factor[j] = std::min(factor[j], share);
    }
  }

  Array<float> trim_start(n, 0.0f), trim_end(n, 1.0f);
  Array<bool> corner(n, false);
  bool any_corner = false;
  for (const int i : IndexRange(n)) {
    if (desired[i] <= 0.0f) {
      continue;
    }
    if (factor[i] < 1.0f - 1e-9f) {
      r_info.clamped++;
    }
    const float distance = desired[i] * factor[i];
    if (distance <= 1e-9f) {
      r_info.tiny++;
      continue;
    }
    const int prev_i = (i - 1 + n) % n;
    trim_end[prev_i] = cubic_param_at_length(seg_p[prev_i], seg_len[prev_i] - distance, samples);
    trim_start[i] = cubic_param_at_length(seg_p[i], distance, samples);
    corner[i] = true;
    any_corner = true;
  }
  if (!any_corner) {
    return false;
  }

  Array<Cubic> sub(n);
  for (const int i : IndexRange(n)) {
    if (has_seg[i]) {
      sub[i] = cubic_slice(seg_p[i], trim_start[i], trim_end[i]);
    }
  }

  r_out.cyclic = cyclic;
  r_out.knots.clear();
  Vector<std::pair<float3, float3>> arc;
  for (const int i : IndexRange(n)) {
    const Knot &k = knots[i];
    const int prev_i = (i - 1 + n) % n;
    const bool has_in = (cyclic || i > 0) && has_seg[prev_i];
    const bool has_out = has_seg[i];

    if (!corner[i]) {
      Knot out = k;
      out.hl = has_in ? sub[prev_i][2] : k.hl;
      out.hr = has_out ? sub[i][1] : k.hr;
      const bool linear_in = !has_in || cubic_is_linear(seg_p[prev_i]);
      const bool linear_out = !has_out || cubic_is_linear(seg_p[i]);
      out.hlt = (linear_in && k.hlt == HD_VECT) ? HD_VECT : HD_FREE;
      out.hrt = (linear_out && k.hrt == HD_VECT) ? HD_VECT : HD_FREE;
      r_out.knots.append(out);
      continue;
    }

    const Cubic &incoming = sub[prev_i];
    const Cubic &outgoing = sub[i];
    const float3 p_a = incoming[3];
    const float3 p_b = outgoing[0];
    const float3 t_a = math::normalize(cubic_direction(seg_p[prev_i], trim_end[prev_i]));
    const float3 t_b = math::normalize(cubic_direction(seg_p[i], trim_start[i]));
    const bool linear_in = cubic_is_linear(seg_p[prev_i]);
    const bool linear_out = cubic_is_linear(seg_p[i]);

    Knot base = k;
    base.sel = true;
    if (chamfer) {
      Knot a = base, b = base;
      a.co = p_a;
      a.hl = incoming[2];
      a.hr = p_a + (p_b - p_a) / 3.0f;
      a.hlt = linear_in ? HD_VECT : HD_FREE;
      a.hrt = HD_VECT;
      b.co = p_b;
      b.hl = p_b - (p_b - p_a) / 3.0f;
      b.hr = outgoing[1];
      b.hlt = HD_VECT;
      b.hrt = linear_out ? HD_VECT : HD_FREE;
      r_out.knots.append(a);
      r_out.knots.append(b);
      continue;
    }

    float handle;
    if (!arc_samples(p_a, t_a, p_b, t_b, arc, handle)) {
      Knot same = k;
      same.hl = incoming[2];
      same.hr = outgoing[1];
      r_out.knots.append(same);
      continue;
    }
    const int last = arc.size() - 1;
    for (const int j : arc.index_range()) {
      const float3 &pos = arc[j].first;
      const float3 &tangent = arc[j].second;
      Knot a = base;
      a.co = pos;
      a.hl = j == 0 ? incoming[2] : pos - tangent * handle;
      a.hr = j == last ? outgoing[1] : pos + tangent * handle;
      a.hlt = (j == 0 && linear_in) ? HD_VECT : HD_ALIGN;
      a.hrt = (j == last && linear_out) ? HD_VECT : HD_ALIGN;
      r_out.knots.append(a);
    }
  }
  int count = 0;
  for (const bool c : corner) {
    count += c;
  }
  r_info.filleted = count;
  return true;
}

/** The selected splines of the curves in Edit Mode, read once when a tool starts. */
struct EditSource {
  Object *ob;
  Vector<Nurb *> nurbs;
  Vector<SplineKnots> splines;
};

static Vector<EditSource> edit_sources(bContext *C)
{
  Vector<EditSource> sources;
  Main *bmain = CTX_data_main(C);
  Scene *scene = CTX_data_scene(C);
  ViewLayer *view_layer = CTX_data_view_layer(C);
  Vector<Object *> objects = BKE_view_layer_array_from_objects_in_edit_mode_unique_data(
      *bmain, scene, view_layer, CTX_wm_view3d(C));
  for (Object *ob : objects) {
    if (ob->type != OB_CURVES_LEGACY) {
      continue;
    }
    EditSource source;
    source.ob = ob;
    for (Nurb &nu : *object_editcurve_get(ob)) {
      if (nu.type == CU_BEZIER && nurb_has_selection(nu)) {
        source.nurbs.append(&nu);
        source.splines.append(read_nurb(nu));
      }
    }
    if (!source.nurbs.is_empty()) {
      sources.append(std::move(source));
    }
  }
  return sources;
}

static bool bezier_edit_poll(bContext *C)
{
  Object *obedit = CTX_data_edit_object(C);
  if (obedit == nullptr || obedit->type != OB_CURVES_LEGACY) {
    CTX_wm_operator_poll_msg_set(C, "Only available in Edit Mode of a curve");
    return false;
  }
  for (Nurb &nu : *object_editcurve_get(obedit)) {
    if (nu.type == CU_BEZIER) {
      return true;
    }
  }
  CTX_wm_operator_poll_msg_set(C, "This curve has no Bezier splines");
  return false;
}

/** Corners re-editable from the sidebar are remembered on the curve; a fillet from here replaces
 * them, as the Python tools did. */
static void forget_corner_records(Curve *cu)
{
  if (IDProperty *group = cu->id.properties) {
    if (IDProperty *prop = IDP_GetPropertyFromGroup(group, "bezier_line_corners")) {
      IDP_FreeFromGroup(group, prop);
    }
  }
}

static wmOperatorStatus fillet_exec(bContext *C, wmOperator *op)
{
  const float amount = RNA_float_get(op->ptr, "amount");
  const bool chamfer = RNA_boolean_get(op->ptr, "chamfer");
  const bool use_radius = RNA_enum_get(op->ptr, "measure") == 0;

  Vector<EditSource> sources = edit_sources(C);
  if (sources.is_empty()) {
    BKE_report(op->reports, RPT_WARNING, "Select some corner points first");
    return OPERATOR_CANCELLED;
  }

  FilletInfo totals;
  totals.zero_amount = amount <= 0.0f;
  for (EditSource &source : sources) {
    Curve *cu = id_cast<Curve *>(source.ob->data);
    bool changed = false;
    for (const int s : source.nurbs.index_range()) {
      SplineKnots result;
      FilletInfo info;
      if (fillet_knots(source.splines[s], amount, chamfer, use_radius, result, info)) {
        write_nurb(cu, source.nurbs[s], result);
        changed = true;
      }
      totals.add(info);
    }
    if (changed) {
      forget_corner_records(cu);
      BKE_curve_nurb_vert_active_validate(cu);
      DEG_id_tag_update(&cu->id, 0);
      WM_event_add_notifier(C, NC_GEOM | ND_DATA, cu);
    }
  }

  if (totals.filleted) {
    std::string message = std::string(chamfer ? "Chamfered " : "Filleted ") +
                          std::to_string(totals.filleted) +
                          (totals.filleted == 1 ? " corner" : " corners");
    if (totals.clamped) {
      message += " - " + std::to_string(totals.clamped) +
                 " limited by the adjacent segment length";
    }
    BKE_report(op->reports, RPT_INFO, message.c_str());
    return OPERATOR_FINISHED;
  }
  if (totals.zero_amount) {
    BKE_report(op->reports, RPT_WARNING, "Amount is 0");
  }
  else if (totals.selected == 0) {
    BKE_report(op->reports, RPT_WARNING, "No control points are selected");
  }
  else if (totals.endpoints && !totals.straight) {
    BKE_report(op->reports,
               RPT_WARNING,
               "Only endpoints selected - an open spline's first and last points have no "
               "corner to round");
  }
  else if (totals.straight) {
    BKE_report(op->reports,
               RPT_WARNING,
               "Selected points lie on a straight line, so there is no corner to round");
  }
  else if (totals.tiny) {
    BKE_report(op->reports, RPT_WARNING, "Amount is too small for these segments");
  }
  else {
    BKE_report(op->reports, RPT_WARNING, "Nothing to fillet");
  }
  return OPERATOR_CANCELLED;
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Interactive drag, shared by the edit tools
 * \{ */

struct DragData {
  ARegion *region;
  ScrArea *area;
  void *draw_handle;
  Vector<EditSource> sources;
  /** World matrices of the objects, for the preview. */
  Vector<float4x4> matrices;
  /** Result lines in world space. */
  Vector<Vector<float3>> preview;
  NumInput num;
  float amount;
  /** Last cursor x (window space, continuous while the cursor wraps). */
  int last_x;
  /** World units per pixel at the curves, in object space. */
  float scale;
  bool allow_negative;
};

static void drag_draw(const bContext * /*C*/, ARegion *region, void *arg)
{
  DragData *dd = static_cast<DragData *>(arg);
  if (region != dd->region || dd->preview.is_empty()) {
    return;
  }
  GPU_blend(GPU_BLEND_ALPHA);
  GPU_depth_test(GPU_DEPTH_NONE);
  float viewport[4];
  GPU_viewport_size_get_f(viewport);
  GPUVertFormat *format = immVertexFormat();
  const uint pos = GPU_vertformat_attr_add(format, "pos", gpu::VertAttrType::SFLOAT_32_32_32);
  immBindBuiltinProgram(GPU_SHADER_3D_POLYLINE_UNIFORM_COLOR);
  immUniform2fv("viewportSize", &viewport[2]);
  immUniform1f("lineWidth", 3.0f * U.pixelsize);
  immUniform1i("lineSmooth", 1);
  immUniformColor4f(1.0f, 0.70f, 0.15f, 0.9f);
  for (const Vector<float3> &line : dd->preview) {
    if (line.size() < 2) {
      continue;
    }
    immBegin(GPU_PRIM_LINE_STRIP, line.size());
    for (const float3 &co : line) {
      immVertex3fv(pos, co);
    }
    immEnd();
  }
  immUnbindProgram();
  GPU_depth_test(GPU_DEPTH_LESS_EQUAL);
  GPU_blend(GPU_BLEND_NONE);
}

static void drag_exit(bContext *C, wmOperator *op)
{
  DragData *dd = static_cast<DragData *>(op->customdata);
  if (dd == nullptr) {
    return;
  }
  ED_region_draw_cb_exit(dd->region->runtime->type, dd->draw_handle);
  ED_region_tag_redraw(dd->region);
  ED_area_status_text(dd->area, nullptr);
  ED_workspace_status_text(C, nullptr);
  MEM_delete(dd);
  op->customdata = nullptr;
}

static DragData *drag_begin(bContext *C, wmOperator *op, const wmEvent *event, const bool negative)
{
  ARegion *region = CTX_wm_region(C);
  ScrArea *area = CTX_wm_area(C);
  if (region == nullptr || region->regiontype != RGN_TYPE_WINDOW) {
    /* From a menu or the sidebar: work in the main region of the 3D viewport. */
    region = area ? BKE_area_find_region_type(area, RGN_TYPE_WINDOW) : nullptr;
  }
  if (area == nullptr || region == nullptr || area->spacetype != SPACE_VIEW3D ||
      region->regiondata == nullptr)
  {
    BKE_report(op->reports, RPT_WARNING, "Needs a 3D viewport");
    return nullptr;
  }
  DragData *dd = MEM_new<DragData>(__func__);
  dd->region = region;
  dd->area = area;
  dd->sources = edit_sources(C);
  dd->allow_negative = negative;
  dd->last_x = event->xy[0];

  const RegionView3D *rv3d = static_cast<const RegionView3D *>(region->regiondata);
  float3 center(0.0f);
  float obscale = 1.0f;
  for (const EditSource &source : dd->sources) {
    dd->matrices.append(source.ob->object_to_world());
  }
  if (!dd->sources.is_empty()) {
    const float4x4 &m = dd->matrices.first();
    center = m.location();
    obscale = std::max(math::reduce_max(math::to_scale(m)), 1e-9f);
  }
  dd->scale = ED_view3d_pixel_size(rv3d, center) / obscale;

  Scene *scene = CTX_data_scene(C);
  initNumInput(&dd->num);
  dd->num.idx_max = 0;
  if (!negative) {
    dd->num.val_flag[0] |= NUM_NO_NEGATIVE;
  }
  dd->num.unit_sys = scene->unit.system;
  dd->num.unit_type[0] = B_UNIT_LENGTH;

  dd->draw_handle = ED_region_draw_cb_activate(
      region->runtime->type, drag_draw, dd, REGION_DRAW_POST_VIEW);
  op->customdata = dd;
  return dd;
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Fillet / Chamfer operators
 * \{ */

static const EnumPropertyItem measure_items[] = {
    {0, "RADIUS", 0, "Radius", "The amount is the radius of the arc"},
    {1, "DISTANCE", 0, "Distance", "The amount is how far the cut starts from the corner"},
    {0, nullptr, 0, nullptr, nullptr},
};

static void fillet_preview(DragData *dd, wmOperator *op)
{
  /* Kept on the operator while dragging, so it is what the redo panel shows. */
  RNA_float_set(op->ptr, "amount", dd->amount);
  const bool chamfer = RNA_boolean_get(op->ptr, "chamfer");
  const bool use_radius = RNA_enum_get(op->ptr, "measure") == 0;
  dd->preview.clear();
  for (const int o : dd->sources.index_range()) {
    const EditSource &source = dd->sources[o];
    for (const SplineKnots &spline : source.splines) {
      SplineKnots result;
      FilletInfo info;
      if (!fillet_knots(spline, dd->amount, chamfer, use_radius, result, info, 16)) {
        continue;
      }
      const int64_t first = dd->preview.size();
      tessellate_knots(result.knots, result.cyclic, 12, dd->preview);
      for (Vector<float3> &line : dd->preview.as_mutable_span().drop_front(first)) {
        for (float3 &co : line) {
          co = math::transform_point(dd->matrices[o], co);
        }
      }
    }
  }
  ED_region_tag_redraw(dd->region);
}

static void fillet_status(bContext *C, wmOperator *op, DragData *dd)
{
  Scene *scene = CTX_data_scene(C);
  const bool chamfer = RNA_boolean_get(op->ptr, "chamfer");
  const bool use_radius = RNA_enum_get(op->ptr, "measure") == 0;
  char value[NUM_STR_REP_LEN];
  if (hasNumInput(&dd->num)) {
    outputNumInput(&dd->num, value, scene->unit);
  }
  else {
    BKE_unit_value_as_string(value,
                             sizeof(value),
                             double(dd->amount) * scene->unit.scale_length,
                             4,
                             B_UNIT_LENGTH,
                             scene->unit,
                             false,
                             true);
  }
  char header[256];
  SNPRINTF(header,
           "%s %s: %s",
           chamfer ? IFACE_("Chamfer") : IFACE_("Fillet"),
           use_radius ? IFACE_("Radius") : IFACE_("Distance"),
           value);
  ED_area_status_text(dd->area, header);

  WorkspaceStatus status(C);
  status.item(IFACE_("Confirm"), ICON_MOUSE_LMB, ICON_EVENT_RETURN);
  status.item(IFACE_("Cancel"), ICON_MOUSE_RMB, ICON_EVENT_ESC);
  status.item(IFACE_("Precision"), ICON_EVENT_SHIFT);
  status.item_bool(IFACE_("Chamfer"), chamfer, ICON_EVENT_C);
  status.item_bool(IFACE_("Distance"), !use_radius, ICON_EVENT_M);
}

/** A tenth of the shortest segment next to any selected corner: something visible at once. */
static float fillet_suggest(const DragData *dd)
{
  float shortest = -1.0f;
  for (const EditSource &source : dd->sources) {
    for (const SplineKnots &spline : source.splines) {
      const int n = spline.knots.size();
      const Vector<Segment> segs = knot_segments(spline.knots, spline.cyclic);
      Array<float> len(n, -1.0f);
      for (const Segment &seg : segs) {
        len[seg.i] = cubic_length(seg.p, 16);
      }
      for (const int i : IndexRange(n)) {
        if (!spline.knots[i].sel || (!spline.cyclic && (i == 0 || i == n - 1))) {
          continue;
        }
        const int prev_i = (i - 1 + n) % n;
        if (len[prev_i] < 0.0f || len[i] < 0.0f) {
          continue;
        }
        const float local = std::min(len[prev_i], len[i]);
        shortest = shortest < 0.0f ? local : std::min(shortest, local);
      }
    }
  }
  return shortest < 0.0f ? 0.0f : shortest * 0.1f;
}

static wmOperatorStatus fillet_invoke(bContext *C, wmOperator *op, const wmEvent *event)
{
  if (!RNA_boolean_get(op->ptr, "interactive")) {
    return fillet_exec(C, op);
  }
  DragData *dd = drag_begin(C, op, event, false);
  if (dd == nullptr) {
    return OPERATOR_CANCELLED;
  }
  if (dd->sources.is_empty()) {
    drag_exit(C, op);
    BKE_report(op->reports, RPT_WARNING, "Select some corner points first");
    return OPERATOR_CANCELLED;
  }
  dd->amount = fillet_suggest(dd);
  fillet_preview(dd, op);
  fillet_status(C, op, dd);
  WM_event_add_modal_handler(C, op);
  return OPERATOR_RUNNING_MODAL;
}

static bool is_navigation(const wmEvent *event)
{
  /* Numpad keys type values here, so only the mouse navigates. */
  const int type = event->type;
  return ISMOUSE_WHEEL(type) || ISMOUSE_GESTURE(type) || ISNDOF(type) || type == MIDDLEMOUSE;
}

static wmOperatorStatus fillet_modal(bContext *C, wmOperator *op, const wmEvent *event)
{
  DragData *dd = static_cast<DragData *>(op->customdata);

  if (is_navigation(event)) {
    return OPERATOR_PASS_THROUGH;
  }

  if (event->val == KM_PRESS && handleNumInput(C, &dd->num, event)) {
    float value = dd->amount;
    applyNumInput(&dd->num, &value);
    dd->amount = std::max(0.0f, value);
    fillet_preview(dd, op);
    fillet_status(C, op, dd);
    return OPERATOR_RUNNING_MODAL;
  }

  switch (event->type) {
    case MOUSEMOVE:
    case INBETWEEN_MOUSEMOVE: {
      const int dx = event->xy[0] - dd->last_x;
      dd->last_x = event->xy[0];
      if (!hasNumInput(&dd->num)) {
        const float step = (event->modifier & KM_SHIFT) ? 0.1f : 1.0f;
        dd->amount = std::max(0.0f, dd->amount + dx * dd->scale * step);
        fillet_preview(dd, op);
        fillet_status(C, op, dd);
      }
      break;
    }
    case EVT_CKEY:
      if (event->val == KM_PRESS) {
        RNA_boolean_set(op->ptr, "chamfer", !RNA_boolean_get(op->ptr, "chamfer"));
        fillet_preview(dd, op);
        fillet_status(C, op, dd);
      }
      break;
    case EVT_MKEY:
      if (event->val == KM_PRESS) {
        RNA_enum_set(op->ptr, "measure", RNA_enum_get(op->ptr, "measure") == 0 ? 1 : 0);
        fillet_preview(dd, op);
        fillet_status(C, op, dd);
      }
      break;
    case LEFTMOUSE:
    case EVT_RETKEY:
    case EVT_PADENTER:
    case EVT_SPACEKEY:
      if (event->val == KM_PRESS) {
        RNA_float_set(op->ptr, "amount", dd->amount);
        drag_exit(C, op);
        return fillet_exec(C, op);
      }
      break;
    case RIGHTMOUSE:
    case EVT_ESCKEY:
      if (event->val == KM_PRESS) {
        drag_exit(C, op);
        return OPERATOR_CANCELLED;
      }
      break;
    default:
      break;
  }
  return OPERATOR_RUNNING_MODAL;
}

static void fillet_cancel(bContext *C, wmOperator *op)
{
  drag_exit(C, op);
}

static void fillet_props(wmOperatorType *ot, const bool chamfer)
{
  ot->invoke = fillet_invoke;
  ot->modal = fillet_modal;
  ot->exec = fillet_exec;
  ot->cancel = fillet_cancel;
  ot->poll = bezier_edit_poll;
  ot->flag = OPTYPE_REGISTER | OPTYPE_UNDO | OPTYPE_GRAB_CURSOR_X | OPTYPE_BLOCKING;

  PropertyRNA *prop = RNA_def_float_distance(ot->srna,
                                             "amount",
                                             0.1f,
                                             0.0f,
                                             FLT_MAX,
                                             "Amount",
                                             "Fillet radius, or trim distance in Distance mode",
                                             0.0f,
                                             10.0f);
  RNA_def_property_ui_range(prop, 0.0f, 10.0f, 1, 4);
  RNA_def_enum(ot->srna, "measure", measure_items, 0, "Measure", "How the amount is read");
  RNA_def_boolean(ot->srna,
                  "chamfer",
                  chamfer,
                  "Chamfer",
                  "Cut the corner straight instead of rounding it");
  prop = RNA_def_boolean(ot->srna,
                         "interactive",
                         true,
                         "Interactive",
                         "Drag in the viewport instead of applying the amount at once");
  RNA_def_property_flag(prop, PROP_HIDDEN | PROP_SKIP_SAVE);
}

void CURVE_OT_bezier_line_fillet(wmOperatorType *ot)
{
  ot->name = "Fillet";
  ot->idname = "CURVE_OT_bezier_line_fillet";
  ot->description = "Round the selected corner points with an arc";
  fillet_props(ot, false);
}

void CURVE_OT_bezier_line_chamfer(wmOperatorType *ot)
{
  ot->name = "Chamfer";
  ot->idname = "CURVE_OT_bezier_line_chamfer";
  ot->description = "Cut the selected corner points straight";
  fillet_props(ot, true);
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Refine
 * \{ */

/** Insert a point at parameter `t` of segment `seg_index` without changing the shape. */
static bool refine_knots(const SplineKnots &in, const int seg_index, float t, SplineKnots &r_out)
{
  const Vector<Segment> segs = knot_segments(in.knots, in.cyclic);
  const Segment *seg = nullptr;
  for (const Segment &s : segs) {
    if (s.i == seg_index) {
      seg = &s;
    }
  }
  if (seg == nullptr) {
    return false;
  }
  t = std::clamp(t, 1e-4f, 1.0f - 1e-4f);
  Cubic left, right;
  cubic_split(seg->p, t, left, right);
  const bool straight = cubic_is_linear(seg->p);

  const int n = in.knots.size();
  r_out.cyclic = in.cyclic;
  r_out.knots = in.knots;
  Knot &a = r_out.knots[seg_index];
  Knot &b = r_out.knots[seg->j];
  a.hr = left[1];
  b.hl = right[2];
  /* Automatic handles would be recalculated for the new neighbour, and change the segments before
   * and after this one: keep them as they are. */
  for (Knot *k : {&a, &b}) {
    const bool auto_left = ELEM(k->hlt, HD_AUTO, HD_AUTO_ANIM);
    const bool auto_right = ELEM(k->hrt, HD_AUTO, HD_AUTO_ANIM);
    const char kept = (auto_left && auto_right) ? HD_ALIGN : HD_FREE;
    if (auto_left) {
      k->hlt = kept;
    }
    if (auto_right) {
      k->hrt = kept;
    }
  }
  if (!straight) {
    a.hrt = HD_FREE;
    b.hlt = HD_FREE;
  }
  Knot inserted = in.knots[seg_index];
  inserted.co = left[3];
  inserted.hl = left[2];
  inserted.hr = right[1];
  inserted.hlt = inserted.hrt = straight ? HD_VECT : HD_ALIGN;
  inserted.sel = true;
  /* Radius, tilt and weight halfway between the two ends. */
  const Knot &next = in.knots[(seg_index + 1) % n];
  inserted.radius = math::interpolate(in.knots[seg_index].radius, next.radius, t);
  inserted.tilt = math::interpolate(in.knots[seg_index].tilt, next.tilt, t);
  inserted.weight = math::interpolate(in.knots[seg_index].weight, next.weight, t);
  r_out.knots.insert(seg_index + 1, inserted);
  return true;
}

struct RefineHit {
  int object = -1, nurb = -1, seg = -1;
  float t = 0.0f;
  float dist_sq = FLT_MAX;
  float2 screen;
};

struct RefineData {
  ARegion *region;
  void *draw_handle;
  /** Every bezier spline of the curves in Edit Mode (selected or not). */
  Vector<Object *> objects;
  Vector<Vector<Nurb *>> nurbs;
  RefineHit hit;
  int inserted = 0;
};

static void refine_draw(const bContext * /*C*/, ARegion *region, void *arg)
{
  RefineData *rd = static_cast<RefineData *>(arg);
  if (region != rd->region || rd->hit.seg < 0) {
    return;
  }
  const float2 p = rd->hit.screen;
  const float inner = 4.5f * UI_SCALE_FAC, outer = 8.0f * UI_SCALE_FAC;
  GPU_blend(GPU_BLEND_ALPHA);
  GPUVertFormat *format = immVertexFormat();
  const uint pos = GPU_vertformat_attr_add(format, "pos", gpu::VertAttrType::SFLOAT_32_32);
  immBindBuiltinProgram(GPU_SHADER_3D_UNIFORM_COLOR);
  immUniformColor4f(0.35f, 1.0f, 0.45f, 1.0f);
  immRectf(pos, p.x - inner, p.y - inner, p.x + inner, p.y + inner);
  immUniformColor4f(1.0f, 0.9f, 0.2f, 1.0f);
  const float w = 2.0f * UI_SCALE_FAC;
  immRectf(pos, p.x - outer, p.y + outer - w, p.x + outer, p.y + outer);
  immRectf(pos, p.x - outer, p.y - outer, p.x + outer, p.y - outer + w);
  immRectf(pos, p.x - outer, p.y - outer, p.x - outer + w, p.y + outer);
  immRectf(pos, p.x + outer - w, p.y - outer, p.x + outer, p.y + outer);
  immUnbindProgram();
  GPU_blend(GPU_BLEND_NONE);
}

static bool project(const ARegion *region, const float3 &co, float2 &r_screen)
{
  return ED_view3d_project_float_global(region, co, r_screen, V3D_PROJ_TEST_NOP) ==
         V3D_PROJ_RET_OK;
}

/** Closest point on the splines to the mouse, in screen space. */
static void refine_find(RefineData *rd, const float2 &mouse)
{
  RefineHit best;
  for (const int o : rd->objects.index_range()) {
    const float4x4 &m = rd->objects[o]->object_to_world();
    for (const int ni : rd->nurbs[o].index_range()) {
      const SplineKnots spline = read_nurb(*rd->nurbs[o][ni]);
      for (const Segment &seg : knot_segments(spline.knots, spline.cyclic)) {
        Cubic world;
        for (const int c : IndexRange(4)) {
          world[c] = math::transform_point(m, seg.p[c]);
        }
        auto dist_sq = [&](const float t, float2 &r_screen) {
          if (!project(rd->region, cubic_at(world, t), r_screen)) {
            return FLT_MAX;
          }
          return math::distance_squared(r_screen, mouse);
        };
        const int coarse = 24;
        float best_t = 0.0f, best_d = FLT_MAX;
        float2 best_screen, screen;
        for (const int s : IndexRange(coarse + 1)) {
          const float t = float(s) / coarse;
          const float d = dist_sq(t, screen);
          if (d < best_d) {
            best_d = d;
            best_t = t;
            best_screen = screen;
          }
        }
        if (best_d == FLT_MAX) {
          continue;
        }
        float lo = std::max(0.0f, best_t - 1.0f / coarse), hi = std::min(1.0f, best_t + 1.0f / coarse);
        for (int step = 0; step < 20; step++) {
          const float mid = (lo + hi) * 0.5f;
          const float a = (lo + mid) * 0.5f, b = (mid + hi) * 0.5f;
          float2 sa, sb;
          const float da = dist_sq(a, sa), db = dist_sq(b, sb);
          if (da < db) {
            hi = mid;
            if (da < best_d) {
              best_d = da;
              best_t = a;
              best_screen = sa;
            }
          }
          else {
            lo = mid;
            if (db < best_d) {
              best_d = db;
              best_t = b;
              best_screen = sb;
            }
          }
        }
        if (best_d < best.dist_sq) {
          best = {o, ni, seg.i, best_t, best_d, best_screen};
        }
      }
    }
  }
  const float threshold = 30.0f * UI_SCALE_FAC;
  rd->hit = best.dist_sq <= threshold * threshold ? best : RefineHit();
}

static void refine_collect(bContext *C, RefineData *rd)
{
  rd->objects.clear();
  rd->nurbs.clear();
  Vector<Object *> objects = BKE_view_layer_array_from_objects_in_edit_mode_unique_data(
      *CTX_data_main(C), CTX_data_scene(C), CTX_data_view_layer(C), CTX_wm_view3d(C));
  for (Object *ob : objects) {
    if (ob->type != OB_CURVES_LEGACY) {
      continue;
    }
    Vector<Nurb *> nurbs;
    for (Nurb &nu : *object_editcurve_get(ob)) {
      if (nu.type == CU_BEZIER) {
        nurbs.append(&nu);
      }
    }
    if (!nurbs.is_empty()) {
      rd->objects.append(ob);
      rd->nurbs.append(std::move(nurbs));
    }
  }
}

static void refine_status(bContext *C)
{
  WorkspaceStatus status(C);
  status.item(IFACE_("Insert Point"), ICON_MOUSE_LMB);
  status.item(IFACE_("Finish"), ICON_MOUSE_RMB, ICON_EVENT_RETURN);
  status.item(IFACE_("Finish"), ICON_EVENT_ESC);
}

static void refine_exit(bContext *C, wmOperator *op)
{
  RefineData *rd = static_cast<RefineData *>(op->customdata);
  if (rd == nullptr) {
    return;
  }
  ED_region_draw_cb_exit(rd->region->runtime->type, rd->draw_handle);
  ED_region_tag_redraw(rd->region);
  WM_cursor_modal_restore(CTX_wm_window(C));
  ED_workspace_status_text(C, nullptr);
  MEM_delete(rd);
  op->customdata = nullptr;
}

static wmOperatorStatus refine_invoke(bContext *C, wmOperator *op, const wmEvent *event)
{
  ARegion *region = CTX_wm_region(C);
  ScrArea *area = CTX_wm_area(C);
  if (region == nullptr || region->regiontype != RGN_TYPE_WINDOW) {
    region = area ? BKE_area_find_region_type(area, RGN_TYPE_WINDOW) : nullptr;
  }
  if (area == nullptr || region == nullptr || area->spacetype != SPACE_VIEW3D) {
    BKE_report(op->reports, RPT_WARNING, "Refine needs a 3D viewport");
    return OPERATOR_CANCELLED;
  }
  RefineData *rd = MEM_new<RefineData>(__func__);
  rd->region = region;
  refine_collect(C, rd);
  rd->draw_handle = ED_region_draw_cb_activate(
      region->runtime->type, refine_draw, rd, REGION_DRAW_POST_PIXEL);
  op->customdata = rd;
  refine_find(rd, float2(int2(event->xy) - int2(region->winrct.xmin, region->winrct.ymin)));
  WM_cursor_modal_set(CTX_wm_window(C), WM_CURSOR_CROSS);
  refine_status(C);
  WM_event_add_modal_handler(C, op);
  ED_region_tag_redraw(region);
  return OPERATOR_RUNNING_MODAL;
}

static wmOperatorStatus refine_modal(bContext *C, wmOperator *op, const wmEvent *event)
{
  RefineData *rd = static_cast<RefineData *>(op->customdata);
  const float2 mouse = float2(int2(event->xy) -
                              int2(rd->region->winrct.xmin, rd->region->winrct.ymin));
  const int type = event->type;
  if (ISMOUSE_WHEEL(type) || ISMOUSE_GESTURE(type) || ISNDOF(type) || type == MIDDLEMOUSE ||
      (type >= EVT_PAD0 && type <= EVT_PAD9) ||
      ELEM(type, EVT_PADPERIOD, EVT_PADSLASHKEY, EVT_PADMINUS, EVT_PADPLUSKEY, EVT_HOMEKEY))
  {
    return OPERATOR_PASS_THROUGH;
  }
  switch (type) {
    case MOUSEMOVE:
    case INBETWEEN_MOUSEMOVE:
      refine_find(rd, mouse);
      ED_region_tag_redraw(rd->region);
      break;
    case LEFTMOUSE:
      if (event->val == KM_PRESS) {
        refine_find(rd, mouse);
        const RefineHit hit = rd->hit;
        if (hit.seg >= 0) {
          Object *ob = rd->objects[hit.object];
          Curve *cu = id_cast<Curve *>(ob->data);
          Nurb *nu = rd->nurbs[hit.object][hit.nurb];
          SplineKnots result;
          if (refine_knots(read_nurb(*nu), hit.seg, hit.t, result)) {
            write_nurb(cu, nu, result);
            BKE_curve_nurb_vert_active_validate(cu);
            DEG_id_tag_update(&cu->id, 0);
            WM_event_add_notifier(C, NC_GEOM | ND_DATA, cu);
            rd->inserted++;
          }
          rd->hit = RefineHit();
          ED_region_tag_redraw(rd->region);
        }
      }
      break;
    case RIGHTMOUSE:
    case EVT_RETKEY:
    case EVT_PADENTER:
    case EVT_SPACEKEY:
    case EVT_ESCKEY:
      if (event->val == KM_PRESS) {
        const int inserted = rd->inserted;
        refine_exit(C, op);
        return inserted ? OPERATOR_FINISHED : OPERATOR_CANCELLED;
      }
      break;
    default:
      break;
  }
  return OPERATOR_RUNNING_MODAL;
}

static void refine_cancel(bContext *C, wmOperator *op)
{
  refine_exit(C, op);
}

void CURVE_OT_bezier_line_refine(wmOperatorType *ot)
{
  ot->name = "Refine";
  ot->idname = "CURVE_OT_bezier_line_refine";
  ot->description = "Click on a segment to insert a point without changing the shape";
  ot->invoke = refine_invoke;
  ot->modal = refine_modal;
  ot->cancel = refine_cancel;
  ot->poll = bezier_edit_poll;
  ot->flag = OPTYPE_REGISTER | OPTYPE_UNDO | OPTYPE_BLOCKING;
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Outline
 * \{ */

static float3 perp_xy(const float3 &v)
{
  return float3(v.y, -v.x, 0.0f);
}

/** Offset in the XY plane. Exact for straight segments. */
static bool offset_knots(const SplineKnots &in,
                         const float distance,
                         SplineKnots &r_out,
                         const float miter_limit = 8.0f)
{
  const Span<Knot> knots = in.knots;
  const bool cyclic = in.cyclic;
  const int n = knots.size();
  if (n < 2 || std::abs(distance) < 1e-12f) {
    return false;
  }
  /* Resolved handles, as Blender computes vector handles. */
  Array<float3> hl(n), hr(n);
  for (const int i : IndexRange(n)) {
    hl[i] = knots[i].hl;
    hr[i] = knots[i].hr;
    if (knots[i].hlt == HD_VECT) {
      hl[i] = (cyclic || i > 0) ? knots[i].co + (knots[(i - 1 + n) % n].co - knots[i].co) / 3.0f :
                                  knots[i].co;
    }
    if (knots[i].hrt == HD_VECT) {
      hr[i] = (cyclic || i < n - 1) ? knots[i].co + (knots[(i + 1) % n].co - knots[i].co) / 3.0f :
                                      knots[i].co;
    }
  }

  Array<float3> moved(n);
  for (const int i : IndexRange(n)) {
    const bool has_prev = cyclic || i > 0;
    const bool has_next = cyclic || i < n - 1;
    float3 t_in = knots[i].co - hl[i];
    if (math::length_squared(t_in) < 1e-16f && has_prev) {
      t_in = knots[i].co - knots[(i - 1 + n) % n].co;
    }
    float3 t_out = hr[i] - knots[i].co;
    if (math::length_squared(t_out) < 1e-16f && has_next) {
      t_out = knots[(i + 1) % n].co - knots[i].co;
    }
    t_in.z = 0.0f;
    t_out.z = 0.0f;
    if (!has_prev) {
      t_in = t_out;
    }
    if (!has_next) {
      t_out = t_in;
    }
    if (math::length_squared(t_in) < 1e-16f) {
      t_in = float3(1.0f, 0.0f, 0.0f);
    }
    if (math::length_squared(t_out) < 1e-16f) {
      t_out = t_in;
    }
    const float3 n_in = perp_xy(math::normalize(t_in));
    const float3 n_out = perp_xy(math::normalize(t_out));
    float3 miter = n_in + n_out;
    float scale;
    if (math::length_squared(miter) < 1e-12f) {
      /* Doubling back on itself: nothing sensible to miter to. */
      miter = n_out;
      scale = distance;
    }
    else {
      miter = math::normalize(miter);
      float denom = math::dot(miter, n_in);
      if (std::abs(denom) < 1.0f / miter_limit) {
        denom = std::copysign(1.0f / miter_limit, denom != 0.0f ? denom : 1.0f);
      }
      scale = distance / denom;
    }
    moved[i] = knots[i].co + miter * scale;
  }

  r_out.cyclic = cyclic;
  r_out.knots.clear();
  for (const int i : IndexRange(n)) {
    Knot k = knots[i];
    k.co = k.hl = k.hr = moved[i];
    k.sel = true;
    r_out.knots.append(k);
  }
  for (const int i : IndexRange(cyclic ? n : n - 1)) {
    const int j = (i + 1) % n;
    const float old_chord = math::distance(knots[j].co, knots[i].co);
    const float new_chord = math::distance(moved[j], moved[i]);
    const float s = old_chord > 1e-9f ? new_chord / old_chord : 1.0f;
    r_out.knots[i].hr = moved[i] + (hr[i] - knots[i].co) * s;
    r_out.knots[j].hl = moved[j] + (hl[j] - knots[j].co) * s;
  }
  if (!cyclic) {
    r_out.knots[0].hl = moved[0] + (hl[0] - knots[0].co);
    r_out.knots[n - 1].hr = moved[n - 1] + (hr[n - 1] - knots[n - 1].co);
  }
  return true;
}

/** Rotation that turns the plane the knots lie in into the XY plane; false when already flat.
 * A spline drawn on a wall lies in a vertical plane even when its object is not rotated, so the
 * offset is made in the spline's own plane. */
static bool spline_plane_rotation(const Span<Knot> knots, const bool cyclic, float3x3 &r_rot)
{
  /* The points with their handles (an arc can have only two points), relative to the first one so
   * that it does not matter how far they are from the origin. */
  Vector<float3> points;
  for (const Segment &seg : knot_segments(knots, cyclic)) {
    points.append(seg.p[0] - knots[0].co);
    points.append(seg.p[1] - knots[0].co);
    points.append(seg.p[2] - knots[0].co);
  }
  if (!cyclic && !knots.is_empty()) {
    points.append(knots.last().co - knots[0].co);
  }
  const int n = points.size();
  if (n < 3) {
    return false;
  }
  float3 normal(0.0f);
  float size_sq = 0.0f;
  for (const int i : IndexRange(n)) {
    normal += math::cross(points[i], points[(i + 1) % n]);
    size_sq = std::max(size_sq, math::length_squared(points[i]));
  }
  if (math::length(normal) < 1e-5f * size_sq) {
    /* Nearly straight, or both sides cancel out (a Z shape): the plane through the first point and
     * the two others that spread the most. */
    int far = 0;
    for (const int i : IndexRange(n)) {
      if (math::length_squared(points[i]) > math::length_squared(points[far])) {
        far = i;
      }
    }
    normal = float3(0.0f);
    for (const int i : IndexRange(n)) {
      const float3 cross = math::cross(points[i], points[far]);
      if (math::length_squared(cross) > math::length_squared(normal) * 1.0001f) {
        normal = cross;
      }
    }
  }
  if (math::length(normal) <= 1e-5f * size_sq) {
    return false;
  }
  normal = math::normalize(normal);
  if (std::abs(normal.z) > 0.9999f) {
    if (normal.z > 0.0f) {
      return false;
    }
    r_rot = math::from_rotation<float3x3>(math::AxisAngle(math::AxisSigned::X_POS, float(M_PI)));
    return true;
  }
  const float3 z(0.0f, 0.0f, 1.0f);
  rotation_between_vecs_to_mat3(r_rot.ptr(), normal, z);
  return true;
}

static SplineKnots transform_knots(const SplineKnots &in, const float3x3 &m)
{
  SplineKnots out = in;
  for (Knot &k : out.knots) {
    k.co = m * k.co;
    k.hl = m * k.hl;
    k.hr = m * k.hr;
  }
  return out;
}

static SplineKnots reversed_ring(const SplineKnots &first, const SplineKnots &second)
{
  /* `first` forwards, then `second` backwards, as one closed spline. */
  SplineKnots ring;
  ring.cyclic = true;
  ring.knots = first.knots;
  for (int i = second.knots.size() - 1; i >= 0; i--) {
    Knot k = second.knots[i];
    std::swap(k.hl, k.hr);
    std::swap(k.hlt, k.hrt);
    ring.knots.append(k);
  }
  return ring;
}

struct OutlineResult {
  bool has_replacement = false;
  SplineKnots replacement;
  Vector<SplineKnots> extras;
};

static void outline_flat(const SplineKnots &in,
                         const float distance,
                         const bool center,
                         const bool close_ends,
                         OutlineResult &r)
{
  if (center) {
    SplineKnots inner, outer;
    if (!offset_knots(in, -distance * 0.5f, inner) || !offset_knots(in, distance * 0.5f, outer)) {
      return;
    }
    if (in.cyclic || !close_ends) {
      r.has_replacement = true;
      r.replacement = inner;
      r.extras.append(outer);
      return;
    }
    r.extras.append(reversed_ring(inner, outer));
    return;
  }
  SplineKnots offset;
  if (!offset_knots(in, distance, offset)) {
    return;
  }
  if (in.cyclic || !close_ends) {
    r.extras.append(offset);
    return;
  }
  SplineKnots original = in;
  for (Knot &k : original.knots) {
    k.sel = true;
  }
  r.extras.append(reversed_ring(original, offset));
}

static OutlineResult outline_result(const SplineKnots &in,
                                    const float distance,
                                    const bool center,
                                    const bool close_ends)
{
  OutlineResult r;
  float3x3 rot;
  if (!spline_plane_rotation(in.knots, in.cyclic, rot)) {
    outline_flat(in, distance, center, close_ends, r);
    return r;
  }
  const float3x3 inv = math::transpose(rot);
  outline_flat(transform_knots(in, rot), distance, center, close_ends, r);
  if (r.has_replacement) {
    r.replacement = transform_knots(r.replacement, inv);
  }
  for (SplineKnots &extra : r.extras) {
    extra = transform_knots(extra, inv);
  }
  return r;
}

static wmOperatorStatus outline_exec(bContext *C, wmOperator *op)
{
  const float distance = RNA_float_get(op->ptr, "distance");
  const bool center = RNA_boolean_get(op->ptr, "center");
  const bool close_ends = RNA_boolean_get(op->ptr, "close_ends");

  Vector<EditSource> sources = edit_sources(C);
  if (sources.is_empty()) {
    BKE_report(op->reports, RPT_WARNING, "Select a spline first");
    return OPERATOR_CANCELLED;
  }
  int created = 0;
  for (EditSource &source : sources) {
    Curve *cu = id_cast<Curve *>(source.ob->data);
    ListBaseT<Nurb> *nurbs = object_editcurve_get(source.ob);
    bool changed = false;
    for (const int s : source.nurbs.index_range()) {
      Nurb *nu = source.nurbs[s];
      const SplineKnots &spline = source.splines[s];
      OutlineResult r = outline_result(spline, distance, center, close_ends);
      if (!r.has_replacement && r.extras.is_empty()) {
        continue;
      }
      for (const SplineKnots &extra : r.extras) {
        Nurb *new_nu = BKE_nurb_duplicate(nu);
        write_nurb(cu, new_nu, extra);
        BLI_addtail(nurbs, new_nu);
        created++;
      }
      if (r.has_replacement) {
        SplineKnots replacement = r.replacement;
        for (Knot &k : replacement.knots) {
          k.sel = false;
        }
        write_nurb(cu, nu, replacement);
      }
      else if (!spline.cyclic && close_ends && !center) {
        /* The ring includes the original: it replaces it. */
        const int index = BLI_findindex(nurbs, nu);
        if (cu->actnu == index) {
          cu->actnu = CU_ACT_NONE;
        }
        else if (cu->actnu > index) {
          cu->actnu--;
        }
        BLI_remlink(nurbs, nu);
        move_shape_key_points(cu, nu, {});
        BKE_nurb_free(nu);
      }
      else {
        /* The original stays, unselected, next to its outline. */
        SplineKnots kept = spline;
        for (Knot &k : kept.knots) {
          k.sel = false;
        }
        write_nurb(cu, nu, kept);
      }
      changed = true;
    }
    if (changed) {
      BKE_curve_nurb_vert_active_validate(cu);
      DEG_id_tag_update(&cu->id, 0);
      WM_event_add_notifier(C, NC_GEOM | ND_DATA, cu);
    }
  }
  if (!created) {
    BKE_report(op->reports,
               RPT_WARNING,
               std::abs(distance) < 1e-9f ? "Distance is 0" : "Outline produced nothing");
    return OPERATOR_CANCELLED;
  }
  const std::string message = "Outlined " + std::to_string(created) +
                              (created == 1 ? " spline" : " splines");
  BKE_report(op->reports, RPT_INFO, message.c_str());
  return OPERATOR_FINISHED;
}

static void outline_preview(DragData *dd, wmOperator *op)
{
  RNA_float_set(op->ptr, "distance", dd->amount);
  const bool center = RNA_boolean_get(op->ptr, "center");
  const bool close_ends = RNA_boolean_get(op->ptr, "close_ends");
  dd->preview.clear();
  for (const int o : dd->sources.index_range()) {
    for (const SplineKnots &spline : dd->sources[o].splines) {
      const OutlineResult r = outline_result(spline, dd->amount, center, close_ends);
      const int64_t first = dd->preview.size();
      if (r.has_replacement) {
        tessellate_knots(r.replacement.knots, r.replacement.cyclic, 12, dd->preview);
      }
      for (const SplineKnots &extra : r.extras) {
        tessellate_knots(extra.knots, extra.cyclic, 12, dd->preview);
      }
      for (Vector<float3> &line : dd->preview.as_mutable_span().drop_front(first)) {
        for (float3 &co : line) {
          co = math::transform_point(dd->matrices[o], co);
        }
      }
    }
  }
  ED_region_tag_redraw(dd->region);
}

static void outline_status(bContext *C, wmOperator *op, DragData *dd)
{
  Scene *scene = CTX_data_scene(C);
  char value[NUM_STR_REP_LEN];
  if (hasNumInput(&dd->num)) {
    outputNumInput(&dd->num, value, scene->unit);
  }
  else {
    BKE_unit_value_as_string(value,
                             sizeof(value),
                             double(dd->amount) * scene->unit.scale_length,
                             4,
                             B_UNIT_LENGTH,
                             scene->unit,
                             false,
                             true);
  }
  char header[256];
  SNPRINTF(header, "%s: %s", IFACE_("Outline Distance"), value);
  ED_area_status_text(dd->area, header);

  WorkspaceStatus status(C);
  status.item(IFACE_("Confirm"), ICON_MOUSE_LMB, ICON_EVENT_RETURN);
  status.item(IFACE_("Cancel"), ICON_MOUSE_RMB, ICON_EVENT_ESC);
  status.item(IFACE_("Precision"), ICON_EVENT_SHIFT);
  status.item_bool(IFACE_("Center"), RNA_boolean_get(op->ptr, "center"), ICON_EVENT_C);
  status.item_bool(IFACE_("Close Ends"), RNA_boolean_get(op->ptr, "close_ends"), ICON_EVENT_E);
}

static wmOperatorStatus outline_invoke(bContext *C, wmOperator *op, const wmEvent *event)
{
  if (!RNA_boolean_get(op->ptr, "interactive")) {
    return outline_exec(C, op);
  }
  DragData *dd = drag_begin(C, op, event, true);
  if (dd == nullptr) {
    return OPERATOR_CANCELLED;
  }
  if (dd->sources.is_empty()) {
    drag_exit(C, op);
    BKE_report(op->reports, RPT_WARNING, "Select a spline first");
    return OPERATOR_CANCELLED;
  }
  dd->amount = RNA_float_get(op->ptr, "distance");
  outline_preview(dd, op);
  outline_status(C, op, dd);
  WM_event_add_modal_handler(C, op);
  return OPERATOR_RUNNING_MODAL;
}

static wmOperatorStatus outline_modal(bContext *C, wmOperator *op, const wmEvent *event)
{
  DragData *dd = static_cast<DragData *>(op->customdata);
  if (is_navigation(event)) {
    return OPERATOR_PASS_THROUGH;
  }
  if (event->val == KM_PRESS && handleNumInput(C, &dd->num, event)) {
    float value = dd->amount;
    applyNumInput(&dd->num, &value);
    dd->amount = value;
    outline_preview(dd, op);
    outline_status(C, op, dd);
    return OPERATOR_RUNNING_MODAL;
  }
  switch (event->type) {
    case MOUSEMOVE:
    case INBETWEEN_MOUSEMOVE: {
      const int dx = event->xy[0] - dd->last_x;
      dd->last_x = event->xy[0];
      if (!hasNumInput(&dd->num)) {
        const float step = (event->modifier & KM_SHIFT) ? 0.1f : 1.0f;
        dd->amount += dx * dd->scale * step;
        outline_preview(dd, op);
        outline_status(C, op, dd);
      }
      break;
    }
    case EVT_CKEY:
    case EVT_EKEY:
      if (event->val == KM_PRESS) {
        const char *prop = event->type == EVT_CKEY ? "center" : "close_ends";
        RNA_boolean_set(op->ptr, prop, !RNA_boolean_get(op->ptr, prop));
        outline_preview(dd, op);
        outline_status(C, op, dd);
      }
      break;
    case LEFTMOUSE:
    case EVT_RETKEY:
    case EVT_PADENTER:
    case EVT_SPACEKEY:
      if (event->val == KM_PRESS) {
        RNA_float_set(op->ptr, "distance", dd->amount);
        drag_exit(C, op);
        return outline_exec(C, op);
      }
      break;
    case RIGHTMOUSE:
    case EVT_ESCKEY:
      if (event->val == KM_PRESS) {
        drag_exit(C, op);
        return OPERATOR_CANCELLED;
      }
      break;
    default:
      break;
  }
  return OPERATOR_RUNNING_MODAL;
}

void CURVE_OT_bezier_line_outline(wmOperatorType *ot)
{
  ot->name = "Outline";
  ot->idname = "CURVE_OT_bezier_line_outline";
  ot->description = "Create a parallel copy of the selected splines, in their own plane";
  ot->invoke = outline_invoke;
  ot->modal = outline_modal;
  ot->exec = outline_exec;
  ot->cancel = fillet_cancel;
  ot->poll = bezier_edit_poll;
  ot->flag = OPTYPE_REGISTER | OPTYPE_UNDO | OPTYPE_GRAB_CURSOR_X | OPTYPE_BLOCKING;

  PropertyRNA *prop = RNA_def_float_distance(ot->srna,
                                             "distance",
                                             0.1f,
                                             -FLT_MAX,
                                             FLT_MAX,
                                             "Distance",
                                             "Offset distance in the spline's plane",
                                             -10.0f,
                                             10.0f);
  RNA_def_property_ui_range(prop, -10.0f, 10.0f, 1, 4);
  RNA_def_boolean(ot->srna,
                  "center",
                  false,
                  "Center",
                  "Offset both ways by half, keeping the original centred");
  RNA_def_boolean(ot->srna,
                  "close_ends",
                  true,
                  "Close Ends",
                  "On open splines, join the two ends into one closed shape");
  prop = RNA_def_boolean(ot->srna,
                         "interactive",
                         true,
                         "Interactive",
                         "Drag in the viewport instead of applying the distance at once");
  RNA_def_property_flag(prop, PROP_HIDDEN | PROP_SKIP_SAVE);
}

/** \} */

}  // namespace blender
