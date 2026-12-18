/* SPDX-FileCopyrightText: 2026 BlenderViz
 *
 * SPDX-License-Identifier: Apache-2.0 */

/* Physical lens camera.
 *
 * Each camera ray starts on the film, is aimed at the rear element and is traced through every
 * lens surface (spheres and the aperture stop) with Snell's law. At each air-glass surface the ray
 * can also be reflected, with the probability given by the Fresnel equations of the (coated)
 * surface. Rays that are reflected twice and still leave the lens make the ghosts and veiling
 * flare of a real lens.
 *
 * The functions here only read KernelLens, so the host uses them too, to build the pupil table
 * and the exposure normalization. */

#pragma once

#include "util/hash.h"
#include "util/math.h"

CCL_NAMESPACE_BEGIN

/* Medium status returned by the tracer. */
enum LensTraceResult { LENS_TRACE_BLOCKED = 0, LENS_TRACE_FRONT = 1, LENS_TRACE_REAR = 2 };

/* Refractive index at a wavelength (nm), from n_d and the Abbe number. Cauchy fit through the
 * d, F and C lines. */
ccl_device_inline float lens_ior(const float n_d, const float abbe, const float lambda_nm)
{
  if (n_d <= 1.0f || abbe <= 0.0f) {
    return max(n_d, 1.0f);
  }
  const float l = lambda_nm * 1e-3f;
  const float inv_lF2 = 1.0f / (0.4861f * 0.4861f);
  const float inv_lC2 = 1.0f / (0.6563f * 0.6563f);
  const float inv_ld2 = 1.0f / (0.5876f * 0.5876f);
  const float B = (n_d - 1.0f) / abbe / (inv_lF2 - inv_lC2);
  return n_d + B * (1.0f / (l * l) - inv_ld2);
}

/* Fresnel reflectance of an unpolarized ray. With a coating a quarter-wave MgF2 layer (designed
 * for 550 nm) is put on air-glass surfaces, which gives the coloured residual reflection of
 * coated lenses. */
ccl_device float lens_fresnel(
    const float n1, const float n2, const float cos1, const int coating, const float lambda_nm)
{
  const float sin1_sq = max(0.0f, 1.0f - cos1 * cos1);
  const float sin2_sq = sqr(n1 / n2) * sin1_sq;
  if (sin2_sq >= 1.0f) {
    return 1.0f;
  }
  const float cos2 = safe_sqrtf(1.0f - sin2_sq);

  const bool air_glass = (n1 == 1.0f) != (n2 == 1.0f);
  if (coating == LENS_COATING_NONE || !air_glass) {
    const float rs = (n1 * cos1 - n2 * cos2) / (n1 * cos1 + n2 * cos2);
    const float rp = (n2 * cos1 - n1 * cos2) / (n2 * cos1 + n1 * cos2);
    return 0.5f * (rs * rs + rp * rp);
  }

  /* Thin film between the two media. */
  const float nc = 1.38f;
  const float thickness = 550.0f / (4.0f * nc);
  const float sinc_sq = sqr(n1 / nc) * sin1_sq;
  const float cosc = safe_sqrtf(1.0f - min(sinc_sq, 1.0f));

  const float r12s = (n1 * cos1 - nc * cosc) / (n1 * cos1 + nc * cosc);
  const float r23s = (nc * cosc - n2 * cos2) / (nc * cosc + n2 * cos2);
  const float r12p = (nc * cos1 - n1 * cosc) / (nc * cos1 + n1 * cosc);
  const float r23p = (n2 * cosc - nc * cos2) / (n2 * cosc + nc * cos2);

  const float cos_delta = cosf(4.0f * M_PI_F * nc * thickness * cosc / lambda_nm);
  const float Rs = (r12s * r12s + r23s * r23s + 2.0f * r12s * r23s * cos_delta) /
                   (1.0f + r12s * r12s * r23s * r23s + 2.0f * r12s * r23s * cos_delta);
  const float Rp = (r12p * r12p + r23p * r23p + 2.0f * r12p * r23p * cos_delta) /
                   (1.0f + r12p * r12p * r23p * r23p + 2.0f * r12p * r23p * cos_delta);
  float R = 0.5f * (Rs + Rp);
  if (coating == LENS_COATING_MULTI) {
    /* Multi-layer coatings: roughly a quarter of the single layer residual. */
    R *= 0.25f;
  }
  return R;
}

/* Inside the polygonal (or round) aperture stop. */
ccl_device_inline bool lens_inside_stop(ccl_constant KernelLens *lens,
                                        const float x,
                                        const float y,
                                        const float radius)
{
  const float rho_sq = x * x + y * y;
  if (rho_sq > radius * radius) {
    return false;
  }
  if (lens->blades < 3.0f) {
    return true;
  }
  const float n = lens->blades;
  const float sector = M_2PI_F / n;
  float phi = atan2f(y, x) - lens->blades_rotation;
  phi -= floorf(phi / sector) * sector;
  const float local = phi - 0.5f * sector;
  return sqrtf(rho_sq) * cosf(local) <= radius * cosf(M_PI_F / n);
}

/* Intersect surface i. Returns false when the ray misses or is outside the clear aperture. */
ccl_device_inline bool lens_intersect(ccl_constant KernelLens *lens,
                                      const int i,
                                      const float3 P,
                                      const float3 D,
                                      ccl_private float3 *r_hit,
                                      ccl_private float3 *r_normal,
                                      const bool check_aperture)
{
  const float4 geom = lens->surf_geom[i];
  const float zv = geom.x;
  const float R = geom.y;
  float3 hit;
  float3 N;

  if (R == 0.0f) {
    if (fabsf(D.z) < 1e-12f) {
      return false;
    }
    const float t = (zv - P.z) / D.z;
    if (t <= 1e-6f) {
      return false;
    }
    hit = P + t * D;
    N = make_float3(0.0f, 0.0f, 1.0f);
  }
  else {
    /* Sphere, or a cylinder whose axis is lens x (curved in y and z only). */
    const bool cylinder = lens->surf_glass[i].z != 0.0f;
    const float zc = zv - R;
    const float3 oc = make_float3(cylinder ? 0.0f : P.x, P.y, P.z - zc);
    const float3 Dq = cylinder ? make_float3(0.0f, D.y, D.z) : D;
    const float a = dot(Dq, Dq);
    if (a < 1e-12f) {
      return false;
    }
    const float b = dot(oc, Dq);
    const float c = dot(oc, oc) - R * R;
    const float disc = b * b - a * c;
    if (disc < 0.0f) {
      return false;
    }
    const float sq = sqrtf(disc);
    const float t0 = (-b - sq) / a;
    const float t1 = (-b + sq) / a;
    /* Take the root on the cap that holds the vertex. */
    float t = -1.0f;
    if (t0 > 1e-6f && (P.z + t0 * D.z - zc) * R > 0.0f) {
      t = t0;
    }
    else if (t1 > 1e-6f && (P.z + t1 * D.z - zc) * R > 0.0f) {
      t = t1;
    }
    if (t < 0.0f) {
      return false;
    }
    hit = P + t * D;
    N = make_float3(cylinder ? 0.0f : hit.x, hit.y, hit.z - zc) / fabsf(R);
  }

  if (check_aperture) {
    if (geom.w != 0.0f) {
      if (!lens_inside_stop(lens, hit.x, hit.y, geom.z)) {
        return false;
      }
    }
    else if (hit.x * hit.x + hit.y * hit.y > geom.z * geom.z) {
      return false;
    }
  }

  /* Normal against the ray. */
  if (dot(N, D) > 0.0f) {
    N = -N;
  }
  *r_hit = hit;
  *r_normal = N;
  return true;
}

ccl_device_inline float lens_rng(ccl_private uint *rng)
{
  *rng = *rng * 1664525u + 1013904223u;
  return float(*rng >> 8) * (1.0f / 16777216.0f);
}

/* Media on each side of surface i, at a wavelength. */
ccl_device_inline float lens_medium_front(ccl_constant KernelLens *lens, const int i, float lambda)
{
  const float4 g = lens->surf_glass[i];
  return lens_ior(g.x, g.y, lambda);
}

ccl_device_inline float lens_medium_rear(ccl_constant KernelLens *lens, const int i, float lambda)
{
  return (i == 0) ? 1.0f : lens_medium_front(lens, i - 1, lambda);
}

/* Trace a ray through the lens, from surface `idx` in direction `dir` (+1 towards the scene).
 *
 * max_bounces: 0 for no reflections, 2 for ghosts. Weight gets the Fresnel transmission and
 * the reflection weights. `rgb_lambda` holds the three wavelengths for per-channel Fresnel when
 * dispersion is off (then all channels follow the same geometric path), otherwise all three are
 * the sampled wavelength. */
ccl_device int lens_trace(ccl_constant KernelLens *lens,
                          ccl_private float3 *P,
                          ccl_private float3 *D,
                          int idx,
                          int dir,
                          const float lambda,
                          const float3 rgb_lambda,
                          const int max_bounces,
                          const float boost,
                          const float boost2,
                          ccl_private uint *rng,
                          ccl_private float3 *weight,
                          ccl_private int *r_bounces)
{
  const int num = lens->num_surfaces;
  int bounces = 0;
  float3 p = *P;
  float3 d = *D;

  for (int iter = 0; iter < 4 * LENS_MAX_SURFACES; iter++) {
    if (idx >= num) {
      *P = p;
      *D = d;
      *r_bounces = bounces;
      return (dir > 0) ? LENS_TRACE_FRONT : LENS_TRACE_BLOCKED;
    }
    if (idx < 0) {
      *P = p;
      *D = d;
      *r_bounces = bounces;
      return (dir < 0) ? LENS_TRACE_REAR : LENS_TRACE_BLOCKED;
    }

    float3 hit, N;
    if (!lens_intersect(lens, idx, p, d, &hit, &N, true)) {
      return LENS_TRACE_BLOCKED;
    }
    p = hit;

    const float n_front = lens_medium_front(lens, idx, lambda);
    const float n_rear = lens_medium_rear(lens, idx, lambda);
    const float n1 = (dir > 0) ? n_rear : n_front;
    const float n2 = (dir > 0) ? n_front : n_rear;

    if (n1 == n2) {
      /* Aperture stop or a surface between equal media. */
      idx += dir;
      continue;
    }

    const float cos1 = -dot(N, d);
    const float eta = n1 / n2;
    const float k = 1.0f - eta * eta * (1.0f - cos1 * cos1);
    const bool tir = (k < 0.0f);

    /* Fresnel reflectance per channel. */
    float3 R;
    if (tir) {
      R = one_float3();
    }
    else {
      const float4 gf = lens->surf_glass[idx];
      const float4 gr = (idx == 0) ? make_float4(1.0f, 0.0f, 0.0f, 0.0f) :
                                     lens->surf_glass[idx - 1];
      const float4 gin = (dir > 0) ? gr : gf;
      const float4 gout = (dir > 0) ? gf : gr;
      R.x = lens_fresnel(lens_ior(gin.x, gin.y, rgb_lambda.x),
                         lens_ior(gout.x, gout.y, rgb_lambda.x),
                         cos1,
                         lens->coating,
                         rgb_lambda.x);
      R.y = lens_fresnel(lens_ior(gin.x, gin.y, rgb_lambda.y),
                         lens_ior(gout.x, gout.y, rgb_lambda.y),
                         cos1,
                         lens->coating,
                         rgb_lambda.y);
      R.z = lens_fresnel(lens_ior(gin.x, gin.y, rgb_lambda.z),
                         lens_ior(gout.x, gout.y, rgb_lambda.z),
                         cos1,
                         lens->coating,
                         rgb_lambda.z);
    }

    bool reflect = false;
    if (bounces < max_bounces) {
      const float R_avg = (R.x + R.y + R.z) * (1.0f / 3.0f);
      const float p_reflect = tir ? 1.0f :
                                    (bounces == 0 ? clamp(R_avg * boost, 0.0f, 0.9f) :
                                                    clamp(R_avg * boost2, 0.0f, 0.75f));
      if (p_reflect > 0.0f && lens_rng(rng) < p_reflect) {
        reflect = true;
        if (!tir) {
          *weight *= R / p_reflect;
        }
      }
      else {
        *weight *= (one_float3() - R) / (1.0f - p_reflect);
      }
    }
    else {
      if (tir) {
        return LENS_TRACE_BLOCKED;
      }
      *weight *= one_float3() - R;
    }

    if (reflect) {
      d = normalize(d + 2.0f * cos1 * N);
      dir = -dir;
      bounces++;
    }
    else {
      d = normalize(eta * d + (eta * cos1 - sqrtf(k)) * N);
    }
    idx += dir;
  }

  return LENS_TRACE_BLOCKED;
}

/* Band of wavelengths for each RGB channel, used for dispersion. */
ccl_device_inline float lens_channel_wavelength(const int channel, const float u)
{
  if (channel == 0) {
    return 580.0f + 120.0f * u; /* red */
  }
  if (channel == 1) {
    return 490.0f + 90.0f * u; /* green */
  }
  return 400.0f + 90.0f * u; /* blue */
}

/* Sample a point on the rear element for a film point, from the pupil table.
 * Returns the pdf (per mm^2) or 0. */
ccl_device float lens_sample_pupil(ccl_constant KernelLens *lens,
                                   const float2 film,
                                   float2 u,
                                   ccl_private float2 *r_point)
{
  const float r = sqrtf(film.x * film.x + film.y * film.y);
  const int bin = clamp(int(r / lens->film_radius * LENS_PUPIL_BINS), 0, LENS_PUPIL_BINS - 1);
  const float4 box = lens->pupil[bin];
  const float area_box = (box.z - box.x) * (box.w - box.y);

  const float c = (r > 0.0f) ? film.x / r : 1.0f;
  const float s = (r > 0.0f) ? film.y / r : 0.0f;

  /* With flare part of the samples go to the whole rear element, so ghost paths that leave the
   * main pupil are found too. */
  const float q = lens->use_flare ? 0.25f : 0.0f;
  const float rear = lens->rear_radius;
  const float area_disk = M_PI_F * rear * rear;

  float2 p_local;
  if (u.x < q) {
    u.x /= q;
    const float a = M_2PI_F * u.y;
    const float rr = rear * sqrtf(u.x);
    const float2 p_world = make_float2(rr * cosf(a), rr * sinf(a));
    /* Into the frame of the table (film point on +x). */
    p_local = make_float2(c * p_world.x + s * p_world.y, -s * p_world.x + c * p_world.y);
  }
  else {
    if (area_box <= 0.0f) {
      return 0.0f;
    }
    u.x = (u.x - q) / (1.0f - q);
    p_local = make_float2(box.x + (box.z - box.x) * u.x, box.y + (box.w - box.y) * u.y);
  }

  const bool in_box = area_box > 0.0f && p_local.x >= box.x && p_local.x <= box.z &&
                      p_local.y >= box.y && p_local.y <= box.w;
  const bool in_disk = p_local.x * p_local.x + p_local.y * p_local.y <= rear * rear;
  const float pdf = (in_box ? (1.0f - q) / area_box : 0.0f) + (in_disk ? q / area_disk : 0.0f);

  *r_point = make_float2(c * p_local.x - s * p_local.y, s * p_local.x + c * p_local.y);
  return pdf;
}

/* Generate a ray in lens space (mm) from a film point. Returns the ray weight (zero when the
 * ray is blocked). */
ccl_device float3 lens_generate_ray(ccl_constant KernelLens *lens,
                                    const float2 film,
                                    const float2 rand_pupil,
                                    ccl_private uint *rng,
                                    ccl_private float3 *r_P,
                                    ccl_private float3 *r_D)
{
  /* Wavelength. */
  float lambda = 550.0f;
  float3 rgb_lambda = make_float3(610.0f, 550.0f, 465.0f);
  float3 weight = one_float3();
  if (lens->use_dispersion) {
    const float uc = lens_rng(rng) * 3.0f;
    const int channel = min(int(uc), 2);
    lambda = lens_channel_wavelength(channel, uc - float(channel));
    rgb_lambda = make_float3(lambda, lambda, lambda);
    weight = make_float3(channel == 0 ? 3.0f : 0.0f,
                         channel == 1 ? 3.0f : 0.0f,
                         channel == 2 ? 3.0f : 0.0f);
  }

  float2 pupil;
  const float pdf = lens_sample_pupil(lens, film, rand_pupil, &pupil);
  if (pdf <= 0.0f) {
    return zero_float3();
  }

  const float3 P0 = make_float3(film.x, film.y, 0.0f);
  const float3 D0 = normalize(make_float3(pupil.x, pupil.y, lens->rear_z) - P0);
  const float cos_theta = D0.z;
  const float cos4 = sqr(sqr(cos_theta));
  weight *= cos4 / (pdf * lens->rear_z * lens->rear_z) * make_float3(lens->inv_norm);

  float3 P = P0;
  float3 D = D0;
  int bounces = 0;
  const int result = lens_trace(lens,
                                &P,
                                &D,
                                0,
                                1,
                                lambda,
                                rgb_lambda,
                                lens->use_flare ? 2 : 0,
                                lens->flare_boost,
                                lens->flare_boost2,
                                rng,
                                &weight,
                                &bounces);
  if (result != LENS_TRACE_FRONT) {
    return zero_float3();
  }
  if (bounces > 0) {
    weight *= lens->flare_strength;
  }

  *r_P = P;
  *r_D = D;
  return weight;
}

CCL_NAMESPACE_END
