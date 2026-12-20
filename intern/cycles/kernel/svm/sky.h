/* SPDX-FileCopyrightText: 2011-2022 Blender Foundation
 *
 * SPDX-License-Identifier: Apache-2.0 */

#pragma once

#include "kernel/image.h"

#include "kernel/svm/node_types.h"
#include "kernel/svm/sky_clouds.h"
#include "kernel/svm/sky_cumulus.h"
#include "kernel/svm/sky_night.h"
#include "kernel/svm/types.h"
#include "kernel/svm/util.h"

#include "kernel/util/colorspace.h"
#include "kernel/util/differential.h"

#include "util/color.h"
#include "util/defines.h"

CCL_NAMESPACE_BEGIN

/* Sky texture */

ccl_device float sky_angle_between(const float thetav,
                                   const float phiv,
                                   const float theta,
                                   const float phi)
{
  const float cospsi = sinf(thetav) * sinf(theta) * cosf(phi - phiv) + cosf(thetav) * cosf(theta);
  return safe_acosf(cospsi);
}

/*
 * "A Practical Analytic Model for Daylight"
 * A. J. Preetham, Peter Shirley, Brian Smits
 */
ccl_device float sky_perez_function(const ccl_private float *lam,
                                    const float theta,
                                    const float gamma)
{
  const float ctheta = cosf(theta);
  const float cgamma = cosf(gamma);

  return (1.0f + lam[0] * expf(lam[1] / ctheta)) *
         (1.0f + lam[2] * expf(lam[3] * gamma) + lam[4] * cgamma * cgamma);
}

ccl_device float3 sky_radiance_preetham(KernelGlobals kg,
                                        const float3 dir,
                                        const float sunphi,
                                        const float suntheta,
                                        const float radiance_x,
                                        const float radiance_y,
                                        const float radiance_z,
                                        ccl_private float *config_x,
                                        ccl_private float *config_y,
                                        ccl_private float *config_z)
{
  /* convert vector to spherical coordinates */
  const float2 spherical = direction_to_spherical(dir);
  float theta = spherical.x;
  const float phi = -spherical.y + M_PI_2_F;

  /* angle between sun direction and dir */
  const float gamma = sky_angle_between(theta, phi, suntheta, sunphi);

  /* clamp theta to horizon */
  theta = min(theta, M_PI_2_F - 0.001f);

  /* compute xyY color space values */
  const float x = radiance_y * sky_perez_function(config_y, theta, gamma);
  const float y = radiance_z * sky_perez_function(config_z, theta, gamma);
  const float Y = radiance_x * sky_perez_function(config_x, theta, gamma);

  /* convert to RGB */
  const float3 xyz = xyY_to_xyz(x, y, Y);
  return xyz_to_rgb_clamped(kg, xyz);
}

/*
 * "An Analytic Model for Full Spectral Sky-Dome Radiance"
 * Lukas Hosek, Alexander Wilkie
 */
ccl_device float sky_radiance_internal(const ccl_private float *configuration,
                                       const float theta,
                                       const float gamma)
{
  const float ctheta = cosf(theta);
  const float cgamma = cosf(gamma);

  const float expM = expf(configuration[4] * gamma);
  const float rayM = cgamma * cgamma;
  const float mieM = (1.0f + rayM) / powf((1.0f + configuration[8] * configuration[8] -
                                           2.0f * configuration[8] * cgamma),
                                          1.5f);
  const float zenith = sqrtf(ctheta);

  return (1.0f + configuration[0] * expf(configuration[1] / (ctheta + 0.01f))) *
         (configuration[2] + configuration[3] * expM + configuration[5] * rayM +
          configuration[6] * mieM + configuration[7] * zenith);
}

ccl_device float3 sky_radiance_hosek(KernelGlobals kg,
                                     const float3 dir,
                                     const float sunphi,
                                     const float suntheta,
                                     const float radiance_x,
                                     const float radiance_y,
                                     const float radiance_z,
                                     ccl_private float *config_x,
                                     ccl_private float *config_y,
                                     ccl_private float *config_z)
{
  /* convert vector to spherical coordinates */
  const float2 spherical = direction_to_spherical(dir);
  float theta = spherical.x;
  const float phi = -spherical.y + M_PI_2_F;

  /* angle between sun direction and dir */
  const float gamma = sky_angle_between(theta, phi, suntheta, sunphi);

  /* clamp theta to horizon */
  theta = min(theta, M_PI_2_F - 0.001f);

  /* compute xyz color space values */
  const float x = sky_radiance_internal(config_x, theta, gamma) * radiance_x;
  const float y = sky_radiance_internal(config_y, theta, gamma) * radiance_y;
  const float z = sky_radiance_internal(config_z, theta, gamma) * radiance_z;

  /* convert to RGB and adjust strength */
  return xyz_to_rgb_clamped(kg, make_float3(x, y, z)) * (M_2PI_F / 683);
}

/* Nishita improved sky model */
ccl_device float3 geographical_to_direction(const float lat, const float lon)
{
  return spherical_to_direction(lat - M_PI_2_F, lon - M_PI_2_F);
}

ccl_device float3 sky_radiance_nishita(KernelGlobals kg,
                                       ccl_private ShaderData *sd,
                                       const float3 dir,
                                       const uint32_t path_flag,
                                       const float3 pixel_bottom,
                                       const float3 pixel_top,
                                       const ccl_private float *sky_data,
                                       const uint texture_id)
{
  /* Definitions */
  const float sun_elevation = sky_data[0];
  const float sun_rotation = sky_data[1];
  const float angular_diameter = sky_data[2];
  const float sun_intensity = sky_data[3];
  const float earth_intersection_angle = sky_data[4];
  const bool sun_disc = (angular_diameter >= 0.0f);
  float3 xyz = zero_float3();
  const float2 direction = direction_to_spherical(dir);
  const float3 sun_dir = spherical_to_direction(sun_elevation - M_PI_2_F, sun_rotation - M_PI_2_F);
  const float sun_dir_angle = precise_angle(dir, sun_dir);
  const float half_angular = angular_diameter * 0.5f;
  const float dir_elevation = M_PI_2_F - direction.x;

  /* If the ray is inside the Sun disc, render it, otherwise render the sky.
   * Alternatively, ignore the Sun if we're evaluating the background texture. */
  if (sun_disc && sun_dir_angle < half_angular && dir_elevation > earth_intersection_angle &&
      !((path_flag & PATH_RAY_IMPORTANCE_BAKE) && kernel_data.background.use_sun_guiding))
  {
    /* Sun interpolation */
    const float y = ((dir_elevation - sun_elevation) / angular_diameter) + 0.5f;
    /* Limb darkening, coefficient is 0.6f */
    const float limb_darkening = (1.0f -
                                  0.6f * (1.0f - sqrtf(1.0f - sqr(sun_dir_angle / half_angular))));
    xyz = mix(pixel_bottom, pixel_top, y) * sun_intensity * limb_darkening;
  }

  /* Sky */
  const float x = fractf((-direction.y - M_PI_2_F + sun_rotation) * M_1_2PI_F);
  /* Undo the non-linear transformation from the sky LUT */
  const float y = copysignf(sqrtf(fabsf(dir_elevation) * M_2_PI_F), dir_elevation) * 0.5f + 0.5f;
  xyz += make_float3(
      kernel_image_interp(kg, sd, texture_id, dual2(make_float2(x, y)), IMAGE_MISSING_RGBA));

  /* Convert to RGB */
  return xyz_to_rgb_clamped(kg, xyz);
}

/* BlenderViz: the clear sky (XYZ) from the table of the sun, plus that of the moon. `x_sun` and
 * `x_moon` go around from the light's direction, `y` is sqrt(elevation / 90 degrees) / 2 + 1/2. */
ccl_device float3 sky_table(KernelGlobals kg,
                            ccl_private ShaderData *sd,
                            const uint sun_id,
                            const ccl_global SVMNodeTexSkyNightData *night,
                            const float x_sun,
                            const float x_moon,
                            const float y)
{
  float3 xyz = make_float3(
      kernel_image_interp(kg, sd, sun_id, dual2(make_float2(x_sun, y)), IMAGE_MISSING_RGBA));
  if (night && night->moon_sky_id >= 0) {
    xyz += make_float3(kernel_image_interp(kg,
                                           sd,
                                           uint(night->moon_sky_id),
                                           dual2(make_float2(x_moon, y)),
                                           IMAGE_MISSING_RGBA)) *
           night->moon_sky;
  }
  return xyz;
}

ccl_device_noinline int svm_node_tex_sky(KernelGlobals kg,
                                         ccl_private ShaderData *sd,
                                         const uint32_t path_flag,
                                         ccl_private float *ccl_restrict stack,
                                         const ccl_global SVMNodeTexSky &ccl_restrict node,
                                         int offset)
{
  /* Load data */
  const NodeSkyType sky_type = node.sky_type;

  const float3 dir = stack_load_float3(stack, node.dir_offset);
  float3 rgb;

  /* Preetham and Hosek share the same data */
  if (sky_type == NODE_SKY_PREETHAM || sky_type == NODE_SKY_HOSEK) {
    const ccl_global SVMNodeTexSkyPreethamData &preetham =
        *reinterpret_cast<const ccl_global SVMNodeTexSkyPreethamData *>(
            &kernel_data_fetch(svm_nodes, offset));
    offset += sizeof(SVMNodeTexSkyPreethamData) / sizeof(uint);

    /* Copy config arrays to private memory for GPU compatibility. */
    float config_x[9], config_y[9], config_z[9];
    for (int i = 0; i < 9; i++) {
      config_x[i] = preetham.config_x[i];
      config_y[i] = preetham.config_y[i];
      config_z[i] = preetham.config_z[i];
    }

    /* Compute Sky */
    if (sky_type == NODE_SKY_PREETHAM) {
      rgb = sky_radiance_preetham(kg,
                                  dir,
                                  preetham.phi,
                                  preetham.theta,
                                  preetham.radiance_x,
                                  preetham.radiance_y,
                                  preetham.radiance_z,
                                  config_x,
                                  config_y,
                                  config_z);
    }
    else {
      rgb = sky_radiance_hosek(kg,
                               dir,
                               preetham.phi,
                               preetham.theta,
                               preetham.radiance_x,
                               preetham.radiance_y,
                               preetham.radiance_z,
                               config_x,
                               config_y,
                               config_z);
    }
  }
  /* Nishita */
  else {
    const ccl_global SVMNodeTexSkyNishitaData &nishita =
        *reinterpret_cast<const ccl_global SVMNodeTexSkyNishitaData *>(
            &kernel_data_fetch(svm_nodes, offset));
    offset += sizeof(SVMNodeTexSkyNishitaData) / sizeof(uint);

    const float3 pixel_bottom = make_float3(
        nishita.pixel_bottom_x, nishita.pixel_bottom_y, nishita.pixel_bottom_z);
    const float3 pixel_top = make_float3(
        nishita.pixel_top_x, nishita.pixel_top_y, nishita.pixel_top_z);
    const float sky_data[5] = {nishita.sun_elevation,
                               nishita.sun_rotation,
                               nishita.angular_diameter,
                               nishita.sun_intensity,
                               nishita.earth_intersection_angle};

    /* Compute Sky */
    rgb = sky_radiance_nishita(
        kg, sd, dir, path_flag, pixel_bottom, pixel_top, sky_data, nishita.texture_id);

    /* BlenderViz: cirrus clouds, cumulus below them, and the night sky behind both. */
    if (node.use_clouds || node.use_cumulus || node.use_night) {
      const ccl_global SVMNodeTexSkyCloudsData *clouds = nullptr;
      if (node.use_clouds) {
        clouds = reinterpret_cast<const ccl_global SVMNodeTexSkyCloudsData *>(
            &kernel_data_fetch(svm_nodes, offset));
        offset += sizeof(SVMNodeTexSkyCloudsData) / sizeof(uint);
      }
      const ccl_global SVMNodeTexSkyCumulusData *cumulus = nullptr;
      if (node.use_cumulus) {
        cumulus = reinterpret_cast<const ccl_global SVMNodeTexSkyCumulusData *>(
            &kernel_data_fetch(svm_nodes, offset));
        offset += sizeof(SVMNodeTexSkyCumulusData) / sizeof(uint);
      }
      const ccl_global SVMNodeTexSkyNightData *night = nullptr;
      if (node.use_night) {
        night = reinterpret_cast<const ccl_global SVMNodeTexSkyNightData *>(
            &kernel_data_fetch(svm_nodes, offset));
        offset += sizeof(SVMNodeTexSkyNightData) / sizeof(uint);
      }

      const float3 view = normalize(dir);
      const float2 sph = direction_to_spherical(view);
      const float view_elevation = M_PI_2_F - sph.x;
      const float view_y = copysignf(sqrtf(fabsf(view_elevation) * M_2_PI_F), view_elevation) *
                               0.5f +
                           0.5f;
      const float view_x = fractf((-sph.y - M_PI_2_F + nishita.sun_rotation) * M_1_2PI_F);
      float moon_x = 0.0f;
      float3 moon_dir = make_float3(0.0f, 0.0f, 1.0f);
      if (night) {
        moon_x = fractf((-sph.y - M_PI_2_F + night->moon_rotation) * M_1_2PI_F);
        moon_dir = spherical_to_direction(night->moon_elevation - M_PI_2_F,
                                          night->moon_rotation - M_PI_2_F);
        if (night->moon_sky_id >= 0) {
          rgb += xyz_to_rgb_clamped(
              kg,
              make_float3(kernel_image_interp(kg,
                                              sd,
                                              uint(night->moon_sky_id),
                                              dual2(make_float2(moon_x, view_y)),
                                              IMAGE_MISSING_RGBA)) *
                  night->moon_sky);
        }
        if (view_elevation > nishita.earth_intersection_angle) {
          rgb = sky_night(kg, sd, path_flag, *night, view, moon_dir, rgb);
        }
      }

      if ((clouds || cumulus) && dir.z > 0.0f) {
        const float3 sun_dir = (night && night->moon_clouds) ?
                                   moon_dir :
                                   spherical_to_direction(nishita.sun_elevation - M_PI_2_F,
                                                          nishita.sun_rotation - M_PI_2_F);
        /* Light around the clouds, from the same table as the sky itself (its y is
         * sqrt(elevation / 90 degrees) / 2 + 1/2; x goes around, so a ring at any x averages). */
        CirrusAmbient ambient;
        float3 above = 2.0f * sky_table(kg, sd, nishita.texture_id, night, 0.5f, 0.5f, 1.0f);
        float3 horizon = zero_float3();
        for (int k = 0; k < 6; k++) {
          const float x = (float(k) + 0.5f) / 6.0f;
          above += sky_table(kg, sd, nishita.texture_id, night, x, x, 0.8118f);   /* 35 degrees */
          horizon += sky_table(kg, sd, nishita.texture_id, night, x, x, 0.5913f); /* 3 degrees */
        }
        ambient.above = above * (1.0f / 8.0f);
        /* The air near the horizon; the sunlit ground is added with the clouds' sun. */
        ambient.below = horizon * (1.0f / 6.0f);
        /* The haze in front of the cumulus is the clear sky in that direction (not the cirrus
         * behind them, nor the sun's disc): the light the air itself scatters, which at sunset is
         * the bright glow along the horizon, so far clouds melt into it instead of going dark. */
        const float3 clear_sky = xyz_to_rgb_clamped(
            kg, sky_table(kg, sd, nishita.texture_id, night, view_x, moon_x, view_y));
        if (clouds) {
          rgb = sky_cirrus(kg, sd, path_flag, *clouds, view, sun_dir, rgb, ambient);
        }
        if (cumulus) {
          rgb = sky_cumulus(kg, sd, path_flag, *cumulus, view, sun_dir, rgb, clear_sky, ambient);
        }
      }
    }
  }

  stack_store_float3(stack, node.out_offset, rgb);
  return offset;
}

CCL_NAMESPACE_END
