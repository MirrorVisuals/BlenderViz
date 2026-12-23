/* SPDX-FileCopyrightText: 2026 BlenderViz
 *
 * SPDX-License-Identifier: Apache-2.0 */

#include "scene/camera_lens.h"

#include "kernel/camera/lens.h"

#include "util/log.h"

CCL_NAMESPACE_BEGIN

/* One row of a lens prescription, listed from the front (scene side) to the back, in mm.
 * radius: radius of curvature, positive when the centre is towards the film (0 = flat or stop).
 * thickness: distance to the next surface.
 * n_d, abbe: glass after this surface (n_d = 1 for air, 0 marks the aperture stop).
 * diameter: clear aperture. */
struct LensRow {
  float radius;
  float thickness;
  float n_d;
  float abbe;
  float diameter;
  float cyl = 0.0f; /* 1: cylinder, curved only in lens y (the image horizontal). */
};

/* Double Gauss: the classic standard lens, about f/2. */
static const LensRow lens_double_gauss[] = {
    {29.475f, 3.76f, 1.670f, 47.1f, 25.2f},
    {84.83f, 0.12f, 1.0f, 0.0f, 25.2f},
    {19.275f, 4.025f, 1.670f, 47.1f, 23.0f},
    {40.77f, 3.275f, 1.699f, 30.1f, 23.0f},
    {12.75f, 5.705f, 1.0f, 0.0f, 18.0f},
    {0.0f, 4.5f, 0.0f, 0.0f, 17.1f},
    {-14.495f, 1.18f, 1.603f, 38.0f, 17.0f},
    {40.77f, 6.065f, 1.658f, 57.3f, 20.0f},
    {-20.385f, 0.19f, 1.0f, 0.0f, 20.0f},
    {437.065f, 3.22f, 1.717f, 47.9f, 20.0f},
    {-39.73f, 0.0f, 1.0f, 0.0f, 20.0f},
};

/* Wide angle (about 38 degree half field), about f/4. */
static const LensRow lens_wide[] = {
    {35.98738f, 1.21638f, 1.540f, 59.0f, 23.716f},
    {11.69718f, 9.9957f, 1.0f, 0.0f, 17.996f},
    {13.08714f, 5.12622f, 1.772f, 49.6f, 12.364f},
    {-22.63294f, 1.76924f, 1.617f, 36.6f, 9.812f},
    {71.05802f, 0.8184f, 1.0f, 0.0f, 9.152f},
    {0.0f, 2.27766f, 0.0f, 0.0f, 8.756f},
    {-9.58584f, 2.43254f, 1.617f, 36.6f, 8.184f},
    {-11.28864f, 0.11506f, 1.0f, 0.0f, 9.152f},
    {-166.7765f, 3.09606f, 1.713f, 53.9f, 10.648f},
    {-7.5911f, 1.32682f, 1.805f, 25.4f, 11.44f},
    {-16.7662f, 3.98068f, 1.0f, 0.0f, 12.276f},
    {-7.70286f, 1.21638f, 1.617f, 36.6f, 13.42f},
    {-11.97328f, 0.0f, 1.0f, 0.0f, 17.996f},
};

/* Three element triplet, about f/4.5: soft corners and strong vintage aberrations. */
static const LensRow lens_triplet[] = {
    {22.01359f, 3.25896f, 1.6204f, 60.3f, 20.0f},
    {-435.76044f, 6.00755f, 1.0f, 0.0f, 20.0f},
    {-22.21328f, 0.99997f, 1.6200f, 36.4f, 15.0f},
    {20.29192f, 2.0f, 1.0f, 0.0f, 15.0f},
    {0.0f, 2.75041f, 0.0f, 0.0f, 10.4f},
    {79.6836f, 2.95208f, 1.6204f, 60.3f, 17.0f},
    {-18.39533f, 0.0f, 1.0f, 0.0f, 17.0f},
};

/* Anamorphic lens, front to back:
 * - a spherical focus element (its curvature is solved for the focus distance, like the front
 *   focus group of cinema anamorphics, so the cylinders always see parallel light);
 * - a negative and a positive cylinder: a reversed Galilean telescope that works in one direction
 *   only and widens the horizontal view by the squeeze factor. The gap between them is solved
 *   so the group is afocal. The positive one is flat on the front, which keeps its spherical
 *   aberration (horizontal smear) low;
 * - the Double Gauss. */
#define LENS_FOCUS_N 1.517f

static int lens_anamorphic_rows(const float squeeze, LensRow *out)
{
  const float n = 1.62f, abbe = 60.3f;
  /* Weaker cylinders for small squeeze factors keep the gap near 40 mm and the off-axis
   * aberrations low. */
  const float f_neg = clamp(40.0f / (squeeze - 1.0f), 40.0f, 160.0f);
  const float f_pos = f_neg * squeeze;
  const float r_neg = 2.0f * (n - 1.0f) * f_neg; /* Biconcave and biconvex, thin lens. */
  const float r_pos = 2.0f * (n - 1.0f) * f_pos;
  int k = 0;
  out[k++] = {0.0f, 3.0f, LENS_FOCUS_N, 64.2f, 52.0f, 0.0f};
  out[k++] = {0.0f, 3.0f, 1.0f, 0.0f, 52.0f, 0.0f};
  out[k++] = {-r_neg, 2.5f, n, abbe, 46.0f, 1.0f};
  out[k++] = {r_neg, f_pos - f_neg, 1.0f, 0.0f, 46.0f, 1.0f};
  out[k++] = {0.0f, 5.0f, n, abbe, 42.0f, 1.0f};
  out[k++] = {-0.5f * r_pos, 4.0f, 1.0f, 0.0f, 42.0f, 1.0f};
  const int num_dg = sizeof(lens_double_gauss) / sizeof(LensRow);
  for (int i = 0; i < num_dg; i++) {
    out[k++] = lens_double_gauss[i];
  }
  return k;
}

/* Copies the prescription of a design into `out` (at least LENS_MAX_SURFACES rows). */
static int lens_design_rows(const int design, const float squeeze, LensRow *out)
{
  const LensRow *rows;
  int num;
  switch (design) {
    case LENS_DESIGN_WIDE:
      rows = lens_wide;
      num = sizeof(lens_wide) / sizeof(LensRow);
      break;
    case LENS_DESIGN_TRIPLET:
      rows = lens_triplet;
      num = sizeof(lens_triplet) / sizeof(LensRow);
      break;
    case LENS_DESIGN_ANAMORPHIC:
      return lens_anamorphic_rows(max(squeeze, 1.01f), out);
    case LENS_DESIGN_DOUBLE_GAUSS:
    default:
      rows = lens_double_gauss;
      num = sizeof(lens_double_gauss) / sizeof(LensRow);
      break;
  }
  for (int i = 0; i < num; i++) {
    out[i] = rows[i];
  }
  return num;
}

bool LensParams::operator==(const LensParams &o) const
{
  return design == o.design && focal_mm == o.focal_mm && fstop == o.fstop &&
         focus_m == o.focus_m && film_radius == o.film_radius && blades == o.blades &&
         blades_rotation == o.blades_rotation && coating == o.coating &&
         use_dispersion == o.use_dispersion && use_flare == o.use_flare &&
         flare_boost == o.flare_boost && flare_strength == o.flare_strength &&
         squeeze == o.squeeze && flare_method == o.flare_method &&
         flare_threshold == o.flare_threshold;
}

/* Kernel surfaces from the prescription, rear vertex at z = 0, scaled. */
static int lens_fill_surfaces(const LensRow *rows, const int num, const float scale, KernelLens &L)
{
  float total = 0.0f;
  for (int k = 0; k < num - 1; k++) {
    total += rows[k].thickness;
  }

  int stop_index = -1;
  float z_prescription = 0.0f;
  for (int k = 0; k < num; k++) {
    const int i = num - 1 - k;
    const LensRow &row = rows[k];
    const bool is_stop = (row.n_d == 0.0f);
    L.surf_geom[i] = make_float4((total - z_prescription) * scale,
                                 row.radius * scale,
                                 0.5f * row.diameter * scale,
                                 is_stop ? 1.0f : 0.0f);
    /* Medium in front of kernel surface i = medium before prescription row k. */
    const float n_front = (k == 0) ? 1.0f : max(rows[k - 1].n_d, 1.0f);
    const float abbe_front = (k == 0 || rows[k - 1].n_d <= 1.0f) ? 0.0f : rows[k - 1].abbe;
    L.surf_glass[i] = make_float4(n_front, abbe_front, row.cyl, 0.0f);
    if (is_stop) {
      stop_index = i;
    }
    z_prescription += row.thickness;
  }
  L.num_surfaces = num;
  return stop_index;
}

/* Deterministic trace at the d line without apertures, from surface `from` to `to` inclusive. */
static bool lens_paraxial_trace(
    const KernelLens &L, float3 &P, float3 &D, const int from, const int to, const int dir)
{
  for (int i = from; dir > 0 ? i <= to : i >= to; i += dir) {
    float3 hit, N;
    if (!lens_intersect(&L, i, P, D, &hit, &N, false)) {
      return false;
    }
    P = hit;
    const float n_front = lens_medium_front(&L, i, 587.6f);
    const float n_rear = lens_medium_rear(&L, i, 587.6f);
    const float n1 = (dir > 0) ? n_rear : n_front;
    const float n2 = (dir > 0) ? n_front : n_rear;
    if (n1 == n2) {
      continue;
    }
    const float cos1 = -dot(N, D);
    const float eta = n1 / n2;
    const float k = 1.0f - eta * eta * (1.0f - cos1 * cos1);
    if (k < 0.0f) {
      return false;
    }
    D = normalize(eta * D + (eta * cos1 - sqrtf(k)) * N);
  }
  return true;
}

/* Where a ray line crosses the optical axis (in the xz plane). */
static float lens_axis_crossing(const float3 P, const float3 D)
{
  return P.z - P.x * D.z / D.x;
}

/* Effective focal length: a parallel ray from the front, at a small height. */
static float lens_efl(const KernelLens &L)
{
  const int n = L.num_surfaces;
  const float h = 0.01f * L.surf_geom[n - 1].z;
  float3 P = make_float3(h, 0.0f, L.surf_geom[n - 1].x + 10.0f);
  float3 D = make_float3(0.0f, 0.0f, -1.0f);
  if (!lens_paraxial_trace(L, P, D, n - 1, 0, -1) || D.x >= 0.0f) {
    return 0.0f;
  }
  return h * fabsf(D.z) / -D.x;
}

static void lens_scale(KernelLens &L, const float s)
{
  for (int i = 0; i < L.num_surfaces; i++) {
    L.surf_geom[i].x *= s;
    L.surf_geom[i].y *= s;
    L.surf_geom[i].z *= s;
  }
}

/* Exit slope (dy/dz) of a parallel ray through the front `count` surfaces, in the y plane:
 * zero when that group is afocal. */
static float lens_front_group_slope(const KernelLens &L, const int count)
{
  const int n = L.num_surfaces;
  const float h = 0.01f * L.surf_geom[n - 1].z;
  float3 P = make_float3(0.0f, h, L.surf_geom[n - 1].x + 10.0f);
  float3 D = make_float3(0.0f, 0.0f, -1.0f);
  if (!lens_paraxial_trace(L, P, D, n - 1, n - count, -1)) {
    return 1.0f;
  }
  return D.y / D.z;
}

/* Move the front `count_moving` surfaces along z (changes the gap behind them). */
static void lens_shift_front(KernelLens &L, const int count_moving, const float dz)
{
  const int n = L.num_surfaces;
  for (int i = n - count_moving; i < n; i++) {
    L.surf_geom[i].x += dz;
  }
}

float lens_widest_fstop(const int design)
{
  LensRow rows[LENS_MAX_SURFACES];
  const int num = lens_design_rows(design, 2.0f, rows);
  KernelLens L = {};
  const int stop = lens_fill_surfaces(rows, num, 1.0f, L);
  const float efl = lens_efl(L);
  if (stop < 0 || efl <= 0.0f) {
    return 0.0f;
  }
  const int n = L.num_surfaces;
  const float h = 0.01f * L.surf_geom[n - 1].z;
  float3 P = make_float3(h, 0.0f, L.surf_geom[n - 1].x + 10.0f);
  float3 D = make_float3(0.0f, 0.0f, -1.0f);
  if (!lens_paraxial_trace(L, P, D, n - 1, stop, -1)) {
    return 0.0f;
  }
  const float ep_radius = L.surf_geom[stop].z * h / fabsf(P.x);
  return efl / (2.0f * ep_radius);
}

bool lens_build(const LensParams &params, KernelLens &r_lens)
{
  KernelLens &L = r_lens;
  L = {};

  if (params.design <= LENS_DESIGN_NONE || params.design >= LENS_DESIGN_NUM) {
    return false;
  }

  LensRow rows[LENS_MAX_SURFACES + 8];
  const int num = lens_design_rows(params.design, params.squeeze, rows);
  if (num > LENS_MAX_SURFACES) {
    return false;
  }
  const bool anamorphic = params.design == LENS_DESIGN_ANAMORPHIC;

  /* Scale the design to the focal length. */
  int stop = lens_fill_surfaces(rows, num, 1.0f, L);
  if (anamorphic) {
    /* Make the cylinder group afocal at infinity: solve the gap between the two cylinders. */
    /* Moving the focus element and the negative cylinder together changes only the gap. */
    float lo = -0.8f * rows[3].thickness, hi = 2.0f * rows[3].thickness;
    lens_shift_front(L, 4, lo);
    float s_lo = lens_front_group_slope(L, 6);
    lens_shift_front(L, 4, -lo);
    lens_shift_front(L, 4, hi);
    const float s_hi = lens_front_group_slope(L, 6);
    lens_shift_front(L, 4, -hi);
    if (s_lo * s_hi > 0.0f) {
      LOG_WARNING << "Physical lens: anamorphic group cannot be made afocal";
      L.num_surfaces = 0;
      return false;
    }
    for (int it = 0; it < 60; it++) {
      const float mid = 0.5f * (lo + hi);
      lens_shift_front(L, 4, mid);
      const float s_mid = lens_front_group_slope(L, 6);
      lens_shift_front(L, 4, -mid);
      if (s_mid * s_lo > 0.0f) {
        lo = mid;
        s_lo = s_mid;
      }
      else {
        hi = mid;
      }
    }
    lens_shift_front(L, 4, 0.5f * (lo + hi));
  }
  const float efl0 = lens_efl(L);
  if (stop < 0 || efl0 <= 0.0f) {
    LOG_WARNING << "Physical lens: design does not focus";
    L.num_surfaces = 0;
    return false;
  }
  lens_scale(L, params.focal_mm / efl0);
  const int n = L.num_surfaces;
  const float efl = lens_efl(L);

  /* Aperture stop from the f-number: entrance pupil diameter = f / N. */
  {
    const float h = 0.01f * L.surf_geom[n - 1].z;
    float3 P = make_float3(h, 0.0f, L.surf_geom[n - 1].x + 10.0f);
    float3 D = make_float3(0.0f, 0.0f, -1.0f);
    if (!lens_paraxial_trace(L, P, D, n - 1, stop, -1)) {
      L.num_surfaces = 0;
      return false;
    }
    const float stop_per_pupil = fabsf(P.x) / h;
    const float ep_radius = efl / (2.0f * max(params.fstop, 0.5f));
    const float stop_r = min(ep_radius * stop_per_pupil, L.surf_geom[stop].z);
    L.surf_geom[stop].z = stop_r;
    L.stop_radius = stop_r;
    L.stop_index = stop;
  }

  /* Entrance pupil: image of the stop centre seen from the front. */
  float entrance_z = L.surf_geom[n - 1].x;
  if (stop < n - 1) {
    float3 P = make_float3(0.0f, 0.0f, L.surf_geom[stop].x);
    float3 D = normalize(make_float3(0.01f, 0.0f, 1.0f));
    if (lens_paraxial_trace(L, P, D, stop + 1, n - 1, 1) && fabsf(D.x) > 1e-9f) {
      entrance_z = lens_axis_crossing(P, D);
    }
  }
  else {
    entrance_z = L.surf_geom[stop].x;
  }

  /* Focus: image of an axial point at the focus distance. */
  float image_z;
  {
    const float front_z = L.surf_geom[n - 1].x;
    const float h = 0.02f * L.surf_geom[n - 1].z;
    /* An anamorphic lens sits at infinity focus; its front element focuses (below). */
    const float object_dist = anamorphic ? 0.0f : params.focus_m * 1000.0f;
    float3 P, D;
    if (object_dist > 1e7f || object_dist <= 0.0f) {
      P = make_float3(h, 0.0f, front_z + 10.0f);
      D = make_float3(0.0f, 0.0f, -1.0f);
    }
    else {
      const float object_z = max(entrance_z + object_dist, front_z + 1.0f);
      P = make_float3(0.0f, 0.0f, object_z);
      D = normalize(make_float3(h, 0.0f, front_z) - P);
    }
    if (!lens_paraxial_trace(L, P, D, n - 1, 0, -1) || fabsf(D.x) < 1e-12f) {
      L.num_surfaces = 0;
      return false;
    }
    image_z = lens_axis_crossing(P, D);
  }
  if (!(image_z < L.surf_geom[0].x)) {
    /* Too close to focus: the image falls inside the lens. */
    LOG_WARNING << "Physical lens: focus distance is too close for this lens";
    L.num_surfaces = 0;
    return false;
  }

  /* Move the film to the image plane (z = 0). */
  for (int i = 0; i < n; i++) {
    L.surf_geom[i].x -= image_z;
  }
  entrance_z -= image_z;

  if (anamorphic) {
    /* Focus with the curvature of the front element: it makes the focus distance look like
     * infinity to the rest of the lens, in both directions. */
    const float object_dist = params.focus_m * 1000.0f;
    auto image_at = [&](const int axis) -> float {
      const float front_z = L.surf_geom[n - 1].x;
      const float h = 0.02f * L.surf_geom[n - 1].z;
      const float3 Ph = axis ? make_float3(0.0f, h, front_z) : make_float3(h, 0.0f, front_z);
      float3 P = make_float3(0.0f, 0.0f, max(entrance_z + object_dist, front_z + 1.0f));
      float3 D = normalize(Ph - P);
      if (!lens_paraxial_trace(L, P, D, n - 1, 0, -1)) {
        return FLT_MAX;
      }
      const float d = axis ? D.y : D.x;
      if (fabsf(d) < 1e-12f) {
        return FLT_MAX;
      }
      return P.z - (axis ? P.y : P.x) * D.z / d;
    };
    if (object_dist > 0.0f && object_dist < 1e7f) {
      const float c_thin = 1.0f / ((LENS_FOCUS_N - 1.0f) * object_dist);
      float lo = 0.0f, hi = 3.0f * c_thin;
      auto set_c = [&](const float c) { L.surf_geom[n - 1].y = (c > 0.0f) ? 1.0f / c : 0.0f; };
      set_c(lo);
      float f_lo = image_at(0);
      set_c(hi);
      const float f_hi = image_at(0);
      if (f_lo != FLT_MAX && f_hi != FLT_MAX && f_lo * f_hi < 0.0f) {
        for (int it = 0; it < 60; it++) {
          const float mid = 0.5f * (lo + hi);
          set_c(mid);
          const float f_mid = image_at(0);
          if (f_mid != FLT_MAX && f_mid * f_lo > 0.0f) {
            lo = mid;
            f_lo = f_mid;
          }
          else {
            hi = mid;
          }
        }
        set_c(0.5f * (lo + hi));
      }
      else {
        set_c(c_thin);
        LOG_WARNING << "Physical lens: anamorphic focus did not converge";
      }
    }
    LOG_INFO << "Physical lens: anamorphic focus element radius " << L.surf_geom[n - 1].y
             << " mm, vertical image at " << image_at(0) << " mm, horizontal image at "
             << image_at(1) << " mm";
  }

  L.focal_mm = params.focal_mm;
  L.entrance_z = entrance_z;
  L.film_radius = max(params.film_radius, 1e-3f);
  L.blades = (params.blades >= 3) ? float(params.blades) : 0.0f;
  /* Lens x is the image vertical for anamorphic lenses: turn the blades back. */
  L.blades_rotation = params.blades_rotation + (anamorphic ? M_PI_2_F : 0.0f);
  L.anamorphic = anamorphic ? 1 : 0;
  L.squeeze = anamorphic ? max(params.squeeze, 1.01f) : 1.0f;
  L.coating = params.coating;
  L.use_dispersion = params.use_dispersion ? 1 : 0;
  L.use_flare = 0;
  L.flare_boost = 1.0f;
  L.flare_boost2 = 1.0f;
  L.flare_strength = params.flare_strength;
  L.rear_z = L.surf_geom[0].x;
  L.rear_radius = L.surf_geom[0].z * 1.1f;
  L.inv_norm = one_float4();

  /* Pupil table: bounds of the rays that get through, per film radius. */
  const int grid = 40;
  const float A = L.rear_radius;
  const float stop_radius = L.surf_geom[L.stop_index].z;
  const float3 rgb = make_float3(550.0f, 550.0f, 550.0f);
  for (int b = 0; b < LENS_PUPIL_BINS; b++) {
    /* Second scan inside the bounds of the first one: with a small aperture the pupil is not
     * much larger than a cell of the full grid, or even falls between the cells. The first scan
     * opens the stop to at least a few cells for that reason. */
    float4 box = make_float4(-A, -A, A, A);
    float2 lo, hi, cell;
    for (int scan = 0; scan < 2; scan++) {
      cell = make_float2(box.z - box.x, box.w - box.y) / float(grid);
      L.surf_geom[L.stop_index].z = (scan == 0) ? max(stop_radius, 0.15f * A) : stop_radius;
      lo = make_float2(FLT_MAX, FLT_MAX);
      hi = make_float2(-FLT_MAX, -FLT_MAX);
      /* A spherical lens is the same at every film angle. An anamorphic one is not: take the
       * union over angles, in the frame of the film point. */
      const int num_angles = anamorphic ? 9 : 1;
      for (int j = 0; j <= 3; j++) {
        const float r = L.film_radius * (float(b) + float(j) / 3.0f) / LENS_PUPIL_BINS;
        for (int ai = 0; ai < num_angles; ai++) {
          const float ang = M_PI_F * float(ai) / float(max(num_angles - 1, 1)) *
                            (anamorphic ? 0.5f : 0.0f);
          const float ca = cosf(ang), sa = sinf(ang);
          for (int mirror = 0; mirror < (anamorphic ? 2 : 1); mirror++) {
            const float sy = mirror ? -1.0f : 1.0f;
            for (int gy = 0; gy < grid; gy++) {
              for (int gx = 0; gx < grid; gx++) {
                /* In the frame where the film point is on +x, then to the lens. */
                const float lx = box.x + (gx + 0.5f) * cell.x;
                const float ly = box.y + (gy + 0.5f) * cell.y;
                if (lx * lx + ly * ly > A * A) {
                  continue;
                }
                const float c = ca, s = sy * sa;
                const float px = c * lx - s * ly;
                const float py = s * lx + c * ly;
                float3 P = make_float3(r * ca, sy * r * sa, 0.0f);
                float3 D = normalize(make_float3(px, py, L.rear_z) - P);
                float3 w = one_float3();
                uint rng = 0;
                int bounces = 0;
                if (lens_trace(&L, &P, &D, 0, 1, 550.0f, rgb, 0, 1.0f, 1.0f, &rng, &w, &bounces) ==
                    LENS_TRACE_FRONT)
                {
                  lo = min(lo, make_float2(lx, ly));
                  hi = max(hi, make_float2(lx, ly));
                }
              }
            }
          }
        }
      }
      if (lo.x > hi.x) {
        break;
      }
      box = make_float4(max(lo.x - cell.x, -A),
                        max(lo.y - cell.y, -A),
                        min(hi.x + cell.x, A),
                        min(hi.y + cell.y, A));
    }
    L.surf_geom[L.stop_index].z = stop_radius;
    if (lo.x <= hi.x) {
      L.pupil[b] = box;
    }
    else {
      L.pupil[b] = zero_float4();
    }
  }

  if (L.pupil[0].z <= L.pupil[0].x) {
    LOG_WARNING << "Physical lens: no light reaches the film centre";
    L.num_surfaces = 0;
    return false;
  }

  /* Exposure: average weight at the film centre without flare or dispersion, so the lens is
   * as bright as the pinhole camera. */
  {
    const int use_dispersion = L.use_dispersion;
    L.use_dispersion = 0;
    const int strata = 96;
    double sum[3] = {0.0, 0.0, 0.0};
    for (int sy = 0; sy < strata; sy++) {
      for (int sx = 0; sx < strata; sx++) {
        const float2 u = make_float2((sx + 0.5f) / strata, (sy + 0.5f) / strata);
        uint rng = hash_uint2(sx, sy);
        float3 P, D;
        const float3 w = lens_generate_ray(&L, make_float2(0.0f, 0.0f), u, &rng, &P, &D);
        sum[0] += w.x;
        sum[1] += w.y;
        sum[2] += w.z;
      }
    }
    L.use_dispersion = use_dispersion;
    float inv[3];
    for (int c = 0; c < 3; c++) {
      const double avg = sum[c] / double(strata * strata);
      if (!(avg > 0.0)) {
        L.num_surfaces = 0;
        return false;
      }
      inv[c] = float(1.0 / avg);
    }
    L.inv_norm = make_float4(inv[0], inv[1], inv[2], 0.0f);
  }

  /* Reflection sampling. The summed reflectance of all surfaces sets how often a ray reflects;
   * scale it so a chosen share of the rays go into reflections (more for flare sampling), and
   * make the second reflection likely since a ray reflected once is lost without it. */
  {
    float sum_R = 0.0f;
    for (int i = 0; i < n; i++) {
      const float n_front = lens_medium_front(&L, i, 550.0f);
      const float n_rear = lens_medium_rear(&L, i, 550.0f);
      if (n_front != n_rear) {
        sum_R += lens_fresnel(n_rear, n_front, 1.0f, L.coating, 550.0f);
      }
    }
    sum_R = max(sum_R, 1e-5f);
    const float share = clamp(0.02f * params.flare_boost, 0.01f, 0.6f);
    L.flare_boost = share / sum_R;
    L.flare_boost2 = 0.6f / sum_R;
  }

  L.use_flare = params.use_flare ? 1 : 0;
  L.ghost_pass = (params.use_flare && params.flare_method == 1) ? 1 : 0;
  L.ghost_threshold = params.flare_threshold;
  if (L.ghost_pass) {
    L.use_flare = 0;
  }

  LOG_INFO << "Physical lens: squeeze " << L.squeeze << ", design " << params.design << ", f " << efl << " mm, stop radius "
           << L.stop_radius << " mm, back focus " << L.rear_z << " mm, entrance pupil "
           << L.entrance_z << " mm";
  return true;
}

CCL_NAMESPACE_END
