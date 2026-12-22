/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * BlenderViz: the night sky of the Sky Texture: stars, the Milky Way, the moon and the aurora. The
 * same as `kernel/svm/sky_night.h` in Cycles.
 *
 * Small sharp things (stars, the face of the moon) are only there where the camera looks straight
 * at the sky. Where the sky is captured for the light it casts, the moon is an even disc, which
 * EEVEE then turns into a light like the sun.
 */

#pragma once

#include "gpu_shader_material_interface.bsl.hh"
#include "gpu_shader_material_sky_noise.bsl.hh"
#include "gpu_shader_material_tex_sky.bsl.hh"

struct SkyAurora {
  float strength;
  float amount;
  float direction;
  float red;
  /* Along and across (with a Sky Loop, #sky_loop_motion). */
  float2 time;
  uint seed;
};

/* Noise moving at `vx`, `vy` per second of the aurora's time `t`. */
float sky_night_noise_moving(float x, float y, float2 t, float vx, float vy, uint seed)
{
  float2 m = sky_loop_move(t, float2(vx, vy));
  return sky_noise(x + m.x, y + m.y, seed);
}

float3 sky_srgb_to_linear(float3 c)
{
  return mix(c / 12.92f, pow((c + 0.055f) / 1.055f, float3(2.4f)), step(float3(0.04045f), c));
}

/* Stars: one at most per cell of a cube around the viewer, in four layers from few and bright to
 * many and faint. `density` is how many of the cells have one. */
float3 sky_night_stars(float3 q, float density, float star_size, uint seed, float pixel)
{
  float3 a = abs(q);
  uint face;
  float u, v, w;
  if (a.x >= a.y && a.x >= a.z) {
    face = (q.x > 0.0f) ? 0u : 1u;
    u = q.y;
    v = q.z;
    w = a.x;
  }
  else if (a.y >= a.z) {
    face = (q.y > 0.0f) ? 2u : 3u;
    u = q.x;
    v = q.z;
    w = a.y;
  }
  else {
    face = (q.z > 0.0f) ? 4u : 5u;
    u = q.x;
    v = q.y;
    w = a.z;
  }
  /* Even angles, so the stars are spread evenly. */
  u = atan(u / w) * (4.0f / M_PI);
  v = atan(v / w) * (4.0f / M_PI);

  /* No smaller than a pixel: else they flicker. */
  float size = max(star_size, 0.6f * pixel);
  /* Stars are points, however long the lens: no blurry discs up close. */
  size = min(size, 1.3f * pixel * max(star_size / 0.0004f, 1.0f));
  float spread = min(pow(star_size / size, 1.4f), 4.0f);

  float3 sum = float3(0.0f);
  float cells = 5.0f;
  float flux = 9.0f;
  for (int layer = 0; layer < 4; layer++) {
    float iu = floor((u * 0.5f + 0.5f) * cells);
    float iv = floor((v * 0.5f + 0.5f) * cells);
    uint h = sky_hash(iu, iv, seed * 64u + face * 8u + uint(layer));
    if (sky_unit(h) < density * ((layer < 2) ? 0.6f : 0.75f)) {
      /* Away from the edges of the cell, so none is cut off. */
      float su = (iu + 0.08f + 0.84f * sky_unit(hash_uint2(h, 1u))) / cells * 2.0f - 1.0f;
      float sv = (iv + 0.08f + 0.84f * sky_unit(hash_uint2(h, 2u))) / cells * 2.0f - 1.0f;
      float tu = tan(su * (M_PI * 0.25f));
      float tv = tan(sv * (M_PI * 0.25f));
      float side = ((face & 1u) == 0u) ? 1.0f : -1.0f;
      float3 star = (face < 2u) ? float3(side, tu, tv) :
                    (face < 4u) ? float3(tu, side, tv) :
                                  float3(tu, tv, side);
      float3 d = q - normalize(star);
      float r2 = dot(d, d) / (size * size);
      if (r2 < 16.0f) {
        float m = sky_unit(hash_uint2(h, 3u));
        /* Within a layer too there are more faint ones. */
        float b = flux * (0.35f + 2.6f * m * m * m);
        /* From orange to white to blue, most of them near white. */
        float t = sky_unit(hash_uint2(h, 4u)) * 2.0f - 1.0f;
        float3 tint = (t < 0.0f) ? float3(1.0f, 0.72f, 0.45f) : float3(0.68f, 0.82f, 1.0f);
        sum += mix(float3(1.0f), tint, abs(t)) * (b * exp(-r2));
      }
    }
    cells *= 2.7f;
    flux *= 0.34f;
  }
  return sum * spread;
}

/* A map smoothly (cubic B-spline, as in Cycles), from four samples: no blocky pixels up close. */
float3 sky_night_map_cubic(sampler2D map, float2 uv)
{
  float2 size = float2(textureSize(map, 0).xy);
  float2 p = uv * size - 0.5f;
  float2 i = floor(p);
  float2 f = p - i;
  float2 g = 1.0f - f;
  float2 w0 = g * g * g / 6.0f;
  float2 w1 = (4.0f - 6.0f * f * f + 3.0f * f * f * f) / 6.0f;
  float2 w3 = f * f * f / 6.0f;
  float2 w2 = 1.0f - w0 - w1 - w3;
  float2 s0 = w0 + w1;
  float2 s1 = w2 + w3;
  float2 a = (i - 0.5f + w1 / s0) / size;
  float2 b = (i + 1.5f + w3 / s1) / size;
  float3 low = textureLod(map, float2(a.x, a.y), 0.0f).rgb * s0.x +
               textureLod(map, float2(b.x, a.y), 0.0f).rgb * s1.x;
  float3 high = textureLod(map, float2(a.x, b.y), 0.0f).rgb * s0.x +
                textureLod(map, float2(b.x, b.y), 0.0f).rgb * s1.x;
  return low * s0.y + high * s1.y;
}

/* The Milky Way from its map; `q` in its own frame: x to the core, z to the pole. Returns the
 * light in xyz and how dense the stars are in w. */
float4 sky_night_milky_way(sampler2D map, float3 q)
{
  /* From galactic to celestial coordinates (J2000), which the map is in: its middle is at right
   * ascension 0, which increases to the left. */
  float3 e = float3(-0.0548756f, -0.8734371f, -0.4838350f) * q.x +
             float3(0.4941094f, -0.4448296f, 0.7469822f) * q.y +
             float3(-0.8676661f, -0.1980764f, 0.4559838f) * q.z;
  float2 uv = float2(0.5f - atan(e.y, e.x) / (2.0f * M_PI),
                     0.5f + asin(clamp(e.z, -1.0f, 1.0f)) / M_PI);
  float3 c = max(sky_night_map_cubic(map, uv), float3(0.0f));
  return float4(c * 3.4f, sky_smoothstep(0.02f, 0.12f, c.y));
}

/* The face of the moon, at `u`, `v` (-1..1 across the disc, v up): how bright it is, lit from
 * `light` (z to the viewer). */
float3 sky_night_moon_face(sampler2D map, float u, float v, float3 light)
{
  float z = sqrt(max(1.0f - u * u - v * v, 0.0f));
  float3 p = float3(u, v, z);
  float2 uv = float2(0.5f + atan(p.x, p.z) / (2.0f * M_PI),
                     0.5f + asin(clamp(p.y, -1.0f, 1.0f)) / M_PI);
  float3 color = sky_srgb_to_linear(saturate(textureLod(map, uv, 0.0f).rgb));
  float mare = 1.0f - sky_smoothstep(0.25f, 0.5f, color.y);
  /* A little more contrast, for tone mapping takes some away. */
  color *= 1.9f * pow(max(color.y, 1e-4f) * 1.8f, 0.3f);

  /* Craters, fewer on the seas: they tilt the surface, which shows where the light is low. */
  float3 slope = float3(0.0f);
  float cells = 6.0f;
  for (int octave = 0; octave < 3; octave++) {
    float3 q = p * cells;
    float3 base = floor(q);
    for (int k = 0; k < 27; k++) {
      float3 cell = base +
                    float3(float(k % 3) - 1.0f, float((k / 3) % 3) - 1.0f, float(k / 9) - 1.0f);
      uint h = hash_uint4(
          uint(int(cell.x) + 512), uint(int(cell.y) + 512), uint(int(cell.z) + 512), uint(octave));
      float3 c = cell +
                 float3(sky_unit(h), sky_unit(hash_uint2(h, 1u)), sky_unit(hash_uint2(h, 2u)));
      float radius = 0.16f + 0.34f * square(sky_unit(hash_uint2(h, 3u)));
      float3 d = q - c;
      float t = length(d) / radius;
      if (t < 1.35f && t > 1e-3f) {
        float s = (t < 0.92f) ? t : ((t < 1.0f) ? (1.0f - t) * 11.5f : (t - 1.35f) * 1.4f);
        slope += d * (s / (t * radius));
      }
    }
    cells *= 2.2f;
  }
  float3 normal = normalize(p - slope * (0.34f * (1.0f - 0.65f * mare)));

  /* Dust scatters light straight back: a full moon is a flat disc, not a shaded ball. */
  float mu = max(dot(normal, light), 0.0f);
  float lit = 2.0f * mu / (mu + max(z, 0.06f) + 0.02f);
  float shade = mix(lit, 1.0f, 0.55f * sky_smoothstep(0.6f, 1.0f, light.z)) *
                sky_smoothstep(-0.03f, 0.05f, dot(p, light));
  /* Earthshine on the dark side. */
  return color * (min(shade, 1.5f) + 0.006f);
}

/* How bright the curtains of the aurora are at a point (km) seen from above. */
float sky_night_aurora_curtain(const SkyAurora &n, float x, float y, bool detail)
{
  float ca = cos(n.direction);
  float sa = sin(n.direction);
  float a = x * ca + y * sa;
  float2 t = n.time;
  /* Folds: large slow ones and tighter ones that travel along the curtain. */
  float b = y * ca - x * sa;
  b += 85.0f * sky_night_noise_moving(a / 260.0f, b / 420.0f, t, 0.010f, 0.0f, n.seed + 21u);
  b += 26.0f * sky_night_noise_moving(a / 62.0f, b / 130.0f, t, -0.035f, 0.012f, n.seed + 22u);
  if (detail) {
    b += 7.0f * sky_night_noise_moving(a / 17.0f, b / 50.0f, t, 0.08f, 0.0f, n.seed + 23u);
  }

  float spacing = 150.0f;
  float k0 = floor(b / spacing);
  float sum = 0.0f;
  for (int i = -1; i <= 1; i++) {
    float k = k0 + float(i);
    uint h = sky_hash(k, 0.0f, n.seed + 24u);
    float d = b - (k + 0.5f + 0.5f * (sky_unit(h) - 0.5f)) * spacing;
    /* Sharp on one side, a soft veil on the other. */
    float sheet = exp(-square(d / (detail ? 4.5f : 12.0f))) * (detail ? 1.0f : 0.4f);
    sheet += 0.16f * ((d > 0.0f) ? exp(-d / 26.0f) : exp(d / 7.0f));
    if (sheet < 2e-3f) {
      continue;
    }
    float shift = 37.0f * k;
    /* Off the grid of the noise, where it is always zero, and not quite straight across the
     * veil: else they line up in a dark seam overhead. */
    float along = a + 16.0f * sky_noise(d / 25.0f, 0.5f, h) +
                  61.8f * (sky_unit(hash_uint2(h, 1u)) + 0.2f);
    float row = shift + 0.43f;
    /* Where along the curtain it is lit, slowly changing. */
    float lit = 0.5f + 0.75f * sky_night_noise_moving(
                                   a / 230.0f + shift, shift, t, 0.0f, 0.006f, n.seed + 25u);
    float on = sky_smoothstep(1.0f - n.amount - 0.18f, 1.0f - n.amount + 0.22f, lit);
    if (on <= 0.0f) {
      continue;
    }
    /* Rays: streaks along the field lines, the same at every height. */
    float ray = 0.5f +
                0.9f * sky_night_noise_moving(along / 21.0f, row, t, 0.05f, 0.02f, n.seed + 26u);
    if (detail) {
      ray *= 0.75f +
             0.8f * sky_night_noise_moving(along / 5.0f, row, t, -0.16f, 0.05f, n.seed + 27u);
      ray *= 0.9f +
             0.7f * sky_night_noise_moving(along / 1.7f, row, t, -0.3f, 0.09f, n.seed + 28u);
    }
    sum += sheet * on * clamp(ray, 0.06f, 1.4f);
  }
  return sum;
}

float3 sky_night_aurora(const SkyAurora &n, float3 dir, float earth, bool detail)
{
  int steps = detail ? 44 : 12;
  float jitter = sky_jitter(dir);
  float bottom = 92.0f;
  float height = 190.0f;

  float3 sum = float3(0.0f);
  for (int i = 0; i < steps; i++) {
    float f = (float(i) + jitter) / float(steps);
    float h = bottom + height * f * f;
    /* The distance to that height over a round Earth, and the length of the step. */
    float a = max((1.0f - dir.z * dir.z) / (2.0f * earth), 1e-9f);
    float root = sqrt(dir.z * dir.z + 4.0f * a * h);
    float t = (root - dir.z) / (2.0f * a);
    float dt = 2.0f * height * f / (float(steps) * root);

    float curtain = sky_night_aurora_curtain(n, dir.x * t, dir.y * t, detail);
    if (curtain <= 0.0f) {
      continue;
    }
    float above = h - 103.0f;
    float rise = sky_smoothstep(-7.0f, 1.0f, above);
    float up = max(above, 0.0f);
    /* Oxygen green, nitrogen pink at the lower edge, and oxygen red high up. */
    float3 green = float3(0.12f, 1.0f, 0.36f) * (rise * exp(-up / 30.0f));
    float3 pink = float3(0.75f, 0.16f, 0.62f) *
                  (0.7f * n.red * sky_smoothstep(-11.0f, -5.0f, above) *
                   (1.0f - sky_smoothstep(-5.0f, 6.0f, above)));
    float3 red = float3(0.85f, 0.10f, 0.34f) *
                 (0.42f * n.red * sky_smoothstep(12.0f, 75.0f, above) * exp(-up / 75.0f));
    sum += (green + pink + red) * (curtain * dt);
  }
  return sum * (n.strength * 0.03f);
}

/* The night behind the clouds, added to the sky; `sky_color` the sky so far. */
[[node]]
void node_tex_sky_night(float3 co,
                        float4 sky_color,
                        float4 stars,         /* night, seed, strength, amount */
                        float4 settings,      /* star size, Milky Way, Earth radius, horizon */
                        float4 pole_halo,     /* pole of the Milky Way, halo of the moon */
                        float4 center_radius, /* its core, angular radius of the moon */
                        float4 glow_light,    /* night glow, the moon is a light */
                        float3 moon_disc,
                        float3 moon_face,
                        float3 moon_dir,
                        float4 phase_aurora, /* light on the moon x z, aurora strength, amount */
                        float4 aurora_settings, /* direction, red, speed, loop length (frames) */
                        sampler2D milky_map,
                        sampler2D moon_map,
                        [[resource_table]] KernelGlobals &kg,
                        const ShadingData &sd,
                        float4 &color)
{
  color = sky_color;
  float3 dir = normalize(co);
  float pixel = sky_pixel_size(dir);
  float elevation = M_PI_2 - atan(length(dir.xy), dir.z);
  if (elevation <= settings.w) {
    return;
  }
  bool sharp = sd.ray_type == RAY_TYPE_CAMERA;
  float night_amount = stars.x;
  uint seed = uint(int(stars.y));

  /* Air in front: near the horizon stars fade, and get redder. */
  float mass = 1.0f / (max(dir.z, 0.0f) + 0.025f);
  float3 air = exp(float3(-0.06f, -0.085f, -0.135f) * mass);

  float3 night = float3(0.0f);
  float3 front = float3(0.0f);
  if (night_amount > 0.0f) {
    float density = stars.w;
    float3 distant = float3(0.0f);
    if (stars.z > 0.0f || settings.y > 0.0f) {
      float3 pole = pole_halo.xyz;
      float3 center = center_radius.xyz;
      float3 q = float3(dot(dir, center), dot(dir, cross(pole, center)), dot(dir, pole));
      if (settings.y > 0.0f) {
        float4 milky = sky_night_milky_way(milky_map, q);
        distant += milky.xyz * settings.y;
        density *= 1.0f + 0.6f * milky.w;
      }
      if (sharp && stars.z > 0.0f) {
        distant += sky_night_stars(q, density, settings.x, seed, pixel) * stars.z;
      }
    }
    night += distant * air;
    if (phase_aurora.z > 0.0f) {
      float seconds = 0.0f;
      float frame = 0.0f;
      scene_time_uniforms(kg, seconds, frame);
      SkyAurora aurora;
      aurora.strength = phase_aurora.z;
      aurora.amount = phase_aurora.w;
      aurora.direction = aurora_settings.x;
      aurora.red = aurora_settings.y;
      float period = aurora_settings.w * scene_frame_duration_uniform(kg);
      aurora.time = sky_loop_motion(aurora_settings.z, seconds, period);
      aurora.seed = seed;
      night += sky_night_aurora(aurora, dir, settings.z, sharp) * air;
    }
    /* The glow of the night air, stronger low down where there is more of it. */
    front = glow_light.xyz * (0.45f + exp(-max(dir.z, 0.0f) * 5.0f)) * night_amount;
    night = night * night_amount + front;
  }

  /* The moon. */
  float radius = center_radius.w;
  if (radius > 0.0f) {
    float angle = sky_precise_angle(dir, moon_dir);
    if (!sharp && glow_light.w > 0.0f) {
      /* No smaller than a few pixels of the capture, with the same light: else the moonlight would
       * depend on how the pixels happen to fall on the disc. */
      float wide = max(radius, 2.5f * pixel);
      if (angle < wide) {
        night += moon_disc * square(radius / wide);
      }
    }
    /* The glow around it, in thin haze. */
    float r = angle / radius;
    float3 halo = moon_face * (pole_halo.w *
                               (0.05f / (1.0f + square(r * 0.45f)) + 0.012f * exp(-angle * 9.0f)));
    if (angle < radius) {
      if (sharp) {
        float3 right = normalize(cross(moon_dir, float3(0.0f, 1e-5f, 1.0f)));
        float3 up = cross(right, moon_dir);
        float inv = 1.0f / sin(radius);
        /* It hides the stars behind it, not the glow of the air in front: its dark side is never
         * darker than the sky around it. */
        night = front + halo +
                moon_face * sky_night_moon_face(moon_map,
                                                dot(dir, right) * inv,
                                                dot(dir, up) * inv,
                                                float3(phase_aurora.x, 0.0f, phase_aurora.y));
      }
    }
    else {
      night += halo;
    }
  }
  color = float4(sky_color.rgb + night, 1.0f);
}
