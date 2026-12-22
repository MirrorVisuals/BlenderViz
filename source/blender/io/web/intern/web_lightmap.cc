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
#include "BKE_node_legacy_types.hh"
#include "BKE_object.hh"
#include "BKE_report.hh"
#include "BKE_scene.hh"

#include "BLI_disjoint_set.hh"
#include "BLI_kdopbvh.hh"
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

/** Glass, cut-outs and see-through surfaces: light passes them, so they stay real-time. */
static bool is_see_through(const Material *ma)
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
 */
static Array<Array<bool>> find_seen_faces(const Span<Source> sources, const Sight &sight)
{
  Array<Array<bool>> seen(sources.size());
  for (const int s : sources.index_range()) {
    seen[s] = Array<bool>(sources[s].mesh->faces_num, true);
  }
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

static void make_charts(Source &src, const Span<bool> seen, Vector<Chart> &charts)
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
 */
static void find_probe_points(const Mesh &mesh,
                              const float4x4 &matrix,
                              const float lift,
                              Vector<ProbePoint> &r_points)
{
  if (std::abs(math::determinant(float3x3(matrix))) < 1e-18f) {
    return;
  }
  float3 min(FLT_MAX), max(-FLT_MAX);
  for (const float3 &co : mesh.vert_positions()) {
    math::min_max(math::transform_point(matrix, co), min, max);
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
  for (int i = 1; i <= probe_points * 16 && points.size() < probe_points; i++) {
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

/**
 * One mesh holding every baked surface in world space, with the atlas as its "LightUV". A tiny
 * triangle per probe point comes last, outside the atlas.
 */
static Mesh *join_sources(const Span<Source> sources,
                          const Span<Array<float2>> atlas_uvs,
                          const Span<Material *> materials,
                          const Map<const Material *, int> &material_slot,
                          const Span<ProbePoint> probes,
                          const int probe_material)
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
  for (const ProbePoint &probe : probes) {
    const float3 side = math::normalize(math::orthogonal(probe.normal));
    const float3 up = math::cross(probe.normal, side);
    const float3 center = probe.position + probe.normal * 0.002f;
    face_offsets[f0] = c0;
    material_index.span[f0] = probe_material;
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
 * Texels nobody can see, of faces that are partly in sight: the top of a skirting board goes on
 * behind the plaster, where daylight may come in. Texels that are partly in sight themselves get
 * baked at a point that is, instead of all over.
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
        return sight.sees(point + normal * 0.002f, normal, eye);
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

      /* Where that changes, or the surface ends, look at eight more points, as far as
       * the bake spreads its samples. */
      threading::parallel_for(IndexRange(dim.y), 16, [&](const IndexRange rows) {
        int eye = 0;
        for (const int y : rows) {
          for (int x = 0; x < dim.x; x++) {
            const int64_t at = int64_t(y) * dim.x + x;
            if (center[at] == 0) {
              continue;
            }
            bool closer = false;
            for (int v = std::max(y - 1, 0); v <= std::min(y + 1, dim.y - 1) && !closer; v++) {
              for (int u = std::max(x - 1, 0); u <= std::min(x + 1, dim.x - 1); u++) {
                closer |= center[int64_t(v) * dim.x + u] != center[at];
              }
            }
            BakePixel &pixel = pixel_at(x, y);
            bool any = center[at] == 2;
            if (closer) {
              float2 in_sight = float2(pixel.uv);
              bool all = any;
              for (int i = 0; i < 9; i++) {
                const float2 uv = uv_at(pixel, float2(float(i % 3 - 1), float(i / 3 - 1)) * 0.49f);
                if (i == 4 || uv.x < 0.0f || uv.y < 0.0f || uv.x + uv.y > 1.0f) {
                  continue;
                }
                if (!sees(pixel, uv, eye)) {
                  all = false;
                }
                else if (!any) {
                  in_sight = uv;
                  any = true;
                }
              }
              if (any && !all) {
                copy_v2_v2(pixel.uv, in_sight);
                pixel.du_dx = pixel.du_dy = pixel.dv_dx = pixel.dv_dy = 0.0f;
              }
            }
            hidden[int64_t(begin.y + y) * size + begin.x + x] = !any;
          }
        }
      });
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
 * Smooth the noise in narrow charts (door rails, trims, shelf edges). They are only a few texels
 * wide, so the denoiser takes their noise for detail. Each is averaged within itself; steps much
 * stronger than noise, such as shadow edges, stay.
 */
static void smooth_narrow_charts(ImBuf &ibuf,
                                 const Span<char> mask,
                                 const Span<Chart> charts,
                                 const float density,
                                 const int pad)
{
  constexpr int narrow = 56, reach_long = 24, reach_short = 8;
  const int size = ibuf.x;
  float *px = ibuf.float_data_for_write();
  threading::parallel_for(charts.index_range(), 16, [&](const IndexRange range) {
    Vector<float3> color;
    Vector<float> level, guide;
    for (const int c : range) {
      const int2 cells = chart_cells(charts[c], density, pad);
      if (std::min(cells.x, cells.y) - 2 * pad > narrow) {
        continue;
      }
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
              mask[at] ? std::log2(1.0f + 1e4f * math::reduce_add(math::max(value, float3(0.0f)))) :
                         -1.0f;
        }
      }
      /* Steps are judged on the median around: single texels are all noise, and an average would
       * let sunlight outside a wall spread into the room. */
      guide = level;
      for (int y = 0; y < extent.y; y++) {
        for (int x = 0; x < extent.x; x++) {
          if (level[int64_t(y) * extent.x + x] < 0.0f) {
            continue;
          }
          float around[49];
          int num = 0;
          for (int v = std::max(y - 3, 0); v <= std::min(y + 3, extent.y - 1); v++) {
            for (int u = std::max(x - 3, 0); u <= std::min(x + 3, extent.x - 1); u++) {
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
      const int reach_x = extent.x >= extent.y ? reach_long : reach_short;
      const int reach_y = extent.x >= extent.y ? reach_short : reach_long;
      for (int y = 0; y < extent.y; y++) {
        for (int x = 0; x < extent.x; x++) {
          const float here = guide[int64_t(y) * extent.x + x];
          if (here < 0.0f) {
            continue;
          }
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
  DEGObjectIterSettings settings{};
  settings.depsgraph = depsgraph;
  settings.flags = DEG_ITER_OBJECT_FLAG_LINKED_DIRECTLY | DEG_ITER_OBJECT_FLAG_LINKED_VIA_SET |
                   DEG_ITER_OBJECT_FLAG_VISIBLE | DEG_ITER_OBJECT_FLAG_DUPLI;
  const Map<const Object *, float> fur = find_fur(settings);
  DEG_OBJECT_ITER_BEGIN (&settings, ob_eval) {
    if (ob_eval->base_flag & BASE_FROM_DUPLI) {
      continue;
    }
    if (params.export_selected_objects && !(ob_eval->base_flag & BASE_SELECTED)) {
      continue;
    }
    Object *ob = DEG_get_original(ob_eval);
    const Mesh *mesh = BKE_object_get_evaluated_mesh(ob_eval);
    if (mesh == nullptr || mesh->faces_num == 0 || r_lightmap.corner_uvs.contains(ob)) {
      continue;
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
    bool see_through = false;
    for (int i = 0; i < mat_count; i++) {
      Material *ma = BKE_object_material_get_eval(ob_eval, short(i + 1));
      src.materials.append(ma ? DEG_get_original(ma) : nullptr);
      see_through |= is_see_through(ma);
    }
    src.positions.reinitialize(mesh->verts_num);
    const Span<float3> local = mesh->vert_positions();
    for (const int v : local.index_range()) {
      src.positions[v] = math::transform_point(src.matrix, local[v]);
    }
    if (see_through) {
      add_prop();
      panes.append(std::move(src));
      continue;
    }
    double area = 0.0;
    const OffsetIndices faces = mesh->faces();
    const Span<int> corner_verts = mesh->corner_verts();
    for (const int f : faces.index_range()) {
      area += bke::mesh::face_area_calc(src.positions, corner_verts.slice(faces[f]));
    }
    const double tris = double(mesh->corner_tris().size());
    /* Long trims (cornices, shelves, skirting) are baked even when they have little surface: one
     * average can't describe them, least of all when their ends go through a wall. */
    float3 min(FLT_MAX), max(-FLT_MAX);
    for (const float3 &co : src.positions) {
      math::min_max(co, min, max);
    }
    const bool is_long = math::reduce_max(max - min) > 0.75f && area > 0.1;
    if ((area < params.lightmap_min_area && !is_long) || tris / std::max(area, 1e-6) > 5000.0) {
      add_prop();
      continue;
    }
    sources.append(std::move(src));
    r_lightmap.corner_uvs.add(ob, {});
  }
  DEG_OBJECT_ITER_END;

  if (sources.is_empty()) {
    BKE_report(params.reports, RPT_WARNING, "Web Export: no surfaces large enough to bake light");
    r_lightmap.corner_uvs.clear();
    return false;
  }

  /* Atlas. Two texels of padding per side at 4096, so filtering and denoising stay inside. */
  Array<Array<bool>> seen;
  Sight sight;
  if (scene->camera) {
    const Object *camera = DEG_get_evaluated(depsgraph, scene->camera);
    sight.init(sources, panes, camera->object_to_world().location());
    seen = find_seen_faces(sources, sight);
  }
  panes.clear();
  CLOG_DEBUG(&LOG, "Lightmap: visible faces found in %.1fs", BLI_time_now_seconds() - t_start);
  Vector<Chart> charts;
  for (const int s : sources.index_range()) {
    Source &src = sources[s];
    const int before = int(charts.size());
    if (seen.is_empty()) {
      make_charts(src, Array<bool>(src.mesh->faces_num, true), charts);
    }
    else {
      make_charts(src, seen[s], charts);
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
  Mesh *joined = join_sources(
      sources, atlas_uvs, materials, material_slot, probe_points_all, probe_material);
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
    if (sight.is_valid()) {
      replace_hidden_texels(*ibuf, hidden, mask, charts, density, pad);
    }
    smooth_narrow_charts(*ibuf, mask, charts, density, pad);
    const float uv_offset[2] = {0.0f, 0.0f};
    RE_bake_margin(ibuf, mask.data(), pad * 8, R_BAKE_EXTEND, bake_mesh, "LightUV", uv_offset);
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
    ImBuf *glow = bake_layer(-1);
    ok = glow != nullptr;
    const bool any_sun = std::any_of(lamps.begin(), lamps.end(), is_sun);
    Array<float3> glow_all, glow_indirect;
    if (ok) {
      glow_all = bake_probes(-1, Lit::All, all_light);
      if (any_sun) {
        glow_indirect = bake_probes(-1, Lit::All, R_BAKE_PASS_FILTER_INDIRECT);
      }
    }
    for (const Object *ob : props) {
      r_lightmap.prop_light.add(
          ob, Array<float3>(light_groups.groups.size() * 4, float3(0.0f)));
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
