/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup web
 */

#include <algorithm>
#include <cfloat>
#include <cmath>

#include "BKE_attribute.hh"
#include "BKE_bvhutils.hh"
#include "BKE_collection.hh"
#include "BKE_curves.hh"
#include "BKE_lib_id.hh"
#include "BKE_material.hh"
#include "BKE_mesh.h"
#include "BKE_mesh.hh"
#include "BKE_node.hh"
#include "BKE_node_legacy_types.hh"
#include "BKE_node_tree_update.hh"
#include "BKE_object.hh"
#include "BKE_report.hh"
#include "BKE_scene.hh"

#include "BLI_disjoint_set.hh"
#include "BLI_kdopbvh.hh"
#include "BLI_kdtree.hh"
#include "BLI_map.hh"
#include "BLI_math_matrix.hh"
#include "BLI_math_vector.hh"
#include "BLI_math_vector_c.hh"
#include "BLI_rand.hh"
#include "BLI_string.hh"
#include "BLI_task.hh"
#include "BLI_time.hh"
#include "BLI_vector.hh"

#include "DEG_depsgraph.hh"
#include "DEG_depsgraph_build.hh"
#include "DEG_depsgraph_query.hh"

#include "DNA_curves_types.h"
#include "DNA_layer_types.h"
#include "DNA_light_types.h"
#include "DNA_material_types.h"
#include "DNA_mesh_types.h"
#include "DNA_node_types.h"
#include "DNA_object_types.h"
#include "DNA_scene_types.h"
#include "DNA_world_types.h"

#include "IMB_imbuf.hh"
#include "IMB_imbuf_types.hh"

#include "RE_bake.h"
#include "RE_engine.h"
#include "RE_pipeline.h"

#include "RNA_access.hh"
#include "RNA_path.hh"

#include "CLG_log.h"

#include "IO_web.hh"
#include "web_bake.hh"
#include "web_lightmap.hh"

#ifdef WITH_OPENIMAGEDENOISE
#  include <OpenImageDenoise/oidn.hpp>
#endif

namespace blender::io::web {

static CLG_LogRef LOG = {"io.web"};

/* -------------------------------------------------------------------- */
/** \name Light groups
 * \{ */

LightGroups::~LightGroups()
{
  for (Group &group : groups) {
    if (group.ibuf) {
      IMB_freeImBuf(group.ibuf);
    }
  }
}

static StringRef membership_name(const LightgroupMembership *membership)
{
  return membership ? StringRef(membership->name) : StringRef();
}

static int group_ensure(Vector<LightGroups::Group> &groups, const StringRef name)
{
  for (const int i : groups.index_range()) {
    if (groups[i].name == name) {
      return i;
    }
  }
  LightGroups::Group group;
  group.name = name;
  groups.append(std::move(group));
  return int(groups.size()) - 1;
}

/** The names lamps without a group of their own go by. */
static StringRef automatic_name(const Object &lamp)
{
  const Light &light = *reinterpret_cast<const Light *>(lamp.data);
  return light.type == LA_SUN ? "Sun" : "Lamps";
}
constexpr const char *ungrouped_name = "Other Lights";

int LightGroups::of_lamp(const Object &lamp) const
{
  StringRef name = automatic_ ? automatic_name(lamp) : membership_name(lamp.lightgroup);
  if (name.is_empty()) {
    name = ungrouped_name;
  }
  for (const int i : groups.index_range()) {
    if (groups[i].name == name) {
      return i;
    }
  }
  return -1;
}

void find_light_groups(const Scene &scene,
                       const ViewLayer &view_layer,
                       Depsgraph *depsgraph,
                       LightGroups &r_groups)
{
  Vector<const Object *> lamps;
  Map<std::string, int> glow_names;
  bool grouped = scene.world && !membership_name(scene.world->lightgroup).is_empty();
  DEGObjectIterSettings settings{};
  settings.depsgraph = depsgraph;
  settings.flags = DEG_ITER_OBJECT_FLAG_LINKED_DIRECTLY | DEG_ITER_OBJECT_FLAG_LINKED_VIA_SET |
                   DEG_ITER_OBJECT_FLAG_VISIBLE | DEG_ITER_OBJECT_FLAG_DUPLI;
  DEG_OBJECT_ITER_BEGIN (&settings, ob_eval) {
    const Object *ob = DEG_get_original(ob_eval);
    const StringRef name = membership_name(ob->lightgroup);
    if (ob->type == OB_LAMP) {
      if (math::is_zero(lamp_shader(*reinterpret_cast<const Light *>(ob->data)).factor)) {
        continue;
      }
      lamps.append_non_duplicates(ob);
      grouped |= !name.is_empty();
    }
    else if (!name.is_empty()) {
      /* A mesh is only put in a light group for its glow. */
      glow_names.lookup_or_add(std::string(name), 0)++;
      grouped = true;
    }
  }
  DEG_OBJECT_ITER_END;

  r_groups.automatic_ = !grouped;
  if (scene.world) {
    const StringRef name = grouped ? membership_name(scene.world->lightgroup) : StringRef("Sky");
    r_groups.world = group_ensure(r_groups.groups, name.is_empty() ? "Sky" : name);
  }
  for (const Object *lamp : lamps) {
    const StringRef name = grouped ? membership_name(lamp->lightgroup) : automatic_name(*lamp);
    group_ensure(r_groups.groups, name.is_empty() ? StringRef(ungrouped_name) : name);
  }
  /* Glowing materials all go with one group: the one most glowing objects are in. */
  std::string glow = grouped ? ungrouped_name : "Lamps";
  int most = 0;
  for (const auto item : glow_names.items()) {
    if (item.value > most) {
      most = item.value;
      glow = item.key;
    }
  }
  r_groups.glow = group_ensure(r_groups.groups, glow);

  for (LightGroups::Group &group : r_groups.groups) {
    for (const ViewLayerLightgroup &mix : view_layer.lightgroups) {
      if (group.name == mix.name && (mix.mix_flag & LIGHTGROUP_MIX_INITIALIZED)) {
        const float gain = (mix.mix_flag & LIGHTGROUP_MIX_MUTE) ?
                               0.0f :
                               mix.mix_value * std::exp2(mix.mix_exposure);
        group.gain = float3(mix.mix_color) * gain;
      }
    }
  }
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Which surfaces get baked
 * \{ */

static const bNodeSocket *input_socket(const bNode &node, const StringRef name)
{
  for (const bNodeSocket &socket : node.inputs) {
    if (socket.name == name || socket.identifier == name) {
      return &socket;
    }
  }
  return nullptr;
}

/** Leaves and other cut-outs on cards: their two sides share vertices, but not light. */
static bool has_cut_outs(const Material *ma)
{
  if (ma == nullptr || ma->nodetree == nullptr) {
    return false;
  }
  for (const bNode &node : ma->nodetree->nodes) {
    if (node.type_legacy == SH_NODE_BSDF_TRANSPARENT) {
      return true;
    }
  }
  return false;
}

/**
 * Metals have no diffuse light to bake, which leaves their reflections black in the page. These are
 * copies of such materials without the metal, for the bake only. Colours stay, so what bounces off
 * them does too.
 */
class MetalFreeMaterials {
  Main *bmain_;
  Vector<Material *> materials_;
  Map<bNodeTree *, bNodeTree *> groups_;

  static bNodeSocket *metallic(bNode &node)
  {
    if (node.type_legacy != SH_NODE_BSDF_PRINCIPLED) {
      return nullptr;
    }
    bNodeSocket *socket = const_cast<bNodeSocket *>(input_socket(node, "Metallic"));
    return socket && (socket->link ||
                      socket->default_value_typed<bNodeSocketValueFloat>()->value > 0.0f) ?
               socket :
               nullptr;
  }

  static bool has_metal(bNodeTree &tree)
  {
    for (bNode &node : tree.nodes) {
      if (metallic(node) || (node.type_legacy == NODE_GROUP && node.id &&
                             has_metal(*reinterpret_cast<bNodeTree *>(node.id))))
      {
        return true;
      }
    }
    return false;
  }

  /** Glossy and Metallic shaders have no metal to switch off: a diffuse one takes their place. */
  void replace_mirrors(bNodeTree &tree)
  {
    Vector<bNode *> mirrors;
    for (bNode &node : tree.nodes) {
      if (is_metal_bsdf(node)) {
        mirrors.append(&node);
      }
    }
    for (bNode *mirror : mirrors) {
      bNode *diffuse = bke::node_add_static_node(nullptr, tree, SH_NODE_BSDF_DIFFUSE);
      bNodeSocket *to = const_cast<bNodeSocket *>(input_socket(*diffuse, "Color"));
      const bNodeSocket *from = input_socket(
          *mirror, mirror->type_legacy == SH_NODE_BSDF_METALLIC ? "Base Color" : "Color");
      if (to == nullptr || from == nullptr) {
        continue;
      }
      copy_v4_v4(to->default_value_typed<bNodeSocketValueRGBA>()->value,
                 from->default_value_typed<bNodeSocketValueRGBA>()->value);
      if (const bNodeLink *link = from->link) {
        bke::node_add_link(tree, *link->fromnode, *link->fromsock, *diffuse, *to);
      }
      Vector<std::pair<bNode *, bNodeSocket *>> users;
      for (bNodeLink &link : tree.links) {
        if (link.fromnode == mirror) {
          users.append({link.tonode, link.tosock});
        }
      }
      for (const auto &[node, socket] : users) {
        bke::node_remove_socket_links(tree, *socket);
        bke::node_add_link(tree,
                           *diffuse,
                           *static_cast<bNodeSocket *>(diffuse->outputs.first()),
                           *node,
                           *socket);
      }
    }
  }

  /** Nothing but a mirror on the surface. */
  static bool is_mirror(const bNodeTree &tree)
  {
    for (const bNode &node : tree.nodes) {
      if (node.type_legacy == SH_NODE_OUTPUT_MATERIAL && (node.flag & NODE_DO_OUTPUT)) {
        Vector<const bNode *> path;
        const bNode *bsdf = find_surface_bsdf(input_socket(node, "Surface"), path);
        /* Inside a node group they stay: those are often shared with other materials. */
        return bsdf && path.is_empty() && is_metal_bsdf(*bsdf);
      }
    }
    return false;
  }

  void remove_metal(bNodeTree &tree)
  {
    for (bNode &node : tree.nodes) {
      if (bNodeSocket *socket = metallic(node)) {
        bke::node_remove_socket_links(tree, *socket);
        socket->default_value_typed<bNodeSocketValueFloat>()->value = 0.0f;
      }
      else if (node.type_legacy == NODE_GROUP && node.id) {
        bNodeTree *group = reinterpret_cast<bNodeTree *>(node.id);
        if (!has_metal(*group)) {
          continue;
        }
        bNodeTree *copy = groups_.lookup_default(group, nullptr);
        if (copy == nullptr) {
          copy = reinterpret_cast<bNodeTree *>(BKE_id_copy(bmain_, &group->id));
          groups_.add(group, copy);
          remove_metal(*copy);
        }
        id_us_min(node.id);
        node.id = &copy->id;
        id_us_plus(node.id);
      }
    }
    BKE_ntree_update_after_single_tree_change(*bmain_, tree);
  }

 public:
  MetalFreeMaterials(Main *bmain) : bmain_(bmain) {}

  Material *get(Material *ma)
  {
    if (ma == nullptr || ma->nodetree == nullptr) {
      return ma;
    }
    const bool mirror = is_mirror(*ma->nodetree);
    if (!mirror && !has_metal(*ma->nodetree)) {
      return ma;
    }
    Material *copy = reinterpret_cast<Material *>(BKE_id_copy(bmain_, &ma->id));
    materials_.append(copy);
    if (mirror) {
      replace_mirrors(*copy->nodetree);
    }
    remove_metal(*copy->nodetree);
    return copy;
  }

  void free()
  {
    for (Material *ma : materials_) {
      BKE_id_delete(bmain_, ma);
    }
    for (bNodeTree *group : groups_.values()) {
      BKE_id_delete(bmain_, group);
    }
    materials_.clear();
    groups_.clear();
  }
};

bool is_see_through(const Material *ma)
{
  if (ma == nullptr || ma->nodetree == nullptr) {
    return false;
  }
  for (const bNode &node : ma->nodetree->nodes) {
    if (node.type_legacy != SH_NODE_OUTPUT_MATERIAL || !(node.flag & NODE_DO_OUTPUT)) {
      continue;
    }
    Vector<const bNode *> path;
    const bNode *bsdf = find_surface_bsdf(input_socket(node, "Surface"), path);
    if (bsdf == nullptr) {
      return false;
    }
    if (ELEM(bsdf->type_legacy, SH_NODE_BSDF_GLASS, SH_NODE_BSDF_REFRACTION, SH_NODE_BSDF_TRANSPARENT))
    {
      return true;
    }
    if (bsdf->type_legacy == SH_NODE_BSDF_PRINCIPLED) {
      const bNodeSocket *transmission = input_socket(*bsdf, "Transmission Weight");
      if (transmission && (transmission->link ||
                           transmission->default_value_typed<bNodeSocketValueFloat>()->value > 0.5f))
      {
        return true;
      }
      const bNodeSocket *alpha = input_socket(*bsdf, "Alpha");
      if (alpha && (alpha->link || alpha->default_value_typed<bNodeSocketValueFloat>()->value < 0.5f))
      {
        return true;
      }
    }
    return false;
  }
  return false;
}

bool is_lit_through(const Material *ma)
{
  const SurfaceMix mix = surface_mix(ma);
  /* Not leaves on cards, which are mostly holes. */
  return mix.translucent_share > 0.25f && mix.transparent_share < 0.35f && !is_see_through(ma);
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Atlas layout
 *
 * Each surface is cut into charts: connected faces that face the same way (one of six axis
 * directions), each projected flat onto its axis plane at its real size. All charts of all
 * surfaces are then packed into rows of one square atlas, at the largest texel density that fits.
 * \{ */

struct Source {
  Object *object; /* Original. */
  const Mesh *mesh; /* Evaluated, in the export depsgraph. */
  float4x4 matrix;
  Vector<Material *> materials;
  /** Per material: glass and the like, which keeps its real-time light. */
  Vector<bool> see_through;
  /** World positions. */
  Array<float3> positions;
  /** Per corner: position on its chart's plane in metres, and the global chart index. */
  Array<float2> plane;
  Array<int> corner_chart;
};

struct Chart {
  /** Texels per metre, against the atlas's own. */
  float scale = 1.0f;
  float2 min = float2(FLT_MAX);
  float2 max = float2(-FLT_MAX);
  /** Lay it out turned by 90 degrees (rows pack better with charts wider than tall). */
  bool turned = false;
  int2 pos = int2(0);

  float2 extent() const
  {
    const float2 e = max - min;
    return turned ? float2(e.y, e.x) : e;
  }
};

/**
 * What someone in the scene can ever see. The eyes wander through the open space around the
 * camera; `blockers` stand in their way without being baked.
 */
class Sight {
  Mesh *all_ = nullptr;
  bke::BVHTreeFromMesh bvh_;
  Vector<float3> eyes_;

  float cast(const float3 &from, const float3 &direction, const float distance) const
  {
    BVHTreeRayHit hit;
    hit.index = -1;
    hit.dist = distance;
    BLI_bvhtree_ray_cast(bvh_.tree,
                         from,
                         direction,
                         0.0f,
                         &hit,
                         bvh_.raycast_callback,
                         const_cast<bke::BVHTreeFromMesh *>(&bvh_));
    return hit.index == -1 ? distance : hit.dist;
  }

 public:
  Sight() = default;
  Sight(const Sight &) = delete;
  Sight &operator=(const Sight &) = delete;
  ~Sight()
  {
    if (all_) {
      bvh_ = {};
      BKE_id_free(nullptr, all_);
    }
  }

  void init(const Span<Source> sources, const Span<Source> blockers, const float3 &camera)
  {
    int verts = 0, tris_num = 0;
    for (const Span<Source> list : {sources, blockers}) {
      for (const Source &src : list) {
        verts += src.mesh->verts_num;
        tris_num += int(src.mesh->corner_tris().size());
      }
    }
    all_ = BKE_mesh_new_nomain(verts, 0, tris_num, tris_num * 3);
    {
      MutableSpan<float3> positions = all_->vert_positions_for_write();
      MutableSpan<int> offsets = all_->face_offsets_for_write();
      MutableSpan<int> corner_verts = all_->corner_verts_for_write();
      int v0 = 0, t0 = 0;
      for (const Span<Source> list : {sources, blockers}) {
        for (const Source &src : list) {
          positions.slice(v0, src.positions.size()).copy_from(src.positions);
          const Span<int> src_verts = src.mesh->corner_verts();
          for (const int3 &tri : src.mesh->corner_tris()) {
            offsets[t0] = t0 * 3;
            for (int k = 0; k < 3; k++) {
              corner_verts[t0 * 3 + k] = v0 + src_verts[tri[k]];
            }
            t0++;
          }
          v0 += int(src.positions.size());
        }
      }
      offsets.last() = tris_num * 3;
    }
    bvh_ = all_->bvh_corner_tris();
    if (bvh_.tree == nullptr) {
      return;
    }

    constexpr int eyes_num = 96;
    constexpr float open_air = 1000.0f;
    RandomNumberGenerator rng(7);
    eyes_ = {camera};
    for (int i = 0; i < eyes_num * 40 && eyes_.size() < eyes_num; i++) {
      const float3 from = eyes_[rng.get_int32(int(eyes_.size()))];
      const float3 direction = rng.get_unit_float3();
      const float free = this->cast(from, direction, open_air);
      /* Out in the open there is no telling how far to go. */
      if (free < open_air && free > 0.3f) {
        eyes_.append(from + direction * free * (0.2f + 0.6f * rng.get_float()));
      }
    }
    if (eyes_.size() < eyes_num / 4) {
      eyes_.clear();
    }
  }

  /** False when there is no telling what is seen: everything counts as seen then. */
  bool is_valid() const
  {
    return !eyes_.is_empty();
  }

  /** Whether another surface goes through a point of a surface, or right beside it. */
  bool at_joint(const float3 &point, const float3 &normal, const float3 &along) const
  {
    constexpr float reach = 0.001f;
    const float3 center = point + normal * 0.002f;
    for (const float3 &direction : {along, math::cross(normal, along)}) {
      if (this->cast(center - direction * reach, direction, 2.0f * reach) < 2.0f * reach) {
        return true;
      }
    }
    return false;
  }

  /** Whether a point of a surface lies right behind another one, which `sees` looks past. */
  bool is_covered(const float3 &point, const float3 &normal) const
  {
    constexpr float start = 0.0001f, lift = 0.002f;
    return this->cast(point + normal * start, normal, lift - start) < lift - start;
  }

  /** \param r_eye: the eye to try first, and the one that saw the point (for the next one). */
  bool sees(const float3 &point, const float3 &normal, int &r_eye) const
  {
    for (const int i : eyes_.index_range()) {
      const int e = int((r_eye + i) % eyes_.size());
      const float3 to_eye = eyes_[e] - point;
      const float distance = math::length(to_eye);
      if (math::dot(to_eye, normal) > 0.0f &&
          this->cast(point, to_eye / distance, distance) >= distance)
      {
        r_eye = e;
        return true;
      }
    }
    return false;
  }
};

/**
 * Which faces can be seen. Large parts of a model (floor under and around the house, insides of
 * cabinets) never are, and would take most of the atlas.
 * \param r_itself: Without the neighbours of what can be seen, which count as seen too.
 */
static Array<Array<bool>> find_seen_faces(const Span<Source> sources,
                                          const Sight &sight,
                                          Array<Array<bool>> &r_itself)
{
  Array<Array<bool>> seen(sources.size());
  for (const int s : sources.index_range()) {
    seen[s] = Array<bool>(sources[s].mesh->faces_num, true);
  }
  r_itself = seen;
  if (!sight.is_valid()) {
    return seen;
  }

  for (const int s : sources.index_range()) {
    const Source &src = sources[s];
    const OffsetIndices faces = src.mesh->faces();
    const Span<int> corner_verts = src.mesh->corner_verts();
    const Span<int> corner_edges = src.mesh->corner_edges();
    const bool mirrored = math::is_negative(src.matrix);
    threading::parallel_for(faces.index_range(), 64, [&](const IndexRange range) {
      for (const int f : range) {
        const Span<int> verts = corner_verts.slice(faces[f]);
        const float3 normal = bke::mesh::face_normal_calc(src.positions, verts) *
                              (mirrored ? -1.0f : 1.0f);
        const float3 center = bke::mesh::face_center_calc(src.positions, verts);
        int eye = 0;
        const auto visible = [&](const float3 &point) { return sight.sees(point, normal, eye); };
        const float3 lift = normal * 0.002f;
        bool any = visible(center + lift);
        /* Points along the outline, and halfway in on large faces. */
        for (const int i : verts.index_range()) {
          if (any || i >= 16) {
            break;
          }
          const float3 &corner = src.positions[verts[i]];
          any = visible(math::interpolate(center, corner, 0.95f) + lift) ||
                visible(math::interpolate(center, corner, 0.5f) + lift);
        }
        seen[s][f] = any;
      }
    });
    r_itself[s] = seen[s];
    /* Their neighbours too: a border between sharp and coarse belongs out of sight. */
    Array<bool> edge_seen(src.mesh->edges_num, false);
    for (const int f : faces.index_range()) {
      if (seen[s][f]) {
        for (const int corner : faces[f]) {
          edge_seen[corner_edges[corner]] = true;
        }
      }
    }
    for (const int f : faces.index_range()) {
      for (const int corner : faces[f]) {
        seen[s][f] |= edge_seen[corner_edges[corner]];
      }
    }
  }
  return seen;
}

static void make_charts(Source &src,
                        const Span<bool> seen,
                        const Span<bool> in_sight,
                        Vector<Chart> &charts)
{
  const Mesh &mesh = *src.mesh;
  const OffsetIndices faces = mesh.faces();
  const Span<int> corner_verts = mesh.corner_verts();
  const Span<int> corner_edges = mesh.corner_edges();

  /* The axis direction each face is closest to: 0..5 for +X, -X, +Y, -Y, +Z, -Z. */
  Array<int8_t> face_dir(faces.size());
  for (const int f : faces.index_range()) {
    const float3 n = bke::mesh::face_normal_calc(src.positions, corner_verts.slice(faces[f]));
    const float3 a = math::abs(n);
    const int axis = (a.x >= a.y && a.x >= a.z) ? 0 : (a.y >= a.z ? 1 : 2);
    face_dir[f] = int8_t(axis * 2 + (n[axis] < 0.0f ? 1 : 0));
  }

  /* Slanted faces (bevels, chamfers) join the direction of a large neighbour that they still
   * face: a thin strip of their own wastes atlas rows and bakes dark at its edges. */
  {
    Array<float3> normal(faces.size());
    Array<float> area(faces.size());
    Array<float> thickness(faces.size());
    /** Along the longest edge. */
    Array<float3> along(faces.size(), float3(0.0f));
    for (const int f : faces.index_range()) {
      const Span<int> verts = corner_verts.slice(faces[f]);
      normal[f] = bke::mesh::face_normal_calc(src.positions, verts);
      area[f] = bke::mesh::face_area_calc(src.positions, verts);
      float longest = 1e-6f;
      for (const int i : verts.index_range()) {
        const float3 edge = src.positions[verts[(i + 1) % verts.size()]] - src.positions[verts[i]];
        const float length = math::length(edge);
        if (length > longest) {
          longest = length;
          along[f] = edge / length;
        }
      }
      thickness[f] = area[f] / longest;
    }
    Array<Vector<int, 4>> edge_faces(mesh.edges_num);
    for (const int f : faces.index_range()) {
      for (const int corner : faces[f]) {
        edge_faces[corner_edges[corner]].append(f);
      }
    }
    const auto dir_vector = [](const int dir) {
      float3 v(0.0f);
      v[dir / 2] = (dir & 1) ? -1.0f : 1.0f;
      return v;
    };
    for (int pass = 0; pass < 4; pass++) {
      bool changed = false;
      for (const int f : faces.index_range()) {
        /* Strips under 1.5 cm wide (board sides, edges) take their neighbour's texels. */
        const bool thin = thickness[f] < 0.015f;
        const float3 a = math::abs(normal[f]);
        if (!thin && std::max({a.x, a.y, a.z}) > 0.95f) {
          continue;
        }
        float best_area = area[f];
        int best_dir = -1;
        for (const int corner : faces[f]) {
          for (const int g : edge_faces[corner_edges[corner]]) {
            if (g == f || face_dir[g] == face_dir[f] || area[g] <= best_area || seen[g] != seen[f])
            {
              continue;
            }
            /* Not a face out of sight: the back of a cornice, say, with daylight behind it. */
            if (thin && in_sight[f] && !in_sight[g]) {
              continue;
            }
            /* Not the face at the end of a strip: seen from there its whole length is one texel,
             * lit like that end (inside a wall, say). */
            if (thin && std::abs(math::dot(along[f], dir_vector(face_dir[g]))) > 0.5f) {
              continue;
            }
            if (math::dot(normal[f], dir_vector(face_dir[g])) > (thin ? -0.05f : 0.35f)) {
              best_area = area[g];
              best_dir = face_dir[g];
            }
          }
        }
        if (best_dir != -1) {
          face_dir[f] = int8_t(best_dir);
          area[f] = best_area;
          changed = true;
        }
      }
      if (!changed) {
        break;
      }
    }
  }

  /* Faces sharing an edge and a direction form one chart. */
  DisjointSet<int> sets(faces.size());
  Array<int> edge_face(mesh.edges_num, -1);
  for (const int f : faces.index_range()) {
    for (const int corner : faces[f]) {
      const int edge = corner_edges[corner];
      if (edge_face[edge] == -1) {
        edge_face[edge] = f;
      }
      else if (face_dir[edge_face[edge]] == face_dir[f] && seen[edge_face[edge]] == seen[f]) {
        sets.join(edge_face[edge], f);
      }
    }
  }

  /* Separate pieces lying in one plane next to each other (floor boards, tiles) share a chart. */
  {
    struct Group {
      int face;
      float2 min, max;
    };
    Map<int, Array<float2>> boxes;
    for (const int f : faces.index_range()) {
      const int dir = face_dir[f];
      const int axis = dir / 2;
      const float flip = (dir & 1) ? -1.0f : 1.0f;
      Array<float2> &box = boxes.lookup_or_add_cb(sets.find_root(f), [&]() {
        return Array<float2>({float2(FLT_MAX), float2(-FLT_MAX), float2(0.0f)});
      });
      for (const int corner : faces[f]) {
        const float3 &p = src.positions[corner_verts[corner]];
        const float2 q(p[(axis + 1) % 3] * flip, p[(axis + 2) % 3]);
        box[0] = math::min(box[0], q);
        box[1] = math::max(box[1], q);
        box[2] += float2(p[axis], 1.0f);
      }
    }
    Map<std::pair<int, int>, Vector<Group>> planes;
    for (const int f : faces.index_range()) {
      const int root = sets.find_root(f);
      if (root != f) {
        continue;
      }
      const Array<float2> &box = boxes.lookup(root);
      const float3 n = math::abs(
          bke::mesh::face_normal_calc(src.positions, corner_verts.slice(faces[f])));
      if (std::max({n.x, n.y, n.z}) < 0.95f) {
        continue;
      }
      const int level = int(std::round(box[2].x / box[2].y * 200.0f));
      Vector<Group> &groups = planes.lookup_or_add_default(
          {face_dir[f] + (seen[f] ? 0 : 6), level});
      const float gap = 0.05f;
      bool merged = false;
      for (Group &g : groups) {
        if (box[0].x - gap <= g.max.x && g.min.x - gap <= box[1].x && box[0].y - gap <= g.max.y &&
            g.min.y - gap <= box[1].y)
        {
          sets.join(g.face, f);
          g.min = math::min(g.min, box[0]);
          g.max = math::max(g.max, box[1]);
          merged = true;
          break;
        }
      }
      if (!merged) {
        groups.append({f, box[0], box[1]});
      }
    }
    /* Groups that grew until they touch are one as well. */
    for (Vector<Group> &groups : planes.values()) {
      const float gap = 0.05f;
      for (bool changed = true; changed;) {
        changed = false;
        for (int64_t i = 0; i < groups.size(); i++) {
          for (int64_t j = groups.size() - 1; j > i; j--) {
            Group &a = groups[i];
            const Group &b = groups[j];
            if (b.min.x - gap <= a.max.x && a.min.x - gap <= b.max.x &&
                b.min.y - gap <= a.max.y && a.min.y - gap <= b.max.y)
            {
              sets.join(a.face, b.face);
              a.min = math::min(a.min, b.min);
              a.max = math::max(a.max, b.max);
              groups.remove_and_reorder(j);
              changed = true;
            }
          }
        }
      }
    }
  }

  /* Plane coordinates, then the faces of each chart. */
  src.plane.reinitialize(mesh.corners_num);
  src.corner_chart.reinitialize(mesh.corners_num);
  Array<float> face_area(faces.size());
  Array<float2> face_center(faces.size());
  Map<int, Vector<int>> chart_faces;
  for (const int f : faces.index_range()) {
    const int dir = face_dir[f];
    const int axis = dir / 2;
    const float flip = (dir & 1) ? -1.0f : 1.0f;
    float2 center(0.0f);
    for (const int corner : faces[f]) {
      const float3 &p = src.positions[corner_verts[corner]];
      src.plane[corner] = float2(p[(axis + 1) % 3] * flip, p[(axis + 2) % 3]);
      center += src.plane[corner];
    }
    face_center[f] = center / float(faces[f].size());
    face_area[f] = bke::mesh::face_area_calc(src.positions, corner_verts.slice(faces[f]));
    chart_faces.lookup_or_add_default(sets.find_root(f)).append(f);
  }

  /* A chart filling little of its box (a ring of skirting around a room) is cut in two across
   * its longer side until it fills enough, so it doesn't take a room's worth of texels. */
  const auto add_chart = [&](const Span<int> chart_face_list) {
    const int chart = int(charts.size());
    charts.append({});
    for (const int f : chart_face_list) {
      for (const int corner : faces[f]) {
        src.corner_chart[corner] = chart;
        charts[chart].min = math::min(charts[chart].min, src.plane[corner]);
        charts[chart].max = math::max(charts[chart].max, src.plane[corner]);
      }
    }
    /* What nobody sees gets few texels. Narrow pieces (door rails, trims) get more: they are
     * little surface, and too few texels across are all noise. */
    const float2 e = charts[chart].max - charts[chart].min;
    if (!seen[chart_face_list.first()]) {
      charts[chart].scale = 0.25f;
    }
    else if (math::reduce_min(e) < 0.12f && math::reduce_max(e) < 5.0f) {
      charts[chart].scale = 2.0f;
    }
  };
  for (Vector<int> &list : chart_faces.values()) {
    Vector<Vector<int>> stack;
    stack.append(std::move(list));
    while (!stack.is_empty()) {
      Vector<int> part = stack.pop_last();
      float2 min(FLT_MAX), max(-FLT_MAX);
      double area = 0.0;
      for (const int f : part) {
        for (const int corner : faces[f]) {
          min = math::min(min, src.plane[corner]);
          max = math::max(max, src.plane[corner]);
        }
        area += face_area[f];
      }
      const float2 e = max - min;
      const double box = double(std::max(e.x, 0.01f)) * double(std::max(e.y, 0.01f));
      if (part.size() == 1 || area >= 0.35 * box) {
        add_chart(part);
        continue;
      }
      const int k = e.x >= e.y ? 0 : 1;
      const float cut = (min[k] + max[k]) * 0.5f;
      Vector<int> a, b;
      for (const int f : part) {
        (face_center[f][k] < cut ? a : b).append(f);
      }
      if (a.is_empty() || b.is_empty()) {
        add_chart(part);
        continue;
      }
      stack.append(std::move(a));
      stack.append(std::move(b));
    }
  }
}

static int2 chart_cells(const Chart &chart, const float density, const int pad)
{
  const float2 e = chart.extent() * (density * chart.scale);
  return int2(int(std::ceil(e.x)) + 1 + pad * 2, int(std::ceil(e.y)) + 1 + pad * 2);
}

/**
 * Where a point of a chart sits in its cells, in texels. Texels are baked at their centres, so a
 * chart narrower than one (the top of a skirting board) is widened to a whole texel: else it can
 * lie between two centres, get no light of its own and show that of the chart next to it.
 */
static float2 chart_texel(const Chart &chart, const float2 plane, const float density)
{
  float2 p = plane - chart.min;
  if (chart.turned) {
    p = float2(p.y, p.x);
  }
  const float2 extent = chart.extent();
  float2 r;
  for (const int axis : IndexRange(2)) {
    const float texels = extent[axis] * density * chart.scale;
    if (texels >= 1.0f) {
      r[axis] = 0.5f + p[axis] * density * chart.scale;
    }
    else {
      r[axis] = extent[axis] > 1e-9f ? p[axis] / extent[axis] : 0.5f;
    }
  }
  return r;
}

/** Rows, tallest charts first. \return False when they don't fit. */
static bool pack_rows(MutableSpan<Chart> charts,
                      const Span<int> order,
                      const float density,
                      const int size,
                      const int pad)
{
  int x = 0, y = 0, row = 0;
  for (const int i : order) {
    const int2 cells = chart_cells(charts[i], density, pad);
    if (cells.x > size) {
      return false;
    }
    if (x + cells.x > size) {
      x = 0;
      y += row;
      row = 0;
    }
    if (y + cells.y > size) {
      return false;
    }
    charts[i].pos = int2(x, y);
    x += cells.x;
    row = std::max(row, cells.y);
  }
  return true;
}

/** \return Texels per metre, or 0 when the charts can't fit at all. */
static float pack_atlas(MutableSpan<Chart> charts, const int size, const int pad)
{
  double area = 0.0;
  for (Chart &chart : charts) {
    const float2 e = chart.max - chart.min;
    chart.turned = e.y > e.x;
    area += double(std::max(e.x, 1e-4f)) * double(std::max(e.y, 1e-4f)) * chart.scale * chart.scale;
  }
  Array<int> order(charts.size());
  for (const int i : order.index_range()) {
    order[i] = i;
  }
  std::sort(order.begin(), order.end(), [&](const int a, const int b) {
    return charts[a].extent().y * charts[a].scale > charts[b].extent().y * charts[b].scale;
  });

  /* Perfect packing is the upper bound; search down from it. */
  float hi = float(std::sqrt(double(size) * double(size) / std::max(area, 1e-6)));
  float lo = 0.0f;
  for (int iter = 0; iter < 30; iter++) {
    const float mid = (lo + hi) * 0.5f;
    if (pack_rows(charts, order, mid, size, pad)) {
      lo = mid;
    }
    else {
      hi = mid;
    }
  }
  if (lo <= 0.0f || !pack_rows(charts, order, lo, size, pad)) {
    return 0.0f;
  }
  return lo;
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Baking
 * \{ */

static bool rna_int(PointerRNA &owner, const char *path, int *r_get, const int *set)
{
  PointerRNA ptr;
  PropertyRNA *prop;
  if (!RNA_path_resolve_property(&owner, path, &ptr, &prop)) {
    return false;
  }
  if (r_get) {
    *r_get = RNA_property_int_get(&ptr, prop);
  }
  if (set) {
    RNA_property_int_set(&ptr, prop, *set);
  }
  return true;
}

static bool rna_bool(PointerRNA &owner, const char *path, bool *r_get, const bool *set)
{
  PointerRNA ptr;
  PropertyRNA *prop;
  if (!RNA_path_resolve_property(&owner, path, &ptr, &prop)) {
    return false;
  }
  if (r_get) {
    *r_get = RNA_property_boolean_get(&ptr, prop);
  }
  if (set) {
    RNA_property_boolean_set(&ptr, prop, *set);
  }
  return true;
}

/** A spot on a prop's outside where Cycles measures the light. */
struct ProbePoint {
  float3 position;
  float3 normal;
};
/** Points per prop, and the width of the image they are baked in. */
constexpr int probe_points = 64;
constexpr int probe_width = 256;

/** The longest hair, root to tip in world space, on each object that has fur. */
static Map<const Object *, float> find_fur(DEGObjectIterSettings &settings)
{
  Map<const Object *, float> fur;
  DEG_OBJECT_ITER_BEGIN (&settings, ob_eval) {
    const Object *ob = DEG_get_original(ob_eval);
    if (ob->type != OB_CURVES || ob->data == nullptr) {
      continue;
    }
    const Curves &curves_id = *reinterpret_cast<const Curves *>(ob->data);
    if (curves_id.surface == nullptr) {
      continue;
    }
    const bke::CurvesGeometry &curves = curves_id.geometry.wrap();
    const Span<float3> positions = curves.positions();
    const OffsetIndices points_by_curve = curves.points_by_curve();
    const float4x4 &matrix = ob_eval->object_to_world();
    float longest = 0.0f;
    for (const int i : curves.curves_range()) {
      const IndexRange points = points_by_curve[i];
      if (points.size() > 1) {
        longest = std::max(longest,
                           math::distance(math::transform_point(matrix, positions[points.first()]),
                                          math::transform_point(matrix, positions[points.last()])));
      }
    }
    float &length = fur.lookup_or_add(curves_id.surface, 0.0f);
    length = std::max(length, longest);
  }
  DEG_OBJECT_ITER_END;
  return fur;
}

/**
 * Spread points over the outside of a mesh: what rays from all around hit first, so nothing from
 * the inside of cabinets, bottles and cushions. Always gives `probe_points` points, or none.
 * \param lift: How far above the surface to measure: over the tips of its fur.
 * \param only_slots: Skip faces of other material slots than these.
 */
static void find_probe_points(const Mesh &mesh,
                              const float4x4 &matrix,
                              const float lift,
                              Vector<ProbePoint> &r_points,
                              const Span<bool> only_slots = {})
{
  if (std::abs(math::determinant(float3x3(matrix))) < 1e-18f) {
    return;
  }
  const Span<int> tri_faces = mesh.corner_tri_faces();
  const VArraySpan<int> face_material = *mesh.attributes().lookup_or_default<int>(
      "material_index", bke::AttrDomain::Face, 0);
  const auto is_wanted = [&](const int face) {
    return only_slots.is_empty() ||
           only_slots[std::clamp(face_material[face], 0, int(only_slots.size()) - 1)];
  };
  /* Aim at the part that counts: a bulb can be tiny in its lamp. */
  float3 min(FLT_MAX), max(-FLT_MAX);
  const Span<float3> positions = mesh.vert_positions();
  if (only_slots.is_empty()) {
    for (const float3 &co : positions) {
      math::min_max(math::transform_point(matrix, co), min, max);
    }
  }
  else {
    const OffsetIndices faces = mesh.faces();
    for (const int face : faces.index_range()) {
      if (is_wanted(face)) {
        for (const int vert : mesh.corner_verts().slice(faces[face])) {
          math::min_max(math::transform_point(matrix, positions[vert]), min, max);
        }
      }
    }
    if (min.x > max.x) {
      return;
    }
  }
  const float3 center = math::midpoint(min, max), half = (max - min) * 0.5f;
  const float radius = math::length(half) * 1.01f + 1e-4f;
  const float4x4 inverse = math::invert(matrix);
  const float3x3 normal_matrix = math::transpose(float3x3(inverse));
  bke::BVHTreeFromMesh bvh = mesh.bvh_corner_tris();
  if (bvh.tree == nullptr) {
    return;
  }
  const auto halton = [](int i, const int base) {
    float f = 1.0f, r = 0.0f;
    for (; i > 0; i /= base) {
      f /= float(base);
      r += f * float(i % base);
    }
    return r;
  };
  Vector<ProbePoint> points;
  const int tries = probe_points * (only_slots.is_empty() ? 16 : 64);
  for (int i = 1; i <= tries && points.size() < probe_points; i++) {
    const float z = 1.0f - 2.0f * halton(i, 2), turn = float(2.0 * M_PI) * halton(i, 3);
    const float ring = std::sqrt(std::max(1.0f - z * z, 0.0f));
    const float3 origin = center +
                          radius * float3(ring * std::cos(turn), ring * std::sin(turn), z);
    const float3 target = center + half * (2.0f * float3(halton(i, 5), halton(i, 7), halton(i, 11)) -
                                           float3(1.0f));
    const float3 direction = math::normalize(target - origin);
    const float3 local_origin = math::transform_point(inverse, origin);
    const float3 local_direction = math::normalize(
        math::transform_direction(inverse, direction));
    BVHTreeRayHit hit;
    hit.index = -1;
    hit.dist = FLT_MAX;
    BLI_bvhtree_ray_cast(
        bvh.tree, local_origin, local_direction, 0.0f, &hit, bvh.raycast_callback, &bvh);
    if (hit.index == -1) {
      continue;
    }
    if (!is_wanted(tri_faces[hit.index])) {
      continue;
    }
    float3 normal = math::normalize(normal_matrix * float3(hit.no));
    if (math::dot(normal, direction) > 0.0f) {
      normal = -normal;
    }
    points.append({math::transform_point(matrix, float3(hit.co)) + normal * lift, normal});
  }
  if (points.is_empty()) {
    return;
  }
  /* Thin things are missed by most rays; use what hit again. */
  for (int i = 0; points.size() < probe_points; i++) {
    const ProbePoint again = points[i];
    points.append(again);
  }
  r_points.extend(points);
}

/** An object that gets its light measured all over. */
struct DenseObject {
  const Object *object;
  const Mesh *mesh;
  float4x4 matrix;
  Array<float3> positions;
  double area;
  /** Per material slot, see #SurfaceLight::front. */
  Array<float> front;
  Array<float3> back;
  /** Its faces point away from the camera. */
  bool turned = false;
};

/** Points spread evenly over the triangles of a mesh. */
static void find_surface_points(const DenseObject &dense, const float spacing, SurfaceLight &r_light)
{
  const Span<int> corner_verts = dense.mesh->corner_verts();
  const Span<float3> corner_normals = dense.mesh->corner_normals();
  const float3x3 normal_matrix = math::transpose(math::invert(float3x3(dense.matrix)));
  RandomNumberGenerator rng(11);
  const float share = 1.0f / (spacing * spacing);
  float due = rng.get_float();
  const Span<int> tri_faces = dense.mesh->corner_tri_faces();
  const VArraySpan<int> face_material = *dense.mesh->attributes().lookup_or_default<int>(
      "material_index", bke::AttrDomain::Face, 0);
  for (const int t : dense.mesh->corner_tris().index_range()) {
    const int3 &tri = dense.mesh->corner_tris()[t];
    const float3 &p0 = dense.positions[corner_verts[tri[0]]];
    const float3 &p1 = dense.positions[corner_verts[tri[1]]];
    const float3 &p2 = dense.positions[corner_verts[tri[2]]];
    const float3 cross = math::cross(p1 - p0, p2 - p0);
    due += math::length(cross) * 0.5f * share;
    for (; due >= 1.0f; due -= 1.0f) {
      float3 w = rng.get_barycentric_coordinates();
      const float3 normal = math::normalize(
          normal_matrix * (corner_normals[tri[0]] * w.x + corner_normals[tri[1]] * w.y +
                           corner_normals[tri[2]] * w.z));
      if (math::is_zero(normal)) {
        continue;
      }
      r_light.positions.append(p0 * w.x + p1 * w.y + p2 * w.z);
      r_light.normals.append(normal);
      if (!dense.back.is_empty()) {
        const int slot = std::clamp(face_material[tri_faces[t]], 0, int(dense.back.size()) - 1);
        r_light.front.append(dense.front[slot]);
        r_light.back.append(dense.back[slot]);
      }
    }
  }
}

/** Single points that caught far too much light would show as bright dots. */
static void limit_outliers(SurfaceLight &light)
{
  const int64_t num = light.positions.size();
  if (num == 0) {
    return;
  }
  KDTree<float3> *tree = kdtree_new<float3>(uint(num));
  for (const int64_t i : light.positions.index_range()) {
    kdtree_insert(tree, int(i), light.positions[i]);
  }
  kdtree_balance(tree);
  const auto level = [](const float3 &v) { return math::reduce_add(v); };
  const int64_t groups = light.values.size() / num;
  const Array<float3> before = light.values;
  threading::parallel_for(IndexRange(num), 512, [&](const IndexRange range) {
    constexpr int around = 32;
    KDTreeNearest<float3> nearest[around];
    for (const int64_t i : range) {
      const int found = kdtree_find_nearest_n(tree, light.positions[i], nearest, around);
      for (int64_t g = 0; g < groups; g++) {
        float levels[around];
        int n = 0;
        for (int k = 0; k < found; k++) {
          /* Not those on a layer just in front or behind, which may well be in the dark. */
          const float3 way = light.positions[nearest[k].index] - light.positions[i];
          if (math::dot(light.normals[nearest[k].index], light.normals[i]) > 0.5f &&
              std::abs(math::dot(way, light.normals[i])) < light.spacing * 0.3f)
          {
            levels[n++] = level(before[g * num + nearest[k].index]);
          }
        }
        if (n < 4) {
          continue;
        }
        std::nth_element(levels, levels + n / 2, levels + n);
        const float most = levels[n / 2] * 3.0f, own = level(before[g * num + i]);
        if (own > most) {
          light.values[g * num + i] *= most / own;
        }
      }
    }
  });
  kdtree_free(tree);
}

/**
 * The denoiser needs images, so the points get their own: each becomes the average of those around
 * it that differ by no more than the noise there. The noise is what a slope can't explain, so where
 * the light is clean, shadows stay as sharp as they are.
 */
static void smooth_noise(SurfaceLight &light)
{
  const int64_t num = light.positions.size();
  if (num == 0) {
    return;
  }
  KDTree<float3> *tree = kdtree_new<float3>(uint(num));
  for (const int64_t i : light.positions.index_range()) {
    kdtree_insert(tree, int(i), light.positions[i]);
  }
  kdtree_balance(tree);
  const int64_t groups = light.values.size() / num;
  const Array<float3> before = light.values;
  Array<float> stops(before.size());
  for (const int64_t i : stops.index_range()) {
    stops[i] = std::log(math::reduce_add(before[i]) + 1e-4f);
  }
  threading::parallel_for(IndexRange(num), 512, [&](const IndexRange range) {
    constexpr int around = 48;
    KDTreeNearest<float3> nearest[around];
    for (const int64_t i : range) {
      const float3 &normal = light.normals[i];
      const float3 side = math::normalize(math::orthogonal(normal));
      const float3 up = math::cross(normal, side);
      int same[around], n = 0;
      float2 at[around];
      const int found = kdtree_find_nearest_n(tree, light.positions[i], nearest, around);
      for (int k = 0; k < found; k++) {
        const int other = nearest[k].index;
        const float3 way = light.positions[other] - light.positions[i];
        if (nearest[k].dist < light.spacing * 3.5f && math::dot(light.normals[other], normal) > 0.9f &&
            std::abs(math::dot(way, normal)) < light.spacing * 0.3f)
        {
          at[n] = float2(math::dot(way, side), math::dot(way, up)) / light.spacing;
          same[n++] = other;
        }
      }
      if (n < 8) {
        continue;
      }
      float3x3 square = float3x3::zero();
      for (int k = 0; k < n; k++) {
        const float3 row(1.0f, at[k].x, at[k].y);
        for (int a = 0; a < 3; a++) {
          for (int b = 0; b < 3; b++) {
            square[a][b] += row[a] * row[b];
          }
        }
      }
      for (int a = 0; a < 3; a++) {
        square[a][a] += 1e-3f * float(n);
      }
      const float3x3 inverse = math::invert(square);
      for (int64_t g = 0; g < groups; g++) {
        const Span<float> level = stops.as_span().slice(g * num, num);
        float3 sums(0.0f);
        for (int k = 0; k < n; k++) {
          sums += float3(1.0f, at[k].x, at[k].y) * level[same[k]];
        }
        const float3 slope = inverse * sums;
        float noise = 0.0f;
        for (int k = 0; k < n; k++) {
          const float off = level[same[k]] - math::dot(slope, float3(1.0f, at[k].x, at[k].y));
          noise += off * off;
        }
        noise = std::sqrt(noise / float(n - 3)) * 2.0f + 1e-3f;
        float3 sum(0.0f);
        float weights = 0.0f;
        for (int k = 0; k < n; k++) {
          const float off = (level[same[k]] - level[i]) / noise;
          const float weight = std::exp(-0.5f * off * off);
          sum += before[g * num + same[k]] * weight;
          weights += weight;
        }
        light.values[g * num + i] = sum / weights;
      }
    }
  });
  kdtree_free(tree);
}

Array<float3> SurfaceLight::sample(const Span<float3> at, const Span<float3> at_normals) const
{
  const int64_t num = positions.size(), groups = num ? values.size() / num : 0;
  Array<float3> result(at.size() * groups, float3(0.0f));
  if (num == 0) {
    return result;
  }
  KDTree<float3> *tree = kdtree_new<float3>(uint(num));
  for (const int64_t i : positions.index_range()) {
    kdtree_insert(tree, int(i), positions[i]);
  }
  kdtree_balance(tree);
  threading::parallel_for(at.index_range(), 512, [&](const IndexRange range) {
    constexpr int around = 64;
    KDTreeNearest<float3> nearest[around];
    for (const int64_t i : range) {
      const int found = kdtree_find_nearest_n(tree, at[i], nearest, around);
      if (found == 0) {
        continue;
      }
      const float reach = std::max(spacing * 1.3f, nearest[0].dist);
      float weights = 0.0f;
      for (int k = 0; k < found; k++) {
        const int other = nearest[k].index;
        const float far = nearest[k].dist / reach;
        /* The other side of a cushion or a fold has a light of its own. */
        const float facing = std::max(math::dot(at_normals[i], normals[other]), 0.0f);
        /* So has a layer just in front or behind: a clock's dial, its glass and its back. */
        const float apart = math::dot(positions[other] - at[i], at_normals[i]) / (spacing * 0.2f);
        const float layer = std::exp(-0.5f * apart * apart);
        const float weight = std::exp(-0.5f * far * far) *
                             (facing * facing * facing * layer + 1e-4f);
        weights += weight;
        for (int64_t g = 0; g < groups; g++) {
          result[g * at.size() + i] += values[g * num + other] * weight;
        }
      }
      for (int64_t g = 0; g < groups; g++) {
        result[g * at.size() + i] /= std::max(weights, 1e-20f);
      }
    }
  });
  kdtree_free(tree);
  return result;
}

/** The mean light and its change with the normal that fit the measured points best. */
static Array<float3> fit_probe(const Span<ProbePoint> points, const Span<float3> values)
{
  float4x4 square = float4x4::zero();
  float4 sums[3] = {float4(0.0f), float4(0.0f), float4(0.0f)};
  for (const int i : points.index_range()) {
    const float4 row(1.0f, points[i].normal.x, points[i].normal.y, points[i].normal.z);
    for (int a = 0; a < 4; a++) {
      for (int b = 0; b < 4; b++) {
        square[a][b] += row[a] * row[b];
      }
      for (int k = 0; k < 3; k++) {
        sums[k][a] += row[a] * values[i][k];
      }
    }
  }
  /* Directions no point faces stay at the mean. */
  for (int a = 1; a < 4; a++) {
    square[a][a] += 0.05f * float(points.size());
  }
  const float4x4 inverse = math::invert(square);
  Array<float3> fit(4);
  for (int k = 0; k < 3; k++) {
    const float4 x = inverse * sums[k];
    for (int a = 0; a < 4; a++) {
      fit[a][k] = x[a];
    }
  }
  return fit;
}

/** Whether bumps from an image shape the light on a material. */
static bool has_relief(const Material *ma)
{
  if (ma == nullptr || ma->nodetree == nullptr) {
    return false;
  }
  for (const bNode &node : ma->nodetree->nodes) {
    if (node.type_legacy == SH_NODE_OUTPUT_MATERIAL && (node.flag & NODE_DO_OUTPUT)) {
      Vector<const bNode *> path;
      const bNode *bsdf = find_surface_bsdf(input_socket(node, "Surface"), path);
      const bNodeSocket *normal = bsdf ? input_socket(*bsdf, "Normal") : nullptr;
      return normal && normal->link;
    }
  }
  return false;
}

/** Places on a baked object with bumps where the light is measured, and the ways to turn there. */
constexpr int relief_places = 48;
constexpr int relief_turns = 5;

/**
 * At each place the light is measured straight on and tilted to four sides, which tells how bumps
 * catch it. Always adds `relief_places * relief_turns` points, or none.
 */
static bool find_relief_points(const Source &src,
                               const Span<bool> visible,
                               Vector<ProbePoint> &r_points)
{
  const Mesh &mesh = *src.mesh;
  const Span<int> corner_verts = mesh.corner_verts();
  const Span<int3> tris = mesh.corner_tris();
  const Span<int> tri_faces = mesh.corner_tri_faces();
  const VArraySpan<int> face_material = *mesh.attributes().lookup_or_default<int>(
      "material_index", bke::AttrDomain::Face, 0);
  Array<bool> wanted(src.materials.size());
  for (const int i : wanted.index_range()) {
    wanted[i] = !src.see_through[i] && has_relief(src.materials[i]);
  }
  Array<double> sums(tris.size());
  double area = 0.0;
  for (const int t : tris.index_range()) {
    const int face = tri_faces[t];
    const int slot = std::clamp(face_material[face], 0, int(wanted.size()) - 1);
    if (wanted[slot] && (visible.is_empty() || visible[face])) {
      const float3 &p0 = src.positions[corner_verts[tris[t][0]]];
      area += 0.5 * math::length(math::cross(src.positions[corner_verts[tris[t][1]]] - p0,
                                             src.positions[corner_verts[tris[t][2]]] - p0));
    }
    sums[t] = area;
  }
  if (area <= 0.0) {
    return false;
  }
  const Span<float3> corner_normals = mesh.corner_normals();
  const float3x3 normal_matrix = math::transpose(math::invert(float3x3(src.matrix)));
  RandomNumberGenerator rng(7);
  for (const int i : IndexRange(relief_places)) {
    const double at = area * (double(i) + rng.get_float()) / relief_places;
    const int t = std::min(int(std::upper_bound(sums.begin(), sums.end(), at) - sums.begin()),
                           int(tris.size()) - 1);
    const int3 &tri = tris[t];
    const float3 w = rng.get_barycentric_coordinates();
    float3 normal = math::normalize(normal_matrix *
                                    (corner_normals[tri[0]] * w.x + corner_normals[tri[1]] * w.y +
                                     corner_normals[tri[2]] * w.z));
    if (math::is_zero(normal)) {
      normal = float3(0.0f, 0.0f, 1.0f);
    }
    const float3 point = src.positions[corner_verts[tri[0]]] * w.x +
                         src.positions[corner_verts[tri[1]]] * w.y +
                         src.positions[corner_verts[tri[2]]] * w.z + normal * 0.001f;
    const float3 side = math::normalize(math::orthogonal(normal));
    const float3 up = math::cross(normal, side);
    r_points.append({point, normal});
    for (const float3 &way : {side, up, -side, -up}) {
      r_points.append({point, math::normalize(normal + way * 0.6f)});
    }
  }
  return true;
}

/** Like #fit_probe, from how the light changes with the tilt at each place. */
static Array<float3> fit_relief(const Span<ProbePoint> points, const Span<float3> values)
{
  float3x3 square = float3x3::zero();
  float3 sums[3] = {float3(0.0f), float3(0.0f), float3(0.0f)};
  float3 mean_value(0.0f), mean_normal(0.0f);
  for (int64_t p = 0; p < points.size(); p += relief_turns) {
    mean_value += values[p];
    mean_normal += points[p].normal;
    for (int64_t i = p + 1; i < p + relief_turns; i++) {
      const float3 turn = points[i].normal - points[p].normal;
      const float3 change = values[i] - values[p];
      for (int a = 0; a < 3; a++) {
        for (int b = 0; b < 3; b++) {
          square[a][b] += turn[a] * turn[b];
        }
        for (int k = 0; k < 3; k++) {
          sums[k][a] += turn[a] * change[k];
        }
      }
    }
  }
  const float places = float(points.size() / relief_turns);
  for (int a = 0; a < 3; a++) {
    square[a][a] += 0.002f * places;
  }
  const float3x3 inverse = math::invert(square);
  Array<float3> fit(4);
  for (int k = 0; k < 3; k++) {
    const float3 change = inverse * sums[k];
    for (int a = 0; a < 3; a++) {
      fit[a + 1][k] = change[a];
    }
    fit[0][k] = (mean_value[k] - math::dot(change, mean_normal)) / places;
  }
  return fit;
}

/**
 * One mesh holding every baked surface in world space, with the atlas as its "LightUV". A tiny
 * triangle per probe point comes last, outside the atlas.
 * \param first_shining: The probes from here on measure the light behind them.
 */
static Mesh *join_sources(const Span<Source> sources,
                          const Span<Array<float2>> atlas_uvs,
                          const Span<Material *> materials,
                          const Map<const Material *, int> &material_slot,
                          const Span<ProbePoint> probes,
                          const int probe_material,
                          const int64_t first_shining,
                          const int shining_material)
{
  int verts = 0, faces_num = 0, corners = 0;
  for (const Source &src : sources) {
    verts += src.mesh->verts_num;
    faces_num += src.mesh->faces_num;
    corners += src.mesh->corners_num;
  }
  verts += int(probes.size()) * 3;
  faces_num += int(probes.size());
  corners += int(probes.size()) * 3;
  Mesh *joined = BKE_mesh_new_nomain(verts, 0, faces_num, corners);
  MutableSpan<float3> positions = joined->vert_positions_for_write();
  MutableSpan<int> face_offsets = joined->face_offsets_for_write();
  MutableSpan<int> corner_verts = joined->corner_verts_for_write();
  bke::MutableAttributeAccessor attributes = joined->attributes_for_write();
  bke::SpanAttributeWriter<int> material_index =
      attributes.lookup_or_add_for_write_only_span<int>("material_index", bke::AttrDomain::Face);
  bke::SpanAttributeWriter<float2> uv_map = attributes.lookup_or_add_for_write_only_span<float2>(
      "UVMap", bke::AttrDomain::Corner);
  bke::SpanAttributeWriter<float2> light_uv = attributes.lookup_or_add_for_write_only_span<float2>(
      "LightUV", bke::AttrDomain::Corner);
  Array<float3> normals(corners);

  int v0 = 0, f0 = 0, c0 = 0;
  for (const int s : sources.index_range()) {
    const Source &src = sources[s];
    const Mesh &mesh = *src.mesh;
    const OffsetIndices faces = mesh.faces();
    const Span<int> src_corner_verts = mesh.corner_verts();
    const Span<float3> src_normals = mesh.corner_normals();
    const float3x3 normal_matrix = math::transpose(math::invert(float3x3(src.matrix)));
    /* Mirrored objects: applying the matrix turns their faces inside out, which bakes black, so
     * their corners go in the other way round. */
    const bool mirrored = math::is_negative(src.matrix);
    const bke::AttributeAccessor src_attributes = mesh.attributes();
    const VArraySpan<int> src_material = *src_attributes.lookup_or_default<int>(
        "material_index", bke::AttrDomain::Face, 0);
    VArraySpan<float2> src_uv;
    const StringRef uv_name = mesh.active_uv_map_name();
    if (!uv_name.is_empty()) {
      src_uv = *src_attributes.lookup<float2>(uv_name, bke::AttrDomain::Corner);
    }

    positions.slice(v0, mesh.verts_num).copy_from(src.positions);
    for (const int f : faces.index_range()) {
      face_offsets[f0 + f] = c0 + faces[f].start();
      const int slot = std::clamp(src_material[f], 0, int(src.materials.size()) - 1);
      material_index.span[f0 + f] = material_slot.lookup_default(src.materials[slot], 0);
    }
    for (const int f : faces.index_range()) {
      for (const int i : faces[f].index_range()) {
        const int c = faces[f][i];
        const int dst = c0 + (mirrored ? faces[f].last(i) : c);
        corner_verts[dst] = v0 + src_corner_verts[c];
        normals[dst] = math::normalize(normal_matrix * src_normals[c]);
        uv_map.span[dst] = src_uv.is_empty() ? float2(0.0f) : src_uv[c];
        light_uv.span[dst] = atlas_uvs[s][c];
      }
    }
    v0 += mesh.verts_num;
    f0 += mesh.faces_num;
    c0 += mesh.corners_num;
  }
  for (const int64_t p : probes.index_range()) {
    const ProbePoint &probe = probes[p];
    const float3 side = math::normalize(math::orthogonal(probe.normal));
    const float3 up = math::cross(probe.normal, side);
    const float3 center = probe.position + probe.normal * 0.002f;
    face_offsets[f0] = c0;
    material_index.span[f0] = p < first_shining ? probe_material : shining_material;
    for (const int i : IndexRange(3)) {
      const float angle = float(2.0 * M_PI / 3.0) * float(i);
      positions[v0] = center + 0.0005f * (std::cos(angle) * side + std::sin(angle) * up);
      corner_verts[c0] = v0;
      normals[c0] = probe.normal;
      uv_map.span[c0] = float2(0.0f);
      light_uv.span[c0] = float2(-1.0f);
      v0++;
      c0++;
    }
    f0++;
  }
  face_offsets.last() = corners;
  material_index.finish();
  uv_map.finish();
  light_uv.finish();
  UNUSED_VARS(materials);

  bke::mesh_calc_edges(*joined, false, false);
  /* The surfaces' own shading (smooth, flat, custom), exactly. */
  bke::mesh_set_custom_normals(*joined, normals);
  joined->uv_maps_active_set("UVMap");
  joined->uv_maps_default_set("UVMap");
  return joined;
}

static void denoise(ImBuf &ibuf)
{
#ifdef WITH_OPENIMAGEDENOISE
  const size_t pixels = size_t(ibuf.x) * size_t(ibuf.y);
  float *data = ibuf.float_data_for_write();
  Array<float> output(int64_t(pixels) * 4, 0.0f);
  oidn::DeviceRef device = oidn::newDevice(oidn::DeviceType::CPU);
  device.commit();
  oidn::BufferRef in_buffer = device.newBuffer(data, pixels * 4 * sizeof(float));
  oidn::BufferRef out_buffer = device.newBuffer(output.data(), pixels * 4 * sizeof(float));
  /* Not "RTLightmap": the library comes without the weights for it. */
  oidn::FilterRef filter = device.newFilter("RT");
  const size_t stride = 4 * sizeof(float);
  filter.setImage("color", in_buffer, oidn::Format::Float3, ibuf.x, ibuf.y, 0, stride);
  filter.setImage("output", out_buffer, oidn::Format::Float3, ibuf.x, ibuf.y, 0, stride);
  filter.set("hdr", true);
  filter.commit();
  filter.execute();
  const char *message = nullptr;
  if (device.getError(message) != oidn::Error::None) {
    CLOG_WARN(&LOG, "Lightmap denoising failed: %s", message ? message : "");
    return;
  }
  for (size_t i = 0; i < pixels; i++) {
    data[i * 4 + 0] = output[int64_t(i) * 4 + 0];
    data[i * 4 + 1] = output[int64_t(i) * 4 + 1];
    data[i * 4 + 2] = output[int64_t(i) * 4 + 2];
  }
#else
  UNUSED_VARS(ibuf);
#endif
}

/**
 * Texels a face only partly covers are measured at its rim. Right on an edge, rounding can put that
 * point behind the next face, out of the room.
 */
static void keep_off_edges(const Mesh &mesh, MutableSpan<BakePixel> pixels)
{
  const Span<int3> tris = mesh.corner_tris();
  const Span<float3> positions = mesh.vert_positions();
  const Span<int> corner_verts = mesh.corner_verts();
  threading::parallel_for(pixels.index_range(), 4096, [&](const IndexRange range) {
    for (BakePixel &pixel : pixels.slice(range)) {
      if (pixel.primitive_id < 0) {
        continue;
      }
      const int3 &tri = tris[pixel.primitive_id];
      /* A bevel can be a meter long and a millimeter wide: in single precision, this would move
       * points along it by centimeters. */
      const double3 p[3] = {double3(positions[corner_verts[tri[0]]]),
                            double3(positions[corner_verts[tri[1]]]),
                            double3(positions[corner_verts[tri[2]]])};
      /* For each corner, the way to it from the edge across. */
      double3 inwards[3];
      double height[3];
      bool is_flat = false;
      for (int k = 0; k < 3; k++) {
        const double3 &from = p[(k + 1) % 3];
        const double3 along = math::normalize(p[(k + 2) % 3] - from);
        const double3 side = p[k] - from;
        inwards[k] = math::normalize_and_get_length(side - along * math::dot(side, along),
                                                    height[k]);
        is_flat |= height[k] < 1e-6;
      }
      if (is_flat) {
        continue;
      }
      const double u = pixel.uv[0], v = pixel.uv[1];
      const double3 point = p[0] * u + p[1] * v + p[2] * (1.0 - u - v);
      const auto distance = [&](const double3 &at, const int k) {
        return math::dot(at - p[(k + 1) % 3], inwards[k]);
      };
      /* Straight away from the edge, by less where a sliver has no room for it. */
      for (const double margin : {0.0003, 0.0001, 0.00003, 0.00001}) {
        double3 moved = point;
        for (int k = 0; k < 3; k++) {
          moved += inwards[k] * std::max(margin - distance(point, k), 0.0);
        }
        if (distance(moved, 0) > margin * 0.4 && distance(moved, 1) > margin * 0.4 &&
            distance(moved, 2) > margin * 0.4 && math::distance(moved, point) < 0.002)
        {
          pixel.uv[0] = float(distance(moved, 0) / height[0]);
          pixel.uv[1] = float(distance(moved, 1) / height[1]);
          break;
        }
      }
    }
  });
}

/**
 * Texels nobody can see, of faces that are partly in sight: the top of a skirting board goes on
 * behind the plaster, where daylight may come in. Texels at the border of what is in sight, and at
 * the outline of a chart, get baked at one point that is in sight and clear of other surfaces: their
 * centers often lie right where two walls meet, and half the light found there comes from behind.
 */
static Array<bool> find_hidden_texels(const Sight &sight,
                                      const Mesh &mesh,
                                      MutableSpan<BakePixel> pixels,
                                      const Span<Chart> charts,
                                      const float density,
                                      const int pad,
                                      const int size)
{
  Array<bool> hidden(pixels.size(), false);
  const Span<int3> tris = mesh.corner_tris();
  const Span<float3> positions = mesh.vert_positions();
  const Span<int> corner_verts = mesh.corner_verts();
  threading::parallel_for(charts.index_range(), 1, [&](const IndexRange range) {
    for (const int c : range) {
      if (charts[c].scale < 1.0f) {
        continue;
      }
      const int2 begin = charts[c].pos;
      const int2 dim = math::min(begin + chart_cells(charts[c], density, pad), int2(size)) - begin;
      if (dim.x <= 0 || dim.y <= 0) {
        continue;
      }
      const auto pixel_at = [&](const int x, const int y) -> BakePixel & {
        return pixels[int64_t(begin.y + y) * size + begin.x + x];
      };

      const auto uv_at = [&](const BakePixel &pixel, const float2 &step) {
        return float2(pixel.uv[0] + step.x * pixel.du_dx + step.y * pixel.du_dy,
                      pixel.uv[1] + step.x * pixel.dv_dx + step.y * pixel.dv_dy);
      };
      const auto sees = [&](const BakePixel &pixel, const float2 &uv, int &eye) {
        const int3 &tri = tris[pixel.primitive_id];
        const float3 &p0 = positions[corner_verts[tri[0]]];
        const float3 &p1 = positions[corner_verts[tri[1]]];
        const float3 &p2 = positions[corner_verts[tri[2]]];
        const float3 normal = math::normalize(math::cross(p1 - p0, p2 - p0));
        const float3 point = p0 * uv.x + p1 * uv.y + p2 * (1.0f - uv.x - uv.y);
        return !sight.is_covered(point, normal) &&
               sight.sees(point + normal * 0.002f, normal, eye);
      };

      /* The centers: 0 for no surface, 1 for out of sight, 2 for in sight. */
      Array<char> center(int64_t(dim.x) * dim.y, 0);
      threading::parallel_for(IndexRange(dim.y), 16, [&](const IndexRange rows) {
        int eye = 0;
        for (const int y : rows) {
          for (int x = 0; x < dim.x; x++) {
            const BakePixel &pixel = pixel_at(x, y);
            if (pixel.primitive_id >= 0) {
              center[int64_t(y) * dim.x + x] = sees(pixel, float2(pixel.uv), eye) ? 2 : 1;
            }
          }
        }
      });

      /* Where that changes, or the surface ends, step towards what is in sight. */
      struct Moved {
        int64_t index;
        int primitive_id;
        float2 uv;
      };
      Array<Vector<Moved>> moved(dim.y);
      threading::parallel_for(IndexRange(dim.y), 16, [&](const IndexRange rows) {
        int eye = 0;
        for (const int y : rows) {
          for (int x = 0; x < dim.x; x++) {
            const int64_t at = int64_t(y) * dim.x + x;
            if (center[at] == 0) {
              continue;
            }
            bool closer = false;
            float2 inwards(0.0f), outwards(0.0f);
            for (int v = y - 1; v <= y + 1; v++) {
              for (int u = x - 1; u <= x + 1; u++) {
                const bool inside = u >= 0 && v >= 0 && u < dim.x && v < dim.y;
                const char other = inside ? center[int64_t(v) * dim.x + u] : 0;
                closer |= other != center[at];
                if (other == 2) {
                  inwards += float2(u - x, v - y);
                }
                else if (other == 0) {
                  outwards += float2(u - x, v - y);
                }
              }
            }
            const int64_t index = int64_t(begin.y + y) * size + begin.x + x;
            if (!closer) {
              hidden[index] = center[at] != 2;
              continue;
            }
            const float longest = math::reduce_max(math::abs(inwards));
            inwards = longest > 0.0f ? inwards / longest : float2(0.0f);
            const int2 next(int(std::lround(inwards.x)), int(std::lround(inwards.y)));
            const int2 beside = int2(x, y) + next;
            const bool has_beside = beside.x >= 0 && beside.y >= 0 && beside.x < dim.x &&
                                    beside.y < dim.y && next != int2(0) &&
                                    center[int64_t(beside.y) * dim.x + beside.x] != 0;
            const auto usable = [&](const BakePixel &pixel, const float2 &uv) {
              if (uv.x < 0.0f || uv.y < 0.0f || uv.x + uv.y > 1.0f || !sees(pixel, uv, eye)) {
                return false;
              }
              const int3 &tri = tris[pixel.primitive_id];
              const float3 &p0 = positions[corner_verts[tri[0]]];
              const float3 &p1 = positions[corner_verts[tri[1]]];
              const float3 &p2 = positions[corner_verts[tri[2]]];
              return !sight.at_joint(p0 * uv.x + p1 * uv.y + p2 * (1.0f - uv.x - uv.y),
                                     math::normalize(math::cross(p1 - p0, p2 - p0)),
                                     math::normalize(p1 - p0));
            };
            bool found = false;
            for (const float step : {0.0f, 0.25f, 0.45f, 0.7f, 1.0f}) {
              const BakePixel &own = pixel_at(x, y);
              const float2 uv = uv_at(own, inwards * step);
              if (usable(own, uv)) {
                moved[y].append({index, own.primitive_id, uv});
                found = true;
                break;
              }
              if (has_beside) {
                const BakePixel &other = pixel_at(beside.x, beside.y);
                const float2 uv_other = uv_at(other, inwards * step - float2(next));
                if (usable(other, uv_other)) {
                  moved[y].append({index, other.primitive_id, uv_other});
                  found = true;
                  break;
                }
              }
              if (next == int2(0)) {
                break;
              }
            }
            /* Of a skirting board's top or a cornice's underside only the rim shows, which may be
             * narrower than a texel. */
            const float outmost = math::reduce_max(math::abs(outwards));
            if (!found && outmost > 0.0f) {
              const BakePixel &own = pixel_at(x, y);
              for (const float step : {0.15f, 0.3f, 0.45f, 0.65f, 0.85f}) {
                const float2 uv = uv_at(own, outwards * (step / outmost));
                if (usable(own, uv)) {
                  moved[y].append({index, own.primitive_id, uv});
                  found = true;
                  break;
                }
              }
            }
            hidden[index] = !found;
          }
        }
      });
      for (const Vector<Moved> &row : moved) {
        for (const Moved &place : row) {
          BakePixel &pixel = pixels[place.index];
          pixel.primitive_id = place.primitive_id;
          copy_v2_v2(pixel.uv, place.uv);
          pixel.du_dx = pixel.du_dy = pixel.dv_dx = pixel.dv_dy = 0.0f;
        }
      }
    }
  });
  return hidden;
}

/** Texels out of sight take the light of those in sight next to them, where there are any. */
static void replace_hidden_texels(ImBuf &ibuf,
                                  const Span<bool> hidden,
                                  const Span<char> mask,
                                  const Span<Chart> charts,
                                  const float density,
                                  const int pad)
{
  constexpr int reach = 4;
  const int size = ibuf.x;
  float *px = ibuf.float_data_for_write();
  threading::parallel_for(charts.index_range(), 32, [&](const IndexRange range) {
    for (const int c : range) {
      const int2 begin = charts[c].pos;
      const int2 end = math::min(begin + chart_cells(charts[c], density, pad), int2(size));
      for (int y = begin.y; y < end.y; y++) {
        for (int x = begin.x; x < end.x; x++) {
          const int64_t at = int64_t(y) * size + x;
          if (!hidden[at]) {
            continue;
          }
          float3 sum(0.0f);
          float weights = 0.0f;
          for (int v = std::max(y - reach, begin.y); v <= std::min(y + reach, end.y - 1); v++) {
            for (int u = std::max(x - reach, begin.x); u <= std::min(x + reach, end.x - 1); u++) {
              const int64_t other = int64_t(v) * size + u;
              if (!mask[other] || hidden[other]) {
                continue;
              }
              const float weight = 1.0f / float((u - x) * (u - x) + (v - y) * (v - y));
              sum += float3(px + other * 4) * weight;
              weights += weight;
            }
          }
          if (weights > 0.0f) {
            copy_v3_v3(px + at * 4, sum / weights);
          }
        }
      }
    }
  });
}

/**
 * Grow the charts into the gaps between them, as mirror images of themselves. Repeating their
 * outermost texels draws the noise of those out into streaks, which the denoiser takes for detail.
 */
static void mirror_margins(ImBuf &ibuf,
                           const Span<char> mask,
                           const Span<Chart> charts,
                           const float density,
                           const int pad,
                           const int margin)
{
  const int size = ibuf.x;
  float *px = ibuf.float_data_for_write();
  const auto index = [&](const int2 &p) { return int64_t(p.y) * size + p.x; };

  Array<int> chart_of(int64_t(size) * size, -1);
  threading::parallel_for(charts.index_range(), 32, [&](const IndexRange range) {
    for (const int c : range) {
      const int2 begin = math::max(charts[c].pos, int2(0));
      const int2 end = math::min(charts[c].pos + chart_cells(charts[c], density, pad), int2(size));
      for (int y = begin.y; y < end.y; y++) {
        for (int x = begin.x; x < end.x; x++) {
          if (mask[index({x, y})]) {
            chart_of[index({x, y})] = c;
          }
        }
      }
    }
  });

  /* The way to the nearest texel of a chart, passed on from neighbor to neighbor. */
  constexpr int far = 10000;
  Array<int2> way(chart_of.size());
  for (const int64_t i : way.index_range()) {
    way[i] = chart_of[i] >= 0 ? int2(0) : int2(far);
  }
  const auto pass_on = [&](const int2 &p, const int2 &step) {
    const int2 from = p + step;
    if (from.x < 0 || from.y < 0 || from.x >= size || from.y >= size) {
      return;
    }
    const int2 other = way[index(from)];
    int2 &here = way[index(p)];
    if (other.x == far) {
      return;
    }
    const int2 longer = other + step;
    if (here.x == far || math::length_squared(float2(longer)) < math::length_squared(float2(here)))
    {
      here = longer;
    }
  };
  for (int y = 0; y < size; y++) {
    for (int x = 0; x < size; x++) {
      for (const int2 &step : {int2(-1, 0), int2(0, -1), int2(-1, -1), int2(1, -1)}) {
        pass_on({x, y}, step);
      }
    }
    for (int x = size - 1; x >= 0; x--) {
      pass_on({x, y}, {1, 0});
    }
  }
  for (int y = size - 1; y >= 0; y--) {
    for (int x = size - 1; x >= 0; x--) {
      for (const int2 &step : {int2(1, 0), int2(0, 1), int2(1, 1), int2(-1, 1)}) {
        pass_on({x, y}, step);
      }
    }
    for (int x = 0; x < size; x++) {
      pass_on({x, y}, {-1, 0});
    }
  }

  threading::parallel_for(IndexRange(size), 32, [&](const IndexRange rows) {
    for (const int y : rows) {
      for (int x = 0; x < size; x++) {
        const int2 to = way[index({x, y})];
        if (to == int2(0) || to.x == far) {
          continue;
        }
        const float distance = math::length(float2(to));
        if (distance > float(margin)) {
          continue;
        }
        const int2 edge = int2(x, y) + to;
        const int chart = chart_of[index(edge)];
        /* As far in as it is out, or as far as a narrow chart goes. */
        int2 source = edge;
        for (float depth = distance; depth > 0.5f; depth -= 1.0f) {
          const float2 in = float2(to) * (depth / distance);
          const int2 p = edge + int2(int(std::lround(in.x)), int(std::lround(in.y)));
          if (p.x >= 0 && p.y >= 0 && p.x < size && p.y < size && chart_of[index(p)] == chart) {
            source = p;
            break;
          }
        }
        copy_v3_v3(px + index({x, y}) * 4, px + index(source) * 4);
      }
    }
  });
}

/**
 * Smooth the noise in narrow charts (door rails, trims, shelf edges). They are only a few texels
 * wide, so the denoiser takes their noise for detail. Each is averaged within itself; steps much
 * stronger than noise, such as shadow edges, stay. Narrow is what shows: of the side of a cabinet
 * next to a wall that may be a strip of two texels.
 */
static void smooth_narrow_charts(ImBuf &ibuf,
                                 const Span<char> mask,
                                 const Span<bool> hidden,
                                 const Span<Chart> charts,
                                 const float density,
                                 const int pad)
{
  constexpr int narrow = 56, narrow_part = 24, very_narrow = 4;
  const int size = ibuf.x;
  float *px = ibuf.float_data_for_write();
  threading::parallel_for(charts.index_range(), 16, [&](const IndexRange range) {
    Vector<float3> color;
    Vector<float> level, guide;
    Vector<int2> run;
    for (const int c : range) {
      const int2 cells = chart_cells(charts[c], density, pad);
      const int limit = std::min(cells.x, cells.y) - 2 * pad > narrow ? narrow_part : narrow;
      const int2 begin = math::max(charts[c].pos, int2(0));
      const int2 end = math::min(charts[c].pos + cells, int2(size));
      const int2 extent = end - begin;
      if (extent.x <= 0 || extent.y <= 0) {
        continue;
      }
      color.reinitialize(int64_t(extent.x) * extent.y);
      level.reinitialize(color.size());
      for (int y = 0; y < extent.y; y++) {
        for (int x = 0; x < extent.x; x++) {
          const int64_t at = int64_t(begin.y + y) * size + begin.x + x;
          const float3 value(px + at * 4);
          color[int64_t(y) * extent.x + x] = value;
          /* Below zero: not part of the chart. */
          level[int64_t(y) * extent.x + x] =
              mask[at] && (hidden.is_empty() || !hidden[at]) ?
                         std::log2(1.0f + 1e4f * math::reduce_add(math::max(value, float3(0.0f)))) :
                         -1.0f;
        }
      }
      /* How far the surface goes on from each texel, in rows and in columns. */
      run.reinitialize(color.size());
      run.fill(int2(0));
      for (const int axis : IndexRange(2)) {
        const int along = extent[axis], across = extent[1 - axis];
        const int64_t step = axis == 0 ? 1 : extent.x, next = axis == 0 ? extent.x : 1;
        for (int line = 0; line < across; line++) {
          for (int from = 0; from < along;) {
            int to = from;
            while (to < along && level[line * next + to * step] >= 0.0f) {
              to++;
            }
            for (int k = from; k < to; k++) {
              run[line * next + k * step][axis] = to - from;
            }
            from = to + 1;
          }
        }
      }
      const auto is_narrow = [&](const int64_t at) {
        return level[at] >= 0.0f && std::min(run[at].x, run[at].y) <= limit;
      };
      /* Steps are judged on the median around: single texels are all noise, and an average would
       * let sunlight outside a wall spread into the room. */
      guide = level;
      for (int y = 0; y < extent.y; y++) {
        for (int x = 0; x < extent.x; x++) {
          const int64_t at = int64_t(y) * extent.x + x;
          if (level[at] < 0.0f) {
            continue;
          }
          const bool thin = std::min(run[at].x, run[at].y) <= very_narrow;
          const int around_x = thin && run[at].x >= run[at].y ? 12 : 3;
          const int around_y = thin && run[at].x < run[at].y ? 12 : 3;
          float around[25 * 7];
          int num = 0;
          for (int v = std::max(y - around_y, 0); v <= std::min(y + around_y, extent.y - 1); v++) {
            for (int u = std::max(x - around_x, 0); u <= std::min(x + around_x, extent.x - 1); u++)
            {
              const int64_t other = int64_t(v) * extent.x + u;
              if (level[other] >= 0.0f) {
                around[num++] = level[other];
              }
            }
          }
          std::nth_element(around, around + num / 2, around + num);
          guide[int64_t(y) * extent.x + x] = around[num / 2];
        }
      }
      for (int y = 0; y < extent.y; y++) {
        for (int x = 0; x < extent.x; x++) {
          const int64_t at = int64_t(y) * extent.x + x;
          if (!is_narrow(at)) {
            continue;
          }
          const float here = guide[at];
          const int reach_long = std::min(run[at].x, run[at].y) <= very_narrow ? 48 : 24;
          const int reach_x = run[at].x >= run[at].y ? reach_long : 8;
          const int reach_y = run[at].x >= run[at].y ? 8 : reach_long;
          float3 sum(0.0f);
          float weights = 0.0f;
          for (int v = std::max(y - reach_y, 0); v <= std::min(y + reach_y, extent.y - 1); v++) {
            for (int u = std::max(x - reach_x, 0); u <= std::min(x + reach_x, extent.x - 1); u++) {
              const int64_t other = int64_t(v) * extent.x + u;
              if (level[other] < 0.0f) {
                continue;
              }
              const float2 far = float2(u - x, v - y) / float2(reach_x, reach_y);
              const float step = guide[other] - here;
              const float weight = std::exp(-2.0f * math::length_squared(far) -
                                            step * step * 2.0f);
              sum += color[other] * weight;
              weights += weight;
            }
          }
          const float3 smooth = sum / weights;
          copy_v3_v3(px + (int64_t(begin.y + y) * size + begin.x + x) * 4, smooth);
        }
      }
    }
  });
}

bool bake_lightmap(Main *bmain,
                   Scene *scene,
                   ViewLayer *view_layer,
                   Depsgraph *depsgraph,
                   const WebExportParams &params,
                   LightGroups &light_groups,
                   Lightmap &r_lightmap)
{
  const double t_start = BLI_time_now_seconds();
  const int size = std::clamp(params.lightmap_size, 256, 8192);

  /* Large, still, simple, opaque surfaces. Dense props, scattered copies and anything that moves
   * stay lit in real time. */
  Vector<Source> sources, panes;
  Vector<const Object *> props;
  Vector<ProbePoint> probe_points_all;
  Vector<const Object *> shining;
  Vector<ProbePoint> shining_points;
  Map<const Material *, bool> translucent;
  Vector<DenseObject> dense_objects;
  Map<const Mesh *, int> mesh_users;
  DEGObjectIterSettings settings{};
  settings.depsgraph = depsgraph;
  settings.flags = DEG_ITER_OBJECT_FLAG_LINKED_DIRECTLY | DEG_ITER_OBJECT_FLAG_LINKED_VIA_SET |
                   DEG_ITER_OBJECT_FLAG_VISIBLE | DEG_ITER_OBJECT_FLAG_DUPLI;
  const Map<const Object *, float> fur = find_fur(settings);
  DEG_OBJECT_ITER_BEGIN (&settings, ob_eval) {
    if (ob_eval->base_flag & BASE_FROM_DUPLI) {
      continue;
    }
    if (params.export_selected_objects &&
        !BKE_object_is_selected_with_group(ob_eval, data_.dupli_parent))
    {
      continue;
    }
    Object *ob = DEG_get_original(ob_eval);
    const Mesh *mesh = BKE_object_get_evaluated_mesh(ob_eval);
    if (mesh == nullptr || mesh->faces_num == 0 || r_lightmap.corner_uvs.contains(ob)) {
      continue;
    }
    mesh_users.lookup_or_add(mesh, 0)++;
    Array<bool> shines(std::max(BKE_object_material_count_eval(ob_eval), 1), false);
    for (const int i : shines.index_range()) {
      const Material *ma = BKE_object_material_get_eval(ob_eval, short(i + 1));
      shines[i] = ma && translucent.lookup_or_add_cb(
                            ma, [&]() { return surface_mix(ma).translucent_share > 0.02f; });
    }
    if (shines.as_span().contains(true)) {
      const int64_t before = shining_points.size();
      find_probe_points(*mesh, ob_eval->object_to_world(), 0.0f, shining_points, shines);
      if (shining_points.size() > before) {
        shining.append(ob);
      }
    }
    /* The rest gets the light around it measured instead. */
    const auto add_prop = [&]() {
      const int64_t before = probe_points_all.size();
      const float lift = fur.lookup_default(ob, 0.0f);
      if (lift > 0.0f) {
        CLOG_DEBUG(&LOG, "Fur on %s: %.1f mm", ob->id.name + 2, lift * 1000.0f);
      }
      find_probe_points(*mesh, ob_eval->object_to_world(), lift, probe_points_all);
      if (probe_points_all.size() > before) {
        props.append(ob);
      }
    };
    if (params.export_animation && BKE_object_moves_in_time(ob, true)) {
      add_prop();
      continue;
    }
    Source src;
    src.object = ob;
    src.mesh = mesh;
    src.matrix = ob_eval->object_to_world();
    const int mat_count = std::max(BKE_object_material_count_eval(ob_eval), 1);
    bool any_see_through = false;
    for (int i = 0; i < mat_count; i++) {
      Material *ma = BKE_object_material_get_eval(ob_eval, short(i + 1));
      src.materials.append(ma ? DEG_get_original(ma) : nullptr);
      src.see_through.append(is_see_through(ma));
      any_see_through |= src.see_through.last();
    }
    src.positions.reinitialize(mesh->verts_num);
    const Span<float3> local = mesh->vert_positions();
    for (const int v : local.index_range()) {
      src.positions[v] = math::transform_point(src.matrix, local[v]);
    }
    /* Window frames often come with their glass: the solid part decides. */
    const VArraySpan<int> face_material = *mesh->attributes().lookup_or_default<int>(
        "material_index", bke::AttrDomain::Face, 0);
    double area = 0.0, tris = 0.0, cut_out_area = 0.0, coarse_area = 0.0;
    Array<bool> cut_outs(mat_count), lit_through(mat_count);
    for (const int i : cut_outs.index_range()) {
      lit_through[i] = i < shines.size() && shines[i] && is_lit_through(src.materials[i]);
      cut_outs[i] = has_cut_outs(src.materials[i]) && !lit_through[i];
    }
    const OffsetIndices faces = mesh->faces();
    const Span<int> corner_verts = mesh->corner_verts();
    for (const int f : faces.index_range()) {
      const int slot = std::clamp(face_material[f], 0, mat_count - 1);
      if (!src.see_through[slot]) {
        const float face_area = bke::mesh::face_area_calc(src.positions,
                                                          corner_verts.slice(faces[f]));
        area += face_area;
        cut_out_area += cut_outs[slot] ? face_area : 0.0f;
        const Span<int> verts = corner_verts.slice(faces[f]);
        float longest = 0.0f;
        for (const int i : verts.index_range()) {
          longest = std::max(longest,
                             math::distance(src.positions[verts[i]],
                                            src.positions[verts[(i + 1) % verts.size()]]));
        }
        coarse_area += longest > 0.05f ? face_area : 0.0f;
        tris += double(faces[f].size() - 2);
      }
    }
    /* Long trims (cornices, shelves, skirting) are baked even when they have little surface: one
     * average can't describe them, least of all when their ends go through a wall. */
    float3 min(FLT_MAX), max(-FLT_MAX);
    for (const float3 &co : src.positions) {
      math::min_max(co, min, max);
    }
    const bool is_long = math::reduce_max(max - min) > 0.75f && area > 0.1;
    /* Cabinet doors have fine details on large flat faces. Those are too coarse to hold the light
     * on their vertices, so more triangles are fine for the atlas, as long as that doesn't take too
     * many charts. */
    const bool is_coarse = coarse_area > area * 0.5;
    const double max_density = is_coarse && tris < 40000.0 ? 10000.0 : 5000.0;
    if ((area < params.lightmap_min_area && !is_long) || tris / std::max(area, 1e-6) > max_density)
    {
      add_prop();
      if (area > 0.15 && math::reduce_max(max - min) > 0.35f && cut_out_area < area * 0.5 &&
          !fur.contains(ob))
      {
        dense_objects.append({ob, mesh, src.matrix, src.positions, area});
        if (lit_through.as_span().contains(true)) {
          DenseObject &dense = dense_objects.last();
          dense.front.reinitialize(mat_count);
          dense.back.reinitialize(mat_count);
          for (const int i : lit_through.index_range()) {
            dense.front[i] = 1.0f;
            dense.back[i] = float3(0.0f);
            if (lit_through[i]) {
              /* The page multiplies all of it with the colour of the side that reflects. */
              const SurfaceMix mix = surface_mix(src.materials[i]);
              dense.front[i] = 1.0f - mix.translucent_share;
              dense.back[i] = math::min(mix.translucent / math::max(mix.base, float3(0.02f)),
                                        float3(2.0f));
            }
          }
          if (scene->camera) {
            const float3 eye =
                DEG_get_evaluated(depsgraph, scene->camera)->object_to_world().location();
            const float3x3 normal_matrix = math::transpose(math::invert(float3x3(src.matrix)));
            const Span<float3> face_normals = mesh->face_normals();
            double towards = 0.0;
            for (const int f : faces.index_range()) {
              const float3 &at = src.positions[corner_verts[faces[f].first()]];
              towards += bke::mesh::face_area_calc(src.positions, corner_verts.slice(faces[f])) *
                         math::dot(math::normalize(eye - at),
                                   math::normalize(normal_matrix * face_normals[f]));
            }
            /* A closed shape comes out even. */
            dense.turned = towards < -0.05 * area;
          }
        }
      }
      if (any_see_through) {
        panes.append(std::move(src));
      }
      continue;
    }
    sources.append(std::move(src));
    r_lightmap.corner_uvs.add(ob, {});
  }
  DEG_OBJECT_ITER_END;

  /* Copies share one mesh, which has room for the light of one of them only. */
  dense_objects.remove_if(
      [&](const DenseObject &dense) { return mesh_users.lookup(dense.mesh) > 1; });
  const int first_surface_point = int(probe_points_all.size());
  double dense_area = 0.0;
  for (const DenseObject &dense : dense_objects) {
    dense_area += dense.area;
  }
  constexpr double max_surface_points = 400000.0;
  const float point_spacing = std::max(0.01f, float(std::sqrt(dense_area / max_surface_points)));
  for (const DenseObject &dense : dense_objects) {
    SurfaceLight &light = r_lightmap.surface_light.lookup_or_add_default(dense.object);
    light.spacing = point_spacing;
    find_surface_points(dense, point_spacing, light);
    for (const int64_t i : light.positions.index_range()) {
      probe_points_all.append({light.positions[i], light.normals[i]});
    }
  }
  CLOG_DEBUG(&LOG,
             "Light on %d detailed objects: %d points, %.1f mm apart",
             int(dense_objects.size()),
             int(probe_points_all.size()) - first_surface_point,
             point_spacing * 1000.0f);

  if (sources.is_empty()) {
    r_lightmap.surface_light.clear();
    BKE_report(params.reports, RPT_WARNING, "Web Export: no surfaces large enough to bake light");
    r_lightmap.corner_uvs.clear();
    return false;
  }

  /* Atlas. Two texels of padding per side at 4096, so filtering and denoising stay inside. */
  Array<Array<bool>> seen, in_sight;
  Sight sight;
  if (scene->camera) {
    const Object *camera = DEG_get_evaluated(depsgraph, scene->camera);
    sight.init(sources, panes, camera->object_to_world().location());
    seen = find_seen_faces(sources, sight, in_sight);
    /* Glass gets no baked light, so few texels do. */
    for (const int s : sources.index_range()) {
      const Source &src = sources[s];
      const VArraySpan<int> face_material = *src.mesh->attributes().lookup_or_default<int>(
          "material_index", bke::AttrDomain::Face, 0);
      for (const int f : seen[s].index_range()) {
        if (src.see_through[std::clamp(face_material[f], 0, int(src.see_through.size()) - 1)]) {
          seen[s][f] = false;
        }
      }
    }
  }
  panes.clear();
  /* Bumps on baked surfaces: too fine for the atlas, the page adds them. */
  Vector<const Object *> reliefs;
  const int64_t first_relief_point = probe_points_all.size();
  for (const int s : sources.index_range()) {
    if (find_relief_points(
            sources[s], in_sight.is_empty() ? Span<bool>() : in_sight[s].as_span(), probe_points_all))
    {
      reliefs.append(sources[s].object);
    }
  }
  CLOG_DEBUG(&LOG, "Lightmap: bumps on %d surfaces", int(reliefs.size()));
  const int64_t first_shining_point = probe_points_all.size();
  /* Just behind the surface, facing out. They are translucent themselves: lamps can have shaders
   * that tell light which came through something from light that bounced off it. */
  const auto add_behind = [&](const float3 &position, const float3 &normal) {
    probe_points_all.append({position - normal * 0.0042f, normal});
  };
  for (const ProbePoint &point : shining_points) {
    add_behind(point.position, point.normal);
  }
  const int64_t first_surface_behind = probe_points_all.size();
  for (const DenseObject &dense : dense_objects) {
    const SurfaceLight &light = r_lightmap.surface_light.lookup(dense.object);
    for (const int64_t i : light.back.index_range()) {
      add_behind(light.positions[i], light.normals[i]);
    }
  }
  CLOG_DEBUG(&LOG, "Lightmap: visible faces found in %.1fs", BLI_time_now_seconds() - t_start);
  Vector<Chart> charts;
  for (const int s : sources.index_range()) {
    Source &src = sources[s];
    const int before = int(charts.size());
    if (seen.is_empty()) {
      const Array<bool> all(src.mesh->faces_num, true);
      make_charts(src, all, all, charts);
    }
    else {
      make_charts(src, seen[s], in_sight[s], charts);
    }
    double box = 0.0;
    for (const int c : IndexRange(before, int(charts.size()) - before)) {
      const float2 e = charts[c].max - charts[c].min;
      box += double(e.x) * e.y;
    }
    CLOG_DEBUG(&LOG, "Lightmap charts: %s %d charts %.1f m2", src.object->id.name + 2, int(charts.size()) - before, box);
  }
  const int pad = std::max(1, size / 2048);
  const float density = pack_atlas(charts, size, pad);
  int64_t used_cells = 0;
  for (const Chart &chart : charts) {
    const int2 cells = chart_cells(chart, density, pad);
    used_cells += int64_t(cells.x) * cells.y;
  }
  if (density <= 0.0f) {
    BKE_report(params.reports, RPT_WARNING, "Web Export: too many surfaces to fit the lightmap");
    r_lightmap.corner_uvs.clear();
    return false;
  }
  Array<Array<float2>> atlas_uvs(sources.size());
  for (const int s : sources.index_range()) {
    const Source &src = sources[s];
    Array<float2> &uvs = atlas_uvs[s];
    uvs.reinitialize(src.mesh->corners_num);
    for (const int c : uvs.index_range()) {
      const Chart &chart = charts[src.corner_chart[c]];
      uvs[c] = (float2(chart.pos) + float(pad) + chart_texel(chart, src.plane[c], density)) /
               float(size);
    }
  }

  /* A temporary object with every baked surface, so Cycles syncs the scene once. */
  Vector<Material *> materials;
  Map<const Material *, int> material_slot;
  for (const Source &src : sources) {
    for (Material *ma : src.materials) {
      material_slot.lookup_or_add_cb(ma, [&]() {
        materials.append(ma);
        return int(materials.size()) - 1;
      });
    }
  }
  /* No material: a plain diffuse surface. */
  const int probe_material = material_slot.lookup_or_add_cb(nullptr, [&]() {
    materials.append(nullptr);
    return int(materials.size()) - 1;
  });
  Material *shining_ma = nullptr;
  int shining_material = probe_material;
  if (first_shining_point < probe_points_all.size()) {
    shining_ma = BKE_material_add(bmain, "Web Export Lightmap");
    bNodeTree *tree = shining_ma->nodetree;
    if (tree == nullptr) {
      tree = bke::node_tree_add_tree_embedded(
          bmain, &shining_ma->id, "Shader Nodetree", "ShaderNodeTree");
    }
    while (bNode *node = static_cast<bNode *>(tree->nodes.first())) {
      bke::node_free_node(tree, *node);
    }
    bNode *bsdf = bke::node_add_static_node(nullptr, *tree, SH_NODE_BSDF_TRANSLUCENT);
    bNode *out = bke::node_add_static_node(nullptr, *tree, SH_NODE_OUTPUT_MATERIAL);
    copy_v4_fl(const_cast<bNodeSocket *>(input_socket(*bsdf, "Color"))
                   ->default_value_typed<bNodeSocketValueRGBA>()
                   ->value,
               1.0f);
    bke::node_add_link(*tree,
                       *bsdf,
                       *static_cast<bNodeSocket *>(bsdf->outputs.first()),
                       *out,
                       *const_cast<bNodeSocket *>(input_socket(*out, "Surface")));
    bke::node_set_active(*tree, *out);
    BKE_ntree_update_after_single_tree_change(*bmain, *tree);
    materials.append(shining_ma);
    shining_material = int(materials.size()) - 1;
  }
  MetalFreeMaterials metal_free(bmain);
  for (Material *&ma : materials) {
    ma = metal_free.get(ma);
  }
  Mesh *joined = join_sources(
      sources, atlas_uvs, materials, material_slot, probe_points_all, probe_material,
      first_shining_point, shining_material);
  Mesh *mesh = BKE_mesh_add(bmain, "Web Export Lightmap");
  BKE_mesh_nomain_to_mesh(joined, mesh, nullptr);
  Object *bake_ob = BKE_object_add_only_object(bmain, OB_MESH, "Web Export Lightmap");
  bake_ob->data = &mesh->id;
  Material **mat_array = materials.data();
  BKE_object_material_array_assign(bmain, bake_ob, &mat_array, int(materials.size()), false);
  BKE_collection_object_add(bmain, scene->master_collection, bake_ob);
  DEG_relations_tag_update(bmain);

  /* Cycles, at the export's sample count, for this bake only. */
  char engine[sizeof(scene->r.engine)];
  STRNCPY(engine, scene->r.engine);
  STRNCPY(scene->r.engine, "CYCLES");
  PointerRNA scene_ptr = RNA_id_pointer_create(&scene->id);
  int samples = 0;
  const bool has_samples = rna_int(scene_ptr, "cycles.samples", &samples, nullptr);
  const int bake_samples = std::max(params.lightmap_samples, 1);
  if (has_samples) {
    rna_int(scene_ptr, "cycles.samples", nullptr, &bake_samples);
  }
  /* The layers are denoised here, and neighbours in the probe image have nothing to do with each
   * other. */
  bool use_denoising = false;
  const bool has_denoising = rna_bool(scene_ptr, "cycles.use_denoising", &use_denoising, nullptr);
  if (has_denoising) {
    const bool off = false;
    rna_bool(scene_ptr, "cycles.use_denoising", nullptr, &off);
  }

  Depsgraph *bake_graph = DEG_graph_new(bmain, scene, view_layer, DAG_EVAL_RENDER);
  DEG_disable_visibility_optimization(bake_graph);
  DEG_graph_build_from_view_layer(bake_graph);
  BKE_scene_graph_update_tagged(bake_graph, bmain);
  /* The originals are in the joined object now. */
  for (const Source &src : sources) {
    if (Object *ob_eval = DEG_get_evaluated(bake_graph, src.object)) {
      ob_eval->visibility_flag |= OB_HIDE_RENDER;
      ob_eval->base_flag &= ~(BASE_ENABLED_AND_MAYBE_VISIBLE_IN_VIEWPORT | BASE_ENABLED_RENDER);
    }
  }
  Object *bake_eval = DEG_get_evaluated(bake_graph, bake_ob);
  const Mesh *bake_mesh = bake_eval ? BKE_object_get_evaluated_mesh(bake_eval) : nullptr;

  const size_t pixels_num = size_t(size) * size_t(size);
  BakeImage image{};
  image.width = size;
  image.height = size;
  image.tile_number = 1001;
  Array<Image *> material_to_image(std::max(int(materials.size()), 1), nullptr);
  BakeTargets targets{};
  targets.images = &image;
  targets.images_num = 1;
  targets.material_to_image = material_to_image.data();
  targets.materials_num = int(material_to_image.size());
  targets.pixels_num = int(pixels_num);
  targets.channels_num = RE_pass_depth(SCE_PASS_DIFFUSE_COLOR);
  targets.is_noncolor = false;
  Array<float> result(int64_t(pixels_num) * targets.channels_num, 0.0f);
  targets.result = result.data();
  Array<BakePixel> pixels(static_cast<int64_t>(pixels_num));

  /* One layer of light: `group` -1 is what glowing materials give on their own. They light every
   * bake (there is no switching them off per object), so that layer is taken out of the others. */
  Scene *scene_eval = DEG_get_evaluated_scene(bake_graph);
  World *world_eval = scene_eval->world;
  struct Lamp {
    Object *object;
    int group;
    decltype(Object::visibility_flag) visibility_flag;
    decltype(Object::base_flag) base_flag;
  };
  Vector<Lamp> lamps;
  DEGObjectIterSettings lamp_settings{};
  lamp_settings.depsgraph = bake_graph;
  lamp_settings.flags = settings.flags;
  DEG_OBJECT_ITER_BEGIN (&lamp_settings, ob_eval) {
    if (ob_eval->type == OB_LAMP && !(ob_eval->base_flag & BASE_FROM_DUPLI)) {
      lamps.append({ob_eval,
                    light_groups.of_lamp(*DEG_get_original(ob_eval)),
                    ob_eval->visibility_flag,
                    ob_eval->base_flag});
    }
  }
  DEG_OBJECT_ITER_END;

  /* The probe points as an image of their own: one pixel in the middle of each tiny triangle. */
  const int probes_num = int(probe_points_all.size());
  BakeImage probe_image{};
  probe_image.width = probe_width;
  probe_image.height = std::max((probes_num + probe_width - 1) / probe_width, 1);
  probe_image.tile_number = 1001;
  BakeTargets probe_targets = targets;
  probe_targets.images = &probe_image;
  probe_targets.pixels_num = probe_image.width * probe_image.height;
  Array<float> probe_result(int64_t(probe_targets.pixels_num) * targets.channels_num, 0.0f);
  probe_targets.result = probe_result.data();
  Array<BakePixel> probe_pixels(int64_t(probe_targets.pixels_num));
  const int first_probe_tri = bake_mesh ? int(bake_mesh->corner_tris().size()) - probes_num : 0;
  for (const int i : probe_pixels.index_range()) {
    BakePixel &pixel = probe_pixels[i];
    pixel = {};
    pixel.primitive_id = i < probes_num ? first_probe_tri + i : -1;
    pixel.object_id = 0;
    pixel.seed = i;
    pixel.uv[0] = pixel.uv[1] = 1.0f / 3.0f;
  }

  /* Which lights are on: those of one group, or only its suns, or all but its suns. */
  enum class Lit { All, Suns, NoSuns };
  const auto is_sun = [](const Lamp &lamp) {
    return reinterpret_cast<const Light *>(lamp.object->data)->type == LA_SUN;
  };
  const auto light_only = [&](const int group, const Lit lit) {
    scene_eval->world = (light_groups.world == group && lit != Lit::Suns) ? world_eval : nullptr;
    for (const Lamp &lamp : lamps) {
      lamp.object->visibility_flag = lamp.visibility_flag;
      lamp.object->base_flag = lamp.base_flag;
      if (lamp.group != group || (lit == Lit::Suns && !is_sun(lamp)) ||
          (lit == Lit::NoSuns && is_sun(lamp)))
      {
        lamp.object->visibility_flag |= OB_HIDE_RENDER;
        lamp.object->base_flag &= ~(BASE_ENABLED_AND_MAYBE_VISIBLE_IN_VIEWPORT |
                                    BASE_ENABLED_RENDER);
      }
    }
  };
  const auto bake = [&](Array<BakePixel> &pixel_array,
                        BakeTargets &bake_targets,
                        Array<float> &r_result,
                        const int filter) {
    r_result.fill(0.0f);
    Render *re = RE_NewSceneRender(scene);
    RE_bake_engine_set_engine_parameters(re, bmain, scene);
    return RE_bake_has_engine(re) && RE_bake_engine(re,
                                                    bake_graph,
                                                    bake_eval,
                                                    0,
                                                    pixel_array.data(),
                                                    &bake_targets,
                                                    SCE_PASS_DIFFUSE_COLOR,
                                                    filter,
                                                    r_result.data());
  };
  constexpr int all_light = R_BAKE_PASS_FILTER_DIRECT | R_BAKE_PASS_FILTER_INDIRECT;

  double probe_seconds = 0.0;
  bool probes_ok = true;
  /* The light at each probe point. */
  const auto bake_probes = [&](const int group, const Lit lit, const int filter) {
    const double t_probes = BLI_time_now_seconds();
    Array<float3> light(probes_num, float3(0.0f));
    light_only(group, lit);
    if (probes_num == 0) {
      return light;
    }
    if (!bake(probe_pixels, probe_targets, probe_result, filter)) {
      probes_ok = false;
    }
    else {
      const int channels = targets.channels_num;
      for (const int i : light.index_range()) {
        for (int k = 0; k < 3; k++) {
          light[i][k] = probe_result[int64_t(i) * channels + std::min(k, channels - 1)];
        }
      }
    }
    probe_seconds += BLI_time_now_seconds() - t_probes;
    return light;
  };

  double denoise_seconds = 0.0;
  Array<bool> hidden;
  bool counted_empty = false;
  const auto bake_layer = [&](const int group) -> ImBuf * {
    light_only(group, Lit::All);
    if (!bake(pixels, targets, result, all_light)) {
      return nullptr;
    }
    ImBuf *ibuf = IMB_allocImBuf(size, size, ImBufFlags::FloatData);
    float *px = ibuf->float_data_for_write();
    const int channels = targets.channels_num;
    for (size_t i = 0; i < pixels_num; i++) {
      for (int k = 0; k < 3; k++) {
        px[i * 4 + k] = result[int64_t(i) * channels + std::min(k, channels - 1)];
      }
      px[i * 4 + 3] = 1.0f;
    }
    /* Grow the charts into the gaps, then denoise. */
    Array<char> mask(int64_t(pixels_num), 0);
    RE_bake_mask_fill(pixels.data(), pixels_num, mask.data());
    if (!counted_empty) {
      counted_empty = true;
      int empty = 0;
      for (const Chart &chart : charts) {
        const int2 cells = chart_cells(chart, density, pad);
        bool any = false;
        for (int y = chart.pos.y; y < std::min(chart.pos.y + cells.y, size) && !any; y++) {
          for (int x = chart.pos.x; x < std::min(chart.pos.x + cells.x, size) && !any; x++) {
            any = mask[int64_t(y) * size + x] != 0;
          }
        }
        empty += any ? 0 : 1;
      }
      CLOG_INFO(&LOG, "Lightmap: %d of %d charts got no texel", empty, int(charts.size()));
    }
    smooth_narrow_charts(*ibuf, mask, hidden, charts, density, pad);
    if (sight.is_valid()) {
      replace_hidden_texels(*ibuf, hidden, mask, charts, density, pad);
    }
    mirror_margins(*ibuf, mask, charts, density, pad, pad * 8);
    const double t_denoise = BLI_time_now_seconds();
    denoise(*ibuf);
    denoise_seconds += BLI_time_now_seconds() - t_denoise;
    return ibuf;
  };

  const double t_bake = BLI_time_now_seconds();
  bool ok = false;
  if (bake_mesh) {
    RE_bake_pixels_populate(
        const_cast<Mesh *>(bake_mesh), pixels.data(), pixels_num, &targets, "LightUV", 0);
    if (sight.is_valid()) {
      const double t_hidden = BLI_time_now_seconds();
      hidden = find_hidden_texels(sight, *bake_mesh, pixels, charts, density, pad, size);
      CLOG_DEBUG(&LOG,
                 "Lightmap: %d texels out of sight, found in %.1fs",
                 int(std::count(hidden.begin(), hidden.end(), true)),
                 BLI_time_now_seconds() - t_hidden);
    }
    /* Not earlier: what is in sight is judged right at the rims. */
    keep_off_edges(*bake_mesh, pixels);
    ImBuf *glow = bake_layer(-1);
    ok = glow != nullptr;
    const bool any_sun = std::any_of(lamps.begin(), lamps.end(), is_sun);
    /* A wide sun's shadows are too soft for the page's own, but not for the points on detailed
     * objects. */
    r_lightmap.surface_has_suns = !dense_objects.is_empty() && any_sun &&
                                  std::all_of(lamps.begin(), lamps.end(), [&](const Lamp &lamp) {
                                    return !is_sun(lamp) ||
                                           reinterpret_cast<const Light *>(lamp.object->data)
                                                   ->sun_angle >= DEG2RADF(1.0f);
                                  });
    Array<float3> glow_all, glow_indirect;
    if (ok) {
      glow_all = bake_probes(-1, Lit::All, all_light);
      if (any_sun) {
        glow_indirect = bake_probes(-1, Lit::All, R_BAKE_PASS_FILTER_INDIRECT);
      }
    }
    for (const DenseObject &dense : dense_objects) {
      SurfaceLight &surface = r_lightmap.surface_light.lookup(dense.object);
      surface.values = Array<float3>(light_groups.groups.size() * surface.positions.size(),
                                     float3(0.0f));
    }
    for (const Span<const Object *> objects : {props.as_span(), reliefs.as_span()}) {
      for (const Object *ob : objects) {
        r_lightmap.prop_light.add(
            ob, Array<float3>(light_groups.groups.size() * 4, float3(0.0f)));
      }
    }
    for (const Object *ob : shining) {
      r_lightmap.back_light.add(ob,
                                Array<float3>(light_groups.groups.size() * 4, float3(0.0f)));
    }
    const auto add_glow = [&](ImBuf &ibuf, const float factor) {
      float *px = ibuf.float_data_for_write();
      const float *add = glow->float_data();
      for (size_t i = 0; i < pixels_num * 4; i++) {
        px[i] = i % 4 == 3 ? 1.0f : std::max(px[i] + add[i] * factor, 0.0f);
      }
    };
    for (const int g : light_groups.groups.index_range()) {
      if (!ok) {
        break;
      }
      const bool lit = g == light_groups.world ||
                       std::any_of(lamps.begin(), lamps.end(), [&](const Lamp &lamp) {
                         return lamp.group == g;
                       });
      ImBuf *&layer = light_groups.groups[g].ibuf;
      layer = lit ? bake_layer(g) : IMB_dupImBuf(glow);
      ok = layer != nullptr;
      if (ok && lit && g != light_groups.glow) {
        add_glow(*layer, -1.0f);
      }
      if (!ok || probes_num == 0) {
        continue;
      }
      /* Without the suns' direct light, which the page adds itself, with shadows. */
      bool suns = false, others = g == light_groups.world;
      for (const Lamp &lamp : lamps) {
        if (lamp.group == g) {
          (is_sun(lamp) ? suns : others) = true;
        }
      }
      Array<float3> light(probes_num, float3(0.0f));
      const auto add = [&](const Array<float3> &other, const float factor) {
        for (const int i : light.index_range()) {
          light[i] += other[i] * factor;
        }
      };
      if (others) {
        add(bake_probes(g, Lit::NoSuns, all_light), 1.0f);
        add(glow_all, -1.0f);
      }
      if (suns) {
        add(bake_probes(g, Lit::Suns, R_BAKE_PASS_FILTER_INDIRECT), 1.0f);
        add(glow_indirect, -1.0f);
      }
      if (g == light_groups.glow) {
        add(glow_all, 1.0f);
      }
      for (float3 &value : light) {
        value = math::max(value, float3(0.0f));
      }
      for (const int p : props.index_range()) {
        const Span<ProbePoint> points = probe_points_all.as_span().slice(p * probe_points,
                                                                         probe_points);
        const Span<float3> values = light.as_span().slice(p * probe_points, probe_points);
        r_lightmap.prop_light.lookup(props[p])
            .as_mutable_span()
            .slice(g * 4, 4)
            .copy_from(fit_probe(points, values));
      }
      const auto store_surfaces = [&]() {
        int64_t from = first_surface_point;
        for (const DenseObject &dense : dense_objects) {
          SurfaceLight &surface = r_lightmap.surface_light.lookup(dense.object);
          const int64_t num = surface.positions.size();
          surface.values.as_mutable_span().slice(g * num, num).copy_from(
              light.as_span().slice(from, num));
          from += num;
        }
      };
      /* What shines through from behind, direct sunlight always included. */
      const auto store_behind = [&]() {
        int64_t from = first_surface_behind;
        for (const DenseObject &dense : dense_objects) {
          SurfaceLight &surface = r_lightmap.surface_light.lookup(dense.object);
          const int64_t num = surface.positions.size();
          if (surface.back.is_empty()) {
            continue;
          }
          MutableSpan<float3> values = surface.values.as_mutable_span().slice(g * num, num);
          for (const int64_t i : values.index_range()) {
            const float3 ahead = dense.turned ? light[from + i] : values[i];
            const float3 behind = dense.turned ? values[i] : light[from + i];
            values[i] = ahead * surface.front[i] + behind * surface.back[i];
          }
          from += num;
        }
      };
      if (!r_lightmap.surface_has_suns) {
        store_surfaces();
      }
      if (suns && (r_lightmap.surface_has_suns || !reliefs.is_empty() || !shining.is_empty() ||
                   first_surface_behind < probe_points_all.size()))
      {
        add(bake_probes(g, Lit::Suns, R_BAKE_PASS_FILTER_DIRECT), 1.0f);
        add(glow_all, -1.0f);
        add(glow_indirect, 1.0f);
        for (float3 &value : light) {
          value = math::max(value, float3(0.0f));
        }
      }
      if (r_lightmap.surface_has_suns) {
        store_surfaces();
      }
      store_behind();
      for (const int s : shining.index_range()) {
        const IndexRange range(s * probe_points, probe_points);
        r_lightmap.back_light.lookup(shining[s])
            .as_mutable_span()
            .slice(g * 4, 4)
            .copy_from(fit_probe(shining_points.as_span().slice(range),
                                 light.as_span().slice(range.shift(first_shining_point))));
      }
      constexpr int relief_points = relief_places * relief_turns;
      for (const int r : reliefs.index_range()) {
        const IndexRange range(first_relief_point + r * relief_points, relief_points);
        r_lightmap.prop_light.lookup(reliefs[r])
            .as_mutable_span()
            .slice(g * 4, 4)
            .copy_from(fit_relief(probe_points_all.as_span().slice(range),
                                  light.as_span().slice(range)));
      }
    }
    if (glow) {
      IMB_freeImBuf(glow);
    }
  }

  /* Put the file back as it was. */
  scene_eval->world = world_eval;
  DEG_graph_free(bake_graph);
  BKE_id_delete(bmain, bake_ob);
  BKE_id_delete(bmain, mesh);
  metal_free.free();
  if (shining_ma) {
    BKE_id_delete(bmain, shining_ma);
  }
  DEG_relations_tag_update(bmain);
  if (has_samples) {
    rna_int(scene_ptr, "cycles.samples", nullptr, &samples);
  }
  if (has_denoising) {
    rna_bool(scene_ptr, "cycles.use_denoising", nullptr, &use_denoising);
  }
  STRNCPY(scene->r.engine, engine);

  if (!ok || !probes_ok) {
    /* The page estimates it from the baked surfaces then. */
    r_lightmap.prop_light.clear();
    r_lightmap.back_light.clear();
    r_lightmap.surface_light.clear();
  }
  for (SurfaceLight &surface : r_lightmap.surface_light.values()) {
    limit_outliers(surface);
    smooth_noise(surface);
  }
  if (ok && !probes_ok) {
    BKE_report(params.reports, RPT_WARNING, "Web Export: measuring the light on props failed");
  }
  if (!ok) {
    BKE_report(params.reports, RPT_WARNING, "Web Export: baking the light with Cycles failed");
    r_lightmap.corner_uvs.clear();
    return false;
  }
  for (const int s : sources.index_range()) {
    r_lightmap.corner_uvs.lookup(sources[s].object) = std::move(atlas_uvs[s]);
  }
  r_lightmap.surfaces = int(sources.size());
  r_lightmap.seconds = BLI_time_now_seconds() - t_start;
  CLOG_INFO(&LOG,
            "Lightmap: %d light groups, %d surfaces, %d charts (%.0f%% of the atlas), %.0f "
            "texels/m, %d props, layout %.1fs, bake and denoise %.1fs (denoise %.1fs, props %.1fs)",
            int(light_groups.groups.size()),
            int(sources.size()),
            int(charts.size()),
            100.0 * double(used_cells) / (double(size) * size),
            density,
            int(props.size()),
            t_bake - t_start,
            BLI_time_now_seconds() - t_bake,
            denoise_seconds,
            probe_seconds);
  return true;
}

/** \} */

}  // namespace io::web
