/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * BlenderViz: the cirrus clouds of the Sky Texture: a thin layer on a sphere around the Earth,
 * procedural or from a photo. The same as in Cycles (`kernel/svm/sky_clouds.h`). Lengths in km.
 */

#pragma once

#include "gpu_shader_material_interface.bsl.hh"
#include "gpu_shader_material_sky_noise.bsl.hh"

struct SkyCirrus {
  /* Sun irradiance at the cloud height (XYZ). */
  float3 sun;
  /* Height of the clouds above the eye, and the Earth radius at the eye. */
  float altitude;
  float earth;
  float amount;
  float density;
  float direction;
  float scale;
  float turbulence;
  float dapple;
  float comb;
  float2 offset;
  /* Sky Loop: one loop of the wind backward, cross-faded in by `loop_fade`, or a sky that repeats
   * along it. */
  float2 loop_shift;
  float loop_fade;
  bool loop_repeat;
  /* Natural or combed. */
  bool natural;
  /* Optical depth of the air between the eye and the clouds (straight up), and the part of the
   * sky's light that comes from there. */
  float3 extinction;
  float below;
  uint seed;
  /* With a cloud map. */
  float map_shading;
  float detail;
  float edge_softness;
  float edge_detail;
};

/* Density (0..1) of the cirrus layer at layer position x, y; `footprint` is the size of a pixel
 * there. */
float sky_cirrus_density(const SkyCirrus &c, float px, float py, float footprint)
{
  uint s = c.seed;
  float x = px + c.offset.x;
  float y = py + c.offset.y;
  float ca = cos(c.direction);
  float sa = sin(c.direction);
  float u = (x * ca + y * sa) / c.scale;
  float v = (-x * sa + y * ca) / c.scale;
  float fp = footprint / c.scale;

  /* Where the bands themselves are too small to see (toward the horizon): their average, the
   * whitish haze of distant cirrus. */
  float resolved = saturate((log2(5.0f / (3.0f * fp)) + 2.0f) / 3.0f);
  float average = 0.18f * sky_smoothstep(0.0f, 0.8f, c.amount);
  if (resolved <= 0.0f) {
    return average;
  }

  /* Gentle large bends (turbulence), and smaller curls for hooks. */
  float turb = c.turbulence;
  float uw = u;
  float vw = v;
  if (turb > 0.0f) {
    uw += sky_fbm(u / 40.0f, v / 40.0f, 3, s + 3u, fp / 40.0f) * 10.0f * turb +
          sky_fbm(u / 4.0f, v / 4.0f, 2, s + 7u, fp / 4.0f) * 1.2f * turb;
    vw += sky_fbm(u / 40.0f + 5.2f, v / 40.0f - 1.3f, 3, s + 5u, fp / 40.0f) * 10.0f * turb +
          sky_fbm(u / 4.0f - 2.1f, v / 4.0f + 4.4f, 2, s + 9u, fp / 4.0f) * 1.2f * turb;
  }

  /* Cirrus forms long torn bands along the wind; cloudlet fields (dapple) broader patches. */
  float dp = c.dapple;
  float cover = sky_fbm(uw / (30.0f - 8.0f * dp), vw / (5.0f + 13.0f * dp), 4, s + 11u, fp / 5.0f);
  float threshold = 0.25f - 0.8f * c.amount;

  /* Fibres combed through the band at an angle to it: streaks of random width. */
  float cg = cos(c.comb);
  float sg = sin(c.comb);
  float uf = uw * cg + vw * sg;
  float vf = -uw * sg + vw * cg;
  float fib = sky_fbm(uf / 9.0f, vf / 0.25f, 4, s + 21u, fp / 0.25f);
  float fib2 = sky_fbm(uw / 10.0f, vw / 0.35f, 3, s + 23u, fp / 0.35f);
  float fibres = pow(saturate(0.5f + 1.3f * (0.8f * fib + 0.2f * fib2)), 1.5f);
  /* The edges of the band fray along the fibres. */
  float mask = sky_smoothstep(threshold, threshold + 0.5f, cover + 0.3f * (fibres - 0.45f));
  if (mask <= 0.0f) {
    return average * (1.0f - resolved);
  }

  /* A soft veil, thickest in the middle of a band. */
  float veil = mask * (0.55f + 0.45f * sky_fbm(uw / 6.0f, vw / 1.5f, 3, s + 13u, fp / 1.5f));

  float shape = 0.0f;
  if (dp < 1.0f) {
    shape += veil * (0.2f + 1.5f * pow(fibres, 1.6f)) * (1.0f - dp);
  }
  if (dp > 0.0f) {
    /* Mackerel sky: wavy rows across the wind, each broken at random into puffy cloudlets. */
    float period = 1.5f;
    float phase = uw / period + 0.9f * sky_fbm(uw / 7.0f, vw / 7.0f, 2, s + 51u, fp / 7.0f) +
                  0.12f * sky_fbm(uw / 0.4f, vw / 0.4f, 2, s + 53u, fp / 0.4f);
    float row = floor(phase);
    float across = phase - row - 0.5f;
    float erosion = 0.22f * sky_fbm(uw / 0.15f, vw / 0.15f, 3, s + 49u, fp / 0.15f);
    /* Along each row, cloudlets of random length with gaps: soft ellipses. */
    float along = vw / 1.1f + row * 0.37f;
    float k0 = floor(along);
    float lets = 0.0f;
    for (int dk = -1; dk <= 1; dk++) {
      float k = k0 + float(dk);
      float h = sky_unit(sky_hash(row, k, s + 61u));
      float h2 = sky_unit(sky_hash(row, k, s + 63u));
      float present = sky_smoothstep(-0.05f, 0.15f, h - (0.1f - 0.6f * (mask - 0.5f)));
      if (present <= 0.0f) {
        continue;
      }
      float center = k + 0.5f + (h2 - 0.5f) * 0.4f;
      float len = 0.45f + 0.35f * h;
      float width = 0.3f + 0.12f * h2;
      float dist = sqrt(square(across / width) + square((along - center) / len));
      lets = max(lets, sky_smoothstep(1.05f, 0.2f, dist + erosion) * present * (0.6f + 0.4f * h2));
    }
    /* Rows smaller than a few pixels blur into their average. */
    float rows_seen = saturate(period / (3.0f * fp) - 1.0f);
    lets = lets * rows_seen + 0.25f * (1.0f - rows_seen);
    float dapple = sky_smoothstep(0.0f, 0.5f, mask) * lets * 1.6f;
    dapple = mix(dapple, veil * 0.6f, saturate((fp - 0.1f) / 0.3f));
    shape += dapple * dp;
  }

  return saturate(shape * resolved + average * (1.0f - resolved));
}

/* Natural cirrus: ice falls from small cells and the wind, changing with height, draws it out into
 * long curved trails, thick at the cell and fading along the way. So the cells (noise of width
 * `width`, `stretch` times as long) are smeared along such a trail: from `angle`, turning by
 * `bend` over its `reach`. Several sizes of cells give the bands, the strands in them and the
 * fibres. */
float sky_cirrus_trails(float u,
                        float v,
                        float reach,
                        float width,
                        float stretch,
                        int steps,
                        float angle,
                        float bend,
                        int octaves,
                        float gain,
                        float fade,
                        uint s,
                        float footprint)
{
  /* All of it smaller than a pixel. */
  if (width <= 2.5f * footprint) {
    return 0.0f;
  }
  float total = 0.0f;
  float weight_sum = 0.0f;
  for (int k = 0; k < steps; k++) {
    float h = (float(k) + 0.5f) / float(steps);
    float a = angle + bend * h;
    float x = u - reach * h * cos(a);
    float y = v - reach * h * sin(a);
    float weight = exp(-fade * h) * min(1.0f, 5.0f * h);
    float freq = 1.0f;
    float freq_along = 1.0f;
    float amp = 1.0f;
    for (int o = 0; o < octaves; o++) {
      float w = saturate(width / (freq * 2.5f * footprint) - 1.0f);
      if (w > 0.0f) {
        total += weight * amp * w *
                 sky_noise(x * freq_along / (width * stretch) + 31.0f * float(o),
                           y * freq / width - 17.0f * float(o),
                           s + uint(o));
      }
      amp *= gain;
      freq *= 2.1f;
      /* The finer, the longer for their width: hairs, not dabs. */
      freq_along *= 1.6f;
    }
    weight_sum += weight;
  }
  return total / weight_sum;
}

/* Streaks of ice falling out of uneven heads: the heads are bright, small and few (the exponential
 * of a noise), each draws a trail that bends with the wind, frays and fades. About 1 on average.
 */
float sky_cirrus_streaks(float2 p,
                         float reach,
                         float width,
                         float stretch,
                         int steps,
                         float axis,
                         float angle,
                         float bend,
                         float contrast,
                         float fade,
                         uint s,
                         float footprint)
{
  float total = 0.0f;
  float weight_sum = 0.0f;
  /* The heads are drawn out along one axis: turning it from place to place would wind them up. */
  float ca = cos(axis);
  float sa = sin(axis);
  for (int k = 0; k < steps; k++) {
    float h = (float(k) + 0.5f) / float(steps);
    float a = bend * h;
    /* How far a step goes across the heads: finer ones would show once per step, as ripples. */
    float across = reach / float(steps) * abs(sin(angle + a * (1.0f + h) - axis));
    float x = p.x - reach * h * cos(angle + a);
    float y = p.y - reach * h * sin(angle + a);
    /* Along and across the trail. */
    float u = (x * ca + y * sa) / stretch;
    float v = -x * sa + y * ca;
    float n = 0.0f;
    float amp = 1.0f;
    float freq = 1.0f;
    float freq_along = 1.0f;
    for (int o = 0; o < 4; o++) {
      float w = saturate(width / (freq * 2.5f * max(footprint, 1.2f * across)) - 1.0f);
      if (w > 0.0f) {
        n += amp * w *
             sky_noise(u * freq_along / width + 31.0f * float(o),
                       v * freq / width - 17.0f * float(o),
                       s + uint(o));
      }
      amp *= 0.66f;
      freq *= 2.2f;
      freq_along *= 1.7f;
    }
    float weight = exp(-fade * h);
    total += weight * exp(contrast * n - 0.05f * contrast * contrast);
    weight_sum += weight;
  }
  return total / weight_sum;
}

/* Round puffs, one per cell, each of its own size and place: how thick they are at `p` (0..1).
 * `size` is their radius in cells. Where they touch, creases stay between them. */
float sky_cirrus_puffs(float2 p, float size, uint s)
{
  float2 cell = floor(p);
  float thick = 0.0f;
  for (int j = -1; j <= 1; j++) {
    for (int i = -1; i <= 1; i++) {
      float cx = cell.x + float(i);
      float cy = cell.y + float(j);
      uint h = sky_hash(cx, cy, s);
      float dx = cx + 0.5f + 0.5f * (sky_unit(h) - 0.5f) - p.x;
      float dy = cy + 0.5f + 0.7f * (sky_unit(hash_uint2(h, 1u)) - 0.5f) - p.y;
      float grown = sky_unit(hash_uint2(h, 2u));
      float radius = size * (0.55f + 0.6f * grown);
      float t = max(1.0f - (dx * dx + dy * dy) / max(radius * radius, 1e-4f), 0.0f);
      thick = max(thick, t * (0.55f + 0.45f * grown));
    }
  }
  return thick;
}

/* Density (0..1) of natural cirrus: silky sheets and bands of trails (see above), or with dapple a
 * rippled sheet broken into cloudlets (cirrocumulus, "mackerel sky"). The thickness follows the
 * exponential of the noise, as in nature: a wide range from faint veils to bright cores. */
float sky_cirrus_natural_density(const SkyCirrus &c, float px, float py, float footprint)
{
  uint s = c.seed * 131u + 1009u;
  float x = px + c.offset.x;
  float y = py + c.offset.y;
  float ca = cos(c.direction);
  float sa = sin(c.direction);
  float u = (x * ca + y * sa) / c.scale;
  float v = (-x * sa + y * ca) / c.scale;
  float fp = footprint / c.scale;
  float turb = c.turbulence / 0.6f;
  float dp = c.dapple;

  /* The bands bend gently, and the wind that draws the trails turns from place to place. */
  float uw = u + 7.0f * sky_fbm(u / 34.0f, v / 34.0f, 2, s + 1u, fp / 34.0f);
  float vw = v + 9.0f * sky_fbm(u / 34.0f + 5.0f, v / 34.0f - 3.0f, 2, s + 5u, fp / 34.0f);
  /* Rougher or smoother parts of the sky. */
  float rough = sky_smoothstep(
      -0.25f, 0.4f, sky_fbm(uw / 13.0f, vw / 9.0f, 2, s + 61u, fp / 9.0f));

  float density = 0.0f;
  if (dp < 1.0f) {
    /* Eddies, large ones first: each carries the smaller ones along, so the fibres curl, gather
     * and spread instead of running side by side. */
    float2 e = float2(uw, vw);
    float size = 12.0f;
    float push = 3.2f * turb;
    for (int k = 0; k < 3; k++) {
      uint se = s + 101u + uint(k) * 4u;
      e += push *
           float2(sky_noise(e.x / size + 3.7f, e.y / size, se) * 1.5f,
                  sky_noise(e.x / size, e.y / size - 5.1f, se + 1u)) *
           saturate(size / (2.5f * fp) - 1.0f);
      size *= 0.4f;
      push *= 0.2f + 0.12f * rough;
    }
    float angle = 0.9f * sky_fbm(u / 26.0f, v / 20.0f, 2, s + 11u, fp / 20.0f);
    float bend = c.comb * (1.0f + 0.8f * sky_noise(u / 17.0f, v / 12.0f, s + 15u));
    float bands = sky_cirrus_trails(
        uw, vw, 16.0f, 3.2f, 2.2f, 8, angle, bend, 2, 0.5f, 2.0f, s + 21u, fp);
    float cover = 1.5f * sky_fbm(uw / 36.0f, vw / 16.0f, 3, s + 51u, fp / 16.0f) + 1.9f * bands -
                  (0.85f - 1.15f * c.amount);
    /* The streaks cross the band they fall from at an angle: long ones, and shorter ones that
     * start at another angle. */
    float cross_angle = angle + 0.4f + 0.6f * sky_noise(u / 21.0f, v / 15.0f, s + 17u);
    float set1 = sky_cirrus_streaks(
        e, 7.0f, 1.3f, 2.6f, 18, 0.4f + 0.5f * c.comb, cross_angle, bend, 2.6f, 2.6f, s + 31u, fp);
    float set2 = sky_cirrus_streaks(e,
                                    3.6f,
                                    0.8f,
                                    2.2f,
                                    14,
                                    -0.3f + 0.7f * c.comb,
                                    cross_angle - 0.7f,
                                    1.5f * bend,
                                    2.6f,
                                    2.2f,
                                    s + 41u,
                                    fp);
    float turns = sky_smoothstep(
        -0.25f, 0.25f, sky_fbm(e.x / 5.0f, e.y / 3.0f, 2, s + 45u, fp / 3.0f));
    float streaks = mix(set1, set2, 0.1f + 0.7f * turns);
    /* Everything is a little fuzzy, and the heads are turbulent tufts. */
    /* Only partly carried by the eddies: they would press it into stripes. */
    float2 f = float2(uw, vw) * 0.7f + e * 0.3f;
    float fuzz = sky_fbm_gain(f.x / 0.9f, f.y / 0.6f, 5, s + 71u, fp / 0.6f, 0.68f);
    float heads = sky_smoothstep(0.1f, 0.9f, cover) * rough;
    float veil = 0.2f * exp(min(2.8f * cover, 2.0f));
    float d = veil * (0.25f + 0.75f * streaks) * exp((0.7f + 2.2f * heads) * fuzz);
    density += (1.0f - dp) * max(d / (1.0f + 0.7f * d) - 0.012f, 0.0f);
  }
  if (dp > 0.0f) {
    density = min(density, 1.0f - dp);
    /* The footprint is that along the view: across it the cloudlets are seen much further away. */
    fp *= 0.45f;
    float period = 0.6f;
    /* Bands across the wind that curve; the puffs themselves are not stretched. */
    float2 r = float2(u, v) +
               3.4f * float2(sky_fbm(u / 21.0f, v / 21.0f, 1, s + 81u, fp / 21.0f),
                             sky_fbm(u / 21.0f + 7.0f, v / 21.0f, 1, s + 83u, fp / 21.0f));
    /* Turbulence shifts the puffs out of line. */
    float2 q = r / period;
    q += 0.5f * float2(sky_fbm(q.x / 1.9f, q.y / 1.9f, 2, s + 85u, fp / period),
                       sky_fbm(q.x / 1.9f + 9.0f, q.y / 1.9f, 2, s + 86u, fp / period));
    float2 curl = float2(sky_fbm(q.x * 2.1f, q.y * 2.1f, 3, s + 91u, 2.1f * fp / period),
                         sky_fbm(q.x * 2.1f + 5.0f, q.y * 2.1f, 3, s + 92u, 2.1f * fp / period));
    /* How filled in the field is: from faint small cloudlets at its edges to rows that touch. */
    float fill = 1.8f * sky_fbm(uw / 24.0f, vw / 17.0f, 3, s + 89u, fp / 17.0f) +
                 1.2f * (c.amount - 0.5f);
    float full = sky_smoothstep(-0.45f, 0.5f, fill);
    /* The bands: long rows where the sheet is thick. Between them it goes on, as smaller and
     * thinner puffs and haze: empty gaps look cut out. */
    float rows = saturate(1.0f + 1.4f * sky_fbm(u / 11.0f, v / 11.0f, 2, s + 87u, fp / 11.0f));
    /* Neither evenly spaced nor equally wide. */
    float bow = 1.4f * sky_fbm(r.x / 2.2f, r.y / 2.6f, 2, s + 93u, fp / 2.2f) +
                4.5f * sky_fbm(r.x / 6.0f, r.y / 9.0f, 1, s + 96u, fp / 6.0f) + 0.8f * curl.x;
    float wave = 0.5f + 0.5f * sin(r.x * (2.0f * M_PI / 1.7f) + bow);
    float gaps = sky_fbm(r.x / 2.6f, r.y / 1.7f, 2, s + 94u, fp / 1.7f);
    float wide = 0.35f * sky_fbm(r.x / 3.1f, r.y / 5.0f, 2, s + 98u, fp / 3.1f);
    float band = sky_smoothstep(-wide, 0.95f - wide, wave) * saturate(0.85f + 1.3f * gaps);
    band = mix(0.75f, band, rows);
    float thin = saturate(0.6f +
                          1.5f * sky_fbm(r.x / 3.3f + 3.0f, r.y / 2.4f, 3, s + 101u, fp / 2.4f));
    float size = 0.86f * (0.65f + 0.35f * full) * mix(0.6f, 1.15f, band);
    float2 bent = q + 0.16f * curl;
    float large = sky_cirrus_puffs(bent, size, s + 95u);
    float small = sky_cirrus_puffs(bent * 2.1f + 0.37f, 0.9f * size, s + 97u);
    /* Fraying eats into the thin edges, not into the round tops. */
    float fray = sky_fbm_gain(q.x * 3.1f, q.y * 3.1f, 4, s + 99u, 3.1f * fp / period, 0.62f);
    /* Along a band the puffs run into each other. */
    float core = 0.24f * band * (0.75f + 0.6f * curl.y);
    float thick = max(max(large, 0.45f * small), core);
    thick = saturate(thick + 0.55f * fray * saturate(5.0f * thick) * (1.0f - 0.6f * thick) -
                     0.04f);
    float seen = saturate(period / (2.5f * fp) - 1.0f);
    thick = mix(0.36f * full, thick, seen);
    float puffs = 0.8f * thick * (0.3f + 0.9f * thick) * mix(0.4f * thin, 1.0f, band);
    float haze = 0.06f * full * (thin + 0.5f * band) *
                 saturate(1.0f + 1.1f * fray + 1.2f * curl.y);
    /* Toward the edges of the field all of it fades out. */
    density += dp * sky_smoothstep(0.0f, 0.55f, full) * (puffs + haze);
  }
  return saturate(density);
}

/* The density in the chosen style. */
float sky_cirrus_style_density(const SkyCirrus &c, float x, float y, float footprint)
{
  if (c.natural) {
    return sky_cirrus_natural_density(c, x, y, footprint);
  }
  return sky_cirrus_density(c, x, y, footprint);
}

/* Light the cloud of opacity `alpha` (optical depth `tau`) seen in `dir`, and put it in front of
 * the sky. `relief` brightens the sides facing the sun and shades the others. */
float3 sky_cirrus_light(const SkyCirrus &c,
                        float3 dir,
                        float3 sun_dir,
                        float3 sky_rgb,
                        float3 ambient_above,
                        float3 ambient_below,
                        float3 to_r,
                        float3 to_g,
                        float3 to_b,
                        float alpha,
                        float tau,
                        float relief)
{
  /* Sunlight. Ice crystals scatter strongly forward and some backward. Light scattered many times
   * inside the cloud is approximated by octaves (Wrenninge, Hillaire): each one weaker, less
   * forward and less dimmed by the way to the sun, so thick clouds stay luminous. */
  float cos_t = dot(dir, sun_dir);
  float tau_vertical = tau * max(dir.z, 0.15f);
  /* A cirrus sheet is thin: even with the sun low, the light reaching a point has crossed only a
   * little of it. */
  float tau_sun = min(0.5f * tau_vertical / max(sun_dir.z + 0.05f, 0.15f), 1.2f * tau_vertical);
  float thick = 1.0f - exp(-2.0f * tau);
  float scatter = 0.0f;
  float weight = 1.0f;
  float extinction = 1.0f;
  float anisotropy = 1.0f;
  for (int octave = 0; octave < 3; octave++) {
    float phase = 0.7f * sky_phase_hg(cos_t, 0.7f * anisotropy) +
                  0.5f * sky_phase_hg(cos_t, -0.3f * anisotropy);
    if (c.natural) {
      /* Ice crystals scatter to the sides too, far more than the smooth lobes: bright white. */
      phase += 0.05f;
    }
    scatter += weight * phase * exp(-extinction * tau_sun);
    weight = 0.5f * weight * ((octave == 0) ? thick : 1.0f);
    extinction *= 0.3f;
    anisotropy *= 0.5f;
  }
  /* Light from all around: the sky above the clouds, and from below the bright band of air at the
   * horizon and the sunlit ground. */
  float3 ground = 0.2f * (c.sun * (max(sun_dir.z, 0.0f) / M_PI) + ambient_above);
  float3 below = 0.5f * (ambient_below + ground);
  /* The relief shapes the sunlit side strongly; the light from all around reaches the thick cores
   * less. */
  float occlusion = 1.0f - 0.3f * thick;
  float sun_relief = clamp(relief * relief, 0.15f, 2.5f);
  float3 cloud_xyz = c.sun * (scatter * sun_relief) +
                     (ambient_above + below) * (0.5f * occlusion * min(relief, 1.0f));
  float3 cloud_rgb = sky_xyz_to_rgb(cloud_xyz, to_r, to_g, to_b);

  /* Air in front of the cloud dims and reddens it toward the horizon (relative air mass). */
  float elevation_deg = asin(clamp(dir.z, -1.0f, 1.0f)) * (180.0f / M_PI);
  float airmass = 1.0f / (dir.z + 0.15f * pow(elevation_deg + 3.885f, -1.253f));
  float3 t_air = exp(-c.extinction * airmass);

  /* The sky in front of the cloud stays, the sky behind it is dimmed by it. Only part of the air
   * in front glows with the sky's light. */
  float haze = (c.natural ? 0.7f : 0.5f) * c.below;
  /* Behind a dense patch the sun's disc is hidden, not just dimmed. */
  float3 limit = sky_xyz_to_rgb(ambient_above, to_r, to_g, to_b) * 1.5f;
  /* Only a light far brighter than that is the disc: the night sky behind stays (a dark rim
   * at the edges otherwise). */
  float3 no_disc = mix(sky_rgb, min(sky_rgb, limit), sky_disc_gate(sky_rgb, limit));
  float3 behind = mix(sky_rgb, no_disc, sky_smoothstep(0.25f, 0.6f, alpha));
  return behind * (haze + (1.0f - haze) * (1.0f - alpha)) + cloud_rgb * alpha * t_air;
}

/* Distance to the layer: a sphere around the Earth, `altitude` above the eye. */
float sky_cirrus_distance(const SkyCirrus &c, float3 dir)
{
  float b = c.earth * dir.z;
  return -b + sqrt(b * b + 2.0f * c.earth * c.altitude + c.altitude * c.altitude);
}

/* Where `dir` falls in the cloud map: a fisheye image of the sky, the zenith in the middle and the
 * horizon at the edge. Up in the image is +Y (north) and right +X, turned by the wind direction.
 */
float2 sky_cirrus_map_uv(const SkyCirrus &c, float3 view)
{
  float3 dir = view;
  /* Moved by the wind: the point where the ray meets the cloud layer slides along the layer, then
   * is seen from the eye again (the map shows the sky from one spot). */
  if ((c.offset.x != 0.0f || c.offset.y != 0.0f) && c.altitude > 0.0f && dir.z > 0.0f) {
    float3 p = dir * sky_cirrus_distance(c, dir) + float3(c.offset, 0.0f);
    float3 centre = float3(0.0f, 0.0f, -c.earth);
    p = centre + normalize(p - centre) * (c.earth + c.altitude);
    dir = normalize(p);
  }
  float ca = cos(c.direction);
  float sa = sin(c.direction);
  float x = dir.x * ca + dir.y * sa;
  float y = -dir.x * sa + dir.y * ca;
  float rho = sqrt(x * x + y * y);
  float r = acos(clamp(dir.z, -1.0f, 1.0f)) * (2.0f / M_PI);
  float k = (rho > 1e-6f) ? 0.5f * r / rho : 0.0f;
  return float2(0.5f + x * k, 0.5f + y * k);
}

float sky_cirrus_map_opacity(const SkyCirrus &c, float4 m)
{
  return 1.0f - pow(1.0f - saturate(m.x), c.density);
}

/* Noise on the cloud layer, of a size. */
float sky_cirrus_layer_noise(const SkyCirrus &c, float3 dir, float size, float pixel, uint seed)
{
  float t = sky_cirrus_distance(c, dir);
  float cos_incidence = (c.earth * dir.z + t) / (c.earth + c.altitude);
  float footprint = t * pixel / max(cos_incidence, 0.05f);
  float ca = cos(c.direction);
  float sa = sin(c.direction);
  float x = dir.x * t + c.offset.x;
  float y = dir.y * t + c.offset.y;
  return sky_fbm((x * ca + y * sa) / size, (-x * sa + y * ca) / size, 4, seed, footprint / size);
}

/* The density with Sky Loop: cross-faded with the clouds one loop of the wind back, or a sky that
 * repeats along the wind. */
float sky_cirrus_density_loop(const SkyCirrus &c, float px, float py, float footprint)
{
  float w = c.loop_fade;
  float x = px;
  float y = py;
  if (c.loop_repeat) {
    float2 band;
    w = sky_loop_band(float2(x, y) + c.offset, 0.0f, c.loop_shift, band);
    x += band.x;
    y += band.y;
    float d = (w < 0.999f) ? sky_cirrus_style_density(c, x, y, footprint) : 0.0f;
    if (w <= 0.0f) {
      return d;
    }
    return sky_loop_join(
        d, sky_cirrus_style_density(c, x + c.loop_shift.x, y + c.loop_shift.y, footprint), w);
  }
  float d = sky_cirrus_style_density(c, x, y, footprint);
  if (w <= 0.0f) {
    return d;
  }
  return mix(d, sky_cirrus_style_density(c, x + c.loop_shift.x, y + c.loop_shift.y, footprint), w);
}

SkyCirrus sky_cirrus_settings(float4 sun,
                              float4 shape1,
                              float4 shape2,
                              float4 offset,
                              float4 air,
                              float4 map1,
                              float edge_detail,
                              float4 loop,
                              [[resource_table]] KernelGlobals &kg,
                              float seconds)
{
  SkyCirrus c;
  c.sun = sun.xyz;
  c.altitude = sun.w;
  c.earth = shape1.x;
  c.amount = shape1.y;
  c.density = shape1.z;
  c.direction = shape1.w;
  c.scale = shape2.x;
  c.turbulence = shape2.y;
  c.dapple = shape2.z;
  c.comb = shape2.w;
  float4 loop_seconds = float4(loop.x * scene_frame_duration_uniform(kg), loop.yzw);
  sky_loop_wind(offset, loop_seconds, seconds, c.offset, c.loop_shift, c.loop_fade, c.loop_repeat);
  c.natural = loop.z > 0.5f;
  c.extinction = air.xyz;
  c.below = air.w;
  c.seed = uint(int(map1.x));
  c.map_shading = map1.y;
  c.detail = map1.z;
  c.edge_softness = map1.w;
  c.edge_detail = edge_detail;
  return c;
}

[[node]]
void node_tex_sky_cirrus(float3 co,
                         float4 sky_color,
                         float3 light_dir,
                         float4 sun,
                         float4 shape1,
                         float4 shape2,
                         float4 offset,
                         float4 air,
                         float4 map1,
                         float edge_detail,
                         float4 loop, /* length (frames), Repeating Sky, natural style */
                         float3 ambient_above,
                         float3 ambient_below,
                         float3 to_r,
                         float3 to_g,
                         float3 to_b,
                         [[resource_table]] KernelGlobals &kg,
                         float4 &color)
{
  color = sky_color;
  float3 dir = normalize(co);
  float pixel = clamp(sky_pixel_size(dir), 1e-5f, 0.05f);
  if (dir.z <= 1e-4f) {
    return;
  }
  float seconds = 0.0f;
  float frame = 0.0f;
  scene_time_uniforms(kg, seconds, frame);
  SkyCirrus c = sky_cirrus_settings(
      sun, shape1, shape2, offset, air, map1, edge_detail, loop, kg, seconds);

  float t = sky_cirrus_distance(c, dir);
  float cos_incidence = (c.earth * dir.z + t) / (c.earth + c.altitude);
  float footprint = t * pixel / max(cos_incidence, 0.05f);
  float density = sky_cirrus_density_loop(c, dir.x * t, dir.y * t, footprint);
  if (density <= 0.0f) {
    return;
  }

  /* Thin layer: optical depth along the view. */
  float strength = c.density;
  float tau = strength * density / max(cos_incidence, 0.15f);
  float alpha = 1.0f - exp(-tau);

  /* Relief: a second sample a little toward the sun along the layer. Where the cloud thins toward
   * the sun that side is lit, where it thickens, shaded. */
  float relief = 1.0f;
  float sun_len = length(light_dir.xy);
  if (pixel < 0.005f && sun_len > 1e-4f) {
    float2 to_sun = light_dir.xy * ((c.natural ? 0.12f : 0.06f) * c.scale / sun_len);
    float toward_sun = sky_cirrus_density_loop(
        c, dir.x * t + to_sun.x, dir.y * t + to_sun.y, footprint);
    relief = clamp(1.0f + 2.5f * (density - toward_sun), 0.55f, 1.35f);
    if (c.natural) {
      /* Thin edges let the light through: no dark outlines. */
      relief = mix(1.0f, relief, 0.8f * sky_smoothstep(0.05f, 0.6f, density));
    }
  }
  color.rgb = sky_cirrus_light(c,
                               dir,
                               light_dir,
                               sky_color.rgb,
                               ambient_above,
                               ambient_below,
                               to_r,
                               to_g,
                               to_b,
                               alpha,
                               tau,
                               relief);
}

/* Clouds from a cloud map, made from a photo of real clouds: their shapes (with the perspective of
 * the photo), lit by this sky's sun. */
/* The clouds of a cloud map seen in `dir`. */
float3 sky_cirrus_map_shade(const SkyCirrus &c,
                            float3 dir,
                            float pixel,
                            float4 sky_color,
                            float3 light_dir,
                            float3 ambient_above,
                            float3 ambient_below,
                            float3 to_r,
                            float3 to_g,
                            float3 to_b,
                            sampler2D cloud_map)
{
  float4 m = textureLod(cloud_map, sky_cirrus_map_uv(c, dir), 0.0f);
  /* Photos are unreliable right at the horizon (haze, land): fade out there. */
  float horizon = sky_smoothstep(0.0f, 0.04f, dir.z);
  float a = sky_cirrus_map_opacity(c, m) * horizon;

  /* The edges of the clouds: the map around this point (a ring of samples) tells where they are
   * (the opacity changes fast there) and softens them into a gradual falloff. */
  float edge = 0.0f;
  float shade = m.y;
  float2 slope = float2(0.0f);
  float3 tu = float3(0.0f);
  float3 tv = float3(0.0f);
  if (c.edge_softness > 0.0f || c.edge_detail > 0.0f) {
    float3 up = (abs(dir.z) < 0.999f) ? float3(0.0f, 0.0f, 1.0f) : float3(1.0f, 0.0f, 0.0f);
    tu = normalize(cross(dir, up));
    tv = cross(dir, tu);
    float radius = (0.15f + 0.9f * c.edge_softness) * (M_PI / 180.0f);
    /* Two rings (inner one turned), weighted toward the middle: a smooth falloff. */
    float sum = a * 2.0f;
    float sum_shade = m.y * 2.0f;
    float weight = 2.0f;
    float lo = a;
    float hi = a;
    for (int i = 0; i < 12; i++) {
      bool outer = (i < 6);
      float angle = float(i) * (M_PI / 3.0f) + (outer ? 0.0f : M_PI / 6.0f);
      float r = outer ? radius : 0.5f * radius;
      float3 d = normalize(dir + (tu * cos(angle) + tv * sin(angle)) * r);
      float4 ms = textureLod(cloud_map, sky_cirrus_map_uv(c, d), 0.0f);
      float s = sky_cirrus_map_opacity(c, ms) * horizon;
      float w = outer ? 0.6f : 1.0f;
      sum += s * w;
      sum_shade += ms.y * w;
      weight += w;
      if (outer) {
        slope += s * float2(cos(angle), sin(angle));
      }
      lo = min(lo, s);
      hi = max(hi, s);
    }
    edge = sky_smoothstep(0.05f, 0.4f, hi - lo);
    /* Soften only the borders with clear sky: inside the clouds the photo's own detail stays
     * sharp. */
    float border = c.edge_softness * (1.0f - sky_smoothstep(0.03f, 0.3f, lo));
    a += (sum / weight - a) * border;
    shade += (sum_shade / weight - shade) * border;
    /* For a linear ramp the ring gives its slope: sum of s cos = 3 r slope. */
    slope *= 1.0f / (3.0f * radius);
  }
  if (a <= 0.0f && edge <= 0.0f) {
    return sky_color.rgb;
  }

  /* Detail finer than the photo: noise that thins the clouds and varies their thickness, never
   * adds clouds to clear sky. Thin parts vary more than thick ones; toward the horizon the photo
   * has detail enough. */
  if (c.detail > 0.0f && c.altitude > 0.0f) {
    float n = sky_cirrus_layer_noise(c, dir, 0.15f * c.scale, pixel, c.seed + 71u);
    float k = c.detail * (1.5f - a) * sky_smoothstep(0.25f, 0.6f, dir.z);
    a = saturate(a * (1.0f + 1.1f * k * n));
  }
  /* Noise along the edges only: they fray into wisps instead of clean cut-outs. */
  if (c.edge_detail > 0.0f && edge > 0.0f && c.altitude > 0.0f) {
    float n = sky_cirrus_layer_noise(c, dir, 0.3f * c.scale, pixel, c.seed + 91u);
    a = saturate(a * (1.0f + 2.0f * c.edge_detail * edge * min(n, 0.0f)) +
                 0.6f * c.edge_detail * edge * max(n, 0.0f) * (1.0f - a));
  }
  if (a <= 0.0f) {
    return sky_color.rgb;
  }

  float tau = -log(max(1.0f - a, 1e-4f));
  float alpha = 1.0f - exp(-tau);

  /* Relief: the cloud a third of a degree toward the sun. */
  float relief = 1.0f;
  float3 toward = light_dir - dir * dot(dir, light_dir);
  float toward_len = length(toward);
  if (toward_len > 1e-4f) {
    float a_sun;
    if (c.edge_softness > 0.0f) {
      /* From the softened slope, so the relief has no sharp lines either. */
      float3 st = toward / toward_len;
      a_sun = a + 0.006f * (slope.x * dot(st, tu) + slope.y * dot(st, tv));
    }
    else {
      float3 dir_sun = normalize(dir + toward * (0.006f / toward_len));
      a_sun = sky_cirrus_map_opacity(c,
                                     textureLod(cloud_map, sky_cirrus_map_uv(c, dir_sun), 0.0f));
    }
    relief = clamp(1.0f + 2.0f * (a - a_sun), 0.6f, 1.3f);
  }
  /* The light and shade in the photo (green, 0.5 neutral): the inner texture of the cloud. */
  if (c.map_shading > 0.0f) {
    /* Square root: the sunlight takes the relief squared, the photo's shading not. */
    relief *= sqrt(clamp(1.0f + c.map_shading * (2.0f * shade - 1.0f), 0.3f, 2.0f));
  }
  return sky_cirrus_light(c,
                          dir,
                          light_dir,
                          sky_color.rgb,
                          ambient_above,
                          ambient_below,
                          to_r,
                          to_g,
                          to_b,
                          alpha,
                          tau,
                          relief);
}

[[node]]
void node_tex_sky_cirrus_map(float3 co,
                             float4 sky_color,
                             float3 light_dir,
                             float4 sun,
                             float4 shape1,
                             float4 shape2,
                             float4 offset,
                             float4 air,
                             float4 map1,
                             float edge_detail,
                             float4 loop, /* length (frames), Repeating Sky */
                             float3 ambient_above,
                             float3 ambient_below,
                             float3 to_r,
                             float3 to_g,
                             float3 to_b,
                             sampler2D cloud_map,
                             [[resource_table]] KernelGlobals &kg,
                             float4 &color)
{
  color = sky_color;
  float3 dir = normalize(co);
  float pixel = clamp(sky_pixel_size(dir), 1e-5f, 0.05f);
  if (dir.z <= 1e-4f) {
    return;
  }
  float seconds = 0.0f;
  float frame = 0.0f;
  scene_time_uniforms(kg, seconds, frame);
  SkyCirrus c = sky_cirrus_settings(
      sun, shape1, shape2, offset, air, map1, edge_detail, loop, kg, seconds);

  color.rgb = sky_cirrus_map_shade(c,
                                   dir,
                                   pixel,
                                   sky_color,
                                   light_dir,
                                   ambient_above,
                                   ambient_below,
                                   to_r,
                                   to_g,
                                   to_b,
                                   cloud_map);
  if (c.loop_fade > 0.0f) {
    /* Sky Loop: a map does not repeat, its clouds always cross-fade. */
    SkyCirrus back = c;
    back.offset += c.loop_shift;
    color.rgb = mix(color.rgb,
                    sky_cirrus_map_shade(back,
                                         dir,
                                         pixel,
                                         sky_color,
                                         light_dir,
                                         ambient_above,
                                         ambient_below,
                                         to_r,
                                         to_g,
                                         to_b,
                                         cloud_map),
                    c.loop_fade);
  }
}
