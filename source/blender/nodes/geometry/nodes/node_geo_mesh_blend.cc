/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup nodes
 *
 * Mesh Blend: computes a 0..1 blend factor based on the distance from the evaluated geometry to
 * a target mesh. Store it as an attribute and read it in a material (Attribute node) to mix the
 * materials of meshes that touch or intersect each other.
 */

#include "BLI_math_base.hh"
#include "BLI_task.hh"

#include "BKE_bvhutils.hh"
#include "BKE_geometry_set.hh"
#include "BKE_mesh.hh"

#include "NOD_rna_define.hh"

#include "UI_interface_layout.hh"
#include "UI_resources.hh"

#include "node_geometry_util.hh"

namespace blender::nodes::node_geo_mesh_blend_cc {

enum class FalloffType : int8_t {
  Linear = 0,
  Smooth = 1,
  Sphere = 2,
  Sharp = 3,
};

static const EnumPropertyItem falloff_type_items[] = {
    {int(FalloffType::Linear), "LINEAR", 0, N_("Linear"), N_("Linear transition")},
    {int(FalloffType::Smooth), "SMOOTH", 0, N_("Smooth"), N_("Smooth (smoothstep) transition")},
    {int(FalloffType::Sphere),
     "SPHERE",
     0,
     N_("Sphere"),
     N_("Rounded transition that stays strong near the contact")},
    {int(FalloffType::Sharp),
     "SHARP",
     0,
     N_("Sharp"),
     N_("Quadratic transition that fades quickly away from the contact")},
    {0, nullptr, 0, nullptr, nullptr},
};

static void node_declare(NodeDeclarationBuilder &b)
{
  b.add_input<decl::Geometry>("Target"_ustr)
      .only_realized_data()
      .supported_type(GeometryComponent::Type::Mesh)
      .description("Mesh to blend with, for example from an Object Info or Collection Info node");
  b.add_input<decl::Float>("Distance"_ustr)
      .default_value(0.1f)
      .min(0.0f)
      .subtype(PROP_DISTANCE)
      .description("Distance from the target at which the blend factor reaches zero");
  b.add_input<decl::Float>("Falloff"_ustr)
      .default_value(1.0f)
      .min(0.0f)
      .max(1.0f)
      .subtype(PROP_FACTOR)
      .description(
          "Part of the distance used for the transition. Zero gives a hard edge, one fades over "
          "the whole distance");
  b.add_input<decl::Menu>("Falloff Type"_ustr)
      .static_items(falloff_type_items)
      .default_value(FalloffType::Smooth)
      .optional_label()
      .description("Shape of the transition curve");
  b.add_input<decl::Bool>("Invert"_ustr)
      .default_value(false)
      .description("Output one far from the target and zero at the contact");
  auto &sample_position = b.add_input<decl::Vector>("Sample Position"_ustr, "Source Position"_ustr)
                              .default_input_type(NODE_DEFAULT_INPUT_POSITION_FIELD)
                              .structure_type(StructureType::Dynamic);

  const std::array<int, 1> dynamic_inputs = {sample_position.index()};
  b.add_output<decl::Float>("Factor"_ustr)
      .subtype(PROP_FACTOR)
      .inferred_structure_type(dynamic_inputs)
      .propagate_references(dynamic_inputs)
      .description("Blend factor, one at the contact with the target and zero beyond the distance");
  b.add_output<decl::Float>("Distance"_ustr)
      .inferred_structure_type(dynamic_inputs)
      .propagate_references(dynamic_inputs)
      .description("Distance to the closest point on the target");
  b.add_output<decl::Vector>("Position"_ustr)
      .inferred_structure_type(dynamic_inputs)
      .propagate_references(dynamic_inputs)
      .description(
          "Closest point on the target, useful to sample the target's attributes for the blend");
}

static float falloff_curve(const float t, const FalloffType type)
{
  /* `t` is zero at the contact and one at the end of the transition. */
  const float x = 1.0f - math::clamp(t, 0.0f, 1.0f);
  switch (type) {
    case FalloffType::Linear:
      return x;
    case FalloffType::Smooth:
      return x * x * (3.0f - 2.0f * x);
    case FalloffType::Sphere:
      return std::sqrt(std::max(0.0f, 1.0f - (1.0f - x) * (1.0f - x)));
    case FalloffType::Sharp:
      return x * x;
  }
  BLI_assert_unreachable();
  return x;
}

static float blend_factor(const float distance,
                          const float blend_distance,
                          const float falloff,
                          const FalloffType type)
{
  if (blend_distance <= 0.0f) {
    return distance <= 0.0f ? 1.0f : 0.0f;
  }
  const float transition = blend_distance * falloff;
  const float inner = blend_distance - transition;
  if (distance <= inner) {
    return 1.0f;
  }
  if (distance >= blend_distance) {
    return 0.0f;
  }
  return falloff_curve((distance - inner) / transition, type);
}

class MeshBlendFunction : public mf::MultiFunction {
 private:
  GeometrySet target_;
  float distance_;
  float falloff_;
  FalloffType falloff_type_;
  bool invert_;

  mutable CacheMutex mutex_;
  mutable bke::BVHTreeFromMesh bvh_ = {};

 public:
  MeshBlendFunction(GeometrySet target,
                    const float distance,
                    const float falloff,
                    const FalloffType falloff_type,
                    const bool invert)
      : target_(std::move(target)),
        distance_(distance),
        falloff_(falloff),
        falloff_type_(falloff_type),
        invert_(invert)
  {
    static const mf::Signature signature = []() {
      mf::Signature signature;
      mf::SignatureBuilder builder{"Mesh Blend", signature};
      builder.single_input<float3>("Source Position");
      builder.single_output<float>("Factor", mf::ParamFlag::SupportsUnusedOutput);
      builder.single_output<float>("Distance", mf::ParamFlag::SupportsUnusedOutput);
      builder.single_output<float3>("Position", mf::ParamFlag::SupportsUnusedOutput);
      return signature;
    }();
    this->set_signature(&signature);
  }

  void prepare_for_execution() const override
  {
    mutex_.ensure([&]() {
      if (const Mesh *mesh = target_.get_mesh()) {
        /* Cached on the mesh runtime, so repeated evaluations reuse the same tree. */
        bvh_ = mesh->bvh_corner_tris();
      }
    });
  }

  void call(const IndexMask &mask, mf::Params params, mf::Context /*context*/) const override
  {
    const VArray<float3> &sample_positions = params.readonly_single_input<float3>(
        0, "Source Position");
    MutableSpan<float> factors = params.uninitialized_single_output_if_required<float>(1,
                                                                                       "Factor");
    MutableSpan<float> distances = params.uninitialized_single_output_if_required<float>(
        2, "Distance");
    MutableSpan<float3> positions = params.uninitialized_single_output_if_required<float3>(
        3, "Position");

    mask.foreach_index([&](const int i) {
      const float3 sample_position = sample_positions[i];
      float distance = FLT_MAX;
      float3 position = sample_position;
      if (bvh_.tree != nullptr) {
        BVHTreeNearest nearest;
        nearest.index = -1;
        nearest.dist_sq = FLT_MAX;
        BLI_bvhtree_find_nearest(bvh_.tree,
                                 sample_position,
                                 &nearest,
                                 bvh_.nearest_callback,
                                 const_cast<bke::BVHTreeFromMesh *>(&bvh_));
        if (nearest.index != -1) {
          distance = std::sqrt(nearest.dist_sq);
          position = nearest.co;
        }
      }

      if (!factors.is_empty()) {
        const float factor = blend_factor(distance, distance_, falloff_, falloff_type_);
        factors[i] = invert_ ? 1.0f - factor : factor;
      }
      if (!distances.is_empty()) {
        distances[i] = distance == FLT_MAX ? 0.0f : distance;
      }
      if (!positions.is_empty()) {
        positions[i] = position;
      }
    });
  }

  ExecutionHints get_execution_hints() const override
  {
    ExecutionHints hints;
    hints.min_grain_size = 512;
    return hints;
  }

  void hash_unique(UniqueHashBytes &hash) const override
  {
    static constexpr int8_t id = 0;
    hash.add(&id);
    hash.add(target_.get_mesh());
    hash.add(distance_);
    hash.add(falloff_);
    hash.add(falloff_type_);
    hash.add(invert_);
  }
};

static void node_geo_exec(GeoNodeExecParams params)
{
  GeometrySet target = params.extract_input<GeometrySet>("Target"_ustr);
  target.ensure_owns_direct_data();

  const float distance = std::max(0.0f, params.extract_input<float>("Distance"_ustr));
  const float falloff = math::clamp(params.extract_input<float>("Falloff"_ustr), 0.0f, 1.0f);
  const FalloffType falloff_type = params.extract_input<FalloffType>("Falloff Type"_ustr);
  const bool invert = params.extract_input<bool>("Invert"_ustr);
  auto sample_position = params.extract_input<bke::SocketValueVariant>("Source Position"_ustr);

  std::string error_message;
  bke::SocketValueVariant factor;
  bke::SocketValueVariant distance_out;
  bke::SocketValueVariant position;
  if (!execute_multi_function_on_value_variant(
          std::make_shared<MeshBlendFunction>(
              std::move(target), distance, falloff, falloff_type, invert),
          {&sample_position},
          {&factor, &distance_out, &position},
          params.user_data(),
          error_message))
  {
    params.set_default_remaining_outputs();
    params.error_message_add(NodeWarningType::Error, std::move(error_message));
    return;
  }

  params.set_output("Factor"_ustr, std::move(factor));
  params.set_output("Distance"_ustr, std::move(distance_out));
  params.set_output("Position"_ustr, std::move(position));
}

static void node_register()
{
  static bke::bNodeType ntype;

  geo_node_type_base(&ntype, "GeometryNodeMeshBlend"_ustr);
  ntype.ui_name = "Mesh Blend";
  ntype.ui_description =
      "Compute a blend factor from the distance to a target mesh, to mix materials where meshes "
      "meet";
  ntype.nclass = NODE_CLASS_GEOMETRY;
  ntype.declare = node_declare;
  ntype.geometry_node_execute = node_geo_exec;
  bke::node_register_type(ntype);
}
NOD_REGISTER_NODE(node_register)

}  // namespace blender::nodes::node_geo_mesh_blend_cc
