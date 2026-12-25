/* SPDX-FileCopyrightText: 2021-2022 Blender Foundation
 *
 * SPDX-License-Identifier: Apache-2.0 */

#pragma once

#include "session/output_driver.h"

#include <functional>

namespace blender {
struct RenderEngine;
}

CCL_NAMESPACE_BEGIN

class BlenderOutputDriver : public OutputDriver {
 public:
  explicit BlenderOutputDriver(blender::RenderEngine &b_engine);
  ~BlenderOutputDriver() override;

  void write_render_tile(const Tile &tile) override;
  bool update_render_tile(const Tile &tile) override;
  bool use_update_for_display() const override;
  void write_display_pixels(const half4 *pixels,
                            const int2 size,
                            const string_view layer,
                            const string_view view) override;
  bool read_render_tile(const Tile &tile) override;

  /* Called on the full-frame Combined pass, and on that of each light group, before it is
   * written (lens ghost pass). The guide is the Combined pass as rendered (RGBA). */
  std::function<void(const Tile &tile, float *pixels, int channels, const float *guide)>
      combined_post;

 protected:
  blender::RenderEngine &b_engine_;
};

CCL_NAMESPACE_END
