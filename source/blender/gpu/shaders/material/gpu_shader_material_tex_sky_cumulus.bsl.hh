/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * BlenderViz: the cumulus clouds of the Sky Texture: a layer of cloud volume, ray-marched. The
 * same as in Cycles (`kernel/svm/sky_cumulus.h`). Lengths in km.
 */

#pragma once

#include "gpu_shader_material_interface.bsl.hh"
#include "gpu_shader_material_sky_noise.bsl.hh"

struct SkyCumulus {
  /* Sun irradiance at the base and the top of the layer (XYZ). */
  float3 sun;
  float3 sun_top;
  float earth;
  float coverage;
  /* Base of the clouds above the eye, and the most they grow above it. */
  float base;
  float thickness;
  /* Extinction per km of the densest cloud. */
  float sigma;
  /* Size of a tile of the simulated field. */
  float tile;
  float2 offset;
  /* Extinction of the air at the eye per km. */
  float3 rayleigh;
  float mie;
  uint seed;
  float clusters;
  /* Shape change with the scene time, and (1) clouds that form and dissolve. */
  float evolve;
  float life;
  /* Sky Loop: the shape change across `evolve` (round a circle), the lifetimes (`life_n` of them
   * in a loop, 0: no loop, -1: a short loop, round a circle), the wind. */
  float evolve_s;
  float life_t;
  float life_n;
  float2 loop_shift;
  float loop_fade;
  bool loop_repeat;
};

/* What the slow noises say about a place, the same at every height. */
struct SkyCumulusPlace {
  float2 warp;
  float base;
  /* Groups of clouds, how cloudy it is, and toward an overcast deck. */
  float groups;
  float clusters;
  float coverage;
  float closed;
};

/* A noise that changes over time (`t` in lifetimes of a cloud) without moving: two noises
 * cross-faded, a new one each lifetime, kept at the same contrast. */
float sky_cumulus_life(float x, float y, float t, uint seed, float n)
{
  float i = floor(t);
  float f = t - i;
  float w = f * f * (3.0f - 2.0f * f);
  uint k = uint(int(i));
  uint k1 = k + 1u;
  if (n > 0.0f) {
    /* Sky Loop: `n` lifetimes, then the first again. */
    k = uint(int(i - n * floor(i / n)));
    k1 = (k + 1u) % uint(n);
  }
  /* The noise a lifetime fades into is the one the next starts with. */
  float n0 = sky_fbm(x, y, 2, seed + k * 131u, 1e-6f);
  float n1 = sky_fbm(x, y, 2, seed + k1 * 131u, 1e-6f);
  return mix(n0, n1, w) / sqrt(square(1.0f - w) + w * w);
}

/* How the height of the clouds grows with their size: as the width up to size 2, then slower. */
float sky_cumulus_height_scale(float k)
{
  return (k <= 2.0f) ? k : 2.0f + (k - 2.0f) * 0.4f;
}

SkyCumulusPlace sky_cumulus_place(const SkyCumulus &c, float2 p)
{
  float tile = c.tile;
  float k = tile / 6.4f; /* the cloud size */
  SkyCumulusPlace place;
  /* The bases wander a little from cloud to cloud, so far rows do not line up in stripes. */
  float bw = sky_fbm(p.x / (2.6f * k), p.y / (2.6f * k), 1, c.seed + 530u, 1e-6f);
  place.base = c.base + 0.2f * sky_cumulus_height_scale(k) * saturate(0.5f + bw);
  /* A slow noise that never repeats shifts the map a little from place to place (so the tiles do
   * not line up into rows). */
  float2 slow = p / (3.1f * tile);
  place.warp = float2(sky_fbm(slow.x, slow.y, 2, c.seed + 500u, 1e-6f),
                      sky_fbm(slow.x, slow.y, 2, c.seed + 510u, 1e-6f)) *
               (0.45f * tile);
  /* Clusters: a slow mask gathers the clouds into groups with open sky between them. */
  float gs = 8.3f * sqrt(k);
  float2 evolve = float2(c.evolve, c.evolve_s);
  float2 groups_move = sky_loop_move(evolve, float2(-0.4f, 0.3f));
  place.groups = saturate(
      0.5f +
      0.6f * sky_fbm(p.x / gs + groups_move.x, p.y / gs + groups_move.y, 2, c.seed + 540u, 1e-6f));
  /* Toward Coverage 1 the groups and clear patches close up into an overcast deck. */
  place.closed = sky_smoothstep(0.85f, 1.0f, c.coverage);
  place.clusters = c.clusters * (1.0f - place.closed);
  float cov = c.coverage + place.clusters * (place.groups - 0.5f) * 1.3f;
  if (c.clusters < 1.0f) {
    /* A little more or less cloudy from region to region. */
    float2 wc_move = sky_loop_move(evolve, float2(0.3f, -0.2f));
    float wc = sky_fbm(
        p.x / (4.3f * tile) + wc_move.x, p.y / (4.3f * tile) + wc_move.y, 2, c.seed + 520u, 1e-6f);
    cov += 0.3f * wc * (1.0f - c.clusters) * (1.0f - place.closed);
  }
  cov = saturate(cov);
  /* With Evolution each cloud lives about 15 minutes: a mask carried with the wind, a few clouds
   * across, grows clouds in one place and dissolves them in another. */
  if (c.life > 0.0f) {
    float lx = p.x / (0.35f * tile);
    float ly = p.y / (0.35f * tile);
    /* A short Sky Loop (under one and a half lifetimes) goes round a circle instead. */
    float lv = (c.life_n >= 0.0f) ?
                   sky_cumulus_life(lx, ly, c.life_t, c.seed + 560u, c.life_n) :
                   sky_fbm(
                       lx + 1.33f * c.evolve, ly + 1.33f * c.evolve_s, 2, c.seed + 560u, 1e-6f);
    cov = saturate(cov + 0.55f * lv * (1.0f - place.closed));
  }
  place.coverage = cov;
  return place;
}

/* Density (0..1) at `p`. The simulation as a weather map, the clouds built from noise: where the
 * simulated cumulus stand and how tall they grow come from `field`; within that, Perlin-Worley
 * shapes and billows make the cauliflower heaps. */
float sky_cumulus_density(const SkyCumulus &c,
                          const SkyCumulusPlace &place,
                          sampler3D shapes,
                          sampler2D field,
                          float3 p,
                          bool detail,
                          float blur)
{
  float above = p.z - place.base;
  if (above <= 0.0f) {
    return 0.0f;
  }
  float tile = c.tile;
  float k = tile / 6.4f;
  /* Big clouds spread wider faster than they grow taller, and their puffs stay puffs. */
  float kv = sky_cumulus_height_scale(k);
  float kd = (k <= 1.5f) ? k : 1.5f + (k - 1.5f) * 0.35f;
  float2 moved = p.xy + place.warp + float2(above * 0.25f, 0.0f);
  /* Lumps push the outline of the simulated clouds in and out (its cells are far coarser): else
   * near clouds have smooth walls and shelves. */
  float4 lumps = textureLod(shapes, float3(moved, p.z) / (1.7f * kd) + 0.29f, 0.0f);
  float2 outline = moved + (lumps.yz - 0.5f) * (0.55f * kd);
  above = max(above + (lumps.z - 0.5f) * 0.16f * kd * saturate(above / (0.12f * kd)), 1e-4f);
  /* The undersides are ragged: shallow hollows and hanging shreds, not a flat shelf. */
  float low = saturate(1.0f - above / (0.6f * kd));
  if (low > 0.0f) {
    float4 rag = textureLod(shapes, float3(moved, p.z * 1.5f) / (0.95f * kd) + 0.61f, 0.0f);
    float ragged = 0.3f * (1.0f - rag.y) + 0.14f * (1.0f - rag.w);
    if (detail) {
      float4 fine = textureLod(shapes, float3(p.y, -p.x, p.z) / (0.31f * kd) + 0.17f, 0.0f);
      ragged += 0.1f * (1.0f - fine.y) + 0.05f * (1.0f - fine.w) - 0.05f;
    }
    above -= low * kd * ragged;
    if (above <= 0.0f) {
      return 0.0f;
    }
  }
  /* The footprint and the tops, at two moments of the simulation. */
  float4 f = textureLod(field, outline / tile, 0.0f);
  float cov = place.coverage;
  /* Scattered cumulus from the moment at 46% cover (thinned or swollen), toward a closed deck the
   * one at 96%. Stored as square roots. */
  float a = sky_smoothstep(0.35f, 0.85f, cov);
  float fp = mix(square(f.x), square(f.y), a);
  float top = mix(square(f.z), square(f.w), a) * (72.0f * 0.025f * kv); /* km above the base */
  float th = clamp(0.32f - cov * 0.5f, 0.0f, 0.3f);
  fp = saturate((fp - th - 0.05f) * 2.9f + (cov - 0.45f) * 0.5f);
  fp *= mix(1.0f, sky_smoothstep(0.2f, 0.55f, place.groups), place.clusters);
  fp = mix(fp, 1.0f, place.closed);
  top = max(top, place.closed * 0.35f * kv);
  if (fp <= 1e-3f || top <= 0.02f) {
    return 0.0f;
  }
  /* Cumulus profile: a flat base, full in the middle, rounding off toward the simulated tops. */
  top = min(max(top * 1.6f, 0.4f * kv) * 1.15f, 2.2f * kv);
  float h = above / top;
  if (h >= 1.0f) {
    return 0.0f;
  }
  float grad = sky_smoothstep(0.0f, 0.07f, h) * (1.0f - sky_smoothstep(0.55f, 1.0f, h));
  /* Perlin-Worley heaps, a few hundred metres to a kilometre across. The shapes change with the
   * scene time (`evolve`): the noise slides through them upward. */
  float size = 1.6f * kv;
  float3 q = float3(moved + float2(c.evolve_s * size, 0.0f), p.z - c.evolve * size) / size;
  float4 s = textureLod(shapes, q, 0.0f);
  float base = saturate(sky_remap(s.x - 0.3f * (1.0f - s.y), 0.15f, 0.65f));
  /* A closed deck has no gaps between the heaps: they sit on a continuous layer. */
  base = max(base, place.closed * 0.85f * (1.0f - h));
  base *= grad;
  /* The footprint cuts the heaps; narrower toward the top (domes). */
  float cv = fp * (1.0f - 0.45f * h * h);
  float d = saturate(sky_remap(base, 1.0f - cv, 1.0f)) * cv;
  if (d <= 0.0f) {
    return 0.0f;
  }
  float erode = 0.7f * saturate(1.0f - 2.5f * blur);
  if (erode > 0.0f) {
    /* Billows: inverted Worley (round puffs) eat into the surface; wispy right at the base. */
    float3 qd = q * (4.0f * kv / kd) + float3(0.37f, 0.11f, 0.73f);
    float hf = textureLod(shapes, qd, 0.0f).w;
    if (detail) {
      float3 turned = float3(
          0.4226f * qd.x - 0.9063f * qd.y, 0.9063f * qd.x + 0.4226f * qd.y, qd.z);
      float3 qd2 = turned * 2.9f + float3(0.71f, 0.53f, 0.29f);
      hf = 0.65f * hf + 0.35f * textureLod(shapes, qd2, 0.0f).w;
      if (blur < 0.03f) {
        /* Up close the small puffs on the puffs. */
        float3 qd3 = float3(qd2.y, -qd2.x, qd2.z) * 2.7f + float3(0.19f, 0.83f, 0.41f);
        hf = 0.8f * hf + 0.2f * textureLod(shapes, qd3, 0.0f).w;
      }
    }
    float hf_mod = mix(hf, 1.0f - hf, saturate(h * 8.0f));
    d = saturate(sky_remap(d, hf_mod * erode, 1.0f));
  }
  /* The base is misty: it is where the droplets begin. */
  return saturate(d / (0.13f + 0.5f * low * low + blur * 1.6f));
}

/* Distance along a ray (sine of its elevation `dz`) to a height above the curved ground. */
float sky_cumulus_distance_to(float dz, float height, float earth)
{
  float a = (1.0f - dz * dz) / (2.0f * earth);
  if (a < 1e-9f) {
    return height / max(dz, 1e-6f);
  }
  return (-dz + sqrt(dz * dz + 4.0f * a * height)) / (2.0f * a);
}

/* The density with Sky Loop: cross-faded with the clouds one loop of the wind back, or a sky that
 * repeats along the wind. */
float sky_cumulus_density_loop(const SkyCumulus &c,
                               const SkyCumulusPlace &place,
                               sampler3D shapes,
                               sampler2D field,
                               float3 p,
                               bool detail,
                               float blur)
{
  if (c.loop_repeat) {
    float2 band;
    float s = sky_loop_band(p.xy, p.z, c.loop_shift, band);
    float3 p0 = p + float3(band, 0.0f);
    SkyCumulusPlace place0 = (band.x == 0.0f && band.y == 0.0f) ? place :
                                                                  sky_cumulus_place(c, p0.xy);
    float d = sky_cumulus_density(c, place0, shapes, field, p0, detail, blur);
    if (s > 0.0f) {
      float3 p1 = p0 + float3(c.loop_shift, 0.0f);
      SkyCumulusPlace place1 = sky_cumulus_place(c, p1.xy);
      d = sky_loop_join(d, sky_cumulus_density(c, place1, shapes, field, p1, detail, blur), s);
    }
    return d;
  }
  float d = sky_cumulus_density(c, place, shapes, field, p, detail, blur);
  if (c.loop_fade <= 0.0f) {
    return d;
  }
  float3 p1 = p + float3(c.loop_shift, 0.0f);
  SkyCumulusPlace place1 = sky_cumulus_place(c, p1.xy);
  return mix(d, sky_cumulus_density(c, place1, shapes, field, p1, detail, blur), c.loop_fade);
}

[[node]]
void node_tex_sky_cumulus(float3 co,
                          float4 sky_color,
                          float3 clear_sky,
                          float3 light_dir,
                          float4 sun,     /* At the base, and the Earth radius. */
                          float4 sun_top, /* At the top, and the coverage. */
                          float4 shape1,  /* Base, thickness, extinction, tile. */
                          float4 offset,  /* And how it moves per second. */
                          float4 air,
                          float4 shape2, /* Seed, clusters, evolution per second, life. */
                          float4 loop,   /* Length (frames), Repeating Sky. */
                          float3 ambient_above,
                          float3 ambient_below,
                          float3 to_r,
                          float3 to_g,
                          float3 to_b,
                          sampler3D shapes,
                          sampler2D field,
                          [[resource_table]] KernelGlobals &kg,
                          const ShadingData &sd,
                          float4 &color)
{
  color = sky_color;
  float3 dir = normalize(co);
  if (dir.z <= 0.0f) {
    return;
  }
  float seconds = 0.0f;
  float frame = 0.0f;
  scene_time_uniforms(kg, seconds, frame);
  SkyCumulus c;
  c.sun = sun.xyz;
  c.earth = sun.w;
  c.sun_top = sun_top.xyz;
  c.coverage = sun_top.w;
  c.base = shape1.x;
  c.thickness = shape1.y;
  c.sigma = shape1.z;
  c.tile = shape1.w;
  float period = loop.x * scene_frame_duration_uniform(kg);
  sky_loop_wind(offset,
                float4(period, loop.yzw),
                seconds,
                c.offset,
                c.loop_shift,
                c.loop_fade,
                c.loop_repeat);
  c.rayleigh = air.xyz;
  c.mie = air.w;
  c.seed = uint(int(shape2.x));
  c.clusters = shape2.y;
  float2 evolve = sky_loop_motion(shape2.z, seconds, period);
  c.evolve = evolve.x;
  c.evolve_s = evolve.y;
  c.life = shape2.w;
  c.life_t = 1.33f * c.evolve;
  c.life_n = 0.0f;
  if (period > 0.0f) {
    /* Whole lifetimes in a loop, or for a short loop round a circle. */
    float lives = 1.33f * shape2.z * period;
    c.life_n = (lives >= 1.5f) ? round(lives) : -1.0f;
    c.life_t = (lives >= 1.5f) ? sky_loop_phase(seconds, period) * c.life_n : 0.0f;
  }

  float t0 = sky_cumulus_distance_to(dir.z, c.base, c.earth);
  /* Far away the layer is a thin line in the haze. */
  if (t0 > 400.0f) {
    return;
  }
  /* The clouds keep their own height: their tops are not cut by the thickness. */
  float kv = sky_cumulus_height_scale(c.tile / 6.4f);
  float top = max(c.thickness, 2.2f * kv);
  float t1 = min(sky_cumulus_distance_to(dir.z, c.base + top, c.earth),
                 t0 + 22.0f * max(1.0f, kv * 0.5f));

  /* Full detail for the camera; the light the sky casts needs far less. */
  bool camera = sd.ray_type == RAY_TYPE_CAMERA;
  int steps = camera ? 176 : 32;
  int light_steps = camera ? 6 : 3;
  float dt = (t1 - t0) / float(steps);
  float jitter = sky_jitter(dir);

  float cos_t = dot(dir, light_dir);
  float phase[4];
  float g = 1.0f;
  for (int k = 0; k < 4; k++) {
    phase[k] = 0.8f * sky_phase_hg(cos_t, 0.8f * g) + 0.2f * sky_phase_hg(cos_t, -0.3f * g);
    g *= 0.01f;
  }
  float layer_h = max(c.thickness, 0.05f);
  /* Light from all around: the sky above at the tops, the horizon and the sunlit ground below. */
  float3 amb_top = ambient_above * (M_PI * 0.38f);
  float3 ground = c.sun * (max(light_dir.z, 0.0f) * 0.25f);
  float3 amb_bottom = (ground * 0.3f + ambient_below * (M_PI * 0.22f)) * 0.4f;
  float3 log_sun = log(max(c.sun, float3(1e-9f)));
  float3 log_sun_top = log(max(c.sun_top, float3(1e-9f)));

  float transmittance = 1.0f;
  float3 light = float3(0.0f);
  float t_sum = 0.0f;
  float w_sum = 0.0f;
  /* Wide steps through clear air, short ones once there is cloud, so near clouds stay crisp. */
  int budget = camera ? 2 * steps : steps;
  float t_next = t0 + jitter * dt;
  float clear = 0.0f;
  bool inside = !camera;
  for (int i = 0; i < budget && t_next < t1; i++) {
    float t = t_next;
    float fine = camera ? clamp(0.001f * t, 0.2f * dt, dt) : dt;
    /* Never run out of steps before the end. */
    float ds = max(inside ? fine : dt, (t1 - t) / float(budget - i));
    t_next = t + ds;
    float3 p = dir * t;
    p.z += t * t * (1.0f - dir.z * dir.z) / (2.0f * c.earth);
    p += float3(c.offset, 0.0f);
    SkyCumulusPlace place = sky_cumulus_place(c, p.xy);
    /* Edges no sharper than a step can resolve. */
    float rho = sky_cumulus_density_loop(
        c, place, shapes, field, p, camera && inside && t < 60.0f, 0.7f * ds);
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
      t_next = max(t - dt, t0) + fine;
      continue;
    }
    /* Toward the sun: the cloud in between (its shape only), at growing steps. */
    float od = 0.0f;
    float prev = 0.0f;
    for (int j = 0; j < light_steps; j++) {
      /* Shifted per pixel, so the shadow edges do not step in bands. */
      float f = (float(j) + 0.35f + 0.65f * jitter) / float(light_steps);
      float ld = 0.015f + 1.985f * f * f;
      float3 q = p + light_dir * ld;
      SkyCumulusPlace q_place = sky_cumulus_place(c, q.xy);
      od += sky_cumulus_density_loop(
                c, q_place, shapes, field, q, camera && j < 2 && t < 30.0f, 0.5f * (ld - prev)) *
            c.sigma * (ld - prev);
      prev = ld;
    }
    /* Single scattering, then multiple scattering as octaves (Wrenninge 2013): each order carries
     * less light, reaches deeper and scatters more evenly. It builds up only where there is cloud
     * enough around the point. Fitted to a path-traced volume
     * (`tests/python/cumulus_reference.py`). */
    float scatter = phase[0] * exp(-od);
    float ms = 0.0f;
    float a_k = 0.55f;
    float b_k = 0.3f;
    for (int k = 1; k < 4; k++) {
      ms += a_k * phase[k] * exp(-od * b_k);
      a_k *= 0.55f;
      b_k *= 0.3f;
    }
    scatter += 2.0f * ms * (1.0f - exp(-0.35f * (od + rho * c.sigma * 0.3f)));
    float hn = saturate((p.z - c.base) / (c.thickness * 0.75f));
    /* Light of the sky around, shaded by the cloud over (and under) the point. */
    float3 up1 = p + float3(0.0f, 0.0f, 0.12f);
    float3 up2 = p + float3(0.0f, 0.0f, 0.45f);
    float3 down = p - float3(0.0f, 0.0f, 0.15f);
    float od_up = sky_cumulus_density_loop(c, place, shapes, field, up1, false, 0.05f) * 0.2f;
    od_up += sky_cumulus_density_loop(c, place, shapes, field, up2, false, 0.1f) * 0.5f;
    float od_down = sky_cumulus_density_loop(c, place, shapes, field, down, false, 0.05f) * 0.25f;
    float occ_up = 0.1f + 0.9f * exp(-0.2f * od_up * c.sigma);
    float occ_down = 0.25f + 0.75f * exp(-0.12f * od_down * c.sigma);
    float3 amb = amb_top * ((0.45f + 0.55f * hn) * occ_up) +
                 amb_bottom * ((1.0f - hn) * 0.5f * occ_down);
    /* Between the base and the top the sunlight changes as through air (exponentially), so the low
     * parts of tall clouds are redder at sunset. */
    float fh = saturate((p.z - c.base) / layer_h);
    float3 sun_here = exp(mix(log_sun, log_sun_top, fh));
    float3 source = sun_here * scatter + amb * (7.0f / (2.0f * M_PI));
    float step_t = exp(-rho * c.sigma * ds);
    float absorbed = transmittance * (1.0f - step_t);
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
    return;
  }

  /* The air in front of the clouds: their light dims and the haze takes their place. */
  float dist = t_sum / w_sum;
  float dz = max(dir.z, 1e-4f);
  float column_r = 8.0f * (1.0f - exp(-dist * dz / 8.0f)) / dz;
  float column_m = 1.2f * (1.0f - exp(-dist * dz / 1.2f)) / dz;
  float3 t_air = exp(-(c.rayleigh * column_r + float3(c.mie * 2.5f * column_m)));
  float3 cloud_rgb = sky_xyz_to_rgb(light, to_r, to_g, to_b);
  float3 sky_rgb = sky_color.rgb;
  /* Behind cloud the sun's disc is hidden; only thin edges let it glow through. */
  float3 limit = max(clear_sky, sky_xyz_to_rgb(ambient_above, to_r, to_g, to_b)) * 1.5f;
  /* Only a light far brighter than that is the disc: the night sky behind stays (a dark rim
   * at the edges otherwise). */
  float3 no_disc = mix(sky_rgb, min(sky_rgb, limit), sky_disc_gate(sky_rgb, limit));
  float3 behind = mix(no_disc, sky_rgb, sky_smoothstep(0.6f, 0.95f, transmittance));
  /* Far clouds lose their contrast into the haze of the horizon (at sunset its glow). */
  float3 cloud_far = mix(cloud_rgb, clear_sky, 0.75f * (1.0f - exp(-dist / 70.0f)));
  color.rgb = behind * transmittance + cloud_far * t_air +
              clear_sky * (float3(1.0f) - t_air) * (1.0f - transmittance);
}
