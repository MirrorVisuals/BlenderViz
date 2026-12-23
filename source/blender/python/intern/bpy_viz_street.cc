/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup pythonintern
 *
 * BlenderViz street furniture: bus and tram stop shelters, traffic signals (on poles or on an arm
 * over the road, with a standing and a walking person for pedestrians), street lamps and a 12 m city
 * bus, as mesh buffers. The materials (by index) and the placing are up to `viz_traffic.py`.
 */

#include <Python.h>

#include <algorithm>
#include <array>
#include <cmath>
#include <cstring>
#include <functional>
#include <string>
#include <unordered_map>
#include <vector>

#include "bpy_viz_street.hh"

namespace blender {

namespace {

constexpr double PI = 3.14159265358979323846;

struct V3 {
  double x = 0, y = 0, z = 0;
  V3 operator+(const V3 &o) const { return {x + o.x, y + o.y, z + o.z}; }
  V3 operator-(const V3 &o) const { return {x - o.x, y - o.y, z - o.z}; }
  V3 operator*(double f) const { return {x * f, y * f, z * f}; }
  V3 operator-() const { return {-x, -y, -z}; }
  double dot(const V3 &o) const { return x * o.x + y * o.y + z * o.z; }
  V3 cross(const V3 &o) const { return {y * o.z - z * o.y, z * o.x - x * o.z, x * o.y - y * o.x}; }
  double len() const { return std::sqrt(dot(*this)); }
  V3 unit() const
  {
    const double l = len();
    return l > 1e-12 ? (*this) * (1.0 / l) : V3{0, 0, 1};
  }
};

struct P2 {
  double x = 0, y = 0;
};

constexpr V3 X{1, 0, 0}, Y{0, 1, 0}, Z{0, 0, 1};

/** Where a part stands: its own axes in the whole. */
struct Frame {
  V3 o, x = X, y = Y, z = Z;
  V3 operator()(const V3 &p) const { return o + x * p.x + y * p.y + z * p.z; }
};

/** A mesh being put together; everything goes through the frame `at`. */
struct Mesh {
  std::vector<float> co;
  std::vector<int> start{0}, corner, mat;
  std::vector<char> smooth;
  Frame at;

  int v(const V3 &p)
  {
    const V3 q = at(p);
    co.insert(co.end(), {float(q.x), float(q.y), float(q.z)});
    return int(co.size() / 3) - 1;
  }
  V3 pos(int i) const { return {co[i * 3], co[i * 3 + 1], co[i * 3 + 2]}; }

  void face(const std::vector<int> &f, int m, bool sm = false)
  {
    corner.insert(corner.end(), f.begin(), f.end());
    start.push_back(int(corner.size()));
    mat.push_back(m);
    smooth.push_back(sm);
  }
  /** A face looking away from `c` (in the part's own axes). */
  void face_out(std::vector<int> f, int m, const V3 &c, bool sm = false)
  {
    V3 n, mid;
    for (size_t i = 0; i < f.size(); i++) {
      const V3 a = pos(f[i]), b = pos(f[(i + 1) % f.size()]);
      n = n + a.cross(b);
      mid = mid + a;
    }
    mid = mid * (1.0 / double(f.size()));
    if (n.dot(mid - at(c)) < 0) {
      std::reverse(f.begin(), f.end());
    }
    face(f, m, sm);
  }

  /** A flat outline (counter-clockwise seen from right x up) at `o`. */
  void poly(const std::vector<P2> &pts, const V3 &o, const V3 &right, const V3 &up, int m)
  {
    std::vector<int> f;
    double area = 0;
    for (size_t i = 0; i < pts.size(); i++) {
      const P2 &a = pts[i], &b = pts[(i + 1) % pts.size()];
      area += a.x * b.y - a.y * b.x;
    }
    for (const P2 &p : pts) {
      f.push_back(v(o + right * p.x + up * p.y));
    }
    if (area < 0) {
      std::reverse(f.begin(), f.end());
    }
    face(f, m);
  }
  /** The outline as a plate `t` thick: its front at `o`, its back behind it. */
  void plate(std::vector<P2> pts, const V3 &o, const V3 &right, const V3 &up, double t, int front, int side, int back = -1)
  {
    double area = 0;
    for (size_t i = 0; i < pts.size(); i++) {
      const P2 &a = pts[i], &b = pts[(i + 1) % pts.size()];
      area += a.x * b.y - a.y * b.x;
    }
    if (area < 0) {
      std::reverse(pts.begin(), pts.end());
    }
    const V3 n = right.cross(up).unit();
    poly(pts, o, right, up, front);
    std::vector<int> f;
    for (size_t i = pts.size(); i-- > 0;) {
      f.push_back(v(o - n * t + right * pts[i].x + up * pts[i].y));
    }
    face(f, back < 0 ? side : back);
    for (size_t i = 0; i < pts.size(); i++) {
      const P2 &a = pts[i], &b = pts[(i + 1) % pts.size()];
      const V3 pa = o + right * a.x + up * a.y, pb = o + right * b.x + up * b.y;
      face({v(pa - n * t), v(pb - n * t), v(pb), v(pa)}, side);
    }
  }

  /** A box with its edges cut off by `r`. */
  void box(const V3 &c, const V3 &size, int m, double r = 0.0)
  {
    const double h[3] = {size.x / 2, size.y / 2, size.z / 2};
    r = std::min({r, h[0] * 0.95, h[1] * 0.95, h[2] * 0.95});
    int id[8][3];
    for (int k = 0; k < 8; k++) {
      const double s[3] = {k & 1 ? 1.0 : -1.0, k & 2 ? 1.0 : -1.0, k & 4 ? 1.0 : -1.0};
      for (int a = 0; a < 3; a++) {
        if (r <= 0 && a > 0) {
          id[k][a] = id[k][0];
          continue;
        }
        double p[3];
        for (int i = 0; i < 3; i++) {
          p[i] = s[i] * (i == a ? h[i] : h[i] - r);
        }
        id[k][a] = v(c + V3{p[0], p[1], p[2]});
      }
    }
    for (int a = 0; a < 3; a++) {
      const int b = (a + 1) % 3, d = (a + 2) % 3;
      for (int s = 0; s < 2; s++) {
        const int k = s << a;
        face_out({id[k][a], id[k | 1 << b][a], id[k | 1 << b | 1 << d][a], id[k | 1 << d][a]}, m, c);
        if (r > 0) {
          for (int s2 = 0; s2 < 2; s2++) { /* The edge between sides a and b, along d. */
            const int k2 = k | s2 << b;
            face_out({id[k2][a], id[k2][b], id[k2 | 1 << d][b], id[k2 | 1 << d][a]}, m, c);
          }
        }
      }
    }
    if (r > 0) {
      for (int k = 0; k < 8; k++) {
        face_out({id[k][0], id[k][1], id[k][2]}, m, c);
      }
    }
  }

  static void across(const V3 &d, V3 &a, V3 &b)
  {
    a = d.cross(std::abs(d.z) < 0.9 ? Z : X).unit();
    b = d.cross(a).unit();
  }

  /** A round bar along points, with a radius at each; ends closed. */
  void bar(const std::vector<V3> &p, const std::vector<double> &r, int m, int n = 16, bool caps = true)
  {
    std::vector<std::vector<int>> ring;
    V3 a, b;
    for (size_t i = 0; i < p.size(); i++) {
      const V3 d = (p[std::min(i + 1, p.size() - 1)] - p[i ? i - 1 : 0]).unit();
      if (i == 0) {
        across(d, a, b);
      }
      else {
        a = (a - d * a.dot(d)).unit();
        b = d.cross(a);
      }
      ring.emplace_back();
      for (int k = 0; k < n; k++) {
        const double t = 2 * PI * k / n;
        ring.back().push_back(v(p[i] + (a * std::cos(t) + b * std::sin(t)) * r[std::min(i, r.size() - 1)]));
      }
    }
    for (size_t i = 0; i + 1 < p.size(); i++) {
      for (int k = 0; k < n; k++) {
        const int j = (k + 1) % n;
        face({ring[i][k], ring[i][j], ring[i + 1][j], ring[i + 1][k]}, m, true);
      }
    }
    if (caps) {
      for (const size_t e : {size_t(0), p.size() - 1}) {
        const V3 d = e ? (p[e] - p[e - 1]).unit() : (p[0] - p[1]).unit();
        std::vector<int> f;
        for (const int i : ring[e]) { /* Its own points: a sharp edge. */
          co.insert(co.end(), {co[i * 3], co[i * 3 + 1], co[i * 3 + 2]});
          f.push_back(int(co.size() / 3) - 1);
        }
        face_out(f, m, p[e] - d * 0.01);
      }
    }
  }
  void bar(const V3 &a, const V3 &b, double r, int m, int n = 16) { bar({a, b}, {r, r}, m, n); }

  /** A turned part: (radius, along the axis) from `o` along `d`, a material for each step. */
  void lathe(const V3 &o, const V3 &d, const std::vector<P2> &prof, const std::vector<int> &mats, int n, bool sm = true)
  {
    V3 a, b;
    across(d, a, b);
    for (size_t i = 0; i + 1 < prof.size(); i++) {
      std::vector<int> r[2];
      for (int e = 0; e < 2; e++) {
        const P2 &q = prof[i + e];
        for (int k = 0; k < (q.x > 1e-9 ? n : 1); k++) {
          const double t = 2 * PI * k / n;
          r[e].push_back(v(o + d * q.y + (a * std::cos(t) + b * std::sin(t)) * q.x));
        }
      }
      const int m = mats[std::min(i, mats.size() - 1)];
      for (int k = 0; k < n; k++) {
        const int j = (k + 1) % n;
        if (r[0].size() == 1 && r[1].size() == 1) {
          break;
        }
        if (r[0].size() == 1) {
          face({r[0][0], r[1][j], r[1][k]}, m, sm);
        }
        else if (r[1].size() == 1) {
          face({r[0][k], r[0][j], r[1][0]}, m, sm);
        }
        else {
          face({r[0][k], r[0][j], r[1][j], r[1][k]}, m, sm);
        }
      }
    }
  }
};

std::vector<P2> rect(double x0, double y0, double x1, double y1, double r = 0, int n = 5)
{
  if (r <= 0) {
    return {{x0, y0}, {x1, y0}, {x1, y1}, {x0, y1}};
  }
  std::vector<P2> o;
  const P2 c[4] = {{x1 - r, y0 + r}, {x1 - r, y1 - r}, {x0 + r, y1 - r}, {x0 + r, y0 + r}};
  for (int q = 0; q < 4; q++) {
    for (int i = 0; i <= n; i++) {
      const double t = -PI / 2 + PI / 2 * (q + double(i) / n);
      o.push_back({c[q].x + r * std::cos(t), c[q].y + r * std::sin(t)});
    }
  }
  return o;
}

std::vector<P2> disc(double x, double y, double r, int n = 24)
{
  std::vector<P2> o;
  for (int i = 0; i < n; i++) {
    o.push_back({x + r * std::cos(2 * PI * i / n), y + r * std::sin(2 * PI * i / n)});
  }
  return o;
}

/* -------------------------------------------------------------------- */
/** \name Letters of dots, for the displays
 * \{ */

const unsigned char *glyph(char c)
{
  static const unsigned char digits[10][5] = {
      {0x3E, 0x51, 0x49, 0x45, 0x3E}, {0x00, 0x42, 0x7F, 0x40, 0x00}, {0x42, 0x61, 0x51, 0x49, 0x46},
      {0x21, 0x41, 0x45, 0x4B, 0x31}, {0x18, 0x14, 0x12, 0x7F, 0x10}, {0x27, 0x45, 0x45, 0x45, 0x39},
      {0x3C, 0x4A, 0x49, 0x49, 0x30}, {0x01, 0x71, 0x09, 0x05, 0x03}, {0x36, 0x49, 0x49, 0x49, 0x36},
      {0x06, 0x49, 0x49, 0x29, 0x1E}};
  static const unsigned char letters[26][5] = {
      {0x7E, 0x11, 0x11, 0x11, 0x7E}, {0x7F, 0x49, 0x49, 0x49, 0x36}, {0x3E, 0x41, 0x41, 0x41, 0x22},
      {0x7F, 0x41, 0x41, 0x22, 0x1C}, {0x7F, 0x49, 0x49, 0x49, 0x41}, {0x7F, 0x09, 0x09, 0x09, 0x01},
      {0x3E, 0x41, 0x49, 0x49, 0x7A}, {0x7F, 0x08, 0x08, 0x08, 0x7F}, {0x00, 0x41, 0x7F, 0x41, 0x00},
      {0x20, 0x40, 0x41, 0x3F, 0x01}, {0x7F, 0x08, 0x14, 0x22, 0x41}, {0x7F, 0x40, 0x40, 0x40, 0x40},
      {0x7F, 0x02, 0x0C, 0x02, 0x7F}, {0x7F, 0x04, 0x08, 0x10, 0x7F}, {0x3E, 0x41, 0x41, 0x41, 0x3E},
      {0x7F, 0x09, 0x09, 0x09, 0x06}, {0x3E, 0x41, 0x51, 0x21, 0x5E}, {0x7F, 0x09, 0x19, 0x29, 0x46},
      {0x46, 0x49, 0x49, 0x49, 0x31}, {0x01, 0x01, 0x7F, 0x01, 0x01}, {0x3F, 0x40, 0x40, 0x40, 0x3F},
      {0x1F, 0x20, 0x40, 0x20, 0x1F}, {0x3F, 0x40, 0x38, 0x40, 0x3F}, {0x63, 0x14, 0x08, 0x14, 0x63},
      {0x07, 0x08, 0x70, 0x08, 0x07}, {0x61, 0x51, 0x49, 0x45, 0x43}};
  static const unsigned char blank[5] = {0, 0, 0, 0, 0};
  if (c >= '0' && c <= '9') {
    return digits[c - '0'];
  }
  if (c >= 'a' && c <= 'z') {
    c = char(c - 'a' + 'A');
  }
  return c >= 'A' && c <= 'Z' ? letters[c - 'A'] : blank;
}

/** Text in dots `p` apart, its lower left at `o`; returns its width. */
double dots(Mesh &m, const std::string &s, const V3 &o, const V3 &right, const V3 &up, double p, int mat, bool draw = true)
{
  double x = 0;
  for (const char c : s) {
    const unsigned char *g = glyph(c);
    for (int i = 0; i < 5; i++) {
      for (int j = 0; j < 7; j++) {
        if (draw && (g[i] >> j & 1)) {
          const double a = x + i * p, b = (6 - j) * p, d = p * 0.82;
          m.poly(rect(a, b, a + d, b + d), o, right, up, mat);
        }
      }
    }
    x += (c == ' ' ? 4 : 6) * p;
  }
  return x - p;
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Traffic signals
 *
 * Materials: 0 pole, 1 housing, 2 red, 3 amber, 4 green, 5 person red, 6 person green, 7 arrow,
 * 8 white, 9 yellow, 10 dark lens.
 * \{ */

/** A round of strokes: a limb of a figure, in a plane. */
void stroke(Mesh &m, const std::vector<P2> &p, double w, const V3 &o, const V3 &right, const V3 &up, int mat)
{
  for (size_t i = 0; i + 1 < p.size(); i++) {
    const double dx = p[i + 1].x - p[i].x, dy = p[i + 1].y - p[i].y, l = std::hypot(dx, dy);
    if (l < 1e-9) {
      continue;
    }
    const double t = std::atan2(dy, dx);
    std::vector<P2> f;
    for (int e = 0; e < 2; e++) {
      for (int k = 0; k <= 6; k++) {
        const double a = t + (e ? -PI / 2 : PI / 2) + PI * k / 6;
        const P2 &c = p[i + e];
        f.push_back({c.x + w / 2 * std::cos(a), c.y + w / 2 * std::sin(a)});
      }
    }
    m.poly(f, o, right, up, mat);
  }
}

/** The person: standing still (facing us) or walking (to our left), `s` high. */
void person(Mesh &m, bool walking, double s, const V3 &o, const V3 &right, const V3 &up, int mat)
{
  auto at = [&](std::vector<P2> p) {
    for (P2 &q : p) {
      q.x *= s;
      q.y *= s;
    }
    return p;
  };
  /* Each limb a hair in front of the last: no two faces share a plane. */
  const V3 n = right.cross(up).unit();
  double lift = 0;
  auto limb = [&](const std::vector<P2> &p, double w) {
    stroke(m, at(p), w * s, o + n * lift, right, up, mat);
    lift += 0.0002;
  };
  if (!walking) {
    m.poly(disc(0, 0.41 * s, 0.085 * s, 20), o, right, up, mat);
    limb({{-0.125, 0.245}, {0.125, 0.245}}, 0.10);
    limb({{-0.045, 0.22}, {-0.045, -0.06}}, 0.11);
    limb({{0.045, 0.22}, {0.045, -0.06}}, 0.11);
    for (const double k : {-1.0, 1.0}) {
      limb({{k * 0.148, 0.235}, {k * 0.158, -0.05}}, 0.062);
      limb({{k * 0.052, -0.06}, {k * 0.052, -0.455}}, 0.082);
    }
    return;
  }
  m.poly(disc(-0.035 * s, 0.41 * s, 0.085 * s, 20), o + n * 0.0001, right, up, mat);
  limb({{-0.02, 0.235}, {0.015, -0.03}}, 0.15);
  limb({{0.0, -0.05}, {-0.10, -0.24}, {-0.155, -0.45}, {-0.205, -0.445}}, 0.078);
  limb({{0.02, -0.05}, {0.075, -0.25}, {0.205, -0.40}, {0.185, -0.445}}, 0.078);
  limb({{-0.04, 0.24}, {-0.155, 0.09}, {-0.245, 0.02}}, 0.058);
  limb({{0.02, 0.24}, {0.125, 0.08}, {0.195, -0.03}}, 0.058);
}

/** One lamp of a signal looking along +X: a dark ring, a domed lens and a hood. */
void lamp(Mesh &m, const V3 &c, double r, int mat, double hood)
{
  m.lathe(c, X, {{r * 1.17, -0.004}, {r * 1.17, 0.010}, {r * 1.02, 0.012}, {r, 0.002}}, {1}, 32);
  if (mat == 10) { /* A flat dark lens, for a sign on it. */
    m.lathe(c, X, {{r, 0.002}, {0, 0.002}}, {mat}, 32);
  }
  else {
    m.lathe(c, X, {{r, 0.002}, {r * 0.85, 0.010}, {r * 0.6, 0.018}, {r * 0.3, 0.023}, {0, 0.024}}, {mat}, 32);
  }
  if (hood > 0) {
    /* Two thirds round, longer at the top; both its sides. */
    const int n = 26;
    const double a0 = -0.62, a1 = PI + 0.62;
    std::vector<int> o[2], i[2];
    for (int k = 0; k <= n; k++) {
      const double t = a0 + (a1 - a0) * k / n;
      const double l = hood * (0.35 + 0.65 * std::pow(std::clamp((std::sin(t) + 0.58) / 1.58, 0.0, 1.0), 0.8));
      const V3 d = -Y * std::cos(t) + Z * std::sin(t);
      for (int e = 0; e < 2; e++) {
        o[e].push_back(m.v(c + d * (r * 1.15) + X * (e ? l : 0.0)));
        i[e].push_back(m.v(c + d * (r * 1.11) + X * (e ? l : 0.0)));
      }
    }
    for (int k = 0; k < n; k++) {
      m.face({o[0][k], o[1][k], o[1][k + 1], o[0][k + 1]}, 1, true);
      m.face({i[0][k], i[0][k + 1], i[1][k + 1], i[1][k]}, 1, true);
      m.face({o[1][k], i[1][k], i[1][k + 1], o[1][k + 1]}, 1);
    }
  }
}

/** A car signal looking along +X with its middle at `c`; `r` the lens radius; arrow: +1 / -1 a green
 * arrow to the drivers' left / right. */
void car_head(Mesh &m, const V3 &c, double r, int arrow, bool board)
{
  const double p = r * 2.85, w = r * 2.75, d = r * 1.35;
  for (int i = 0; i < 3; i++) {
    const V3 q = c + Z * (p * (1 - i));
    m.box(q, {d, w, p - 0.008}, 1, r * 0.22);
    lamp(m, q + X * (d / 2), r, 2 + i, r * 1.9);
  }
  if (board) {
    const double bw = w / 2 + r * 0.95, bh = p * 1.5 + r * 0.95;
    m.plate(rect(-bw, -bh, bw, bh, r * 0.8), c, Y, Z, 0.012, 8, 1, 1);
    m.poly(rect(-bw + r * 0.22, -bh + r * 0.22, bw - r * 0.22, bh - r * 0.22, r * 0.62), c + X * 0.003, Y, Z, 1);
  }
  if (arrow) {
    /* Drivers look along -X: their left is -Y. */
    const double s = -arrow;
    const V3 q = c - Z * p + Y * (s * (w + 0.012));
    m.box(q, {d, w, p - 0.008}, 1, r * 0.22);
    const V3 o = q + X * (d / 2 + 0.006);
    m.poly({{s * r * 0.80, 0}, {s * r * 0.08, r * 0.62}, {s * r * 0.08, r * 0.22}, {-s * r * 0.75, r * 0.22},
            {-s * r * 0.75, -r * 0.22}, {s * r * 0.08, -r * 0.22}, {s * r * 0.08, -r * 0.62}}, o, Y, Z, 7);
    lamp(m, q + X * (d / 2), r, 10, r * 1.9);
  }
}

/** A pedestrian signal looking along +X: a standing person in red over a walking one in green. */
void walk_head(Mesh &m, const V3 &c, double r)
{
  const double p = r * 2.6, w = r * 2.55, d = r * 1.3;
  for (int i = 0; i < 2; i++) {
    const V3 q = c + Z * (p * (0.5 - i));
    m.box(q, {d, w, p - 0.006}, 1, r * 0.2);
    m.lathe(q + X * (d / 2), X, {{r * 1.17, -0.004}, {r * 1.17, 0.010}, {r * 1.02, 0.012}, {r, 0.003}, {0, 0.003}}, {1, 1, 1, 10}, 32);
    person(m, i == 1, r * 1.78, q + X * (d / 2 + 0.006), Y, Z, 5 + i);
    /* The hood. */
    const double l = r * 1.1;
    m.box(q + X * (d / 2 + l / 2) + Z * (r * 1.2), {l, w * 0.94, 0.008}, 1);
    for (const double s : {-1.0, 1.0}) {
      m.plate({{0, 0}, {l, 0}, {0, -r * 1.9}}, q + X * (d / 2) + Y * (s * w * 0.47) + Z * (r * 1.2), X, Z, 0.006, 1, 1);
    }
  }
}

/** The push button for pedestrians, on a pole of radius `r`, looking along `d`. */
void push_button(Mesh &m, const V3 &c, const V3 &d, double r)
{
  const V3 s = Z.cross(d);
  m.at = {c + d * (r + 0.035), d, s, Z};
  m.box({0, 0, 0}, {0.07, 0.10, 0.20}, 9, 0.012);
  m.poly(rect(-0.035, 0.0, 0.035, 0.075, 0.008), {0.0355, 0, 0}, Y, Z, 1);
  person(m, true, 0.055, {0.0365, 0, 0.037}, Y, Z, 8);
  m.lathe({0.035, 0, -0.045}, X, {{0.026, 0}, {0.026, 0.006}, {0.020, 0.009}, {0, 0.011}}, {0, 0, 8}, 20);
  m.at = {};
}

/**
 * A signal at a stop line. X looks at the drivers, `side` * Y is the way across the road.
 * arm > 0: a mast with an arm that far over the road and a second, larger signal at its end.
 */
void signal(Mesh &m, double arm, int arrow, bool walk, double side, double clear)
{
  const double R = arm > 0 ? 0.095 : 0.057;
  const double top = arm > 0 ? clear + 1.35 : 3.55;
  m.lathe({}, Z, {{R + 0.10, 0}, {R + 0.10, 0.025}, {R + 0.03, 0.035}, {R + 0.02, 0.14}, {R, 0.15}}, {0}, 28);
  if (arm > 0) {
    for (int i = 0; i < 4; i++) {
      const double t = PI / 4 + PI / 2 * i;
      m.bar(V3{(R + 0.065) * std::cos(t), (R + 0.065) * std::sin(t), 0.02}, V3{(R + 0.065) * std::cos(t), (R + 0.065) * std::sin(t), 0.065}, 0.014, 0, 6);
    }
    m.box(V3{0, 0, 0.62} + X * 0.0 - Y * (side * R), {0.11, 0.02, 0.34}, 0, 0.006);
  }
  if (arm > 0) {
    /* The mast bends over into the arm, both getting thinner. */
    std::vector<V3> p{{0, 0, 0.1}, {0, 0, 2.0}, {0, 0, 4.0}};
    std::vector<double> r{R, R * 0.93, R * 0.86};
    const double b = 0.9, z1 = top - 0.12;
    for (int i = 0; i <= 10; i++) {
      const double t = PI / 2 * i / 10;
      p.push_back({0, side * b * (1 - std::cos(t)), z1 - b + b * std::sin(t)});
      r.push_back(R * (0.84 - 0.10 * i / 10));
    }
    p.push_back({0, side * (arm * 0.6 + 0.3), z1 + 0.08});
    r.push_back(R * 0.62);
    p.push_back({0, side * (arm + 0.35), z1 + 0.14});
    r.push_back(R * 0.50);
    m.bar(p, r, 0, 20);
    const V3 c{0.20, side * arm, clear + 0.62};
    car_head(m, c, 0.15, arrow, true);
    m.bar(V3{0.0, side * arm, z1 + 0.13}, V3{0.0, side * arm, clear + 0.25}, 0.030, 0, 12);
    for (const double z : {clear + 0.40, clear + 0.95}) {
      m.box({0.05, side * arm, z}, {0.14, 0.07, 0.05}, 0, 0.006);
      m.lathe({0, side * arm, z - 0.03}, Z, {{0.042, 0}, {0.042, 0.06}}, {0}, 14);
    }
  }
  else {
    m.bar({0, 0, 0.1}, {0, 0, top}, R, 0, 20);
    m.lathe({0, 0, top}, Z, {{R, 0}, {R * 0.8, 0.02}, {0, 0.03}}, {0}, 20);
  }
  /* The signal beside the driver. */
  const double z = 2.95, off = R + 0.12;
  car_head(m, {off + 0.03, 0, z}, 0.10, arrow, false);
  for (const double dz : {-0.30, 0.30}) {
    m.box({R + 0.03, 0, z + dz}, {0.08, 0.06, 0.035}, 0, 0.004);
    m.lathe({0, 0, z + dz - 0.02}, Z, {{R + 0.006, 0}, {R + 0.006, 0.04}}, {0}, 20);
  }
  if (walk) {
    m.at = {{0, 0, 0}, Y * side, X * -side, Z};
    walk_head(m, {R + 0.115, 0, 2.38}, 0.10);
    for (const double dz : {-0.17, 0.17}) {
      m.box({R + 0.02, 0, 2.38 + dz}, {0.07, 0.05, 0.03}, 0, 0.004);
    }
    m.at = {};
    push_button(m, {0, 0, 1.05}, X * -1.0, R);
  }
}

/** A pole with a pedestrian signal only, looking along +X. */
void walk_post(Mesh &m)
{
  const double R = 0.045;
  m.lathe({}, Z, {{R + 0.07, 0}, {R + 0.07, 0.02}, {R + 0.02, 0.03}, {R + 0.015, 0.10}, {R, 0.11}}, {0}, 24);
  m.bar({0, 0, 0.08}, {0, 0, 2.85}, R, 0, 18);
  m.lathe({0, 0, 2.85}, Z, {{R, 0}, {R * 0.8, 0.016}, {0, 0.025}}, {0}, 18);
  walk_head(m, {R + 0.115, 0, 2.45}, 0.10);
  for (const double dz : {-0.17, 0.17}) {
    m.box({R + 0.02, 0, 2.45 + dz}, {0.07, 0.05, 0.03}, 0, 0.004);
  }
  push_button(m, {0, 0, 1.05}, Y, R);
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Stops
 *
 * X runs along the road, +Y is the back of the shelter (away from the vehicles).
 * Materials: 0 frame, 1 glass, 2 bus sign, 3 tram sign, 4 wood, 5 poster, 6 light, 7 white,
 * 8 tactile paving, 9 screen, 10 amber letters, 11 bin.
 * \{ */

/** A bus or tram seen from the front, `s` high, in white with its windows left open. */
void vehicle_sign(Mesh &m, bool tram, double s, const V3 &o, const V3 &right, const V3 &up, int fg, int bg)
{
  const V3 n = right.cross(up).unit();
  const double w = s * (tram ? 0.62 : 0.78);
  m.poly(rect(-w / 2, -s * 0.42, w / 2, s * 0.42, s * 0.09), o, right, up, fg);
  m.poly(rect(-w * 0.38, -s * 0.02, w * 0.38, s * 0.24, s * 0.04), o + n * 0.0008, right, up, bg);
  m.poly(rect(-w * 0.28, s * 0.29, w * 0.28, s * 0.36, s * 0.015), o + n * 0.0008, right, up, bg);
  for (const double k : {-1.0, 1.0}) {
    m.poly(disc(k * w * 0.30, -s * 0.22, s * 0.05, 14), o + n * 0.0008, right, up, bg);
    m.poly(rect(k * w * 0.30 - s * 0.055, -s * 0.52, k * w * 0.30 + s * 0.055, -s * 0.42), o, right, up, fg);
  }
  if (tram) {
    stroke(m, {{-s * 0.16, s * 0.60}, {s * 0.16, s * 0.60}}, s * 0.045, o, right, up, fg);
    stroke(m, {{0, s * 0.60}, {-s * 0.10, s * 0.52}, {0, s * 0.42}}, s * 0.035, o + n * 0.0004, right, up, fg);
  }
}

/** The shelter: length L, depth D, on the ground at the origin. */
void shelter(Mesh &m, double L, double D, bool tram, bool advert)
{
  const double H = 2.52, r = 0.012;
  const int bays = std::max(2, int(std::round(L / 1.45)));
  const double y1 = D / 2, y0 = -D / 2, x0 = -L / 2, x1 = L / 2;
  /* The back: posts and glass between them, a rail at the foot and dots at eye height. */
  for (int i = 0; i <= bays; i++) {
    const double x = x0 + L * i / bays;
    m.box({x, y1 - 0.04, H / 2}, {0.06, 0.08, H}, 0, r);
    m.box({x, y1 - 0.04, 0.012}, {0.15, 0.17, 0.024}, 0, 0.004);
    if (i < bays) {
      const double a = x + 0.045, b = x + L / bays - 0.045;
      m.box({(a + b) / 2, y1 - 0.04, 1.24}, {b - a, 0.012, 2.08}, 1);
      for (int k = 0; k < 2; k++) {
        const double z = k ? 1.55 : 0.95;
        for (double u = a + 0.07; u < b - 0.05; u += 0.10) {
          m.poly(rect(u - 0.022, z - 0.022, u + 0.022, z + 0.022), {0, y1 - 0.0475, 0}, X, Z, 7);
        }
      }
      for (const double z : {0.24, 2.24}) { /* The clamps. */
        for (const double u : {a, b}) {
          m.box({u, y1 - 0.04, z}, {0.05, 0.035, 0.05}, 0, 0.004);
        }
      }
    }
  }
  /* The front: a slim post at each end, the roof reaching out over it. */
  for (const double x : {x0, x1}) {
    m.box({x, y0 + 0.16, H / 2}, {0.05, 0.05, H}, 0, r);
    m.box({x, y0 + 0.16, 0.012}, {0.13, 0.13, 0.024}, 0, 0.004);
  }
  /* The roof: a thin slab falling to the back, its edge a channel, glass in the middle, lights below. */
  const double ex = L / 2 + 0.16, f0 = y0 - 0.14, f1 = y1 + 0.10;
  m.box({0, f0 + 0.05, H + 0.055}, {2 * ex, 0.10, 0.13}, 0, 0.018);
  m.box({0, f1 - 0.05, H + 0.045}, {2 * ex, 0.10, 0.11}, 0, 0.018);
  for (const double k : {-1.0, 1.0}) {
    m.box({k * (ex - 0.05), (f0 + f1) / 2, H + 0.05}, {0.10, f1 - f0 - 0.16, 0.12}, 0, 0.018);
  }
  m.box({0, (f0 + f1) / 2, H + 0.075}, {2 * ex - 0.16, f1 - f0 - 0.16, 0.03}, 0);
  for (int i = 1; i < bays; i++) {
    m.box({x0 + L * i / bays, (f0 + f1) / 2, H + 0.03}, {0.05, f1 - f0 - 0.18, 0.06}, 0, 0.006);
  }
  for (int i = 0; i < bays; i++) {
    m.box({x0 + L * (i + 0.5) / bays, y0 + 0.30, H + 0.050}, {L / bays - 0.35, 0.07, 0.024}, 6, 0.004);
  }
  /* The name of the stop along the front edge. */
  const char *text = tram ? "TRAM" : "BUS";
  m.box({x0 + 0.62, f0 - 0.012, H + 0.06}, {1.25, 0.03, 0.17}, tram ? 3 : 2, 0.006);
  dots(m, text, {x0 + 0.38, f0 - 0.0285, H + 0.015}, X, Z, 0.0125, 7);
  vehicle_sign(m, tram, 0.10, {x0 + 0.20, f0 - 0.0285, H + 0.055}, X, Z, 7, tram ? 3 : 2);
  /* One end: a lit poster in a frame, on both sides; the other: glass. */
  for (int e = 0; e < 2; e++) {
    const double x = e ? x1 : x0, wd = D - 0.34, ym = (y0 + 0.16 + y1 - 0.04) / 2;
    if (e == 1 && advert && wd > 0.6) {
      m.box({x, ym, 1.24}, {0.16, wd + 0.06, 2.06}, 0, 0.02);
      for (const double k : {-1.0, 1.0}) {
        const double pw = wd * 0.44;
        const V3 o{x + k * 0.081, ym, 1.24}, up = X * (k * 0.0006);
        m.poly(rect(-pw, -0.90, pw, 0.92), o, Y * k, Z, 5);
        m.poly(disc(pw * 0.25, 0.32, pw * 0.42, 32), o + up, Y * k, Z, 7);
        m.poly({{-pw, -0.90}, {pw, -0.90}, {pw, -0.10}, {pw * 0.45, 0.10}, {pw * 0.1, -0.08}, {-pw * 0.4, 0.22}, {-pw, -0.12}}, o + up * 2.0, Y * k, Z, 2);
        m.poly({{-pw, -0.90}, {pw, -0.90}, {pw, -0.42}, {pw * 0.3, -0.30}, {-pw * 0.4, -0.46}, {-pw, -0.34}}, o + up * 3.0, Y * k, Z, 9);
        const double tw = dots(m, "CITY LIFE", {}, Y, Z, pw * 0.031, 7, false);
        dots(m, "CITY LIFE", o + up * 4.0 - Y * (k * tw / 2) - Z * 0.72, Y * k, Z, pw * 0.031, 7);
        for (const double z : {0.30, 2.20}) {
          m.box({x + k * 0.083, ym, z}, {0.012, wd, 0.055}, 0, 0.004);
        }
        for (const double y : {ym - wd / 2 + 0.01, ym + wd / 2 - 0.01}) {
          m.box({x + k * 0.083, y, 1.25}, {0.012, 0.055, 1.94}, 0, 0.004);
        }
      }
    }
    else {
      m.box({x, ym, 1.24}, {0.012, wd, 2.08}, 1);
      m.box({x, ym, 2.30}, {0.045, wd, 0.045}, 0, r);
      m.box({x, ym, 0.18}, {0.045, wd, 0.045}, 0, r);
    }
  }
  /* The bench: slats on two brackets, arm rests between the seats. */
  const double bl = std::min(L * 0.62, 3.2), bx = x0 + 0.35 + bl / 2, by = y1 - 0.36;
  for (int i = 0; i < 5; i++) {
    m.box({bx, by - 0.17 + 0.085 * i, 0.46}, {bl, 0.07, 0.032}, 4, 0.008);
  }
  for (int i = 0; i < 2; i++) {
    m.box({bx, y1 - 0.125 + 0.012 * i, 0.66 + 0.115 * i}, {bl, 0.028, 0.09}, 4, 0.008);
  }
  for (const double k : {-0.40, 0.40}) {
    m.box({bx + k * bl, by, 0.42}, {0.05, 0.42, 0.04}, 0, 0.006);
    m.box({bx + k * bl, by + 0.04, 0.21}, {0.05, 0.07, 0.42}, 0, 0.006);
    m.box({bx + k * bl, by + 0.04, 0.010}, {0.12, 0.16, 0.02}, 0, 0.003);
    m.box({bx + k * bl, y1 - 0.14, 0.61}, {0.03, 0.03, 0.38}, 0, 0.004);
  }
  for (const double k : {-0.5, -0.17, 0.17, 0.5}) {
    const double x = bx + k * (bl - 0.04);
    m.bar({{x, by - 0.17, 0.46}, {x, by - 0.17, 0.62}, {x, by - 0.13, 0.665}, {x, by + 0.12, 0.665}, {x, by + 0.17, 0.62}, {x, by + 0.17, 0.46}}, {0.013}, 0, 10);
  }
  /* The timetable in its case, on the back wall. */
  const double tx = x1 - 0.72;
  m.box({tx, y1 - 0.075, 1.45}, {0.62, 0.03, 0.92}, 0, 0.008);
  m.poly(rect(-0.275, -0.42, 0.275, 0.42), {tx, y1 - 0.0905, 1.45}, X, Z, 7);
  for (int c = 0; c < 3; c++) {
    for (int k = 0; k < 13; k++) {
      const double z = 1.75 - 0.048 * k, w = 0.12 - 0.02 * ((k * 7 + c * 3) % 3);
      m.poly(rect(0, 0, w, 0.014), {tx - 0.24 + 0.17 * c, y1 - 0.0912, z}, X, Z, 9);
    }
  }
  m.poly(rect(-0.275, 0, 0.275, 0.07), {tx, y1 - 0.0912, 1.80}, X, Z, tram ? 3 : 2);
  /* The next departures. */
  const double sx = tram ? 0.0 : -L * 0.05;
  m.box({sx, y0 + 0.42, H - 0.16}, {1.15, 0.09, 0.30}, 9, 0.012);
  for (const double k : {-0.4, 0.4}) {
    m.bar({sx + k, y0 + 0.42, H - 0.02}, {sx + k, y0 + 0.42, H + 0.06}, 0.012, 0, 8);
  }
  for (const double k : {-1.0, 1.0}) {
    const V3 right = X * k, o{sx - k * 0.53, y0 + 0.42 - k * 0.046, 0};
    const char *rows[2][2] = {{tram ? "1 CENTRE" : "25 CENTRE", "2 MIN"}, {tram ? "2 PARK" : "7 STATION", "9 MIN"}};
    for (int i = 0; i < 2; i++) {
      const V3 q = o + Z * (H - 0.145 - 0.115 * i);
      dots(m, rows[i][0], q, right, Z, 0.0105, 10);
      const double w = dots(m, rows[i][1], q, right, Z, 0.0105, 10, false);
      dots(m, rows[i][1], q + right * (1.06 - w), right, Z, 0.0105, 10);
    }
  }
}

/** The post with the sign of the stop: the sign looks along +-X. */
void stop_post(Mesh &m, bool tram)
{
  const int s = tram ? 3 : 2;
  m.lathe({}, Z, {{0.12, 0}, {0.12, 0.02}, {0.05, 0.03}, {0.045, 0.10}, {0.034, 0.11}}, {0}, 24);
  m.bar({0, 0, 0.08}, {0, 0, 3.05}, 0.034, 0, 18);
  m.lathe({0, 0, 3.05}, Z, {{0.034, 0}, {0.026, 0.012}, {0, 0.018}}, {0}, 18);
  m.box({0, 0.32, 2.72}, {0.036, 0.52, 0.56}, 0, 0.012);
  for (const double k : {-1.0, 1.0}) {
    m.poly(rect(-0.235, -0.255, 0.235, 0.255, 0.03), {k * 0.0185, 0.32, 2.72}, Y * k, Z, s);
    vehicle_sign(m, tram, 0.27, {k * 0.0195, 0.32, 2.70}, Y * k, Z, 7, s);
    m.poly(rect(-0.235, -0.09, 0.235, 0.09, 0.015), {k * 0.0185, 0.32, 2.32}, Y * k, Z, 7);
    const char *t = tram ? "1 2" : "7 25";
    const double w = dots(m, t, {}, Y, Z, 0.014, 9, false);
    dots(m, t, V3{k * 0.0195, 0.32, 2.27} - Y * (k * w / 2), Y * k, Z, 0.014, 9);
  }
  m.box({0, 0.32, 2.32}, {0.034, 0.50, 0.20}, 0, 0.010);
  m.box({0, 0.0, 1.42}, {0.10, 0.31, 0.44}, 0, 0.010); /* The timetable on the post. */
  for (const double k : {-1.0, 1.0}) {
    m.poly(rect(-0.135, -0.20, 0.135, 0.20), {k * 0.0505, 0, 1.42}, Y * k, Z, 7);
    for (int i = 0; i < 9; i++) {
      m.poly(rect(0, 0, 0.20 - 0.03 * (i % 3), 0.010), V3{k * 0.0512, 0, 1.55 - 0.035 * i} - Y * (k * 0.11), Y * k, Z, 9);
    }
  }
}

void bin(Mesh &m)
{
  m.lathe({0, 0, 0.12}, Z, {{0, 0}, {0.18, 0}, {0.20, 0.02}, {0.21, 0.62}, {0.215, 0.64}, {0.215, 0.68}, {0.19, 0.68}, {0.185, 0.60}, {0, 0.60}}, {11, 11, 11, 0, 0, 0, 9, 9}, 28);
  m.lathe({0, 0, 0.98}, Z, {{0.225, 0}, {0.225, 0.02}, {0.12, 0.07}, {0, 0.085}}, {11}, 28);
  for (int i = 0; i < 3; i++) {
    const double t = 2 * PI * i / 3;
    m.box({0.205 * std::cos(t), 0.205 * std::sin(t), 0.89}, {0.02, 0.02, 0.22}, 0);
  }
  m.lathe({}, Z, {{0.13, 0}, {0.13, 0.02}, {0.05, 0.03}, {0.05, 0.13}}, {0}, 20);
}

/** Tactile paving: a strip of studs and ribs along the kerb, from -L/2 to L/2. */
void tactile(Mesh &m, double L)
{
  const double w = 0.30, z = 0.006;
  const int n = std::max(1, int(L / 0.30));
  for (int i = 0; i < n; i++) {
    const double x = -L / 2 + (i + 0.5) * L / n, h = L / n / 2 - 0.004;
    m.poly(rect(x - h, -w / 2, x + h, w / 2), {0, 0, z}, X, Y, 8);
    for (int k = 0; k < 5; k++) {
      m.box({x, -w / 2 + w * (k + 0.5) / 5, z + 0.002}, {2 * h - 0.02, 0.026, 0.008}, 8, 0.0035);
    }
  }
}

/** A railing from -L/2 to L/2 along X. */
void railing(Mesh &m, double L)
{
  const int n = std::max(1, int(std::round(L / 1.8)));
  for (int i = 0; i <= n; i++) {
    m.box({-L / 2 + L * i / n, 0, 0.54}, {0.045, 0.045, 1.08}, 0, 0.006);
  }
  m.bar({-L / 2 - 0.05, 0, 1.10}, {L / 2 + 0.05, 0, 1.10}, 0.024, 0, 12);
  for (const double z : {0.18, 0.92}) {
    m.box({0, 0, z}, {L, 0.022, 0.03}, 0, 0.004);
  }
  const int k = std::max(1, int(L / 0.12));
  for (int i = 0; i < k; i++) {
    m.box({-L / 2 + (i + 0.5) * L / k, 0, 0.55}, {0.012, 0.012, 0.72}, 0);
  }
}

/** A machine selling tickets, looking along -Y. */
void ticket_machine(Mesh &m)
{
  m.box({0, 0, 0.90}, {0.62, 0.38, 1.80}, 3, 0.03);
  m.box({0, 0, 0.05}, {0.66, 0.42, 0.10}, 0, 0.01);
  m.box({0, -0.185, 1.32}, {0.46, 0.03, 0.40}, 9, 0.008);
  m.poly(rect(-0.18, -0.13, 0.18, 0.13), {0, -0.2005, 1.33}, X, Z, 6);
  m.box({0.12, -0.19, 1.00}, {0.14, 0.02, 0.12}, 9, 0.004);
  m.box({-0.10, -0.19, 1.00}, {0.16, 0.02, 0.10}, 7, 0.004);
  m.box({0, -0.18, 0.70}, {0.34, 0.04, 0.16}, 9, 0.01);
  vehicle_sign(m, true, 0.13, {0, -0.1905, 1.66}, X, Z, 7, 3);
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Street lamp: 0 pole, 1 light, 2 dark
 * \{ */

void street_lamp(Mesh &m, double H, double arm)
{
  m.lathe({}, Z, {{0.16, 0}, {0.16, 0.025}, {0.11, 0.035}, {0.10, 0.9}, {0.085, 0.95}}, {0}, 24);
  m.box({0.099, 0, 0.55}, {0.012, 0.09, 0.36}, 0, 0.004);
  std::vector<V3> p{{0, 0, 0.9}, {0, 0, H * 0.5}, {0, 0, H - 0.8}};
  std::vector<double> r{0.082, 0.070, 0.055};
  for (int i = 1; i <= 8; i++) {
    const double t = PI / 2 * i / 8;
    p.push_back({0, 0.7 * (1 - std::cos(t)), H - 0.8 + 0.7 * std::sin(t)});
    r.push_back(0.053 - 0.012 * i / 8);
  }
  p.push_back({0, arm, H + 0.02});
  r.push_back(0.036);
  m.bar(p, r, 0, 18);
  /* The head: a flat body, thicker over the arm, with its lamps below. */
  const std::vector<P2> o{{-0.13, 0}, {-0.16, 0.16}, {-0.15, 0.58}, {-0.09, 0.70}, {0.09, 0.70}, {0.15, 0.58}, {0.16, 0.16}, {0.13, 0}};
  m.plate(o, {0, arm - 0.05, H + 0.075}, X, Y, 0.075, 0, 0, 2);
  m.box({0, arm + 0.12, H + 0.09}, {0.17, 0.30, 0.06}, 0, 0.02);
  m.poly(rect(-0.115, 0.14, 0.115, 0.60, 0.03), {0, arm - 0.05, H - 0.002}, -X, Y, 1);
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name City bus
 *
 * 12 m, from a dimensioned drawing of a low-floor bus: wheels 2.705 m behind the front and 3.40 m
 * before the back, two double doors 1.25 m wide, 2.55 m wide, 0.32 m floor. Forward +X, left +Y.
 * Materials: 0 paint, 1 dark glass, 2 headlight, 3 rear light, 4 / 5 indicator left / right, 6 tyre,
 * 7 window, 8 dark trim, 9 floor and inside walls, 10 seats, 11 hand rails, 12 lamps inside,
 * 13 display, 14 its letters, 15 rims, 16 white, 17 accent paint.
 * \{ */

struct Bus {
  Mesh &m;
  double doors; /* The side the doors are on: -1 right, +1 left. */
  static constexpr double L = 12.0, W = 2.55;
  static constexpr double xf = 6.0 - 2.705, xr = -6.0 + 3.40, wr = 0.482, za = 0.50;
  static constexpr double side_x = 6.0 - 0.118 - 0.34; /* Where the sides begin, behind the front corners. */
  static constexpr double AR = 0.60, AT = 1.14; /* Wheel arch: radius, and how high its patch goes. */

  /** How far the skin steps in at height z: upright sides, a rounded edge to the roof. */
  static double tuck(double z)
  {
    double t = z > 1.35 ? 0.055 * std::pow((z - 1.35) / 1.45, 1.4) : 0.0;
    t += z < 0.55 ? 0.035 * std::pow((0.55 - z) / 0.25, 2.0) : 0.0;
    if (z > 2.70) {
      const double k = std::min(1.0, (z - 2.70) / 0.22);
      t += 0.22 * (1 - std::sqrt(std::max(0.0, 1 - k * k)));
    }
    return t;
  }
  /** Extra set back of the front: a slope up the windscreen. */
  static double rake(double z) { return z > 1.0 ? 0.13 * std::pow((z - 1.0) / 1.9, 1.7) : 0.0; }

  /** A point of the skin: u round the bus from the middle of the front, over the left side, the back
   * and the right side; given as a zone and a place in it. */
  struct Col {
    int zone; /* 0 front, 1 corner front left, 2 left side, 3 corner back left, 4 back, 5 ..., 6 right side, 7. */
    double c; /* y on the front and back, x on the sides, angle 0..1 on the corners. */
  };
  V3 skin(const Col &k, double z, double in = 0.0) const
  {
    const double t = tuck(z), hw = W / 2 - t - in;
    const double RF = 0.34, RB = 0.20, y0 = W / 2 - RF;
    const double f = L / 2 - t * 0.9 - in, b = -L / 2 + t * 0.8 + in;
    /* The front bows out towards its middle. */
    auto bow = [&](double y) { return -0.118 * (y * y) / (0.935 * 0.935); };
    switch (k.zone) {
      case 0:
        return {f + bow(k.c) - rake(z), k.c * (y0 - t - in) / y0, z};
      case 2:
      case 6: { /* The ends lean with the corners they meet. */
        double x = k.c;
        x -= x > 5.1 ? 0.9 * t * (x - 5.1) / (side_x - 5.1) : 0.0;
        x += x < -5.4 ? 0.8 * t * (-5.4 - x) / 0.4 : 0.0;
        return {x, k.zone == 2 ? hw : -hw, z};
      }
      case 4:
        return {b, k.c * (1.075 - t) / 1.075, z};
      case 1:
      case 7: {
        const double s = k.zone == 1 ? 1 : -1, a = k.c * PI / 2;
        return {f + bow(y0) - rake(z) * std::pow(std::cos(a), 1.5) - RF * (1 - std::cos(a)), s * (y0 - t - in + RF * std::sin(a)), z};
      }
      default: {
        const double s = k.zone == 3 ? 1 : -1, a = k.c * PI / 2, r = std::max(0.02, RB - in);
        return {b + r * (1 - std::cos(a)), s * (hw - r + r * std::sin(a)), z};
      }
    }
  }

  static std::vector<double> lines(std::vector<double> keys, double step)
  {
    std::sort(keys.begin(), keys.end());
    std::vector<double> o{keys[0]};
    for (size_t i = 1; i < keys.size(); i++) {
      const double d = keys[i] - keys[i - 1];
      if (d < 1e-6) {
        continue;
      }
      const int n = std::max(1, int(std::ceil(d / step - 1e-6)));
      for (int k = 1; k <= n; k++) {
        o.push_back(keys[i - 1] + d * k / n);
      }
    }
    return o;
  }

  /** What the skin is made of at a place: material and how deep it is set in (< -1: open). */
  struct Look {
    int mat = 0;
    double in = 0;
  };

  Look side_look(double x, double z, bool door_side) const
  {
    const double f = L / 2 - x; /* From the front, as on the drawing. */
    auto in = [](double v, double a, double b) { return v > a && v < b; };
    if (z < 0.32 || (z < 0.42 && !(door_side && (in(f, 0.42, 1.81) || in(f, 6.24, 7.61))))) {
      return {8, 0.0};
    }
    if (door_side) {
      for (const double d0 : {0.50, 6.30}) { /* Two leaves each, glass almost all over. */
        if (in(f, d0 - 0.06, d0 + 1.31) && in(z, 0.32, 2.42)) {
          const double u = f - d0;
          const double v = u < 0.625 ? u : u - 0.625;
          if (u < 0 || u > 1.25 || z > 2.37) {
            return {8, 0.0};
          }
          if (v < 0.028 || v > 0.597) {
            return {8, 0.035};
          }
          return z > 0.52 && z < 2.30 && v > 0.075 && v < 0.55 ? Look{7, 0.042} : Look{8, 0.030};
        }
      }
    }
    if (in(z, 1.24, 2.50)) {
      if (f > 11.0) {
        return {f > 11.25 ? 0 : 1, 0.0};
      }
      static const double panes[] = {0.62, 2.02, 3.42, 4.82, 6.22, 7.68, 9.08, 10.48};
      const double *w = panes;
      static const double front_door[] = {1.92, 3.38, 4.80, 6.18, 7.72, 9.10, 10.48};
      const int n = door_side ? 7 : 8;
      w = door_side ? front_door : panes;
      for (int i = 0; i + 1 < n; i++) {
        if (door_side && i == 3) {
          continue;
        }
        if (in(f, w[i] + 0.045, w[i + 1] - 0.045) && in(z, 1.32, 2.42)) {
          return {7, 0.004};
        }
      }
      return {1, 0.0};
    }
    if (f > 9.4 && f < 11.4 && in(z, 0.72, 1.12)) { /* The grille of the drive. */
      return {8, int(std::floor((z - 0.72) / 0.05)) % 2 ? 0.018 : 0.0};
    }
    if (in(z, 0.60, 0.68) && f < 11.8) {
      return {17, 0.0};
    }
    return {0, 0.0};
  }
  Look front_look(const Col &k, double z) const
  {
    const bool corner = k.zone != 0;
    const double y = std::abs(k.zone == 0 ? k.c : 0.0);
    if (z < 0.42) {
      return {8, 0.0};
    }
    if (corner && k.c > 0.72 && z > 1.0) {
      return {z < 2.62 && z > 1.24 ? 1 : 0, 0.0};
    }
    if (z > 1.02 && z < 2.40) {
      return z > 1.08 && z < 2.36 && !(corner && k.c > 0.66) ? Look{7, 0.0} : Look{1, 0.0};
    }
    if (z >= 2.40 && z < 2.80) {
      return !corner && y < 0.80 && z > 2.44 && z < 2.76 ? Look{13, 0.012} : Look{1, 0.0};
    }
    if (z > 0.60 && z < 0.80) { /* The lamps: a slim band, dark between them. */
      const double w = corner ? 0.935 + 0.50 * k.c : y;
      if (w > 1.22 && w < 1.42 && z > 0.62 && z < 0.78) {
        return {k.zone == 1 ? 4 : 5, 0.004};
      }
      if (w > 0.62 && w <= 1.20 && z > 0.765 && z < 0.78) {
        return {2, 0.003}; /* The day light. */
      }
      if (w < 1.46) {
        return {1, 0.0};
      }
    }
    return {0, 0.0};
  }
  Look back_look(const Col &k, double z) const
  {
    const bool corner = k.zone != 4;
    const double y = corner ? 1.08 + 0.2 * k.c : std::abs(k.c);
    const bool left = corner ? k.zone == 3 : k.c > 0;
    if (z < 0.42) {
      return {8, 0.0};
    }
    if (!corner && y < 0.98 && z > 1.62 && z < 2.44) {
      return z > 1.68 && z < 2.38 && y < 0.92 ? Look{7, 0.004} : Look{1, 0.0};
    }
    if (!corner && y < 0.42 && z > 2.50 && z < 2.72) {
      return {13, 0.008};
    }
    if (!corner && y > 0.90 && y < 1.06 && z > 0.74 && z < 1.46) { /* A column of round-edged lamps. */
      const double v = z - 0.74;
      if (y < 0.92 || y > 1.04 || std::fmod(v, 0.24) < 0.02) {
        return {8, 0.0};
      }
      return v < 0.24 ? Look{16, 0.006} : v < 0.48 ? Look{left ? 4 : 5, 0.006} : Look{3, 0.006};
    }
    if (!corner && y < 0.80 && z > 0.80 && z < 1.38) { /* The engine lid, with slots. */
      if (y > 0.785 || z < 0.812 || z > 1.368) {
        return {8, 0.006};
      }
      if (y < 0.62 && z > 1.02 && z < 1.30 && int(std::floor((z - 1.02) / 0.04)) % 2 == 0) {
        return {8, 0.012};
      }
    }
    return {0, 0.0};
  }
  Look look(const Col &k, double z) const
  {
    switch (k.zone) {
      case 0:
      case 1:
      case 7:
        return front_look(k, z);
      case 2:
        return side_look(k.c, z, doors > 0);
      case 6:
        return side_look(k.c, z, doors < 0);
      default:
        return back_look(k, z);
    }
  }

  void shell()
  {
    std::vector<double> zk{0.30, 0.32, 0.42, 0.50, 0.52, 0.60, 0.62, 0.68, 0.72, 0.74, 0.765, 0.76, 0.78, 0.80, 0.812, 0.98, 1.0, 1.02, 1.08, 1.12, AT,
                           1.22, 1.24, 1.32, 1.368, 1.38, 1.46, 1.62, 1.68, 2.30, 2.36, 2.37, 2.38, 2.40, 2.42, 2.44, 2.50, 2.62, 2.70, 2.72, 2.76, 2.80, 2.92};
    for (double z = 0.72; z < 1.13; z += 0.05) {
      zk.push_back(z);
    }
    for (double z = 1.02; z < 1.31; z += 0.04) {
      zk.push_back(z);
    }
    for (int i = 0; i <= 8; i++) { /* Close together where the roof edge turns. */
      zk.push_back(2.70 + 0.22 * std::sin(PI / 2 * i / 8));
    }
    std::sort(zk.begin(), zk.end());
    std::vector<double> zz;
    for (const double z : zk) {
      if (zz.empty() || z - zz.back() > 0.0035) {
        zz.push_back(z);
      }
    }
    const std::vector<double> zs = lines(zz, 0.16);
    std::vector<Col> cols;
    std::vector<double> sk{-L / 2 + 0.20, side_x, xf - AR - 0.06, xf + AR + 0.06, xr - AR - 0.06, xr + AR + 0.06};
    for (const double f : {0.50, 0.528, 0.575, 0.597, 0.625, 0.653, 0.70, 1.05, 1.097, 1.05, 1.125, 1.153, 1.20, 1.675, 1.722, 1.75, 1.80, 1.81, 1.92, 11.0, 11.25, 11.4, 9.4, 11.8,
                           6.22, 6.24, 6.30, 6.328, 6.375, 6.85, 6.897, 6.925, 6.953, 7.0, 7.475, 7.522, 7.55, 7.61, 7.62}) {
      if (f > 0.46 && f < 11.8) {
        sk.push_back(L / 2 - f);
      }
    }
    for (const double f : {0.62, 2.02, 3.42, 4.82, 6.22, 7.68, 9.08, 10.48, 1.92, 3.38, 4.80, 6.18, 7.72, 9.10}) {
      for (const double d : {-0.045, 0.045}) {
        if (f + d > 0.62) {
          sk.push_back(L / 2 - f - d);
        }
      }
    }
    const std::vector<double> xs = lines(sk, 0.35);
    std::vector<double> ys = lines({-0.935, -0.80, -0.62, 0, 0.62, 0.80, 0.935}, 0.12);
    std::vector<double> yb = lines({-1.075, -1.06, -1.04, -0.92, -0.90, -0.98, -0.80, -0.785, -0.62, -0.42, 0, 0.42, 0.62, 0.785, 0.80, 0.98, 0.90, 0.92, 1.04, 1.06, 1.075}, 0.30);
    auto add = [&](int zone, const std::vector<double> &c, bool rev) {
      for (size_t i = 0; i < c.size(); i++) {
        cols.push_back({zone, rev ? c[c.size() - 1 - i] : c[i]});
      }
    };
    const std::vector<double> corner = lines({0.0, 0.53, 0.57, 0.66, 0.72, 0.97, 1.0}, 0.10), cb = lines({0, 1}, 0.125);
    add(0, ys, false);
    add(1, corner, false);
    add(2, xs, true);
    add(3, cb, true);
    add(4, yb, true);
    add(5, cb, false);
    add(6, xs, false);
    add(7, corner, true);
    /* The front doors reach into the corner: leave the corner as it is and start the doors behind it. */
    const int n = int(cols.size()), nz = int(zs.size());
    auto wheel_at = [&](const Col &a, const Col &b, double z) {
      if (a.zone != b.zone || (a.zone != 2 && a.zone != 6) || z > AT) {
        return false;
      }
      const double x = (a.c + b.c) / 2;
      return std::abs(x - xf) < AR + 0.06 || std::abs(x - xr) < AR + 0.06;
    };
    std::vector<std::vector<Look>> lk(n, std::vector<Look>(nz - 1));
    std::vector<std::vector<char>> on(n, std::vector<char>(nz - 1, 0));
    for (int i = 0; i < n; i++) {
      const Col &a = cols[i], &b = cols[(i + 1) % n];
      for (int j = 0; j + 1 < nz; j++) {
        const double z = (zs[j] + zs[j + 1]) / 2;
        const bool same = a.zone == b.zone; /* Zones meet in the same line: nothing between them. */
        if (!same || wheel_at(a, b, z)) {
          continue;
        }
        on[i][j] = 1;
        lk[i][j] = look({a.zone, (a.c + b.c) / 2}, z);
      }
    }
    for (int i = 0; i < n; i++) {
      const Col &a = cols[i], &b = cols[(i + 1) % n];
      for (int j = 0; j + 1 < nz; j++) {
        if (!on[i][j]) {
          continue;
        }
        const Look &k = lk[i][j];
        const double z0 = zs[j], z1 = zs[j + 1];
        m.face({m.v(skin(a, z0, k.in)), m.v(skin(b, z0, k.in)), m.v(skin(b, z1, k.in)), m.v(skin(a, z1, k.in))}, k.mat, true);
        /* The step to a neighbour that is set in less deep. */
        auto wall = [&](int i2, int j2, const Col &p, double pz, const Col &q, double qz) {
          double other = 0.0;
          if (j2 >= 0 && j2 + 1 < nz && on[(i2 + n) % n][j2]) {
            other = lk[(i2 + n) % n][j2].in;
          }
          if (k.in > other + 1e-6) {
            m.face({m.v(skin(p, pz, other)), m.v(skin(q, qz, other)), m.v(skin(q, qz, k.in)), m.v(skin(p, pz, k.in))}, k.mat == 7 ? 8 : k.mat == 0 ? 0 : 8);
          }
        };
        wall(i, j - 1, a, z0, b, z0);
        wall(i, j + 1, b, z1, a, z1);
        /* Where two zones meet, the neighbour is on the other side of the seam. */
        const auto seam = [&](int k) { return cols[(k + n) % n].zone != cols[(k + 1 + n) % n].zone; };
        wall(seam(i - 1) ? i - 2 : i - 1, j, a, z1, a, z0);
        wall(seam(i + 1) ? i + 2 : i + 1, j, b, z0, b, z1);
      }
    }
    /* The roof and its edge, closed over. */
    std::vector<int> ring;
    for (int i = 0; i < n; i++) {
      const Col &a = cols[i], &b = cols[(i + 1) % n];
      if (a.zone != b.zone) {
        continue;
      }
      ring.push_back(m.v(skin(a, zs.back())));
    }
    m.face(ring, 0);
    /* The underside. */
    std::vector<int> low;
    for (int i = n; i-- > 0;) {
      const Col &a = cols[i], &b = cols[(i + 1) % n];
      if (a.zone != b.zone) {
        continue;
      }
      if (a.zone == 2 || a.zone == 6) {
        /* Open round the wheels: in along the liner of the arch and out again. */
        const double xw = std::abs(a.c - xf) < std::abs(a.c - xr) ? xf : xr, hx = AR + 0.06, d = a.c - xw;
        if (std::abs(d) < hx - 1e-6) {
          continue;
        }
        if (std::abs(d) < hx + 1e-6) {
          const double x = xw + (d > 0 ? 1 : -1) * (AR - 0.03), y = a.zone == 2 ? 0.72 : -0.72;
          const V3 edge = skin({a.zone, x}, zs[0], 0.01), in{x, y, edge.z}, foot = skin(a, zs[0], 0.01);
          /* Against the order of the columns: zone 2 runs forward here, zone 6 backward. */
          const bool entering = (a.zone == 2) == (d < 0);
          for (const V3 &p : entering ? std::array<V3, 3>{foot, edge, in} : std::array<V3, 3>{in, edge, foot}) {
            low.push_back(m.v(p));
          }
          continue;
        }
      }
      low.push_back(m.v(skin(a, zs[0], 0.01)));
    }
    m.face(low, 8);
    for (const int zone : {2, 6}) {
      for (const double xw : {xf, xr}) {
        arch(zone, xw, zs);
      }
    }
  }

  /** The skin round a wheel, from its patch of the grid to a round opening, a lip and the liner. */
  void arch(int zone, double xw, const std::vector<double> &zs)
  {
    const double s = zone == 2 ? 1 : -1, hx = AR + 0.06, z0 = zs[0];
    std::vector<P2> o, c;
    const int n = 40;
    for (int i = 0; i <= n; i++) {
      const double t = PI * i / n, ca = std::cos(t), sa = std::sin(t);
      /* The outline of the patch, from the front foot over the top to the back foot. */
      const double k = 1.0 / std::max(std::abs(ca) / hx, sa / (AT - za));
      P2 q{xw + ca * k, za + sa * k};
      c.push_back({xw + ca * (AR - 0.03), za + sa * (AR - 0.03)});
      o.push_back(q);
    }
    for (const double z : {0.42, z0}) {
      o.insert(o.begin(), {xw + hx, z});
      c.insert(c.begin(), {xw + AR - 0.03, z});
      o.push_back({xw - hx, z});
      c.push_back({xw - AR + 0.03, z});
    }
    /* The corners of the patch exactly. */
    for (P2 &q : o) {
      if (std::abs(std::abs(q.x - xw) - hx) < 0.03 && std::abs(q.y - AT) < 0.03) {
        q = {xw + (q.x > xw ? hx : -hx), AT};
      }
    }
    auto P = [&](const P2 &q, double in) { return skin({zone, q.x}, q.y, in); };
    auto quad = [&](V3 a, V3 b, V3 c_, V3 d, int mat, bool sm) {
      if (s > 0) {
        m.face({m.v(a), m.v(b), m.v(c_), m.v(d)}, mat, sm);
      }
      else {
        m.face({m.v(d), m.v(c_), m.v(b), m.v(a)}, mat, sm);
      }
    };
    for (size_t i = 0; i + 1 < o.size(); i++) {
      const P2 r0{xw + (c[i].x - xw) * 1.075, za + (c[i].y - za) * 1.075}, r1{xw + (c[i + 1].x - xw) * 1.075, za + (c[i + 1].y - za) * 1.075};
      const P2 e0 = c[i].y < za ? P2{r0.x, c[i].y} : r0, e1 = c[i + 1].y < za ? P2{r1.x, c[i + 1].y} : r1;
      const int paint = std::max(o[i].y, o[i + 1].y) < 0.43 ? 8 : 0;
      quad(P(e0, 0), P(o[i], 0), P(o[i + 1], 0), P(e1, 0), paint, true);
      quad(P(c[i], -0.012), P(e0, -0.012), P(e1, -0.012), P(c[i + 1], -0.012), 8, true); /* The lip. */
      quad(P(e0, -0.012), P(e0, 0.0), P(e1, 0.0), P(e1, -0.012), 8, false);
      const V3 a = P(c[i], -0.012), b = P(c[i + 1], -0.012);
      const V3 a2{a.x, s * 0.72, a.z}, b2{b.x, s * 0.72, b.z};
      quad(a2, a, b, b2, 8, true);
    }
    std::vector<int> f;
    for (const P2 &q : c) {
      f.push_back(m.v({q.x, s * 0.72, q.y}));
    }
    if (s < 0) {
      std::reverse(f.begin(), f.end());
    }
    m.face(f, 8);
  }

  void wheels()
  {
    for (const double s : {-1.0, 1.0}) {
      for (const double x : {xf, xr}) {
        const bool rear = x < 0;
        const V3 o{x, s * (W / 2 - 0.30), wr};
        const V3 d = Y * s;
        const double q = 0.286; /* 22.5 inch rim, 275/70 tyre. */
        auto tyre = [&](const V3 &c) {
          m.lathe(c, d, {{q, -0.13}, {q + 0.09, -0.142}, {wr - 0.02, -0.128}, {wr, -0.105}, {wr, -0.05}, {wr - 0.01, -0.048}, {wr - 0.01, -0.038}, {wr, -0.036}, {wr, 0.036}, {wr - 0.01, 0.038}, {wr - 0.01, 0.048}, {wr, 0.05}, {wr, 0.105}, {wr - 0.02, 0.128}, {q + 0.09, 0.142}, {q, 0.13}}, {6}, 56);
        };
        tyre(o);
        if (rear) {
          tyre(o - d * 0.31);
        }
        /* The dish: proud at the front, deep at the back. */
        const double h = rear ? -0.09 : 0.085;
        m.lathe(o, d, {{q, 0.13}, {q - 0.012, 0.135}, {q - 0.022, 0.115}, {q - 0.03, rear ? -0.02 : 0.05}, {0.20, h - 0.015}, {0.115, h + 0.02}}, {15}, 56);
        const double hub = rear ? 0.10 : 0.05;
        m.lathe(o, d, {{0.115, h + 0.02}, {0.105, h + hub}, {0.09, h + hub + 0.015}, {0, h + hub + 0.02}}, {15, 15, 8}, 40);
        V3 a, b;
        Mesh::across(d, a, b);
        for (int i = 0; i < 10; i++) {
          const double t = 2 * PI * i / 10;
          const V3 p = o + (a * std::cos(t) + b * std::sin(t)) * 0.1675;
          m.lathe(p + d * (h - 0.002), d, {{0.017, 0}, {0.017, 0.028}, {0.010, 0.034}, {0, 0.034}}, {15}, 6, false);
          const double t2 = t + PI / 10; /* The round holes. */
          m.poly(disc(0, 0, 0.024, 16), o + (a * std::cos(t2) + b * std::sin(t2)) * 0.232 + d * (h + 0.003 + (rear ? 0.028 : -0.004)), s > 0 ? -X : X, Z, 8);
        }
      }
    }
  }

  void outside()
  {
    /* The housings on the roof. */
    for (const auto &[a, b, h] : {std::tuple(-4.9, -1.2, 0.24), std::tuple(-0.7, 1.9, 0.20), std::tuple(2.6, 4.3, 0.16)}) {
      m.box({(a + b) / 2, 0, 2.86 + h / 2}, {b - a, 1.75, h + 0.12}, 0, 0.07);
      for (double x = a + 0.35; x < b - 0.3; x += 0.42) {
        m.box({x, 0, 2.92 + h + 0.002}, {0.26, 1.2, 0.012}, 8, 0.004);
      }
    }
    /* The mirrors, reaching forward on arms. */
    for (const double s : {-1.0, 1.0}) {
      m.bar({{5.35, s * 1.10, 2.62}, {5.75, s * 1.22, 2.66}, {6.08, s * 1.38, 2.58}, {6.12, s * 1.41, 2.42}}, {0.024}, 8, 12);
      m.box({6.10, s * 1.42, 2.16}, {0.13, 0.24, 0.50}, 8, 0.045);
      m.poly(rect(-0.095, -0.21, 0.095, 0.21, 0.02), {6.034, s * 1.42, 2.16}, -Y, Z, 1);
    }
    /* The headlamps: two round ones a side, in rings. */
    for (const double s : {-1.0, 1.0}) {
      for (const double y : {0.72, 0.87}) {
        const V3 c = skin({0, s * y}, 0.69);
        const V3 d = V3{1, s * 0.20 * y, 0}.unit();
        m.lathe(c, d, {{0.062, -0.01}, {0.062, 0.006}, {0.056, 0.009}, {0.053, 0.004}}, {15}, 28);
        m.lathe(c, d, {{0.053, 0.004}, {0.040, 0.010}, {0.020, 0.014}, {0, 0.015}}, {2}, 28);
      }
      m.lathe(skin({0, s * 0.80}, 0.52), X, {{0.045, -0.02}, {0.045, 0.004}, {0.038, 0.006}, {0, 0.009}}, {8, 8, 2}, 24);
    }
    /* Wipers. */
    for (const double y : {-0.62, 0.08}) {
      const V3 a = skin({0, y}, 1.05, -0.02), b = skin({0, y + 0.38}, 1.42, -0.022), c = skin({0, y + 0.44}, 1.16, -0.016), e = skin({0, y + 0.30}, 1.92, -0.016);
      m.bar(a, b, 0.011, 8, 8);
      m.bar(c, e, 0.008, 8, 8);
    }
    /* Destination: the front, the side by the front door and the back. */
    auto sign = [&](const std::string &t, const V3 &o, const V3 &right, const V3 &up, double p) {
      const double w = dots(m, t, o, right, up, p, 14, false);
      dots(m, t, o - right * (w / 2), right, up, p, 14);
    };
    const V3 lo = skin({0, 0.0}, 2.47, 0.0), hi = skin({0, 0.0}, 2.73, 0.0);
    {
      /* The letters follow the bow of the front: each one by itself. */
      const std::string t = "25 CENTRAL STATION";
      const double p = 0.0145, w = dots(m, t, lo, Y, Z, p, 14, false);
      double y = -w / 2;
      const V3 up = (hi - lo).unit();
      for (const char ch : t) {
        const std::string one(1, ch);
        const V3 a = skin({0, y}, 2.55, 0.008), b = skin({0, y + 0.08}, 2.55, 0.008);
        dots(m, one, a - up * 0.02, (b - a).unit(), up, p, 14);
        y += (ch == ' ' ? 4 : 6) * p;
      }
    }
    sign("25", skin({4, 0.0}, 2.55, 0.004), -Y, Z, 0.018);
    {
      const double s = doors, x = 6.0 - 2.65;
      const V3 q = skin({s > 0 ? 2 : 6, x}, 2.22, 0.0);
      m.plate(rect(-0.62, -0.04, 0.62, 0.17), q, s > 0 ? -X : X, Z, 0.01, 13, 13);
      sign("25 CENTRAL", q + Y * (s * 0.002) + Z * 0.015, s > 0 ? -X : X, Z, 0.0145);
    }
    /* Indicators and marker lamps along the sides, and reflectors. */
    for (const double s : {-1.0, 1.0}) {
      const int zone = s > 0 ? 2 : 6, ind = s > 0 ? 4 : 5;
      for (const double f : {2.02, 5.30, 8.05, 11.2}) {
        const V3 q = skin({zone, 6.0 - f}, 0.86);
        m.box(q, {0.13, 0.028, 0.05}, ind, 0.008);
      }
      const V3 r = skin({s > 0 ? 3 : 5, 0.25}, 2.60);
      m.box(r, {0.03, 0.09, 0.05}, 3, 0.008); /* High up at the back. */
      m.box(V3{-6.005, s * 0.62, 0.55}, {0.02, 0.20, 0.06}, 3, 0.006);
      m.box(skin({0, s * 0.70}, 2.86), {0.05, 0.09, 0.035}, 16, 0.01);
    }
    m.box({-6.0, 0, 2.60 + 0.20}, {0.03, 0.42, 0.04}, 3, 0.006); /* The high brake lamp. */
    /* Number plates. */
    m.box(skin({0, 0}, 0.52, -0.006), {0.014, 0.52, 0.11}, 16, 0.003);
    m.box({-6.006, 0, 0.62}, {0.014, 0.52, 0.11}, 16, 0.003);
    dots(m, "VIZ 25", {skin({0, 0}, 0.52, -0.0145).x, -0.19, 0.485}, Y, Z, 0.0105, 8);
    dots(m, "VIZ 25", {-6.0135, 0.19, 0.585}, -Y, Z, 0.0105, 8);
  }

  /** The seats, the floor, rails, lamps and the driver's place, seen through the windows. */
  void inside()
  {
    const double fl = 0.36, hw = W / 2 - 0.10;
    m.box({0, 0, fl}, {11.4, 1.36, 0.02}, 9);
    for (const double s : {-1.0, 1.0}) { /* Beside the wheels only the middle. */
      for (const auto &[a, b] : {std::pair(-5.7, xr - 0.67), std::pair(xr + 0.67, xf - 0.67), std::pair(xf + 0.67, 5.45)}) {
        m.box({(a + b) / 2, s * (0.68 + hw) / 2, fl}, {b - a, hw - 0.68, 0.02}, 9);
      }
    }
    m.box({-4.48, 0, 0.62}, {2.36, 2 * hw, 0.50}, 9, 0.02); /* The raised back. */
    m.box({xr, 0, 0.62}, {1.40, 1.36, 0.50}, 9, 0.02);
    m.box({0.0, 0, 2.66}, {11.2, 2 * hw - 0.12, 0.02}, 16);
    for (const double s : {-1.0, 1.0}) {
      m.box({-0.4, s * 0.62, 2.635}, {10.2, 0.13, 0.03}, 12, 0.006);
      for (const double x : {xf, xr}) { /* Boxes over the wheels. */
        m.box({x, s * 0.69, 0.76}, {1.34, 0.03, 0.80}, 9);
        m.box({x, s * 0.93, 1.17}, {1.34, 0.51, 0.03}, 9);
        for (const double k : {-1.0, 1.0}) {
          m.box({x + k * 0.655, s * 0.93, 0.76}, {0.03, 0.51, 0.80}, 9);
        }
      }
      if (s != doors) {
        for (const auto &[a, b] : {std::pair(-5.4, xr - 0.67), std::pair(xr + 0.67, xf - 0.67), std::pair(xf + 0.67, 5.2)}) {
          m.box({(a + b) / 2, s * (hw + 0.02), 0.80}, {b - a, 0.015, 0.88}, 9);
        }
      }
      else {
        for (const auto &[a, b] : {std::pair(6.0 - 6.2, xf - 0.67), std::pair(xf + 0.67, 6.0 - 1.95), std::pair(xr + 0.67, 6.0 - 7.7), std::pair(-5.4, xr - 0.67)}) {
          m.box({(a + b) / 2, s * (hw + 0.02), 0.80}, {b - a, 0.015, 0.88}, 9);
        }
      }
      m.bar({4.0, s * 0.62, 2.05}, {-5.4, s * 0.62, 2.05}, 0.016, 11, 10);
    }
    auto seat = [&](double x, double y, double z, double dir) {
      m.box({x, y, z + 0.42}, {0.42, 0.42, 0.07}, 10, 0.025);
      m.box({x - dir * 0.20, y, z + 0.78}, {0.06, 0.41, 0.68}, 10, 0.028);
      m.box({x, y, z + 0.20}, {0.06, 0.28, 0.40}, 8, 0.01);
      m.box({x - dir * 0.20, y, z + 1.14}, {0.03, 0.30, 0.03}, 11, 0.01);
    };
    for (const double s : {-1.0, 1.0}) {
      for (const double y : {0.98, 0.54}) {
        for (const double x : {1.55, 0.75, -0.05}) {
          if (s == doors && x < 0.5) {
            continue;
          }
          seat(x, s * y, fl, 1);
        }
        for (const double x : {-3.75, -4.55, -5.35}) {
          seat(x, s * y, 0.87, 1);
        }
        seat(xr + 0.30, s * y, 0.87, 1);
      }
    }
    for (const double x : {3.95, 2.2, 1.15, -0.45, -1.75, -3.2}) {
      for (const double s : {-1.0, 1.0}) {
        m.bar({x, s * 0.62, x < -3.0 ? 0.87 : fl}, {x, s * 0.62, 2.65}, 0.016, 11, 10);
      }
    }
    /* The driver's place, on the side of the middle of the road. */
    const double d = -doors;
    m.box({4.05, d * 0.70, 1.18}, {0.04, 1.05, 1.65}, 8, 0.01);
    m.box({4.72, d * 0.18, 0.88}, {1.30, 0.03, 1.05}, 8, 0.01);
    m.box({5.38, 0, 0.74}, {0.46, 1.95, 0.70}, 8, 0.06);
    m.box({5.12, d * 0.68, 1.12}, {0.30, 0.72, 0.16}, 8, 0.04);
    seat(4.55, d * 0.68, 0.52, 1);
    std::vector<V3> w;
    for (int i = 0; i <= 24; i++) {
      const double t = 2 * PI * i / 24;
      w.push_back({4.98 + 0.10 * std::sin(t), d * 0.68 + 0.23 * std::cos(t), 1.26 + 0.20 * std::sin(t)});
    }
    m.bar(w, {0.014}, 8, 8, false);
  }
};

/** \} */

/* -------------------------------------------------------------------- */
/** \name Python
 * \{ */

/** One point for all that lie in the same place (from vertex `v0`, loop `c0`, face `f0` on). */
void weld(Mesh &m, const int v0, const size_t f0)
{
  std::unordered_map<std::string, int> at;
  std::vector<int> to(m.co.size() / 3 - v0);
  int n = v0;
  for (size_t i = 0; i < to.size(); i++) {
    const float *c = &m.co[(v0 + i) * 3];
    const int key[3] = {int(std::lround(c[0] * 20000)), int(std::lround(c[1] * 20000)), int(std::lround(c[2] * 20000))};
    const auto [it, added] = at.try_emplace(std::string(reinterpret_cast<const char *>(key), sizeof(key)), n);
    if (added) {
      std::copy_n(c, 3, &m.co[n * 3]);
      n++;
    }
    to[i] = it->second;
  }
  m.co.resize(size_t(n) * 3);
  std::vector<int> corner(m.corner.begin() + m.start[f0], m.corner.end());
  const std::vector<int> start(m.start.begin() + f0, m.start.end()), mat(m.mat.begin() + f0, m.mat.end());
  const std::vector<char> smooth(m.smooth.begin() + f0, m.smooth.end());
  const int c0 = m.start[f0];
  m.corner.resize(c0);
  m.start.resize(f0 + 1);
  m.mat.resize(f0);
  m.smooth.resize(f0);
  for (size_t i = 0; i < mat.size(); i++) {
    std::vector<int> f;
    for (int k = start[i] - c0; k < start[i + 1] - c0; k++) {
      const int q = to[corner[k] - v0];
      if (std::find(f.begin(), f.end(), q) == f.end()) {
        f.push_back(q);
      }
    }
    if (f.size() > 2) {
      m.face(f, mat[i], smooth[i]);
    }
  }
}

PyObject *buffers(const Mesh &m)
{
  auto bytes = [](const void *p, size_t n) { return PyBytes_FromStringAndSize(static_cast<const char *>(p), Py_ssize_t(n)); };
  return Py_BuildValue("(NNNNN)",
                       bytes(m.co.data(), m.co.size() * sizeof(float)),
                       bytes(m.start.data(), (m.start.size() - 1) * sizeof(int)),
                       bytes(m.corner.data(), m.corner.size() * sizeof(int)),
                       bytes(m.mat.data(), m.mat.size() * sizeof(int)),
                       bytes(m.smooth.data(), m.smooth.size()));
}

/** Add a part to the mesh; false: there is no such part. */
bool add_part(Mesh &m, const std::string &k, double a, double b, double c, double d)
{
  const int v0 = int(m.co.size() / 3);
  const size_t f0 = m.mat.size();
  if (k == "signal") { /* Reach of the arm, arrow, drive on the right (1) or left (-1). */
    signal(m, a, int(b), d == 0, c < 0 ? 1 : -1, 5.0);
  }
  else if (k == "walk") {
    walk_post(m);
  }
  else if (k == "shelter") { /* Length, depth, tram, poster. */
    shelter(m, std::clamp(a, 2.0, 30.0), std::clamp(b, 0.6, 4.0), c > 0, d > 0);
  }
  else if (k == "stop") {
    stop_post(m, a > 0);
  }
  else if (k == "bin") {
    bin(m);
  }
  else if (k == "tactile") {
    tactile(m, std::clamp(a, 0.3, 200.0));
  }
  else if (k == "railing") {
    railing(m, std::clamp(a, 0.5, 200.0));
  }
  else if (k == "tickets") {
    ticket_machine(m);
  }
  else if (k == "lamp") { /* Height, reach. */
    street_lamp(m, std::clamp(a, 3.0, 20.0), std::clamp(b, 0.8, 6.0));
  }
  else if (k == "bus") { /* Doors on the left (1) or right (-1). */
    Bus bus{m, a > 0 ? 1.0 : -1.0};
    bus.shell();
    bus.wheels();
    bus.outside();
    bus.inside();
  }
  else {
    return false;
  }
  weld(m, v0, f0);
  return true;
}

PyObject *street_part(PyObject * /*self*/, PyObject *args)
{
  const char *kind;
  double a = 0, b = 0, c = 0, d = 0;
  if (!PyArg_ParseTuple(args, "s|dddd:part", &kind, &a, &b, &c, &d)) {
    return nullptr;
  }
  Mesh m;
  if (!add_part(m, kind, a, b, c, d)) {
    PyErr_Format(PyExc_ValueError, "no such part: %s", kind);
    return nullptr;
  }
  return buffers(m);
}

PyObject *street_build(PyObject * /*self*/, PyObject *args)
{
  PyObject *list;
  if (!PyArg_ParseTuple(args, "O:build", &list)) {
    return nullptr;
  }
  PyObject *seq = PySequence_Fast(list, "a list of parts");
  if (!seq) {
    return nullptr;
  }
  Mesh m;
  for (Py_ssize_t i = 0; i < PySequence_Fast_GET_SIZE(seq); i++) {
    PyObject *item = PySequence_Fast_GET_ITEM(seq, i);
    const char *kind;
    double p[4];
    V3 o, fwd;
    if (!PyTuple_Check(item)) {
      PyErr_SetString(PyExc_TypeError, "each part must be a tuple");
      Py_DECREF(seq);
      return nullptr;
    }
    if (!PyArg_ParseTuple(item, "s(dddd)(ddd)(ddd)", &kind, &p[0], &p[1], &p[2], &p[3], &o.x, &o.y, &o.z, &fwd.x, &fwd.y, &fwd.z)) {
      Py_DECREF(seq);
      return nullptr;
    }
    const size_t v0 = m.co.size();
    if (!add_part(m, kind, p[0], p[1], p[2], p[3])) {
      PyErr_Format(PyExc_ValueError, "no such part: %s", kind);
      Py_DECREF(seq);
      return nullptr;
    }
    fwd.z = 0;
    const V3 x = fwd.len() > 1e-9 ? fwd.unit() : X;
    const Frame at{o, x, Z.cross(x), Z};
    for (size_t k = v0; k < m.co.size(); k += 3) {
      const V3 q = at({m.co[k], m.co[k + 1], m.co[k + 2]});
      m.co[k] = float(q.x);
      m.co[k + 1] = float(q.y);
      m.co[k + 2] = float(q.z);
    }
  }
  Py_DECREF(seq);
  return buffers(m);
}

PyMethodDef viz_street_methods[] = {
    {"part",
     street_part,
     METH_VARARGS,
     "part(kind, a=0, b=0, c=0, d=0) -> (co, loop_start, corner_verts, material_index, smooth)\n\n"
     "A piece of street furniture as buffers (float32, int32 and bool):\n"
     "signal (reach of its arm or 0, arrow -1 / 0 / 1, drive on the right 1 / left -1, no walk signal),\n"
     "walk (a pedestrian signal on a pole), shelter (length, depth, tram, poster), stop (tram), bin,\n"
     "tactile (length), railing (length), tickets, lamp (height, reach), bus (doors left)."},
    {"build",
     street_build,
     METH_VARARGS,
     "build([(kind, (a, b, c, d), origin, forward), ...]) -> as part()\n\n"
     "Many parts in one mesh, each standing at its origin with its X along forward (upright)."},
    {nullptr, nullptr, 0, nullptr},
};

PyModuleDef viz_street_module = {
    PyModuleDef_HEAD_INIT,
    "_viz_street",
    "BlenderViz street furniture, in C++.",
    -1,
    viz_street_methods,
    nullptr,
    nullptr,
    nullptr,
    nullptr,
};

/** \} */

}  // namespace

PyObject *BPyInit__viz_street()
{
  return PyModule_Create(&viz_street_module);
}

}  // namespace blender
