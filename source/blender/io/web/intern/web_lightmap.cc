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
#include "BKE_collection.hh"
#include "BKE_lib_id.hh"
#include "BKE_material.hh"
#include "BKE_mesh.h"
#include "BKE_mesh.hh"
#include "BKE_node_legacy_types.hh"
#include "BKE_object.hh"
#include "BKE_report.hh"
#include "BKE_scene.hh"

#include "BLI_disjoint_set.hh"
#include "BLI_map.hh"
#include "BLI_math_matrix.hh"
#include "BLI_math_vector.hh"
#include "BLI_string.hh"
#include "BLI_time.hh"
#include "BLI_vector.hh"

#include "DEG_depsgraph.hh"
#include "DEG_depsgraph_build.hh"
#include "DEG_depsgraph_query.hh"

#include "DNA_material_types.h"
#include "DNA_mesh_types.h"
#include "DNA_node_types.h"
#include "DNA_object_types.h"
#include "DNA_scene_types.h"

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

Lightmap::~Lightmap()
{
  if (ibuf) {
    IMB_freeImBuf(ibuf);
  }
}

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

static void make_charts(Source &src, Vector<Chart> &charts)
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
    for (const int f : faces.index_range()) {
      const Span<int> verts = corner_verts.slice(faces[f]);
      normal[f] = bke::mesh::face_normal_calc(src.positions, verts);
      area[f] = bke::mesh::face_area_calc(src.positions, verts);
      float longest = 1e-6f;
      for (const int i : verts.index_range()) {
        longest = std::max(longest,
                           math::distance(src.positions[verts[i]],
                                          src.positions[verts[(i + 1) % verts.size()]]));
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
            if (g == f || face_dir[g] == face_dir[f] || area[g] <= best_area) {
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
      else if (face_dir[edge_face[edge]] == face_dir[f]) {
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
      Vector<Group> &groups = planes.lookup_or_add_default({face_dir[f], level});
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
  const float2 e = chart.extent() * density;
  return int2(int(std::ceil(e.x)) + 1 + pad * 2, int(std::ceil(e.y)) + 1 + pad * 2);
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
    area += double(std::max(e.x, 1e-4f)) * double(std::max(e.y, 1e-4f));
  }
  Array<int> order(charts.size());
  for (const int i : order.index_range()) {
    order[i] = i;
  }
  std::sort(order.begin(), order.end(), [&](const int a, const int b) {
    return charts[a].extent().y > charts[b].extent().y;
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

/** One mesh holding every baked surface in world space, with the atlas as its "LightUV". */
static Mesh *join_sources(const Span<Source> sources,
                          const Span<Array<float2>> atlas_uvs,
                          const Span<Material *> materials,
                          const Map<const Material *, int> &material_slot)
{
  int verts = 0, faces_num = 0, corners = 0;
  for (const Source &src : sources) {
    verts += src.mesh->verts_num;
    faces_num += src.mesh->faces_num;
    corners += src.mesh->corners_num;
  }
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
    for (const int c : IndexRange(mesh.corners_num)) {
      corner_verts[c0 + c] = v0 + src_corner_verts[c];
      normals[c0 + c] = math::normalize(normal_matrix * src_normals[c]);
      uv_map.span[c0 + c] = src_uv.is_empty() ? float2(0.0f) : src_uv[c];
      light_uv.span[c0 + c] = atlas_uvs[s][c];
    }
    v0 += mesh.verts_num;
    f0 += mesh.faces_num;
    c0 += mesh.corners_num;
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

bool bake_lightmap(Main *bmain,
                   Scene *scene,
                   ViewLayer *view_layer,
                   Depsgraph *depsgraph,
                   const WebExportParams &params,
                   Lightmap &r_lightmap)
{
  const double t_start = BLI_time_now_seconds();
  const int size = std::clamp(params.lightmap_size, 256, 8192);

  /* Large, still, simple, opaque surfaces. Dense props, scattered copies and anything that moves
   * stay lit in real time. */
  Vector<Source> sources;
  DEGObjectIterSettings settings{};
  settings.depsgraph = depsgraph;
  settings.flags = DEG_ITER_OBJECT_FLAG_LINKED_DIRECTLY | DEG_ITER_OBJECT_FLAG_LINKED_VIA_SET |
                   DEG_ITER_OBJECT_FLAG_VISIBLE | DEG_ITER_OBJECT_FLAG_DUPLI;
  DEG_OBJECT_ITER_BEGIN (&settings, ob_eval) {
    if (ob_eval->base_flag & BASE_FROM_DUPLI) {
      continue;
    }
    if (params.export_selected_objects && !(ob_eval->base_flag & BASE_SELECTED)) {
      continue;
    }
    Object *ob = DEG_get_original(ob_eval);
    if (params.export_animation && BKE_object_moves_in_time(ob, true)) {
      continue;
    }
    const Mesh *mesh = BKE_object_get_evaluated_mesh(ob_eval);
    if (mesh == nullptr || mesh->faces_num == 0 || r_lightmap.corner_uvs.contains(ob)) {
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
    if (see_through) {
      continue;
    }
    src.positions.reinitialize(mesh->verts_num);
    const Span<float3> local = mesh->vert_positions();
    for (const int v : local.index_range()) {
      src.positions[v] = math::transform_point(src.matrix, local[v]);
    }
    double area = 0.0;
    const OffsetIndices faces = mesh->faces();
    const Span<int> corner_verts = mesh->corner_verts();
    for (const int f : faces.index_range()) {
      area += bke::mesh::face_area_calc(src.positions, corner_verts.slice(faces[f]));
    }
    const double tris = double(mesh->corner_tris().size());
    if (area < params.lightmap_min_area || tris / std::max(area, 1e-6) > 5000.0) {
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
  Vector<Chart> charts;
  for (Source &src : sources) {
    const int before = int(charts.size());
    make_charts(src, charts);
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
      float2 p = src.plane[c] - chart.min;
      if (chart.turned) {
        std::swap(p.x, p.y);
      }
      uvs[c] = (float2(chart.pos) + float(pad) + 0.5f + p * density) / float(size);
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
  Mesh *joined = join_sources(sources, atlas_uvs, materials, material_slot);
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

  bool ok = false;
  const double t_bake = BLI_time_now_seconds();
  if (bake_mesh) {
    RE_bake_pixels_populate(
        const_cast<Mesh *>(bake_mesh), pixels.data(), pixels_num, &targets, "LightUV");
    Render *re = RE_NewSceneRender(scene);
    RE_bake_engine_set_engine_parameters(re, bmain, scene);
    if (RE_bake_has_engine(re)) {
      ok = RE_bake_engine(re,
                          bake_graph,
                          bake_eval,
                          0,
                          pixels.data(),
                          &targets,
                          SCE_PASS_DIFFUSE_COLOR,
                          R_BAKE_PASS_FILTER_DIRECT | R_BAKE_PASS_FILTER_INDIRECT,
                          result.data());
    }
  }

  ImBuf *ibuf = nullptr;
  if (ok) {
    ibuf = IMB_allocImBuf(size, size, ImBufFlags::FloatData);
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
    const float uv_offset[2] = {0.0f, 0.0f};
    RE_bake_margin(ibuf, mask.data(), pad * 8, R_BAKE_EXTEND, bake_mesh, "LightUV", uv_offset);
  }

  /* Put the file back as it was. */
  DEG_graph_free(bake_graph);
  BKE_id_delete(bmain, bake_ob);
  BKE_id_delete(bmain, mesh);
  DEG_relations_tag_update(bmain);
  if (has_samples) {
    rna_int(scene_ptr, "cycles.samples", nullptr, &samples);
  }
  STRNCPY(scene->r.engine, engine);

  if (!ok) {
    BKE_report(params.reports, RPT_WARNING, "Web Export: baking the light with Cycles failed");
    r_lightmap.corner_uvs.clear();
    return false;
  }
  const double t_denoise = BLI_time_now_seconds();
  denoise(*ibuf);

  for (const int s : sources.index_range()) {
    r_lightmap.corner_uvs.lookup(sources[s].object) = std::move(atlas_uvs[s]);
  }
  r_lightmap.ibuf = ibuf;
  r_lightmap.surfaces = int(sources.size());
  r_lightmap.seconds = BLI_time_now_seconds() - t_start;
  CLOG_INFO(&LOG,
            "Lightmap: %d surfaces, %d charts (%.0f%% of the atlas), %.0f texels/m, layout %.1fs, bake %.1fs, "
            "denoise %.1fs",
            int(sources.size()),
            int(charts.size()),
            100.0 * double(used_cells) / (double(size) * size),
            density,
            t_bake - t_start,
            t_denoise - t_bake,
            BLI_time_now_seconds() - t_denoise);
  return true;
}

/** \} */

}  // namespace io::web
