/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup shdnodes
 *
 * Mesh Blend: traces short rays around the shading point to find the nearest other object and
 * turns that distance into a 0..1 factor, used to mix materials where meshes meet.
 */

#include "node_shader_util.hh"

#include "UI_interface_layout.hh"
#include "UI_resources.hh"

namespace blender {

namespace nodes::node_shader_mesh_blend_cc {

static void node_declare(NodeDeclarationBuilder &b)
{
  b.add_input<decl::Float>("Distance"_ustr)
      .default_value(0.1f)
      .min(0.0f)
      .max(1000.0f)
      .subtype(PROP_DISTANCE)
      .description("Distance from other objects at which the factor reaches zero");
  b.add_input<decl::Float>("Falloff"_ustr)
      .default_value(1.0f)
      .min(0.0f)
      .max(1.0f)
      .subtype(PROP_FACTOR)
      .description(
          "Part of the distance used for the transition. Zero gives a hard edge, one fades over "
          "the whole distance");
  b.add_input<decl::Vector>("Normal"_ustr).min(-1.0f).max(1.0f).hide_value();
  b.add_output<decl::Float>("Factor"_ustr)
      .description("One where the surface touches another object, zero beyond the distance");
  b.add_output<decl::Float>("Distance"_ustr)
      .description("Distance to the nearest other object found by the rays");
}

static void node_shader_buts(ui::Layout &layout, bContext * /*C*/, PointerRNA *ptr)
{
  layout.prop(ptr, "falloff_type", ui::ITEM_R_SPLIT_EMPTY_NAME, "", ICON_NONE);
  layout.prop(ptr, "samples", ui::ITEM_R_SPLIT_EMPTY_NAME, std::nullopt, ICON_NONE);
}

static void node_shader_init(bNodeTree * /*ntree*/, bNode *node)
{
  node->custom1 = 8;                       /* Samples. */
  node->custom2 = SHD_MESH_BLEND_SMOOTH; /* Falloff type. */
}

static int node_shader_gpu(GPUMaterial *mat,
                           bNode *node,
                           bNodeExecData * /*execdata*/,
                           GPUNodeStack *in,
                           GPUNodeStack *out)
{
  if (!in[2].link) {
    GPU_link(mat, "world_normals_get", GPU_shading_data(), &in[2].link);
  }

  GPU_material_flag_set(mat, GPU_MATFLAG_RAYCAST);

  GPUNodeLink *position;
  GPU_link(mat, "world_position_get", GPU_shading_data(), &position);

  const float samples = float(node->custom1);
  const float falloff_type = float(node->custom2);

  return GPU_stack_link(mat,
                        node,
                        "node_mesh_blend",
                        in,
                        out,
                        position,
                        GPU_kernel_globals(),
                        GPU_shading_data(),
                        GPU_constant(&samples),
                        GPU_constant(&falloff_type));
}

NODE_SHADER_MATERIALX_BEGIN
#ifdef WITH_MATERIALX
{
  return get_output_default(socket_out_->identifier, NodeItem::Type::Any);
}
#endif
NODE_SHADER_MATERIALX_END

}  // namespace nodes::node_shader_mesh_blend_cc

/* node type definition */
void register_node_type_sh_mesh_blend()
{
  namespace file_ns = nodes::node_shader_mesh_blend_cc;

  static bke::bNodeType ntype;

  sh_node_type_base(&ntype, "ShaderNodeMeshBlend"_ustr);
  ntype.ui_name = "Mesh Blend";
  ntype.ui_description =
      "Compute a blend factor from the distance to other objects, to mix materials where meshes "
      "meet.\nNote: EEVEE only finds objects visible on screen";
  ntype.nclass = NODE_CLASS_INPUT;
  ntype.declare = file_ns::node_declare;
  ntype.add_ui_poll = object_shader_nodes_poll;
  ntype.draw_buttons = file_ns::node_shader_buts;
  ntype.initfunc = file_ns::node_shader_init;
  ntype.gpu_fn = file_ns::node_shader_gpu;
  ntype.materialx_fn = file_ns::node_shader_materialx;

  bke::node_register_type(ntype);
}

}  // namespace blender
