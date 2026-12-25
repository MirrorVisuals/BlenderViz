/* SPDX-FileCopyrightText: 2021-2022 Blender Foundation
 *
 * SPDX-License-Identifier: Apache-2.0 */

#include "blender/output_driver.h"

#include "BLI_listbase.hh"
#include "IMB_imbuf_types.hh"
#include "RE_engine.h"

CCL_NAMESPACE_BEGIN

BlenderOutputDriver::BlenderOutputDriver(blender::RenderEngine &b_engine) : b_engine_(b_engine) {}

BlenderOutputDriver::~BlenderOutputDriver() = default;

bool BlenderOutputDriver::read_render_tile(const Tile &tile)
{
  /* Get render result. */
  blender::RenderResult *b_rr = RE_engine_begin_result(&b_engine_,
                                                       tile.offset.x,
                                                       tile.offset.y,
                                                       tile.size.x,
                                                       tile.size.y,
                                                       tile.layer.c_str(),
                                                       tile.view.c_str());

  /* Can happen if the intersected rectangle gives 0 width or height. */
  if (b_rr == nullptr) {
    return false;
  }

  /* layer will be missing if it was disabled in the UI */
  if (b_rr->layers.is_empty()) {
    return false;
  }

  blender::RenderLayer *b_rlay = b_rr->layers.first();

  /* Copy each pass.
   * TODO:copy only the required ones for better performance? */
  for (blender::RenderPass &b_pass : b_rlay->passes) {
    if (b_pass.ibuf && b_pass.ibuf->float_data()) {
      const float *rect = b_pass.ibuf->float_data();
      tile.set_pass_pixels(b_pass.name, b_pass.channels, rect);
    }
    else {
      blender::Array<float> rect(int64_t(b_pass.channels) * b_pass.rectx * b_pass.recty, 0.0f);
      tile.set_pass_pixels(b_pass.name, b_pass.channels, rect.data());
    }
  }

  RE_engine_end_result(&b_engine_, b_rr, false, false, false);

  return true;
}

bool BlenderOutputDriver::use_update_for_display() const
{
  return (b_engine_.flag & blender::RE_ENGINE_PREVIEW) || RE_engine_use_result_display(&b_engine_);
}

void BlenderOutputDriver::write_display_pixels(const half4 *pixels,
                                               const int2 size,
                                               const string_view layer,
                                               const string_view view)
{
  RE_engine_set_displayed_result(&b_engine_,
                                 string(layer).c_str(),
                                 string(view).c_str(),
                                 reinterpret_cast<const uint16_t *>(pixels),
                                 size.x,
                                 size.y);
}

bool BlenderOutputDriver::update_render_tile(const Tile &tile)
{
  /* Use final write for preview renders, otherwise render result wouldn't be updated
   * quickly on Blender side. For all other cases we use the display driver. */
  if (b_engine_.flag & blender::RE_ENGINE_PREVIEW) {
    write_render_tile(tile);
    return true;
  }

  /* Interactive render of a region: the result is on display, with the previous render around
   * the region. */
  if (RE_engine_use_result_display(&b_engine_)) {
    write_render_tile(tile);
    RE_engine_tag_display_ready(&b_engine_);
    return true;
  }

  /* Don't highlight full-frame tile. */
  if (!(tile.size == tile.full_size)) {
    RE_engine_tile_highlight_clear_all(&b_engine_);
    RE_engine_tile_highlight_set(
        &b_engine_, tile.offset.x, tile.offset.y, tile.size.x, tile.size.y, true);
  }

  return false;
}

void BlenderOutputDriver::write_render_tile(const Tile &tile)
{
  RE_engine_tile_highlight_clear_all(&b_engine_);

  /* Get render result. */
  blender::RenderResult *b_rr = RE_engine_begin_result(&b_engine_,
                                                       tile.offset.x,
                                                       tile.offset.y,
                                                       tile.size.x,
                                                       tile.size.y,
                                                       tile.layer.c_str(),
                                                       tile.view.c_str());

  /* Can happen if the intersected rectangle gives 0 width or height. */
  if (b_rr == nullptr) {
    return;
  }

  /* Layer will be missing if it was disabled in the UI. */
  if (b_rr->layers.is_empty()) {
    return;
  }

  blender::RenderLayer *b_rlay = b_rr->layers.first();

  /* Combined as rendered, for the light groups: Light Mix changes them on their own, and their
   * ghosts have to follow. */
  vector<float> guide;
  if (combined_post && tile.size == tile.full_size) {
    guide.resize(static_cast<size_t>(tile.size.x) * tile.size.y * 4);
    if (!tile.get_pass_pixels("Combined", 4, guide.data())) {
      guide.clear();
    }
  }

  /* Copy each pass. */
  for (blender::RenderPass &b_pass : b_rlay->passes) {
    if (b_pass.ibuf == nullptr || b_pass.ibuf->float_data() == nullptr) {
      continue;
    }
    /* Straight into the pass, without a copy in between. */
    float *rect = b_pass.ibuf->float_data_for_write();
    if (!tile.get_pass_pixels(b_pass.name, b_pass.channels, rect)) {
      memset(rect,
             0,
             sizeof(float) * size_t(b_pass.rectx) * size_t(b_pass.recty) *
                 size_t(b_pass.channels));
    }
    else if (!guide.empty() &&
             (strcmp(b_pass.name, "Combined") == 0 || strncmp(b_pass.name, "Combined_", 9) == 0))
    {
      combined_post(tile, rect, b_pass.channels, guide.data());
    }
  }

  RE_engine_end_result(&b_engine_, b_rr, false, false, true);
}

CCL_NAMESPACE_END
