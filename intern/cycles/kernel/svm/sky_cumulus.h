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
  return kernel_image_interp(kg, sd, id, dual2(make_float2(u, v)), IMAGE_MISSING_RGBA);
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

/* The simulated cumulus field (a large-eddy simulation of shallow cumulus,
 * scene/image_cloud_noise.h): 256 x 256 cells of 25 m (it tiles), 72 levels of 25 m above the
 * cloud base, four moments of the run (one per channel) from scattered cumulus to a closed deck.
 * Must match the loader. */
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
  return kernel_image_interp(kg, sd, id, dual2(make_float2(u, v)), IMAGE_MISSING_RGBA);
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
  if (zf <= -1.0f || zf >= 67.0f) { /* slices 68+ hold the 2D maps */
    return zero_float4();
  }
  const float fx = x - floorf(x), fy = y - floorf(y);
  const float z0f = floorf(zf);
  const float t = zf - z0f;
  const int z0 = int(z0f);
  const float4 a = (z0 >= 0) ? cumulus_les_slice(kg, sd, id, fx, fy, z0) : zero_float4();
  const float4 b = (z0 + 1 < 68) ? cumulus_les_slice(kg, sd, id, fx, fy, z0 + 1) : zero_float4();
  return a + (b - a) * t;
}

/* Cloud water of the field at a coverage: the moments of the run cover about 24, 46, 74 and 96%
 * of the sky; in between two are blended, below the first it thins out, above the last it
 * closes. 0..1 (1 is 2 g/kg). */
ccl_device_inline float cumulus_les_at_coverage(const float4 m, const float cov)
{
  /* One moment of the run at a time, grown or thinned to the coverage: blending two moments
   * would overlay two different clouds (double tops, ledges). Scattered cumulus come from the
   * moment at 46% cover, a broken-to-closed deck from the one at 96%. */
  if (cov <= 0.62f) {
    /* Thin it out below its own cover, swell it a little above. */
    const float th = clamp(0.5f - cov * 0.8f, 0.0f, 0.5f);
    return saturatef((m.y - th) / (1.0f - th)) * (1.0f + 1.5f * saturatef(cov - 0.46f));
  }
  if (cov <= 0.8f) {
    const float a = saturatef(m.y * (1.0f + 1.5f * (cov - 0.46f)));
    return mix(a, m.w, cirrus_smoothstep(0.62f, 0.8f, cov));
  }
  return m.w + (cov - 0.8f) * 1.2f;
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
  const float4 t = kernel_image_interp(kg, sd, id, dual2(make_float2(x, y)), IMAGE_MISSING_RGBA);
  const int ch = k % 4;
  return (ch == 0) ? t.x : (ch == 1) ? t.y : (ch == 2) ? t.z : t.w;
}

/* Cloud water (0..1) of library cloud `k` at (u, v) in its box (0..1) and `zl` cells above its
 * base. */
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
      hf = 0.6f * hf +
           0.4f *
               cumulus_noise(kg, sd, c.noise_id, qd * 2.9f + make_float3(0.37f, 0.11f, 0.73f)).w;
    }
    const float hb = saturatef(above / (0.35f * W));
    const float hf_mod = mix(hf, 1.0f - hf, hb);
    d = saturatef(
        cumulus_remap(d, hf_mod * 0.5f * saturatef(1.0f - 2.5f * blur), 1.0f, 0.0f, 1.0f));
  }
  /* Softer where the steps are coarse, but not thinner: far clouds stay as full as near ones. */
  return saturatef(d / (0.08f + blur * 0.4f));
}

/* BlenderViz: a noise that changes over time (`t` in lifetimes of a cloud) without moving: two
 * noises cross-faded, a new one each lifetime, kept at the same contrast. */
ccl_device float cumulus_life(
    const float x, const float y, const float t, const uint seed, const float n)
{
  const float i = floorf(t);
  const float f = t - i;
  const float w = f * f * (3.0f - 2.0f * f);
  uint k = uint(int(i));
  uint k1 = k + 1u;
  if (n > 0.0f) {
    /* Sky Loop: `n` lifetimes, then the first again. */
    k = uint(int(i - n * floorf(i / n)));
    k1 = (k + 1u) % uint(n);
  }
  /* The noise a lifetime fades into is the one the next starts with. */
  const float n0 = cirrus_fbm(x, y, 2, seed + k * 131u, 1e-6f);
  const float n1 = cirrus_fbm(x, y, 2, seed + k1 * 131u, 1e-6f);
  return (n0 * (1.0f - w) + n1 * w) / sqrtf(sqr(1.0f - w) + w * w);
}

/* Density (0..1) at `p` from the simulated cumulus field. */
/* How the height of the clouds grows with their size: as the width up to size 2, then slower (at
 * size 10 towering cumulus of about 11 km, not 22). */
ccl_device_inline float cumulus_height_scale(const float k)
{
  return (k <= 2.0f) ? k : 2.0f + (k - 2.0f) * 0.4f;
}

ccl_device float cumulus_density_les(KernelGlobals kg,
                                     ccl_private ShaderData *sd,
                                     const ccl_global SVMNodeTexSkyCumulusData &c,
                                     const float3 p,
                                     const bool detail,
                                     const float blur)
{
  /* The simulation as a weather map, the clouds built from noise (as in Horizon Zero Dawn): where
   * the simulated cumulus stand (their footprint) and how tall they grow (their tops) come from
   * the run; within that, Perlin-Worley shapes and billows make the cauliflower heaps. */
  const float T = c.les_tile;
  const float k = T / 6.4f; /* the cloud size */
  /* Big clouds spread wider faster than they grow taller, and their puffs stay puffs. */
  const float kv = cumulus_height_scale(k);
  const float kd = (k <= 1.5f) ? k : 1.5f + (k - 1.5f) * 0.35f;
  /* The bases wander a little from cloud to cloud, so far rows do not line up in stripes. */
  const float bw = cirrus_fbm(p.x / (2.6f * k), p.y / (2.6f * k), 1, c.seed + 530u, 1e-6f);
  float above = p.z - c.base - 0.2f * kv * saturatef(0.5f + bw);
  if (above <= 0.0f) {
    return 0.0f;
  }
  /* A slow noise that never repeats shifts the map a little from place to place (so the tiles
   * do not line up into rows) and makes it a little more or less cloudy (regions of the sky). */
  const float wx = cirrus_fbm(p.x / (3.1f * T), p.y / (3.1f * T), 2, c.seed + 500u, 1e-6f);
  const float wy = cirrus_fbm(p.x / (3.1f * T), p.y / (3.1f * T), 2, c.seed + 510u, 1e-6f);
  /* With Evolution the cloudier regions and the groups wander through the field (`evolve`):
   * clouds form at one side of them and dissolve at the other. */
  const float2 evolve = make_float2(c.evolve, c.evolve_s);
  const float2 wc_move = sky_loop_move(evolve, make_float2(0.3f, -0.2f));
  const float wc = cirrus_fbm(
      p.x / (4.3f * T) + wc_move.x, p.y / (4.3f * T) + wc_move.y, 2, c.seed + 520u, 1e-6f);
  const float lean = above * 0.25f;
  /* Lumps push the outline of the simulated clouds in and out (its cells are far coarser): else
   * near clouds have smooth walls and shelves. */
  const float mx = p.x + 0.45f * T * wx + lean;
  const float my = p.y + 0.45f * T * wy;
  const float4 lumps = cumulus_noise(
      kg, sd, c.noise_id, make_float3(mx, my, p.z) / (1.7f * kd) + 0.29f);
  above = fmaxf(above + (lumps.z - 0.5f) * 0.16f * kd * saturatef(above / (0.12f * kd)), 1e-4f);
  /* The undersides are ragged: shallow hollows and hanging shreds, not a flat shelf. */
  const float low = saturatef(1.0f - above / (0.6f * kd));
  if (low > 0.0f) {
    const float4 rag = cumulus_noise(
        kg, sd, c.noise_id, make_float3(mx, my, p.z * 1.5f) / (0.95f * kd) + 0.61f);
    float ragged = 0.3f * (1.0f - rag.y) + 0.14f * (1.0f - rag.w);
    if (detail) {
      const float4 fine = cumulus_noise(
          kg, sd, c.noise_id, make_float3(p.y, -p.x, p.z) / (0.31f * kd) + 0.17f);
      ragged += 0.1f * (1.0f - fine.y) + 0.05f * (1.0f - fine.w) - 0.05f;
    }
    above -= low * kd * ragged;
    if (above <= 0.0f) {
      return 0.0f;
    }
  }
  const float x = (mx + (lumps.y - 0.5f) * 0.55f * kd) / T;
  const float y = (my + (lumps.z - 0.5f) * 0.55f * kd) / T;
  const float fx = x - floorf(x), fy = y - floorf(y);
  const float4 fp4 = cumulus_les_slice(kg, sd, c.les_id, fx, fy, 70);
  const float4 tp4 = cumulus_les_slice(kg, sd, c.les_id, fx, fy, 71);
  /* Clusters: a slow mask gathers the clouds into groups with open sky between them, keeping
   * about the same coverage overall. */
  const float GS = 8.3f * sqrtf(k); /* groups of a handful of clouds, at any size */
  const float2 cm_move = sky_loop_move(evolve, make_float2(-0.4f, 0.3f));
  const float cm = saturatef(
      0.5f +
      0.6f * cirrus_fbm(p.x / GS + cm_move.x, p.y / GS + cm_move.y, 2, c.seed + 540u, 1e-6f));
  /* Toward Coverage 1 the groups and clear patches close up into an overcast deck. */
  const float closed = cirrus_smoothstep(0.85f, 1.0f, c.coverage);
  const float clusters = c.clusters * (1.0f - closed);
  float cov = saturatef(c.coverage + 0.3f * wc * (1.0f - c.clusters) * (1.0f - closed) +
                        clusters * (cm - 0.5f) * 1.3f);
  /* With Evolution each cloud lives about 15 minutes: a mask carried with
   * the wind, a few clouds across, grows clouds in one place and dissolves them in another. */
  if (c.life > 0.0f) {
    const float lx = p.x / (0.35f * T), ly = p.y / (0.35f * T);
    /* A short Sky Loop (under one and a half lifetimes) goes round a circle instead. */
    const float lv =
        (c.life_n >= 0.0f) ?
            cumulus_life(lx, ly, c.life_t, c.seed + 560u, c.life_n) :
            cirrus_fbm(lx + 1.33f * c.evolve, ly + 1.33f * c.evolve_s, 2, c.seed + 560u, 1e-6f);
    cov = saturatef(cov + 0.55f * lv * (1.0f - closed));
  }
  /* Scattered cumulus from the moment at 46% cover (thinned or swollen), toward a closed deck
   * the one at 96%. Stored as square roots. */
  const float a = cirrus_smoothstep(0.35f, 0.85f, cov);
  float fp = mix(sqr(fp4.y), sqr(fp4.w), a);
  float top = mix(sqr(tp4.y), sqr(tp4.w), a) * (72.0f * 0.025f * kv); /* km above the base */
  const float th = clamp(0.32f - cov * 0.5f, 0.0f, 0.3f);
  fp = saturatef((fp - th - 0.05f) * 2.9f + (cov - 0.45f) * 0.5f);
  fp *= mix(1.0f, cirrus_smoothstep(0.2f, 0.55f, cm), clusters);
  fp = mix(fp, 1.0f, closed);
  top = fmaxf(top, closed * 0.35f * kv);
  if (fp <= 1e-3f || top <= 0.02f) {
    return 0.0f;
  }
  /* Cumulus profile: a flat base, full in the middle, rounding off toward the simulated tops. */
  top = fminf(fmaxf(top * 1.6f, 0.4f * kv) * 1.15f, 2.2f * kv);
  const float h = above / top;
  if (h >= 1.0f) {
    return 0.0f;
  }
  const float grad = cirrus_smoothstep(0.0f, 0.07f, h) *
                     (1.0f - cirrus_smoothstep(0.55f, 1.0f, h));
  /* Perlin-Worley heaps, a few hundred metres to a kilometre across. */
  const float S = 1.6f * kv;
  /* The shapes change with the scene time (`evolve`): the noise slides through them upward. */
  const float3 q = make_float3(p.x + lean + 0.45f * T * wx + c.evolve_s * S,
                               p.y + 0.45f * T * wy,
                               p.z - c.evolve * S) /
                   S;
  const float4 s = cumulus_noise(kg, sd, c.noise_id, q);
  float base = saturatef(cumulus_remap(s.x - 0.3f * (1.0f - s.y), 0.15f, 0.65f, 0.0f, 1.0f));
  /* A closed deck has no gaps between the heaps: they sit on a continuous layer. */
  base = fmaxf(base, closed * 0.85f * (1.0f - h));
  base *= grad;
  /* The footprint cuts the heaps; narrower toward the top (domes). */
  const float cv = fp * (1.0f - 0.45f * h * h);
  float d = saturatef(cumulus_remap(base, 1.0f - cv, 1.0f, 0.0f, 1.0f)) * cv;
  if (d <= 0.0f) {
    return 0.0f;
  }
  /* Billows: inverted Worley (round puffs) eat into the surface; wispy right at the base. */
  const float3 qd = q * (4.0f * kv / kd) + make_float3(0.37f, 0.11f, 0.73f);
  float hf = cumulus_noise(kg, sd, c.noise_id, qd).w;
  if (detail) {
    const float cb = 0.4226f, sb = 0.9063f;
    const float3 qd2 = make_float3(cb * qd.x - sb * qd.y, sb * qd.x + cb * qd.y, qd.z) * 2.9f +
                       make_float3(0.71f, 0.53f, 0.29f);
    hf = 0.65f * hf + 0.35f * cumulus_noise(kg, sd, c.noise_id, qd2).w;
    if (blur < 0.03f) {
      /* Up close the small puffs on the puffs. */
      const float3 qd3 = make_float3(qd2.y, -qd2.x, qd2.z) * 2.7f +
                         make_float3(0.19f, 0.83f, 0.41f);
      hf = 0.8f * hf + 0.2f * cumulus_noise(kg, sd, c.noise_id, qd3).w;
    }
  }
  const float hf_mod = mix(hf, 1.0f - hf, saturatef(h * 8.0f));
  const float er = 0.7f * saturatef(1.0f - 2.5f * blur);
  d = saturatef(cumulus_remap(d, hf_mod * er, 1.0f, 0.0f, 1.0f));
  /* The base is misty: it is where the droplets begin. */
  return saturatef(d / (0.13f + 0.5f * low * low + blur * 1.6f));
}

/* Test only: a fixed cluster of uniform spheres (km, from the eye), the same as in
 * tests/python/cumulus_reference.py, so the lighting can be compared with a path-traced volume. */
ccl_device float cumulus_density_test(const float3 p)
{
  const float4 s[4] = {make_float4(0.0f, 5.0f, 1.8f, 0.7f),
                       make_float4(0.6f, 5.2f, 1.6f, 0.5f),
                       make_float4(-0.55f, 4.9f, 1.55f, 0.5f),
                       make_float4(0.1f, 5.1f, 2.4f, 0.45f)};
  for (int i = 0; i < 4; i++) {
    if (len(p - make_float3(s[i].x, s[i].y, s[i].z)) < s[i].w) {
      return 1.0f;
    }
  }
  return 0.0f;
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
  if (c.test_shape) {
    return cumulus_density_test(p);
  }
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
  const float base_z =
      c.base +
      0.3f * saturatef(0.5f +
                       cirrus_fbm(p.x / (0.9f * S), p.y / (0.9f * S), 2, c.seed + 530u, 1e-6f));
  const float h = (p.z - base_z) / (c.thickness * weather.y);
  if (h <= 0.0f || h >= 1.0f) {
    return 0.0f;
  }
  /* Cumulus profile: a base rounded off from below, full in the middle, rounding off on top. */
  const float grad = cirrus_smoothstep(0.0f, 0.16f, h) *
                     (1.0f - cirrus_smoothstep(0.6f, 0.97f, h));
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
  const float3 qd = make_float3(p.x + 0.3f * lean + 0.45f * S * wx, py, p.z) / c.detail_scale +
                    swirl;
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
/* The density with Sky Loop: cross-faded with the clouds one loop of the wind back, or a sky that
 * repeats along the wind. */
ccl_device float cumulus_density_loop(KernelGlobals kg,
                                      ccl_private ShaderData *sd,
                                      const ccl_global SVMNodeTexSkyCumulusData &c,
                                      const float3 p,
                                      const float2 weather,
                                      const bool detail,
                                      const float blur)
{
  const float3 shift = make_float3(c.loop_shift_x, c.loop_shift_y, 0.0f);
  const bool field = c.les_id >= 0 || c.stamp_id >= 0;
  if (c.loop_repeat) {
    float2 band;
    const float s = sky_loop_band(
        make_float2(p.x, p.y), p.z, make_float2(shift.x, shift.y), &band);
    const float3 p0 = p + make_float3(band.x, band.y, 0.0f);
    float d = cumulus_density(
        kg, sd, c, p0, field ? weather : cumulus_weather(c, p0.x, p0.y), detail, blur);
    if (s > 0.0f) {
      const float3 p1 = p0 + shift;
      d = sky_loop_join(
          d,
          cumulus_density(
              kg, sd, c, p1, field ? weather : cumulus_weather(c, p1.x, p1.y), detail, blur),
          s);
    }
    return d;
  }
  const float d = cumulus_density(kg, sd, c, p, weather, detail, blur);
  if (c.loop_w <= 0.0f) {
    return d;
  }
  const float3 p1 = p + shift;
  return mix(d,
             cumulus_density(
                 kg, sd, c, p1, field ? weather : cumulus_weather(c, p1.x, p1.y), detail, blur),
             c.loop_w);
}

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
  /* Cloud Shadows: seen from the point the ray starts at (km), so a point under a cloud sees
   * the sun behind it. The sky baked for sampling stays seen from the origin. */
  float3 eye = zero_float3();
  if (c.use_eye && !(path_flag & PATH_RAY_IMPORTANCE_BAKE)) {
    eye = sd->ray_P * 0.001f;
    eye.z = fminf(eye.z, c.base - 0.05f);
  }
  const float base_above = c.base - eye.z;
  const float t0 = cumulus_distance_to(dir.z, base_above, earth);
  /* Far away the layer is a thin line in the haze. */
  const float max_distance = 400.0f;
  if (t0 > max_distance) {
    return sky_rgb;
  }
  /* The scattered clouds keep their own proportions: their tops are not cut by the thickness. */
  /* The simulated clouds keep their own height (72 levels of 25 m at Size 1): their tops are
   * not cut by the thickness. */
  const float top = (c.stamp_id >= 0) ?
                        fmaxf(c.thickness, 2.0f * c.stamp_size + 0.4f) :
                    (c.les_id >= 0) ?
                        fmaxf(c.thickness, 2.2f * cumulus_height_scale(c.les_tile / 6.4f)) :
                        c.thickness;
  const float t1 = fminf(cumulus_distance_to(dir.z, base_above + top, earth),
                         t0 + 22.0f * fmaxf(1.0f, cumulus_height_scale(c.les_tile / 6.4f) * 0.5f));

  /* Full detail, except where the sky is baked for sampling the light it casts. */
  const bool camera = (path_flag & PATH_RAY_IMPORTANCE_BAKE) == 0;
  const int steps = camera ? 176 : 12;
  const int light_steps = camera ? 6 : 2;
  const float dt = (t1 - t0) / float(steps);
  const float jitter = cirrus_unit(
      hash_uint3(__float_as_uint(dir.x), __float_as_uint(dir.y), __float_as_uint(dir.z)));

  const float cos_t = dot(dir, sun_dir);
  float phase[4];
  for (int k = 0; k < 4; k++) {
    const float g = powf(c.ms_g, float(k));
    phase[k] = 0.8f * cirrus_phase_hg(cos_t, 0.8f * g) + 0.2f * cirrus_phase_hg(cos_t, -0.3f * g);
  }
  /* The sun at the base and the top of the layer; in between it changes as through air
   * (exponentially), so the low parts of tall clouds are redder at sunset. */
  const float3 sun_xyz = make_float3(c.sun_x, c.sun_y, c.sun_z);
  const float3 sun_top = make_float3(c.sun_top_x, c.sun_top_y, c.sun_top_z);
  const float layer_h = fmaxf(c.thickness, 0.05f);
  /* Light from all around: the sky above at the tops, the horizon and the sunlit ground below. */
  const float3 amb_top = ambient.above * (M_PI_F * 0.38f);
  const float3 ground = sun_xyz * (fmaxf(sun_dir.z, 0.0f) * 0.25f);
  const float3 amb_bottom = (ground * 0.3f + ambient.below * (M_PI_F * 0.22f)) * c.amb_low;

  float transmittance = 1.0f;
  float3 light = zero_float3();
  float t_sum = 0.0f, w_sum = 0.0f;
  /* Wide steps through clear air, short ones once there is cloud, so near clouds stay crisp. */
  const int budget = camera ? 2 * steps : steps;
  float t_next = t0 + jitter * dt;
  float clear = 0.0f;
  bool inside = !camera;
  for (int i = 0; i < budget && t_next < t1; i++) {
    const float t = t_next;
    const float fine = camera ? clamp(0.001f * t, 0.2f * dt, dt) : dt;
    /* Never run out of steps before the end. */
    const float ds = fmaxf(inside ? fine : dt, (t1 - t) / float(budget - i));
    t_next = t + ds;
    float3 p = dir * t;
    p.z = t * dir.z + t * t * (1.0f - dir.z * dir.z) / (2.0f * earth);
    p.x += c.offset_x + eye.x;
    p.y += c.offset_y + eye.y;
    p.z += eye.z;
    /* Edges no sharper than a step can resolve. */
    /* The simulated field carries its own coverage and heights. */
    const float2 weather = (c.les_id >= 0 || c.stamp_id >= 0) ? make_float2(1.0f, 0.75f) :
                                                                cumulus_weather(c, p.x, p.y);
    const float rho = (weather.x < 1e-3f) ?
                          0.0f :
                          cumulus_density_loop(
                              kg, sd, c, p, weather, camera && inside && t < 60.0f, 0.7f * ds);
    if (rho < 1e-3f) {
      clear += ds;
      if (camera && clear > 1.5f * dt) {
        inside = false;
      }
      continue;
    }
    clear = 0.0f;
    if (!inside) {
      /* The cloud starts somewhere in the last wide step: go through that one again. */
      inside = true;
      t_next = fmaxf(t - dt, t0) + fine;
      continue;
    }
    /* Toward the sun: the cloud in between (its shape only), at growing steps. */
    float od = 0.0f, prev = 0.0f;
    for (int j = 0; j < light_steps; j++) {
      /* Shifted per pixel, so the shadow edges do not step in bands. */
      const float f = (float(j) + 0.35f + 0.65f * jitter) / float(light_steps);
      const float ld = 0.015f + 1.985f * f * f;
      const float3 q = p + sun_dir * ld;
      od += cumulus_density_loop(kg,
                                 sd,
                                 c,
                                 q,
                                 cumulus_weather(c, q.x, q.y),
                                 camera && j < 2 && t < 30.0f,
                                 0.5f * (ld - prev)) *
            c.sigma * (ld - prev);
      prev = ld;
    }
    /* Single scattering: exactly the sunlight that reaches the point, scattered once. */
    float scatter = c.ss_gain * phase[0] * expf(-od);
    /* Multiple scattering as octaves (Wrenninge 2013): each order carries less light (a),
     * reaches deeper (its extinction scaled by b) and scatters more evenly (g halved), so thick
     * clouds glow from within instead of going flat. It builds up only where there is cloud
     * enough around the point to scatter it (toward the sun and here): thin wisps and edges
     * get single scattering only, as in a path-traced volume. */
    float ms = 0.0f, a_k = c.ms_a, b_k = c.ms_b;
    for (int k = 1; k < 4; k++) {
      ms += a_k * phase[k] * expf(-od * b_k);
      a_k *= c.ms_a;
      b_k *= c.ms_b;
    }
    const float depth_here = od + rho * c.sigma * 0.3f;
    scatter += c.ms_gain * ms * (1.0f - expf(-c.ms_depth * depth_here));
    const float hn = saturatef((p.z - c.base) / (c.thickness * weather.y));
    /* Light of the sky around, shaded by the cloud over (and under) the point: bright at open
     * edges and tops, darker deep inside and under thick cloud. */
    float od_up = 0.0f, od_down = 0.0f;
    {
      const float3 u1 = p + make_float3(0.0f, 0.0f, 0.12f);
      const float3 u2 = p + make_float3(0.0f, 0.0f, 0.45f);
      const float3 d1 = p - make_float3(0.0f, 0.0f, 0.15f);
      od_up = (cumulus_density_loop(kg, sd, c, u1, cumulus_weather(c, u1.x, u1.y), false, 0.05f) *
                   0.2f +
               cumulus_density_loop(kg, sd, c, u2, cumulus_weather(c, u2.x, u2.y), false, 0.1f) *
                   0.5f) *
              c.sigma;
      od_down = cumulus_density_loop(kg, sd, c, d1, weather, false, 0.05f) * 0.25f * c.sigma;
    }
    const float occ_up = 0.1f + 0.9f * expf(-0.2f * od_up);
    const float occ_down = 0.25f + 0.75f * expf(-0.12f * od_down);
    const float3 amb = amb_top * ((0.45f + 0.55f * hn) * occ_up) +
                       amb_bottom * ((1.0f - hn) * 0.5f * occ_down);
    /* Deep inside, light that has scattered many times: a soft grey, not a blue shade. */
    const float fh = saturatef((p.z - c.base) / layer_h);
    float3 sun_here;
    sun_here.x = (sun_xyz.x > 1e-6f && sun_top.x > 1e-6f) ?
                     sun_xyz.x * powf(sun_top.x / sun_xyz.x, fh) :
                     sun_xyz.x + (sun_top.x - sun_xyz.x) * fh;
    sun_here.y = (sun_xyz.y > 1e-6f && sun_top.y > 1e-6f) ?
                     sun_xyz.y * powf(sun_top.y / sun_xyz.y, fh) :
                     sun_xyz.y + (sun_top.y - sun_xyz.y) * fh;
    sun_here.z = (sun_xyz.z > 1e-6f && sun_top.z > 1e-6f) ?
                     sun_xyz.z * powf(sun_top.z / sun_xyz.z, fh) :
                     sun_xyz.z + (sun_top.z - sun_xyz.z) * fh;
    const float3 source = sun_here * scatter + amb * (c.amb_gain / M_2PI_F);
    const float step_t = expf(-rho * c.sigma * ds);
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
  float3 t_air = make_float3(expf(-(c.rayleigh_r * column_r + c.mie * 2.5f * column_m)),
                             expf(-(c.rayleigh_g * column_r + c.mie * 2.5f * column_m)),
                             expf(-(c.rayleigh_b * column_r + c.mie * 2.5f * column_m)));
  const float3 cloud_rgb = xyz_to_rgb_clamped(kg, light);
  /* The haze glows like the clear sky there (the sun's disc is not in it). */
  const float3 haze = clear_sky;
  /* Behind cloud the sun's disc is hidden; only thin edges let it glow through. The cirrus
   * behind stays (it is brighter than the clear sky only where lit). */
  const float3 limit = max(clear_sky, xyz_to_rgb_clamped(kg, ambient.above)) * 1.5f;
  /* Only a light far brighter than that is the disc: the night sky behind stays (a dark rim
   * at the edges otherwise). */
  const float3 no_disc = mix(sky_rgb, min(sky_rgb, limit), sky_disc_gate(sky_rgb, limit));
  const float3 behind = mix(no_disc, sky_rgb, cirrus_smoothstep(0.6f, 0.95f, transmittance));
  /* Far clouds lose their contrast into the haze of the horizon (at sunset its glow). */
  float fade_far = 1.0f - expf(-dist / 70.0f);
  if (c.test_shape) {
    t_air = one_float3();
    fade_far = 0.0f;
  }
  const float3 cloud_far = mix(cloud_rgb, haze, 0.75f * fade_far);
  return behind * transmittance + cloud_far * t_air +
         haze * (one_float3() - t_air) * (1.0f - transmittance);
}

CCL_NAMESPACE_END
