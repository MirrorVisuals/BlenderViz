/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: Apache-2.0 */

#pragma once

/* BlenderViz: the night sky of the Sky Texture: stars, the Milky Way, the moon and the aurora,
 * behind the clouds. The Milky Way and the face of the moon are maps (or generated, without the
 * files), the rest is generated.
 *
 * Small sharp things (stars, the face of the moon) are only there for rays that look straight at
 * the sky (camera, mirrors, clear glass: #PATH_RAY_MIS_SKIP). For the light the sky casts, the
 * moon is an even disc sampled like the sun, and the stars are left to the sky glow: the same
 * light without the noise. */

#include "kernel/svm/fractal_noise.h"
#include "kernel/svm/sky_clouds.h"

CCL_NAMESPACE_BEGIN

/* Stars: one at most per cell of a cube around the viewer, in four layers from few and bright to
 * many and faint. `density` is how many of the cells have one. */
ccl_device float3 night_stars(const ccl_global SVMNodeTexSkyNightData &n,
                              const float3 q,
                              const float density,
                              const float pixel)
{
  const float3 a = fabs(q);
  uint face;
  float u, v, w;
  if (a.x >= a.y && a.x >= a.z) {
    face = (q.x > 0.0f) ? 0 : 1;
    u = q.y;
    v = q.z;
    w = a.x;
  }
  else if (a.y >= a.z) {
    face = (q.y > 0.0f) ? 2 : 3;
    u = q.x;
    v = q.z;
    w = a.y;
  }
  else {
    face = (q.z > 0.0f) ? 4 : 5;
    u = q.x;
    v = q.y;
    w = a.z;
  }
  /* Even angles, so the stars are spread evenly. */
  u = atanf(u / w) * (2.0f * M_2_PI_F);
  v = atanf(v / w) * (2.0f * M_2_PI_F);

  /* No smaller than a pixel: else they flicker in small renders. */
  float size = fmaxf(n.star_size, 0.6f * pixel);
  if (pixel > 0.0f) {
    /* Stars are points, however long the lens: no blurry discs up close. */
    size = fminf(size, 1.3f * pixel * fmaxf(n.star_size / 0.0004f, 1.0f));
  }
  const float spread = fminf(powf(n.star_size / size, 1.4f), 4.0f);

  float3 sum = zero_float3();
  float cells = 5.0f;
  float flux = 9.0f;
  for (int layer = 0; layer < 4; layer++) {
    const float cu = (u * 0.5f + 0.5f) * cells;
    const float cv = (v * 0.5f + 0.5f) * cells;
    const float iu = floorf(cu);
    const float iv = floorf(cv);
    const uint s = n.seed * 64u + face * 8u + uint(layer);
    const uint h = cirrus_hash(iu, iv, s);
    if (cirrus_unit(h) < density * ((layer < 2) ? 0.6f : 0.75f)) {
      const uint h1 = hash_uint2(h, 1u), h2 = hash_uint2(h, 2u), h3 = hash_uint2(h, 3u);
      /* Away from the edges of the cell, so none is cut off. */
      const float su = (iu + 0.08f + 0.84f * cirrus_unit(h1)) / cells * 2.0f - 1.0f;
      const float sv = (iv + 0.08f + 0.84f * cirrus_unit(h2)) / cells * 2.0f - 1.0f;
      const float tu = tanf(su * M_PI_4_F);
      const float tv = tanf(sv * M_PI_4_F);
      float3 star;
      if (face < 2) {
        star = make_float3((face == 0) ? 1.0f : -1.0f, tu, tv);
      }
      else if (face < 4) {
        star = make_float3(tu, (face == 2) ? 1.0f : -1.0f, tv);
      }
      else {
        star = make_float3(tu, tv, (face == 4) ? 1.0f : -1.0f);
      }
      const float3 d = q - normalize(star);
      const float r2 = dot(d, d) / (size * size);
      if (r2 < 16.0f) {
        const float m = cirrus_unit(h3);
        /* Within a layer too there are more faint ones. */
        const float b = flux * (0.35f + 2.6f * m * m * m);
        /* From orange to white to blue, most of them near white. */
        const float t = cirrus_unit(hash_uint2(h, 4u)) * 2.0f - 1.0f;
        const float3 warm = make_float3(1.0f, 0.72f, 0.45f);
        const float3 cold = make_float3(0.68f, 0.82f, 1.0f);
        const float3 tint = mix(one_float3(), (t < 0.0f) ? warm : cold, fabsf(t));
        sum += tint * (b * expf(-r2));
      }
    }
    cells *= 2.7f;
    flux *= 0.34f;
  }
  return sum * spread;
}

/* The Milky Way; `q` in its own frame: x to the core, z to the pole. Returns the light in xyz and
 * how dense the stars are in w. */
ccl_device float4 night_milky_way(const float3 q)
{
  /* The band is not straight-edged. */
  const float3 wobble = make_float3(q.x * 2.3f + 5.1f, q.y * 2.3f, q.z * 2.3f);
  const float b = q.z + 0.07f * (noise_fbm(wobble, 2.0f, 0.5f, 2.0f, true) - 0.5f);
  if (fabsf(b) > 0.75f) {
    return make_float4(0.0f, 0.0f, 0.0f, 0.0f);
  }
  const float l = atan2f(q.y, q.x);
  const float core = expf(-sqr(l / 0.42f));
  const float along = 0.3f + 0.7f * expf(-sqr(l / 1.15f));
  const float width = 0.105f + 0.085f * core;
  const float band = expf(-sqr(b / width));
  const float wide = expf(-fabsf(b) / 0.2f);

  /* Star clouds, longer along the band than across it. */
  const float3 p = make_float3(q.x * 6.0f, q.y * 6.0f, q.z * 9.0f);
  const float clouds = noise_fbm(p, 6.0f, 0.62f, 2.1f, true);
  const float lumps = cirrus_smoothstep(0.36f, 0.66f, clouds);
  /* Countless stars too faint to see one by one. */
  const float grain = 0.6f + 0.8f * noise_fbm(q * 70.0f, 2.0f, 0.7f, 2.3f, true);

  /* Dust lanes: along the middle, frayed, the widest near the core. */
  const float3 pd = make_float3(q.x * 4.0f + 17.0f, q.y * 4.0f - 3.0f, q.z * 9.0f);
  const float fray = noise_fbm(pd, 7.0f, 0.6f, 2.0f, true);
  const float lane = b - 0.018f + 0.42f * (fray - 0.5f);
  const float lane_width = 0.026f + 0.03f * expf(-sqr((l - 0.35f) / 0.6f));
  /* Broken up, not one dark line. */
  const float gaps = cirrus_smoothstep(
      0.36f, 0.56f, noise_fbm(q * 3.4f + 31.0f, 4.0f, 0.6f, 2.0f, true));
  float dust = expf(-sqr(lane / lane_width)) * (0.25f + 0.75f * gaps) * (0.5f + 0.5f * along);
  const float wisps = noise_fbm(
      make_float3(q.x * 8.0f - 9.0f, q.y * 8.0f, q.z * 15.0f), 6.0f, 0.62f, 2.1f, true);
  dust = fmaxf(dust, cirrus_smoothstep(0.49f, 0.64f, wisps) * band * 0.8f);

  const float light = along * (band * (0.2f + 1.3f * lumps) + 0.14f * wide) +
                      core * band * (0.3f + 0.5f * lumps);
  const float through = 1.0f - 0.88f * clamp(dust, 0.0f, 1.0f);

  const float3 blue = make_float3(0.72f, 0.82f, 1.0f);
  const float3 warm = make_float3(1.0f, 0.8f, 0.58f);
  float3 color = mix(blue, warm, clamp(core * 0.9f + 0.35f * band * along, 0.0f, 1.0f));
  /* Light that passes the dust gets redder. */
  color *= make_float3(through, powf(through, 1.15f), powf(through, 1.35f)) * (light * grain);
  return make_float4(color, clamp((0.6f * band + 0.4f * wide) * through, 0.0f, 1.0f));
}

/* The same from the map of the real one. */
ccl_device float4 night_milky_way_map(KernelGlobals kg,
                                      ccl_private ShaderData *sd,
                                      const int map_id,
                                      const float3 q)
{
  /* From galactic to celestial coordinates (J2000), which the map is in: its middle is at right
   * ascension 0, which increases to the left. */
  const float3 e = make_float3(-0.0548756f, -0.8734371f, -0.4838350f) * q.x +
                   make_float3(0.4941094f, -0.4448296f, 0.7469822f) * q.y +
                   make_float3(-0.8676661f, -0.1980764f, 0.4559838f) * q.z;
  const float2 uv = make_float2(fractf(0.5f - atan2f(e.y, e.x) * M_1_2PI_F),
                                0.5f + safe_asinf(e.z) * M_1_PI_F);
  const float3 c = max(
      make_float3(kernel_image_interp(kg, sd, uint(map_id), dual2(uv), IMAGE_MISSING_RGBA)),
      zero_float3());
  return make_float4(c * 3.4f, cirrus_smoothstep(0.02f, 0.12f, c.y));
}

ccl_device_inline float moon_mare(const float3 p,
                                  const float lat,
                                  const float lon,
                                  const float radius)
{
  const float3 c = make_float3(cosf(lat) * sinf(lon), sinf(lat), cosf(lat) * cosf(lon));
  const float d = len(p - c) / radius;
  return 1.0f - cirrus_smoothstep(0.62f, 1.22f, d);
}

/* Bright rays thrown out of a young crater. */
ccl_device_inline float moon_rays(const float3 p,
                                  const float lat,
                                  const float lon,
                                  const float reach)
{
  const float3 c = make_float3(cosf(lat) * sinf(lon), sinf(lat), cosf(lat) * cosf(lon));
  const float3 e = make_float3(cosf(lon), 0.0f, -sinf(lon));
  const float3 d = p - c;
  const float r = len(d) / reach;
  if (r > 1.0f) {
    return 0.0f;
  }
  const float angle = atan2f(dot(d, cross(c, e)), dot(d, e));
  const float streak = noise_3d(
      make_float3(cosf(angle) * 4.0f + lat * 9.0f, sinf(angle) * 4.0f, r * 1.5f));
  return sqr(1.0f - r) * cirrus_smoothstep(0.42f, 0.75f, streak) +
         (1.0f - cirrus_smoothstep(0.04f, 0.1f, r));
}

/* The face of the moon, at `u`, `v` (-1..1 across the disc, v up): how bright it is, lit from
 * `light` (z to the viewer). */
ccl_device float3 night_moon_face(KernelGlobals kg,
                                  ccl_private ShaderData *sd,
                                  const int map_id,
                                  const float u,
                                  const float v,
                                  const float3 light)
{
  const float z = sqrtf(fmaxf(1.0f - u * u - v * v, 0.0f));
  const float3 p = make_float3(u, v, z);
  float3 color = one_float3();
  float mare = 0.0f;
  float albedo = 1.0f;
  if (map_id >= 0) {
    const float2 uv = make_float2(0.5f + atan2f(p.x, p.z) * M_1_2PI_F,
                                  0.5f + safe_asinf(p.y) * M_1_PI_F);
    color = color_srgb_to_linear_v3(saturate(
        make_float3(kernel_image_interp(kg, sd, uint(map_id), dual2(uv), IMAGE_MISSING_RGBA))));
    mare = 1.0f - cirrus_smoothstep(0.25f, 0.5f, color.y);
    /* A little more contrast, for tone mapping takes some away. */
    color *= 1.9f * powf(fmaxf(color.y, 1e-4f) * 1.8f, 0.3f);
  }
  else {
    const float3 warp = make_float3(noise_fbm(p * 3.1f, 6.0f, 0.68f, 2.0f, true) - 0.5f,
                                    noise_fbm(p * 3.1f + 7.0f, 6.0f, 0.68f, 2.0f, true) - 0.5f,
                                    0.0f);
    const float3 m = p + warp * 0.75f;

    /* The dark seas, where they are on the near side (latitude, longitude, radius in radians). */
    mare = moon_mare(m, 0.58f, -0.28f, 0.33f);                      /* Imbrium. */
    mare = fmaxf(mare, moon_mare(m, 0.49f, 0.30f, 0.20f));          /* Serenitatis. */
    mare = fmaxf(mare, moon_mare(m, 0.15f, 0.54f, 0.25f));          /* Tranquillitatis. */
    mare = fmaxf(mare, moon_mare(m, 0.30f, 1.03f, 0.14f));          /* Crisium. */
    mare = fmaxf(mare, moon_mare(m, -0.14f, 0.89f, 0.19f));         /* Fecunditatis. */
    mare = fmaxf(mare, moon_mare(m, -0.26f, 0.61f, 0.11f));         /* Nectaris. */
    mare = fmaxf(mare, moon_mare(m, -0.36f, -0.28f, 0.22f) * 0.8f); /* Nubium. */
    mare = fmaxf(mare, moon_mare(m, -0.42f, -0.68f, 0.13f));        /* Humorum. */
    mare = fmaxf(mare, moon_mare(m, 0.32f, -0.98f, 0.36f) * 0.9f);  /* Procellarum. */
    mare = fmaxf(mare, moon_mare(m, 0.0f, -0.75f, 0.28f) * 0.9f);
    mare = fmaxf(mare, moon_mare(m, 0.12f, -0.50f, 0.18f) * 0.7f); /* Insularum. */
    mare = fmaxf(mare, moon_mare(m, 0.23f, 0.07f, 0.09f) * 0.7f);  /* Vaporum. */
    mare = fmaxf(mare, moon_mare(m, 0.98f, -0.2f, 0.14f) * 0.6f);  /* Frigoris. */
    mare = fmaxf(mare, moon_mare(m, 0.97f, 0.3f, 0.12f) * 0.6f);

    const float mottle = noise_fbm(p * 9.0f, 5.0f, 0.65f, 2.1f, true) - 0.5f;
    albedo = mix(0.95f, 0.34f, mare * (0.85f + 1.1f * mottle)) * (1.0f + 0.7f * mottle);

    float rays = moon_rays(p, -0.75f, -0.19f, 1.25f);              /* Tycho. */
    rays = fmaxf(rays, 0.7f * moon_rays(p, 0.17f, -0.35f, 0.42f)); /* Copernicus. */
    rays = fmaxf(rays, 0.6f * moon_rays(p, 0.14f, -0.66f, 0.28f)); /* Kepler. */
    rays = fmaxf(rays, 0.8f * moon_rays(p, 0.41f, -0.83f, 0.16f)); /* Aristarchus. */
    albedo += 0.3f * rays;
  }

  /* Craters, fewer on the seas: they tilt the surface, which shows where the light is low. */
  float3 slope = zero_float3();
  float cells = 6.0f;
  for (int octave = 0; octave < 3; octave++) {
    const float3 q = p * cells;
    const float3 base = floor(q);
    for (int k = 0; k < 27; k++) {
      const float3 cell = base + make_float3(float(k % 3) - 1.0f,
                                             float((k / 3) % 3) - 1.0f,
                                             float(k / 9) - 1.0f);
      const uint h = hash_uint4(
          uint(int(cell.x) + 512), uint(int(cell.y) + 512), uint(int(cell.z) + 512), uint(octave));
      const float3 c = cell + make_float3(cirrus_unit(h),
                                          cirrus_unit(hash_uint2(h, 1u)),
                                          cirrus_unit(hash_uint2(h, 2u)));
      const float radius = 0.16f + 0.34f * sqr(cirrus_unit(hash_uint2(h, 3u)));
      const float3 d = q - c;
      const float t = len(d) / radius;
      if (t < 1.35f && t > 1e-3f) {
        const float s = (t < 0.92f) ? t : (t < 1.0f) ? (1.0f - t) * 11.5f : (t - 1.35f) * 1.4f;
        slope += d * (s / (t * radius));
      }
    }
    cells *= 2.2f;
  }
  const float3 normal = normalize(p - slope * (0.34f * (1.0f - 0.65f * mare)));

  /* Dust scatters light straight back: a full moon is a flat disc, not a shaded ball. */
  const float smooth_light = dot(p, light);
  const float mu = fmaxf(dot(normal, light), 0.0f);
  const float lit = 2.0f * mu / (mu + fmaxf(z, 0.06f) + 0.02f);
  const float shade = mix(lit, 1.0f, 0.55f * cirrus_smoothstep(0.6f, 1.0f, light.z)) *
                      cirrus_smoothstep(-0.03f, 0.05f, smooth_light);
  /* Earthshine on the dark side. */
  return color * (albedo * (fminf(shade, 1.5f) + 0.006f));
}

/* Noise moving at `vx`, `vy` per second of the aurora's time `t` (see #sky_loop_move). */
ccl_device_inline float night_noise_moving(
    const float x, const float y, const float2 t, const float vx, const float vy, const uint seed)
{
  const float2 m = sky_loop_move(t, make_float2(vx, vy));
  return cirrus_noise(x + m.x, y + m.y, seed);
}

/* How bright the curtains of the aurora are at a point (km) seen from above. */
ccl_device float night_aurora_curtain(const ccl_global SVMNodeTexSkyNightData &n,
                                      const float x,
                                      const float y,
                                      const bool detail)
{
  const float ca = cosf(n.aurora_direction);
  const float sa = sinf(n.aurora_direction);
  const float a = x * ca + y * sa;
  const float2 t = make_float2(n.aurora_time, n.aurora_ts);
  /* Folds: large slow ones and tighter ones that travel along the curtain. */
  float b = y * ca - x * sa;
  b += 85.0f * night_noise_moving(a / 260.0f, b / 420.0f, t, 0.010f, 0.0f, n.seed + 21u);
  b += 26.0f * night_noise_moving(a / 62.0f, b / 130.0f, t, -0.035f, 0.012f, n.seed + 22u);
  if (detail) {
    b += 7.0f * night_noise_moving(a / 17.0f, b / 50.0f, t, 0.08f, 0.0f, n.seed + 23u);
  }

  const float spacing = 150.0f;
  const float k0 = floorf(b / spacing);
  float sum = 0.0f;
  for (int i = -1; i <= 1; i++) {
    const float k = k0 + float(i);
    const uint h = cirrus_hash(k, 0.0f, n.seed + 24u);
    const float d = b - (k + 0.5f + 0.5f * (cirrus_unit(h) - 0.5f)) * spacing;
    /* Sharp on one side, a soft veil on the other. */
    float sheet = expf(-sqr(d / (detail ? 4.5f : 12.0f))) * (detail ? 1.0f : 0.4f);
    sheet += 0.16f * ((d > 0.0f) ? expf(-d / 26.0f) : expf(d / 7.0f));
    if (sheet < 2e-3f) {
      continue;
    }
    const float shift = 37.0f * k;
    /* Off the grid of the noise, where it is always zero, and not quite straight across the
     * veil: else they line up in a dark seam overhead. */
    const float along = a + 16.0f * cirrus_noise(d / 25.0f, 0.5f, h) +
                        61.8f * (cirrus_unit(hash_uint2(h, 1u)) + 0.2f);
    const float row = shift + 0.43f;
    /* Where along the curtain it is lit, slowly changing. */
    const float lit = 0.5f + 0.75f * night_noise_moving(
                                         a / 230.0f + shift, shift, t, 0.0f, 0.006f, n.seed + 25u);
    const float on = cirrus_smoothstep(
        1.0f - n.aurora_amount - 0.18f, 1.0f - n.aurora_amount + 0.22f, lit);
    if (on <= 0.0f) {
      continue;
    }
    /* Rays: streaks along the field lines, the same at every height. */
    float ray = 0.5f +
                0.9f * night_noise_moving(along / 21.0f, row, t, 0.05f, 0.02f, n.seed + 26u);
    if (detail) {
      ray *= 0.75f + 0.8f * night_noise_moving(along / 5.0f, row, t, -0.16f, 0.05f, n.seed + 27u);
      ray *= 0.9f + 0.7f * night_noise_moving(along / 1.7f, row, t, -0.3f, 0.09f, n.seed + 28u);
    }
    sum += sheet * on * clamp(ray, 0.06f, 1.4f);
  }
  return sum;
}

ccl_device float3 night_aurora(const ccl_global SVMNodeTexSkyNightData &n,
                               const float3 dir,
                               const bool detail)
{
  const float earth = n.earth_radius;
  const int steps = detail ? 44 : 12;
  const float jitter = cirrus_unit(
      hash_uint3(__float_as_uint(dir.x), __float_as_uint(dir.y), __float_as_uint(dir.z)));
  const float bottom = 92.0f;
  const float height = 190.0f;

  float3 sum = zero_float3();
  for (int i = 0; i < steps; i++) {
    const float f = (float(i) + jitter) / float(steps);
    const float h = bottom + height * f * f;
    /* The distance to that height over a round Earth, and the length of the step. */
    const float a = fmaxf((1.0f - dir.z * dir.z) / (2.0f * earth), 1e-9f);
    const float root = sqrtf(dir.z * dir.z + 4.0f * a * h);
    const float t = (root - dir.z) / (2.0f * a);
    const float dt = 2.0f * height * f / (float(steps) * root);

    const float curtain = night_aurora_curtain(n, dir.x * t, dir.y * t, detail);
    if (curtain <= 0.0f) {
      continue;
    }
    const float above = h - 103.0f;
    const float rise = cirrus_smoothstep(-7.0f, 1.0f, above);
    const float up = fmaxf(above, 0.0f);
    /* Oxygen green, nitrogen pink at the lower edge, and oxygen red high up. */
    const float3 green = make_float3(0.12f, 1.0f, 0.36f) * (rise * expf(-up / 30.0f));
    const float3 pink = make_float3(0.75f, 0.16f, 0.62f) *
                        (0.7f * n.aurora_red * cirrus_smoothstep(-11.0f, -5.0f, above) *
                         (1.0f - cirrus_smoothstep(-5.0f, 6.0f, above)));
    const float3 red = make_float3(0.85f, 0.10f, 0.34f) *
                       (0.42f * n.aurora_red * cirrus_smoothstep(12.0f, 75.0f, above) *
                        expf(-up / 75.0f));
    sum += (green + pink + red) * (curtain * dt);
  }
  return sum * (n.aurora_strength * 0.03f);
}

/* The night behind the clouds, added to the sky; `sky_rgb` the sky so far. */
ccl_device float3 sky_night(KernelGlobals kg,
                            ccl_private ShaderData *sd,
                            const uint32_t path_flag,
                            const ccl_global SVMNodeTexSkyNightData &n,
                            const float3 dir,
                            const float3 moon_dir,
                            const float3 sky_rgb)
{
  const bool bake = (path_flag & PATH_RAY_IMPORTANCE_BAKE) != 0;
  const bool sharp = (path_flag & PATH_RAY_MIS_SKIP) != 0;
  const float pixel = (bake || !(sd->dI > 0.0f)) ? 0.0f : sd->dI;

  /* Air in front: near the horizon stars fade, and get redder. */
  const float mass = 1.0f / (fmaxf(dir.z, 0.0f) + 0.025f);
  const float3 air = make_float3(expf(-0.06f * mass), expf(-0.085f * mass), expf(-0.135f * mass));

  float3 night = zero_float3();
  float3 front = zero_float3();
  if (n.night > 0.0f) {
    float density = n.star_amount;
    float3 distant = zero_float3();
    if (n.star_strength > 0.0f || n.milky_strength > 0.0f) {
      const float3 pole = make_float3(n.pole_x, n.pole_y, n.pole_z);
      const float3 center = make_float3(n.center_x, n.center_y, n.center_z);
      const float3 q = make_float3(
          dot(dir, center), dot(dir, cross(pole, center)), dot(dir, pole));
      if (n.milky_strength > 0.0f) {
        const float4 milky = (n.milky_id >= 0) ? night_milky_way_map(kg, sd, n.milky_id, q) :
                                                 night_milky_way(q);
        distant += make_float3(milky) * n.milky_strength;
        density *= 1.0f + 0.6f * milky.w;
      }
      if (sharp && n.star_strength > 0.0f) {
        distant += night_stars(n, q, density, pixel) * n.star_strength;
      }
    }
    night += distant * air;
    if (n.aurora_strength > 0.0f) {
      night += night_aurora(n, dir, sharp) * air;
    }
    /* The glow of the night air, stronger low down where there is more of it. */
    const float low = expf(-fmaxf(dir.z, 0.0f) * 5.0f);
    front = make_float3(n.glow_r, n.glow_g, n.glow_b) * ((0.45f + low) * n.night);
    night = night * n.night + front;
  }

  /* The moon. */
  if (n.moon_half_angle > 0.0f) {
    const float angle = precise_angle(dir, moon_dir);
    const float3 face_rgb = xyz_to_rgb_clamped(
        kg, make_float3(n.moon_face_x, n.moon_face_y, n.moon_face_z));
    /* The glow around it, in thin haze. */
    const float r = angle / n.moon_half_angle;
    const float3 halo = face_rgb * (n.moon_halo * (0.05f / (1.0f + sqr(r * 0.45f)) +
                                                   0.012f * expf(-angle * 9.0f)));
    if (angle < n.moon_half_angle) {
      if (sharp) {
        const float3 right = safe_normalize(cross(moon_dir, make_float3(0.0f, 0.0f, 1.0f)));
        const float3 up = cross(right, moon_dir);
        const float inv = 1.0f / sinf(n.moon_half_angle);
        const float3 face = night_moon_face(kg,
                                            sd,
                                            n.moon_id,
                                            dot(dir, right) * inv,
                                            dot(dir, up) * inv,
                                            make_float3(n.moon_light_x, 0.0f, n.moon_light_z));
        /* It hides the stars behind it, not the glow of the air in front: its dark side is never
         * darker than the sky around it. */
        night = front + halo + face_rgb * face;
      }
      else if (n.moon_guided && !(bake && kernel_data.background.use_sun_guiding)) {
        night += xyz_to_rgb_clamped(kg, make_float3(n.moon_x, n.moon_y, n.moon_z));
      }
    }
    else {
      night += halo;
    }
  }
  return sky_rgb + night;
}

CCL_NAMESPACE_END
