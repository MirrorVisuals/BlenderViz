/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup modifiers
 */

#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstring>
#include <optional>
#include <string>
#include <utility>

#include "BLI_array.hh"
#include "BLI_listbase.hh"
#include "BLI_math_vector.hh"
#include "BLI_set.hh"
#include "BLI_string.hh"
#include "BLI_task.hh"

#include "DNA_mesh_types.h"
#include "DNA_meshdata_types.h"
#include "DNA_object_types.h"

#include "BKE_attribute.hh"
#include "BKE_customdata.hh"
#include "BKE_deform.hh"
#include "BKE_library.hh"
#include "BKE_mesh.hh"
#include "BKE_stable_id_mesh.hh"

#include "MEM_guardedalloc.h"

#include "MOD_edit_mode.hh"
#include "MOD_edit_mode_layers.hh"

namespace blender::edit_mode {

using bke::AttrDomain;
using bke::AttrType;

/* -------------------------------------------------------------------- */
/** \name Stored format
 *
 * ints = [version, layers, then per layer: header, name, fill value (added attributes), keys of
 * the items, values of the items]. Values are the bytes of the attribute type, padded to ints.
 * \{ */

static constexpr int FORMAT_VERSION = 1;
static constexpr int HEADER_SIZE = 7;
/** Value of a vertex that is not in the vertex group. */
static constexpr float NOT_IN_GROUP = -1.0f;

enum class LayerKind : int { Attribute = 0, VertexGroup = 1 };

enum LayerFlag {
  /** Not in the mesh that arrived at the session: the level creates it. */
  LAYER_ADDED = (1 << 0),
  LAYER_REMOVED = (1 << 1),
  /** An added vertex group that is in the list of the object: when it is removed there, the level
   * does not bring it back. */
  LAYER_IN_BASE = (1 << 2),
  /** A UV map that was made the active one, or the one used for rendering, in the session. */
  LAYER_UV_ACTIVE = (1 << 3),
  LAYER_UV_DEFAULT = (1 << 4),
};

struct Layer {
  LayerKind kind = LayerKind::Attribute;
  int flag = 0;
  AttrDomain domain = AttrDomain::Point;
  AttrType type = AttrType::Float;
  std::string name;
  int value_size = 1;
  int items_num = 0;
  Vector<int> fill;
  Vector<int> keys;
  Vector<int> values;

  bool same_layer(const Layer &other) const
  {
    return kind == other.kind && name == other.name;
  }
  bool same_format(const Layer &other) const
  {
    return same_layer(other) && domain == other.domain && type == other.type;
  }
};

/** Identifies an element: the ID of a vertex or face, the IDs of the vertices of an edge (sorted),
 * or the IDs of the face and vertex of a corner. */
using ElementKey = std::pair<uint64_t, uint64_t>;

static int key_size(const AttrDomain domain)
{
  return ELEM(domain, AttrDomain::Point, AttrDomain::Face) ? 2 : 4;
}

static bool is_mesh_domain(const int domain)
{
  return ELEM(domain,
              int(AttrDomain::Point),
              int(AttrDomain::Edge),
              int(AttrDomain::Face),
              int(AttrDomain::Corner));
}

static uint64_t to_u64(const int lo, const int hi)
{
  return StableID{uint32_t(lo), uint32_t(hi)}.as_u64();
}

static void append_u64(Vector<int> &ints, const uint64_t key)
{
  ints.append(int(uint32_t(key)));
  ints.append(int(uint32_t(key >> 32)));
}

static void append_key(Layer &layer, const ElementKey &key)
{
  append_u64(layer.keys, key.first);
  if (key_size(layer.domain) == 4) {
    append_u64(layer.keys, key.second);
  }
  layer.items_num++;
}

static ElementKey item_key(const Layer &layer, const int i)
{
  const int size = key_size(layer.domain);
  const int *key = layer.keys.data() + int64_t(i) * size;
  return {to_u64(key[0], key[1]), size == 4 ? to_u64(key[2], key[3]) : 0};
}

static Span<int> item_value(const Layer &layer, const int i)
{
  return layer.values.as_span().slice(int64_t(i) * layer.value_size, layer.value_size);
}

static int name_size(const int length)
{
  return (length + 3) / 4;
}

/** Position of the parts of a stored layer, or nothing when the data is not valid. */
struct LayerRange {
  int64_t name, fill, keys, values, end;
};

static std::optional<LayerRange> layer_range(const Span<int> ints, const int64_t start)
{
  if (start + HEADER_SIZE > ints.size()) {
    return std::nullopt;
  }
  const int flag = ints[start + 1];
  const int domain = ints[start + 2];
  const int length = ints[start + 4];
  const int value_size = ints[start + 5];
  const int items_num = ints[start + 6];
  if (!is_mesh_domain(domain) || length <= 0 || length > 1024 || value_size <= 0 ||
      value_size > 16 || items_num < 0)
  {
    return std::nullopt;
  }
  LayerRange range;
  range.name = start + HEADER_SIZE;
  range.fill = range.name + name_size(length);
  range.keys = range.fill + ((flag & LAYER_ADDED) ? value_size : 0);
  range.values = range.keys + int64_t(items_num) * key_size(AttrDomain(domain));
  range.end = range.values + int64_t(items_num) * value_size;
  if (range.end > ints.size()) {
    return std::nullopt;
  }
  return range;
}

static bool has_layers(const Span<int> ints)
{
  return ints.size() > 2 && ints[0] == FORMAT_VERSION;
}

static Vector<Layer> decode(const Span<int> ints)
{
  Vector<Layer> layers;
  if (!has_layers(ints)) {
    return layers;
  }
  int64_t start = 2;
  for (int r = 0; r < ints[1]; r++) {
    const std::optional<LayerRange> range = layer_range(ints, start);
    if (!range) {
      break;
    }
    Layer layer;
    layer.kind = LayerKind(ints[start]);
    layer.flag = ints[start + 1];
    layer.domain = AttrDomain(ints[start + 2]);
    layer.type = AttrType(ints[start + 3]);
    layer.name = std::string(reinterpret_cast<const char *>(ints.data() + range->name),
                             size_t(ints[start + 4]));
    layer.value_size = ints[start + 5];
    layer.items_num = ints[start + 6];
    layer.fill.extend(ints.slice(range->fill, range->keys - range->fill));
    layer.keys.extend(ints.slice(range->keys, range->values - range->keys));
    layer.values.extend(ints.slice(range->values, range->end - range->values));
    layers.append(std::move(layer));
    start = range->end;
  }
  return layers;
}

static Vector<int> encode(const Span<Layer> layers)
{
  Vector<int> ints;
  if (layers.is_empty()) {
    return ints;
  }
  ints.extend({FORMAT_VERSION, int(layers.size())});
  for (const Layer &layer : layers) {
    const int length = int(layer.name.size());
    ints.extend({int(layer.kind),
                 layer.flag,
                 int(layer.domain),
                 int(layer.type),
                 length,
                 layer.value_size,
                 layer.items_num});
    const int64_t name = ints.size();
    ints.append_n_times(0, name_size(length));
    memcpy(ints.data() + name, layer.name.data(), size_t(length));
    if (layer.flag & LAYER_ADDED) {
      ints.extend(layer.fill);
    }
    ints.extend(layer.keys);
    ints.extend(layer.values);
  }
  return ints;
}

int layers_count(const Span<int> ints)
{
  if (!has_layers(ints)) {
    return 0;
  }
  int64_t start = 2;
  int count = 0;
  for (int r = 0; r < ints[1]; r++) {
    const std::optional<LayerRange> range = layer_range(ints, start);
    if (!range) {
      break;
    }
    count += ints[start + 6] + ((ints[start + 1] & (LAYER_ADDED | LAYER_REMOVED | LAYER_UV_ACTIVE |
                                                    LAYER_UV_DEFAULT)) ?
                                    1 :
                                    0);
    start = range->end;
  }
  return count;
}

void layers_rename_ids(MutableSpan<int> ints,
                       const Map<uint64_t, StableID> &verts,
                       const Map<uint64_t, StableID> &faces)
{
  if (!has_layers(ints)) {
    return;
  }
  auto rename = [&](const int64_t i, const Map<uint64_t, StableID> &renamed) {
    if (const StableID *id = renamed.lookup_ptr(to_u64(ints[i], ints[i + 1]))) {
      ints[i] = int(id->lo);
      ints[i + 1] = int(id->hi);
    }
  };
  int64_t start = 2;
  for (int r = 0; r < ints[1]; r++) {
    const std::optional<LayerRange> range = layer_range(ints, start);
    if (!range) {
      return;
    }
    const AttrDomain domain = AttrDomain(ints[start + 2]);
    const bool face_first = ELEM(domain, AttrDomain::Face, AttrDomain::Corner);
    for (int64_t i = range->keys; i < range->values; i += key_size(domain)) {
      rename(i, face_first ? faces : verts);
      if (key_size(domain) == 4) {
        rename(i + 2, verts);
      }
    }
    start = range->end;
  }
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Elements
 * \{ */

static Array<ElementKey> calc_keys(const Mesh &mesh,
                                   const AttrDomain domain,
                                   const Span<StableID> vert_ids,
                                   const Span<StableID> face_ids)
{
  Array<ElementKey> keys(mesh.attributes().domain_size(domain));
  switch (domain) {
    case AttrDomain::Point:
    case AttrDomain::Face: {
      const Span<StableID> ids = domain == AttrDomain::Point ? vert_ids : face_ids;
      threading::parallel_for(keys.index_range(), 8192, [&](const IndexRange range) {
        for (const int64_t i : range) {
          keys[i] = {ids[i].as_u64(), 0};
        }
      });
      break;
    }
    case AttrDomain::Edge: {
      const Span<int2> edges = mesh.edges();
      threading::parallel_for(keys.index_range(), 8192, [&](const IndexRange range) {
        for (const int64_t i : range) {
          const uint64_t a = vert_ids[edges[i][0]].as_u64();
          const uint64_t b = vert_ids[edges[i][1]].as_u64();
          keys[i] = a < b ? ElementKey(a, b) : ElementKey(b, a);
        }
      });
      break;
    }
    case AttrDomain::Corner: {
      const OffsetIndices<int> faces = mesh.faces();
      const Span<int> corner_verts = mesh.corner_verts();
      threading::parallel_for(faces.index_range(), 4096, [&](const IndexRange range) {
        for (const int64_t f : range) {
          for (const int corner : faces[f]) {
            keys[corner] = {face_ids[f].as_u64(), vert_ids[corner_verts[corner]].as_u64()};
          }
        }
      });
      break;
    }
    default:
      break;
  }
  return keys;
}

/** Keys of the elements of a mesh, made when they are first asked for. */
class MeshKeys {
 public:
  MeshKeys(const Mesh &mesh, const Span<StableID> vert_ids, const Span<StableID> face_ids)
      : mesh_(mesh), vert_ids_(vert_ids), face_ids_(face_ids)
  {
  }

  Span<ElementKey> get(const AttrDomain domain)
  {
    std::optional<Array<ElementKey>> &keys = keys_[int(domain)];
    if (!keys) {
      keys = calc_keys(mesh_, domain, vert_ids_, face_ids_);
    }
    return *keys;
  }

 private:
  const Mesh &mesh_;
  Span<StableID> vert_ids_;
  Span<StableID> face_ids_;
  std::array<std::optional<Array<ElementKey>>, ATTR_DOMAIN_NUM> keys_;
};

/**
 * For every element the index of the wanted key it has, or -1. The keys are usually in the order
 * of the elements; a table is only made when they are not. Returns the number of keys found.
 */
static int find_wanted(const Span<ElementKey> elements,
                       const int64_t wanted_num,
                       const FunctionRef<ElementKey(int)> wanted,
                       Array<int> &r_found)
{
  r_found.reinitialize(elements.size());
  r_found.fill(-1);
  int next = 0;
  for (int64_t i = 0; i < elements.size() && next < wanted_num; i++) {
    if (elements[i] == wanted(next)) {
      r_found[i] = next++;
    }
  }
  if (next == wanted_num) {
    return next;
  }
  Map<ElementKey, int> index_of;
  index_of.reserve(wanted_num);
  for (const int i : IndexRange(wanted_num)) {
    index_of.add(wanted(i), i);
  }
  std::atomic<int> found = 0;
  threading::parallel_for(elements.index_range(), 4096, [&](const IndexRange range) {
    int local = 0;
    for (const int64_t i : range) {
      r_found[i] = index_of.lookup_default(elements[i], -1);
      local += r_found[i] != -1;
    }
    found += local;
  });
  return found;
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Layers of a mesh
 * \{ */

/** Which vertices of a UV map are pinned: internal data, but made by the user. */
static bool is_uv_pin(const StringRef name)
{
  return name.startswith("." UV_PINNED_NAME ".");
}

/** Whether edits of an attribute are not stored here: internal data and data that the level stores
 * in another way. */
static bool is_skipped(const bke::AttributeIter &iter)
{
  const StringRef name = iter.name;
  if (!iter.storage_type) {
    return true; /* Vertex groups are stored by themselves. */
  }
  return (name.startswith(".") && !is_uv_pin(name)) || iter.data_type == AttrType::String ||
         !is_mesh_domain(int(iter.domain)) ||
         ELEM(name,
              "position",
              "bevel_weight_vert",
              "crease_vert",
              "bevel_weight_edge",
              "crease_edge",
              "sharp_edge",
              "uv_seam",
              "material_index",
              "sharp_face",
              SESSION_ATTR_VERT_ID_LO,
              SESSION_ATTR_VERT_ID_HI,
              SESSION_ATTR_FACE_ID_LO,
              SESSION_ATTR_FACE_ID_HI);
}

static int value_size_of(const AttrType type)
{
  return (int(bke::attribute_type_to_cpp_type(type).size) + 3) / 4;
}

static float group_weight(const MDeformVert &dvert, const int group)
{
  const MDeformWeight *dw = BKE_defvert_find_index(&dvert, group);
  return dw ? dw->weight : NOT_IN_GROUP;
}

static bool group_has_weights(const Mesh &mesh, const StringRef name)
{
  const int group = BKE_id_defgroup_name_index(&mesh.id, name);
  if (group == -1) {
    return false;
  }
  for (const MDeformVert &dvert : mesh.deform_verts()) {
    if (BKE_defvert_find_index(&dvert, group)) {
      return true;
    }
  }
  return false;
}

static void append_group_changes(Layer &layer,
                                 const Span<ElementKey> keys,
                                 const Span<MDeformVert> dverts,
                                 const int group,
                                 const Span<MDeformVert> baseline_dverts,
                                 const int baseline_group,
                                 const Span<int> baseline_of)
{
  for (const int64_t v : keys.index_range()) {
    const float weight = dverts.is_empty() ? NOT_IN_GROUP : group_weight(dverts[v], group);
    const int b = baseline_of.is_empty() ? int(v) : baseline_of[v];
    const float before = (baseline_group == -1 || b == -1 || baseline_dverts.is_empty()) ?
                             NOT_IN_GROUP :
                             group_weight(baseline_dverts[b], baseline_group);
    if (std::abs(weight - before) > 1e-6f) {
      append_key(layer, keys[v]);
      int value;
      memcpy(&value, &weight, sizeof(int));
      layer.values.append(value);
    }
  }
}

/**
 * Edit Mode computes the custom normals of the whole mesh again when its topology changes, which
 * rounds them differently (by much less than 0.1 degrees). Those are not edits.
 */
static bool custom_normals_almost_equal(const void *a, const void *b)
{
  const short2 &value_a = *static_cast<const short2 *>(a);
  const short2 &value_b = *static_cast<const short2 *>(b);
  return std::abs(int(value_a.x) - int(value_b.x)) <= 16 &&
         std::abs(int(value_a.y) - int(value_b.y)) <= 16;
}

Vector<int> layers_compute(const Mesh &baseline,
                           const Mesh &before,
                           const Mesh &edited,
                           const Span<StableID> edited_vert_ids,
                           const Span<StableID> edited_face_ids,
                           const Mesh *base,
                           const Span<int> old_ints)
{
  using namespace bke::stable_id;
  if (edited_vert_ids.size() != edited.verts_num || edited_face_ids.size() != edited.faces_num) {
    return Vector<int>(old_ints);
  }
  const Array<StableID> baseline_vert_ids = read_or_make_root_ids(baseline, AttrDomain::Point);
  const Array<StableID> baseline_face_ids = read_or_make_root_ids(baseline, AttrDomain::Face);
  MeshKeys edited_keys(edited, edited_vert_ids, edited_face_ids);
  MeshKeys baseline_keys(baseline, baseline_vert_ids, baseline_face_ids);

  /* Element of the baseline for every element of the session, empty when they are the same. */
  std::array<std::optional<Array<int>>, ATTR_DOMAIN_NUM> baseline_of;
  auto get_baseline_of = [&](const AttrDomain domain) -> Span<int> {
    std::optional<Array<int>> &map = baseline_of[int(domain)];
    if (!map) {
      const Span<ElementKey> keys = baseline_keys.get(domain);
      map.emplace();
      if (edited_keys.get(domain) != keys) {
        find_wanted(
            edited_keys.get(domain), keys.size(), [&](const int i) { return keys[i]; }, *map);
      }
    }
    return *map;
  };

  Vector<Layer> layers;
  Vector<Layer> old_layers = decode(old_ints);

  /* Vertex groups. */
  const Span<MDeformVert> dverts = edited.deform_verts();
  const Span<MDeformVert> baseline_dverts = baseline.deform_verts();
  int group_index = 0;
  for (const bDeformGroup &group : edited.vertex_group_names) {
    const int index = group_index++;
    if (STREQ(group.name, SELECTION_VERTEX_GROUP)) {
      continue; /* Made from the stored selection. */
    }
    Layer layer;
    layer.kind = LayerKind::VertexGroup;
    layer.name = group.name;
    const int baseline_group = BKE_id_defgroup_name_index(&baseline.id, layer.name);
    if (baseline_group == -1) {
      layer.flag = LAYER_ADDED;
      layer.fill.append(0);
      if (base && BKE_id_defgroup_name_index(&base->id, layer.name) != -1) {
        layer.flag |= LAYER_IN_BASE;
      }
    }
    else if (!group_has_weights(edited, layer.name) &&
             std::any_of(old_layers.begin(),
                         old_layers.end(),
                         [&](const Layer &old) {
                           return old.same_layer(layer) && (old.flag & LAYER_REMOVED);
                         }))
    {
      /* Removed before, only its name is left (see #apply_vertex_group). */
      layer.flag = LAYER_REMOVED;
      layers.append(std::move(layer));
      continue;
    }
    if (!dverts.is_empty() || !baseline_dverts.is_empty()) {
      append_group_changes(layer,
                           edited_keys.get(AttrDomain::Point),
                           dverts,
                           index,
                           baseline_dverts,
                           baseline_group,
                           get_baseline_of(AttrDomain::Point));
    }
    if (layer.items_num > 0 || (layer.flag & LAYER_ADDED)) {
      layers.append(std::move(layer));
    }
  }
  for (const bDeformGroup &group : baseline.vertex_group_names) {
    if (!STREQ(group.name, SELECTION_VERTEX_GROUP) &&
        BKE_id_defgroup_name_index(&edited.id, group.name) == -1)
    {
      Layer layer;
      layer.kind = LayerKind::VertexGroup;
      layer.flag = LAYER_REMOVED;
      layer.name = group.name;
      layers.append(std::move(layer));
    }
  }

  /* Attributes. */
  const bke::AttributeAccessor attributes = edited.attributes();
  const bke::AttributeAccessor baseline_attributes = baseline.attributes();
  attributes.foreach_attribute([&](const bke::AttributeIter &iter) {
    if (is_skipped(iter)) {
      return;
    }
    const GVArraySpan values = *iter.get();
    const CPPType &type = values.type();
    Layer layer;
    layer.name = iter.name;
    layer.domain = iter.domain;
    layer.type = iter.data_type;
    layer.value_size = value_size_of(iter.data_type);
    const bke::GAttributeReader baseline_attr = baseline_attributes.lookup(iter.name);
    const bool added = !baseline_attr || baseline_attr.domain != iter.domain ||
                       baseline_attr.varray.type() != type;
    GVArraySpan baseline_values;
    Span<int> elements;
    if (added) {
      /* Most values are often the same (e.g. a new color attribute): only the others are items. */
      layer.flag = LAYER_ADDED;
      layer.fill.append_n_times(0, layer.value_size);
      memcpy(layer.fill.data(),
             values.is_empty() ? type.default_value() : values[0],
             size_t(type.size));
    }
    else {
      baseline_values = GVArraySpan(*baseline_attr);
      elements = get_baseline_of(iter.domain);
    }
    const bool is_custom_normal = !added && iter.name == "custom_normal" &&
                                  iter.data_type == AttrType::Int16_2D;
    const Span<ElementKey> keys = edited_keys.get(iter.domain);
    for (const int64_t i : keys.index_range()) {
      const void *compare = layer.fill.data();
      if (!added) {
        const int b = elements.is_empty() ? int(i) : elements[i];
        compare = b == -1 ? type.default_value() : baseline_values[b];
      }
      if (memcmp(values[i], compare, size_t(type.size)) == 0) {
        continue;
      }
      if (is_custom_normal && custom_normals_almost_equal(values[i], compare)) {
        continue;
      }
      append_key(layer, keys[i]);
      const int64_t start = layer.values.size();
      layer.values.append_n_times(0, layer.value_size);
      memcpy(layer.values.data() + start, values[i], size_t(type.size));
    }
    if (bke::mesh::is_uv_map({iter.domain, iter.data_type})) {
      auto became = [&](const StringRef name, const StringRef baseline_name) {
        return name == iter.name && name != baseline_name && (added || !baseline_name.is_empty());
      };
      if (became(edited.active_uv_map_name(), baseline.active_uv_map_name())) {
        layer.flag |= LAYER_UV_ACTIVE;
      }
      if (became(edited.default_uv_map_name(), baseline.default_uv_map_name())) {
        layer.flag |= LAYER_UV_DEFAULT;
      }
    }
    if (layer.flag != 0 || layer.items_num > 0) {
      layers.append(std::move(layer));
    }
  });
  baseline_attributes.foreach_attribute([&](const bke::AttributeIter &iter) {
    if (!is_skipped(iter) && !attributes.contains(iter.name)) {
      Layer layer;
      layer.flag = LAYER_REMOVED;
      layer.name = iter.name;
      layer.domain = iter.domain;
      layer.type = iter.data_type;
      layer.value_size = value_size_of(iter.data_type);
      layers.append(std::move(layer));
    }
  });

  /* Keep the stored values of elements and layers that were not in this session (paused). The ones
   * of elements that were there at its start and are gone now have been deleted by the user. */
  std::optional<MeshKeys> before_keys;
  Array<StableID> before_vert_ids;
  Array<StableID> before_face_ids;
  for (Layer &old : old_layers) {
    const bool is_group = old.kind == LayerKind::VertexGroup;
    auto exists_in = [&](const Mesh &mesh) {
      return is_group ? BKE_id_defgroup_name_index(&mesh.id, old.name) != -1 :
                        mesh.attributes().contains(old.name);
    };
    if (!exists_in(edited) && !exists_in(baseline)) {
      if ((old.flag & LAYER_ADDED) && !(old.flag & LAYER_IN_BASE)) {
        continue; /* Added by this level before, removed in this session. */
      }
      layers.append(std::move(old));
      continue;
    }
    if (old.items_num == 0 || !exists_in(edited)) {
      continue;
    }
    Array<int> found;
    if (find_wanted(
            edited_keys.get(old.domain),
            old.items_num,
            [&](const int i) { return item_key(old, i); },
            found) == old.items_num)
    {
      continue;
    }
    Array<bool> here(old.items_num, false);
    auto mark = [&]() {
      for (const int i : found) {
        if (i != -1) {
          here[i] = true;
        }
      }
    };
    mark();
    if (!before_keys) {
      before_vert_ids = read_or_make_root_ids(before, AttrDomain::Point);
      before_face_ids = read_or_make_root_ids(before, AttrDomain::Face);
      before_keys.emplace(before, before_vert_ids, before_face_ids);
    }
    find_wanted(
        before_keys->get(old.domain),
        old.items_num,
        [&](const int i) { return item_key(old, i); },
        found);
    mark();
    if (!here.as_span().contains(false)) {
      continue;
    }
    Layer *layer = nullptr;
    for (Layer &other : layers) {
      if (other.same_layer(old)) {
        layer = &other;
      }
    }
    if (layer == nullptr) {
      Layer empty;
      empty.kind = old.kind;
      empty.domain = old.domain;
      empty.type = old.type;
      empty.name = old.name;
      empty.value_size = old.value_size;
      layers.append(std::move(empty));
      layer = &layers.last();
    }
    if (!layer->same_format(old)) {
      continue;
    }
    for (const int i : here.index_range()) {
      if (!here[i]) {
        append_key(*layer, item_key(old, i));
        layer->values.extend(item_value(old, i));
      }
    }
  }
  return encode(layers);
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Applying
 * \{ */

static void add_vertex_group(Mesh &mesh, const StringRef name)
{
  bDeformGroup *group = MEM_new<bDeformGroup>(__func__);
  name.copy_utf8_truncated(group->name);
  BLI_addtail(&mesh.vertex_group_names, group);
}

static int apply_vertex_group(const Layer &layer, Mesh &mesh, MeshKeys &keys, const Mesh *base)
{
  int group = BKE_id_defgroup_name_index(&mesh.id, layer.name);
  if (layer.flag & LAYER_REMOVED) {
    if (group == -1) {
      return 0;
    }
    if (base == nullptr || BKE_id_defgroup_name_index(&base->id, layer.name) == -1) {
      mesh.attributes_for_write().remove(layer.name);
    }
    else if (group_has_weights(mesh, layer.name)) {
      /* The object still has the group: it stays in the list, without weights. Weights refer to
       * groups by index, so the groups after it would get the names of others otherwise (e.g. in
       * exporters, that use the list of the object). */
      MutableSpan<MDeformVert> dverts = mesh.deform_verts_for_write();
      threading::parallel_for(dverts.index_range(), 4096, [&](const IndexRange range) {
        for (MDeformVert &dvert : dverts.slice(range)) {
          if (MDeformWeight *dw = BKE_defvert_find_index(&dvert, group)) {
            BKE_defvert_remove_group(&dvert, dw);
          }
        }
      });
    }
    return 0;
  }
  if (group == -1) {
    if (!(layer.flag & LAYER_ADDED)) {
      return layer.items_num;
    }
    if ((layer.flag & LAYER_IN_BASE) && base &&
        BKE_id_defgroup_name_index(&base->id, layer.name) == -1)
    {
      return 0; /* The user removed the group from the object. */
    }
    add_vertex_group(mesh, layer.name);
    group = BKE_id_defgroup_name_index(&mesh.id, layer.name);
  }
  if (layer.items_num == 0) {
    return 0;
  }
  Array<int> item_of;
  const int found = find_wanted(
      keys.get(AttrDomain::Point),
      layer.items_num,
      [&](const int i) { return item_key(layer, i); },
      item_of);
  if (found > 0) {
    MutableSpan<MDeformVert> dverts = mesh.deform_verts_for_write();
    threading::parallel_for(dverts.index_range(), 2048, [&](const IndexRange range) {
      for (const int64_t v : range) {
        if (item_of[v] == -1) {
          continue;
        }
        float weight;
        memcpy(&weight, item_value(layer, item_of[v]).data(), sizeof(float));
        if (weight >= 0.0f) {
          BKE_defvert_ensure_index(&dverts[v], group)->weight = weight;
        }
        else if (MDeformWeight *dw = BKE_defvert_find_index(&dverts[v], group)) {
          BKE_defvert_remove_group(&dverts[v], dw);
        }
      }
    });
  }
  return layer.items_num - found;
}

static int apply_attribute(const Layer &layer, Mesh &mesh, MeshKeys &keys)
{
  bke::MutableAttributeAccessor attributes = mesh.attributes_for_write();
  const std::optional<bke::AttributeMetaData> meta = attributes.lookup_meta_data(layer.name);
  if (layer.flag & LAYER_REMOVED) {
    if (meta) {
      attributes.remove(layer.name);
      if (bke::mesh::is_uv_map(*meta)) {
        /* Another UV map takes its place. */
        if (mesh.active_uv_map_name() == layer.name) {
          mesh.uv_maps_active_set("");
          bke::mesh_ensure_active_uv_map(mesh);
        }
        if (mesh.default_uv_map_name() == layer.name) {
          mesh.uv_maps_default_set("");
          bke::mesh_ensure_default_uv_map(mesh);
        }
      }
    }
    return 0;
  }
  const bool added = layer.flag & LAYER_ADDED;
  const bool matches = meta && meta->domain == layer.domain && meta->data_type == layer.type;
  if (layer.value_size != value_size_of(layer.type) || (!matches && !added)) {
    return layer.items_num;
  }
  if (meta && !matches) {
    attributes.remove(layer.name);
  }
  bke::GSpanAttributeWriter writer = added ? attributes.lookup_or_add_for_write_span(
                                                 layer.name, layer.domain, layer.type) :
                                             attributes.lookup_for_write_span(layer.name);
  if (!writer) {
    return layer.items_num;
  }
  const CPPType &type = writer.span.type();
  if (added) {
    type.fill_assign_n(layer.fill.data(), writer.span.data(), writer.span.size());
  }
  int found = 0;
  if (layer.items_num > 0) {
    Array<int> item_of;
    found = find_wanted(
        keys.get(layer.domain),
        layer.items_num,
        [&](const int i) { return item_key(layer, i); },
        item_of);
    threading::parallel_for(item_of.index_range(), 4096, [&](const IndexRange range) {
      for (const int64_t i : range) {
        if (item_of[i] != -1) {
          memcpy(writer.span[i], item_value(layer, item_of[i]).data(), size_t(type.size));
        }
      }
    });
  }
  writer.finish();

  if (bke::mesh::is_uv_map(bke::AttributeMetaData{layer.domain, layer.type})) {
    if ((layer.flag & LAYER_UV_ACTIVE) || mesh.active_uv_map_name().is_empty()) {
      mesh.uv_maps_active_set(layer.name);
    }
    if ((layer.flag & LAYER_UV_DEFAULT) || mesh.default_uv_map_name().is_empty()) {
      mesh.uv_maps_default_set(layer.name);
    }
  }

  /* The first color attribute is the one that is shown and rendered. */
  if (added && ELEM(layer.type, AttrType::ColorByte, AttrType::ColorFloat) &&
      ELEM(layer.domain, AttrDomain::Point, AttrDomain::Corner))
  {
    if (mesh.active_color_attribute == nullptr) {
      mesh.active_color_attribute = BLI_strdup(layer.name.c_str());
    }
    if (mesh.default_color_attribute == nullptr) {
      mesh.default_color_attribute = BLI_strdup(layer.name.c_str());
    }
  }
  return layer.items_num - found;
}

int layers_apply(const Span<int> ints,
                 Mesh &mesh,
                 const Span<StableID> vert_ids,
                 const Span<StableID> face_ids,
                 const Mesh *base)
{
  MeshKeys keys(mesh, vert_ids, face_ids);
  int paused = 0;
  for (const Layer &layer : decode(ints)) {
    paused += layer.kind == LayerKind::VertexGroup ? apply_vertex_group(layer, mesh, keys, base) :
                                                     apply_attribute(layer, mesh, keys);
  }
  return paused;
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Custom normals
 * \{ */

Vector<int> layers_correct_custom_normals(const Span<int> ints,
                                          const Mesh &result,
                                          const Mesh &edited,
                                          const Span<StableID> edited_vert_ids,
                                          const Span<StableID> edited_face_ids)
{
  using namespace bke::stable_id;
  const StringRef name = "custom_normal";
  const bke::AttributeMetaData fan_normals{AttrDomain::Corner, AttrType::Int16_2D};
  if (edited.attributes().lookup_meta_data(name) != fan_normals ||
      result.attributes().lookup_meta_data(name) != fan_normals ||
      edited_vert_ids.size() != edited.verts_num || edited_face_ids.size() != edited.faces_num)
  {
    return Vector<int>(ints);
  }
  const Array<ElementKey> edited_keys = calc_keys(
      edited, AttrDomain::Corner, edited_vert_ids, edited_face_ids);
  const Array<ElementKey> keys = calc_keys(result,
                                           AttrDomain::Corner,
                                           read_or_make_root_ids(result, AttrDomain::Point),
                                           read_or_make_root_ids(result, AttrDomain::Face));
  Array<int> edited_of;
  find_wanted(keys, edited_keys.size(), [&](const int i) { return edited_keys[i]; }, edited_of);

  const Span<float3> normals = result.corner_normals();
  const Span<float3> wanted = edited.corner_normals();
  auto differs = [&](const int corner) {
    return edited_of[corner] != -1 &&
           math::distance_squared(normals[corner], wanted[edited_of[corner]]) > 1e-6f;
  };
  Vector<int> corners;
  for (const int corner : keys.index_range()) {
    if (differs(corner)) {
      corners.append(corner);
    }
  }
  if (corners.is_empty()) {
    return Vector<int>(ints);
  }

  const bke::AttributeAccessor attributes = result.attributes();
  const VArraySpan sharp_edges = *attributes.lookup<bool>("sharp_edge", AttrDomain::Edge);
  const VArraySpan sharp_faces = *attributes.lookup<bool>("sharp_face", AttrDomain::Face);
  const VArraySpan values = *attributes.lookup<short2>(name, AttrDomain::Corner);
  bke::mesh::CornerNormalSpaceArray spaces;
  Array<float3> unused_normals(result.corners_num);
  bke::mesh::normals_calc_corners(result.vert_positions(),
                                  result.faces(),
                                  result.corner_verts(),
                                  result.corner_edges(),
                                  result.vert_to_face_map(),
                                  result.face_normals_true(),
                                  sharp_edges,
                                  sharp_faces,
                                  values,
                                  &spaces,
                                  unused_normals);

  /* All corners of a fan have the same normal, and the same value. */
  Map<int, short2> value_of_space;
  for (const int corner : corners) {
    const int space = spaces.corner_space_indices[corner];
    if (space != -1) {
      value_of_space.add(space,
                         bke::mesh::corner_space_custom_normal_to_data(spaces.spaces[space],
                                                                       wanted[edited_of[corner]]));
    }
  }

  Vector<Layer> layers = decode(ints);
  Layer *layer = nullptr;
  for (Layer &other : layers) {
    if (other.kind == LayerKind::Attribute && other.name == name) {
      layer = &other;
    }
  }
  if (layer == nullptr) {
    Layer added;
    added.name = name;
    added.domain = AttrDomain::Corner;
    added.type = AttrType::Int16_2D;
    layers.append(std::move(added));
    layer = &layers.last();
  }
  Map<ElementKey, int> item_of;
  for (const int i : IndexRange(layer->items_num)) {
    item_of.add(item_key(*layer, i), i);
  }
  for (const int corner : keys.index_range()) {
    const short2 *value = value_of_space.lookup_ptr(spaces.corner_space_indices[corner]);
    if (value == nullptr) {
      continue;
    }
    int packed;
    memcpy(&packed, value, sizeof(int));
    if (const int *item = item_of.lookup_ptr(keys[corner])) {
      layer->values[*item] = packed;
    }
    else {
      append_key(*layer, keys[corner]);
      layer->values.append(packed);
    }
  }
  return encode(layers);
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Vertex groups of the object
 * \{ */

static bool can_edit_groups(const Mesh &base)
{
  return ID_IS_EDITABLE(&base.id) && !ID_IS_OVERRIDE_LIBRARY(&base.id);
}

void layers_add_groups_to_base(const Mesh &input, const Mesh &edited, Mesh &base)
{
  if (!can_edit_groups(base)) {
    return;
  }
  for (const bDeformGroup &group : edited.vertex_group_names) {
    /* The ones in the input were made by modifiers below. */
    if (BKE_id_defgroup_name_index(&input.id, group.name) == -1 &&
        BKE_id_defgroup_name_index(&base.id, group.name) == -1)
    {
      add_vertex_group(base, group.name);
    }
  }
  /* The same group stays active. */
  const bDeformGroup *active = static_cast<const bDeformGroup *>(
      BLI_findlink(&edited.vertex_group_names, edited.vertex_group_active_index - 1));
  if (active) {
    base.vertex_group_active_index = BKE_id_defgroup_name_index(&base.id, active->name) + 1;
  }
}

void layers_remove_groups_from_base(const Mesh &input, const Mesh &edited, Mesh &base)
{
  if (!can_edit_groups(base)) {
    return;
  }
  Vector<std::string> unused;
  for (const bDeformGroup &group : base.vertex_group_names) {
    /* Groups that are not in the input were not in the session: nobody removed them there. */
    if (!STREQ(group.name, SELECTION_VERTEX_GROUP) &&
        BKE_id_defgroup_name_index(&input.id, group.name) != -1 &&
        BKE_id_defgroup_name_index(&edited.id, group.name) == -1 &&
        !group_has_weights(input, group.name) && !group_has_weights(base, group.name))
    {
      unused.append(group.name);
    }
  }
  for (const std::string &name : unused) {
    base.attributes_for_write().remove(name);
  }
  base.vertex_group_active_index = std::min(base.vertex_group_active_index,
                                            BLI_listbase_count(&base.vertex_group_names));
}

/** \} */

}  // namespace blender::edit_mode
