/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: Apache-2.0 */

/* BlenderViz: cirrus clouds of the Sky Texture (Single and Multiple Scattering).
 *
 * Cirrus is a thin sheet of ice cloud 6 to 12 km up, so it is drawn as a layer on a sphere around
 * the Earth rather than as a volume: noise-free, fast, and with the right perspective (the clouds
 * crowd together toward the horizon). Its shapes are made for cirrus: long torn bands along the
 * wind with fibres combed through them, or cloudlets in rows (cirrocumulus, "mackerel sky").
 * Detail smaller than a pixel is left out (and averaged), so the horizon doesn't shimmer.
 *
 * It is lit by the sky's own sun as seen from the cloud height (golden at sunset, still lit when
 * the sun has set below), with the strong forward scattering of ice crystals (bright toward the
 * sun), the sky above, and the air in front of it (fading into the haze toward the horizon).
 * All lengths in km. */

#pragma once

#include "kernel/globals.h"
#include "kernel/image.h"
#include "kernel/types.h"

#include "kernel/svm/node_types.h"

#include "kernel/util/colorspace.h"

#include "util/hash.h"
#include "util/math.h"

CCL_NAMESPACE_BEGIN

ccl_device_inline uint cirrus_hash(const float x, const float y, const uint s)
{
  uint h = (uint(int(x)) * 0x8da6b343u) ^ (uint(int(y)) * 0xd8163841u) ^ (s * 0xcb1ab31fu);
  h ^= h >> 16;
  h *= 0x7feb352du;
  h ^= h >> 15;
  h *= 0x846ca68bu;
  h ^= h >> 16;
  return h;
}

ccl_device_inline float cirrus_unit(const uint h)
{
  return float(h >> 8) * (1.0f / float(1 << 24));
}

ccl_device_inline float cirrus_fade(const float t)
{
  return t * t * t * (t * (t * 6.0f - 15.0f) + 10.0f);
}

ccl_device_inline float cirrus_grad(const uint hash, const float dx, const float dy)
{
  /* One of 8 directions. */
  const uint h = hash & 7u;
  if (h < 2u) {
    return (h & 1u) ? dx : -dx;
  }
  if (h < 4u) {
    return (h == 2u) ? dy : -dy;
  }
  return 0.70710678f * (((h & 1u) ? dx : -dx) + ((h & 2u) ? dy : -dy));
}

/* Gradient noise, about -1..1. */
ccl_device float cirrus_noise(const float x, const float y, const uint s)
{
  const float ix = floorf(x);
  const float iy = floorf(y);
  const float fx = x - ix;
  const float fy = y - iy;
  const float n00 = cirrus_grad(cirrus_hash(ix, iy, s), fx, fy);
  const float n10 = cirrus_grad(cirrus_hash(ix + 1.0f, iy, s), fx - 1.0f, fy);
  const float n01 = cirrus_grad(cirrus_hash(ix, iy + 1.0f, s), fx, fy - 1.0f);
  const float n11 = cirrus_grad(cirrus_hash(ix + 1.0f, iy + 1.0f, s), fx - 1.0f, fy - 1.0f);
  const float u = cirrus_fade(fx);
  const float v = cirrus_fade(fy);
  return 1.414f * ((n00 * (1.0f - u) + n10 * u) * (1.0f - v) + (n01 * (1.0f - u) + n11 * u) * v);
}

/* Octaves fade out where they are smaller than the footprint of a pixel (in noise units), and are
 * then not evaluated at all. */
ccl_device float cirrus_fbm(const float x,
                            const float y,
                            const int octaves,
                            const uint s,
                            const float footprint,
                            const float gain = 0.5f)
{
  float total = 0.0f;
  float amp = 1.0f;
  float norm = 0.0f;
  float freq = 1.0f;
  for (int o = 0; o < octaves; o++) {
    const float w = saturatef(1.0f / (freq * 2.5f * footprint) - 1.0f);
    if (w > 0.0f) {
      /* Turn each octave's lattice, so stretched noise doesn't line up with it in bands. */
      const float ang = 0.6f + 1.7f * float(o);
      const float co = cosf(ang), so = sinf(ang);
      total += amp * w *
               cirrus_noise((x * co - y * so) * freq + 13.1f * float(o),
                            (x * so + y * co) * freq - 7.7f * float(o),
                            s + uint(o));
    }
    norm += amp;
    amp *= gain;
    freq *= 2.0f;
  }
  return total / norm;
}

ccl_device_inline float cirrus_smoothstep(const float a, const float b, const float x)
{
  const float t = saturatef((x - a) / (b - a));
  return t * t * (3.0f - 2.0f * t);
}

/* How much of the light behind a cloud is the disc of the sun or the moon: only what is far
 * brighter than `limit`, the light the cloud is lit with. */
ccl_device_inline float sky_disc_gate(const float3 sky, const float3 limit)
{
  const float ratio = reduce_max(sky) / fmaxf(reduce_max(limit), 1e-12f);
  return cirrus_smoothstep(20.0f, 200.0f, ratio);
}

/* BlenderViz: Sky Loop. A motion `m` (x along the way it moves, y across it: with a loop it goes
 * round a circle, back where it started after each loop) in a direction `v`. */
ccl_device_inline float2 sky_loop_move(const float2 m, const float2 v)
{
  return v * m.x + make_float2(-v.y, v.x) * m.y;
}

/* With a Repeating Sky: along the wind it repeats every loop of it (`shift` is one loop of the
 * wind backward), each repeat turning into the next over its last 40%, along a wavy line. The
 * shift of `q` onto the first repeat, and how far into the joint it is (0..1). */
ccl_device float sky_loop_band(const float2 q,
                               const float height,
                               const float2 shift,
                               ccl_private float2 *r_shift)
{
  const float length2 = dot(shift, shift);
  const float across = (q.x * shift.y - q.y * shift.x) / length2;
  const float along = -dot(q, shift) / length2 +
                      0.2f * cirrus_noise(across * 2.0f, 0.5f + height * 0.8f, 977u);
  const float i = floorf(along);
  *r_shift = shift * i;
  return cirrus_smoothstep(0.6f, 1.0f, along - i);
}

/* Two clouds joined: `a` dissolves (from its edges, as clouds do) while `b` forms. */
ccl_device_inline float sky_loop_join(const float a, const float b, const float s)
{
  /* Each thins (its edges go first) and fades. */
  return fmaxf(fmaxf(a - 0.3f * s, 0.0f) * (1.0f - s), fmaxf(b - 0.3f * (1.0f - s), 0.0f) * s);
}

/* Density (0..1) of the cirrus layer at layer position x, y (km); `footprint` is the size of a
 * pixel there (km). */
ccl_device float cirrus_density(const ccl_global SVMNodeTexSkyCloudsData &c,
                                float x,
                                float y,
                                const float footprint)
{
  const uint s = c.seed;
  x += c.offset_x;
  y += c.offset_y;
  const float ca = cosf(c.direction);
  const float sa = sinf(c.direction);
  const float scale = c.scale;
  const float u = (x * ca + y * sa) / scale;
  const float v = (-x * sa + y * ca) / scale;
  const float fp = footprint / scale;

  /* Where the bands themselves are too small to see (toward the horizon): their average, the
   * whitish haze of distant cirrus. */
  const float resolved = saturatef((log2f(5.0f / (3.0f * fp)) + 2.0f) / 3.0f);
  const float average = 0.18f * cirrus_smoothstep(0.0f, 0.8f, c.amount);
  if (resolved <= 0.0f) {
    return average;
  }

  /* Gentle large bends (turbulence), and smaller curls for hooks. */
  const float turb = c.turbulence;
  float uw = u, vw = v;
  if (turb > 0.0f) {
    uw += cirrus_fbm(u / 40.0f, v / 40.0f, 3, s + 3, fp / 40.0f) * 10.0f * turb +
          cirrus_fbm(u / 4.0f, v / 4.0f, 2, s + 7, fp / 4.0f) * 1.2f * turb;
    vw += cirrus_fbm(u / 40.0f + 5.2f, v / 40.0f - 1.3f, 3, s + 5, fp / 40.0f) * 10.0f * turb +
          cirrus_fbm(u / 4.0f - 2.1f, v / 4.0f + 4.4f, 2, s + 9, fp / 4.0f) * 1.2f * turb;
  }

  /* Cirrus forms long torn bands along the wind; cloudlet fields (dapple) broader patches. */
  const float dp = c.dapple;
  const float cover = cirrus_fbm(
      uw / (30.0f - 8.0f * dp), vw / (5.0f + 13.0f * dp), 4, s + 11, fp / 5.0f);
  const float threshold = 0.25f - 0.8f * c.amount;

  /* Fibres combed through the band at an angle to it: streaks of random width. */
  const float cg = cosf(c.comb);
  const float sg = sinf(c.comb);
  const float uf = uw * cg + vw * sg;
  const float vf = -uw * sg + vw * cg;
  const float fib = cirrus_fbm(uf / 9.0f, vf / 0.25f, 4, s + 21, fp / 0.25f);
  const float fib2 = cirrus_fbm(uw / 10.0f, vw / 0.35f, 3, s + 23, fp / 0.35f);
  const float fibres = powf(saturatef(0.5f + 1.3f * (0.8f * fib + 0.2f * fib2)), 1.5f);
  /* The edges of the band fray along the fibres. */
  const float mask = cirrus_smoothstep(
      threshold, threshold + 0.5f, cover + 0.3f * (fibres - 0.45f));
  if (mask <= 0.0f) {
    return average * (1.0f - resolved);
  }

  /* A soft veil, thickest in the middle of a band. */
  const float veil = mask *
                     (0.55f + 0.45f * cirrus_fbm(uw / 6.0f, vw / 1.5f, 3, s + 13, fp / 1.5f));

  float shape = 0.0f;
  if (dp < 1.0f) {
    const float fibrous = veil * (0.2f + 1.5f * powf(fibres, 1.6f));
    shape += fibrous * (1.0f - dp);
  }
  if (dp > 0.0f) {
    /* Mackerel sky: wavy rows across the wind, each broken at random into puffy cloudlets. */
    const float period = 1.5f;
    const float phase = uw / period +
                        0.9f * cirrus_fbm(uw / 7.0f, vw / 7.0f, 2, s + 51, fp / 7.0f) +
                        0.12f * cirrus_fbm(uw / 0.4f, vw / 0.4f, 2, s + 53, fp / 0.4f);
    const float row = floorf(phase);
    const float across = phase - row - 0.5f;
    const float erosion = 0.22f * cirrus_fbm(uw / 0.15f, vw / 0.15f, 3, s + 49, fp / 0.15f);
    /* Along each row, cloudlets of random length with gaps: soft ellipses. */
    const float along = vw / 1.1f + row * 0.37f;
    const float k0 = floorf(along);
    float lets = 0.0f;
    for (int dk = -1; dk <= 1; dk++) {
      const float k = k0 + float(dk);
      const float h = cirrus_unit(cirrus_hash(row, k, s + 61));
      const float h2 = cirrus_unit(cirrus_hash(row, k, s + 63));
      const float present = cirrus_smoothstep(-0.05f, 0.15f, h - (0.1f - 0.6f * (mask - 0.5f)));
      if (present <= 0.0f) {
        continue;
      }
      const float center = k + 0.5f + (h2 - 0.5f) * 0.4f;
      const float length = 0.45f + 0.35f * h;
      const float width = 0.3f + 0.12f * h2;
      const float dist = sqrtf(sqr(across / width) + sqr((along - center) / length));
      lets = fmaxf(lets,
                   cirrus_smoothstep(1.05f, 0.2f, dist + erosion) * present * (0.6f + 0.4f * h2));
    }
    /* Rows smaller than a few pixels blur into their average. */
    const float rows_seen = saturatef(period / (3.0f * fp) - 1.0f);
    lets = lets * rows_seen + 0.25f * (1.0f - rows_seen);
    float dapple = cirrus_smoothstep(0.0f, 0.5f, mask) * lets * 1.6f;
    const float distant = saturatef((fp - 0.1f) / 0.3f);
    dapple = dapple * (1.0f - distant) + veil * 0.6f * distant;
    shape += dapple * dp;
  }

  return saturatef(shape * resolved + average * (1.0f - resolved));
}

/* Natural cirrus: ice falls from small cells and the wind, changing with height, draws it out into
 * long curved trails, thick at the cell and fading along the way. So the cells (noise of width
 * `width`, `stretch` times as long) are smeared along such a trail: from `angle`, turning by
 * `bend` over its `reach`. Several sizes of cells give the bands, the strands in them and the
 * fibres. */
ccl_device float cirrus_trails(float u,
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
    float x = u - reach * h * cosf(a);
    float y = v - reach * h * sinf(a);
    float weight = expf(-fade * h) * fminf(1.0f, 5.0f * h);
    float freq = 1.0f;
    float freq_along = 1.0f;
    float amp = 1.0f;
    for (int o = 0; o < octaves; o++) {
      float w = saturatef(width / (freq * 2.5f * footprint) - 1.0f);
      if (w > 0.0f) {
        total += weight * amp * w *
                 cirrus_noise(x * freq_along / (width * stretch) + 31.0f * float(o),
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
ccl_device float cirrus_streaks(float2 p,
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
  float ca = cosf(axis);
  float sa = sinf(axis);
  for (int k = 0; k < steps; k++) {
    float h = (float(k) + 0.5f) / float(steps);
    float a = bend * h;
    /* How far a step goes across the heads: finer ones would show once per step, as ripples. */
    float across = reach / float(steps) * fabsf(sinf(angle + a * (1.0f + h) - axis));
    float x = p.x - reach * h * cosf(angle + a);
    float y = p.y - reach * h * sinf(angle + a);
    /* Along and across the trail. */
    float u = (x * ca + y * sa) / stretch;
    float v = -x * sa + y * ca;
    float n = 0.0f;
    float amp = 1.0f;
    float freq = 1.0f;
    float freq_along = 1.0f;
    for (int o = 0; o < 4; o++) {
      float w = saturatef(width / (freq * 2.5f * fmaxf(footprint, 1.2f * across)) - 1.0f);
      if (w > 0.0f) {
        n += amp * w *
             cirrus_noise(u * freq_along / width + 31.0f * float(o),
                          v * freq / width - 17.0f * float(o),
                          s + uint(o));
      }
      amp *= 0.66f;
      freq *= 2.2f;
      freq_along *= 1.7f;
    }
    float weight = expf(-fade * h);
    total += weight * expf(contrast * n - 0.05f * contrast * contrast);
    weight_sum += weight;
  }
  return total / weight_sum;
}

/* Round puffs, one per cell, each of its own size and place: how thick they are at `p` (0..1).
 * `size` is their radius in cells. Where they touch, creases stay between them. */
ccl_device float cirrus_puffs(float2 p, float size, uint s)
{
  float2 cell = make_float2(floorf(p.x), floorf(p.y));
  float thick = 0.0f;
  for (int j = -1; j <= 1; j++) {
    for (int i = -1; i <= 1; i++) {
      float cx = cell.x + float(i);
      float cy = cell.y + float(j);
      uint h = cirrus_hash(cx, cy, s);
      float dx = cx + 0.5f + 0.5f * (cirrus_unit(h) - 0.5f) - p.x;
      float dy = cy + 0.5f + 0.7f * (cirrus_unit(hash_uint2(h, 1u)) - 0.5f) - p.y;
      float grown = cirrus_unit(hash_uint2(h, 2u));
      float radius = size * (0.55f + 0.6f * grown);
      float t = fmaxf(1.0f - (dx * dx + dy * dy) / fmaxf(radius * radius, 1e-4f), 0.0f);
      thick = fmaxf(thick, t * (0.55f + 0.45f * grown));
    }
  }
  return thick;
}

/* Density (0..1) of natural cirrus: silky sheets and bands of trails (see above), or with dapple a
 * rippled sheet broken into cloudlets (cirrocumulus, "mackerel sky"). The thickness follows the
 * exponential of the noise, as in nature: a wide range from faint veils to bright cores. */
ccl_device float cirrus_natural_density(const ccl_global SVMNodeTexSkyCloudsData &c,
                                        float px,
                                        float py,
                                        float footprint)
{
  uint s = c.seed * 131u + 1009u;
  float x = px + c.offset_x;
  float y = py + c.offset_y;
  float ca = cosf(c.direction);
  float sa = sinf(c.direction);
  float u = (x * ca + y * sa) / c.scale;
  float v = (-x * sa + y * ca) / c.scale;
  float fp = footprint / c.scale;
  float turb = c.turbulence / 0.6f;
  float dp = c.dapple;

  /* The bands bend gently, and the wind that draws the trails turns from place to place. */
  float uw = u + 7.0f * cirrus_fbm(u / 34.0f, v / 34.0f, 2, s + 1u, fp / 34.0f);
  float vw = v + 9.0f * cirrus_fbm(u / 34.0f + 5.0f, v / 34.0f - 3.0f, 2, s + 5u, fp / 34.0f);
  /* Rougher or smoother parts of the sky. */
  float rough = cirrus_smoothstep(
      -0.25f, 0.4f, cirrus_fbm(uw / 13.0f, vw / 9.0f, 2, s + 61u, fp / 9.0f));

  float density = 0.0f;
  if (dp < 1.0f) {
    /* Eddies, large ones first: each carries the smaller ones along, so the fibres curl, gather
     * and spread instead of running side by side. */
    float2 e = make_float2(uw, vw);
    float size = 12.0f;
    float push = 3.2f * turb;
    for (int k = 0; k < 3; k++) {
      uint se = s + 101u + uint(k) * 4u;
      e += push *
           make_float2(cirrus_noise(e.x / size + 3.7f, e.y / size, se) * 1.5f,
                       cirrus_noise(e.x / size, e.y / size - 5.1f, se + 1u)) *
           saturatef(size / (2.5f * fp) - 1.0f);
      size *= 0.4f;
      push *= 0.2f + 0.12f * rough;
    }
    float angle = 0.9f * cirrus_fbm(u / 26.0f, v / 20.0f, 2, s + 11u, fp / 20.0f);
    float bend = c.comb * (1.0f + 0.8f * cirrus_noise(u / 17.0f, v / 12.0f, s + 15u));
    float bands = cirrus_trails(
        uw, vw, 16.0f, 3.2f, 2.2f, 8, angle, bend, 2, 0.5f, 2.0f, s + 21u, fp);
    float cover = 1.5f * cirrus_fbm(uw / 36.0f, vw / 16.0f, 3, s + 51u, fp / 16.0f) +
                  1.9f * bands - (0.85f - 1.15f * c.amount);
    /* The streaks cross the band they fall from at an angle: long ones, and shorter ones that
     * start at another angle. */
    float cross_angle = angle + 0.4f + 0.6f * cirrus_noise(u / 21.0f, v / 15.0f, s + 17u);
    float set1 = cirrus_streaks(
        e, 7.0f, 1.3f, 2.6f, 18, 0.4f + 0.5f * c.comb, cross_angle, bend, 2.6f, 2.6f, s + 31u, fp);
    float set2 = cirrus_streaks(e,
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
    float turns = cirrus_smoothstep(
        -0.25f, 0.25f, cirrus_fbm(e.x / 5.0f, e.y / 3.0f, 2, s + 45u, fp / 3.0f));
    float streaks = mix(set1, set2, 0.1f + 0.7f * turns);
    /* Everything is a little fuzzy, and the heads are turbulent tufts. */
    /* Only partly carried by the eddies: they would press it into stripes. */
    float2 f = make_float2(uw, vw) * 0.7f + e * 0.3f;
    float fuzz = cirrus_fbm(f.x / 0.9f, f.y / 0.6f, 5, s + 71u, fp / 0.6f, 0.68f);
    float heads = cirrus_smoothstep(0.1f, 0.9f, cover) * rough;
    float veil = 0.2f * expf(fminf(2.8f * cover, 2.0f));
    float d = veil * (0.25f + 0.75f * streaks) * expf((0.7f + 2.2f * heads) * fuzz);
    density += (1.0f - dp) * fmaxf(d / (1.0f + 0.7f * d) - 0.012f, 0.0f);
  }
  if (dp > 0.0f) {
    density = fminf(density, 1.0f - dp);
    /* The footprint is that along the view: across it the cloudlets are seen much further away. */
    fp *= 0.45f;
    float period = 0.6f;
    /* Bands across the wind that curve; the puffs themselves are not stretched. */
    float2 r = make_float2(u, v) +
               3.4f * make_float2(cirrus_fbm(u / 21.0f, v / 21.0f, 1, s + 81u, fp / 21.0f),
                                  cirrus_fbm(u / 21.0f + 7.0f, v / 21.0f, 1, s + 83u, fp / 21.0f));
    /* Turbulence shifts the puffs out of line. */
    float2 q = r / period;
    q += 0.5f * make_float2(cirrus_fbm(q.x / 1.9f, q.y / 1.9f, 2, s + 85u, fp / period),
                            cirrus_fbm(q.x / 1.9f + 9.0f, q.y / 1.9f, 2, s + 86u, fp / period));
    float2 curl = make_float2(
        cirrus_fbm(q.x * 2.1f, q.y * 2.1f, 3, s + 91u, 2.1f * fp / period),
        cirrus_fbm(q.x * 2.1f + 5.0f, q.y * 2.1f, 3, s + 92u, 2.1f * fp / period));
    /* How filled in the field is: from faint small cloudlets at its edges to rows that touch. */
    float fill = 1.8f * cirrus_fbm(uw / 24.0f, vw / 17.0f, 3, s + 89u, fp / 17.0f) +
                 1.2f * (c.amount - 0.5f);
    float full = cirrus_smoothstep(-0.45f, 0.5f, fill);
    /* The bands: long rows where the sheet is thick. Between them it goes on, as smaller and
     * thinner puffs and haze: empty gaps look cut out. */
    float rows = saturatef(1.0f + 1.4f * cirrus_fbm(u / 11.0f, v / 11.0f, 2, s + 87u, fp / 11.0f));
    /* Neither evenly spaced nor equally wide. */
    float bow = 1.4f * cirrus_fbm(r.x / 2.2f, r.y / 2.6f, 2, s + 93u, fp / 2.2f) +
                4.5f * cirrus_fbm(r.x / 6.0f, r.y / 9.0f, 1, s + 96u, fp / 6.0f) + 0.8f * curl.x;
    float wave = 0.5f + 0.5f * sinf(r.x * (2.0f * M_PI_F / 1.7f) + bow);
    float gaps = cirrus_fbm(r.x / 2.6f, r.y / 1.7f, 2, s + 94u, fp / 1.7f);
    float wide = 0.35f * cirrus_fbm(r.x / 3.1f, r.y / 5.0f, 2, s + 98u, fp / 3.1f);
    float band = cirrus_smoothstep(-wide, 0.95f - wide, wave) * saturatef(0.85f + 1.3f * gaps);
    band = mix(0.75f, band, rows);
    float thin = saturatef(
        0.6f + 1.5f * cirrus_fbm(r.x / 3.3f + 3.0f, r.y / 2.4f, 3, s + 101u, fp / 2.4f));
    float size = 0.86f * (0.65f + 0.35f * full) * mix(0.6f, 1.15f, band);
    float2 bent = q + 0.16f * curl;
    float large = cirrus_puffs(bent, size, s + 95u);
    float small = cirrus_puffs(bent * 2.1f + 0.37f, 0.9f * size, s + 97u);
    /* Fraying eats into the thin edges, not into the round tops. */
    float fray = cirrus_fbm(q.x * 3.1f, q.y * 3.1f, 4, s + 99u, 3.1f * fp / period, 0.62f);
    /* Along a band the puffs run into each other. */
    float core = 0.24f * band * (0.75f + 0.6f * curl.y);
    float thick = fmaxf(fmaxf(large, 0.45f * small), core);
    thick = saturatef(thick + 0.55f * fray * saturatef(5.0f * thick) * (1.0f - 0.6f * thick) -
                      0.04f);
    float seen = saturatef(period / (2.5f * fp) - 1.0f);
    thick = mix(0.36f * full, thick, seen);
    float puffs = 0.8f * thick * (0.3f + 0.9f * thick) * mix(0.4f * thin, 1.0f, band);
    float haze = 0.06f * full * (thin + 0.5f * band) *
                 saturatef(1.0f + 1.1f * fray + 1.2f * curl.y);
    /* Toward the edges of the field all of it fades out. */
    density += dp * cirrus_smoothstep(0.0f, 0.55f, full) * (puffs + haze);
  }
  return saturatef(density);
}

/* The cirrus density in the chosen style. */
ccl_device_inline float cirrus_style_density(const ccl_global SVMNodeTexSkyCloudsData &c,
                                             const float x,
                                             const float y,
                                             const float footprint)
{
  return (c.style == 1) ? cirrus_natural_density(c, x, y, footprint) :
                          cirrus_density(c, x, y, footprint);
}

/* The cirrus density with Sky Loop: cross-faded with the clouds one loop of the wind back, or a
 * sky that repeats along the wind. */
ccl_device float cirrus_density_loop(const ccl_global SVMNodeTexSkyCloudsData &c,
                                     float x,
                                     float y,
                                     const float footprint)
{
  const float2 shift = make_float2(c.loop_shift_x, c.loop_shift_y);
  float w = c.loop_w;
  if (c.loop_repeat) {
    float2 band;
    w = sky_loop_band(make_float2(x + c.offset_x, y + c.offset_y), 0.0f, shift, &band);
    x += band.x;
    y += band.y;
    const float d = (w < 0.999f) ? cirrus_style_density(c, x, y, footprint) : 0.0f;
    if (w <= 0.0f) {
      return d;
    }
    return sky_loop_join(d, cirrus_style_density(c, x + shift.x, y + shift.y, footprint), w);
  }
  const float d = cirrus_style_density(c, x, y, footprint);
  if (w <= 0.0f) {
    return d;
  }
  return mix(d, cirrus_style_density(c, x + shift.x, y + shift.y, footprint), w);
}

/* Light around the clouds (XYZ radiance): the sky above them, and below them the air near the
 * horizon and the sunlit ground. */
struct CirrusAmbient {
  float3 above;
  float3 below;
};

ccl_device_inline float cirrus_phase_hg(const float cos_t, const float g)
{
  const float g2 = g * g;
  const float d = 1.0f + g2 - 2.0f * g * cos_t;
  return (1.0f - g2) / (4.0f * M_PI_F * d * sqrtf(d));
}

/* Light the cloud of opacity `alpha` (optical depth `tau`) seen in `dir`, and put it in front of
 * the sky. `relief` brightens the sides facing the sun and shades the others. */
ccl_device float3 cirrus_light(KernelGlobals kg,
                               const ccl_global SVMNodeTexSkyCloudsData &c,
                               const float3 dir,
                               const float3 sun_dir,
                               const float3 sky_rgb,
                               const CirrusAmbient &ambient,
                               const float alpha,
                               const float tau,
                               const float relief)
{
  /* Sunlight. Ice crystals scatter strongly forward (bright toward the sun) and some backward.
   * Light scattered many times inside the cloud is approximated by octaves (Wrenninge, Hillaire):
   * each one weaker, less forward and less dimmed by the way to the sun, so thick clouds stay
   * luminous instead of turning grey. The way to the sun inside the cloud dims each octave: at
   * sunset the light comes in low through the layer, the thin edges glow and thick cores darken a
   * little, as in photos. */
  const float cos_t = dot(dir, sun_dir);
  const float3 sun_xyz = make_float3(c.sun_x, c.sun_y, c.sun_z);
  const float tau_vertical = tau * fmaxf(dir.z, 0.15f);
  /* A cirrus sheet is thin: even with the sun low, the light reaching a point has crossed only a
   * little of it (it comes in through the top and is scattered on), so the way to the sun is at
   * most a little more than the way up through the sheet. */
  const float tau_sun = fminf(0.5f * tau_vertical / fmaxf(sun_dir.z + 0.05f, 0.15f),
                              1.2f * tau_vertical);
  const float thick = 1.0f - expf(-2.0f * tau);
  float scatter = 0.0f;
  float weight = 1.0f, extinction = 1.0f, anisotropy = 1.0f;
  for (int octave = 0; octave < 3; octave++) {
    float phase = 0.7f * cirrus_phase_hg(cos_t, 0.7f * anisotropy) +
                  0.5f * cirrus_phase_hg(cos_t, -0.3f * anisotropy);
    if (c.style == 1) {
      /* Ice crystals scatter to the sides too, far more than the smooth lobes: bright white. */
      phase += 0.05f;
    }
    scatter += weight * phase * expf(-extinction * tau_sun);
    weight = 0.5f * weight * (octave == 0 ? thick : 1.0f);
    extinction *= 0.3f;
    anisotropy *= 0.5f;
  }
  /* Light from all around: the sky above the clouds, and from below the bright band of air at the
   * horizon and the sunlit ground. Scattered evenly, it is their average. */
  const float3 ground = 0.2f * (sun_xyz * (fmaxf(sun_dir.z, 0.0f) * M_1_PI_F) + ambient.above);
  const float3 below = 0.5f * (ambient.below + ground);
  /* The relief shapes the sunlit side strongly; the light from all around reaches the thick cores
   * less. Sunlit and shaded parts then differ in colour as well (warm against cool), instead of
   * the whole cloud being one mixed beige. */
  const float occlusion = 1.0f - 0.3f * thick;
  const float sun_relief = clamp(relief * relief, 0.15f, 2.5f);
  float3 cloud_xyz = sun_xyz * (scatter * sun_relief) +
                     (ambient.above + below) * (0.5f * occlusion * fminf(relief, 1.0f));
  const float3 cloud_rgb = xyz_to_rgb_clamped(kg, cloud_xyz);

  /* Air in front of the cloud dims and reddens it toward the horizon (relative air mass). */
  const float elevation_deg = asinf(dir.z) * (180.0f / M_PI_F);
  const float airmass = 1.0f / (dir.z + 0.15f * powf(elevation_deg + 3.885f, -1.253f));
  const float3 t_air = make_float3(expf(-c.extinction_r * airmass),
                                   expf(-c.extinction_g * airmass),
                                   expf(-c.extinction_b * airmass));

  /* The sky in front of the cloud stays, the sky behind it is dimmed by it. */
  /* Only part of the air in front glows with the sky's light (the rest of the sky's light comes
   * from beyond the clouds), so the haze in front is less than the share of air below them. */
  const float haze = ((c.style == 1) ? 0.7f : 0.5f) * c.below;
  /* Behind a dense patch the sun's disc is hidden, not just dimmed. */
  const float3 limit = xyz_to_rgb_clamped(kg, ambient.above) * 1.5f;
  /* Only a light far brighter than that is the disc: the night sky behind stays (a dark rim
   * at the edges otherwise). */
  const float3 no_disc = mix(sky_rgb, min(sky_rgb, limit), sky_disc_gate(sky_rgb, limit));
  const float3 behind = mix(sky_rgb, no_disc, cirrus_smoothstep(0.25f, 0.6f, alpha));
  return behind * (haze + (1.0f - haze) * (1.0f - alpha)) + cloud_rgb * alpha * t_air;
}

/* Where `dir` falls in the cloud map: a fisheye image of the sky, the zenith in the middle and the
 * horizon at the edge, angle from the zenith proportional to the distance from the middle. Up in
 * the image is +Y (north) and right +X, turned by the wind direction. */
ccl_device_inline float2 cirrus_map_uv(const ccl_global SVMNodeTexSkyCloudsData &c,
                                       float3 dir,
                                       const float2 shift)
{
  /* Moved by the wind: the point where the ray meets the cloud layer slides along the layer,
   * then is seen from the eye again (the map shows the sky from one spot). */
  if ((c.offset_x + shift.x != 0.0f || c.offset_y + shift.y != 0.0f) && c.altitude > 0.0f &&
      dir.z > 0.0f)
  {
    const float earth = c.earth_radius;
    const float h = c.altitude;
    const float b = earth * dir.z;
    const float t = -b + sqrtf(b * b + 2.0f * earth * h + h * h);
    float3 p = dir * t + make_float3(c.offset_x + shift.x, c.offset_y + shift.y, 0.0f);
    /* Back onto the layer (a sphere around the Earth's centre). */
    const float3 centre = make_float3(0.0f, 0.0f, -earth);
    p = centre + normalize(p - centre) * (earth + h);
    dir = normalize(p);
  }
  const float ca = cosf(c.direction);
  const float sa = sinf(c.direction);
  const float x = dir.x * ca + dir.y * sa;
  const float y = -dir.x * sa + dir.y * ca;
  const float rho = sqrtf(x * x + y * y);
  const float r = acosf(clamp(dir.z, -1.0f, 1.0f)) * (2.0f / M_PI_F);
  const float k = (rho > 1e-6f) ? 0.5f * r / rho : 0.0f;
  return make_float2(0.5f + x * k, 0.5f + y * k);
}

/* Opacity of the cloud map's two layers together (red and blue), each with its own thickness:
 * transmittances multiply. */
ccl_device_inline float cirrus_map_opacity(const ccl_global SVMNodeTexSkyCloudsData &c,
                                           const float4 m)
{
  const float t1 = (c.layer1 > 0.0f) ? powf(1.0f - saturatef(m.x), c.layer1) : 1.0f;
  /* With procedural cirrocumulus (cell_size > 0) blue is where they are, not their shapes: they
   * are added by sky_cirrocumulus(). */
  const float t2 = (c.layer2 > 0.0f && c.cell_size <= 0.0f) ?
                       powf(1.0f - saturatef(m.z), c.layer2) :
                       1.0f;
  return 1.0f - t1 * t2;
}

/* Cirrocumulus cells: soft round cloudlets of random size and thickness on a jittered lattice,
 * summed (so neighbours merge smoothly, no seams). Returns their thickness (about 0..1.5) and the
 * thickness-weighted offset from their middles, in units of their radius (for the light on their
 * sun side). */
ccl_device float cirrus_cells(const float u,
                              const float v,
                              const uint s,
                              ccl_private float2 *offset)
{
  const float iu = floorf(u);
  const float iv = floorf(v);
  float total = 0.0f;
  float gx = 0.0f;
  float gy = 0.0f;
  for (int j = -1; j <= 1; j++) {
    for (int i = -1; i <= 1; i++) {
      const float cu = iu + float(i);
      const float cv = iv + float(j);
      const uint h = cirrus_hash(cu, cv, s);
      const float pu = cu + 0.1f + 0.8f * cirrus_unit(h);
      const float pv = cv + 0.1f + 0.8f * cirrus_unit(h * 0x2c1b3c6du + 0x297a2d39u);
      const float r = 0.32f + 0.22f * cirrus_unit(h * 0x9e3779b9u + 0x85ebca6bu);
      const float amp = 0.55f + 0.45f * cirrus_unit(h * 0x165667b1u + 0xc2b2ae3du);
      const float du = (u - pu) / r;
      const float dv = (v - pv) / r;
      const float e = amp * expf(-1.6f * (du * du + dv * dv));
      total += e;
      gx += e * du;
      gy += e * dv;
    }
  }
  const float inv = 1.0f / fmaxf(total, 1e-4f);
  *offset = make_float2(gx * inv, gy * inv);
  return total;
}

/* Procedural cirrocumulus: small rounded cloudlets (a "mackerel sky") on the cloud layer, where
 * the cloud map's blue says there are some (and how filled in). Sharp at any zoom; where a cell
 * would be smaller than a pixel (toward the horizon, blurry bounces) an even veil instead.
 * Returns the opacity, and the light on the cells' sun side in `relief`. */
ccl_device float sky_cirrocumulus(const ccl_global SVMNodeTexSkyCloudsData &c,
                                  const float coverage,
                                  const float3 dir,
                                  const float3 sun_dir,
                                  const float pixel_angle,
                                  ccl_private float *relief)
{
  *relief = 1.0f;
  const float earth = c.earth_radius;
  const float h = c.altitude;
  const float b = earth * dir.z;
  const float t = -b + sqrtf(b * b + 2.0f * earth * h + h * h);
  const float cos_incidence = (earth * dir.z + t) / (earth + h);
  const float footprint = t * pixel_angle / fmaxf(cos_incidence, 0.05f);
  const float ca = cosf(c.direction);
  const float sa = sinf(c.direction);
  const float size = c.cell_size;
  /* Layer position in cells, along and across the wind; the cells a little longer across it
   * (rows, as cirrocumulus have). */
  const float x = dir.x * t + c.offset_x;
  const float y = dir.y * t + c.offset_y;
  float u = (x * ca + y * sa) / (size * 1.25f);
  float v = (-x * sa + y * ca) / size;
  const float fp = footprint / size;

  /* How filled in: from the map, varied over a few km (denser and sparser parts of a field). */
  const float big = 0.7f * cirrus_noise(x * 0.25f, y * 0.25f, c.seed + 301u) +
                    0.3f * cirrus_noise(x * 0.625f, y * 0.625f, c.seed + 302u);
  /* `amount` (Cell Coverage): how filled in the fields are, from sparse cells to a sheet. */
  const float fill = saturatef(coverage * (0.3f + 2.4f * c.amount)) *
                     saturatef(0.75f + 0.6f * big);
  /* Uneven rows, cells of varied size: warp the lattice. */
  u += 0.6f * cirrus_noise(u * 0.23f, v * 0.23f, c.seed + 211u);
  v += 0.6f * cirrus_noise(u * 0.23f + 5.2f, v * 0.23f, c.seed + 223u);
  float2 off;
  const float n = cirrus_fbm(u * 2.5f, v * 2.5f, 3, c.seed + 227u, fp * 2.5f);
  /* Thicker and thinner cells, ragged rims (finer noise, faded where smaller than a pixel), in
   * gentle wavy rows across the wind. */
  const float wave = 0.5f + 0.5f * sinf(v * (2.0f * M_PI_F / 2.6f) +
                                        2.0f * cirrus_noise(u * 0.15f, v * 0.15f, c.seed + 231u));
  const float cell = cirrus_cells(u, v, c.seed + 199u, &off) * (1.0f + 0.45f * n) *
                     (0.7f + 0.45f * wave);
  /* The more filled in the field, the more of each cell shows (and they merge into rows and a
   * sheet with gaps); softer rims the smaller the cells are on screen. Thin and see-through:
   * low contrast against the sky. */
  /* `dapple` (Cell Opacity): how thick the cells are. */
  /* Above half Cell Coverage the cells also grow into each other: rows, then a sheet with gaps. */
  const float threshold = 0.6f - (0.6f + 0.8f * fmaxf(c.amount - 0.5f, 0.0f)) * fill;
  const float soft = 0.6f + 0.8f * fminf(fp, 0.5f);
  const float thickness = 0.05f + 0.75f * c.dapple;
  const float sheet = cirrus_smoothstep(threshold, threshold + soft, cell) * thickness *
                      (0.4f + 0.6f * fill) * (0.6f + 0.8f * saturatef(0.5f + n));
  const float veil = 0.5f * thickness * fill * fill;
  const float distant = cirrus_smoothstep(0.25f, 0.8f, fp);
  const float op = sheet + (veil - sheet) * distant;

  /* Light: each cloudlet is a little dome, brighter on its sun side. */
  const float2 sun_h = make_float2(sun_dir.x * ca + sun_dir.y * sa,
                                   -sun_dir.x * sa + sun_dir.y * ca);
  const float sun_len = len(sun_h);
  if (sun_len > 1e-4f) {
    const float lit = -(off.x * sun_h.x + off.y * sun_h.y) / sun_len;
    /* Only on the cells themselves, not on their faint rims (a wrinkled look otherwise). */
    *relief = 1.0f + 0.25f * (1.0f - distant) * cirrus_smoothstep(0.08f, 0.25f, sheet) *
                         clamp(lit, -1.0f, 1.0f);
  }
  return 1.0f - powf(1.0f - saturatef(op * 0.95f), c.layer2);
}

/* Clouds from a cloud map, made from a photo of real clouds: their shapes (with the perspective of
 * the photo), lit by this sky's sun. */
ccl_device float3 sky_cirrus_map(KernelGlobals kg,
                                 ccl_private ShaderData *sd,
                                 const uint32_t path_flag,
                                 const ccl_global SVMNodeTexSkyCloudsData &c,
                                 const float3 dir,
                                 const float3 sun_dir,
                                 const float3 sky_rgb,
                                 const CirrusAmbient &ambient,
                                 const float2 shift)
{
  const float4 m = kernel_image_interp(
      kg, sd, c.map_id, dual2(cirrus_map_uv(c, dir, shift)), IMAGE_MISSING_RGBA);
  /* Photos are unreliable right at the horizon (haze, land): fade out there. */
  const float horizon = cirrus_smoothstep(0.0f, 0.04f, dir.z);
  float a = cirrus_map_opacity(c, m) * horizon;

  /* The edges of the clouds: the map around this point (a ring of samples) tells where they are
   * (the opacity changes fast there) and softens them into a gradual falloff. */
  float edge = 0.0f;
  /* The photo's light and shade, and the slope of the opacity (for the relief), softened as
   * the opacity is. */
  float shade = m.y;
  bool have_slope = false;
  float2 slope = zero_float2();
  float3 tu = zero_float3(), tv = zero_float3();
  if (c.edge_softness > 0.0f || c.edge_detail > 0.0f) {
    const float3 up = (fabsf(dir.z) < 0.999f) ? make_float3(0.0f, 0.0f, 1.0f) :
                                                make_float3(1.0f, 0.0f, 0.0f);
    tu = normalize(cross(dir, up));
    tv = cross(dir, tu);
    const float radius = (0.15f + 0.9f * c.edge_softness) * (M_PI_F / 180.0f);
    /* Two rings (inner one turned), weighted toward the middle: a smooth falloff. */
    float sum = a * 2.0f, sum_shade = m.y * 2.0f, weight = 2.0f, lo = a, hi = a;
    float gx = 0.0f, gy = 0.0f;
    for (int i = 0; i < 12; i++) {
      const bool outer = (i < 6);
      const float angle = float(i) * (M_PI_F / 3.0f) + (outer ? 0.0f : M_PI_F / 6.0f);
      const float r = outer ? radius : 0.5f * radius;
      const float3 d = normalize(dir + (tu * cosf(angle) + tv * sinf(angle)) * r);
      const float4 ms = kernel_image_interp(
          kg, sd, c.map_id, dual2(cirrus_map_uv(c, d, shift)), IMAGE_MISSING_RGBA);
      const float s = cirrus_map_opacity(c, ms) * horizon;
      const float w = outer ? 0.6f : 1.0f;
      sum += s * w;
      sum_shade += ms.y * w;
      weight += w;
      if (outer) {
        gx += s * cosf(angle);
        gy += s * sinf(angle);
      }
      lo = fminf(lo, s);
      hi = fmaxf(hi, s);
    }
    edge = cirrus_smoothstep(0.05f, 0.4f, hi - lo);
    /* Soften only the borders with clear sky (some of the ring sees almost none of the cloud):
     * inside the clouds the photo's own detail stays sharp. */
    const float border = c.edge_softness * (1.0f - cirrus_smoothstep(0.03f, 0.3f, lo));
    a += (sum / weight - a) * border;
    shade += (sum_shade / weight - shade) * border;
    /* For a linear ramp the ring gives its slope: sum of s cos = 3 r slope. */
    slope = make_float2(gx, gy) * (1.0f / (3.0f * radius));
    have_slope = c.edge_softness > 0.0f;
  }
  const bool cells = c.cell_size > 0.0f && c.layer2 > 0.0f && m.z > 0.001f;
  if (a <= 0.0f && edge <= 0.0f && !cells) {
    return sky_rgb;
  }

  /* Detail finer than the photo: noise on the cloud layer (so in its perspective, turning with
   * the clouds) that thins the clouds and varies their thickness, never adds clouds to clear sky.
   * It fades out where it would be smaller than a pixel. */
  if (c.detail > 0.0f && c.altitude > 0.0f) {
    const float earth = c.earth_radius;
    const float h = c.altitude;
    const float b = earth * dir.z;
    const float t = -b + sqrtf(b * b + 2.0f * earth * h + h * h);
    const float cos_incidence = (earth * dir.z + t) / (earth + h);
    const bool unknown = (path_flag & PATH_RAY_IMPORTANCE_BAKE) || !(sd->dI > 0.0f);
    const float pixel_angle = unknown ? 0.02f : clamp(sd->dI, 1e-5f, 0.05f);
    const float footprint = t * pixel_angle / fmaxf(cos_incidence, 0.05f);
    const float ca = cosf(c.direction);
    const float sa = sinf(c.direction);
    const float x = dir.x * t + c.offset_x + shift.x;
    const float y = dir.y * t + c.offset_y + shift.y;
    const float size = 0.15f * c.scale;
    const float u = (x * ca + y * sa) / size;
    const float v = (-x * sa + y * ca) / size;
    const float n = cirrus_fbm(u, v, 4, c.seed + 71u, footprint / size);
    /* Thin parts vary more than thick ones. Toward the horizon perspective would squash the
     * noise into stripes, and the photo has detail enough there: fade it out. */
    const float k = c.detail * (1.5f - a) * cirrus_smoothstep(0.25f, 0.6f, dir.z);
    a = saturatef(a * (1.0f + 1.1f * k * n));
  }
  /* Noise along the edges only: they fray into wisps instead of clean cut-outs. */
  if (c.edge_detail > 0.0f && edge > 0.0f && c.altitude > 0.0f) {
    const float earth = c.earth_radius;
    const float h = c.altitude;
    const float b = earth * dir.z;
    const float t = -b + sqrtf(b * b + 2.0f * earth * h + h * h);
    const float cos_incidence = (earth * dir.z + t) / (earth + h);
    const bool unknown = (path_flag & PATH_RAY_IMPORTANCE_BAKE) || !(sd->dI > 0.0f);
    const float pixel_angle = unknown ? 0.02f : clamp(sd->dI, 1e-5f, 0.05f);
    const float footprint = t * pixel_angle / fmaxf(cos_incidence, 0.05f);
    const float ca = cosf(c.direction);
    const float sa = sinf(c.direction);
    const float size = 0.3f * c.scale;
    const float x = dir.x * t + c.offset_x + shift.x;
    const float y = dir.y * t + c.offset_y + shift.y;
    const float n = cirrus_fbm(
        (x * ca + y * sa) / size, (-x * sa + y * ca) / size, 4, c.seed + 91u, footprint / size);
    /* Fray: thin the edge where the noise is low, a little wisp outward where it is high. */
    a = saturatef(a * (1.0f + 2.0f * c.edge_detail * edge * fminf(n, 0.0f)) +
                  0.6f * c.edge_detail * edge * fmaxf(n, 0.0f) * (1.0f - a));
  }
  /* Procedural cirrocumulus, mixed in by their transmittance. */
  float cells_relief = 1.0f;
  float a_cells = 0.0f;
  if (cells) {
    const bool unknown = (path_flag & PATH_RAY_IMPORTANCE_BAKE) || !(sd->dI > 0.0f);
    const float pixel_angle = unknown ? 0.02f : clamp(sd->dI, 1e-5f, 0.05f);
    a_cells = sky_cirrocumulus(c, saturatef(m.z), dir, sun_dir, pixel_angle, &cells_relief) *
              horizon;
    a = 1.0f - (1.0f - a) * (1.0f - a_cells);
  }
  if (a <= 0.0f) {
    return sky_rgb;
  }

  /* Density scales the optical depth: thinner or thicker clouds of the same shapes. */
  const float tau = -logf(fmaxf(1.0f - a, 1e-4f)) * c.density;
  const float alpha = 1.0f - expf(-tau);

  /* Relief: the cloud a third of a degree toward the sun. */
  float relief = 1.0f;
  const float3 toward = sun_dir - dir * dot(dir, sun_dir);
  const float toward_len = len(toward);
  if (toward_len > 1e-4f) {
    float a_sun;
    if (have_slope) {
      /* From the softened slope, so the relief has no sharp lines either. */
      const float3 st = toward / toward_len;
      a_sun = a + 0.006f * (slope.x * dot(st, tu) + slope.y * dot(st, tv));
    }
    else {
      const float3 dir_sun = normalize(dir + toward * (0.006f / toward_len));
      a_sun = cirrus_map_opacity(
          c,
          kernel_image_interp(
              kg, sd, c.map_id, dual2(cirrus_map_uv(c, dir_sun, shift)), IMAGE_MISSING_RGBA));
    }
    relief = clamp(1.0f + 2.0f * (a - a_sun), 0.6f, 1.3f);
  }
  /* The light and shade in the photo (green, 0.5 neutral): the inner texture of the cloud. */
  if (c.map_shading > 0.0f) {
    /* Square root: the sunlight takes the relief squared, the photo's shading not. */
    relief *= sqrtf(clamp(1.0f + c.map_shading * (2.0f * shade - 1.0f), 0.3f, 2.0f));
  }
  if (a_cells > 0.0f) {
    /* The cells' own light, as much as they are of the cloud here. */
    relief *= 1.0f + (cells_relief - 1.0f) * (a_cells / a);
  }
  return cirrus_light(kg, c, dir, sun_dir, sky_rgb, ambient, alpha, tau, relief);
}

/* Add the cirrus layer to the sky. `sky_rgb` is the sky (and sun) seen in `dir`; `ambient`
 * the light around the clouds (in XYZ, as the sun). */
ccl_device float3 sky_cirrus(KernelGlobals kg,
                             ccl_private ShaderData *sd,
                             const uint32_t path_flag,
                             const ccl_global SVMNodeTexSkyCloudsData &c,
                             const float3 dir,
                             const float3 sun_dir,
                             const float3 sky_rgb,
                             const CirrusAmbient &ambient)
{
  if (dir.z <= 1e-4f || c.density <= 0.0f || c.altitude <= 0.0f) {
    return sky_rgb;
  }

  if (c.map_id >= 0) {
    const float3 map = sky_cirrus_map(
        kg, sd, path_flag, c, dir, sun_dir, sky_rgb, ambient, zero_float2());
    if (c.loop_w <= 0.0f) {
      return map;
    }
    /* Sky Loop: a map does not repeat, its clouds always cross-fade. */
    return mix(map,
               sky_cirrus_map(kg,
                              sd,
                              path_flag,
                              c,
                              dir,
                              sun_dir,
                              sky_rgb,
                              ambient,
                              make_float2(c.loop_shift_x, c.loop_shift_y)),
               c.loop_w);
  }

  /* Where the view ray meets the layer: a sphere around the Earth, `altitude` above the eye. */
  const float earth = c.earth_radius;
  const float h = c.altitude;
  const float b = earth * dir.z;
  const float t = -b + sqrtf(b * b + 2.0f * earth * h + h * h);
  const float cos_incidence = (earth * dir.z + t) / (earth + h);
  const float lx = dir.x * t;
  const float ly = dir.y * t;

  /* Size of a pixel on the layer, from the spread of the ray: sharp for camera rays and mirror
   * reflections (glass), blurred after rough bounces. Unknown (baking the background light):
   * only the large shapes. */
  const bool unknown = (path_flag & PATH_RAY_IMPORTANCE_BAKE) || !(sd->dI > 0.0f);
  const float pixel_angle = unknown ? 0.02f : clamp(sd->dI, 1e-5f, 0.05f);
  const bool camera = pixel_angle < 0.005f;
  const float footprint = t * pixel_angle / fmaxf(cos_incidence, 0.05f);

  const float density = cirrus_density_loop(c, lx, ly, footprint);
  if (density <= 0.0f) {
    return sky_rgb;
  }

  /* Thin layer: optical depth along the view. */
  const float strength = c.density;
  const float tau = strength * density / fmaxf(cos_incidence, 0.15f);
  const float alpha = 1.0f - expf(-tau);

  /* Relief: a second sample a little toward the sun along the layer. Where the cloud thins
   * toward the sun that side is lit, where it thickens, shaded. */
  float relief = 1.0f;
  if (camera) {
    const float2 sun_h = make_float2(sun_dir.x, sun_dir.y);
    const float sun_h_len = len(sun_h);
    if (sun_h_len > 1e-4f) {
      const float step = ((c.style == 1) ? 0.12f : 0.06f) * c.scale;
      const float toward_sun = cirrus_density_loop(
          c, lx + sun_h.x / sun_h_len * step, ly + sun_h.y / sun_h_len * step, footprint);
      relief = clamp(1.0f + 2.5f * (density - toward_sun), 0.55f, 1.35f);
      if (c.style == 1) {
        /* Thin edges let the light through: no dark outlines. */
        relief = mix(1.0f, relief, 0.8f * cirrus_smoothstep(0.05f, 0.6f, density));
      }
    }
  }

  return cirrus_light(kg, c, dir, sun_dir, sky_rgb, ambient, alpha, tau, relief);
}

CCL_NAMESPACE_END
