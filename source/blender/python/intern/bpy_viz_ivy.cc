/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup pythonintern
 *
 * BlenderViz ivy: the geometry of `viz_ivy.build_mesh()` (stem tubes, leaves, flowers, grapes,
 * berries, custom leaf and fruit objects) in C++. The add-on's random number generator is called
 * in the same order as in Python, so the same ivy comes out. Vector math is in single precision,
 * as `mathutils` does it.
 */

#include <Python.h>

#include <cmath>
#include <cstring>
#include <string>
#include <vector>

#include "BLI_math_matrix_c.hh"
#include "BLI_math_vector_c.hh"

#include "bpy_viz_ivy.hh"

namespace blender {

namespace {

struct F3 {
  float x = 0, y = 0, z = 0;
  F3 operator+(const F3 &o) const { return {x + o.x, y + o.y, z + o.z}; }
  F3 operator-(const F3 &o) const { return {x - o.x, y - o.y, z - o.z}; }
  F3 operator*(float f) const { return {x * f, y * f, z * f}; }
  F3 operator-() const { return {-x, -y, -z}; }
  float dot(const F3 &o) const { return x * o.x + y * o.y + z * o.z; }
  F3 cross(const F3 &o) const { return {y * o.z - z * o.y, z * o.x - x * o.z, x * o.y - y * o.x}; }
  float length() const { return std::sqrt(dot(*this)); }
  F3 normalized() const
  {
    const float l = length();
    return l > 0 ? (*this) * (1.0f / l) : F3{0, 0, 0};
  }
  F3 orthogonal() const
  {
    float in[3] = {x, y, z}, out[3];
    ortho_v3_v3(out, in);
    return {out[0], out[1], out[2]};
  }
};

constexpr F3 UP{0, 0, 1};
constexpr double TAU = 6.28318530717958647692;

struct Rng {
  PyObject *obj = nullptr;
  bool error = false;

  double call(const char *method, PyObject *args)
  {
    if (error || args == nullptr) {
      Py_XDECREF(args);
      error = true;
      return 0.0;
    }
    PyObject *fn = PyObject_GetAttrString(obj, method);
    PyObject *r = fn ? PyObject_CallObject(fn, args) : nullptr;
    Py_XDECREF(fn);
    Py_DECREF(args);
    if (r == nullptr) {
      error = true;
      return 0.0;
    }
    const double v = PyFloat_AsDouble(r);
    Py_DECREF(r);
    return v;
  }
  double random() { return call("random", PyTuple_New(0)); }
  double uniform(double a, double b) { return call("uniform", Py_BuildValue("(dd)", a, b)); }
  double gauss() { return call("gauss", Py_BuildValue("(dd)", 0.0, 1.0)); }
  int randrange(int a, int b) { return int(call("randrange", Py_BuildValue("(ii)", a, b))); }
  int randrange(int n) { return int(call("randrange", Py_BuildValue("(i)", n))); }
  F3 unit()
  {
    const float a = float(gauss()), b = float(gauss()), c = float(gauss());
    const F3 v{a, b, c};
    return v.length() > 1e-9f ? v.normalized() : UP;
  }
};

struct Color {
  float r = 0, g = 0, b = 0, a = 1;
};

/** Faces of the mesh being built, with their material slot, random value and color. */
struct Builder {
  std::vector<float> co;
  std::vector<int> corner, loop_start, mat;
  std::vector<float> rand, color;

  int vert_count() const { return int(co.size() / 3); }
  void vert(const F3 &v) { co.insert(co.end(), {v.x, v.y, v.z}); }
  void face(std::initializer_list<int> f, int base, int m, const Color &c, float r)
  {
    loop_start.push_back(int(corner.size()));
    for (int i : f) {
      corner.push_back(base + i);
    }
    mat.push_back(m);
    rand.push_back(r);
    color.insert(color.end(), {c.r, c.g, c.b, c.a});
  }
  void face(const std::vector<int> &f, int base, int m, const Color &c, float r)
  {
    loop_start.push_back(int(corner.size()));
    for (int i : f) {
      corner.push_back(base + i);
    }
    mat.push_back(m);
    rand.push_back(r);
    color.insert(color.end(), {c.r, c.g, c.b, c.a});
  }
};

struct Geometry {
  std::vector<F3> verts;
  std::vector<std::vector<int>> faces;
  std::vector<int> mats;
};

struct Stem {
  std::vector<F3> points, normals;
  float radius = 0;
  int depth = 0;
};

struct Outline {
  std::vector<F3> pts;
  F3 center;
};

enum { SLOT_STEM = 0, SLOT_LEAF, SLOT_PETAL, SLOT_FRUIT, SLOT_CENTER };

struct Ivy {
  Rng rng;
  Builder mb;
  std::vector<Stem> stems;
  /* Settings. */
  Color stem_color, leaf_a, leaf_b, fruit_color;
  bool leaves = false, fruit_hang = false, has_custom_leaf = false, has_custom_fruit = false;
  std::string fruit = "NONE";
  double leaf_density = 0, leaf_size = 0, leaf_random = 0, stem_radius = 0, fruit_density = 0,
         fruit_size = 0;
  std::vector<Outline> outlines;
  Geometry custom_leaf, custom_fruit, sphere, sphere_small;
  int leaf_base = 0, fruit_base = 0;

  void add(const std::vector<F3> &verts, const Geometry &shape, int m, const Color &c, float r)
  {
    const int base = mb.vert_count();
    for (const F3 &v : verts) {
      mb.vert(v);
    }
    for (const auto &f : shape.faces) {
      mb.face(f, base, m, c, r);
    }
  }

  /** A custom object placed with axes (scaled) and an origin. */
  void add_custom(const Geometry &g, const F3 &x, const F3 &y, const F3 &z, const F3 &o, int slot_base,
                  const Color &c, float r)
  {
    const int base = mb.vert_count();
    for (const F3 &v : g.verts) {
      mb.vert(x * v.x + y * v.y + z * v.z + o);
    }
    for (size_t i = 0; i < g.faces.size(); i++) {
      mb.face(g.faces[i], base, slot_base + g.mats[i], c, r);
    }
  }

  static void frame(const F3 &normal, const F3 &forward, F3 &x, F3 &y, F3 &z)
  {
    y = forward - normal * forward.dot(normal);
    y = y.length() > 1e-6f ? y.normalized() : normal.orthogonal().normalized();
    x = y.cross(normal).normalized();
    z = normal;
  }

  static Color mix(const Color &a, const Color &b, double t)
  {
    return {float(a.r + (b.r - a.r) * t), float(a.g + (b.g - a.g) * t), float(a.b + (b.b - a.b) * t), 1.0f};
  }

  Color vary(const Color &c, double amount = 0.15)
  {
    const double f = 1.0 + rng.uniform(-amount, amount);
    return {float(std::min(c.r * f, 1.0)), float(std::min(c.g * f, 1.0)), float(std::min(c.b * f, 1.0)), 1.0f};
  }

  void stem_tubes()
  {
    const int sides = 5;
    for (const Stem &stem : stems) {
      const int count = int(stem.points.size());
      if (count < 2) {
        continue;
      }
      const int base = mb.vert_count();
      bool have_prev = false;
      F3 prev_side;
      for (int i = 0; i < count; i++) {
        const F3 &p = stem.points[i];
        const F3 a = stem.points[std::max(i - 1, 0)];
        const F3 b = stem.points[std::min(i + 1, count - 1)];
        F3 t = b - a;
        t = t.length() > 1e-9f ? t.normalized() : UP;
        F3 side = t.cross(stem.normals[i]);
        if (side.length() < 1e-6f) {
          side = have_prev ? prev_side : t.orthogonal();
        }
        side = side.normalized();
        prev_side = side;
        have_prev = true;
        const F3 other = t.cross(side).normalized();
        const float r = float(stem.radius * (1.0 - 0.75 * (double(i) / (count - 1))));
        for (int k = 0; k < sides; k++) {
          const double ang = TAU * k / sides;
          mb.vert(p + (side * float(std::cos(ang)) + other * float(std::sin(ang))) * r);
        }
      }
      for (int i = 0; i < count - 1; i++) {
        for (int k = 0; k < sides; k++) {
          const int a = i * sides + k, b = i * sides + (k + 1) % sides;
          mb.face({a, b, b + sides, a + sides}, base, SLOT_STEM, stem_color, 0.0f);
        }
      }
    }
  }

  template<typename Place> void along(double density, Place place, bool skip_vine)
  {
    if (density <= 0) {
      return;
    }
    const double spacing = 1.0 / density;
    for (const Stem &stem : stems) {
      if (skip_vine && stem.depth == 0) {
        continue;
      }
      double acc = rng.random() * spacing;
      for (size_t i = 1; i < stem.points.size() && !rng.error; i++) {
        acc += double((stem.points[i] - stem.points[i - 1]).length());
        while (acc >= spacing && !rng.error) {
          acc -= spacing;
          place(stem, int(i));
        }
      }
    }
  }

  void add_leaf(const Stem &stem, int i)
  {
    const F3 p = stem.points[i], n = stem.normals[i];
    F3 t = stem.points[i] - stem.points[i - 1];
    t = t.length() > 1e-9f ? t.normalized() : UP;
    F3 side = t.cross(n);
    side = side.length() > 1e-6f ? side.normalized() : t.orthogonal().normalized();
    const float sgn = rng.random() < 0.5 ? 1.0f : -1.0f;
    F3 stalk = side * (sgn * 0.8f) - UP * 0.35f + n * 0.3f + t * float(rng.uniform(-0.3, 0.3));
    stalk = stalk.length() > 1e-9f ? stalk.normalized() : side;
    double size = leaf_size * (1.0 - leaf_random * rng.random());
    if (stem.depth >= 2) {
      size *= 0.8;
    }
    const F3 normal = (n * 1.0f + UP * 0.35f + rng.unit() * 0.25f).normalized();
    F3 x, y, z;
    frame(normal, stalk, x, y, z);
    const F3 origin = p + stalk * float(size * 0.35) + normal * float(stem_radius);
    const double r = rng.random();
    const Color color = mix(leaf_a, leaf_b, r);
    const float fs = float(size);
    if (has_custom_leaf) {
      add_custom(custom_leaf, x * fs, y * fs, z * fs, origin, leaf_base, color, float(r));
      return;
    }
    const Outline &ol = outlines[rng.randrange(int(outlines.size()))];
    const double cup = 0.12 + 0.1 * rng.random();
    auto place = [&](const F3 &v) {
      const float zz = float(-cup * (v.x * v.x * 4.0) + 0.08 * v.y);
      return origin + (x * v.x + y * v.y + z * zz) * fs;
    };
    const int base = mb.vert_count();
    mb.vert(place(ol.center));
    for (const F3 &v : ol.pts) {
      mb.vert(place(v));
    }
    const int m = int(ol.pts.size());
    for (int k = 0; k < m; k++) {
      mb.face({0, 1 + k, 1 + (k + 1) % m}, base, SLOT_LEAF, color, float(r));
    }
  }

  void sphere_at(const Geometry &sph, const F3 &c, float scale, int slot, const Color &color, float r)
  {
    std::vector<F3> verts;
    for (const F3 &v : sph.verts) {
      verts.push_back(c + v * scale);
    }
    add(verts, sph, slot, color, r);
  }

  void add_fruit(const Stem &stem, int i)
  {
    const F3 p = stem.points[i], n = stem.normals[i];
    const bool hanging = fruit == "GRAPES" || (fruit == "CUSTOM" && fruit_hang);
    if (hanging && n.dot(UP) > 0.7f) {
      return; /* The stem lies on the ground or a top: no room to hang. */
    }
    const double size = fruit_size * rng.uniform(0.75, 1.15);
    const float fs = float(size);
    const Color color = vary(fruit_color);
    const float r = float(rng.random());
    const F3 down{0, 0, -1};
    if (fruit == "CUSTOM") {
      F3 x, y, z;
      if (fruit_hang) {
        frame(-down, n, x, y, z); /* -Z of the object hangs down. */
      }
      else {
        frame(n, UP, x, y, z); /* +Z of the object faces out. */
      }
      add_custom(custom_fruit, x * fs, y * fs, z * fs, p + n * float(stem_radius * 2.0), fruit_base, color, r);
    }
    else if (fruit == "FLOWERS") {
      const F3 facing = (n + UP * 0.3f + rng.unit() * 0.2f).normalized();
      F3 x, y, z;
      frame(facing, UP, x, y, z);
      const F3 center = p + facing * float(stem_radius * 2.0 + size * 0.1);
      const int petals = 5;
      const double twist = rng.random() * TAU;
      for (int k = 0; k < petals; k++) {
        const double a = twist + TAU * k / petals;
        const F3 d = x * float(std::cos(a)) + y * float(std::sin(a));
        const F3 w = x * float(-std::sin(a)) + y * float(std::cos(a));
        std::vector<F3> outline{center + d * float(size * 0.08) + z * float(size * 0.02)};
        for (int j = 1; j < 8; j++) {
          const double t = j / 8.0;
          const double half = std::pow(std::sin(M_PI_IVY * t), 0.8) * size * 0.16;
          const double al = size * (0.08 + 0.42 * t);
          const F3 lift = z * float(size * 0.12 * t * t);
          outline.push_back(center + d * float(al) + w * float(half) + lift);
        }
        outline.push_back(center + d * float(size * 0.52) + z * float(size * 0.12));
        for (int j = 7; j > 0; j--) {
          const double t = j / 8.0;
          const double half = std::pow(std::sin(M_PI_IVY * t), 0.8) * size * 0.16;
          const double al = size * (0.08 + 0.42 * t);
          const F3 lift = z * float(size * 0.12 * t * t);
          outline.push_back(center + d * float(al) - w * float(half) + lift);
        }
        const int base = mb.vert_count();
        mb.vert(center + d * float(size * 0.25) + z * float(size * 0.04));
        for (const F3 &v : outline) {
          mb.vert(v);
        }
        const int m = int(outline.size());
        for (int j = 0; j < m; j++) {
          mb.face({0, 1 + j, 1 + (j + 1) % m}, base, SLOT_PETAL, color, r);
        }
      }
      sphere_at(sphere_small, center, float(size * 0.09), SLOT_CENTER, Color{0.8f, 0.55f, 0.05f, 1.0f}, r);
    }
    else if (fruit == "GRAPES") {
      const F3 top = p + n * float(stem_radius * 2.0 + size * 0.25);
      /* The stalk, then the bunch: rings of grapes, narrower to the bottom. */
      const int base = mb.vert_count();
      const F3 offs[3] = {{0.002f, 0, 0}, {-0.001f, 0.0017f, 0}, {-0.001f, -0.0017f, 0}};
      for (int j = 0; j < 3; j++) {
        const F3 q = top + down * float(size * 0.15 * j);
        for (const F3 &v : offs) {
          mb.vert(q + v);
        }
      }
      for (const auto &f : std::vector<std::vector<int>>{
               {0, 1, 4, 3}, {1, 2, 5, 4}, {2, 0, 3, 5}, {3, 4, 7, 6}, {4, 5, 8, 7}, {5, 3, 6, 8}})
      {
        mb.face(f, base, SLOT_STEM, stem_color, r);
      }
      const double grape = size * 0.085;
      const int rows = 7;
      const F3 start = top + down * float(size * 0.25);
      for (int row = 0; row < rows && !rng.error; row++) {
        const double f = double(row) / (rows - 1);
        const double ring = size * 0.28 * std::pow(1.0 - f, 0.7) + grape * 0.3;
        const int count = std::max(1, int(std::nearbyint(TAU * ring / (grape * 2.1))));
        const double off = rng.random() * TAU;
        for (int k = 0; k < count && !rng.error; k++) {
          const double a = off + TAU * k / count;
          F3 c = start + down * float(f * size * 0.75) +
                 F3{float(std::cos(a)), float(std::sin(a)), 0.0f} * float(ring);
          c = c + rng.unit() * float(grape * 0.25);
          const double g = grape * rng.uniform(0.85, 1.1);
          std::vector<F3> verts;
          for (const F3 &v : sphere.verts) {
            verts.push_back(c + v * float(g));
          }
          add(verts, sphere, SLOT_FRUIT, vary(color, 0.1), r);
        }
      }
    }
    else if (fruit == "BERRIES") {
      const F3 base = p + n * float(stem_radius * 2.0 + size * 0.1);
      const double berry = size * 0.12;
      const int count = rng.randrange(5, 10);
      for (int k = 0; k < count && !rng.error; k++) {
        const F3 d = (rng.unit() + n * 0.8f + down * 0.3f).normalized();
        const F3 c = base + d * float(size * rng.uniform(0.2, 0.35));
        std::vector<F3> verts;
        for (const F3 &v : sphere_small.verts) {
          verts.push_back(c + v * float(berry));
        }
        add(verts, sphere_small, SLOT_FRUIT, vary(color, 0.1), r);
      }
    }
  }

  static constexpr double M_PI_IVY = 3.14159265358979323846;

  void build()
  {
    stem_tubes();
    if (leaves) {
      along(leaf_density, [&](const Stem &s, int i) { add_leaf(s, i); }, false);
    }
    if (fruit != "NONE" && (fruit != "CUSTOM" || has_custom_fruit)) {
      along(fruit_density, [&](const Stem &s, int i) { add_fruit(s, i); },
            fruit == "GRAPES" || fruit == "BERRIES");
    }
  }
};

/* -------------------------------------------------------------------- */
/** \name Reading
 * \{ */

static bool read_floats(PyObject *seq, std::vector<float> &out)
{
  PyObject *fast = PySequence_Fast(seq, "expected a sequence of numbers");
  if (fast == nullptr) {
    return false;
  }
  const Py_ssize_t n = PySequence_Fast_GET_SIZE(fast);
  out.resize(size_t(n));
  for (Py_ssize_t i = 0; i < n; i++) {
    out[size_t(i)] = float(PyFloat_AsDouble(PySequence_Fast_GET_ITEM(fast, i)));
  }
  Py_DECREF(fast);
  return !PyErr_Occurred();
}

static std::vector<F3> f3s(const std::vector<float> &f)
{
  std::vector<F3> r(f.size() / 3);
  for (size_t i = 0; i < r.size(); i++) {
    r[i] = {f[i * 3], f[i * 3 + 1], f[i * 3 + 2]};
  }
  return r;
}

static PyObject *item(PyObject *d, const char *k)
{
  PyObject *v = PyDict_GetItemString(d, k);
  if (v == nullptr) {
    PyErr_Format(PyExc_KeyError, "viz ivy: missing '%s'", k);
  }
  return v;
}

static bool read_color(PyObject *d, const char *k, Color &c)
{
  std::vector<float> f;
  PyObject *v = item(d, k);
  if (v == nullptr || !read_floats(v, f) || f.size() < 3) {
    return false;
  }
  c = {f[0], f[1], f[2], f.size() > 3 ? f[3] : 1.0f};
  return true;
}

/** (verts, faces, mats): verts flat, faces as a list of index lists. */
static bool read_geometry(PyObject *g, Geometry &out)
{
  PyObject *verts, *faces, *mats;
  if (!PyArg_ParseTuple(g, "OOO", &verts, &faces, &mats)) {
    return false;
  }
  std::vector<float> f;
  if (!read_floats(verts, f)) {
    return false;
  }
  out.verts = f3s(f);
  PyObject *fast = PySequence_Fast(faces, "faces");
  if (fast == nullptr) {
    return false;
  }
  for (Py_ssize_t i = 0; i < PySequence_Fast_GET_SIZE(fast); i++) {
    std::vector<float> idx;
    if (!read_floats(PySequence_Fast_GET_ITEM(fast, i), idx)) {
      Py_DECREF(fast);
      return false;
    }
    std::vector<int> face;
    for (float x : idx) {
      face.push_back(int(x));
    }
    out.faces.push_back(face);
  }
  Py_DECREF(fast);
  std::vector<float> m;
  if (!read_floats(mats, m)) {
    return false;
  }
  for (float x : m) {
    out.mats.push_back(int(x));
  }
  out.mats.resize(out.faces.size(), 0);
  return true;
}

/** \} */

template<typename T> static PyObject *bytes_of(const std::vector<T> &v)
{
  return PyBytes_FromStringAndSize(reinterpret_cast<const char *>(v.data()), Py_ssize_t(v.size() * sizeof(T)));
}

/**
 * build(desc, rng) -> (co, loop_start, corner_verts, material_index, random, color)
 * float32 / int32 buffers for foreach_set.
 */
static PyObject *viz_ivy_build(PyObject * /*self*/, PyObject *args)
{
  PyObject *d, *rng;
  if (!PyArg_ParseTuple(args, "O!O:build", &PyDict_Type, &d, &rng)) {
    return nullptr;
  }
  Ivy ivy;
  ivy.rng.obj = rng;
  if (!read_color(d, "stem_color", ivy.stem_color) || !read_color(d, "leaf_color_a", ivy.leaf_a) ||
      !read_color(d, "leaf_color_b", ivy.leaf_b) || !read_color(d, "fruit_color", ivy.fruit_color))
  {
    return nullptr;
  }
  ivy.stem_color.a = 1.0f;
  auto num = [&](const char *k) {
    PyObject *v = item(d, k);
    return v ? PyFloat_AsDouble(v) : 0.0;
  };
  ivy.leaves = num("leaves") != 0.0;
  ivy.fruit_hang = num("fruit_hang") != 0.0;
  ivy.leaf_density = num("leaf_density");
  ivy.leaf_size = num("leaf_size");
  ivy.leaf_random = num("leaf_random");
  ivy.stem_radius = num("stem_radius");
  ivy.fruit_density = num("fruit_density");
  ivy.fruit_size = num("fruit_size");
  ivy.leaf_base = int(num("leaf_base"));
  ivy.fruit_base = int(num("fruit_base"));
  if (PyObject *f = item(d, "fruit")) {
    ivy.fruit = PyUnicode_AsUTF8(f);
  }
  if (PyErr_Occurred()) {
    return nullptr;
  }
  /* Stems: [(points flat, normals flat, radius, depth)]. */
  PyObject *stems = item(d, "stems");
  if (stems == nullptr) {
    return nullptr;
  }
  for (Py_ssize_t i = 0; i < PyList_Size(stems); i++) {
    PyObject *pts, *nrm;
    double radius;
    int depth;
    if (!PyArg_ParseTuple(PyList_GetItem(stems, i), "OOdi", &pts, &nrm, &radius, &depth)) {
      return nullptr;
    }
    Stem s;
    std::vector<float> a, b;
    if (!read_floats(pts, a) || !read_floats(nrm, b)) {
      return nullptr;
    }
    s.points = f3s(a);
    s.normals = f3s(b);
    s.radius = float(radius);
    s.depth = depth;
    ivy.stems.push_back(std::move(s));
  }
  /* Leaf outlines: [(outline flat, center)]. */
  PyObject *outlines = item(d, "outlines");
  if (outlines == nullptr) {
    return nullptr;
  }
  for (Py_ssize_t i = 0; i < PyList_Size(outlines); i++) {
    PyObject *pts, *center;
    if (!PyArg_ParseTuple(PyList_GetItem(outlines, i), "OO", &pts, &center)) {
      return nullptr;
    }
    std::vector<float> a, c;
    if (!read_floats(pts, a) || !read_floats(center, c) || c.size() < 3) {
      return nullptr;
    }
    ivy.outlines.push_back({f3s(a), F3{c[0], c[1], c[2]}});
  }
  if (!read_geometry(item(d, "sphere"), ivy.sphere) || !read_geometry(item(d, "sphere_small"), ivy.sphere_small)) {
    return nullptr;
  }
  PyObject *cl = PyDict_GetItemString(d, "custom_leaf");
  if (cl && cl != Py_None) {
    if (!read_geometry(cl, ivy.custom_leaf)) {
      return nullptr;
    }
    ivy.has_custom_leaf = true;
  }
  PyObject *cf = PyDict_GetItemString(d, "custom_fruit");
  if (cf && cf != Py_None) {
    if (!read_geometry(cf, ivy.custom_fruit)) {
      return nullptr;
    }
    ivy.has_custom_fruit = true;
  }

  ivy.build();
  if (ivy.rng.error) {
    return nullptr;
  }
  /* to_local: a 4x4 matrix in memory order, applied to every vertex. */
  PyObject *tl = PyDict_GetItemString(d, "to_local");
  if (tl && tl != Py_None) {
    std::vector<float> m;
    if (!read_floats(tl, m) || m.size() != 16) {
      return nullptr;
    }
    float mat[4][4];
    memcpy(mat, m.data(), sizeof(mat));
    for (size_t i = 0; i < ivy.mb.co.size(); i += 3) {
      mul_m4_v3(mat, &ivy.mb.co[i]);
    }
  }
  return Py_BuildValue("(NNNNNN)",
                       bytes_of(ivy.mb.co),
                       bytes_of(ivy.mb.loop_start),
                       bytes_of(ivy.mb.corner),
                       bytes_of(ivy.mb.mat),
                       bytes_of(ivy.mb.rand),
                       bytes_of(ivy.mb.color));
}

static PyMethodDef viz_ivy_methods[] = {
    {"build",
     viz_ivy_build,
     METH_VARARGS,
     "build(description, rng) -> (co, loop_start, corner_verts, material_index, random, color)\n\n"
     "The geometry of viz_ivy.build_mesh(), in C++."},
    {nullptr, nullptr, 0, nullptr},
};

static PyModuleDef viz_ivy_module = {
    PyModuleDef_HEAD_INIT,
    "_viz_ivy",
    "BlenderViz ivy, in C++.",
    -1,
    viz_ivy_methods,
    nullptr,
    nullptr,
    nullptr,
    nullptr,
};

}  // namespace

PyObject *BPyInit__viz_ivy()
{
  return PyModule_Create(&viz_ivy_module);
}

}  // namespace blender
