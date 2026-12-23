/* SPDX-FileCopyrightText: 2026 BlenderViz
 *
 * SPDX-License-Identifier: Apache-2.0 */

#pragma once

#include "kernel/types.h"
#include "util/projection.h"

CCL_NAMESPACE_BEGIN

/* Lens designs. 0 means the physical lens is off. */
enum LensDesign {
  LENS_DESIGN_NONE = 0,
  LENS_DESIGN_DOUBLE_GAUSS = 1,
  LENS_DESIGN_WIDE = 2,
  LENS_DESIGN_TRIPLET = 3,
  LENS_DESIGN_ANAMORPHIC = 4, /* Cylinder front group + Double Gauss. */
  LENS_DESIGN_NUM,
};

struct LensParams {
  int design = LENS_DESIGN_NONE;
  float focal_mm = 50.0f;     /* Target focal length; the design is scaled to it. */
  float fstop = 2.8f;         /* Clamped to the widest aperture of the design. */
  float focus_m = 10.0f;      /* Focus distance from the entrance pupil. */
  float film_radius = 21.6f;  /* Half diagonal of the film area that is rendered. */
  int blades = 0;
  float blades_rotation = 0.0f;
  int coating = LENS_COATING_SINGLE;
  bool use_dispersion = true;
  bool use_flare = true;
  float flare_boost = 10.0f;
  float flare_strength = 1.0f;
  float squeeze = 2.0f; /* Anamorphic squeeze factor. */
  int flare_method = 0;  /* 0: traced in the kernel, 1: ghost pass after the render. */
  float flare_threshold = 10.0f;

  bool operator==(const LensParams &o) const;
};

/* Build the kernel lens. Returns false (and turns the lens off) when the design cannot form an
 * image with these settings. */
bool lens_build(const LensParams &params, KernelLens &r_lens);

/* Effective f-number of the built lens, for reporting. */
float lens_widest_fstop(int design);

/* Add the lens ghosts of the bright parts of a finished image (rows, raster y up).
 * Does nothing unless the lens was built with the ghost pass.
 *
 * offset: position of the image in the frame (render region).
 * guide: optional RGBA image that decides which pixels are bright enough, for the light group
 * passes: then the ghosts of all groups add up to those of the Combined pass. */
void lens_ghost_pass(const KernelLens &lens,
                     const ProjectionTransform &rastertocamera,
                     int2 offset,
                     int width,
                     int height,
                     int channels,
                     float *pixels,
                     const float *guide = nullptr);

CCL_NAMESPACE_END
