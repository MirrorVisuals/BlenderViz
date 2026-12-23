/* SPDX-FileCopyrightText: 2026 BlenderViz
 *
 * SPDX-License-Identifier: Apache-2.0 */

/* Ghost pass of the physical lens.
 *
 * Sampling ghosts in the render kernel needs a ray that leaves the film, reflects twice and then
 * happens to hit a small bright light: rare events, so small lights give noisy, blotchy ghosts.
 * Here the light goes the other way. The bright parts of the finished image are grouped into
 * sources; for each source and each pair of reflecting surfaces a dense grid of rays enters the
 * front element from the source direction, reflects at the two surfaces and lands on the film.
 * Each grid cell becomes a small quad on the image that carries its share of the light, so the
 * ghost comes out clean, with the shape of the aperture, the lens vignetting and the per-channel
 * coating colours and dispersion.
 *
 * The light is calibrated against the direct image: the source pixels hold what came straight
 * through the lens, so a ghost gets source energy * (ghost transmission / direct transmission). */

#include "scene/camera_lens.h"

#include "kernel/camera/lens.h"

#include "util/atomic.h"
#include "util/log.h"
#include "util/tbb.h"
#include "util/time.h"
#include "util/vector.h"

#include <algorithm>
#include <atomic>

CCL_NAMESPACE_BEGIN

namespace {

struct GhostSource {
  float3 energy; /* Sum of pixel values (per channel) of the source. */
  float3 dir_in; /* Light direction in lens space, travelling into the lens. */
  float3 plane_center;
  float3 direct; /* Direct transmission per channel (area weighted). */
  float2 raster;
  int level; /* 0: fine block, 1: coarse block. */
  int grid;
};

/* Out of focus ghosts are made of cells hundreds of pixels wide. Those are drawn into smaller
 * copies of the image, each half the size of the one before, that are added up at the end: the
 * same soft light for a small part of the work. */
struct GhostImage {
  static constexpr int MAX_LEVELS = 7;
  int width = 0, height = 0;
  struct Level {
    int width, height;
    vector<float> rgb; /* width * height * 3 */
    std::atomic<bool> used = false;
  };
  Level levels[MAX_LEVELS];

  void init(const int w, const int h)
  {
    width = w;
    height = h;
    for (int l = 0; l < MAX_LEVELS; l++) {
      levels[l].width = (w + (1 << l) - 1) >> l;
      levels[l].height = (h + (1 << l) - 1) >> l;
      levels[l].rgb.resize(size_t(levels[l].width) * levels[l].height * 3, 0.0f);
    }
  }

  void clear()
  {
    for (Level &level : levels) {
      if (level.used) {
        std::fill(level.rgb.begin(), level.rgb.end(), 0.0f);
        level.used = false;
      }
    }
  }

  /* Add the smaller levels to the full size one. */
  void flatten()
  {
    for (int l = MAX_LEVELS - 1; l > 0; l--) {
      const Level &src = levels[l];
      Level &dst = levels[l - 1];
      if (!src.used) {
        continue;
      }
      dst.used = true;
      parallel_for(0, dst.height, [&](const int y) {
        const float fy = (y + 0.5f) * 0.5f - 0.5f;
        const int iy = int(floorf(fy));
        const float ty = fy - iy;
        const float *row0 = &src.rgb[size_t(clamp(iy, 0, src.height - 1)) * src.width * 3];
        const float *row1 = &src.rgb[size_t(clamp(iy + 1, 0, src.height - 1)) * src.width * 3];
        float *out = &dst.rgb[size_t(y) * dst.width * 3];
        for (int x = 0; x < dst.width; x++) {
          const float fx = (x + 0.5f) * 0.5f - 0.5f;
          const int ix = int(floorf(fx));
          const float tx = fx - ix;
          const int x0 = clamp(ix, 0, src.width - 1) * 3;
          const int x1 = clamp(ix + 1, 0, src.width - 1) * 3;
          for (int c = 0; c < 3; c++) {
            out[x * 3 + c] += mix(
                mix(row0[x0 + c], row0[x1 + c], tx), mix(row1[x0 + c], row1[x1 + c], tx), ty);
          }
        }
      });
    }
  }
};

}  // namespace

/* Trace a ray from the scene side through the lens. a < b are the reflecting surfaces, a = -1 for
 * the direct path. Geometry uses lambda_geom, the Fresnel weights lambda_fresnel. Returns false
 * when the ray is blocked.
 *
 * With r_stop the trace ends at the aperture stop, ignores all apertures and only returns the
 * position there. */
static bool ghost_trace(const KernelLens &L,
                        float3 p,
                        float3 d,
                        const float lambda_geom,
                        const float lambda_fresnel,
                        const int a,
                        const int b,
                        float2 *r_film,
                        float *r_weight,
                        float2 *r_stop = nullptr)
{
  const int num = L.num_surfaces;
  int idx = num - 1;
  int dir = -1;
  int phase = (a < 0) ? 2 : 0;
  float w = 1.0f;

  for (int iter = 0; iter < 4 * LENS_MAX_SURFACES; iter++) {
    if (idx < 0) {
      if (dir > 0 || phase != 2 || d.z >= -1e-6f) {
        return false;
      }
      const float t = -p.z / d.z;
      *r_film = make_float2(p.x + t * d.x, p.y + t * d.y);
      *r_weight = w;
      return true;
    }
    if (idx >= num) {
      return false;
    }

    float3 hit, N;
    if (!lens_intersect(&L, idx, p, d, &hit, &N, r_stop == nullptr)) {
      return false;
    }
    p = hit;
    if (r_stop && idx == L.stop_index) {
      *r_stop = make_float2(p.x, p.y);
      return true;
    }

    const float n_front = lens_medium_front(&L, idx, lambda_geom);
    const float n_rear = lens_medium_rear(&L, idx, lambda_geom);
    const float n1 = (dir > 0) ? n_rear : n_front;
    const float n2 = (dir > 0) ? n_front : n_rear;
    if (n1 == n2) {
      idx += dir;
      continue;
    }

    const float cos1 = -dot(N, d);
    const float eta = n1 / n2;
    const float k = 1.0f - eta * eta * (1.0f - cos1 * cos1);

    float R = 1.0f;
    if (k >= 0.0f) {
      const float4 gf = L.surf_glass[idx];
      const float4 gr = (idx == 0) ? make_float4(1.0f, 0.0f, 0.0f, 0.0f) : L.surf_glass[idx - 1];
      const float4 gin = (dir > 0) ? gr : gf;
      const float4 gout = (dir > 0) ? gf : gr;
      R = lens_fresnel(lens_ior(gin.x, gin.y, lambda_fresnel),
                       lens_ior(gout.x, gout.y, lambda_fresnel),
                       cos1,
                       L.coating,
                       lambda_fresnel);
    }

    const bool reflect = (phase == 0 && idx == a) || (phase == 1 && idx == b);
    if (reflect) {
      w *= R;
      d = normalize(d + 2.0f * cos1 * N);
      dir = -dir;
      phase++;
    }
    else {
      if (k < 0.0f) {
        return false;
      }
      w *= 1.0f - R;
      d = normalize(eta * d + (eta * cos1 - sqrtf(k)) * N);
    }
    idx += dir;
  }
  return false;
}

/* Lens film point (mm) to raster position. */
static float2 ghost_film_to_raster(const KernelLens &L,
                                   const ProjectionTransform &cameratoraster,
                                   float2 film)
{
  if (L.anamorphic) {
    film = make_float2(film.y * L.squeeze, -film.x);
  }
  const float2 tan_xy = -film / L.focal_mm;
  const float3 r = transform_perspective(&cameratoraster, make_float3(tan_xy.x, tan_xy.y, 1.0f));
  return make_float2(r.x, r.y);
}

static float2 ghost_raster_to_film(const KernelLens &L,
                                   const ProjectionTransform &rastertocamera,
                                   const float2 raster)
{
  const float3 P = transform_perspective(&rastertocamera, make_float3(raster.x, raster.y, 0.0f));
  float2 film = -make_float2(P.x / P.z, P.y / P.z) * L.focal_mm;
  if (L.anamorphic) {
    film = make_float2(-film.y, film.x / L.squeeze);
  }
  return film;
}

static void ghost_add(GhostImage::Level &img, const int x, const int y, const int c, const float v)
{
  if (x < 0 || y < 0 || x >= img.width || y >= img.height) {
    return;
  }
  atomic_add_and_fetch_float(&img.rgb[(size_t(y) * img.width + x) * 3 + c], v);
}

static void ghost_splat_point(GhostImage::Level &img,
                              const float2 r,
                              const int c,
                              const float energy)
{
  const float fx = r.x - 0.5f;
  const float fy = r.y - 0.5f;
  const int x0 = int(floorf(fx));
  const int y0 = int(floorf(fy));
  const float tx = fx - x0;
  const float ty = fy - y0;
  ghost_add(img, x0, y0, c, energy * (1.0f - tx) * (1.0f - ty));
  ghost_add(img, x0 + 1, y0, c, energy * tx * (1.0f - ty));
  ghost_add(img, x0, y0 + 1, c, energy * (1.0f - tx) * ty);
  ghost_add(img, x0 + 1, y0 + 1, c, energy * tx * ty);
}

static inline float ghost_edge(const float2 a, const float2 b, const float2 p)
{
  return (b.x - a.x) * (p.y - a.y) - (b.y - a.y) * (p.x - a.x);
}

/* Add `density` to the pixels whose centre is in a triangle. */
static void ghost_splat_triangle(GhostImage::Level &img,
                                 const float2 a,
                                 const float2 b,
                                 const float2 c,
                                 const int channel,
                                 const float density)
{
  const float2 v[3] = {a, b, c};
  const float ymin = min(a.y, min(b.y, c.y));
  const float ymax = max(a.y, max(b.y, c.y));
  const int y0 = int(ceilf(clamp(ymin - 0.5f, 0.0f, float(img.height))));
  const int y1 = int(ceilf(clamp(ymax - 0.5f, 0.0f, float(img.height))));
  for (int y = y0; y < y1; y++) {
    const float yc = y + 0.5f;
    float xmin = FLT_MAX, xmax = -FLT_MAX;
    for (int i = 0; i < 3; i++) {
      const float2 p = v[i], q = v[(i + 1) % 3];
      if ((p.y <= yc) != (q.y <= yc)) {
        const float x = p.x + (q.x - p.x) * ((yc - p.y) / (q.y - p.y));
        xmin = min(xmin, x);
        xmax = max(xmax, x);
      }
    }
    if (!(xmin < xmax)) {
      continue;
    }
    const int x0 = int(ceilf(clamp(xmin - 0.5f, 0.0f, float(img.width))));
    const int x1 = int(ceilf(clamp(xmax - 0.5f, 0.0f, float(img.width))));
    float *row = &img.rgb[(size_t(y) * img.width) * 3 + channel];
    for (int x = x0; x < x1; x++) {
      atomic_add_and_fetch_float(row + size_t(x) * 3, density);
    }
  }
}

/* Spread the energy of a grid cell evenly over its quad on the image. */
static void ghost_splat_quad(GhostImage &img, const float2 q[4], const int c, const float energy)
{
  /* The two triangles that are drawn. Not the area of the quad: that is near zero for a folded
   * cell, which would make it far too bright. */
  const float area = 0.5f *
                     (fabsf(ghost_edge(q[0], q[1], q[2])) + fabsf(ghost_edge(q[0], q[2], q[3])));
  float xmin = q[0].x, xmax = q[0].x, ymin = q[0].y, ymax = q[0].y;
  for (int i = 1; i < 4; i++) {
    xmin = min(xmin, q[i].x);
    xmax = max(xmax, q[i].x);
    ymin = min(ymin, q[i].y);
    ymax = max(ymax, q[i].y);
  }
  if (xmax < 0.0f || ymax < 0.0f || xmin > img.width || ymin > img.height) {
    return;
  }
  if (area < 2.0f || (xmax - xmin) < 1.5f || (ymax - ymin) < 1.5f) {
    /* Thin cell (a ghost focused in one direction, like an anamorphic streak): spread the light
     * along its longest diagonal, so it draws as a line and not as dots. */
    float2 p0 = q[0], p1 = q[2];
    if (len_squared(q[3] - q[1]) > len_squared(p1 - p0)) {
      p0 = q[1];
      p1 = q[3];
    }
    const float length = len(p1 - p0);
    const int steps = clamp(int(ceilf(length)), 1, 256);
    GhostImage::Level &level = img.levels[0];
    level.used = true;
    for (int i = 0; i < steps; i++) {
      ghost_splat_point(level, p0 + (p1 - p0) * ((i + 0.5f) / steps), c, energy / steps);
    }
    return;
  }
  /* The smallest level in which the cell is still a good number of pixels wide. */
  const float thickness = area / max(xmax - xmin, ymax - ymin);
  int l = 0;
  while (l + 1 < GhostImage::MAX_LEVELS && thickness > float(12 << (l + 1))) {
    l++;
  }
  GhostImage::Level &level = img.levels[l];
  level.used = true;
  const float density = energy / area;
  const float inv = 1.0f / float(1 << l);
  /* In a folded cell the two overlap, and the light adds up. */
  ghost_splat_triangle(level, q[0] * inv, q[1] * inv, q[2] * inv, c, density);
  ghost_splat_triangle(level, q[0] * inv, q[2] * inv, q[3] * inv, c, density);
}

/* Scene direction (lens space, towards the scene) of the chief ray of a raster position. */
static bool ghost_source_dir(const KernelLens &L,
                             const ProjectionTransform &rastertocamera,
                             const float2 raster,
                             float3 *r_dir)
{
  const float2 film = ghost_raster_to_film(L, rastertocamera, raster);
  float2 pupil;
  if (lens_sample_pupil(&L, film, make_float2(0.5f, 0.5f), &pupil) <= 0.0f) {
    pupil = make_float2(0.0f, 0.0f);
  }
  float3 P = make_float3(film.x, film.y, 0.0f);
  float3 D = normalize(make_float3(pupil.x, pupil.y, L.rear_z) - P);
  float3 weight = one_float3();
  uint rng = 1;
  int bounces = 0;
  if (lens_trace(&L,
                 &P,
                 &D,
                 0,
                 1,
                 550.0f,
                 make_float3(610.0f, 550.0f, 465.0f),
                 0,
                 0.0f,
                 0.0f,
                 &rng,
                 &weight,
                 &bounces) != LENS_TRACE_FRONT)
  {
    return false;
  }
  *r_dir = D;
  return true;
}

struct GhostPlane {
  float z_front, z_plane, half;
};

static float3 ghost_plane_center(const GhostPlane &g, const float3 dir_out)
{
  return make_float3(0.0f, 0.0f, g.z_front) + dir_out * ((g.z_plane - g.z_front) / dir_out.z);
}

/* Part of the start plane to search for rays that make it through a path (a, b): min u, min v,
 * max u, max v. With a small aperture that part is tiny and a grid over the whole front element
 * can miss it, so aim at the centre of the stop and take the area around that ray. */
static float4 ghost_search_box(
    const KernelLens &L, const GhostPlane &g, const float3 dir_out, const int a, const int b)
{
  const float4 full = make_float4(-g.half, -g.half, g.half, g.half);
  const float3 center = ghost_plane_center(g, dir_out);
  auto at_stop = [&](const float2 p, float2 *r) {
    float2 film;
    float w;
    return ghost_trace(
        L, center + make_float3(p.x, p.y, 0.0f), -dir_out, 550.0f, 550.0f, a, b, &film, &w, r);
  };

  const float eps = 1e-3f * g.half;
  float2 p = zero_float2();
  for (int it = 0; it < 12; it++) {
    float2 s, sx, sy;
    if (!at_stop(p, &s) || !at_stop(p + make_float2(eps, 0.0f), &sx) ||
        !at_stop(p + make_float2(0.0f, eps), &sy))
    {
      return full;
    }
    const float2 jx = (sx - s) / eps;
    const float2 jy = (sy - s) / eps;
    const float det = jx.x * jy.y - jy.x * jx.y;
    if (fabsf(det) < 1e-8f) {
      return full;
    }
    /* Rows of the inverse Jacobian: stop position to start position. */
    const float2 iu = make_float2(jy.y, -jy.x) / det;
    const float2 iv = make_float2(-jx.y, jx.x) / det;
    if (len(s) < 0.05f * L.stop_radius) {
      const float eu = 1.5f * L.stop_radius * len(iu);
      const float ev = 1.5f * L.stop_radius * len(iv);
      if (max(eu, ev) > 0.4f * g.half) {
        /* Large enough for the full grid, which also covers strongly bent pupils. */
        return full;
      }
      return make_float4(p.x - eu, p.y - ev, p.x + eu, p.y + ev);
    }
    p = p - make_float2(dot(iu, s), dot(iv, s));
    if (!(fabsf(p.x) < 2.0f * g.half && fabsf(p.y) < 2.0f * g.half)) {
      return full;
    }
  }
  return full;
}

/* Energy weighted raster centroid of one ghost on a coarse grid, and the bounds on the start
 * plane of the rays that make it through. Returns false if none does. */
static bool ghost_centroid(const KernelLens &L,
                           const ProjectionTransform &cameratoraster,
                           const GhostPlane &g,
                           const float3 dir_out,
                           const int a,
                           const int b,
                           float2 *r_centroid,
                           float *r_sum,
                           float4 *r_bounds)
{
  const float4 box = ghost_search_box(L, g, dir_out, a, b);
  const int Nc = 24;
  const float cu = (box.z - box.x) / Nc;
  const float cv = (box.w - box.y) / Nc;
  const float3 center = ghost_plane_center(g, dir_out);
  float2 acc = zero_float2();
  float sum = 0.0f;
  float4 bounds = make_float4(FLT_MAX, FLT_MAX, -FLT_MAX, -FLT_MAX);
  for (int j = 0; j < Nc; j++) {
    for (int i = 0; i < Nc; i++) {
      const float u = box.x + (i + 0.5f) * cu;
      const float v = box.y + (j + 0.5f) * cv;
      float2 f;
      float w;
      if (ghost_trace(L, center + make_float3(u, v, 0.0f), -dir_out, 550.0f, 550.0f, a, b, &f, &w)) {
        acc += w * ghost_film_to_raster(L, cameratoraster, f);
        sum += w;
        bounds = make_float4(min(bounds.x, u), min(bounds.y, v), max(bounds.z, u), max(bounds.w, v));
      }
    }
  }
  if (sum <= 0.0f) {
    return false;
  }
  *r_centroid = acc / sum;
  *r_sum = sum * cu * cv;
  /* One cell of margin: the edge lies between the grid points. */
  *r_bounds = make_float4(bounds.x - cu, bounds.y - cv, bounds.z + cu, bounds.w + cv);
  return true;
}

/* Box blur along x and y (running sums), sizes in pixels. Not rounded to whole pixels: the ghosts
 * of neighbouring blocks have to meet exactly, or a stripe shows between them. */
static void ghost_box_blur(vector<float> &img, const int width, const int height, float bx, float by)
{
  vector<float> tmp(img.size());
  for (int pass = 0; pass < 2; pass++) {
    const float size = (pass == 0) ? bx : by;
    if (size < 1.0f) {
      continue;
    }
    const float half = min(0.5f * (size - 1.0f), float(max(width, height)));
    const int r = int(half);
    /* Share of the pixels at both ends. */
    const float part = half - r;
    const float inv = 1.0f / (2.0f * half + 1.0f);
    const int n_lines = (pass == 0) ? height : width;
    const int len = (pass == 0) ? width : height;
    parallel_for(0, n_lines, [&](const int line) {
      auto at = [&](const int k) -> size_t {
        return (pass == 0) ? (size_t(line) * width + k) * 3 : (size_t(k) * width + line) * 3;
      };
      for (int c = 0; c < 3; c++) {
        float acc = 0.0f;
        for (int k = -r; k <= r; k++) {
          acc += img[at(clamp(k, 0, len - 1)) + c];
        }
        for (int k = 0; k < len; k++) {
          const float ends = img[at(max(k - r - 1, 0)) + c] + img[at(min(k + r + 1, len - 1)) + c];
          tmp[at(k) + c] = max(acc + part * ends, 0.0f) * inv;
          acc += img[at(min(k + r + 1, len - 1)) + c] - img[at(max(k - r, 0)) + c];
        }
      }
    });
    std::swap(img, tmp);
  }
}

void lens_ghost_pass(const KernelLens &L,
                     const ProjectionTransform &full_rastertocamera,
                     const int2 offset,
                     const int width,
                     const int height,
                     const int channels,
                     float *pixels,
                     const float *guide)
{
  if (!L.ghost_pass || L.num_surfaces == 0 || channels < 3 || width <= 0 || height <= 0) {
    return;
  }
  const double time_start = time_dt();
  const float threshold = L.ghost_threshold;

  /* Raster positions below are relative to the image, which is a part of the frame when a
   * render region is used. */
  const ProjectionTransform rastertocamera = full_rastertocamera *
                                             ProjectionTransform(transform_translate(
                                                 make_float3(offset.x, offset.y, 0.0f)));

  /* Group the bright pixels into blocks: small blocks for the brightest parts (sharp ghosts of
   * the sun or a bulb), large blocks for the rest, so no light is dropped. The ghosts of each
   * block are spread over the size of the block later on. */
  struct Block {
    float3 e = zero_float3();
    float sx = 0.0f, sy = 0.0f, sw = 0.0f;
    int level = 0;
  };
  const int max_fine = 64;
  const int max_coarse = 48;
  const int B0 = max(2, max(width, height) / 400);
  auto bin = [&](const int B, const vector<uint8_t> *mask, vector<Block> &out) {
    const int bw = (width + B - 1) / B;
    vector<Block> grid(size_t(bw) * ((height + B - 1) / B));
    for (int y = 0; y < height; y++) {
      for (int x = 0; x < width; x++) {
        if (mask && !(*mask)[size_t(y) * width + x]) {
          continue;
        }
        const float *px = pixels + (size_t(y) * width + x) * channels;
        const float lum = 0.2126f * px[0] + 0.7152f * px[1] + 0.0722f * px[2];
        const float *gx = guide ? guide + (size_t(y) * width + x) * 4 : px;
        const float lum_guide = 0.2126f * gx[0] + 0.7152f * gx[1] + 0.0722f * gx[2];
        if (!(lum_guide > threshold) || !(lum > 0.0f) || !isfinite_safe(lum)) {
          continue;
        }
        Block &bl = grid[size_t(y / B) * bw + x / B];
        bl.e += make_float3(px[0], px[1], px[2]);
        bl.sx += (x + 0.5f) * lum;
        bl.sy += (y + 0.5f) * lum;
        bl.sw += lum;
      }
    }
    out.clear();
    for (const Block &bl : grid) {
      if (bl.sw > 0.0f) {
        out.push_back(bl);
      }
    }
  };
  vector<Block> fine;
  bin(B0, nullptr, fine);
  vector<Block> blocks;
  int B1 = B0;
  if (int(fine.size()) <= max_fine) {
    blocks = fine;
  }
  else {
    /* Keep the brightest fine blocks, put the other pixels into coarse blocks. */
    std::sort(fine.begin(), fine.end(), [](const Block &x, const Block &y) { return x.sw > y.sw; });
    /* Only blocks that stand out: a few blocks cut out of an even disc would make its ghosts
     * patchy. */
    double rest_sum = 0.0;
    for (size_t i = max_fine; i < fine.size(); i++) {
      rest_sum += fine[i].sw;
    }
    const float stands_out = 3.0f * float(rest_sum / double(fine.size() - max_fine));
    int num_fine = 0;
    while (num_fine < max_fine && fine[num_fine].sw > stands_out) {
      num_fine++;
    }
    vector<uint8_t> rest(size_t(width) * height, 1);
    for (int i = 0; i < num_fine; i++) {
      const int bx = int(fine[i].sx / fine[i].sw) / B0;
      const int by = int(fine[i].sy / fine[i].sw) / B0;
      for (int y = by * B0; y < min((by + 1) * B0, height); y++) {
        for (int x = bx * B0; x < min((bx + 1) * B0, width); x++) {
          rest[size_t(y) * width + x] = 0;
        }
      }
    }
    fine.resize(num_fine);
    blocks = fine;
    vector<Block> coarse;
    for (B1 = B0 * 2;; B1 *= 2) {
      bin(B1, &rest, coarse);
      if (int(coarse.size()) <= max_coarse || B1 >= max(width, height) / 8) {
        break;
      }
    }
    for (Block &bl : coarse) {
      bl.level = 1;
      blocks.push_back(bl);
    }
  }

  const ProjectionTransform cameratoraster = projection_inverse(rastertocamera);
  const int num = L.num_surfaces;
  GhostPlane plane;
  plane.z_front = L.surf_geom[num - 1].x;
  plane.z_plane = plane.z_front + L.surf_geom[num - 1].z + 1.0f;
  plane.half = L.surf_geom[num - 1].z * 1.3f;

  const float lambda_rgb[3] = {610.0f, 550.0f, 465.0f};
  const bool dispersion = L.use_dispersion != 0;

  /* Sources. */
  vector<GhostSource> sources;
  float sw_max = 0.0f;
  for (const Block &b : blocks) {
    sw_max = max(sw_max, b.sw);
  }
  for (const Block &b : blocks) {
    if (b.sw <= 0.0f) {
      continue;
    }
    GhostSource s;
    s.raster = make_float2(b.sx / b.sw, b.sy / b.sw);
    s.level = b.level;
    float3 D;
    if (!ghost_source_dir(L, rastertocamera, s.raster, &D)) {
      continue;
    }
    s.energy = b.e * L.flare_strength;
    s.dir_in = -D;
    s.plane_center = ghost_plane_center(plane, D);
    s.grid = clamp(int(128.0f * sqrtf(b.sw / sw_max)), 24, 128);

    /* Direct transmission. */
    float2 direct_centroid;
    float direct_sum;
    float4 db;
    if (!ghost_centroid(L, cameratoraster, plane, D, -1, -1, &direct_centroid, &direct_sum, &db)) {
      continue;
    }
    const int Nd = 64;
    const float cell_u = (db.z - db.x) / Nd;
    const float cell_v = (db.w - db.y) / Nd;
    s.direct = zero_float3();
    for (int c = 0; c < 3; c++) {
      const float lg = dispersion ? lambda_rgb[c] : 550.0f;
      float sum = 0.0f;
      for (int j = 0; j < Nd; j++) {
        for (int i = 0; i < Nd; i++) {
          const float3 p0 = s.plane_center +
                            make_float3(db.x + (i + 0.5f) * cell_u, db.y + (j + 0.5f) * cell_v, 0);
          float2 f;
          float w;
          if (ghost_trace(L, p0, s.dir_in, lg, lambda_rgb[c], -1, -1, &f, &w)) {
            sum += w;
          }
        }
      }
      s.direct[c] = sum * cell_u * cell_v;
    }
    if (reduce_min(s.direct) <= 0.0f) {
      continue;
    }
    sources.push_back(s);
  }
  if (sources.empty()) {
    LOG_INFO << "Lens ghost pass: no pixels above the threshold " << threshold;
    return;
  }
  int brightest = 0;
  for (int i = 1; i < int(sources.size()); i++) {
    if (reduce_max(sources[i].energy) > reduce_max(sources[brightest].energy)) {
      brightest = i;
    }
  }

  /* Reflecting surfaces. */
  vector<int> refl;
  for (int i = 0; i < num; i++) {
    if (lens_medium_front(&L, i, 550.0f) != lens_medium_rear(&L, i, 550.0f)) {
      refl.push_back(i);
    }
  }

  vector<float> total(size_t(width) * height * 3, 0.0f);
  GhostImage img_fine, img_coarse;
  img_fine.init(width, height);
  if (B1 > B0) {
    img_coarse.init(width, height);
  }
  int num_drawn = 0, num_pairs = 0;

  for (int ia = 0; ia < int(refl.size()); ia++) {
    for (int ib = ia + 1; ib < int(refl.size()); ib++) {
      const int a = refl[ia];
      const int b = refl[ib];
      num_pairs++;

      /* How far the ghost moves when the source moves by one block: the ghost of a block is
       * spread over that size, which blends the ghosts of neighbouring blocks smoothly. */
      const GhostSource &sb = sources[brightest];
      float2 c0, cx, cy;
      float sum0, sumx, sumy;
      float4 bnd;
      float3 Dx, Dy;
      float2 smear = make_float2(0.0f, 0.0f);
      if (ghost_centroid(L, cameratoraster, plane, -sb.dir_in, a, b, &c0, &sum0, &bnd) &&
          ghost_source_dir(L, rastertocamera, sb.raster + make_float2(float(B0), 0.0f), &Dx) &&
          ghost_source_dir(L, rastertocamera, sb.raster + make_float2(0.0f, float(B0)), &Dy) &&
          ghost_centroid(L, cameratoraster, plane, Dx, a, b, &cx, &sumx, &bnd) &&
          ghost_centroid(L, cameratoraster, plane, Dy, a, b, &cy, &sumy, &bnd))
      {
        smear = make_float2(fabsf(cx.x - c0.x) + fabsf(cy.x - c0.x),
                            fabsf(cx.y - c0.y) + fabsf(cy.y - c0.y));
      }

      img_fine.clear();
      img_coarse.clear();
      std::atomic<int> drawn = 0;

      parallel_for(0, int(sources.size()), [&](const int si) {
        const GhostSource &s = sources[si];
        GhostImage &img = (s.level == 1) ? img_coarse : img_fine;
        float2 centroid;
        float coarse;
        float4 bounds;
        if (!ghost_centroid(
                L, cameratoraster, plane, -s.dir_in, a, b, &centroid, &coarse, &bounds))
        {
          return;
        }
        /* Skip ghosts too faint to see: total light of a few hundredths of a pixel. */
        if (reduce_max(s.energy) * coarse / reduce_max(s.direct) < 0.02f) {
          return;
        }
        const float umin = bounds.x;
        const float vmin = bounds.y;
        const float umax = bounds.z;
        const float vmax = bounds.w;

        const int N = s.grid;
        const float du = (umax - umin) / N;
        const float dv = (vmax - vmin) / N;
        const int NC = N + 1;
        vector<float2> pos(size_t(NC) * NC);
        vector<float> wt(size_t(NC) * NC);

        for (int c = 0; c < 3; c++) {
          const float lg = dispersion ? lambda_rgb[c] : 550.0f;
          for (int j = 0; j < NC; j++) {
            for (int i = 0; i < NC; i++) {
              float2 f;
              float w;
              const size_t k = size_t(j) * NC + i;
              if (ghost_trace(L,
                              s.plane_center + make_float3(umin + i * du, vmin + j * dv, 0.0f),
                              s.dir_in,
                              lg,
                              lambda_rgb[c],
                              a,
                              b,
                              &f,
                              &w))
              {
                pos[k] = ghost_film_to_raster(L, cameratoraster, f);
                wt[k] = w;
              }
              else {
                wt[k] = -1.0f;
              }
            }
          }
          /* Cells that are partly blocked are not drawn. Give their light to the others, or
           * ghosts on a coarse grid lose a visible part of it. */
          float sum_points = 0.0f, sum_cells = 0.0f;
          for (int j = 0; j < NC; j++) {
            for (int i = 0; i < NC; i++) {
              const size_t k = size_t(j) * NC + i;
              sum_points += max(wt[k], 0.0f);
              if (i < N && j < N && wt[k] >= 0.0f && wt[k + 1] >= 0.0f && wt[k + NC] >= 0.0f &&
                  wt[k + NC + 1] >= 0.0f)
              {
                sum_cells += 0.25f * (wt[k] + wt[k + 1] + wt[k + NC] + wt[k + NC + 1]);
              }
            }
          }
          if (sum_cells <= 0.0f) {
            continue;
          }
          const float scale = s.energy[c] * du * dv / s.direct[c] *
                              min(sum_points / sum_cells, 2.0f);
          for (int j = 0; j < N; j++) {
            for (int i = 0; i < N; i++) {
              const size_t k00 = size_t(j) * NC + i;
              const size_t k10 = k00 + 1;
              const size_t k01 = k00 + NC;
              const size_t k11 = k01 + 1;
              if (wt[k00] < 0.0f || wt[k10] < 0.0f || wt[k01] < 0.0f || wt[k11] < 0.0f) {
                continue;
              }
              const float energy = 0.25f * (wt[k00] + wt[k10] + wt[k01] + wt[k11]) * scale;
              if (!(energy > 0.0f)) {
                continue;
              }
              const float2 q[4] = {pos[k00], pos[k10], pos[k11], pos[k01]};
              ghost_splat_quad(img, q, c, energy);
            }
          }
        }
        drawn++;
      });

      if (drawn.load() == 0) {
        continue;
      }
      num_drawn += drawn.load();
      auto add_to_total = [&](GhostImage &img, const float2 blur) {
        img.flatten();
        if (!img.levels[0].used) {
          return;
        }
        vector<float> &layer = img.levels[0].rgb;
        ghost_box_blur(layer, width, height, blur.x, blur.y);
        if (&img == &img_coarse) {
          /* Once more, so the large blocks blend instead of showing their edges. */
          ghost_box_blur(layer, width, height, blur.x, blur.y);
        }
        parallel_for(0, height, [&](const int y) {
          const size_t start = size_t(y) * width * 3;
          for (size_t i = start; i < start + size_t(width) * 3; i++) {
            total[i] += layer[i];
          }
        });
      };
      add_to_total(img_fine, (sources.size() > 1) ? smear : zero_float2());
      add_to_total(img_coarse, smear * (float(B1) / float(B0)));
    }
  }

  /* Soften the stair steps of the grid edges a little. */
  ghost_box_blur(total, width, height, 3.0f, 3.0f);

  for (size_t i = 0; i < size_t(width) * height; i++) {
    for (int c = 0; c < 3; c++) {
      pixels[i * channels + c] += total[i * 3 + c];
    }
  }

  LOG_INFO << "Lens ghost pass: " << sources.size() << " sources (blocks of " << B0 << " and " << B1 << " px), "
           << refl.size() << " reflecting surfaces, " << num_drawn << " ghosts drawn over "
           << num_pairs << " paths, " << (time_dt() - time_start) << " s";
}

CCL_NAMESPACE_END
