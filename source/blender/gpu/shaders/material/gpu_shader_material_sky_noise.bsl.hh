/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * BlenderViz: noise and small helpers of the night sky and the clouds of the Sky Texture. The same
 * as in the Cycles kernel (`kernel/svm/sky_clouds.h`), so both engines draw the same sky.
 */

#pragma once

#include "gpu_shader_common_hash.bsl.hh"
#include "gpu_shader_math_base.bsl.hh"
#include "gpu_shader_math_constants.bsl.hh"

uint sky_hash(float x, float y, uint s)
{
  uint h = (uint(int(x)) * 0x8da6b343u) ^ (uint(int(y)) * 0xd8163841u) ^ (s * 0xcb1ab31fu);
  h ^= h >> 16u;
  h *= 0x7feb352du;
  h ^= h >> 15u;
  h *= 0x846ca68bu;
  h ^= h >> 16u;
  return h;
}

float sky_unit(uint h)
{
  return float(h >> 8u) * (1.0f / 16777216.0f);
}

/* A random number per pixel (and per sample: the view is shifted a little each time). */
float sky_jitter(float3 dir)
{
  return sky_unit(
      hash_uint3(floatBitsToUint(dir.x), floatBitsToUint(dir.y), floatBitsToUint(dir.z)));
}

float sky_fade(float t)
{
  return t * t * t * (t * (t * 6.0f - 15.0f) + 10.0f);
}

float sky_grad(uint hash, float dx, float dy)
{
  /* One of 8 directions. */
  uint h = hash & 7u;
  if (h < 2u) {
    return ((h & 1u) != 0u) ? dx : -dx;
  }
  if (h < 4u) {
    return (h == 2u) ? dy : -dy;
  }
  return 0.70710678f * ((((h & 1u) != 0u) ? dx : -dx) + (((h & 2u) != 0u) ? dy : -dy));
}

/* Gradient noise, about -1..1. */
float sky_noise(float x, float y, uint s)
{
  float ix = floor(x);
  float iy = floor(y);
  float fx = x - ix;
  float fy = y - iy;
  float n00 = sky_grad(sky_hash(ix, iy, s), fx, fy);
  float n10 = sky_grad(sky_hash(ix + 1.0f, iy, s), fx - 1.0f, fy);
  float n01 = sky_grad(sky_hash(ix, iy + 1.0f, s), fx, fy - 1.0f);
  float n11 = sky_grad(sky_hash(ix + 1.0f, iy + 1.0f, s), fx - 1.0f, fy - 1.0f);
  return 1.414f * mix(mix(n00, n10, sky_fade(fx)), mix(n01, n11, sky_fade(fx)), sky_fade(fy));
}

/* Octaves fade out where they are smaller than the footprint of a pixel (in noise units), and are
 * then not evaluated at all. */
float sky_fbm_gain(float x, float y, int octaves, uint s, float footprint, float gain)
{
  float total = 0.0f;
  float amp = 1.0f;
  float norm = 0.0f;
  float freq = 1.0f;
  for (int o = 0; o < octaves; o++) {
    float w = saturate(1.0f / (freq * 2.5f * footprint) - 1.0f);
    if (w > 0.0f) {
      /* Turn each octave's lattice, so stretched noise doesn't line up with it in bands. */
      float ang = 0.6f + 1.7f * float(o);
      float co = cos(ang);
      float so = sin(ang);
      total += amp * w *
               sky_noise((x * co - y * so) * freq + 13.1f * float(o),
                         (x * so + y * co) * freq - 7.7f * float(o),
                         s + uint(o));
    }
    norm += amp;
    amp *= gain;
    freq *= 2.0f;
  }
  return total / norm;
}

float sky_fbm(float x, float y, int octaves, uint s, float footprint)
{
  return sky_fbm_gain(x, y, octaves, s, footprint, 0.5f);
}

float sky_smoothstep(float a, float b, float x)
{
  float t = saturate((x - a) / (b - a));
  return t * t * (3.0f - 2.0f * t);
}

/* How much of the light behind a cloud is the disc of the sun or the moon: only what is far
 * brighter than `limit`, the light the cloud is lit with. */
float sky_disc_gate(float3 sky, float3 limit)
{
  float ratio = max(max(sky.x, sky.y), sky.z) / max(max(max(limit.x, limit.y), limit.z), 1e-12f);
  return sky_smoothstep(20.0f, 200.0f, ratio);
}

float sky_remap(float x, float a, float b)
{
  return (x - a) / (b - a);
}

float sky_phase_hg(float cos_t, float g)
{
  float g2 = g * g;
  float d = 1.0f + g2 - 2.0f * g * cos_t;
  return (1.0f - g2) / (4.0f * M_PI * d * sqrt(d));
}

float3 sky_xyz_to_rgb(float3 xyz, float3 xyz_to_r, float3 xyz_to_g, float3 xyz_to_b)
{
  return max(float3(dot(xyz_to_r, xyz), dot(xyz_to_g, xyz), dot(xyz_to_b, xyz)), float3(0.0f));
}

/* Angle between this pixel's direction and the next one's. */
float sky_pixel_size(float3 dir)
{
#if defined(GPU_FRAGMENT_SHADER) || defined(GLSL_CPP_STUBS)
  return 0.5f * (length(gpu_dfdx(dir)) + length(gpu_dfdy(dir)));
#else
  return 0.01f;
#endif
}

/* BlenderViz: Sky Loop (`period` in seconds, 0: none). Where in the loop `seconds` is (0..1). */
float sky_loop_phase(float seconds, float period)
{
  return (period > 0.0f) ? fract(seconds / period) : 0.0f;
}

/* How far something moving at `rate` per second has gone (x along the way it moves, y across it):
 * along a line, or with a loop round a circle at the same speed, back where it started after each
 * loop. */
float2 sky_loop_motion(float rate, float seconds, float period)
{
  if (period <= 0.0f) {
    return float2(rate * seconds, 0.0f);
  }
  float radius = rate * period / (2.0f * M_PI);
  float angle = 2.0f * M_PI * fract(seconds / period);
  return float2(radius * sin(angle), radius * (1.0f - cos(angle)));
}

/* A motion (#sky_loop_motion) in a direction `v`. */
float2 sky_loop_move(float2 m, float2 v)
{
  return v * m.x + float2(-v.y, v.x) * m.y;
}

/* With a Repeating Sky: along the wind it repeats every loop of it (`shift` is one loop of the
 * wind backward), each repeat turning into the next over its last 40%, along a wavy line. The
 * shift of `q` onto the first repeat, and how far into the joint it is (0..1). */
float sky_loop_band(float2 q, float height, float2 shift, float2 &r_shift)
{
  float length2 = dot(shift, shift);
  float across = (q.x * shift.y - q.y * shift.x) / length2;
  float along = -dot(q, shift) / length2 +
                0.2f * sky_noise(across * 2.0f, 0.5f + height * 0.8f, 977u);
  float i = floor(along);
  r_shift = shift * i;
  return sky_smoothstep(0.6f, 1.0f, along - i);
}

/* Two clouds joined: `a` dissolves (from its edges, as clouds do) while `b` forms. */
float sky_loop_join(float a, float b, float s)
{
  /* Each thins (its edges go first) and fades. */
  return max(max(a - 0.3f * s, 0.0f) * (1.0f - s), max(b - 0.3f * (1.0f - s), 0.0f) * s);
}

/* The wind through a loop. `wind` is how it moves per second, `loop` the period and (y) 1 for a
 * Repeating Sky. Where the layer is, one loop of the wind backward, the cross-fade. */
void sky_loop_wind(float4 offset,
                   float4 loop,
                   float seconds,
                   float2 &r_offset,
                   float2 &r_shift,
                   float &r_fade,
                   bool &r_repeat)
{
  float period = loop.x;
  bool moving = period > 0.0f && dot(offset.zw, offset.zw) > 0.0f;
  float u = sky_loop_phase(seconds, period);
  r_offset = offset.xy + offset.zw * ((period > 0.0f) ? u * period : seconds);
  r_shift = -offset.zw * period;
  r_repeat = moving && loop.y > 0.5f;
  r_fade = (moving && !r_repeat) ? u * u * (3.0f - 2.0f * u) : 0.0f;
}
