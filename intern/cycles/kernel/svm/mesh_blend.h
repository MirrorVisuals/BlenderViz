/* SPDX-FileCopyrightText: 2026 Blender Foundation
 *
 * SPDX-License-Identifier: Apache-2.0 */

#pragma once

#include "kernel/globals.h"

#include "kernel/integrator/path_state.h"

#include "kernel/bvh/bvh.h"

#include "kernel/sample/mapping.h"

#include "kernel/svm/node_types.h"
#include "kernel/svm/util.h"

CCL_NAMESPACE_BEGIN

#ifdef __SHADER_RAYTRACE__

/* Shape of the transition, `t` is zero at the contact and one at the end of the transition. */
ccl_device_inline float svm_mesh_blend_falloff(const float t, const NodeMeshBlendFalloff type)
{
  const float x = 1.0f - saturatef(t);
  switch (type) {
    case NODE_MESH_BLEND_LINEAR:
      return x;
    case NODE_MESH_BLEND_SMOOTH:
      return x * x * (3.0f - 2.0f * x);
    case NODE_MESH_BLEND_SPHERE:
      return safe_sqrtf(1.0f - sqr(1.0f - x));
    case NODE_MESH_BLEND_SHARP:
      return x * x;
  }
  return x;
}

ccl_device_inline float svm_mesh_blend_factor(const float distance,
                                              const float blend_distance,
                                              const float falloff,
                                              const NodeMeshBlendFalloff type)
{
  if (distance >= blend_distance) {
    return 0.0f;
  }
  const float transition = blend_distance * falloff;
  const float inner = blend_distance - transition;
  if (distance <= inner) {
    return 1.0f;
  }
  return svm_mesh_blend_falloff((distance - inner) / transition, type);
}

/* Distance to the nearest other object along a few rays over the hemisphere around N.
 * Returns max_dist when nothing is found. Hits on the shading object itself are skipped, so a
 * concave mesh does not blend with itself. */
ccl_device float svm_mesh_blend_distance(KernelGlobals kg,
                                         ConstIntegratorState state,
                                         ccl_private ShaderData *sd,
                                         const float3 N,
                                         const float max_dist,
                                         const int num_samples)
{
  if (max_dist <= 0.0f || num_samples < 1 || sd->object == OBJECT_NONE) {
    return max_dist;
  }

  /* Can't ray-trace from shaders like displacement, before BVH exists. */
  if (kernel_data.bvh.bvh_layout == BVH_LAYOUT_NONE) {
    return max_dist;
  }

  float3 T;
  float3 B;
  make_orthonormals(N, &T, &B);

  RNGState rng_state;
  path_state_rng_load(state, &rng_state);

  /* Leave out shadow opaque to avoid the early exit of shadow rays, the closest hit is needed. */
  const PathRayVisibility visibility = PATH_RAY_VISIBILITY_ALL &
                                       ~PATH_RAY_VISIBILITY_SHADOW_OPAQUE;

  float nearest = max_dist;
  for (int sample = 0; sample < num_samples; sample++) {
    const float2 rand = path_branched_rng_2D(
        kg, &rng_state, sample, num_samples, PRNG_SURFACE_AO);

    /* Uniform hemisphere, so grazing rays find objects standing on the surface. */
    const float cos_theta = rand.x;
    const float sin_theta = safe_sqrtf(1.0f - sqr(cos_theta));
    const float phi = M_2PI_F * rand.y;
    const float3 D = make_float3(sin_theta * cosf(phi), sin_theta * sinf(phi), cos_theta);

    Ray ray;
    ray.P = sd->P;
    ray.D = to_global(D, T, B, N);
    ray.tmin = 0.0f;
    ray.tmax = nearest;
    ray.time = sd->time;
    ray.self.object = sd->object;
    ray.self.prim = sd->prim;
    ray.self.light_object = OBJECT_NONE;
    ray.self.light_prim = PRIM_NONE;
    ray.dP = differential_zero_compact();
    ray.dD = differential_zero_compact();

    /* Step through hits on the shading object itself, a few times at most. */
    for (int step = 0; step < 4; step++) {
      Intersection isect;
      if (!scene_intersect(kg, &ray, visibility, &isect)) {
        break;
      }
      if (isect.object != sd->object) {
        nearest = min(nearest, isect.t);
        break;
      }
      ray.tmin = intersection_t_offset(isect.t);
      ray.self.prim = isect.prim;
    }
  }

  return nearest;
}

template<uint node_feature_mask, typename ConstIntegratorGenericState>
#  if defined(__KERNEL_OPTIX__)
ccl_device_inline
#  else
ccl_device_noinline
#  endif
    void
    svm_node_mesh_blend(KernelGlobals kg,
                        ConstIntegratorGenericState state,
                        ccl_private ShaderData *sd,
                        ccl_private float *ccl_restrict stack,
                        const ccl_global SVMNodeMeshBlend &ccl_restrict node)
{
  const float blend_distance = fmaxf(stack_load(stack, node.dist), 0.0f);
  const float falloff = saturatef(stack_load(stack, node.falloff));
  float distance = blend_distance;

  IF_KERNEL_NODES_FEATURE(RAYTRACE)
  {
    float3 normal = stack_load_float3_default(stack, node.normal_offset, sd->N);
    normal = safe_normalize(normal);
    distance = svm_mesh_blend_distance(kg, state, sd, normal, blend_distance, node.samples);
  }

  if (stack_valid(node.out_factor_offset)) {
    stack_store_float(stack,
                      node.out_factor_offset,
                      svm_mesh_blend_factor(distance,
                                            blend_distance,
                                            falloff,
                                            NodeMeshBlendFalloff(node.falloff_type)));
  }

  if (stack_valid(node.out_distance_offset)) {
    stack_store_float(stack, node.out_distance_offset, distance);
  }
}

#endif /* __SHADER_RAYTRACE__ */

CCL_NAMESPACE_END
