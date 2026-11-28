/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: Apache-2.0 */

/* BlenderViz: cumulus clouds of the Sky Texture (Single and Multiple Scattering).
 *
 * Unlike the cirrus (a thin sheet, drawn as a layer), cumulus are volumes: the view ray is marched
 * through the cloud layer, 1 to 4 km up. A weather map says where the clouds are and how tall
 * they grow; within that, the billowy shapes are carved from a tileable 3D Perlin-Worley noise and
 * their edges eroded by finer Worley noise (wispy at the base, billowy at the top), as in the
 * cloud systems of Horizon Zero Dawn (Schneider 2015) and Frostbite (Hillaire 2016).
 *
 * Light: the sun, dimmed by the cloud between the point and the sun (a few steps toward it), with
 * the scattering of several orders approximated by octaves of lower extinction and weaker
 * anisotropy (Wrenninge 2013), so thick clouds stay luminous; and the light of the sky around,
 * from above at the tops and from the horizon and the sunlit ground at the base. The air in front
 * of the clouds fades them into the haze toward the horizon. All lengths in km. */

#pragma once

#include "kernel/svm/sky_clouds.h"

CCL_NAMESPACE_BEGIN

/* Must match scene/image_cloud_noise.h. */
#define CUMULUS_NOISE_RES 96
#define CUMULUS_NOISE_TILE 98
#define CUMULUS_NOISE_GRID 10

ccl_device_inline float4 cumulus_slice(KernelGlobals kg,
                                       ccl_private ShaderData *sd,
                                       const int id,
                                       const float x,
                                       const float y,
                                       const int z)
{
  const int col = z % CUMULUS_NOISE_GRID;
  const int row = z / CUMULUS_NOISE_GRID;
  const float size = float(CUMULUS_NOISE_TILE * CUMULUS_NOISE_GRID);
  const float u = (float(col * CUMULUS_NOISE_TILE) + 1.0f + x * float(CUMULUS_NOISE_RES)) / size;
  const float v = (float(row * CUMULUS_NOISE_TILE) + 1.0f + y * float(CUMULUS_NOISE_RES)) / size;
  return kernel_image_interp(kg, sd, id, dual2(make_float2(u, v)));
}

/* The noise volume at `p`, in repeats of the volume (it tiles). */
ccl_device float4 cumulus_noise(KernelGlobals kg,
                                ccl_private ShaderData *sd,
                                const int id,
                                const float3 p)
{
  const float x = p.x - floorf(p.x);
  const float y = p.y - floorf(p.y);
  const float zf = (p.z - floorf(p.z)) * float(CUMULUS_NOISE_RES) - 0.5f;
  const float z0f = floorf(zf);
  const float fz = zf - z0f;
  int z0 = int(z0f);
  if (z0 < 0) {
    z0 += CUMULUS_NOISE_RES;
  }
  int z1 = z0 + 1;
  if (z1 >= CUMULUS_NOISE_RES) {
    z1 -= CUMULUS_NOISE_RES;
  }
  const float4 a = cumulus_slice(kg, sd, id, x, y, z0);
  const float4 b = cumulus_slice(kg, sd, id, x, y, z1);
  return a + (b - a) * fz;
}

/* The simulated cumulus field (a large-eddy simulation of shallow cumulus, scene/image_cloud_noise.h):
 * 256 x 256 cells of 25 m (it tiles), 72 levels of 25 m above the cloud base, four moments of the
 * run (one per channel) from scattered cumulus to a closed deck. Must match the loader. */
#define CUMULUS_LES_RES 256
#define CUMULUS_LES_TILE 258
#define CUMULUS_LES_NZ 72
#define CUMULUS_LES_COLS 9

ccl_device_inline float4 cumulus_les_slice(KernelGlobals kg,
                                           ccl_private ShaderData *sd,
                                           const int id,
                                           const float x,
                                           const float y,
                                           const int z)
{
  const int col = z % CUMULUS_LES_COLS;
  const int row = z / CUMULUS_LES_COLS;
  const int rows = (CUMULUS_LES_NZ + CUMULUS_LES_COLS - 1) / CUMULUS_LES_COLS;
  const float u = (float(col * CUMULUS_LES_TILE) + 1.0f + x * float(CUMULUS_LES_RES)) /
                  float(CUMULUS_LES_TILE * CUMULUS_LES_COLS);
  const float v = (float(row * CUMULUS_LES_TILE) + 1.0f + y * float(CUMULUS_LES_RES)) /
                  float(CUMULUS_LES_TILE * rows);
  return kernel_image_interp(kg, sd, id, dual2(make_float2(u, v)));
}

/* The four moments at (x, y) in tiles and `zl` in levels above the base (0..NZ). */
ccl_device float4 cumulus_les(KernelGlobals kg,
                              ccl_private ShaderData *sd,
                              const int id,
                              const float x,
                              const float y,
                              const float zl)
{
  const float zf = zl - 0.5f;
  if (zf <= -1.0f || zf >= float(CUMULUS_LES_NZ)) {
    return zero_float4();
  }
  const float fx = x - floorf(x), fy = y - floorf(y);
  const float z0f = floorf(zf);
  const float t = zf - z0f;
  const int z0 = int(z0f);
  const float4 a = (z0 >= 0) ? cumulus_les_slice(kg, sd, id, fx, fy, z0) : zero_float4();
  const float4 b = (z0 + 1 < CUMULUS_LES_NZ) ? cumulus_les_slice(kg, sd, id, fx, fy, z0 + 1) :
                                               zero_float4();
  return a + (b - a) * t;
}

/* Cloud water of the field at a coverage: the moments of the run cover about 24, 46, 74 and 96%
 * of the sky; in between two are blended, below the first it thins out, above the last it
 * closes. 0..1 (1 is 2 g/kg). */
ccl_device_inline float cumulus_les_at_coverage(const float4 m, const float cov)
{
  if (cov <= 0.24f) {
    const float k = saturatef(cov / 0.24f);
    return saturatef((m.x - 0.25f * (1.0f - k)) / fmaxf(k, 0.05f));
  }
  if (cov <= 0.46f) {
    return mix(m.x, m.y, (cov - 0.24f) / 0.22f);
  }
  if (cov <= 0.74f) {
    return mix(m.y, m.z, (cov - 0.46f) / 0.28f);
  }
  if (cov <= 0.96f) {
    return mix(m.z, m.w, (cov - 0.74f) / 0.22f);
  }
  return m.w + (cov - 0.96f) * 2.0f;
}

/* The library of single simulated cumulus (scene/image_cloud_noise.h): 32 clouds, each in a box of
 * 96 x 96 x 72 cells (its base at the bottom), four to a pixel (one per channel). */
#define CUMULUS_STAMP_RES 96
#define CUMULUS_STAMP_TILE 98
#define CUMULUS_STAMP_NZ 72
#define CUMULUS_STAMP_N 32
#define CUMULUS_STAMP_COLS 24

ccl_device_inline float cumulus_stamp_slice(KernelGlobals kg,
                                            ccl_private ShaderData *sd,
                                            const int id,
                                            const int k,
                                            const float u,
                                            const float v,
                                            const int z)
{
  const int slots = CUMULUS_STAMP_N / 4;
  const int rows = (slots * CUMULUS_STAMP_NZ + CUMULUS_STAMP_COLS - 1) / CUMULUS_STAMP_COLS;
  const int tile = (k / 4) * CUMULUS_STAMP_NZ + z;
  const int col = tile % CUMULUS_STAMP_COLS, row = tile / CUMULUS_STAMP_COLS;
  const float x = (float(col * CUMULUS_STAMP_TILE) + 1.0f + u * float(CUMULUS_STAMP_RES)) /
                  float(CUMULUS_STAMP_TILE * CUMULUS_STAMP_COLS);
  const float y = (float(row * CUMULUS_STAMP_TILE) + 1.0f + v * float(CUMULUS_STAMP_RES)) /
                  float(CUMULUS_STAMP_TILE * rows);
  const float4 t = kernel_image_interp(kg, sd, id, dual2(make_float2(x, y)));
  const int ch = k % 4;
  return (ch == 0) ? t.x : (ch == 1) ? t.y : (ch == 2) ? t.z : t.w;
}

/* Cloud water (0..1) of library cloud `k` at (u, v) in its box (0..1) and `zl` cells above its base. */
ccl_device float cumulus_stamp(KernelGlobals kg,
                               ccl_private ShaderData *sd,
                               const int id,
                               const int k,
                               const float u,
                               const float v,
                               const float zl)
{
  const float zf = zl - 0.5f;
  if (zf <= -1.0f || zf >= float(CUMULUS_STAMP_NZ) || u <= 0.0f || u >= 1.0f || v <= 0.0f ||
      v >= 1.0f)
  {
    return 0.0f;
  }
  const float z0f = floorf(zf);
  const float t = zf - z0f;
  const int z0 = int(z0f);
  const float a = (z0 >= 0) ? cumulus_stamp_slice(kg, sd, id, k, u, v, z0) : 0.0f;
  const float b = (z0 + 1 < CUMULUS_STAMP_NZ) ? cumulus_stamp_slice(kg, sd, id, k, u, v, z0 + 1) :
                                                 0.0f;
  const float w = a + (b - a) * t;
  /* Stored as the square root of the cloud water. */
  return w * w;
}

ccl_device_inline float cumulus_remap(
    const float x, const float a, const float b, const float c, const float d)
{
  return c + (x - a) / (b - a) * (d - c);
}

/* The cloud field, as in the cloud systems of Horizon Zero Dawn (Schneider 2015, 2017) and
 * Frostbite (Hillaire 2016): a weather map says how much cloud there is overhead (up to a closed,
 * overcast deck) and how tall it grows; within it, big Perlin-Worley shapes (kilometres across)
 * are cut down by the coverage, and finer Worley billows erode their edges, wispy at the base and
 * billowy at the tops. */

/* Coverage (x, 0..1) and the share of the layer the clouds grow into (y). */
ccl_device float2 cumulus_weather(const ccl_global SVMNodeTexSkyCumulusData &c,
                                  const float x,
                                  const float y)
{
  const float s = 3.0f * c.weather_scale;
  const float n = cirrus_fbm(x / s, y / s, 4, c.seed + 300u, 1e-6f);
  const float n2 = cirrus_fbm(x / (0.3f * s), y / (0.3f * s), 3, c.seed + 350u, 1e-6f);
  const float field = saturatef(0.5f + 1.1f * n + 0.45f * n2);
  /* Coverage 0 clear, 0.5 broken, 1 closed. */
  /* A soft map: the 3D shapes, not the map, make the outlines of the clouds. */
  const float cov = saturatef(
      cumulus_remap(field, 0.85f - 1.1f * c.coverage, 1.45f - 1.1f * c.coverage, 0.0f, 1.0f));
  const float tall = cirrus_fbm(x / (1.7f * s), y / (1.7f * s), 2, c.seed + 390u, 1e-6f);
  const float h = clamp(0.35f + 0.9f * tall + 0.4f * cov, 0.2f, 1.0f);
  return make_float2(cov, h);
}

/* Density (0..1) at `p` from single simulated clouds scattered over the sky: one or two per cell
 * of a jittered grid, each a random cloud of the library at a random size, turned and mirrored at
 * random. The coverage sets how many there are and how big; a slow noise gathers them into
 * fields and leaves clear patches. Near a closed deck the continuous simulated field fills in. */
ccl_device float cumulus_density_stamps(KernelGlobals kg,
                                        ccl_private ShaderData *sd,
                                        const ccl_global SVMNodeTexSkyCumulusData &c,
                                        const float3 p,
                                        const bool detail,
                                        const float blur)
{
  const float above = p.z - c.base;
  if (above <= 0.0f) {
    return 0.0f;
  }
  const float W = c.stamp_size; /* box width of a cloud at scale 1, km */
  const float C = 0.8f * W;     /* grid cell: neighbours overlap, so clouds can cluster */
  const float cov_g = saturatef(c.coverage);
  const uint seed = c.seed + 900u;
  /* Clouds lean a little with the wind higher up. */
  const float px = p.x + 0.25f * above, py = p.y;
  const int ix = int(floorf(px / C)), iy = int(floorf(py / C));
  float d = 0.0f;
  for (int dy = -1; dy <= 1; dy++) {
    for (int dx = -1; dx <= 1; dx++) {
      const int cx = ix + dx, cy = iy + dy;
      for (int n = 0; n < 2; n++) {
        const uint h = hash_uint3(uint(cx), uint(cy), seed + uint(n) * 7919u);
        const float r0 = cirrus_unit(h), r1 = cirrus_unit(h ^ 0x68bc21ebu),
                    r2 = cirrus_unit(h ^ 0x02e5be93u), r3 = cirrus_unit(h ^ 0x967a889bu),
                    r4 = cirrus_unit(h ^ 0x1b873593u), r5 = cirrus_unit(h ^ 0xcc9e2d51u);
        const float ccx = (float(cx) + 0.15f + 0.7f * r1) * C;
        const float ccy = (float(cy) + 0.15f + 0.7f * r2) * C;
        const float hx = px - ccx, hy = py - ccy;
        /* Out of reach of even the biggest cloud: skip before any noise is evaluated. */
        if (hx * hx + hy * hy > 0.5f * sqr(W * 1.3f * 1.35f)) {
          continue;
        }
        /* Fields and clear patches. */
        const float field = cirrus_fbm(ccx / (6.0f * W), ccy / (6.0f * W), 2, seed + 11u, 1e-6f);
        const float cov = saturatef(cov_g + 0.45f * field);
        const float chance = (n == 0) ? saturatef(cov * 2.6f) : saturatef(cov * 2.2f - 0.2f);
        if (r0 >= chance) {
          continue;
        }
        /* Few big clouds, many small; bigger where it is cloudier. */
        const float scale = (0.45f + 0.85f * r3 * r3) * (0.75f + 0.6f * cov);
        const float w = W * scale;
        if (hx * hx + hy * hy > 0.5f * w * w) {
          continue;
        }
        const float a = M_2PI_F * r4;
        const float ca = cosf(a), sa = sinf(a);
        float u = (ca * hx + sa * hy) / w + 0.5f;
        const float v = (-sa * hx + ca * hy) / w + 0.5f;
        if (r5 < 0.5f) {
          u = 1.0f - u;
        }
        const int k = int(r5 * 997.0f) % CUMULUS_STAMP_N;
        /* The cloud base wanders a little from cloud to cloud. */
        /* 1.6 times taller than simulated: the library is fair-weather cumulus, the sky wants
         * them a little more towering. */
        const float zl = (above - 0.06f * W * r1 * r2) / (1.6f * w / float(CUMULUS_STAMP_RES));
        d = fmaxf(d, cumulus_stamp(kg, sd, c.stamp_id, k, u, v, zl));
      }
    }
  }
  /* Toward a closed deck the continuous simulated field fills in between. */
  if (c.les_id >= 0 && cov_g > 0.65f) {
    const float zl = above / (0.025f * c.les_tile / 6.4f);
    if (zl < float(CUMULUS_LES_NZ)) {
      const float4 m = cumulus_les(kg, sd, c.les_id, px / c.les_tile, py / c.les_tile, zl);
      d = fmaxf(d, cumulus_les_at_coverage(m, cov_g) * cirrus_smoothstep(0.65f, 0.95f, cov_g));
    }
  }
  if (d <= 0.0f) {
    return 0.0f;
  }
  /* Billows finer than the simulation's cells: they eat into the surface, wispy at the base and
   * cauliflower higher up. */
  if (c.noise_id >= 0) {
    const float3 qd = make_float3(px, py, p.z) / (0.45f * W);
    float hf = cumulus_noise(kg, sd, c.noise_id, qd).w;
    if (detail) {
      hf = 0.6f * hf + 0.4f * cumulus_noise(kg, sd, c.noise_id, qd * 2.9f + make_float3(0.37f, 0.11f, 0.73f)).w;
    }
    const float hb = saturatef(above / (0.35f * W));
    const float hf_mod = mix(hf, 1.0f - hf, hb);
    d = saturatef(cumulus_remap(d, hf_mod * 0.5f * saturatef(1.0f - 2.5f * blur), 1.0f, 0.0f, 1.0f));
  }
  /* Softer where the steps are coarse, but not thinner: far clouds stay as full as near ones. */
  return saturatef(d / (0.08f + blur * 0.4f));
}

/* Density (0..1) at `p` from the simulated cumulus field. */
ccl_device float cumulus_density_les(KernelGlobals kg,
                                     ccl_private ShaderData *sd,
                                     const ccl_global SVMNodeTexSkyCumulusData &c,
                                     const float3 p,
                                     const bool detail,
                                     const float blur)
{
  const float T = c.les_tile;
  /* The simulation's own proportions: 25 m levels, scaled with the cloud size like the cells;
   * the layer's thickness only caps how tall they grow. */
  const float above = p.z - c.base;
  if (above <= 0.0f) {
    return 0.0f;
  }
  const float zl = above / (0.025f * T / 6.4f);
  if (zl >= float(CUMULUS_LES_NZ)) {
    return 0.0f;
  }
  /* A slow noise that never repeats shifts the field a little from place to place (so the tiles
   * do not line up into rows) and makes it a little more or less cloudy (regions of the sky). */
  const float wx = cirrus_fbm(p.x / (3.1f * T), p.y / (3.1f * T), 2, c.seed + 500u, 1e-6f);
  const float wy = cirrus_fbm(p.x / (3.1f * T), p.y / (3.1f * T), 2, c.seed + 510u, 1e-6f);
  const float wc = cirrus_fbm(p.x / (4.3f * T), p.y / (4.3f * T), 2, c.seed + 520u, 1e-6f);
  /* The clouds lean a little with the wind higher up. */
  const float lean = above * 0.25f;
  const float x = (p.x + lean + 0.45f * T * wx) / T;
  const float y = (p.y + 0.45f * T * wy) / T;
  const float4 m = cumulus_les(kg, sd, c.les_id, x, y, zl);
  const float cov = saturatef(c.coverage + 0.3f * wc);
  float d = cumulus_les_at_coverage(m, cov);
  if (d <= 0.0f) {
    return 0.0f;
  }
  /* Billows finer than the simulation's 25 m cells: two octaves that eat into the surface, wispy
   * at the base and cauliflower higher up, fading where the steps are coarse. */
  if (c.noise_id >= 0) {
    const float3 qd = make_float3(x, y, above * 6.4f / T) * 9.0f;
    float hf = cumulus_noise(kg, sd, c.noise_id, qd).w;
    if (detail) {
      const float cb = 0.4226f, sb = 0.9063f;
      const float3 qd2 = make_float3(cb * qd.x - sb * qd.y, sb * qd.x + cb * qd.y, qd.z) * 3.1f +
                         make_float3(0.37f, 0.11f, 0.73f);
      hf = 0.6f * hf + 0.4f * cumulus_noise(kg, sd, c.noise_id, qd2).w;
    }
    const float hb = saturatef(zl / 12.0f);
    const float hf_mod = mix(hf, 1.0f - hf, hb);
    /* The billows shape the edges without shrinking the clouds overall. */
    const float er = 0.28f * saturatef(1.0f - 2.5f * blur);
    d = saturatef(cumulus_remap(d * (1.0f + er * 1.6f), hf_mod * er, 1.0f, 0.0f, 1.0f));
  }
  /* Cloud water to cloud: dense within a few metres of the edge, softer where the steps are
   * coarse. */
  return saturatef(d / (0.08f + blur * 1.2f));
}

/* Density (0..1) at `p` (x, y along the ground, z height above it). */
ccl_device float cumulus_density(KernelGlobals kg,
                                 ccl_private ShaderData *sd,
                                 const ccl_global SVMNodeTexSkyCumulusData &c,
                                 const float3 p,
                                 const float2 weather,
                                 const bool detail,
                                 const float blur)
{
  if (c.stamp_id >= 0) {
    return cumulus_density_stamps(kg, sd, c, p, detail, blur);
  }
  if (c.les_id >= 0) {
    return cumulus_density_les(kg, sd, c, p, detail, blur);
  }
  if (weather.x <= 1e-3f) {
    return 0.0f;
  }
  const float S = c.shape_scale;
  /* The cloud base wanders up a little from place to place (no single flat shelf). */
  const float base_z = c.base + 0.3f * saturatef(0.5f + cirrus_fbm(p.x / (0.9f * S), p.y / (0.9f * S),
                                                                   2, c.seed + 530u, 1e-6f));
  const float h = (p.z - base_z) / (c.thickness * weather.y);
  if (h <= 0.0f || h >= 1.0f) {
    return 0.0f;
  }
  /* Cumulus profile: a base rounded off from below, full in the middle, rounding off on top. */
  const float grad = cirrus_smoothstep(0.0f, 0.16f, h) * (1.0f - cirrus_smoothstep(0.6f, 0.97f, h));
  /* Warp the noise with a slow noise that never repeats: no two places read the same part of the
   * (tiling) noise volume, so no pattern lines up into rows toward the horizon. */
  const float wx = cirrus_fbm(p.x / (2.7f * S), p.y / (2.7f * S), 2, c.seed + 500u, 1e-6f);
  const float wy = cirrus_fbm(p.x / (2.7f * S), p.y / (2.7f * S), 2, c.seed + 510u, 1e-6f);
  /* The clouds lean with the wind higher up. */
  const float lean = p.z - base_z;
  /* Small enough not to stretch the shapes, large enough to shift them. */
  const float px = p.x + 0.35f * lean + 0.45f * S * wx;
  const float py = p.y + 0.45f * S * wy;
  const float3 q = make_float3(px, py, p.z) / S;
  const float4 s = cumulus_noise(kg, sd, c.noise_id, q);
  /* The same noise again, turned 37 degrees and 2.63 times smaller: medium lumps on the shapes. */
  const float ca = 0.7986f, sa = 0.6018f;
  const float3 q2 = make_float3(ca * q.x - sa * q.y, sa * q.x + ca * q.y, q.z) * 2.63f +
                    make_float3(0.31f, 0.67f, 0.13f);
  const float4 s2 = cumulus_noise(kg, sd, c.noise_id, q2);
  /* Perlin-Worley shapes, cut by the low-frequency Worley; the Perlin-Worley spans only part of
   * 0..1: stretch it so shapes and gaps differ. The warp also varies them slowly. */
  float base = saturatef(
      cumulus_remap(s.x - 0.25f * (1.0f - s.y) + 0.12f * wx, 0.3f, 0.75f, 0.0f, 1.0f));
  base = saturatef(cumulus_remap(base, 0.3f * (1.0f - s2.x), 1.0f, 0.0f, 1.0f));
  base *= grad;
  /* The coverage cuts the shapes down; thinner at the tops, so they round off. */
  const float cov = weather.x * (1.0f - 0.25f * h);
  float d = saturatef(cumulus_remap(base, 1.0f - cov, 1.0f, 0.0f, 1.0f)) * cov;
  if (d <= 0.0f) {
    return 0.0f;
  }
  /* Billows: fine Worley eats the edges; swirled by the coarse noise, warped like the shapes. */
  const float3 swirl = make_float3(s.y - 0.5f, s.z - 0.5f, s.w - 0.5f) * (0.35f * (1.0f - h));
  const float3 qd = make_float3(p.x + 0.3f * lean + 0.45f * S * wx, py, p.z) / c.detail_scale + swirl;
  float hf = cumulus_noise(kg, sd, c.noise_id, qd).w;
  if (detail) {
    const float cb = 0.4226f, sb = 0.9063f; /* 65 degrees */
    const float3 qd2 = make_float3(cb * qd.x - sb * qd.y, sb * qd.x + cb * qd.y, qd.z) * 3.1f +
                       make_float3(0.37f, 0.11f, 0.73f);
    hf = 0.7f * hf + 0.3f * cumulus_noise(kg, sd, c.noise_id, qd2).w;
  }
  /* Wispy (the Worley itself) at the base, billowy (inverted) higher up; far away (coarse steps)
   * the billows fade, where they would only alias into a pattern. */
  const float hf_mod = mix(hf, 1.0f - hf, saturatef(h * 6.0f));
  const float erode = 0.55f * saturatef(1.0f - 2.5f * blur);
  d = saturatef(cumulus_remap(d, hf_mod * erode, 1.0f, 0.0f, 1.0f));
  /* Crisp surfaces, no sharper than the ray steps resolve. */
  return saturatef(d / (0.12f + blur * 1.5f));
}

/* Distance along a ray (sine of its elevation `dz`) to height `height` above the curved ground. */
ccl_device_inline float cumulus_distance_to(const float dz, const float height, const float earth)
{
  const float a = (1.0f - dz * dz) / (2.0f * earth);
  if (a < 1e-9f) {
    return height / fmaxf(dz, 1e-6f);
  }
  return (-dz + sqrtf(dz * dz + 4.0f * a * height)) / (2.0f * a);
}

ccl_device float3 sky_cumulus(KernelGlobals kg,
                              ccl_private ShaderData *sd,
                              const uint32_t path_flag,
                              const ccl_global SVMNodeTexSkyCumulusData &c,
                              const float3 dir,
                              const float3 sun_dir,
                              const float3 sky_rgb,
                              const float3 clear_sky,
                              const CirrusAmbient &ambient)
{
  if (dir.z <= 0.0f) {
    return sky_rgb;
  }
  const float earth = c.earth_radius;
  const float t0 = cumulus_distance_to(dir.z, c.base, earth);
  /* Far away the layer is a thin line in the haze. */
  const float max_distance = 400.0f;
  if (t0 > max_distance) {
    return sky_rgb;
  }
  /* The scattered clouds keep their own proportions: their tops are not cut by the thickness. */
  /* The simulated clouds keep their own height (72 levels of 25 m at Size 1): their tops are
   * not cut by the thickness. */
  const float top = (c.stamp_id >= 0) ? fmaxf(c.thickness, 2.0f * c.stamp_size + 0.4f) :
                    (c.les_id >= 0)   ? fmaxf(c.thickness, 1.85f * c.les_tile / 6.4f) :
                                        c.thickness;
  const float t1 = fminf(cumulus_distance_to(dir.z, c.base + top, earth), t0 + 15.0f);

  /* Full detail, except where the sky is baked for sampling the light it casts. */
  const bool camera = (path_flag & PATH_RAY_IMPORTANCE_BAKE) == 0;
  const int steps = camera ? 112 : 12;
  const int light_steps = camera ? 6 : 2;
  const float dt = (t1 - t0) / float(steps);
  const float jitter = cirrus_unit(
      hash_uint3(__float_as_uint(dir.x), __float_as_uint(dir.y), __float_as_uint(dir.z)));

  const float cos_t = dot(dir, sun_dir);
  float phase[4];
  for (int k = 0; k < 4; k++) {
    const float g = 1.0f / float(1 << k);
    phase[k] = 0.8f * cirrus_phase_hg(cos_t, 0.8f * g) + 0.2f * cirrus_phase_hg(cos_t, -0.3f * g);
  }
  const float3 sun_xyz = make_float3(c.sun_x, c.sun_y, c.sun_z);
  /* Light from all around: the sky above at the tops, the horizon and the sunlit ground below. */
  const float3 amb_top = ambient.above * (M_PI_F * 0.85f);
  const float3 ground = sun_xyz * (fmaxf(sun_dir.z, 0.0f) * 0.25f);
  const float3 amb_bottom = ground * 0.3f + ambient.below * (M_PI_F * 0.2f);

  float transmittance = 1.0f;
  float3 light = zero_float3();
  float t_sum = 0.0f, w_sum = 0.0f;
  for (int i = 0; i < steps; i++) {
    const float t = t0 + (float(i) + jitter) * dt;
    float3 p = dir * t;
    p.z = t * dir.z + t * t * (1.0f - dir.z * dir.z) / (2.0f * earth);
    p.x += c.offset_x;
    p.y += c.offset_y;
    /* Edges no sharper than a step can resolve. */
    /* The simulated field carries its own coverage and heights. */
    const float2 weather = (c.les_id >= 0 || c.stamp_id >= 0) ? make_float2(1.0f, 0.75f) :
                                             cumulus_weather(c, p.x, p.y);
    if (weather.x < 1e-3f) {
      continue;
    }
    const float rho = cumulus_density(kg, sd, c, p, weather, camera && t < 60.0f, 0.7f * dt);
    if (rho < 1e-3f) {
      continue;
    }
    /* Toward the sun: the cloud in between (its shape only), at growing steps. */
    float od = 0.0f, prev = 0.0f;
    for (int j = 0; j < light_steps; j++) {
      const float f = float(j + 1) / float(light_steps);
      const float ld = 0.015f + 1.985f * f * f;
      const float3 q = p + sun_dir * ld;
      od += cumulus_density(kg, sd, c, q, cumulus_weather(c, q.x, q.y), camera && j < 2 && t < 30.0f,
                            0.5f * (ld - prev)) *
            c.sigma *
            (ld - prev);
      prev = ld;
    }
    /* Multiple scattering as octaves (Wrenninge 2013): each order carries a little less light
     * (a), reaches deeper (its extinction scaled by b) and scatters more evenly (g halved), so
     * thick clouds glow from within instead of going flat. */
    float scatter = 0.0f, a_k = 1.0f, b_k = 1.0f;
    for (int k = 0; k < 4; k++) {
      scatter += a_k * phase[k] * expf(-od * b_k);
      a_k *= 0.6f;
      b_k *= 0.4f;
    }
    /* Edges facing the sun are a little darker: little light has scattered in yet. */
    const float powder = 1.0f - expf(-rho * c.sigma * 0.15f);
    scatter *= M_PI_F * 1.15f * (0.6f + 0.4f * powder);
    const float hn = saturatef((p.z - c.base) / (c.thickness * weather.y));
    /* Light of the sky around, shaded by the cloud over (and under) the point: bright at open
     * edges and tops, darker deep inside and under thick cloud. */
    float od_up = 0.0f, od_down = 0.0f;
    {
      const float3 u1 = p + make_float3(0.0f, 0.0f, 0.12f);
      const float3 u2 = p + make_float3(0.0f, 0.0f, 0.45f);
      const float3 d1 = p - make_float3(0.0f, 0.0f, 0.15f);
      od_up = (cumulus_density(kg, sd, c, u1, cumulus_weather(c, u1.x, u1.y), false, 0.05f) * 0.2f +
               cumulus_density(kg, sd, c, u2, cumulus_weather(c, u2.x, u2.y), false, 0.1f) * 0.5f) *
              c.sigma;
      od_down = cumulus_density(kg, sd, c, d1, weather, false, 0.05f) * 0.25f * c.sigma;
    }
    const float occ_up = 0.2f + 0.8f * expf(-0.12f * od_up);
    const float occ_down = 0.25f + 0.75f * expf(-0.12f * od_down);
    const float3 amb = amb_top * ((0.45f + 0.55f * hn) * occ_up) +
                       amb_bottom * ((1.0f - hn) * 0.5f * occ_down);
    const float3 source = sun_xyz * scatter + amb * (1.0f / M_2PI_F);
    const float step_t = expf(-rho * c.sigma * dt);
    const float absorbed = transmittance * (1.0f - step_t);
    light += source * absorbed;
    t_sum += t * absorbed;
    w_sum += absorbed;
    transmittance *= step_t;
    if (transmittance < 0.01f) {
      /* Opaque: nothing of the sky behind, not even the sun's disc, shows through. */
      transmittance = 0.0f;
      break;
    }
  }
  if (w_sum <= 0.0f) {
    return sky_rgb;
  }

  /* The air in front of the clouds: their light dims and the haze takes their place. */
  const float dist = t_sum / w_sum;
  const float dz = fmaxf(dir.z, 1e-4f);
  const float column_r = 8.0f * (1.0f - expf(-dist * dz / 8.0f)) / dz;
  const float column_m = 1.2f * (1.0f - expf(-dist * dz / 1.2f)) / dz;
  const float3 t_air = make_float3(expf(-(c.rayleigh_r * column_r + c.mie * column_m)),
                                   expf(-(c.rayleigh_g * column_r + c.mie * column_m)),
                                   expf(-(c.rayleigh_b * column_r + c.mie * column_m)));
  const float3 cloud_rgb = xyz_to_rgb_clamped(kg, light);
  /* The haze glows like the sky there, but not like the sun's disc behind a cloud. */
  const float3 haze = min(min(clear_sky, xyz_to_rgb_clamped(kg, ambient.above) * 1.5f),
                          xyz_to_rgb_clamped(kg, ambient.below) * 4.0f);
  /* Behind cloud the sun's disc is hidden; only thin edges let it glow through. */
  const float3 no_disc = min(sky_rgb, xyz_to_rgb_clamped(kg, ambient.above) * 1.5f);
  const float3 behind = mix(no_disc, sky_rgb, cirrus_smoothstep(0.6f, 0.95f, transmittance));
  return behind * transmittance + cloud_rgb * t_air +
         haze * (one_float3() - t_air) * (1.0f - transmittance);
}

CCL_NAMESPACE_END
