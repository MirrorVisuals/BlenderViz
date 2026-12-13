/* SPDX-FileCopyrightText: 2011-2022 Blender Foundation
 *
 * SPDX-License-Identifier: Apache-2.0 */

#pragma once

#include "graph/node.h"
#include "util/transform.h"

#include "util/types.h"

CCL_NAMESPACE_BEGIN

class Device;
class DeviceScene;
class Scene;
class Shader;

class Background : public Node {
 public:
  NODE_DECLARE

  NODE_SOCKET_API(bool, use_shader)

  NODE_SOCKET_API(uint, visibility)
  NODE_SOCKET_API(Shader *, shader)

  NODE_SOCKET_API(bool, transparent)
  NODE_SOCKET_API(bool, transparent_glass)
  NODE_SOCKET_API(float, transparent_roughness_threshold)

  NODE_SOCKET_API(ustring, lightgroup)

  /* BlenderViz Dome Light: 0 none, 1 infinite, 2 finite, 3 ground projection. */
  NODE_SOCKET_API(int, dome_mode)
  NODE_SOCKET_API(float3, dome_center)
  NODE_SOCKET_API(float, dome_radius)
  NODE_SOCKET_API(float, dome_ground_height)
  /* World to dome rotation (no translation or scale). */
  NODE_SOCKET_API(Transform, dome_rotation)

  Background();
  ~Background() override;

  void device_update(Device *device, DeviceScene *dscene, Scene *scene);
  void device_free(Device *device, DeviceScene *dscene);

  void tag_update(Scene *scene);

  Shader *get_shader(const Scene *scene);
};

CCL_NAMESPACE_END
