/* SPDX-FileCopyrightText: 2026 BlenderViz
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup edrend
 *
 * BlenderViz: material presets (Add > Material Preset in the lighting toolbar). Each preset is a
 * new material with a ready node setup (glass, metals, car paint, concrete, marble...), assigned
 * to the selected objects, like the quick material setups of other DCCs. Textures are procedural
 * and use Object coordinates, so their scale is in meters whatever the object's size.
 */

#include <cstring>

#include "DNA_colorband_types.h"
#include "DNA_material_types.h"
#include "DNA_node_types.h"
#include "DNA_object_types.h"

#include "BLI_math_vector_c.hh"
#include "BLI_string.hh"
#include "BLI_vector.hh"

#include "BLT_translation.hh"

#include "BKE_context.hh"
#include "BKE_lib_id.hh"
#include "BKE_main.hh"
#include "BKE_material.hh"
#include "BKE_node.hh"
#include "BKE_node_legacy_types.hh"
#include "BKE_node_tree_update.hh"
#include "BKE_report.hh"

#include "DEG_depsgraph.hh"
#include "DEG_depsgraph_build.hh"

#include "NOD_defaults.hh"

#include "RNA_access.hh"
#include "RNA_define.hh"

#include "WM_api.hh"
#include "WM_types.hh"

#include "ED_screen.hh"

#include "render_intern.hh"

namespace blender {

/* -------------------------------------------------------------------- */
/** \name Node graph helpers
 * \{ */

namespace {

struct Graph {
  const bContext *C;
  bNodeTree *ntree;
  bNode *output;

  bNode *add(const int type, const float x, const float y)
  {
    bNode *node = bke::node_add_static_node(C, *ntree, type);
    node->location[0] = x;
    node->location[1] = y;
    return node;
  }

  /** The `nth` input (or output) called `name`. */
  static bNodeSocket *socket(ListBaseT<bNodeSocket> &sockets, const char *name, const int nth = 0)
  {
    int found = 0;
    for (bNodeSocket *sock = static_cast<bNodeSocket *>(sockets.first()); sock; sock = sock->next) {
      if (STREQ(sock->name, name) || STREQ(sock->identifier, name)) {
        if (found++ == nth) {
          return sock;
        }
      }
    }
    return nullptr;
  }

  static void set(bNode *node, const char *name, const float value)
  {
    bNodeSocket *sock = socket(node->inputs, name);
    if (sock == nullptr) {
      return;
    }
    switch (sock->type) {
      case SOCK_FLOAT:
        static_cast<bNodeSocketValueFloat *>(sock->default_value)->value = value;
        break;
      case SOCK_RGBA: {
        float *v = static_cast<bNodeSocketValueRGBA *>(sock->default_value)->value;
        v[0] = v[1] = v[2] = value;
        break;
      }
      case SOCK_VECTOR: {
        float *v = static_cast<bNodeSocketValueVector *>(sock->default_value)->value;
        v[0] = v[1] = v[2] = value;
        break;
      }
      default:
        break;
    }
  }

  static void set_color(bNode *node, const char *name, const float3 color)
  {
    bNodeSocket *sock = socket(node->inputs, name);
    if (sock == nullptr) {
      return;
    }
    if (sock->type == SOCK_RGBA) {
      float *v = static_cast<bNodeSocketValueRGBA *>(sock->default_value)->value;
      v[0] = color.x;
      v[1] = color.y;
      v[2] = color.z;
      v[3] = 1.0f;
    }
    else if (sock->type == SOCK_VECTOR) {
      float *v = static_cast<bNodeSocketValueVector *>(sock->default_value)->value;
      v[0] = color.x;
      v[1] = color.y;
      v[2] = color.z;
    }
  }

  void link(bNode *from, const char *from_name, bNode *to, const char *to_name, const int nth = 0)
  {
    bNodeSocket *from_sock = socket(from->outputs, from_name);
    bNodeSocket *to_sock = socket(to->inputs, to_name, nth);
    if (from_sock && to_sock) {
      bke::node_add_link(*ntree, *from, *from_sock, *to, *to_sock);
    }
  }

  /** Replace what feeds the material output. */
  void surface(bNode *from, const char *from_name)
  {
    bNodeSocket *surf = socket(output->inputs, "Surface");
    bke::node_remove_socket_links(*ntree, *surf);
    link(from, from_name, output, "Surface");
  }

  /** A color ramp from `fac` with two stops. */
  bNode *ramp(bNode *from,
              const char *from_name,
              const float x,
              const float y,
              const float pos0,
              const float3 col0,
              const float pos1,
              const float3 col1)
  {
    bNode *node = add(SH_NODE_VALTORGB, x, y);
    ColorBand *band = static_cast<ColorBand *>(node->storage);
    band->tot = 2;
    band->data[0] = {col0.x, col0.y, col0.z, 1.0f, pos0};
    band->data[1] = {col1.x, col1.y, col1.z, 1.0f, pos1};
    link(from, from_name, node, "Fac");
    return node;
  }

  /** Texture coordinates in meters (Object space), shared by all textures of a preset. */
  bNode *coords = nullptr;
  bNode *object_coords(const float x, const float y)
  {
    if (coords == nullptr) {
      coords = add(SH_NODE_TEX_COORD, x, y);
    }
    return coords;
  }

  bNode *noise(const float x, const float y, const float scale, const float detail)
  {
    bNode *node = add(SH_NODE_TEX_NOISE, x, y);
    set(node, "Scale", scale);
    set(node, "Detail", detail);
    link(object_coords(x - 250.0f, y), "Object", node, "Vector");
    return node;
  }

  /** Bump from a texture output into the Normal of `bsdf`. */
  void bump(bNode *tex, const char *tex_out, bNode *bsdf, const float strength, const float x,
            const float y)
  {
    bNode *node = add(SH_NODE_BUMP, x, y);
    set(node, "Strength", strength);
    set(node, "Distance", 0.02f);
    link(tex, tex_out, node, "Height");
    link(node, "Normal", bsdf, "Normal");
  }
};

/** Principled BSDF settings of a preset. Negative means "keep Blender's default". */
struct PBR {
  float3 color = {0.8f, 0.8f, 0.8f};
  float metallic = 0.0f;
  float roughness = 0.5f;
  float ior = -1.0f;
  float transmission = 0.0f;
  float coat = 0.0f;
  float coat_roughness = -1.0f;
  float sheen = 0.0f;
  float sheen_roughness = -1.0f;
  float subsurface = 0.0f;
  float anisotropic = 0.0f;
  float specular = -1.0f;
};

void principled_set(bNode *bsdf, const PBR &p)
{
  Graph::set_color(bsdf, "Base Color", p.color);
  Graph::set(bsdf, "Metallic", p.metallic);
  Graph::set(bsdf, "Roughness", p.roughness);
  if (p.ior >= 0.0f) {
    Graph::set(bsdf, "IOR", p.ior);
  }
  Graph::set(bsdf, "Transmission Weight", p.transmission);
  Graph::set(bsdf, "Coat Weight", p.coat);
  if (p.coat_roughness >= 0.0f) {
    Graph::set(bsdf, "Coat Roughness", p.coat_roughness);
  }
  Graph::set(bsdf, "Sheen Weight", p.sheen);
  if (p.sheen_roughness >= 0.0f) {
    Graph::set(bsdf, "Sheen Roughness", p.sheen_roughness);
  }
  Graph::set(bsdf, "Subsurface Weight", p.subsurface);
  Graph::set(bsdf, "Anisotropic", p.anisotropic);
  if (p.specular >= 0.0f) {
    Graph::set(bsdf, "Specular IOR Level", p.specular);
  }
}

/** Two Principled BSDFs mixed by `fac_node`'s output: returns the mix node. */
bNode *mix_two(Graph &g, bNode *bsdf_a, bNode *bsdf_b, bNode *fac_node, const char *fac_out)
{
  bNode *mix = g.add(SH_NODE_MIX_SHADER, 300.0f, 300.0f);
  g.link(fac_node, fac_out, mix, "Fac");
  g.link(bsdf_a, "BSDF", mix, "Shader", 0);
  g.link(bsdf_b, "BSDF", mix, "Shader", 1);
  g.surface(mix, "Shader");
  return mix;
}

}  // namespace

/** \} */

/* -------------------------------------------------------------------- */
/** \name Presets
 * \{ */

enum MaterialPreset {
  /* General. */
  PRESET_PRINCIPLED = 0,
  PRESET_BLEND,
  PRESET_EMISSION,
  PRESET_HAIR,
  PRESET_TWO_SIDED,
  PRESET_SUBSURFACE,
  PRESET_CURVATURE_WEAR,
  PRESET_RANDOM_COLOR,
  /* Glass & water. */
  PRESET_GLASS,
  PRESET_TINTED_GLASS,
  PRESET_FROSTED_GLASS,
  PRESET_DIAMOND,
  PRESET_ICE,
  PRESET_WATER,
  PRESET_OCEAN,
  /* Metal. */
  PRESET_METAL,
  PRESET_CHROME,
  PRESET_GOLD,
  PRESET_COPPER,
  PRESET_ALUMINIUM,
  PRESET_BRONZE,
  PRESET_BRUSHED_BRONZE,
  PRESET_RUSTED_METAL,
  PRESET_CAR_PAINT,
  /* Surfaces. */
  PRESET_PLASTIC,
  PRESET_RUBBER,
  PRESET_CERAMIC,
  PRESET_WALL_PAINT,
  PRESET_CONCRETE,
  PRESET_MARBLE,
  PRESET_WOOD,
  PRESET_CARPET,
  PRESET_VELVET,
  PRESET_LEATHER,
};

static const EnumPropertyItem material_preset_items[] = {
    RNA_ENUM_ITEM_HEADING(N_("General"), nullptr),
    {PRESET_PRINCIPLED, "PRINCIPLED", 0, "Principled", "Blender's default surface"},
    {PRESET_BLEND, "BLEND", 0, "Blend", "Two materials mixed by a noise pattern"},
    {PRESET_EMISSION, "EMISSION", 0, "Emission", "A surface that glows"},
    {PRESET_HAIR, "HAIR", 0, "Hair", "Principled Hair (for hair curves)"},
    {PRESET_TWO_SIDED, "TWO_SIDED", 0, "Two-Sided", "Thin surface lit through from behind (paper, leaves, curtains)"},
    {PRESET_SUBSURFACE, "SUBSURFACE", 0, "Subsurface", "Light scatters under the surface (skin, wax)"},
    {PRESET_CURVATURE_WEAR, "CURVATURE_WEAR", 0, "Curvature Wear", "Paint worn off at the edges, showing the metal below (Cycles)"},
    {PRESET_RANDOM_COLOR, "RANDOM_COLOR", 0, "Random Color", "Each object gets a slightly different color"},
    RNA_ENUM_ITEM_HEADING(N_("Glass & Water"), nullptr),
    {PRESET_GLASS, "GLASS", 0, "Glass", "Clear glass"},
    {PRESET_TINTED_GLASS, "TINTED_GLASS", 0, "Tinted Glass", "Colored glass"},
    {PRESET_FROSTED_GLASS, "FROSTED_GLASS", 0, "Frosted Glass", "Blurry glass"},
    {PRESET_DIAMOND, "DIAMOND", 0, "Diamond", "Very refractive clear stone"},
    {PRESET_ICE, "ICE", 0, "Ice", "Slightly blurry, bumpy ice"},
    {PRESET_WATER, "WATER", 0, "Water", "Clear water with small ripples"},
    {PRESET_OCEAN, "OCEAN", 0, "Ocean", "Deep blue-green water with waves"},
    RNA_ENUM_ITEM_HEADING(N_("Metal"), nullptr),
    {PRESET_METAL, "METAL", 0, "Metal", "Steel"},
    {PRESET_CHROME, "CHROME", 0, "Chrome", "Mirror-like chrome"},
    {PRESET_GOLD, "GOLD", 0, "Gold", ""},
    {PRESET_COPPER, "COPPER", 0, "Copper", ""},
    {PRESET_ALUMINIUM, "ALUMINIUM", 0, "Aluminium", ""},
    {PRESET_BRONZE, "BRONZE", 0, "Bronze", ""},
    {PRESET_BRUSHED_BRONZE, "BRUSHED_BRONZE", 0, "Brushed Bronze", "Anisotropic, brushed metal"},
    {PRESET_RUSTED_METAL, "RUSTED_METAL", 0, "Rusted Metal", "Steel with patches of rust"},
    {PRESET_CAR_PAINT, "CAR_PAINT", 0, "Car Paint", "Metallic paint under a clear coat"},
    RNA_ENUM_ITEM_HEADING(N_("Surfaces"), nullptr),
    {PRESET_PLASTIC, "PLASTIC", 0, "Plastic", ""},
    {PRESET_RUBBER, "RUBBER", 0, "Rubber", ""},
    {PRESET_CERAMIC, "CERAMIC", 0, "Ceramic", "Glazed ceramic"},
    {PRESET_WALL_PAINT, "WALL_PAINT", 0, "Wall Paint", "Matt wall paint with a fine texture"},
    {PRESET_CONCRETE, "CONCRETE", 0, "Concrete", "Grey, blotchy and rough"},
    {PRESET_MARBLE, "MARBLE", 0, "Marble", "Polished white marble with veins"},
    {PRESET_WOOD, "WOOD", 0, "Wood", "Wood grain rings"},
    {PRESET_CARPET, "CARPET", 0, "Carpet", "Soft, fuzzy carpet"},
    {PRESET_VELVET, "VELVET", 0, "Velvet", "Fabric with a bright sheen at grazing angles"},
    {PRESET_LEATHER, "LEATHER", 0, "Leather", "Grained leather"},
    {0, nullptr, 0, nullptr, nullptr},
};

/** Builds the node setup of `preset` into `ma`. Returns the color for the solid viewport. */
static float3 material_preset_build(const bContext *C, Main *bmain, Material *ma, const int preset)
{
  nodes::node_tree_shader_default(C, bmain, &ma->id);
  bNodeTree *ntree = ma->nodetree;

  Graph g{C, ntree, nullptr};
  bNode *bsdf = nullptr;
  for (bNode *node = static_cast<bNode *>(ntree->nodes.first()); node; node = node->next) {
    if (node->type_legacy == SH_NODE_OUTPUT_MATERIAL) {
      g.output = node;
    }
    else if (node->type_legacy == SH_NODE_BSDF_PRINCIPLED) {
      bsdf = node;
    }
  }
  if (g.output == nullptr || bsdf == nullptr) {
    return float3(0.8f);
  }
  const float bx = bsdf->location[0], by = bsdf->location[1];

  PBR p;
  switch (preset) {
    case PRESET_PRINCIPLED:
      break;
    case PRESET_BLEND: {
      p = {.color = {0.6f, 0.05f, 0.04f}, .roughness = 0.4f};
      bNode *second = g.add(SH_NODE_BSDF_PRINCIPLED, bx, by - 700.0f);
      principled_set(second, {.color = {1.0f, 0.766f, 0.336f}, .metallic = 1.0f, .roughness = 0.25f});
      bNode *tex = g.noise(bx - 700.0f, by + 200.0f, 3.0f, 4.0f);
      bNode *fac = g.ramp(tex, "Fac", bx - 450.0f, by + 200.0f, 0.45f, float3(0.0f), 0.55f, float3(1.0f));
      mix_two(g, bsdf, second, fac, "Color");
      break;
    }
    case PRESET_EMISSION: {
      bNode *emit = g.add(SH_NODE_EMISSION, bx, by - 700.0f);
      Graph::set_color(emit, "Color", float3(1.0f));
      Graph::set(emit, "Strength", 10.0f);
      g.surface(emit, "Emission");
      bke::node_remove_node(bmain, *ntree, *bsdf, true);
      return float3(1.0f);
    }
    case PRESET_HAIR: {
      bNode *hair = g.add(SH_NODE_BSDF_HAIR_PRINCIPLED, bx, by - 700.0f);
      Graph::set(hair, "Melanin", 0.8f);
      Graph::set(hair, "Roughness", 0.3f);
      g.surface(hair, "BSDF");
      bke::node_remove_node(bmain, *ntree, *bsdf, true);
      return float3(0.15f, 0.08f, 0.04f);
    }
    case PRESET_TWO_SIDED: {
      const float3 color(0.6f, 0.58f, 0.5f);
      bNode *diffuse = g.add(SH_NODE_BSDF_DIFFUSE, bx, by - 700.0f);
      Graph::set_color(diffuse, "Color", color);
      bNode *translucent = g.add(SH_NODE_BSDF_TRANSLUCENT, bx, by - 850.0f);
      Graph::set_color(translucent, "Color", color);
      bNode *mix = g.add(SH_NODE_MIX_SHADER, bx + 300.0f, by - 750.0f);
      Graph::set(mix, "Fac", 0.4f);
      g.link(diffuse, "BSDF", mix, "Shader", 0);
      g.link(translucent, "BSDF", mix, "Shader", 1);
      g.surface(mix, "Shader");
      bke::node_remove_node(bmain, *ntree, *bsdf, true);
      return color;
    }
    case PRESET_SUBSURFACE:
      p = {.color = {0.8f, 0.55f, 0.45f}, .roughness = 0.4f, .subsurface = 1.0f};
      break;
    case PRESET_CURVATURE_WEAR: {
      /* Paint on top, bare metal where the ambient occlusion "inside" finds convex edges. */
      p = {.color = {0.04f, 0.09f, 0.25f}, .roughness = 0.45f};
      bNode *metal = g.add(SH_NODE_BSDF_PRINCIPLED, bx, by - 700.0f);
      principled_set(metal, {.color = {0.6f, 0.6f, 0.6f}, .metallic = 1.0f, .roughness = 0.3f});
      bNode *ao = g.add(SH_NODE_AMBIENT_OCCLUSION, bx - 900.0f, by + 200.0f);
      ao->custom2 = SHD_AO_INSIDE | SHD_AO_LOCAL;
      /* Flat faces read about 1.0, convex edges dip a little below. */
      Graph::set(ao, "Distance", 0.05f);
      bNode *tex = g.noise(bx - 900.0f, by + 450.0f, 25.0f, 6.0f);
      bNode *edge = g.ramp(ao, "AO", bx - 650.0f, by + 200.0f, 0.9f, float3(1.0f), 0.99f, float3(0.0f));
      /* Break the worn edge up with noise: noise * 0.6 + edge, worn above 0.8. Flat areas
       * (edge 0) stay painted, edges wear unevenly. */
      bNode *math = g.add(SH_NODE_MATH, bx - 400.0f, by + 300.0f);
      math->custom1 = NODE_MATH_MULTIPLY_ADD;
      g.link(tex, "Fac", math, "Value", 0);
      static_cast<bNodeSocketValueFloat *>(Graph::socket(math->inputs, "Value", 1)->default_value)
          ->value = 0.6f;
      g.link(edge, "Color", math, "Value", 2);
      bNode *fac = g.ramp(math, "Value", bx - 200.0f, by + 300.0f, 0.8f, float3(0.0f), 0.85f, float3(1.0f));
      mix_two(g, bsdf, metal, fac, "Color");
      break;
    }
    case PRESET_RANDOM_COLOR: {
      p = {.color = {0.5f, 0.5f, 0.5f}, .roughness = 0.45f};
      bNode *info = g.add(SH_NODE_OBJECT_INFO, bx - 700.0f, by);
      bNode *col = g.add(SH_NODE_VALTORGB, bx - 450.0f, by);
      ColorBand *band = static_cast<ColorBand *>(col->storage);
      band->tot = 4;
      band->data[0] = {0.55f, 0.12f, 0.08f, 1.0f, 0.0f};
      band->data[1] = {0.75f, 0.5f, 0.15f, 1.0f, 0.33f};
      band->data[2] = {0.15f, 0.3f, 0.45f, 1.0f, 0.66f};
      band->data[3] = {0.2f, 0.4f, 0.18f, 1.0f, 1.0f};
      g.link(info, "Random", col, "Fac");
      g.link(col, "Color", bsdf, "Base Color");
      break;
    }
    case PRESET_GLASS:
      p = {.color = {1.0f, 1.0f, 1.0f}, .roughness = 0.0f, .ior = 1.5f, .transmission = 1.0f};
      break;
    case PRESET_TINTED_GLASS:
      p = {.color = {0.3f, 0.6f, 0.5f}, .roughness = 0.0f, .ior = 1.5f, .transmission = 1.0f};
      break;
    case PRESET_FROSTED_GLASS:
      p = {.color = {1.0f, 1.0f, 1.0f}, .roughness = 0.25f, .ior = 1.5f, .transmission = 1.0f};
      break;
    case PRESET_DIAMOND:
      p = {.color = {1.0f, 1.0f, 1.0f}, .roughness = 0.0f, .ior = 2.42f, .transmission = 1.0f};
      break;
    case PRESET_ICE: {
      p = {.color = {0.85f, 0.95f, 1.0f}, .roughness = 0.08f, .ior = 1.31f, .transmission = 1.0f};
      bNode *tex = g.noise(bx - 600.0f, by - 300.0f, 6.0f, 8.0f);
      g.bump(tex, "Fac", bsdf, 0.2f, bx - 300.0f, by - 300.0f);
      break;
    }
    case PRESET_WATER: {
      p = {.color = {1.0f, 1.0f, 1.0f}, .roughness = 0.0f, .ior = 1.333f, .transmission = 1.0f};
      bNode *tex = g.noise(bx - 600.0f, by - 300.0f, 8.0f, 2.0f);
      g.bump(tex, "Fac", bsdf, 0.08f, bx - 300.0f, by - 300.0f);
      break;
    }
    case PRESET_OCEAN: {
      p = {.color = {0.25f, 0.55f, 0.6f}, .roughness = 0.02f, .ior = 1.333f, .transmission = 1.0f};
      bNode *tex = g.noise(bx - 600.0f, by - 300.0f, 0.8f, 10.0f);
      Graph::set(tex, "Roughness", 0.6f);
      g.bump(tex, "Fac", bsdf, 0.35f, bx - 300.0f, by - 300.0f);
      break;
    }
    case PRESET_METAL:
      p = {.color = {0.56f, 0.57f, 0.58f}, .metallic = 1.0f, .roughness = 0.25f};
      break;
    case PRESET_CHROME:
      p = {.color = {0.55f, 0.556f, 0.554f}, .metallic = 1.0f, .roughness = 0.03f};
      break;
    case PRESET_GOLD:
      p = {.color = {1.0f, 0.766f, 0.336f}, .metallic = 1.0f, .roughness = 0.2f};
      break;
    case PRESET_COPPER:
      p = {.color = {0.955f, 0.638f, 0.538f}, .metallic = 1.0f, .roughness = 0.25f};
      break;
    case PRESET_ALUMINIUM:
      p = {.color = {0.913f, 0.922f, 0.924f}, .metallic = 1.0f, .roughness = 0.35f};
      break;
    case PRESET_BRONZE:
      p = {.color = {0.8f, 0.5f, 0.25f}, .metallic = 1.0f, .roughness = 0.3f};
      break;
    case PRESET_BRUSHED_BRONZE: {
      p = {.color = {0.8f, 0.5f, 0.25f}, .metallic = 1.0f, .roughness = 0.4f, .anisotropic = 0.9f};
      /* Fine streaks along X. */
      bNode *tex = g.noise(bx - 900.0f, by - 300.0f, 1.0f, 2.0f);
      bNode *mapping = g.add(SH_NODE_MAPPING, bx - 1150.0f, by - 300.0f);
      Graph::set_color(mapping, "Scale", float3(2.0f, 300.0f, 300.0f));
      g.link(g.object_coords(bx - 1400.0f, by - 300.0f), "Object", mapping, "Vector");
      bke::node_remove_socket_links(*ntree, *Graph::socket(tex->inputs, "Vector"));
      g.link(mapping, "Vector", tex, "Vector");
      bNode *rough = g.ramp(tex, "Fac", bx - 600.0f, by - 100.0f, 0.3f, float3(0.3f), 0.7f, float3(0.5f));
      g.link(rough, "Color", bsdf, "Roughness");
      break;
    }
    case PRESET_RUSTED_METAL: {
      p = {.color = {0.56f, 0.57f, 0.58f}, .metallic = 1.0f, .roughness = 0.3f};
      bNode *rust = g.add(SH_NODE_BSDF_PRINCIPLED, bx, by - 700.0f);
      principled_set(rust, {.color = {0.25f, 0.08f, 0.03f}, .roughness = 0.9f});
      bNode *tex = g.noise(bx - 900.0f, by + 200.0f, 4.0f, 10.0f);
      bNode *fac = g.ramp(tex, "Fac", bx - 600.0f, by + 200.0f, 0.48f, float3(0.0f), 0.56f, float3(1.0f));
      mix_two(g, bsdf, rust, fac, "Color");
      g.bump(tex, "Fac", rust, 0.3f, bx - 300.0f, by - 900.0f);
      break;
    }
    case PRESET_CAR_PAINT: {
      p = {.color = {0.5f, 0.02f, 0.02f},
           .metallic = 0.6f,
           .roughness = 0.35f,
           .coat = 1.0f,
           .coat_roughness = 0.02f};
      /* Metallic flakes: a fine noise in the base roughness. */
      bNode *tex = g.noise(bx - 600.0f, by - 300.0f, 2000.0f, 0.0f);
      bNode *flakes = g.ramp(tex, "Fac", bx - 350.0f, by - 300.0f, 0.3f, float3(0.25f), 0.7f, float3(0.45f));
      g.link(flakes, "Color", bsdf, "Roughness");
      break;
    }
    case PRESET_PLASTIC:
      p = {.color = {0.8f, 0.8f, 0.8f}, .roughness = 0.3f};
      break;
    case PRESET_RUBBER:
      p = {.color = {0.03f, 0.03f, 0.03f}, .roughness = 0.8f, .specular = 0.3f};
      break;
    case PRESET_CERAMIC:
      p = {.color = {0.9f, 0.9f, 0.88f}, .roughness = 0.3f, .coat = 1.0f, .coat_roughness = 0.03f};
      break;
    case PRESET_WALL_PAINT: {
      p = {.color = {0.8f, 0.78f, 0.72f}, .roughness = 0.85f};
      bNode *tex = g.noise(bx - 600.0f, by - 300.0f, 150.0f, 4.0f);
      g.bump(tex, "Fac", bsdf, 0.05f, bx - 300.0f, by - 300.0f);
      break;
    }
    case PRESET_CONCRETE: {
      p = {.color = {0.4f, 0.4f, 0.38f}, .roughness = 0.9f};
      bNode *tex = g.noise(bx - 900.0f, by, 2.0f, 12.0f);
      bNode *col = g.ramp(tex, "Fac", bx - 600.0f, by, 0.3f, float3(0.25f, 0.25f, 0.24f), 0.7f,
                          float3(0.5f, 0.5f, 0.48f));
      g.link(col, "Color", bsdf, "Base Color");
      bNode *fine = g.noise(bx - 900.0f, by - 350.0f, 60.0f, 6.0f);
      g.bump(fine, "Fac", bsdf, 0.2f, bx - 300.0f, by - 350.0f);
      break;
    }
    case PRESET_MARBLE: {
      p = {.color = {0.9f, 0.9f, 0.88f}, .roughness = 0.08f, .coat = 0.5f, .coat_roughness = 0.02f};
      bNode *wave = g.add(SH_NODE_TEX_WAVE, bx - 900.0f, by);
      g.link(g.object_coords(bx - 1150.0f, by), "Object", wave, "Vector");
      Graph::set(wave, "Scale", 1.5f);
      Graph::set(wave, "Distortion", 12.0f);
      Graph::set(wave, "Detail", 6.0f);
      Graph::set(wave, "Detail Scale", 2.0f);
      Graph::set(wave, "Detail Roughness", 0.7f);
      bNode *col = g.ramp(wave, "Fac", bx - 600.0f, by, 0.0f, float3(0.55f, 0.55f, 0.56f), 0.35f,
                          float3(0.88f, 0.88f, 0.86f));
      g.link(col, "Color", bsdf, "Base Color");
      break;
    }
    case PRESET_WOOD: {
      p = {.color = {0.4f, 0.2f, 0.08f}, .roughness = 0.5f};
      bNode *wave = g.add(SH_NODE_TEX_WAVE, bx - 900.0f, by);
      static_cast<NodeTexWave *>(wave->storage)->wave_type = SHD_WAVE_RINGS;
      static_cast<NodeTexWave *>(wave->storage)->rings_direction = SHD_WAVE_RINGS_DIRECTION_X;
      g.link(g.object_coords(bx - 1150.0f, by), "Object", wave, "Vector");
      Graph::set(wave, "Scale", 10.0f);
      Graph::set(wave, "Distortion", 2.5f);
      Graph::set(wave, "Detail", 4.0f);
      Graph::set(wave, "Detail Roughness", 0.6f);
      bNode *col = g.ramp(wave, "Fac", bx - 600.0f, by, 0.1f, float3(0.24f, 0.11f, 0.04f), 0.9f,
                          float3(0.45f, 0.24f, 0.1f));
      g.link(col, "Color", bsdf, "Base Color");
      break;
    }
    case PRESET_CARPET: {
      p = {.color = {0.3f, 0.25f, 0.2f}, .roughness = 1.0f, .sheen = 1.0f, .specular = 0.2f};
      bNode *tex = g.noise(bx - 600.0f, by - 300.0f, 400.0f, 2.0f);
      g.bump(tex, "Fac", bsdf, 0.4f, bx - 300.0f, by - 300.0f);
      break;
    }
    case PRESET_VELVET:
      p = {.color = {0.25f, 0.01f, 0.03f}, .roughness = 1.0f, .sheen = 1.0f, .sheen_roughness = 0.3f,
           .specular = 0.2f};
      break;
    case PRESET_LEATHER: {
      p = {.color = {0.15f, 0.06f, 0.03f}, .roughness = 0.45f};
      bNode *vor = g.add(SH_NODE_TEX_VORONOI, bx - 600.0f, by - 300.0f);
      g.link(g.object_coords(bx - 850.0f, by - 300.0f), "Object", vor, "Vector");
      Graph::set(vor, "Scale", 80.0f);
      g.bump(vor, "Distance", bsdf, 0.5f, bx - 300.0f, by - 300.0f);
      break;
    }
    default:
      break;
  }
  principled_set(bsdf, p);

  if (p.transmission > 0.0f) {
    /* EEVEE: see what is behind the glass. */
    ma->blend_flag |= MA_BL_SS_REFRACTION;
  }
  ma->metallic = p.metallic;
  ma->roughness = p.roughness;
  return p.color;
}

static wmOperatorStatus material_preset_add_exec(bContext *C, wmOperator *op)
{
  Main *bmain = CTX_data_main(C);
  const int preset = RNA_enum_get(op->ptr, "preset");

  Vector<Object *> objects;
  CTX_DATA_BEGIN (C, Object *, ob, selected_editable_objects) {
    if (OB_TYPE_SUPPORT_MATERIAL(ob->type)) {
      objects.append(ob);
    }
  }
  CTX_DATA_END;
  if (objects.is_empty()) {
    BKE_report(op->reports, RPT_ERROR, "Select objects to give the material to");
    return OPERATOR_CANCELLED;
  }

  const char *name = "Material";
  RNA_enum_name(material_preset_items, preset, &name);
  Material *ma = BKE_material_add(bmain, name);
  const float3 color = material_preset_build(C, bmain, ma, preset);
  ma->r = color.x;
  ma->g = color.y;
  ma->b = color.z;
  BKE_ntree_update_after_single_tree_change(*bmain, *ma->nodetree);

  for (Object *ob : objects) {
    /* The active slot, or a new slot when the object has none. */
    BKE_object_material_assign(
        bmain, ob, ma, ob->actcol > 0 ? ob->actcol : 1, BKE_MAT_ASSIGN_USERPREF);
    DEG_id_tag_update(&ob->id, ID_RECALC_GEOMETRY);
    WM_event_add_notifier(C, NC_OBJECT | ND_OB_SHADING, ob);
  }
  /* BKE_material_add gave the material one user that no object holds. */
  id_us_min(&ma->id);

  DEG_relations_tag_update(bmain);
  WM_event_add_notifier(C, NC_MATERIAL | NA_ADDED, ma);
  return OPERATOR_FINISHED;
}

void MATERIAL_OT_preset_add(wmOperatorType *ot)
{
  ot->name = "Material Preset";
  ot->description = "Give the selected objects a new material with a ready node setup";
  ot->idname = "MATERIAL_OT_preset_add";

  ot->exec = material_preset_add_exec;
  ot->poll = ED_operator_objectmode;

  ot->flag = OPTYPE_REGISTER | OPTYPE_UNDO;

  ot->prop = RNA_def_enum(ot->srna, "preset", material_preset_items, PRESET_PRINCIPLED, "Preset", "");
}

/** \} */

}  // namespace blender
