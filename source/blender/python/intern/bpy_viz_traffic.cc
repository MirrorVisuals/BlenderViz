/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup pythonintern
 *
 * BlenderViz traffic: the car simulation of `viz_traffic.py` (`simulate()`) in C++.
 * The Python add-on describes the road network as plain data and passes its random number
 * generator, which is called in the same order as in Python, so the result is the same.
 */

#include <Python.h>

#include <algorithm>
#include <array>
#include <cmath>
#include <limits>
#include <map>
#include <set>
#include <string>
#include <unordered_map>
#include <vector>

#include "bpy_viz_traffic.hh"

namespace blender {

namespace {

constexpr double M_PI_VIZ = 3.14159265358979323846;

struct V3 {
  double x = 0, y = 0, z = 0;
  V3 operator+(const V3 &o) const { return {x + o.x, y + o.y, z + o.z}; }
  V3 operator-(const V3 &o) const { return {x - o.x, y - o.y, z - o.z}; }
  V3 operator*(double f) const { return {x * f, y * f, z * f}; }
  double dot(const V3 &o) const { return x * o.x + y * o.y + z * o.z; }
  double length() const { return std::sqrt(x * x + y * y + z * z); }
};

static V3 lerp(const V3 &a, const V3 &b, double f)
{
  return a + (b - a) * f;
}

/** Python's float `%`. */
static double pymod(double x, double m)
{
  double r = std::fmod(x, m);
  if (r != 0.0 && ((r < 0.0) != (m < 0.0))) {
    r += m;
  }
  return r;
}

static int bisect_right(const std::vector<double> &a, double x)
{
  return int(std::upper_bound(a.begin(), a.end(), x) - a.begin());
}

/** The add-on's Python random number generator: its own methods, in the add-on's order. */
struct Rng {
  PyObject *obj = nullptr;
  bool *error = nullptr;

  PyObject *call(const char *method, PyObject *args)
  {
    if (*error || args == nullptr) {
      Py_XDECREF(args);
      *error = true;
      return nullptr;
    }
    PyObject *fn = PyObject_GetAttrString(obj, method);
    PyObject *r = fn ? PyObject_CallObject(fn, args) : nullptr;
    Py_XDECREF(fn);
    Py_DECREF(args);
    if (r == nullptr) {
      *error = true;
    }
    return r;
  }
  double num(PyObject *r)
  {
    if (r == nullptr) {
      return 0.0;
    }
    const double v = PyFloat_AsDouble(r);
    Py_DECREF(r);
    return v;
  }
  int whole(PyObject *r)
  {
    if (r == nullptr) {
      return 0;
    }
    const int v = int(PyLong_AsLong(r));
    Py_DECREF(r);
    return v;
  }
  double random() { return num(call("random", PyTuple_New(0))); }
  double uniform(double a, double b) { return num(call("uniform", Py_BuildValue("(dd)", a, b))); }
  double expovariate(double l) { return num(call("expovariate", Py_BuildValue("(d)", l))); }
  int randrange(int n) { return whole(call("randrange", Py_BuildValue("(i)", n))); }
  /** `choice(seq)` for a sequence of length n: the index. */
  int choice(int n)
  {
    PyObject *range = PyObject_CallFunction((PyObject *)&PyRange_Type, "n", Py_ssize_t(n));
    return whole(call("choice", range ? Py_BuildValue("(N)", range) : nullptr));
  }
  /** `choices(population, weights)[0]`: the index. */
  int choices(const std::vector<double> &weights)
  {
    PyObject *range = PyObject_CallFunction((PyObject *)&PyRange_Type, "n", Py_ssize_t(weights.size()));
    PyObject *w = PyList_New(Py_ssize_t(weights.size()));
    for (size_t i = 0; i < weights.size(); i++) {
      PyList_SET_ITEM(w, i, PyFloat_FromDouble(weights[i]));
    }
    PyObject *r = call("choices", range ? Py_BuildValue("(NN)", range, w) : nullptr);
    if (r == nullptr) {
      return 0;
    }
    const int v = int(PyLong_AsLong(PyList_GetItem(r, 0)));
    Py_DECREF(r);
    return v;
  }
};

struct Consts {
  double ACC, DEC, GAP0, HEADWAY, AMBER, ALL_RED, PED_CLEAR, LC_SIGNAL, LC_MOVE, BLINK, ZEBRA, APPROACH;
};

struct Line {
  bool cyclic = false;
  double length = 0;
  std::vector<double> S;
  std::vector<V3> P, T, N;

  void at(double s, V3 &p, V3 &t, V3 &n) const
  {
    if (cyclic) {
      s = pymod(s, length);
    }
    else if (s < 0.0 || s > length) {
      const size_t e = s < 0.0 ? 0 : T.size() - 1;
      t = T[e];
      p = P[e] + t * (s < 0.0 ? s : s - length);
      n = N[e];
      return;
    }
    const int i = std::min(int(S.size()) - 2, std::max(0, bisect_right(S, s) - 1));
    const double f = (s - S[i]) / (S[i + 1] - S[i]);
    t = lerp(T[i], T[i + 1], f);
    const double l = t.length();
    t = l > 1e-9 ? t * (1.0 / l) : T[i];
    p = lerp(P[i], P[i + 1], f);
    n = {-t.y, t.x, 0.0};
  }
};

enum { END_NONE = 0, END_OPEN = 1, END_JUNCTION = 2 };
enum { STOP_SIGNAL = 0, STOP_ZEBRA = 1, STOP_JSIGNAL = 2, STOP_GIVEWAY = 3, STOP_LIGHT = 4, STOP_BUS = 5, STOP_TRAM = 6 };

struct Stop {
  double ss = 0;
  int kind = 0;
  /* Signal: the crossing's lights; light: a drawn traffic light (cycle). */
  double green = 0, walk = 0, offset = 0, cycle = 0;
  /* The crossing (index into the walkers' counts), -1: none. */
  int key = -1;
  /* Junction stops. */
  int junction = -1, arm = -1, n = 0, g = 0;
  /* Bus stop: seconds the bus stands there. */
  double dwell = 0;
};

struct Track {
  bool lane = true;
  double length = 0, vmax = 99;
  bool cyclic = false;
  bool bike = false; /* A cycle lane, or a bike's path through a junction. */
  /* Turn: the lane it starts from; where it cuts across bikes' paths: (bike path, s here, s there). */
  int src = -1;
  std::vector<std::array<double, 3>> bike_conf;
  /* A tram's path: (other path, s on this one, s on the other) where it must not run into anyone
   * standing on the other path. */
  std::vector<std::array<double, 3>> occ_conf;
  /* Lane. */
  int line = -1, d = 1, k = 0;
  double a = 0, b = 0, off = 0, flow = 0;
  double bus_flow = 0; /* Buses a minute entering (the kerb lane of a bus route). */
  double tram_flow = 0; /* Trams a minute entering (the kerb lane of a tram line). */
  int road = -1;
  int start_kind = END_NONE, start_j = -1, start_arm = -1;
  int end_kind = END_NONE, end_j = -1, end_arm = -1;
  std::vector<int> turns;
  std::vector<Stop> stops;
  std::vector<std::pair<int, int>> siblings; /* (k, track), in the Python dict's order. */
  /* Turn. */
  char turn = 0;
  int junction = -1, arm_in = -1, exit = -1, yield_to = -1;
  /* Turning across: how far along the path the car's rear must be to be clear of the oncoming
   * lanes (< 0: unknown, use 80 % of the path). */
  double clear = -1.0;
  /* Through a roundabout: on the ring from ring_in to ring_out along the path, starting at the ring
   * coordinate ring_x0 (metres round the ring, in the way cars circle). */
  double ring_in = -1.0, ring_out = -1.0, ring_x0 = 0.0;
  /* A bike on a roundabout's cycle lane (ring_band 1): its own ring, of radius ring_r, apart from
   * the cars'. */
  double ring_r = 0.0;
  int ring_band = 0;
  std::vector<V3> pts;
  std::vector<double> acc;
  /* A lane beside a bend is shorter or longer than the road's own line, which s is measured along:
   * the lane's real length up to each point of the line (empty: the same as s). */
  std::vector<double> real;

  int sibling(int k2) const
  {
    for (const auto &[k_, t] : siblings) {
      if (k_ == k2) {
        return t;
      }
    }
    return -1;
  }
};

struct Junction {
  bool signals = false;
  double left = 0, right = 0, green = 0, arrow = 0, walk = 0, offset = 0;
  std::vector<int> group_of, opposite;
  std::vector<int> keys; /* Crossing key of each arm. */
  /* Geometry, for walkers going round corners. */
  V3 at;
  double R = 0;
  std::vector<V3> arm_u, arm_p;
  std::vector<double> arm_half;
  std::vector<int> arm_side;
  /* Roundabout: cars circle on a ring of radius ring_r (lane centre) round `at`, anticlockwise
   * (ring_dir 1) or clockwise (-1); entering cars give way to those on it. ring_corners[i]: the
   * outer kerb from arm i's left kerb round to arm i+1's right kerb, for walkers. */
  bool ring = false;
  double ring_r = 0.0;
  int ring_dir = 1;
  std::vector<std::vector<V3>> ring_corners;
  int holder = -1, banned = -1;
  bool others_waiting = false; /* Cars of other arms at the line while the holder's go. */
  int tram_arm = -1;            /* An arm with a tram waiting to cross: it goes next. */
  double since = 0.0, ban_until = -1e9;
};

struct LaneChange {
  bool active = false;
  int from = -1, to = -1;
  double t0 = 0, s0 = 0, dist = 0, done = 0;
  bool moving = false, has_done = false;
};

struct Car {
  int id = 0, track = -1, next = -1, kind = 0, colour = 0;
  double s = 0, v = 0, a = 0, v0 = 0, L = 0, W = 0, next_check = 0, stuck = 0;
  /* A bus: standing at a stop until dwell_until; the last stop it served (track, place). */
  double dwell_until = -1.0, served_ss = -1e9;
  int served_track = -1;
  char want = 0;
  bool brake = false;
  LaneChange lc;
  std::vector<std::array<double, 9>> frames;
};

/* -------------------------------------------------------------------- */
/** \name Reading the description
 * \{ */

struct Reader {
  bool failed = false;

  PyObject *item(PyObject *dict, const char *key)
  {
    PyObject *v = PyDict_GetItemString(dict, key);
    if (v == nullptr && !failed) {
      PyErr_Format(PyExc_KeyError, "viz traffic: missing '%s'", key);
      failed = true;
    }
    return v;
  }
  double num(PyObject *dict, const char *key, double def = 0.0)
  {
    PyObject *v = PyDict_GetItemString(dict, key);
    if (v == nullptr || v == Py_None) {
      return def;
    }
    return PyFloat_AsDouble(v);
  }
  int integer(PyObject *dict, const char *key, int def = -1)
  {
    PyObject *v = PyDict_GetItemString(dict, key);
    if (v == nullptr || v == Py_None) {
      return def;
    }
    return int(PyLong_AsLong(v));
  }
  std::vector<double> doubles(PyObject *seq)
  {
    std::vector<double> r;
    PyObject *fast = PySequence_Fast(seq, "expected a sequence");
    if (fast == nullptr) {
      failed = true;
      return r;
    }
    const Py_ssize_t n = PySequence_Fast_GET_SIZE(fast);
    r.reserve(n);
    for (Py_ssize_t i = 0; i < n; i++) {
      r.push_back(PyFloat_AsDouble(PySequence_Fast_GET_ITEM(fast, i)));
    }
    Py_DECREF(fast);
    return r;
  }
  std::vector<int> ints(PyObject *seq)
  {
    std::vector<int> r;
    for (double d : doubles(seq)) {
      r.push_back(int(d));
    }
    return r;
  }
  std::vector<V3> v3s(PyObject *seq)
  {
    const std::vector<double> f = doubles(seq);
    std::vector<V3> r(f.size() / 3);
    for (size_t i = 0; i < r.size(); i++) {
      r[i] = {f[i * 3], f[i * 3 + 1], f[i * 3 + 2]};
    }
    return r;
  }
};

/** \} */

/* -------------------------------------------------------------------- */
/** \name Walkers
 * \{ */

enum { XREF_CROSSING = 0, XREF_JUNCTION = 1, XREF_LINE = 2 };

/** What a crossing is: a mid-block crossing, a junction arm or a crossing of a drawn walk line. */
struct Xref {
  int kind = XREF_CROSSING;
  int key = -1;
  /* Crossing. */
  bool signals = false;
  double s = 0, green = 0, walk = 0, offset = 0;
  int road = -1;
  /* Junction. */
  int junction = -1, arm = -1;
  /* Walk line crossing. */
  bool has_light = false;
  double cycle = 0, lwalk = 0, loffset = 0, spacing = 0.8;
  double in = 0, out = 0, s_road = 0, zh = 0;
  int jx_junction = -1, jx_arm = -1;
};

/** One side of a road stretch: a pavement. */
struct Pavement {
  int road = -1, line = -1, other = -1, side = 1;
  double a = 0, b = 0, half = 0, pw = 0, kerb = 0, dens = 0, cross = 0;
  bool cyclic = false;
  int end_a_j = -1, end_a_arm = -1, end_b_j = -1, end_b_arm = -1;
  std::vector<std::pair<double, int>> crossings; /* (s, xref). */
};

struct WLink {
  int other = 0;
  double s = 0;
  int dd = 1;
};

/** A walk line drawn by the user. */
struct WLine {
  int line = -1, direction = 0; /* 0: both ways, 1: forward, -1: backward. */
  double width = 0, dens = 0;
  bool cyclic = false;
  std::vector<int> crossings; /* xrefs */
  std::vector<WLink> links_a, links_b;
};

struct PedType {
  double speed = 1.3;
  int n = 1, idle_n = 0, idle_step = 2;
  bool idle = false;
  std::vector<double> prog, together;
};

/** Where someone walks: a pavement (0) or a walk line (1). */
struct WalkRef {
  int kind = 0, index = 0;
  bool operator==(const WalkRef &o) const { return kind == o.kind && index == o.index; }
};

struct Ped {
  int id = 0, typ = 0, dir = 1;
  WalkRef walk;
  double s = 0, u = 0, ut = 0, v = 0, vb = 0, walked = 0;
  bool has_path = false;
  std::vector<V3> pts;
  std::vector<double> acc;
  double ps = 0;
  int wait = -1;
  int xref = -1; /* The crossing, -1: none. */
  WalkRef then_walk;
  double then_s = 0, then_u = 0;
  int then_d = 1;
  bool standing = false, on_road = false, gone = false, goal = false;
  double t_stand = 0;
  bool has_face = false;
  V3 face;
  bool has_slot = false;
  int slot_key = 0, slot_side = 0, slot_idx = 0;
  double slot_s = 0, slot_u = 0;
  /* Sideways step (to the right of the way they walk) to get round other people, and its goal. */
  double side = 0, side_t = 0;
  /* At the last recorded frame: side step, distance walked and time; and the body's turn towards
   * where they actually go (a sidestep turns the body, so the feet don't slide sideways). */
  double side_rec = 0, walked_rec = 0, t_rec = -1e9, turn = 0;
  /* At a tram stop: the platform (-1: none), what they do there (PL_*), their place on it, and the
   * point on the path where the road ends (-1: the usual, three on from where they wait). */
  int plat = -1, pstate = 0, spot = -1, road_end = -1;
  std::vector<std::array<double, 8>> frames;
};

enum { PL_NONE = 0, PL_TO_SPOT = 1, PL_WAITING = 2, PL_BOARDING = 3, PL_LEAVING = 4 };

/** A tram platform in the middle of the street, on one side of the tram bed: people come over the
 * zebra past its end to wait on it, get on the trams that stop beside it, and get off them. */
struct Platform {
  int line = -1, side = 1, pav = -1, xref = -1, track = -1;
  double s0 = 0, s1 = 0, xs = 0, lat_in = 0, lat_out = 0, z = 0, mid_s = 0;
  std::vector<double> doors; /* Along the road, beside the tram's doors when it stands at the stop. */
  std::vector<char> taken;   /* The places to wait, a grid along and across it. */
  int n_along = 0, n_across = 0;
  int last_tram = -1;
};

/** \} */

/* -------------------------------------------------------------------- */
/** \name The simulation
 * \{ */

/** The height of the street surfaces (carriageway, pavements, dropped kerbs) on a grid, so people
 * walk on them rather than at the height of the line they follow. Cells hold the highest walkable
 * (not steep) surface; NaN where there is none. */
struct Ground {
  double x0 = 0, y0 = 0, cell = 0.1;
  int nx = 0, ny = 0;
  std::vector<float> h;

  void build(const float *co, int nv, const int *tri, int nt)
  {
    if (nv == 0 || nt == 0) {
      return;
    }
    double lo[2] = {1e30, 1e30}, hi[2] = {-1e30, -1e30};
    for (int i = 0; i < nv; i++) {
      for (int k = 0; k < 2; k++) {
        lo[k] = std::min(lo[k], double(co[i * 3 + k]));
        hi[k] = std::max(hi[k], double(co[i * 3 + k]));
      }
    }
    /* Keep the grid at most ~4M cells. */
    cell = std::max(0.1, std::sqrt((hi[0] - lo[0]) * (hi[1] - lo[1]) / 4.0e6));
    x0 = lo[0];
    y0 = lo[1];
    nx = int((hi[0] - lo[0]) / cell) + 2;
    ny = int((hi[1] - lo[1]) / cell) + 2;
    h.assign(size_t(nx) * ny, std::numeric_limits<float>::quiet_NaN());
    for (int t = 0; t < nt; t++) {
      const float *a = co + tri[t * 3] * 3, *b = co + tri[t * 3 + 1] * 3, *c = co + tri[t * 3 + 2] * 3;
      const double ux = b[0] - a[0], uy = b[1] - a[1], uz = b[2] - a[2];
      const double vx = c[0] - a[0], vy = c[1] - a[1], vz = c[2] - a[2];
      const double nx_ = uy * vz - uz * vy, ny_ = uz * vx - ux * vz, nz = ux * vy - uy * vx;
      const double len = std::sqrt(nx_ * nx_ + ny_ * ny_ + nz * nz);
      if (len < 1e-12 || std::abs(nz) / len < 0.5) {
        continue; /* Kerb sides and other steep faces: not walked on. */
      }
      const int i0 = std::max(0, int((std::min({a[0], b[0], c[0]}) - x0) / cell));
      const int i1 = std::min(nx - 1, int((std::max({a[0], b[0], c[0]}) - x0) / cell) + 1);
      const int j0 = std::max(0, int((std::min({a[1], b[1], c[1]}) - y0) / cell));
      const int j1 = std::min(ny - 1, int((std::max({a[1], b[1], c[1]}) - y0) / cell) + 1);
      const double det = ux * vy - uy * vx;
      for (int j = j0; j <= j1; j++) {
        for (int i = i0; i <= i1; i++) {
          const double px = x0 + i * cell - a[0], py = y0 + j * cell - a[1];
          const double s = (px * vy - py * vx) / det, r = (ux * py - uy * px) / det;
          if (s < -1e-6 || r < -1e-6 || s + r > 1 + 1e-6) {
            continue;
          }
          const float z = float(a[2] + uz * s + vz * r);
          float &cellh = h[size_t(j) * nx + i];
          if (std::isnan(cellh) || z > cellh) {
            cellh = z;
          }
        }
      }
    }
  }

  /** The surface height at (x, y) (bilinear between grid points), or `fallback` off the surfaces. */
  double at(double x, double y, double fallback) const
  {
    if (h.empty()) {
      return fallback;
    }
    const double fx = (x - x0) / cell, fy = (y - y0) / cell;
    const int i = int(std::floor(fx)), j = int(std::floor(fy));
    if (i < 0 || j < 0 || i + 1 >= nx || j + 1 >= ny) {
      return fallback;
    }
    const double tx = fx - i, ty = fy - j;
    double sum = 0, wsum = 0;
    for (int dj = 0; dj < 2; dj++) {
      for (int di = 0; di < 2; di++) {
        const float v = h[size_t(j + dj) * nx + (i + di)];
        if (std::isnan(v)) {
          continue;
        }
        const double w = (di ? tx : 1 - tx) * (dj ? ty : 1 - ty) + 1e-6;
        sum += w * v;
        wsum += w;
      }
    }
    return wsum > 0 ? sum / wsum : fallback;
  }
};

struct Sim {
  Consts K;
  std::vector<Line> lines;
  std::vector<Track> tracks;
  std::vector<Junction> juncs;
  std::vector<double> car_weights, car_L, car_W;
  int bike_kind = -1, bus_kind = -1, tram_kind = -1;

  /* Buses and trams: straight on along their route, in their lane. */
  bool fixed_route(int kind) const
  {
    return kind >= 0 && (kind == bus_kind || kind == tram_kind);
  }
  int n_colours = 0;
  double fps = 30, t = -30.0;
  int f0 = 1, f1 = 250;
  bool error = false;

  /* Walkers on each crossing, and waiting at it (by crossing key). */
  std::vector<int> on_zebra, wanting;
  bool zon(int key) const
  {
    return key >= 0 && key < int(on_zebra.size()) && on_zebra[key] > 0;
  }
  bool zwant(int key) const
  {
    return key >= 0 && key < int(wanting.size()) && wanting[key] > 0;
  }

  std::vector<Car> cars; /* Car storage; the lists below hold indices. */
  std::vector<int> alive, done;
  std::vector<std::vector<int>> on;
  std::vector<std::vector<int>> merging;
  std::vector<std::vector<int>> ring_on; /* Cars on each roundabout (on, entering or leaving its ring). */

  /* Random numbers: the cars' and the walkers' Python generators. */
  Rng rc, rp;
  double random() { return rc.random(); }
  double uniform(double a, double b) { return rc.uniform(a, b); }
  double expovariate(double l) { return rc.expovariate(l); }
  int choice(int n) { return rc.choice(n); }
  int choices(const std::vector<double> &weights) { return rc.choices(weights); }

  /* -- Signals. */

  char signal_state(const Stop &st, double tt) const
  {
    const double cyc = st.green + K.AMBER + K.ALL_RED + st.walk + K.PED_CLEAR;
    const double x = pymod(tt + st.offset, cyc);
    return x < st.green ? 'G' : (x < st.green + K.AMBER ? 'A' : 'R');
  }

  /** A mid-block crossing with lights: the walkers' light. */
  char crossing_walk(double green, double walk, double offset, double tt) const
  {
    const double cyc = green + K.AMBER + K.ALL_RED + walk + K.PED_CLEAR;
    const double x = pymod(tt + offset, cyc);
    const double w0 = green + K.AMBER + K.ALL_RED;
    return (w0 <= x && x < w0 + walk) ? 'G' : 'R';
  }

  /** A drawn traffic light: (cars, walkers). */
  void light_state(double cycle, double walk, double offset, double tt, char &car, char &w) const
  {
    const double cyc = std::max(cycle, walk + K.PED_CLEAR + K.AMBER + K.ALL_RED + 4.0);
    const double x = pymod(tt + offset, cyc);
    w = x < walk ? 'G' : 'R';
    if (x < walk + K.PED_CLEAR) {
      car = 'R';
    }
    else if (x < cyc - K.AMBER - K.ALL_RED) {
      car = 'G';
    }
    else if (x < cyc - K.ALL_RED) {
      car = 'A';
    }
    else {
      car = 'R';
    }
  }

  /** A junction arm: the walkers' light. */
  char arm_walk(const Junction &J, int n_groups, int g, double tt) const
  {
    const double arrow = J.arrow > 0 ? J.arrow + K.AMBER + K.ALL_RED : 0.0;
    const double slot = J.green + K.AMBER + K.ALL_RED + arrow;
    const bool own = n_groups < 2;
    const double walk = (J.walk > 0 && own) ? J.walk + K.PED_CLEAR : 0.0;
    const double cyc = n_groups * slot + walk;
    const double x = pymod(tt + J.offset, cyc);
    char w = 'R';
    if (J.walk > 0) {
      if (own) {
        w = (n_groups * slot <= x && x < n_groups * slot + J.walk) ? 'G' : 'R';
      }
      else {
        const double span = std::min(J.walk, J.green - 2.0);
        for (int h = 0; h < n_groups; h++) {
          if (h != g && h * slot <= x && x < h * slot + span) {
            w = 'G';
          }
        }
      }
    }
    return w;
  }

  char arm_state(const Junction &J, int n_groups, int g, double tt, bool far) const
  {
    const double arrow = J.arrow > 0 ? J.arrow + K.AMBER + K.ALL_RED : 0.0;
    const double slot = J.green + K.AMBER + K.ALL_RED + arrow;
    const bool own = n_groups < 2;
    const double walk = (J.walk > 0 && own) ? J.walk + K.PED_CLEAR : 0.0;
    const double cyc = n_groups * slot + walk;
    const double x = pymod(tt + J.offset, cyc);
    const double x0 = g * slot;
    auto phase = [&](double a, double length) {
      return (a <= x && x < a + length) ? 'G' :
             ((a + length <= x && x < a + length + K.AMBER) ? 'A' : 'R');
    };
    char car = phase(x0, J.green);
    if (far && J.arrow > 0 && car == 'R') {
      car = phase(x0 + J.green + K.AMBER + K.ALL_RED, J.arrow);
    }
    return car;
  }

  /* -- Tracks. */

  void pos(const Track &tr, double s, V3 &p, V3 &fwd) const
  {
    if (tr.lane) {
      const double sr = tr.d > 0 ? tr.a + s : tr.b - s;
      V3 t_, n_;
      lines[tr.line].at(sr, p, t_, n_);
      p = p + n_ * tr.off;
      fwd = t_ * double(tr.d);
      return;
    }
    if (s <= 0.0) {
      V3 d = tr.pts[1] - tr.pts[0];
      const double l = d.length();
      d = l > 0 ? d * (1.0 / l) : V3{0, 0, 0};
      p = tr.pts[0] + d * s;
      fwd = d;
      return;
    }
    const int i = std::min(int(tr.acc.size()) - 2, std::max(0, bisect_right(tr.acc, s) - 1));
    const double seg = tr.acc[i + 1] - tr.acc[i];
    const double f = seg > 1e-9 ? (s - tr.acc[i]) / seg : 0.0;
    V3 d = tr.pts[i + 1] - tr.pts[i];
    const double l = d.length();
    d = l > 1e-9 ? d * (1.0 / l) : V3{1, 0, 0};
    if (s > tr.acc.back()) {
      p = tr.pts.back() + d * (s - tr.acc.back());
      fwd = d;
      return;
    }
    p = lerp(tr.pts[i], tr.pts[i + 1], f);
    /* Heading blended between the tangents at the piece's ends, so it turns smoothly instead of
     * in steps at each joint of the sampled curve. */
    auto unit = [](V3 v, const V3 &fb) {
      const double l = v.length();
      return l > 1e-9 ? v * (1.0 / l) : fb;
    };
    auto seg_dir = [&](int k) { return unit(tr.pts[k + 1] - tr.pts[k], d); };
    const int last = int(tr.pts.size()) - 2;
    const V3 t0 = i > 0 ? unit(seg_dir(i - 1) + d, d) : d;
    const V3 t1 = i < last ? unit(d + seg_dir(i + 1), d) : d;
    fwd = unit(lerp(t0, t1, f), d);
  }

  /** The real length of each lane on a bend (see #Track::real). */
  void measure_lanes()
  {
    for (Track &tr : tracks) {
      tr.real.clear();
      if (!tr.lane || tr.off == 0.0) {
        continue;
      }
      const Line &ln = lines[tr.line];
      const int num = int(ln.S.size());
      std::vector<double> real(num, 0.0);
      bool bends = false;
      for (int i = 1; i < num; i++) {
        const double len = ln.S[i] - ln.S[i - 1];
        const V3 n0{-ln.T[i - 1].y, ln.T[i - 1].x, 0.0}, n1{-ln.T[i].y, ln.T[i].x, 0.0};
        const V3 along = ln.P[i] - ln.P[i - 1];
        const V3 side = (n1 - n0) * tr.off;
        /* Never less than a fifth: inside a very tight bend the lane folds over itself. */
        const double scale = len > 1e-9 ?
                                 std::min(5.0, std::max(0.2, 1.0 + side.dot(along) / (len * len))) :
                                 1.0;
        bends |= std::abs(scale - 1.0) > 1e-3;
        real[i] = real[i - 1] + len * scale;
      }
      if (bends) {
        tr.real = std::move(real);
      }
    }
  }

  /** How long the lane really is at s, for each metre of the road's line. */
  double lane_scale(const Track &tr, double s) const
  {
    if (tr.real.empty()) {
      return 1.0;
    }
    const Line &ln = lines[tr.line];
    double sr = tr.d > 0 ? tr.a + s : tr.b - s;
    if (ln.cyclic) {
      sr = pymod(sr, ln.length);
    }
    else if (sr < 0.0 || sr > ln.length) {
      return 1.0;
    }
    const int i = std::min(int(ln.S.size()) - 2, std::max(0, bisect_right(ln.S, sr) - 1));
    const double len = ln.S[i + 1] - ln.S[i];
    return len > 1e-9 ? (tr.real[i + 1] - tr.real[i]) / len : 1.0;
  }

  /** The real distance from s to dist metres further along the road's line. */
  double lane_dist(const Track &tr, double s, double dist) const
  {
    if (tr.real.empty() || dist <= 0.0) {
      return dist;
    }
    const Line &ln = lines[tr.line];
    auto real_at = [&](double sr) {
      double turns = 0.0;
      if (ln.cyclic) {
        turns = std::floor(sr / ln.length);
        sr -= turns * ln.length;
      }
      else if (sr < 0.0) {
        return sr;
      }
      else if (sr > ln.length) {
        return tr.real.back() + (sr - ln.length);
      }
      const int i = std::min(int(ln.S.size()) - 2, std::max(0, bisect_right(ln.S, sr) - 1));
      const double len = ln.S[i + 1] - ln.S[i];
      const double f = len > 1e-9 ? (sr - ln.S[i]) / len : 0.0;
      return turns * tr.real.back() + tr.real[i] + (tr.real[i + 1] - tr.real[i]) * f;
    };
    const double s0 = tr.d > 0 ? tr.a + s : tr.b - s;
    const double s1 = tr.d > 0 ? s0 + dist : s0 - dist;
    return std::abs(real_at(s1) - real_at(s0));
  }

  int match(int tin, char want) const
  {
    for (int t2 : tracks[tin].turns) {
      if (tracks[t2].turn == want) {
        return t2;
      }
    }
    return -1;
  }

  char want_of(int tin)
  {
    const Track &tr = tracks[tin];
    std::vector<int> lanes;
    if (tr.siblings.empty()) {
      lanes.push_back(tin);
    }
    else {
      for (const auto &[k_, t2] : tr.siblings) {
        lanes.push_back(t2);
      }
    }
    std::vector<char> kinds;
    for (int l : lanes) {
      for (int t2 : tracks[l].turns) {
        if (std::find(kinds.begin(), kinds.end(), tracks[t2].turn) == kinds.end()) {
          kinds.push_back(tracks[t2].turn);
        }
      }
    }
    if (kinds.empty()) {
      return 0;
    }
    std::sort(kinds.begin(), kinds.end());
    int first_turn = tr.turns.empty() ? -1 : tr.turns[0];
    if (first_turn < 0) {
      for (const auto &[k_, t2] : tr.siblings) {
        if (!tracks[t2].turns.empty()) {
          first_turn = tracks[t2].turns[0];
          break;
        }
      }
    }
    const Junction &J = juncs[tracks[first_turn].junction];
    std::vector<double> w;
    for (char k : kinds) {
      const double x = k == 'L' ? J.left : (k == 'R' ? J.right : std::max(0.0, 1.0 - J.left - J.right));
      w.push_back(x + 1e-6);
    }
    return kinds[choices(w)];
  }

  void choose(Car &c)
  {
    c.want = want_of(c.track);
    if (fixed_route(c.kind) && c.want && c.want != 'S' && match(c.track, 'S') >= 0) {
      c.want = 'S'; /* A bus or tram keeps to its route: straight on along the road. */
    }
    c.next = c.want ? match(c.track, c.want) : -1;
    c.stuck = 0.0;
  }

  /** A new car goes no faster than lets it brake in time for the next line it may have to stop at,
   * and for the turn it takes: on a short street it would drive through the queue. */
  double start_speed(const Car &c) const
  {
    const double brake = 5.0;
    const Track &tr = tracks[c.track];
    const double front = c.s + c.L / 2;
    double v = c.v;
    for (const Stop &st : tr.stops) {
      if (st.kind == STOP_BUS || st.kind == STOP_TRAM || st.ss < front) {
        continue;
      }
      v = std::min(v, std::sqrt(2.0 * brake * (st.ss - front)));
    }
    if (tr.end_kind == END_JUNCTION) {
      const double rem = std::max(0.0, tr.length - c.s);
      const double v_turn = c.next >= 0 ? std::min(c.v, tracks[c.next].vmax) : 0.0;
      v = std::min(v, std::sqrt(v_turn * v_turn + 2.0 * brake * rem));
    }
    return v;
  }

  int new_car(int track, double s, double v, int force_kind = -1)
  {
    Car c;
    c.id = int(cars.size());
    c.kind = force_kind >= 0 ? force_kind :
                               ((tracks[track].bike && bike_kind >= 0) ? bike_kind : choices(car_weights));
    c.L = car_L[c.kind];
    c.W = car_W[c.kind];
    c.track = track;
    c.s = s;
    c.v = v;
    c.a = 0.0;
    c.v0 = tracks[track].vmax * uniform(0.88, 1.06);
    c.colour = choice(n_colours);
    c.next_check = t + uniform(0.0, 1.0);
    cars.push_back(c);
    choose(cars.back());
    cars.back().v = start_speed(cars.back());
    return c.id;
  }

  /* -- Neighbours. */

  void sort_tracks()
  {
    for (auto &l : on) {
      l.clear();
    }
    for (auto &l : ring_on) {
      l.clear();
    }
    for (int ci : alive) {
      const Car &c = cars[ci];
      on[c.track].push_back(ci);
      double x_;
      if (ring_x(c, x_)) {
        ring_on[ring_slot(tracks[c.track])].push_back(ci);
      }
      if (c.lc.active && c.lc.moving && c.lc.from != c.track) {
        on[c.lc.from].push_back(ci);
      }
    }
  }

  int ahead_on(int track, int ci, double base, double s_from, double &r_d) const
  {
    const Track &tr = tracks[track];
    const Car &c = cars[ci];
    int best = -1;
    double bd = 1e9;
    for (int oi : on[track]) {
      if (oi == ci) {
        continue;
      }
      const Car &o = cars[oi];
      double ds = o.s - s_from;
      if (tr.cyclic) {
        ds = pymod(ds, tr.length);
      }
      else if (ds < 0.0 || (ds == 0.0 && o.id < c.id)) {
        continue;
      }
      if (base + ds < bd) {
        best = oi;
        bd = base + ds;
      }
    }
    r_d = bd;
    return best;
  }

  int leader(int ci, int track, double s, double &r_gap) const
  {
    const Car &c = cars[ci];
    const Track &tr = tracks[track];
    double bd;
    int best = ahead_on(track, ci, 0.0, s, bd);
    const double rem = tr.length - s;
    if (best < 0 && !tr.cyclic && rem < 120.0) {
      const int nxt = tr.lane ? c.next : tr.exit;
      if (nxt >= 0) {
        std::vector<int> group = tr.lane ? tr.turns : std::vector<int>{nxt};
        for (int g : group) {
          for (int oi : on[g]) {
            if (oi == ci || (g != nxt && cars[oi].s > 15.0)) {
              continue;
            }
            if (rem + cars[oi].s < bd) {
              best = oi;
              bd = rem + cars[oi].s;
            }
          }
        }
        if (best < 0 && tr.lane && tracks[nxt].exit >= 0) {
          double d_;
          const int o = ahead_on(tracks[nxt].exit, ci, rem + tracks[nxt].length, 0.0, d_);
          if (o >= 0) {
            best = o;
            bd = d_;
          }
        }
      }
    }
    if (!tr.lane && tr.src >= 0) {
      /* Someone from the same lane going another way, who waits with their rear still in our way. */
      for (int g : tracks[tr.src].turns) {
        if (g == track) {
          continue;
        }
        for (int oi : on[g]) {
          const Car &o = cars[oi];
          const double d_ = o.s - s;
          if (oi == ci || d_ <= 0.0 || d_ >= bd) {
            continue;
          }
          const double rear = std::max(0.0, o.s - o.L / 2);
          if (rear >= tr.length) {
            continue;
          }
          V3 po, pm, f_;
          pos(tracks[g], rear, po, f_);
          pos(tr, rear, pm, f_);
          if ((po - pm).length() < (c.W + o.W) / 2 + 0.2) {
            best = oi;
            bd = d_;
          }
        }
      }
    }
    if (!tr.lane) {
      const double mine = tr.length - s;
      for (int g : merging[tr.exit]) {
        if (g == track) {
          continue;
        }
        for (int oi : on[g]) {
          const double d_ = mine - (tracks[g].length - cars[oi].s);
          if (0.0 <= d_ && d_ < bd) {
            best = oi;
            bd = d_;
          }
        }
      }
    }
    if (best < 0) {
      r_gap = 1e9;
      return -1;
    }
    if (!tr.real.empty()) {
      const double here = tr.cyclic ? bd : std::min(bd, std::max(0.0, rem));
      bd = lane_dist(tr, s, here) + (bd - here);
    }
    r_gap = bd - (c.L + cars[best].L) / 2;
    return best;
  }

  /* -- Bikes. */

  /** A car on (or coming to) turn tt, at s_on along it, that cuts across bikes' paths: how far it
   * may go before it has to wait for a bike (1e9: on it goes). */
  double bike_wait(int ci, int tt, double s_on) const
  {
    const Car &c = cars[ci];
    const double front = s_on + c.L / 2;
    double gap = 1e9;
    for (const auto &bc : tracks[tt].bike_conf) {
      const int bt = int(bc[0]);
      const double sc = bc[1], sb = bc[2];
      if (front > sc + 0.3) {
        continue; /* Already across. */
      }
      const double t_car = std::max(0.0, sc - front) / std::max(c.v, 2.0);
      bool wait = false;
      const auto coming = [&](const Car &b, double dist) {
        /* A bike dist before the crossing point (negative: on it, not yet past). */
        if (dist < -(b.L / 2 + 1.2)) {
          return false;
        }
        const double dn = b.L > 8.0 ? dist - b.L / 2 : dist; /* A tram's nose is far ahead of its middle. */
        if (dn < 1.5) {
          return true;
        }
        return b.v > 0.5 && dn < b.v * (t_car + 2.0) + 3.0;
      };
      for (int bi : on[bt]) {
        const Car &b = cars[bi];
        if (coming(b, sb - b.s)) {
          wait = true;
        }
      }
      const int src = tracks[bt].src;
      if (!wait && src >= 0) {
        for (int bi : on[src]) {
          const Car &b = cars[bi];
          if (b.next == bt && coming(b, tracks[src].length - b.s + sb)) {
            wait = true;
          }
        }
      }
      if (wait) {
        gap = std::min(gap, sc - 1.0 - front);
      }
    }
    return gap < -0.5 ? 1e9 : gap;
  }

  /** A tram on (or coming to) turn tt, at s_on along it: how far it may go before someone standing
   * (or still crossing) on a path across it is in the way (1e9: on it goes). */
  double occ_wait(int ci, int tt, double s_on) const
  {
    const Car &c = cars[ci];
    const double front = s_on + c.L / 2;
    double gap = 1e9;
    for (const auto &oc : tracks[tt].occ_conf) {
      const int ot = int(oc[0]);
      const double sc = oc[1], so = oc[2];
      if (front > sc + 0.3) {
        continue;
      }
      bool in_way = false;
      const auto over = [&](const Car &b, double dist) {
        /* b's centre dist before the crossing point: its body on it (or about to be, slowly); one
         * standing still short of it, waiting for us, is not. */
        return dist > -(b.L / 2 + 2.0) && dist < b.L / 2 + (b.v < 0.3 ? 0.6 : 2.0);
      };
      for (int bi : on[ot]) {
        if (over(cars[bi], so - cars[bi].s)) {
          in_way = true;
        }
      }
      const int src = tracks[ot].src;
      if (!in_way && src >= 0) {
        for (int bi : on[src]) {
          const Car &b = cars[bi];
          if (b.next == ot && over(b, tracks[src].length - b.s + so)) {
            in_way = true;
          }
        }
      }
      if (in_way) {
        gap = std::min(gap, sc - 1.0 - front);
      }
    }
    return gap < -0.5 ? 1e9 : gap;
  }

  /** A tram looking out from its front along its own track: the gap to anyone in the way just ahead
   * of its nose (1e9: nobody), whatever path they are on. A long vehicle's middle is far behind its
   * nose, where on a bend the cars it could hit are. */
  double nose_gap(int ci) const
  {
    const Car &c = cars[ci];
    const Track &tr = tracks[c.track];
    double s = c.s + c.L / 2;
    const Track *t = &tr;
    if (s > t->length) {
      const int nt = t->lane ? c.next : t->exit;
      if (nt >= 0) {
        s -= t->length;
        t = &tracks[nt];
      }
    }
    V3 nose, fwd;
    pos(*t, s, nose, fwd);
    const V3 left{-fwd.y, fwd.x, 0.0};
    double gap = 1e9;
    for (int oi : alive) {
      if (oi == ci) {
        continue;
      }
      const Car &o = cars[oi];
      V3 op, of;
      pos(tracks[o.track], o.s, op, of);
      const V3 d = op - nose;
      const double lon = d.dot(fwd), lat = std::abs(d.dot(left));
      if (lon < -3.0 || lon > 20.0) {
        continue;
      }
      const double ca = std::abs(of.dot(fwd)), sa = std::abs(of.dot(left));
      const double ext_lon = ca * o.L / 2 + sa * o.W / 2, ext_lat = sa * o.L / 2 + ca * o.W / 2;
      if (lat > c.W / 2 + ext_lat + 0.3 || lon + ext_lon < 0.0) {
        continue;
      }
      gap = std::min(gap, lon - ext_lon - 0.5);
    }
    return gap;
  }

  /* -- Roundabouts. */

  /** Where a car on a path through a roundabout is round its ring (metres, the way cars circle),
   * while it is on the ring or just entering or leaving it. */
  /** Which ring a path through a roundabout is on: the cars' or the cycle lane's round them. */
  int ring_slot(const Track &tr) const
  {
    return tr.junction * 2 + (tr.ring_band ? 1 : 0);
  }
  /** How far round the ring a path is on. */
  double ring_len(const Track &tr) const
  {
    return 2.0 * M_PI_VIZ * (tr.ring_r > 0.0 ? tr.ring_r : juncs[tr.junction].ring_r);
  }

  bool ring_x(const Car &c, double &x) const
  {
    const Track &tr = tracks[c.track];
    if (tr.lane || tr.ring_in < 0.0 || tr.junction < 0 || !juncs[tr.junction].ring) {
      return false;
    }
    /* Coming in or going out it is at an angle to the ring: count it on less far, and for less
     * long on a small ring. */
    const double C = ring_len(tr);
    if (c.s < tr.ring_in - std::min(7.0, 0.15 * C) || c.s > tr.ring_out + std::min(3.0, 0.1 * C)) {
      return false;
    }
    const double d = c.s - tr.ring_in;
    x = pymod(tr.ring_x0 + (d < 0.0 ? 0.6 * d : d), C);
    return true;
  }

  /** The car ahead of ci round the ring, whatever path it takes (within half the ring, 40 m at
   * most); r_gap: bumper to bumper. */
  int ring_leader(int ci, double &r_gap) const
  {
    r_gap = 1e9;
    const Car &c = cars[ci];
    double x;
    if (!ring_x(c, x)) {
      return -1;
    }
    const int j = ring_slot(tracks[c.track]);
    const double C = ring_len(tracks[c.track]);
    int best = -1;
    double bd = std::min(40.0, 0.5 * C);
    for (int oi : ring_on[j]) {
      if (oi == ci) {
        continue;
      }
      double xo;
      if (!ring_x(cars[oi], xo)) {
        continue;
      }
      const double dx = pymod(xo - x, C);
      if (dx < 1e-6 && cars[oi].id > c.id) {
        continue;
      }
      if (dx < bd) {
        best = oi;
        bd = dx;
      }
    }
    if (best >= 0) {
      r_gap = bd - (c.L + cars[best].L) / 2;
    }
    /* And whoever is physically in front, where paths coming in and going out cut across (on a
     * small ring most of it). Of two cars each in front of the other, the one further round goes. */
    V3 p, f;
    pos(tracks[c.track], c.s, p, f);
    const double mine = c.s - tracks[c.track].ring_in;
    for (int oi : ring_on[j]) {
      if (oi == ci) {
        continue;
      }
      const Car &o = cars[oi];
      V3 po, fo;
      pos(tracks[o.track], o.s, po, fo);
      const auto in_front = [](const V3 &a, const V3 &fa, const V3 &b, double w, double &lon) {
        const V3 d{b.x - a.x, b.y - a.y, 0.0};
        lon = d.x * fa.x + d.y * fa.y;
        const double lat = std::abs(d.x * fa.y - d.y * fa.x);
        return lon > 0.0 && lat < w;
      };
      const double w = (c.W + o.W) / 2 + 0.5;
      double lon, lon_back;
      if (!in_front(p, f, po, w, lon)) {
        continue;
      }
      if (in_front(po, fo, p, w, lon_back) && mine > o.s - tracks[o.track].ring_in) {
        continue;
      }
      const double g = lon - (c.L + o.L) / 2;
      if (g < r_gap) {
        r_gap = g;
        best = oi;
      }
    }
    return best;
  }

  /** May car ci, waiting to enter a roundabout on path t2, go: nobody on the ring coming up to
   * where it joins (within about 3 s) and nobody just past it? Cars leaving the ring before they
   * get there do not count. */
  bool ring_clear(int ci, int t2) const
  {
    const Track &tn = tracks[t2];
    if (tn.junction < 0 || tn.ring_in < 0.0) {
      return true;
    }
    const double C = ring_len(tn);
    const Car &c = cars[ci];
    /* How long c takes to be on the ring, from where it is now (pulling away at about 2 m/s2). */
    const double dist = tracks[c.track].length - c.s + tn.ring_in + c.L / 2;
    const double vt = std::max(0.1, std::min(tn.vmax, c.v));
    const double t_on = c.v * c.v / 4.0 + 2.0 * dist / (vt + tn.vmax) +
                        std::max(0.0, tn.vmax - c.v) / 2.0 * 0.5;
    /* One at a time from each arm: a bike and a car side by side wait for each other. */
    for (size_t k = 0; k < tracks.size(); k++) {
      const Track &tk = tracks[k];
      if (tk.lane || tk.junction != tn.junction || tk.arm_in != tn.arm_in || int(k) == c.track ||
          tk.ring_band != tn.ring_band)
      {
        continue;
      }
      for (int oi : on[k]) {
        if (oi != ci && cars[oi].s < tk.ring_in + cars[oi].L) {
          return false;
        }
      }
      /* Or at the line beside us, and there first. */
      if (tk.src >= 0 && tk.src != c.track) {
        const Track &ln = tracks[tk.src];
        for (int oi : on[tk.src]) {
          const Car &o = cars[oi];
          const double rem = ln.length - (o.s + o.L / 2);
          if (oi != ci && o.next == int(k) && rem < 1.5 && o.id < c.id) {
            return false;
          }
        }
      }
    }
    for (int oi : ring_on[ring_slot(tn)]) {
      if (oi == ci) {
        continue;
      }
      const Car &o = cars[oi];
      const Track &to = tracks[o.track];
      if (o.s > to.ring_out) {
        continue; /* Leaving. */
      }
      double xo;
      /* A tram's nose is far ahead of its middle. */
      const double nose = o.L > 8.0 ? o.L / 2 - 2.5 : 0.0;
      if (!ring_x(o, xo)) {
        if (nose == 0.0 || o.s > to.ring_in || o.s + nose < to.ring_in - 7.0) {
          continue;
        }
        xo = to.ring_x0 + (o.s - to.ring_in);
      }
      const double up = pymod(tn.ring_x0 - xo, C);   /* Still to go to where c joins. */
      const double down = pymod(xo - tn.ring_x0, C); /* Already past it. */
      if (down < (o.L + c.L) / 2 + 2.0) {
        return false;
      }

      if (up > to.ring_out - o.s + 0.5) {
        continue; /* Leaves before it gets there. */
      }
      if (up < 6.0 + nose + o.v * (t_on + 1.2)) {
        return false;
      }
    }
    return true;
  }

  int behind_on(int track, int ci, double s, double &r_gap) const
  {
    const Track &tr = tracks[track];
    const Car &c = cars[ci];
    int best = -1;
    double bd = 1e9;
    for (int oi : on[track]) {
      if (oi == ci) {
        continue;
      }
      double ds = s - cars[oi].s;
      if (tr.cyclic) {
        ds = pymod(ds, tr.length);
      }
      else if (ds < 0.0) {
        continue;
      }
      if (ds < bd) {
        best = oi;
        bd = ds;
      }
    }
    if (best < 0) {
      r_gap = 1e9;
      return -1;
    }
    r_gap = lane_dist(tr, s - bd, bd) - (c.L + cars[best].L) / 2;
    return best;
  }

  double idm(double v, double v0, double gap, double dv) const
  {
    const double ss = K.GAP0 + std::max(0.0, v * K.HEADWAY + v * dv / (2 * std::sqrt(K.ACC * K.DEC)));
    return K.ACC * (1 - std::pow(v / std::max(0.1, v0), 4) - std::pow(ss / std::max(0.1, gap), 2));
  }

  /* -- Walkers. */

  bool peds_on = false;
  std::vector<Pavement> pavs;
  std::vector<WLine> wlines;
  std::vector<Xref> xrefs;
  std::vector<PedType> types;
  std::vector<std::array<int, 4>> ends; /* (junction, arm, side 'L'/'R', pavement * 2 + end_b). */
  std::vector<Ped> peds;
  std::vector<Platform> plats;
  std::vector<int> ped_alive, ped_done;
  std::vector<std::array<double, 3>> arrive;      /* (pavement, end_b, time) */
  std::vector<std::array<double, 3>> line_arrive; /* (walk line, end_b, time) */
  Ground ground;
  std::map<std::pair<int, int>, std::set<int>> queue;
  double ped_fps = 30;

  /* Pavement and walk line geometry. */
  V3 pav_point(const Pavement &w, double s, double u) const
  {
    V3 p, t_, n;
    lines[w.line].at(s, p, t_, n);
    const double z = u >= 0.0 ? w.kerb : 0.0;
    return p + n * (w.side * (w.half + u)) + V3{0, 0, z};
  }
  V3 line_point(const WLine &wl, double s, double u) const
  {
    V3 p, t_, n;
    lines[wl.line].at(s, p, t_, n);
    return p + n * u;
  }
  V3 point(WalkRef w, double s, double u) const
  {
    return w.kind == 0 ? pav_point(pavs[w.index], s, u) : line_point(wlines[w.index], s, u);
  }
  const Line &line_of(WalkRef w) const
  {
    return lines[w.kind == 0 ? pavs[w.index].line : wlines[w.index].line];
  }
  void u_range(WalkRef w, double &lo, double &hi) const
  {
    if (w.kind == 0) {
      lo = 0.35;
      hi = std::max(0.4, pavs[w.index].pw - 0.45);
    }
    else {
      const double h = std::max(0.05, wlines[w.index].width / 2 - 0.3);
      lo = -h;
      hi = h;
    }
  }
  void band(WalkRef w, int d, double &lo, double &hi) const
  {
    u_range(w, lo, hi);
    if (hi - lo < 0.9) {
      return;
    }
    if (w.kind == 0) {
      const double mid = (lo + hi) / 2;
      if (d * pavs[w.index].side > 0) {
        hi = mid - 0.1;
      }
      else {
        lo = mid + 0.1;
      }
    }
    else {
      if (d > 0) {
        hi = -0.1;
      }
      else {
        lo = 0.1;
      }
    }
  }
  double right_sign(WalkRef w, int d) const
  {
    if (w.kind == 0) {
      return d * pavs[w.index].side > 0 ? -1.0 : 1.0;
    }
    return -double(d);
  }
  double keep_right(WalkRef w, int d)
  {
    double lo, hi;
    band(w, d, lo, hi);
    return rp.uniform(lo, hi);
  }

  static void set_path(Ped &p, std::vector<V3> pts)
  {
    p.acc.assign(1, 0.0);
    for (size_t i = 1; i < pts.size(); i++) {
      p.acc.push_back(p.acc.back() + (pts[i] - pts[i - 1]).length());
    }
    p.pts = std::move(pts);
    p.has_path = true;
  }

  static void along(const Ped &p, double s, V3 &pos, V3 &d)
  {
    s = std::min(std::max(s, 0.0), p.acc.back());
    const int i = std::min(int(p.acc.size()) - 2, std::max(0, bisect_right(p.acc, s) - 1));
    const double seg = p.acc[i + 1] - p.acc[i];
    const double f = seg > 1e-9 ? (s - p.acc[i]) / seg : 0.0;
    d = p.pts[i + 1] - p.pts[i];
    d.z = 0.0;
    const double l = d.length();
    pos = lerp(p.pts[i], p.pts[i + 1], f);
    d = l > 1e-9 ? d * (1.0 / l) : V3{1, 0, 0};
  }

  static double stop_goal(double walked, double rest, double cycle, const std::vector<double> &together)
  {
    const double end = walked + rest;
    double best = 0;
    bool have = false;
    for (double ph : together) {
      for (int c = -1; c <= 1; c++) {
        const double g = (std::floor(end / cycle) + c) * cycle + ph;
        if (!have || std::abs(g - end) < std::abs(best - end)) {
          best = g;
          have = true;
        }
      }
    }
    return best;
  }

  int new_ped(WalkRef w, double s, int d, double /*t*/)
  {
    Ped p;
    p.id = int(peds.size());
    p.typ = rp.randrange(int(types.size()));
    const PedType &ty = types[p.typ];
    p.walk = w;
    p.s = s;
    p.dir = d;
    p.u = p.ut = keep_right(w, d);
    p.v = p.vb = ty.speed * rp.uniform(0.92, 1.08);
    p.walked = rp.uniform(0.0, ty.prog.back());
    peds.push_back(std::move(p));
    return int(peds.size()) - 1;
  }

  int line_dir(const WLine &wl)
  {
    if (wl.direction == 1) {
      return 1;
    }
    if (wl.direction == -1) {
      return -1;
    }
    return rp.choice(2) == 0 ? 1 : -1;
  }
  static bool enters(const WLine &wl, bool end_b)
  {
    return wl.direction == 0 || (wl.direction == 1 && !end_b) || (wl.direction == -1 && end_b);
  }

  /* -- Tram platforms. */

  V3 plat_point(const Platform &pl, double s, double lat) const
  {
    V3 p, t_, n;
    lines[pl.line].at(s, p, t_, n);
    return p + n * (pl.side * lat) + V3{0, 0, pl.z};
  }
  V3 plat_face(const Platform &pl) const
  {
    V3 p, t_, n;
    lines[pl.line].at((pl.s0 + pl.s1) / 2, p, t_, n);
    return n * double(-pl.side); /* Towards the tracks. */
  }
  /** A free place to wait on the platform (and take it), -1: full. */
  int take_spot(Platform &pl)
  {
    std::vector<int> free_;
    for (int i = 0; i < int(pl.taken.size()); i++) {
      if (!pl.taken[i]) {
        free_.push_back(i);
      }
    }
    if (free_.empty() || int(free_.size()) * 3 < int(pl.taken.size())) {
      return -1; /* Two thirds full: enough. */
    }
    const int i = free_[rp.randrange(int(free_.size()))];
    pl.taken[i] = 1;
    return i;
  }
  V3 spot_point(const Platform &pl, int i) const
  {
    const int a = i / pl.n_across, b = i % pl.n_across;
    const double s = pl.s0 + 2.0 + (pl.s1 - pl.s0 - 4.0) * (a + 0.5) / pl.n_along;
    const double lat = pl.lat_in + 0.8 + (pl.lat_out - pl.lat_in - 1.2) * (b + 0.5) / pl.n_across;
    return plat_point(pl, s + ((i * 7919) % 100 - 50) * 0.004, lat);
  }
  /** The tram standing at the platform's stop (-1: none). */
  int tram_at(const Platform &pl, double tt) const
  {
    for (int ci : alive) {
      const Car &c = cars[ci];
      if (c.kind == tram_kind && c.track == pl.track && c.dwell_until > tt && std::abs(c.s - pl.mid_s) < 4.0) {
        return ci;
      }
    }
    return -1;
  }
  /** Someone coming over the platform's zebra from the pavement: on over the car lanes to the
   * platform, and along it to a place to wait (their path after the kerb replaced). */
  void to_platform(Ped &p, int k)
  {
    Platform &pl = plats[k];
    const int spot = take_spot(pl);
    if (spot < 0) {
      return;
    }
    const int edge = p.wait + 1;
    std::vector<V3> pts(p.pts.begin(), p.pts.begin() + edge + 1);
    V3 lp, t_, n;
    lines[pl.line].at(pl.xs, lp, t_, n);
    const V3 e = pts.back(); /* Off the kerb, at the road's edge. */
    const double along = (e - lp).dot(t_);
    pts.push_back(plat_point(pl, pl.xs + along, pl.lat_out) - V3{0, 0, pl.z});
    pts.push_back(plat_point(pl, pl.xs + along, pl.lat_out - 0.5));
    pts.push_back(plat_point(pl, pl.s1 - 0.6, (pl.lat_in + pl.lat_out) / 2));
    pts.push_back(spot_point(pl, spot));
    set_path(p, std::move(pts));
    p.road_end = edge + 1;
    p.plat = k;
    p.spot = spot;
    p.pstate = PL_TO_SPOT;
  }
  /** Off a tram at a door: along the platform to its end, then over the zebra to the pavement. */
  void off_tram(int k, double door_s, double tt)
  {
    Platform &pl = plats[k];
    const Pavement &w = pavs[pl.pav];
    const Xref &x = xrefs[pl.xref];
    const int d2 = rp.choice(2) == 0 ? 1 : -1;
    const int pi = new_ped({0, pl.pav}, pl.xs, d2, tt);
    Ped &p = peds[pi];
    const double jit = rp.uniform(-1.2, 1.2);
    const double u2 = keep_right({0, pl.pav}, d2);
    const double s2 = pl.xs + jit + d2 * 1.5;
    std::vector<V3> pts{plat_point(pl, door_s + rp.uniform(-0.4, 0.4), pl.lat_in + 0.35),
                        plat_point(pl, door_s, pl.lat_in + 1.1),
                        plat_point(pl, pl.s1 - 0.6, (pl.lat_in + pl.lat_out) / 2),
                        plat_point(pl, pl.xs + jit, pl.lat_out - 0.35),
                        plat_point(pl, pl.xs + jit, pl.lat_out) - V3{0, 0, pl.z},
                        pav_point(w, pl.xs + jit, -0.15), pav_point(w, pl.xs + jit, 0.3),
                        pav_point(w, pl.xs + jit, std::min(std::max(u2, 1.5), std::max(0.4, w.pw - 0.45))),
                        pav_point(w, s2, u2)};
    set_path(p, std::move(pts));
    p.ps = 0.0;
    p.wait = 3;
    p.xref = pl.xref;
    p.then_walk = {0, pl.pav};
    p.then_s = s2;
    p.then_d = d2;
    p.then_u = u2;
    p.plat = k;
    p.pstate = PL_LEAVING;
    V3 f = p.pts[5] - p.pts[4];
    const double l = f.length();
    p.face = l > 0 ? f * (1.0 / l) : f;
    p.has_face = true;
    wanting[x.key]++;
    ped_alive.push_back(pi);
  }
  /** Waiting on the platform at their place. */
  void wait_at_spot(Ped &p, double tt)
  {
    const Platform &pl = plats[p.plat];
    const V3 at = spot_point(pl, p.spot);
    set_path(p, {at - plat_face(pl) * 0.01, at});
    p.ps = p.acc.back();
    p.pstate = PL_WAITING;
    p.standing = true;
    p.t_stand = tt;
    p.face = plat_face(pl);
    p.has_face = true;
    p.xref = -1;
    p.wait = -1;
  }
  /** The platforms: trams coming in let people off; those waiting get on. */
  void platforms_step(double tt)
  {
    for (int k = 0; k < int(plats.size()); k++) {
      Platform &pl = plats[k];
      const int ci = tram_at(pl, tt);
      if (ci < 0 || cars[ci].id == pl.last_tram) {
        continue;
      }
      pl.last_tram = cars[ci].id;
      if (pavs[pl.pav].dens <= 0.0) {
        continue;
      }
      const int n_off = rp.randrange(4);
      for (int i = 0; i < n_off && !error; i++) {
        off_tram(k, pl.doors[rp.randrange(int(pl.doors.size()))], tt);
      }
    }
  }

  void peds_init()
  {
    on_zebra.assign(on_zebra.size(), 0);
    if (types.empty()) {
      return;
    }
    for (int k = 0; k < int(plats.size()); k++) {
      Platform &pl = plats[k];
      pl.n_along = std::max(1, int((pl.s1 - pl.s0 - 4.0) / 1.6));
      pl.n_across = std::max(1, int((pl.lat_out - pl.lat_in - 1.2) / 0.9));
      pl.taken.assign(pl.n_along * pl.n_across, 0);
      if (pavs[pl.pav].dens <= 0.0) {
        continue;
      }
      const int n = 1 + rp.randrange(3);
      for (int i = 0; i < n; i++) {
        const int spot = take_spot(pl);
        if (spot < 0) {
          break;
        }
        const int pi = new_ped({0, pl.pav}, pl.xs, 1, -30.0);
        Ped &p = peds[pi];
        p.plat = k;
        p.spot = spot;
        wait_at_spot(p, -30.0 + rp.uniform(0.0, 20.0));
        ped_alive.push_back(pi);
      }
    }
    for (int wi = 0; wi < int(pavs.size()); wi++) {
      const Pavement &w = pavs[wi];
      if (w.dens <= 0) {
        continue;
      }
      const int n = int(std::nearbyint((w.b - w.a) * w.dens));
      for (int i = 0; i < n && !error; i++) {
        const double s = rp.uniform(w.a, w.b);
        const int d = rp.choice(2) == 0 ? 1 : -1;
        ped_alive.push_back(new_ped({0, wi}, s, d, -30.0));
      }
      for (int e = 0; e < 2; e++) {
        const int ej = e == 0 ? w.end_a_j : w.end_b_j;
        if (ej < 0 && !w.cyclic) {
          arrive.push_back({double(wi), double(e), rp.expovariate(w.dens * 1.3 / 2.0) - 30.0});
        }
      }
    }
    for (int li = 0; li < int(wlines.size()); li++) {
      const WLine &wl = wlines[li];
      if (wl.dens <= 0) {
        continue;
      }
      const double L = lines[wl.line].length;
      const int n = int(std::nearbyint(L * wl.dens));
      for (int i = 0; i < n && !error; i++) {
        const double s = rp.uniform(0.0, L);
        const int d = line_dir(wl);
        ped_alive.push_back(new_ped({1, li}, s, d, -30.0));
      }
      for (int e = 0; e < 2; e++) {
        const auto &links = e == 0 ? wl.links_a : wl.links_b;
        if (!wl.cyclic && links.empty() && enters(wl, e == 1)) {
          line_arrive.push_back({double(li), double(e), rp.expovariate(wl.dens * 1.3 / 2.0) - 30.0});
        }
      }
    }
  }

  /* -- Signals and zebras. */

  char walk_light(const Xref &x, double tt) const
  {
    if (x.kind == XREF_LINE) {
      if (!x.has_light) {
        return 'G';
      }
      char car, w;
      light_state(x.cycle, x.lwalk, x.loffset, tt, car, w);
      return w;
    }
    if (x.kind == XREF_CROSSING) {
      return x.signals ? crossing_walk(x.green, x.walk, x.offset, tt) : 'G';
    }
    const Junction &J = juncs[x.junction];
    int n_groups = 0;
    for (int g : J.group_of) {
      n_groups = std::max(n_groups, g + 1);
    }
    return arm_walk(J, n_groups, J.group_of[x.arm], tt);
  }

  double time_left(const Xref &x, double tt) const
  {
    for (int k = 1; k < 120; k++) {
      if (walk_light(x, tt + 0.5 * k) != 'G') {
        return 0.5 * (k - 1);
      }
    }
    return 60.0;
  }

  /** A zebra without lights: no car on it or too close to stop. */
  bool zebra_clear(int road, double s_at, double half) const
  {
    for (int ci : alive) {
      const Car &c = cars[ci];
      const Track &tr = tracks[c.track];
      if (!tr.lane || tr.road != road) {
        continue;
      }
      const double sr = tr.d > 0 ? tr.a + c.s : tr.b - c.s;
      const double d_ = (s_at - sr) * tr.d - c.L / 2 - half;
      if (-(c.L + 2 * half + 0.5) < d_ && d_ <= 0.0) {
        return false;
      }
      if (0.0 < d_ && d_ < c.v * c.v / (2 * 3.0) + 2.0 && c.v > 0.5) {
        return false;
      }
    }
    return true;
  }

  bool may_cross(const Ped &p, double tt) const
  {
    const Xref &x = xrefs[p.xref];
    const double across = p.wait + 2 < int(p.acc.size()) ? p.acc[p.wait + 2] - p.acc[p.wait] : 8.0;
    if (x.kind == XREF_LINE && !x.has_light) {
      return zebra_clear(x.road, x.s_road, x.zh);
    }
    if (x.kind == XREF_CROSSING && !x.signals) {
      return zebra_clear(x.road, x.s, K.ZEBRA / 2);
    }
    if (walk_light(x, tt) != 'G') {
      return false;
    }
    if (x.kind == XREF_JUNCTION) {
      for (int ci : alive) {
        const Car &c = cars[ci];
        const Track &tr = tracks[c.track];
        if (!tr.lane && tr.junction == x.junction && tracks[tr.exit].start_arm == x.arm &&
            tr.length - (c.s + c.L / 2) < 4.0)
        {
          return false; /* A car about to turn in over the crossing. */
        }
        if (tr.lane && tr.start_kind == END_JUNCTION && tr.start_j == x.junction &&
            tr.start_arm == x.arm && c.s - c.L / 2 < K.ZEBRA + 0.5)
        {
          return false; /* One just driving out over it. */
        }
        if (tr.lane && tr.end_kind == END_JUNCTION && tr.end_j == x.junction && tr.end_arm == x.arm &&
            c.s + c.L / 2 > tr.length - K.ZEBRA - 0.5)
        {
          return false; /* One going in over it. */
        }
      }
    }
    return time_left(x, tt) + K.PED_CLEAR >= across / std::max(0.5, p.v);
  }

  /* -- Moving. */

  int take_slot(int key, int side, int limit)
  {
    std::set<int> &taken = queue[{key, side}];
    int idx = 0;
    while (idx < limit - 1 && taken.count(idx)) {
      idx++;
    }
    taken.insert(idx);
    return idx;
  }

  /** A stable small offset for a waiting place, so people don't stand in a strict grid. */
  static double slot_jitter(int key, int idx, int axis)
  {
    double x = std::sin(double(key) * 12.9898 + double(idx) * 78.233 + double(axis) * 37.719) * 43758.5453;
    x -= std::floor(x);
    return (x - 0.5) * 0.3;
  }

  void start_crossing(Ped &p, double s_c, int xi)
  {
    const Pavement &w = pavs[p.walk.index];
    const WalkRef o{0, w.other};
    const Pavement &ow = pavs[w.other];
    const int key = xrefs[xi].key;
    const int idx = take_slot(key, w.side, 64);
    const int row = idx / 3, j = idx % 3;
    /* Room to stand: about 0.9 m apart, a little off a grid. */
    const double off = -w.side * (0.3 + 0.9 * j + slot_jitter(key, idx, 0)) + rp.uniform(-0.05, 0.05);
    const double sk = s_c + off;
    const double su = 0.35 + 0.85 * row + std::abs(slot_jitter(key, idx, 1));
    const V3 cur = pav_point(w, p.s, p.u);
    const V3 kerb = pav_point(w, sk, su);
    p.has_slot = true;
    p.slot_key = key;
    p.slot_side = w.side;
    p.slot_idx = idx;
    p.slot_s = sk;
    p.slot_u = su;
    const V3 edge = pav_point(w, sk, -0.15);
    const V3 edge2 = pav_point(ow, sk, -0.15);
    const V3 kerb2 = pav_point(ow, sk, 0.3);
    const int d2 = rp.random() < 0.7 ? p.dir : -p.dir;
    const double u2 = keep_right(o, d2);
    const double s2 = sk + d2 * 1.5;
    const V3 exitp = pav_point(ow, s2, u2);
    const V3 back = pav_point(ow, sk, std::min(std::max(u2, 1.5), std::max(0.4, ow.pw - 0.45)));
    const double u_app = std::min(std::max(1.4, su + 0.6), std::max(0.4, w.pw - 0.45));
    std::vector<V3> pts{cur};
    int n_app = 0;
    if (u_app > su + 0.3) {
      pts.push_back(pav_point(w, p.s, u_app));
      pts.push_back(pav_point(w, sk, u_app));
      n_app = 2;
    }
    for (const V3 &q : {kerb, edge, edge2, kerb2, back, exitp}) {
      pts.push_back(q);
    }
    set_path(p, std::move(pts));
    p.ps = 0.0;
    p.wait = 1 + n_app;
    p.xref = xi;
    p.then_walk = o;
    p.then_s = s2;
    p.then_d = d2;
    p.then_u = u2;
    V3 f = edge2 - edge;
    const double l = f.length();
    p.face = l > 0 ? f * (1.0 / l) : f;
    p.has_face = true;
    wanting[key]++;
  }

  static bool meet(const V3 &p, const V3 &dp, const V3 &q, const V3 &dq, V3 &r)
  {
    const double den = dp.x * dq.y - dp.y * dq.x;
    if (std::abs(den) < 1e-6) {
      return false;
    }
    const V3 w = q - p;
    const double a = (w.x * dq.y - w.y * dq.x) / den;
    r = p + dp * a;
    return true;
  }

  std::vector<V3> corner(
      const Junction &J, int arm_a, char side_a, int arm_b, char side_b, double u_a, double u_b,
      const V3 &p0, const V3 &p1) const
  {
    auto kerb_line = [&](int arm, char side, double u, V3 &p, V3 &d) {
      const V3 ua = J.arm_u[arm];
      const V3 right{ua.y, -ua.x, 0.0};
      const double h = J.arm_half[arm] + u;
      p = J.arm_p[arm] + (side == 'R' ? right * h : right * -h);
      d = ua * -1.0;
    };
    if (J.ring && !J.ring_corners.empty()) {
      /* Round a roundabout: along its outer kerb, out on the pavement. */
      const int n = int(J.arm_u.size());
      int ci = -1;
      bool rev = false;
      if (side_a == 'L' && arm_b == (arm_a + 1) % n) {
        ci = arm_a;
      }
      else if (side_a == 'R' && arm_a == (arm_b + 1) % n) {
        ci = arm_b;
        rev = true;
      }
      if (ci >= 0 && ci < int(J.ring_corners.size()) && J.ring_corners[ci].size() >= 2) {
        const std::vector<V3> &k = J.ring_corners[ci];
        const size_t m = k.size();
        std::vector<V3> off(m);
        for (size_t i = 0; i < m; i++) {
          /* Out from the kerb: to the right of the way it runs (anticlockwise, road on the left). */
          const V3 d = k[std::min(m - 1, i + 1)] - k[i == 0 ? 0 : i - 1];
          const double l = std::sqrt(d.x * d.x + d.y * d.y);
          off[i] = l > 1e-9 ? V3{d.y / l, -d.x / l, 0.0} : V3{0, 0, 0};
        }
        std::vector<V3> out{p0};
        for (size_t i = 1; i + 1 < m; i++) {
          const size_t idx = rev ? m - 1 - i : i;
          const double f = double(i) / double(m - 1);
          const double u = u_a + (u_b - u_a) * f;
          V3 q = k[idx] + off[idx] * u;
          q.z = p0.z + (p1.z - p0.z) * f;
          out.push_back(q);
        }
        out.push_back(p1);
        return out;
      }
    }
    V3 pa, da, pb, db, c;
    kerb_line(arm_a, side_a, u_a, pa, da);
    kerb_line(arm_b, side_b, u_b, pb, db);
    if (!meet(pa, da, pb, db, c) || (c - J.at).length() > 3 * J.R) {
      c = (p0 + p1) * 0.5;
    }
    c = {c.x, c.y, (p0.z + p1.z) / 2};
    std::vector<V3> out;
    for (int i = 0; i <= 10; i++) {
      const double f = i / 10.0;
      out.push_back(p0 * ((1 - f) * (1 - f)) + c * (2 * f * (1 - f)) + p1 * (f * f));
    }
    return out;
  }

  void start_corner(Ped &p, int j, int arm, char armside)
  {
    const Junction &J = juncs[j];
    const int n = int(J.arm_u.size());
    int nb;
    char nside;
    if (armside == 'L') {
      nb = (arm + 1) % n;
      nside = 'R';
    }
    else {
      nb = ((arm - 1) % n + n) % n;
      nside = 'L';
    }
    int target = -1;
    for (const auto &e : ends) {
      if (e[0] == j && e[1] == nb && e[2] == nside) {
        target = e[3];
      }
    }
    if (target < 0 || nb == arm) {
      p.dir = -p.dir; /* Nowhere to go: turn back. */
      return;
    }
    const int w2 = target / 2;
    const bool end_b = target % 2 == 1;
    const Pavement &W2 = pavs[w2];
    const double u2 = std::min(std::max(0.35, p.u), std::max(0.4, W2.pw - 0.45));
    const double s2 = end_b ? W2.b : W2.a;
    const int d2 = end_b ? -1 : 1;
    const V3 p0 = pav_point(pavs[p.walk.index], p.s, p.u);
    const V3 p1 = pav_point(W2, s2, u2);
    set_path(p, corner(J, arm, armside, nb, nside, p.u, u2, p0, p1));
    p.ps = 0.0;
    p.wait = -1;
    p.xref = -1;
    p.then_walk = {0, w2};
    p.then_s = s2;
    p.then_d = d2;
    p.then_u = u2;
    p.ut = keep_right({0, w2}, d2);
  }

  struct Ent {
    double s, u, v;
    int dir;
    int ped; /* -1: someone waiting (obstacle). */
  };

  void give_way(const std::vector<int> &lst, const std::vector<std::pair<double, double>> &obstacles, double dt)
  {
    std::vector<Ent> ents;
    for (int qi : lst) {
      const Ped &q = peds[qi];
      ents.push_back({q.s, q.u, q.v, q.dir, qi});
    }
    for (const auto &[s_, u_] : obstacles) {
      ents.push_back({s_, u_, 0.0, 0, -1});
    }
    for (int pi : lst) {
      Ped &p = peds[pi];
      double lo, hi;
      u_range(p.walk, lo, hi);
      const Ent *blocker = nullptr;
      double bd = 9.0;
      for (const Ent &e : ents) {
        if (e.ped == pi) {
          continue;
        }
        const double ds = (e.s - p.s) * p.dir;
        const double look = e.dir == p.dir ? 2.0 : 3.2;
        if (0.0 < ds && ds < look && std::abs(e.u - p.u) < 0.6 && ds < bd) {
          if (e.dir == p.dir && e.v >= p.vb - 0.02) {
            continue; /* Going the same way, as fast: no matter. */
          }
          blocker = &e;
          bd = ds;
        }
      }
      p.v = p.vb;
      if (blocker != nullptr) {
        const Ent q = *blocker;
        const double right = right_sign(p.walk, p.dir);
        bool moved = false;
        for (double side : {right, -right}) {
          const double u2 = q.u + side * 0.7;
          if (lo <= u2 && u2 <= hi) {
            bool busy = false;
            for (const Ent &e : ents) {
              if (e.ped != pi && e.ped != q.ped && std::abs(e.s - p.s) < 2.5 && std::abs(e.u - u2) < 0.5) {
                busy = true;
                break;
              }
            }
            if (!busy) {
              p.ut = u2;
              moved = true;
              break;
            }
          }
        }
        if (!moved) {
          p.v = q.dir == p.dir ? std::min(p.vb, q.v) : 0.4; /* Behind them, or squeeze past. */
        }
      }
      else if (hi - lo >= 0.9) {
        double b0, b1;
        band(p.walk, p.dir, b0, b1);
        if (!(b0 <= p.ut && p.ut <= b1)) {
          const double u2 = std::min(std::max(p.ut, b0), b1);
          bool busy = false;
          for (const Ent &e : ents) {
            if (e.ped != pi && std::abs(e.s - p.s) < 2.5 && std::abs(e.u - u2) < 0.5) {
              busy = true;
              break;
            }
          }
          if (!busy) {
            p.ut = u2; /* Back to their own side. */
          }
        }
      }
      const double step = 1.0 * dt;
      p.u += std::max(-step, std::min(step, p.ut - p.u));
    }
  }

  void start_line_crossing(Ped &p, int xi)
  {
    /* A copy: #junction_xref below can grow #xrefs, which would leave a reference dangling. */
    const Xref cx = xrefs[xi];
    const WLine &wl = wlines[p.walk.index];
    const int d = p.dir;
    const double entry = d > 0 ? cx.in : cx.out;
    const double leave = d > 0 ? cx.out : cx.in;
    const double sp = std::max(0.95, cx.has_light ? cx.spacing : 0.8); /* Room to stand. */
    double lo, hi;
    u_range(p.walk, lo, hi);
    const int ncol = std::max(1, int((hi - lo) / sp) + 1);
    std::vector<double> cols;
    if (ncol > 1) {
      for (int i = 0; i < ncol; i++) {
        cols.push_back(lo + (hi - lo) * (i + 0.5) / ncol);
      }
    }
    else {
      cols.push_back((lo + hi) / 2);
    }
    std::stable_sort(cols.begin(), cols.end(), [d](double a, double b) { return a * d < b * d; });
    const int idx = take_slot(cx.key, d, 256);
    const int row = idx / int(cols.size()), j = idx % int(cols.size());
    const double u = std::min(hi, std::max(lo, cols[j] + slot_jitter(cx.key, idx, 0)));
    const double s_slot = entry - d * (0.4 + row * sp + std::abs(slot_jitter(cx.key, idx, 1)));
    p.has_slot = true;
    p.slot_key = cx.key;
    p.slot_side = d;
    p.slot_idx = idx;
    p.slot_s = s_slot;
    p.slot_u = u;
    std::vector<V3> pts{line_point(wl, p.s, p.u),
                        line_point(wl, s_slot, u),
                        line_point(wl, entry, u),
                        line_point(wl, leave, u),
                        line_point(wl, leave + d * 0.6, u),
                        line_point(wl, leave + d * 1.6, u)};
    set_path(p, std::move(pts));
    p.ps = 0.0;
    p.wait = 1;
    /* On a junction's own zebra the junction's lights decide. */
    p.xref = xi;
    if (cx.jx_junction >= 0) {
      p.xref = junction_xref(cx.jx_junction, cx.jx_arm, cx.key);
    }
    p.then_walk = p.walk;
    p.then_s = leave + d * 1.6;
    p.then_d = d;
    p.then_u = u;
    V3 pp, tt, nn;
    lines[wl.line].at(entry, pp, tt, nn);
    p.face = tt * double(d);
    p.has_face = true;
    wanting[cx.key]++;
  }

  std::map<std::pair<int, int>, int> jxrefs;
  int junction_xref(int j, int arm, int key)
  {
    auto it = jxrefs.find({j, arm});
    if (it != jxrefs.end()) {
      return it->second;
    }
    Xref x;
    x.kind = XREF_JUNCTION;
    x.junction = j;
    x.arm = arm;
    x.key = key;
    xrefs.push_back(x);
    jxrefs[{j, arm}] = int(xrefs.size()) - 1;
    return int(xrefs.size()) - 1;
  }

  void step_line(Ped &p, double dt)
  {
    const WLine &wl = wlines[p.walk.index];
    const double L = lines[wl.line].length;
    const double s_old = p.s;
    p.s += p.dir * p.v * dt;
    p.walked += p.v * dt;
    for (int xi : wl.crossings) {
      const Xref &cx = xrefs[xi];
      const double entry = p.dir > 0 ? cx.in : cx.out;
      const double ahead = (entry - s_old) * p.dir;
      if (0.0 < ahead && ahead <= 4.0 + p.v * dt && p.xref < 0) {
        p.s = s_old;
        start_line_crossing(p, xi);
        return;
      }
    }
    if (wl.cyclic) {
      p.s = pymod(p.s, L);
      return;
    }
    if (0.0 <= p.s && p.s <= L) {
      return;
    }
    const bool end_b = !(p.s < 0.0);
    const auto &links = end_b ? wl.links_b : wl.links_a;
    if (links.empty()) {
      if (p.s < -1.0 || p.s > L + 1.0) {
        p.gone = true;
      }
      return;
    }
    std::vector<WLink> ahead;
    for (const WLink &k : links) {
      if (k.other != p.walk.index) {
        ahead.push_back(k);
      }
    }
    const std::vector<WLink> &from = ahead.empty() ? links : ahead;
    WLink k = from[rp.choice(int(from.size()))];
    const WLine &o = wlines[k.other];
    if (o.direction == 1) {
      k.dd = 1;
    }
    else if (o.direction == -1) {
      k.dd = -1;
    }
    double lo, hi;
    u_range({1, k.other}, lo, hi);
    const double u2 = std::min(std::max(p.u, lo), hi);
    const V3 p0 = line_point(wl, std::min(std::max(p.s, 0.0), L), p.u);
    const V3 p1 = line_point(o, k.s + k.dd * 0.8, u2);
    set_path(p, {p0, p1});
    p.ps = 0.0;
    p.wait = -1;
    p.xref = -1;
    p.then_walk = {1, k.other};
    p.then_s = k.s + k.dd * 0.8;
    p.then_d = k.dd;
    p.then_u = u2;
    p.ut = keep_right({1, k.other}, k.dd);
  }

  void ped_step(double tt, double dt)
  {
    platforms_step(tt);
    for (auto &ar : arrive) {
      if (tt >= ar[2]) {
        const int wi = int(ar[0]);
        const bool end_b = ar[1] > 0.5;
        const Pavement &w = pavs[wi];
        ped_alive.push_back(new_ped({0, wi}, end_b ? w.b + 0.5 : w.a - 0.5, end_b ? -1 : 1, tt));
        ar[2] = tt + std::max(0.8, rp.expovariate(w.dens * 1.3 / 2.0));
      }
    }
    for (auto &ar : line_arrive) {
      if (tt >= ar[2]) {
        const int li = int(ar[0]);
        const bool end_b = ar[1] > 0.5;
        const WLine &wl = wlines[li];
        const double L = lines[wl.line].length;
        ped_alive.push_back(new_ped({1, li}, end_b ? L + 0.5 : -0.5, end_b ? -1 : 1, tt));
        ar[2] = tt + std::max(0.8, rp.expovariate(wl.dens * 1.3 / 2.0));
      }
    }
    /* Give way on each pavement, in the order the pavements first come up. */
    std::vector<WalkRef> order;
    std::map<std::pair<int, int>, std::vector<int>> on_walk;
    std::map<std::pair<int, int>, std::vector<std::pair<double, double>>> waiting;
    for (int pi : ped_alive) {
      const Ped &p = peds[pi];
      const std::pair<int, int> wk{p.walk.kind, p.walk.index};
      if (!p.has_path) {
        if (!on_walk.count(wk)) {
          order.push_back(p.walk);
        }
        on_walk[wk].push_back(pi);
      }
      else if (p.xref >= 0 && !p.on_road && p.has_slot) {
        waiting[wk].emplace_back(p.slot_s, p.slot_u);
      }
    }
    for (const WalkRef &w : order) {
      const std::pair<int, int> wk{w.kind, w.index};
      give_way(on_walk[wk], waiting[wk], dt);
    }
    for (size_t n = 0; n < ped_alive.size() && !error; n++) {
      Ped &p = peds[ped_alive[n]];
      if (!p.has_path && p.walk.kind == 1) {
        step_line(p, dt);
        continue;
      }
      if (!p.has_path) {
        const Pavement &w = pavs[p.walk.index];
        const double s_old = p.s;
        p.s += p.dir * p.v * dt;
        p.walked += p.v * dt;
        for (const auto &[s_c, xi] : w.crossings) {
          if ((s_old - s_c) * (p.s - s_c) <= 0.0 && s_old != s_c) {
            if (rp.random() < w.cross) {
              p.s = s_old;
              start_crossing(p, s_c, xi);
              for (int k = 0; k < int(plats.size()); k++) {
                if (plats[k].pav == p.walk.index && plats[k].xref == xi && rp.random() < 0.4) {
                  to_platform(p, k);
                  break;
                }
              }
              break;
            }
          }
        }
        if (p.has_path) {
          continue;
        }
        if (w.cyclic) {
          p.s = pymod(p.s, lines[w.line].length);
        }
        else if (p.s < w.a || p.s > w.b) {
          const bool at_b = !(p.s < w.a);
          const int j = at_b ? w.end_b_j : w.end_a_j;
          const int arm = at_b ? w.end_b_arm : w.end_a_arm;
          if (j < 0) {
            if (p.s < w.a - 1.0 || p.s > w.b + 1.0) {
              p.gone = true;
            }
            continue;
          }
          p.s = std::min(std::max(p.s, w.a), w.b);
          const char armside = w.side == juncs[j].arm_side[arm] ? 'L' : 'R';
          start_corner(p, j, arm, armside);
        }
        continue;
      }
      if (p.pstate == PL_WAITING) {
        Platform &pl = plats[p.plat];
        if (tram_at(pl, tt) < 0) {
          continue;
        }
        /* The tram is in: to the nearest door. */
        const V3 at = p.pts.back();
        V3 lp, t_, n;
        lines[pl.line].at(pl.s0, lp, t_, n);
        const double s_at = pl.s0 + (at - lp).dot(t_);
        double best = pl.doors[0];
        for (double ds : pl.doors) {
          if (std::abs(ds - s_at) < std::abs(best - s_at)) {
            best = ds;
          }
        }
        pl.taken[p.spot] = 0;
        set_path(p, {at, plat_point(pl, best + rp.uniform(-0.4, 0.4), pl.lat_in + 0.3)});
        p.ps = 0.0;
        p.pstate = PL_BOARDING;
        p.standing = false;
        p.has_face = false;
        continue;
      }
      /* On a path (crossing or corner). */
      if (p.wait >= 0 && p.ps >= p.acc[p.wait] - 0.02 && p.xref >= 0 && !p.on_road) {
        if (!may_cross(p, tt)) {
          if (!p.standing) {
            p.standing = true;
            p.t_stand = tt;
          }
          continue;
        }
        p.standing = false;
        p.on_road = true;
        const int key = xrefs[p.xref].key;
        wanting[key] = std::max(0, wanting[key] - 1);
        on_zebra[key]++;
        if (p.has_slot) {
          queue[{p.slot_key, p.slot_side}].erase(p.slot_idx);
          p.has_slot = false;
        }
      }
      const double v = p.xref >= 0 ? 1.3 : p.v; /* Everyone crosses at the same pace. */
      double k = 1.0;
      if (p.wait >= 0 && !p.on_road && p.xref >= 0) {
        const double rest = p.acc[p.wait] - p.ps;
        if (0.0 < rest && rest < K.APPROACH) {
          const PedType &ty = types[p.typ];
          const double goal = stop_goal(p.walked, rest, ty.prog.back(), ty.together);
          k = std::min(1.3, std::max(0.7, (goal - p.walked) / rest));
          p.goal = true;
        }
      }
      p.ps += v * dt;
      p.walked += v * dt * k;
      if (p.goal && p.wait >= 0 && p.ps >= p.acc[p.wait] - 0.02) {
        const PedType &ty = types[p.typ]; /* Arrived: in step to stand from here. */
        p.walked = stop_goal(p.walked, 0.0, ty.prog.back(), ty.together);
        p.goal = false;
      }
      if (p.on_road && p.wait >= 0 && p.ps >= p.acc[p.road_end >= 0 ? p.road_end : p.wait + 3]) {
        p.on_road = false;
        p.wait = -1; /* Across: no more waiting on this path. */
        const int key = xrefs[p.xref].key;
        on_zebra[key] = std::max(0, on_zebra[key] - 1);
        p.standing = false;
      }
      if (p.ps >= p.acc.back() && p.pstate == PL_TO_SPOT) {
        wait_at_spot(p, tt);
        continue;
      }
      if (p.ps >= p.acc.back() && p.pstate == PL_BOARDING) {
        if (tram_at(plats[p.plat], tt) >= 0) {
          p.gone = true; /* On the tram. */
        }
        else {
          p.spot = take_spot(plats[p.plat]); /* Missed it: wait for the next. */
          if (p.spot < 0) {
            p.gone = true;
          }
          else {
            wait_at_spot(p, tt);
          }
        }
        continue;
      }
      if (p.ps >= p.acc.back()) {
        p.pstate = PL_NONE;
        p.plat = -1;
        p.road_end = -1;
        p.walk = p.then_walk;
        p.s = p.then_s;
        p.dir = p.then_d;
        p.u = p.then_u;
        if (p.xref >= 0) {
          p.ut = p.then_u;
        }
        p.has_path = false;
        p.xref = -1;
        p.wait = -1;
        p.has_face = false;
      }
    }
    separate(tt, dt);
    std::vector<int> keep;
    for (int pi : ped_alive) {
      if (peds[pi].gone) {
        ped_done.push_back(pi);
      }
      else {
        keep.push_back(pi);
      }
    }
    ped_alive = keep;
  }

  /** Where someone is and which way they walk (before their sideways step). */
  void ped_place(const Ped &p, V3 &pos, V3 &head) const
  {
    if (!p.has_path) {
      pos = point(p.walk, p.s, p.u);
      V3 pp, t_, nn;
      line_of(p.walk).at(p.s, pp, t_, nn);
      head = t_ * double(p.dir);
    }
    else {
      along(p, p.ps, pos, head);
    }
  }

  /** People step sideways round whoever is in their way (walking or standing): face to face both
   * keep right, otherwise they move away from the other's side; then they ease back. Works on top
   * of the lanes people keep on the pavements, also on crossings, corners and among waiting people. */
  void separate(double tt, double dt)
  {
    const size_t n = ped_alive.size();
    std::vector<double> px(n), py(n), hx(n), hy(n);
    for (size_t i = 0; i < n; i++) {
      const Ped &p = peds[ped_alive[i]];
      V3 pos, head;
      ped_place(p, pos, head);
      double l = std::sqrt(head.x * head.x + head.y * head.y);
      if (l < 1e-9) {
        head = {1, 0, 0};
        l = 1;
      }
      hx[i] = head.x / l;
      hy[i] = head.y / l;
      px[i] = pos.x + hy[i] * p.side; /* Right of the way they walk: (hy, -hx). */
      py[i] = pos.y - hx[i] * p.side;
    }
    const double cell = 2.0;
    auto key = [&](double x, double y) {
      return (int64_t(std::floor(x / cell)) << 32) ^ (int64_t(std::floor(y / cell)) & 0xFFFFFFFF);
    };
    std::unordered_map<int64_t, std::vector<int>> grid;
    for (size_t i = 0; i < n; i++) {
      grid[key(px[i], py[i])].push_back(int(i));
    }
    const double reach = 1.8, room = 0.7, most = 0.75;
    /* The last few steps to a waiting place: back onto it while still walking, as they stay where
     * they stop. */
    std::vector<char> arr(n, 0);
    for (size_t i = 0; i < n; i++) {
      const Ped &p = peds[ped_alive[i]];
      arr[i] = p.has_path && p.xref >= 0 && !p.on_road && p.wait >= 0 && p.acc[p.wait] - p.ps < 3.0 &&
               !may_cross(p, tt); /* Will have to stop and wait. */
    }
    for (size_t i = 0; i < n; i++) {
      Ped &p = peds[ped_alive[i]];
      if (p.standing) {
        continue; /* Standing still: stay put (sliding back onto their place would skate the feet). */
      }
      double push = 0.0;
      bool hit = false;
      const bool arriving = arr[i];
      const double rx = hy[i], ry = -hx[i];
      for (int dx = -1; dx <= 1; dx++) {
        for (int dy = -1; dy <= 1; dy++) {
          auto it = grid.find(key(px[i] + dx * cell, py[i] + dy * cell));
          if (it == grid.end()) {
            continue;
          }
          for (int j : it->second) {
            if (size_t(j) == i) {
              continue;
            }
            const Ped &q = peds[ped_alive[j]];
            const double ddx = px[j] - px[i], ddy = py[j] - py[i];
            if (arriving) {
              continue; /* Waiting places are spaced already: head for their own. */
            }
            const double ahead = ddx * hx[i] + ddy * hy[i];
            const double lat = ddx * rx + ddy * ry;
            if (ahead < -0.15 || ahead > reach || std::abs(lat) > room) {
              continue;
            }
            const double facing = hx[i] * hx[j] + hy[i] * hy[j];
            if (!q.standing && facing > 0.7 && ahead > 0.5) {
              continue; /* Walking the same way in front: just follow. */
            }
            double want;
            if (!q.standing && facing < -0.3) {
              want = room - lat; /* Face to face: keep right. */
            }
            else {
              want = lat > 0.0 ? -(room - lat) : (room + lat); /* Away from their side. */
            }
            want *= 1.0 - 0.5 * std::max(0.0, ahead) / reach;
            if (!hit || std::abs(want) > std::abs(push)) {
              push = want;
            }
            hit = true;
          }
        }
      }
      double lo_s = -most, hi_s = most;
      if (!p.has_path) {
        /* On a pavement or walk line: stay within its width (not off the kerb). */
        double lo, hi;
        u_range(p.walk, lo, hi);
        const double rs = right_sign(p.walk, p.dir);
        const double a = (lo - p.u) * rs, b = (hi - p.u) * rs;
        lo_s = std::max(lo_s, std::min(a, b));
        hi_s = std::min(hi_s, std::max(a, b));
      }
      else if (p.xref < 0) {
        lo_s = -0.35; /* Round a corner: little room towards the road. */
        hi_s = 0.35;
      }
      if (lo_s > hi_s) {
        lo_s = hi_s = 0.0;
      }
      p.side_t = hit ? std::clamp(p.side + push, lo_s, hi_s) : std::clamp(0.0, lo_s, hi_s);
      /* Sideways no faster than about 3/4 of their walking pace (a step aside, not a crab walk);
       * drifting back to their line slower still. */
      const double rate = std::min(hit || arriving ? 1.0 : 0.4, std::max(0.05, 0.75 * std::abs(p.v))) * dt;
      p.side += std::clamp(p.side_t - p.side, -rate, rate);
    }
  }

  void ped_record(double frame, double tt)
  {
    for (int pi : ped_alive) {
      Ped &p = peds[pi];
      const PedType &ty = types[p.typ];
      V3 pos, head;
      if (!p.has_path) {
        pos = point(p.walk, p.s, p.u);
        V3 pp, t_, nn;
        line_of(p.walk).at(p.s, pp, t_, nn);
        head = t_ * double(p.dir);
      }
      else {
        along(p, p.ps, pos, head);
      }
      if (p.side != 0.0) {
        const double l = std::sqrt(head.x * head.x + head.y * head.y);
        if (l > 1e-9) {
          pos.x += head.y / l * p.side;
          pos.y -= head.x / l * p.side;
        }
      }
      int fi, mode;
      if (p.standing) {
        if (p.has_face) {
          head = p.face;
        }
        if (ty.idle && ty.idle_n > 1) {
          int k = int((tt - p.t_stand) * ped_fps / ty.idle_step);
          const int per = 2 * (ty.idle_n - 1);
          k = ((k % per) + per) % per;
          fi = k < ty.idle_n ? k : per - k;
        }
        else {
          fi = 0;
        }
        mode = 1;
      }
      else {
        const double x = pymod(p.walked, ty.prog.back());
        fi = std::min(ty.n - 1, std::max(0, bisect_right(ty.prog, x) - 1));
        mode = 0;
      }
      /* Turn the body towards where they really go: along the way plus the sidestep. */
      double want = 0.0;
      const double dtr = tt - p.t_rec;
      if (!p.standing && dtr > 1e-6 && dtr < 1.0) {
        const double fwd = (p.walked - p.walked_rec) / dtr;
        const double lat = (p.side - p.side_rec) / dtr;
        if (fwd > 0.2) {
          want = std::clamp(std::atan2(lat, fwd), -0.65, 0.65);
        }
      }
      p.turn += (want - p.turn) * 0.3;
      p.side_rec = p.side;
      p.walked_rec = p.walked;
      p.t_rec = tt;
      /* The side step is to the right of the way they walk: stepping right turns them clockwise. */
      const double yaw = std::atan2(head.y, head.x) - (p.standing ? 0.0 : p.turn) -
                         1.57079632679489661923;
      const int state = !p.has_path ? 0 : (p.xref >= 0 ? 1 : 2);
      const double gz = ground.at(pos.x, pos.y, pos.z);
      p.frames.push_back({frame, pos.x, pos.y, gz, yaw, double(mode), double(fi), double(state)});
    }
  }

  /* -- Run. */

  void run()
  {
    const int sub = 2;
    const double dt = 1.0 / fps / sub;
    const double t_end = (f1 - f0) / fps;
    std::vector<int> lanes, entries;
    for (int i = 0; i < int(tracks.size()); i++) {
      if (tracks[i].lane) {
        lanes.push_back(i);
        if (tracks[i].start_kind == END_OPEN) {
          entries.push_back(i);
        }
      }
    }
    measure_lanes();
    if (peds_on) {
      peds_init();
    }
    on.assign(tracks.size(), {});
    merging.assign(tracks.size(), {});
    ring_on.assign(juncs.size() * 2, {});
    for (int i = 0; i < int(tracks.size()); i++) {
      if (!tracks[i].lane) {
        merging[tracks[i].exit].push_back(i);
      }
    }

    /* The roads start with cars on them. */
    for (int tr : lanes) {
      const double flow = tracks[tr].flow;
      if (flow <= 0) {
        continue;
      }
      const double spacing = std::max(14.0, 0.5 * tracks[tr].vmax * 60.0 / flow);
      double s = uniform(2.0, spacing);
      while (s < tracks[tr].length - 8.0 && !error) {
        alive.push_back(new_car(tr, s, tracks[tr].vmax * 0.7));
        s += spacing * uniform(0.7, 1.3) / std::min(1.0, lane_scale(tracks[tr], s));
      }
    }
    /* Buses and trams: some already on their routes, then arriving at the open ends. */
    for (int pass = 0; pass < 2; pass++) {
     const int pkind = pass ? tram_kind : bus_kind;
     for (int tr : lanes) {
      const double bf = pass ? tracks[tr].tram_flow : tracks[tr].bus_flow;
      if (bf <= 0 || pkind < 0) {
        continue;
      }
      const double half = car_L[pkind] / 2;
      const double spacing = tracks[tr].vmax * 0.5 * 60.0 / bf;
      double s = uniform(half + 4.0, std::max(half + 5.0, spacing));
      while (s < tracks[tr].length - half - 3.0 && !error) {
        bool free = true;
        for (int oi : alive) {
          if (cars[oi].track == tr && std::abs(cars[oi].s - s) < half + cars[oi].L / 2 + 15.0) {
            free = false;
          }
        }
        for (const Stop &st : tracks[tr].stops) {
          if (st.ss - s > -10.0 && st.ss - s < 40.0) {
            free = false; /* Not just before a stop or a light: it would have to stop at once. */
          }
        }
        if (free) {
          alive.push_back(new_car(tr, s, tracks[tr].vmax * 0.6, pkind));
        }
        s += spacing * uniform(0.8, 1.2);
      }
     }
    }
    std::vector<double> bus_arrive(tracks.size(), 1e18), tram_arrive(tracks.size(), 1e18);
    for (int tr : entries) {
      if (tracks[tr].bus_flow > 0 && bus_kind >= 0) {
        bus_arrive[tr] = t + uniform(0.0, 60.0 / tracks[tr].bus_flow);
      }
      if (tracks[tr].tram_flow > 0 && tram_kind >= 0) {
        tram_arrive[tr] = t + uniform(0.0, 60.0 / tracks[tr].tram_flow);
      }
    }
    std::vector<double> arrive(tracks.size(), 0.0);
    std::vector<char> has_arrive(tracks.size(), 0);
    for (int tr : entries) {
      if (tracks[tr].flow > 0) {
        arrive[tr] = t + expovariate(tracks[tr].flow / 60.0);
        has_arrive[tr] = 1;
      }
    }

    const int nj = int(juncs.size());
    auto key = [&](int j, int arm) { return j * 64 + arm; };
    std::vector<std::vector<char>> inside(nj);
    /* Arms with a car that is past stopping: its front over the line, or too close to stop gently. */
    std::vector<std::vector<char>> committed(nj);
    std::vector<int> crossing(nj * 64), coming(nj * 64), far_in(nj * 64), far_wait(nj * 64);

    int step = 0;
    while (t <= t_end + 1e-9 && !error) {
      sort_tracks();
      /* Arrivals at open road ends. */
      for (int tr : entries) {
        for (int pass = 0; pass < 2; pass++) {
          double &when = pass ? tram_arrive[tr] : bus_arrive[tr];
          if (t < when) {
            continue;
          }
          const int pkind = pass ? tram_kind : bus_kind;
          int last = -1;
          for (int oi : on[tr]) {
            if (last < 0 || cars[oi].s < cars[last].s) {
              last = oi;
            }
          }
          const double half = car_L[pkind] / 2;
          if (last < 0 || cars[last].s - cars[last].L / 2 > 2.0 * half + 8.0 + cars[last].v) {
            const double v = last < 0 ? tracks[tr].vmax : std::min(tracks[tr].vmax, cars[last].v + 1.0);
            alive.push_back(new_car(tr, -half, v, pkind));
            when = t + 60.0 / (pass ? tracks[tr].tram_flow : tracks[tr].bus_flow) * uniform(0.85, 1.15);
          }
        }
        if (!has_arrive[tr] || t < arrive[tr]) {
          continue;
        }
        int last = -1;
        for (int oi : on[tr]) {
          if (last < 0 || cars[oi].s < cars[last].s) {
            last = oi;
          }
        }
        if (last < 0 || cars[last].s - cars[last].L / 2 > 12.0 + cars[last].v * 1.0) {
          const double v = last < 0 ? tracks[tr].vmax : std::min(tracks[tr].vmax, cars[last].v + 1.0);
          alive.push_back(new_car(tr, -2.5, v));
          arrive[tr] = t + std::max(1.5, expovariate(tracks[tr].flow / 60.0));
        }
      }
      sort_tracks();
      /* Which arms have cars in each junction. */
      for (auto &s_ : inside) {
        s_.clear();
      }
      for (auto &s_ : committed) {
        s_.clear();
      }
      std::fill(crossing.begin(), crossing.end(), 0);
      std::fill(coming.begin(), coming.end(), 0);
      std::fill(far_in.begin(), far_in.end(), 0);
      std::fill(far_wait.begin(), far_wait.end(), 0);
      for (int ci : alive) {
        const Car &c = cars[ci];
        const Track &tr = tracks[c.track];
        if (!tr.lane) {
          auto &in = inside[tr.junction];
          if (std::find(in.begin(), in.end(), char(tr.arm_in)) == in.end()) {
            in.push_back(char(tr.arm_in));
          }
          if (tr.yield_to < 0) {
            crossing[key(tr.junction, tr.arm_in)]++;
          }
          else if (tr.clear >= 0.0 ? c.s - c.L / 2 < tr.clear : c.s < 0.8 * tr.length) {
            far_in[key(tr.junction, tr.arm_in)]++;
          }
        }
        else if (tr.end_kind == END_JUNCTION) {
          const double rem = tr.length - (c.s + c.L / 2);
          if (c.next >= 0 && (rem < -0.3 || (c.v > 0.5 && rem < c.v * c.v / (2.0 * 3.0) + 0.5))) {
            auto &cm = committed[tr.end_j];
            if (std::find(cm.begin(), cm.end(), char(tr.end_arm)) == cm.end()) {
              cm.push_back(char(tr.end_arm));
            }
          }
          if (c.L > 8.0 && rem < -0.3 && c.next >= 0) {
            /* A long vehicle with its front already in the junction: it is in there. */
            const Track &nt = tracks[c.next];
            auto &in = inside[nt.junction];
            if (std::find(in.begin(), in.end(), char(nt.arm_in)) == in.end()) {
              in.push_back(char(nt.arm_in));
            }
            if (nt.yield_to < 0) {
              crossing[key(nt.junction, nt.arm_in)]++;
            }
          }
          bool starting = false; /* Waiting at the line, or in a queue that is pulling away. */
          if (c.v <= 1.0 && rem >= 2.0 && rem < 25.0) {
            double lg;
            const int ld = leader(ci, c.track, c.s, lg);
            starting = ld >= 0 && cars[ld].v > 1.0 && lg < 12.0;
          }
          if (c.next >= 0 && tracks[c.next].yield_to < 0 && rem < c.v * 6.0 + 10.0 &&
              (c.v > 1.0 || rem < 6.0 || starting) && c.a > -1.0)
          {
            coming[key(tr.end_j, tr.end_arm)]++;
          }
          if (c.next >= 0 && tracks[c.next].yield_to >= 0 && rem < 3.0) {
            far_wait[key(tr.end_j, tr.end_arm)]++;
          }
        }
      }
      for (int j = 0; j < nj; j++) {
        Junction &J = juncs[j];
        if (J.signals || J.holder < 0) {
          continue;
        }
        std::vector<int> near;
        J.tram_arm = -1;
        const auto &cm = committed[j];
        const bool nose_in = std::find(cm.begin(), cm.end(), char(J.holder)) != cm.end();
        for (int ci : alive) {
          const Car &c = cars[ci];
          const Track &tr = tracks[c.track];
          if (tr.lane && tr.end_kind == END_JUNCTION && tr.end_j == j &&
              tr.length - (c.s + c.L / 2) < 6.0)
          {
            if (std::find(near.begin(), near.end(), tr.end_arm) == near.end()) {
              near.push_back(tr.end_arm);
            }
            if (c.kind == tram_kind && tram_kind >= 0) {
              J.tram_arm = tr.end_arm;
            }
          }
        }
        const auto &in = inside[j];
        const bool holder_near = std::find(near.begin(), near.end(), J.holder) != near.end();
        const bool others = int(near.size()) > (holder_near ? 1 : 0);
        J.others_waiting = others || (J.tram_arm >= 0 && J.tram_arm != J.holder);
        if (!nose_in && std::find(in.begin(), in.end(), char(J.holder)) == in.end()) {
          if (!holder_near || (others && t - J.since > 8.0)) {
            if (holder_near) {
              J.banned = J.holder;
              J.ban_until = t + 4.0;
            }
            J.holder = -1;
          }
        }
      }
      std::vector<int> changing;
      for (int ci : alive) {
        if (cars[ci].lc.active) {
          changing.push_back(ci);
        }
      }
      auto lc_clash = [&](int ci, int tr, int t2) {
        for (int oi : changing) {
          const Car &o = cars[oi];
          if (oi != ci &&
              (o.lc.to == tr || o.lc.to == t2 || o.lc.from == tr || o.lc.from == t2) &&
              std::abs(o.s - cars[ci].s) < 15.0)
          {
            return true;
          }
        }
        return false;
      };
      auto start_lc = [&](int ci, int from, int to) {
        if (fixed_route(cars[ci].kind)) {
          return; /* Buses and trams keep to the kerb lane. */
        }
        LaneChange &lc = cars[ci].lc;
        lc = LaneChange();
        lc.active = true;
        lc.from = from;
        lc.to = to;
        lc.t0 = t;
        changing.push_back(ci);
      };

      /* Lane changes to the lane that turns where the car wants to go. */
      for (int ci : alive) {
        Car &c = cars[ci];
        const Track &tr = tracks[c.track];
        if (!tr.lane || c.lc.active || !c.want || c.next >= 0 || t < c.next_check) {
          continue;
        }
        const double rem = tr.length - c.s;
        if (rem > 250.0 || rem < 10.0) {
          continue;
        }
        c.next_check = t + 0.5;
        int best_k = 0;
        bool any = false;
        for (const auto &[k2, t2] : tr.siblings) {
          if (match(t2, c.want) >= 0) {
            if (!any || std::abs(k2 - tr.k) < std::abs(best_k - tr.k)) {
              best_k = k2;
            }
            any = true;
          }
        }
        if (!any) {
          continue;
        }
        const int k2 = tr.k + (best_k > tr.k ? 1 : -1);
        const int t2 = tr.sibling(k2);
        if (t2 < 0) {
          continue;
        }
        double ng, fg;
        leader(ci, t2, c.s, ng);
        const int fo = behind_on(t2, ci, c.s, fg);
        if (ng < std::max(6.0, c.v * 0.8) || fg < std::max(5.0, (fo >= 0 ? cars[fo].v : 0.0) * 0.9) ||
            lc_clash(ci, c.track, t2))
        {
          continue;
        }
        start_lc(ci, c.track, t2);
      }
      sort_tracks();
      /* Lane changes: pass a slow car, then move back towards the kerb. */
      for (int ci : alive) {
        Car &c = cars[ci];
        const Track &tr = tracks[c.track];
        if (!tr.lane || c.lc.active || t < c.next_check || tr.siblings.size() < 2) {
          continue;
        }
        c.next_check = t + 1.0;
        const double rem = tr.length - c.s;
        if ((!tr.cyclic && tr.end_kind != END_OPEN && rem < 70.0) || c.v < 3.0) {
          continue;
        }
        bool stop_near = false;
        for (const Stop &st : tr.stops) {
          if (0.0 < st.ss - c.s && st.ss - c.s < 45.0) {
            stop_near = true;
          }
        }
        if (stop_near) {
          continue;
        }
        const int nl = int(tr.siblings.size());
        double lg;
        const int ld = leader(ci, c.track, c.s, lg);
        std::vector<int> options;
        if (ld >= 0 && lg < 35.0 && cars[ld].v < 0.9 * c.v0 && tr.k > 0) {
          options.push_back(tr.k - 1);
        }
        if (tr.k < nl - 1 && (ld < 0 || lg > 50.0 || cars[ld].v > c.v0 * 0.95)) {
          options.push_back(tr.k + 1);
        }
        if (c.want) {
          std::vector<int> keep;
          for (int k2 : options) {
            const int t2 = tr.sibling(k2);
            if (t2 >= 0 && match(t2, c.want) >= 0) {
              keep.push_back(k2);
            }
          }
          options = keep;
          if (c.next >= 0 && rem < 150.0) {
            options.clear();
          }
        }
        for (int k2 : options) {
          const int t2 = tr.sibling(k2);
          if (t2 < 0) {
            continue;
          }
          double ng, fg;
          const int nd = leader(ci, t2, c.s, ng);
          const int fo = behind_on(t2, ci, c.s, fg);
          if (ng < std::max(12.0, c.v * 1.2) ||
              fg < std::max(9.0, (fo >= 0 ? cars[fo].v : 0.0) * 1.2))
          {
            continue;
          }
          if (k2 < tr.k && nd >= 0 && cars[nd].v < (ld >= 0 ? cars[ld].v : 99.0) + 1.0) {
            continue;
          }
          if (lc_clash(ci, c.track, t2)) {
            continue;
          }
          if (random() < 0.5) {
            start_lc(ci, c.track, t2);
            break;
          }
        }
      }
      sort_tracks();
      /* Accelerations. */
      for (int ci : alive) {
        Car &c = cars[ci];
        const Track &tr = tracks[c.track];
        double v0 = tr.lane ? c.v0 : std::min(c.v0, tr.vmax);
        if (tr.lane && c.next >= 0 && tracks[c.next].turn != 'S') {
          v0 = std::min(v0, std::sqrt(tracks[c.next].vmax * tracks[c.next].vmax +
                                      2 * 1.6 * std::max(0.0, tr.length - c.s)));
        }
        double acc = idm(c.v, v0, 1e9, 0.0);
        if (tr.lane && c.next < 0 && tr.end_kind == END_JUNCTION) {
          if (c.v < 0.3 && tr.length - (c.s + c.L / 2) < 30.0 && !c.lc.active) {
            c.stuck += 1.0 / fps / sub;
            if (c.stuck > 4.0 && !tr.turns.empty()) {
              c.next = tr.turns[choice(int(tr.turns.size()))];
              c.want = tracks[c.next].turn;
            }
          }
          if (c.next < 0) {
            acc = std::min(acc, idm(c.v, v0, std::max(0.05, tr.length - 1.0 - (c.s + c.L / 2)), c.v));
          }
        }
        if (!tr.lane && zon(juncs[tr.junction].keys[tracks[tr.exit].start_arm])) {
          const double gz = tr.length - (c.s + c.L / 2) - 0.4;
          if (gz > -0.5) {
            acc = std::min(acc, idm(c.v, v0, std::max(0.05, gz + K.GAP0 - 0.3), c.v));
          }
        }
        int tracks_now[2] = {c.track, -1};
        if (c.lc.active && c.lc.moving && c.lc.from != c.track) {
          tracks_now[1] = c.lc.from;
        }
        for (int tk : tracks_now) {
          if (tk < 0) {
            continue;
          }
          double g;
          const int o = leader(ci, tk, c.s, g);
          if (o >= 0) {
            acc = std::min(acc, idm(c.v, v0, g, c.v - cars[o].v));
          }
        }
        {
          /* Turning across the cycle lane: let the bikes riding on go first. */
          const int tt = tr.lane ? c.next : c.track;
          const double s_on = tr.lane ? c.s - tr.length : c.s;
          if (tt >= 0 && !tracks[tt].bike_conf.empty()) {
            const double gap = bike_wait(ci, tt, s_on);
            if (gap < 1e8) {
              acc = std::min(acc, idm(c.v, v0, std::max(0.05, gap + K.GAP0 - 0.3), c.v));
            }
          }
          if (c.kind == tram_kind && tram_kind >= 0) {
            const double g = nose_gap(ci);
            if (g < 1e8) {
              acc = std::min(acc, idm(c.v, v0, std::max(0.05, g + 0.5), c.v));
            }
          }
          if (tt >= 0 && !tracks[tt].occ_conf.empty()) {
            /* A tram: not into anyone standing on its way. */
            const double gap = occ_wait(ci, tt, s_on);
            if (gap < 1e8) {
              acc = std::min(acc, idm(c.v, v0, std::max(0.05, gap + K.GAP0 - 0.3), c.v));
            }
          }
        }
        {
          double g;
          const int o = ring_leader(ci, g);
          if (o >= 0) {
            acc = std::min(acc, idm(c.v, v0, g, c.v - cars[o].v));
          }
        }
        for (const Stop &st : tr.stops) {
          double gap = st.ss - (c.s + c.L / 2);
          if (gap > 120.0) {
            continue;
          }
          if (st.kind == STOP_BUS || st.kind == STOP_TRAM) {
            /* Only buses (trams) stop here, and only once: pull up, stand, then go on. */
            if (c.kind != (st.kind == STOP_BUS ? bus_kind : tram_kind) || gap < -1.0 ||
                (c.served_track == c.track && c.served_ss == st.ss))
            {
              continue;
            }
            if (gap < 0.8 && c.v < 0.4) {
              if (c.dwell_until < 0.0) {
                c.dwell_until = t + st.dwell;
              }
              else if (t >= c.dwell_until) {
                c.dwell_until = -1.0;
                c.served_track = c.track;
                c.served_ss = st.ss;
                continue;
              }
            }
          }
          else if (st.kind == STOP_SIGNAL) {
            if (gap < -0.5) {
              continue;
            }
            const char s_ = signal_state(st, t);
            if ((s_ == 'G' || (s_ == 'A' && c.v * c.v / (2 * 3.5) > gap + 1.0)) && !zon(st.key)) {
              continue;
            }
          }
          else if (st.kind == STOP_LIGHT) {
            if (gap < -0.5) {
              continue;
            }
            char s_, w_;
            light_state(st.cycle, st.walk, st.offset, t, s_, w_);
            if ((s_ == 'G' || (s_ == 'A' && c.v * c.v / (2 * 3.5) > gap + 1.0)) && !zon(st.key)) {
              continue;
            }
          }
          else if (st.kind == STOP_ZEBRA) {
            /* No lights: stop for people on it or waiting to cross. */
            if (gap < -0.5) {
              continue;
            }
            if (!zon(st.key) && !(zwant(st.key) && c.v * c.v / (2 * 3.0) < gap + 0.5)) {
              continue;
            }
          }
          else if (st.kind == STOP_JSIGNAL) {
            Junction &J = juncs[st.junction];
            const double to_box = tr.length - (c.s + c.L / 2);
            if (to_box < -0.2) {
              continue;
            }
            const bool past = gap < -0.5;
            const bool far = c.next >= 0 && tracks[c.next].yield_to >= 0;
            const char s_ = arm_state(J, st.n, st.g, t, far);
            bool go = past || s_ == 'G' || (s_ == 'A' && c.v * c.v / (2 * 3.5) > gap + 1.0);
            const int mine = J.group_of[st.arm];
            bool wait = false;
            for (char x : inside[st.junction]) {
              if (J.group_of[int(x)] != mine) {
                wait = true;
              }
            }
            const int opp_arm = J.opposite[st.arm];
            if (!far && opp_arm >= 0 && far_in[key(st.junction, opp_arm)] && !past) {
              wait = true;
            }
            if (far) {
              const int y = tracks[c.next].yield_to;
              const int opp = key(st.junction, y);
              const bool clear = !coming[opp] && !crossing[opp] && !far_in[opp] &&
                                 !(far_wait[opp] && y < st.arm);
              if (!clear) {
                wait = true;
              }
              else if (s_ == 'A' && gap < 3.0) {
                go = true;
              }
            }
            if (zon(J.keys[st.arm]) ||
                (c.next >= 0 && zon(J.keys[tracks[tracks[c.next].exit].start_arm])))
            {
              wait = true; /* People still on the crossing. */
            }
            if (c.next >= 0) {
              double d_;
              const int o = ahead_on(tracks[c.next].exit, ci, 0.0, 0.0, d_);
              if (o >= 0 && cars[o].s - cars[o].L / 2 < c.L + 2.5 && cars[o].v < 2.0) {
                wait = true;
              }
            }
            if (go && !wait) {
              continue;
            }
            if (past) {
              gap = to_box - 0.3;
            }
          }
          else {
            const double to_box = tr.length - (c.s + c.L / 2);
            if (to_box < -0.2) {
              continue;
            }
            Junction &J = juncs[st.junction];
            if (J.ring) {
              /* Roundabout: give way to the cars on the ring; once over the line, go on. */
              if (gap < -0.5 || (c.next >= 0 && ring_clear(ci, c.next))) {
                continue;
              }
              acc = std::min(acc, idm(c.v, v0, std::max(0.05, gap + K.GAP0 - 0.3), c.v));
              continue;
            }
            if (J.holder == st.arm) {
              /* Taking turns: after a while, with others waiting, no more in from here (but those who
               * can no longer stop gently go on). */
              const bool tram_next = J.tram_arm >= 0 && J.tram_arm != st.arm;
              if (!((tram_next || (J.others_waiting && t - J.since > 10.0)) &&
                    gap > c.v * c.v / (2.0 * 3.0) + 0.5))
              {
                continue;
              }
            }
            if (J.holder < 0 && (J.banned != st.arm || t >= J.ban_until)) {
              bool others_inside = false;
              for (char x : inside[st.junction]) {
                if (int(x) != st.arm) {
                  others_inside = true;
                }
              }
              for (char x : committed[st.junction]) {
                if (int(x) != st.arm) {
                  others_inside = true; /* Someone else can no longer stop: let them through. */
                }
              }
              if (J.tram_arm >= 0 && J.tram_arm != st.arm) {
                others_inside = true; /* A tram is waiting elsewhere: it goes first. */
              }
              if (!others_inside && gap < 25.0) {
                J.holder = st.arm;
                J.since = t;
                continue;
              }
            }
            gap = gap < -0.5 ? std::min(gap, to_box - 0.3) : gap;
          }
          acc = std::min(acc, idm(c.v, v0, std::max(0.05, gap + K.GAP0 - 0.3), c.v));
        }
        c.a = std::max(-8.0, acc);
      }
      /* Move. */
      std::vector<int> gone;
      for (int ci : alive) {
        Car &c = cars[ci];
        const double v = std::max(0.0, c.v + c.a * dt);
        c.s += (c.v + v) / 2 * dt / lane_scale(tracks[c.track], c.s);
        c.v = v;
        if (c.lc.active) {
          LaneChange &lc = c.lc;
          bool clear_now = true;
          if (!lc.moving && t >= lc.t0 + K.LC_SIGNAL) {
            /* Look again before moving over: something may have come alongside while signalling. */
            double ng, fg;
            leader(ci, lc.to, c.s, ng);
            const int fo = behind_on(lc.to, ci, c.s, fg);
            clear_now = ng >= std::max(3.0, c.v * 0.6) &&
                        fg >= std::max(3.0, (fo >= 0 ? cars[fo].v : 0.0) * 0.8);
            if (!clear_now && t > lc.t0 + K.LC_SIGNAL + 6.0) {
              lc.active = false; /* Give up; it may try again later. */
            }
          }
          if (lc.active && !lc.moving && t >= lc.t0 + K.LC_SIGNAL && clear_now) {
            lc.moving = true;
            lc.s0 = c.s;
            lc.dist = std::max(12.0, c.v * K.LC_MOVE);
            c.track = lc.to;
            c.next = c.want ? match(c.track, c.want) : -1;
          }
          if (lc.moving && !lc.has_done && c.s - lc.s0 >= lc.dist) {
            lc.has_done = true;
            lc.done = t;
          }
          if (lc.has_done && t >= lc.done + 0.6) {
            lc.active = false;
          }
        }
        const Track &tr = tracks[c.track];
        if (tr.cyclic) {
          c.s = pymod(c.s, tr.length);
        }
        else if (c.s > tr.length) {
          if (tr.lane && c.next >= 0) {
            c.s -= tr.length;
            c.track = c.next;
            c.next = -1;
            c.lc.active = false;
          }
          else if (!tr.lane) {
            c.s -= tr.length;
            c.track = tr.exit;
            choose(c);
          }
          else if (tr.end_kind == END_OPEN && c.s - c.L / 2 > tr.length + 1.0) {
            gone.push_back(ci);
          }
        }
        const bool on_ = c.a < -0.6 || c.v < 0.5;
        const bool off = c.a > -0.15 && c.v > 0.8;
        c.brake = on_ ? true : (off ? false : c.brake);
      }
      for (int ci : gone) {
        alive.erase(std::find(alive.begin(), alive.end(), ci));
        done.push_back(ci);
      }
      if (peds_on) {
        ped_step(t, dt);
      }
      /* Record at frames. */
      if (step % sub == 0 && t >= -1e-9) {
        const double frame = f0 + std::nearbyint(t * fps);
        if (peds_on) {
          ped_record(frame, t);
        }
        for (int ci : alive) {
          Car &c = cars[ci];
          V3 p, fwd;
          pos(tracks[c.track], c.s, p, fwd);
          double il = 0, ir = 0;
          const double blink = pymod(t * K.BLINK * 2, 2) < 1 ? 1.0 : 0.0;
          double yaw_extra = 0.0;
          if (c.lc.active) {
            V3 pa, pb, f_;
            pos(tracks[c.lc.from], c.s, pa, f_);
            pos(tracks[c.lc.to], c.s, pb, f_);
            const double x = c.lc.moving ? (c.s - c.lc.s0) / c.lc.dist : -1.0;
            const double e = x < 0 ? 0.0 : (x > 1 ? 1.0 : x * x * (3 - 2 * x));
            p = lerp(pa, pb, e);
            const V3 left{-fwd.y, fwd.x, 0.0};
            if (0.0 <= x && x <= 1.0) {
              const double de = 6 * x * (1 - x) / c.lc.dist;
              yaw_extra = std::atan((pb - pa).dot(left) * de);
            }
            const bool side_left = (pb - pa).dot(left) > 0;
            il = side_left ? blink : 0.0;
            ir = side_left ? 0.0 : blink;
          }
          const Track &tr = tracks[c.track];
          char turn = 0;
          if (!tr.lane && tr.turn != 'S' && c.s < 0.85 * tr.length) {
            turn = tr.turn;
          }
          else if (tr.lane && c.next >= 0 && tracks[c.next].turn != 'S' && tr.length - c.s < 45.0) {
            turn = tracks[c.next].turn;
          }
          if (turn == 'L') {
            il = blink;
            ir = 0.0;
          }
          else if (turn == 'R') {
            il = 0.0;
            ir = blink;
          }
          const double yaw = std::atan2(fwd.y, fwd.x) + yaw_extra;
          c.frames.push_back({frame, p.x, p.y, p.z, yaw, c.brake ? 1.0 : 0.0, il, ir, double(c.track)});
        }
      }
      t += dt;
      step++;
    }
  }
};

static bool read_sim(PyObject *desc, Sim &sim)
{
  Reader R;
  sim.fps = R.num(desc, "fps");
  sim.f0 = R.integer(desc, "f0");
  sim.f1 = R.integer(desc, "f1");
  PyObject *k = R.item(desc, "consts");
  if (R.failed) {
    return false;
  }
  sim.K = {R.num(k, "ACC"),
           R.num(k, "DEC"),
           R.num(k, "GAP0"),
           R.num(k, "HEADWAY"),
           R.num(k, "AMBER"),
           R.num(k, "ALL_RED"),
           R.num(k, "PED_CLEAR"),
           R.num(k, "LC_SIGNAL"),
           R.num(k, "LC_MOVE"),
           R.num(k, "BLINK"),
           R.num(k, "ZEBRA", 3.0),
           R.num(k, "APPROACH", 1.6)};
  const int n_keys = R.integer(desc, "n_keys", 0);
  sim.on_zebra.assign(std::max(0, n_keys), 0);
  sim.wanting.assign(std::max(0, n_keys), 0);
  sim.car_weights = R.doubles(R.item(desc, "car_weights"));
  sim.car_L = R.doubles(R.item(desc, "car_L"));
  sim.car_W = R.doubles(R.item(desc, "car_W"));
  sim.bike_kind = R.integer(desc, "bike_kind", -1);
  sim.bus_kind = R.integer(desc, "bus_kind", -1);
  sim.tram_kind = R.integer(desc, "tram_kind", -1);
  sim.n_colours = R.integer(desc, "n_colours", 1);
  if (R.failed) {
    return false;
  }

  PyObject *lines = R.item(desc, "lines");
  if (R.failed) {
    return false;
  }
  for (Py_ssize_t i = 0; i < PyList_Size(lines); i++) {
    PyObject *d = PyList_GetItem(lines, i);
    Line l;
    l.cyclic = R.integer(d, "cyclic", 0) != 0;
    l.length = R.num(d, "length");
    l.S = R.doubles(R.item(d, "S"));
    l.P = R.v3s(R.item(d, "P"));
    l.T = R.v3s(R.item(d, "T"));
    l.N = R.v3s(R.item(d, "N"));
    sim.lines.push_back(std::move(l));
  }
  PyObject *juncs = R.item(desc, "juncs");
  if (R.failed) {
    return false;
  }
  for (Py_ssize_t i = 0; i < PyList_Size(juncs); i++) {
    PyObject *d = PyList_GetItem(juncs, i);
    Junction J;
    J.signals = R.integer(d, "signals", 0) != 0;
    J.left = R.num(d, "left");
    J.right = R.num(d, "right");
    J.green = R.num(d, "green");
    J.arrow = R.num(d, "arrow");
    J.walk = R.num(d, "walk");
    J.offset = R.num(d, "offset");
    J.group_of = R.ints(R.item(d, "group_of"));
    J.opposite = R.ints(R.item(d, "opposite"));
    J.keys = R.ints(R.item(d, "keys"));
    const std::vector<V3> at = R.v3s(R.item(d, "at"));
    J.at = at.empty() ? V3() : at[0];
    J.R = R.num(d, "R");
    J.arm_u = R.v3s(R.item(d, "arm_u"));
    J.arm_p = R.v3s(R.item(d, "arm_p"));
    J.arm_half = R.doubles(R.item(d, "arm_half"));
    J.arm_side = R.ints(R.item(d, "arm_side"));
    J.ring = R.integer(d, "ring", 0) != 0;
    if (J.ring) {
      J.ring_r = R.num(d, "ring_r");
      J.ring_dir = R.integer(d, "ring_dir", 1);
      const std::vector<V3> cp = R.v3s(R.item(d, "ring_corners"));
      const std::vector<int> cn = R.ints(R.item(d, "ring_corner_n"));
      size_t k = 0;
      for (int m : cn) {
        J.ring_corners.emplace_back(cp.begin() + std::min(k, cp.size()),
                                    cp.begin() + std::min(k + size_t(m), cp.size()));
        k += size_t(m);
      }
    }
    sim.juncs.push_back(std::move(J));
  }
  PyObject *tracks = R.item(desc, "tracks");
  if (R.failed) {
    return false;
  }
  for (Py_ssize_t i = 0; i < PyList_Size(tracks); i++) {
    PyObject *d = PyList_GetItem(tracks, i);
    Track t;
    t.lane = R.integer(d, "lane", 1) != 0;
    t.length = R.num(d, "length");
    t.vmax = R.num(d, "vmax", 99.0);
    t.cyclic = R.integer(d, "cyclic", 0) != 0;
    t.turns = R.ints(R.item(d, "turns"));
    t.exit = R.integer(d, "exit");
    t.bike = R.integer(d, "bike", 0) != 0;
    if (t.lane) {
      t.line = R.integer(d, "line");
      t.a = R.num(d, "a");
      t.b = R.num(d, "b");
      t.d = R.integer(d, "d");
      t.k = R.integer(d, "k");
      t.off = R.num(d, "off");
      t.flow = R.num(d, "flow");
      t.bus_flow = R.num(d, "bus_flow", 0.0);
      t.tram_flow = R.num(d, "tram_flow", 0.0);
      t.road = R.integer(d, "road");
      t.start_kind = R.integer(d, "start_kind", 0);
      t.start_j = R.integer(d, "start_j");
      t.start_arm = R.integer(d, "start_arm");
      t.end_kind = R.integer(d, "end_kind", 0);
      t.end_j = R.integer(d, "end_j");
      t.end_arm = R.integer(d, "end_arm");
      const std::vector<int> sib = R.ints(R.item(d, "siblings"));
      for (size_t j = 0; j + 1 < sib.size(); j += 2) {
        t.siblings.emplace_back(sib[j], sib[j + 1]);
      }
      PyObject *stops = R.item(d, "stops");
      if (R.failed) {
        return false;
      }
      for (Py_ssize_t j = 0; j < PyList_Size(stops); j++) {
        PyObject *sd = PyList_GetItem(stops, j);
        Stop st;
        st.ss = R.num(sd, "ss");
        st.kind = R.integer(sd, "kind", 0);
        st.green = R.num(sd, "green");
        st.walk = R.num(sd, "walk");
        st.offset = R.num(sd, "offset");
        st.junction = R.integer(sd, "junction");
        st.arm = R.integer(sd, "arm");
        st.n = R.integer(sd, "n", 0);
        st.dwell = R.num(sd, "dwell", 0.0);
        st.g = R.integer(sd, "g", 0);
        st.key = R.integer(sd, "key", -1);
        st.cycle = R.num(sd, "cycle");
        t.stops.push_back(st);
      }
    }
    else {
      const std::string turn = [&]() {
        PyObject *s = PyDict_GetItemString(d, "turn");
        return s ? std::string(PyUnicode_AsUTF8(s)) : std::string("S");
      }();
      t.turn = turn.empty() ? 'S' : turn[0];
      t.junction = R.integer(d, "junction");
      t.arm_in = R.integer(d, "arm_in");
      t.yield_to = R.integer(d, "yield_to");
      t.clear = R.num(d, "clear", -1.0);
      t.ring_in = R.num(d, "ring_in", -1.0);
      t.ring_out = R.num(d, "ring_out", -1.0);
      t.ring_x0 = R.num(d, "ring_x0", 0.0);
      t.ring_r = R.num(d, "ring_r", 0.0);
      t.ring_band = int(R.num(d, "ring_band", 0.0));
      t.src = R.integer(d, "src", -1);
      {
        PyObject *bc = PyDict_GetItemString(d, "bike_conf");
        if (bc != nullptr) {
          const std::vector<double> f = R.doubles(bc);
          for (size_t j = 0; j + 2 < f.size(); j += 3) {
            t.bike_conf.push_back({f[j], f[j + 1], f[j + 2]});
          }
        }
        PyObject *oc = PyDict_GetItemString(d, "occ_conf");
        if (oc != nullptr) {
          const std::vector<double> f = R.doubles(oc);
          for (size_t j = 0; j + 2 < f.size(); j += 3) {
            t.occ_conf.push_back({f[j], f[j + 1], f[j + 2]});
          }
        }
      }
      t.pts = R.v3s(R.item(d, "pts"));
      t.acc = R.doubles(R.item(d, "acc"));
    }
    sim.tracks.push_back(std::move(t));
  }

  /* Walkers. */
  PyObject *peds = PyDict_GetItemString(desc, "peds");
  if (peds != nullptr && peds != Py_None) {
    sim.peds_on = true;
    /* The street surfaces people walk on: (float32 xyz, int32 triangles). */
    PyObject *gr = PyDict_GetItemString(peds, "ground");
    if (gr != nullptr && PyTuple_Check(gr) && PyTuple_Size(gr) == 2) {
      Py_buffer bco, btri;
      if (PyObject_GetBuffer(PyTuple_GetItem(gr, 0), &bco, PyBUF_SIMPLE) == 0) {
        if (PyObject_GetBuffer(PyTuple_GetItem(gr, 1), &btri, PyBUF_SIMPLE) == 0) {
          sim.ground.build(static_cast<const float *>(bco.buf), int(bco.len / (3 * sizeof(float))),
                           static_cast<const int *>(btri.buf), int(btri.len / (3 * sizeof(int))));
          PyBuffer_Release(&btri);
        }
        PyBuffer_Release(&bco);
      }
    }
    sim.ped_fps = R.num(peds, "fps", sim.fps);
    PyObject *types = R.item(peds, "types");
    for (Py_ssize_t i = 0; types && i < PyList_Size(types); i++) {
      PyObject *d = PyList_GetItem(types, i);
      PedType ty;
      ty.speed = R.num(d, "speed", 1.3);
      ty.n = R.integer(d, "n", 1);
      ty.idle = R.integer(d, "idle", 0) != 0;
      ty.idle_n = R.integer(d, "idle_n", 0);
      ty.idle_step = R.integer(d, "idle_step", 2);
      ty.prog = R.doubles(R.item(d, "prog"));
      ty.together = R.doubles(R.item(d, "together"));
      sim.types.push_back(std::move(ty));
    }
    PyObject *xrefs = R.item(peds, "xrefs");
    for (Py_ssize_t i = 0; xrefs && i < PyList_Size(xrefs); i++) {
      PyObject *d = PyList_GetItem(xrefs, i);
      Xref x;
      x.kind = R.integer(d, "kind", 0);
      x.key = R.integer(d, "key", -1);
      x.signals = R.integer(d, "signals", 0) != 0;
      x.s = R.num(d, "s");
      x.green = R.num(d, "green");
      x.walk = R.num(d, "walk");
      x.offset = R.num(d, "offset");
      x.road = R.integer(d, "road");
      x.junction = R.integer(d, "junction");
      x.arm = R.integer(d, "arm");
      x.has_light = R.integer(d, "has_light", 0) != 0;
      x.cycle = R.num(d, "cycle");
      x.lwalk = R.num(d, "lwalk");
      x.loffset = R.num(d, "loffset");
      x.spacing = R.num(d, "spacing", 0.8);
      x.in = R.num(d, "in");
      x.out = R.num(d, "out");
      x.s_road = R.num(d, "s_road");
      x.zh = R.num(d, "zh");
      x.jx_junction = R.integer(d, "jx_junction");
      x.jx_arm = R.integer(d, "jx_arm");
      sim.xrefs.push_back(x);
    }
    PyObject *pavs = R.item(peds, "pavs");
    for (Py_ssize_t i = 0; pavs && i < PyList_Size(pavs); i++) {
      PyObject *d = PyList_GetItem(pavs, i);
      Pavement w;
      w.road = R.integer(d, "road");
      w.line = R.integer(d, "line");
      w.other = R.integer(d, "other");
      w.side = R.integer(d, "side", 1);
      w.a = R.num(d, "a");
      w.b = R.num(d, "b");
      w.half = R.num(d, "half");
      w.pw = R.num(d, "pw");
      w.kerb = R.num(d, "kerb");
      w.dens = R.num(d, "dens");
      w.cross = R.num(d, "cross");
      w.cyclic = R.integer(d, "cyclic", 0) != 0;
      w.end_a_j = R.integer(d, "end_a_j");
      w.end_a_arm = R.integer(d, "end_a_arm");
      w.end_b_j = R.integer(d, "end_b_j");
      w.end_b_arm = R.integer(d, "end_b_arm");
      const std::vector<double> cr = R.doubles(R.item(d, "crossings"));
      for (size_t j = 0; j + 1 < cr.size(); j += 2) {
        w.crossings.emplace_back(cr[j], int(cr[j + 1]));
      }
      sim.pavs.push_back(std::move(w));
    }
    PyObject *pls = R.item(peds, "platforms");
    for (Py_ssize_t i = 0; pls && i < PyList_Size(pls); i++) {
      PyObject *d = PyList_GetItem(pls, i);
      Platform pl;
      pl.line = R.integer(d, "line");
      pl.side = R.integer(d, "side", 1);
      pl.pav = R.integer(d, "pav");
      pl.xref = R.integer(d, "xref");
      pl.track = R.integer(d, "track");
      pl.s0 = R.num(d, "s0");
      pl.s1 = R.num(d, "s1");
      pl.xs = R.num(d, "xs");
      pl.lat_in = R.num(d, "lat_in");
      pl.lat_out = R.num(d, "lat_out");
      pl.z = R.num(d, "z");
      pl.mid_s = R.num(d, "mid_s");
      pl.doors = R.doubles(R.item(d, "doors"));
      if (!pl.doors.empty()) {
        sim.plats.push_back(std::move(pl));
      }
    }
    PyObject *wlines = R.item(peds, "wlines");
    for (Py_ssize_t i = 0; wlines && i < PyList_Size(wlines); i++) {
      PyObject *d = PyList_GetItem(wlines, i);
      WLine wl;
      wl.line = R.integer(d, "line");
      wl.direction = R.integer(d, "direction", 0);
      wl.width = R.num(d, "width");
      wl.dens = R.num(d, "dens");
      wl.cyclic = R.integer(d, "cyclic", 0) != 0;
      wl.crossings = R.ints(R.item(d, "crossings"));
      for (int e = 0; e < 2; e++) {
        const std::vector<double> lk = R.doubles(R.item(d, e == 0 ? "links_a" : "links_b"));
        for (size_t j = 0; j + 2 < lk.size(); j += 3) {
          (e == 0 ? wl.links_a : wl.links_b).push_back({int(lk[j]), lk[j + 1], int(lk[j + 2])});
        }
      }
      sim.wlines.push_back(std::move(wl));
    }
    const std::vector<int> ends = R.ints(R.item(peds, "ends"));
    for (size_t j = 0; j + 3 < ends.size(); j += 4) {
      sim.ends.push_back({ends[j], ends[j + 1], ends[j + 2], ends[j + 3]});
    }
  }
  return !R.failed && !PyErr_Occurred();
}

static PyObject *viz_traffic_simulate(PyObject * /*self*/, PyObject *args)
{
  PyObject *desc, *rng, *ped_rng = Py_None;
  if (!PyArg_ParseTuple(args, "O!O|O:simulate", &PyDict_Type, &desc, &rng, &ped_rng)) {
    return nullptr;
  }
  Sim sim;
  sim.rc = {rng, &sim.error};
  sim.rp = {ped_rng, &sim.error};
  if (!read_sim(desc, sim) || (sim.peds_on && ped_rng == Py_None)) {
    if (!PyErr_Occurred()) {
      PyErr_SetString(PyExc_ValueError, "viz traffic: bad description");
    }
    return nullptr;
  }
  sim.run();
  if (sim.error) {
    return nullptr;
  }
  /* [(id, type index, colour index, [(frame, x, y, z, yaw, brake, ind_l, ind_r, track), ...])] */
  std::vector<int> order = sim.done;
  order.insert(order.end(), sim.alive.begin(), sim.alive.end());
  PyObject *result = PyList_New(0);
  for (int ci : order) {
    const Car &c = sim.cars[ci];
    if (c.frames.empty()) {
      continue;
    }
    PyObject *frames = PyList_New(Py_ssize_t(c.frames.size()));
    for (size_t i = 0; i < c.frames.size(); i++) {
      const auto &f = c.frames[i];
      PyList_SET_ITEM(frames,
                      i,
                      Py_BuildValue("(idddddddi)",
                                    int(f[0]),
                                    f[1],
                                    f[2],
                                    f[3],
                                    f[4],
                                    f[5],
                                    f[6],
                                    f[7],
                                    int(f[8])));
    }
    PyObject *item = Py_BuildValue("(iiiN)", c.id, c.kind, c.colour, frames);
    PyList_Append(result, item);
    Py_DECREF(item);
  }
  /* Walkers: [(id, type, [(frame, x, y, z, yaw, mode, frame index, state), ...])] */
  PyObject *walkers = PyList_New(0);
  std::vector<int> p_order = sim.ped_done;
  p_order.insert(p_order.end(), sim.ped_alive.begin(), sim.ped_alive.end());
  for (int pi : p_order) {
    const Ped &p = sim.peds[pi];
    if (p.frames.empty()) {
      continue;
    }
    PyObject *frames = PyList_New(Py_ssize_t(p.frames.size()));
    for (size_t i = 0; i < p.frames.size(); i++) {
      const auto &f = p.frames[i];
      PyList_SET_ITEM(frames,
                      i,
                      Py_BuildValue("(iddddiii)",
                                    int(f[0]),
                                    f[1],
                                    f[2],
                                    f[3],
                                    f[4],
                                    int(f[5]),
                                    int(f[6]),
                                    int(f[7])));
    }
    PyObject *item = Py_BuildValue("(iiN)", p.id, p.typ, frames);
    PyList_Append(walkers, item);
    Py_DECREF(item);
  }
  return Py_BuildValue("(NN)", result, walkers);
}

/** Keyframe channels of one car or person, as float32 (frame, value) pairs ready for
 * `keyframe_points.foreach_set("co", ...)`. */
static PyObject *viz_traffic_keys(PyObject * /*self*/, PyObject *args)
{
  PyObject *frames, *steps;
  int frame_start, frame_end;
  if (!PyArg_ParseTuple(args, "OOii:keys", &frames, &steps, &frame_start, &frame_end)) {
    return nullptr;
  }
  PyObject *fast = PySequence_Fast(frames, "frames must be a sequence");
  if (fast == nullptr) {
    return nullptr;
  }
  const Py_ssize_t n = PySequence_Fast_GET_SIZE(fast);
  std::vector<int> step_idx;
  {
    PyObject *sf = PySequence_Fast(steps, "steps must be a sequence");
    if (sf == nullptr) {
      Py_DECREF(fast);
      return nullptr;
    }
    for (Py_ssize_t i = 0; i < PySequence_Fast_GET_SIZE(sf); i++) {
      step_idx.push_back(int(PyLong_AsLong(PySequence_Fast_GET_ITEM(sf, i))));
    }
    Py_DECREF(sf);
  }
  int width = 5;
  for (int i : step_idx) {
    width = std::max(width, i + 1);
  }
  std::vector<double> v(size_t(n) * width);
  for (Py_ssize_t i = 0; i < n; i++) {
    PyObject *row = PySequence_Fast_GET_ITEM(fast, i);
    if (!PyTuple_Check(row) || PyTuple_GET_SIZE(row) < width) {
      Py_DECREF(fast);
      PyErr_SetString(PyExc_ValueError, "keys: frames must be tuples");
      return nullptr;
    }
    for (int k = 0; k < width; k++) {
      v[size_t(i) * width + k] = PyFloat_AsDouble(PyTuple_GET_ITEM(row, k));
    }
  }
  Py_DECREF(fast);
  if (PyErr_Occurred()) {
    return nullptr;
  }
  auto at = [&](Py_ssize_t i, int k) { return v[size_t(i) * width + k]; };
  auto channel = [](const std::vector<float> &co) {
    return PyBytes_FromStringAndSize(reinterpret_cast<const char *>(co.data()),
                                     Py_ssize_t(co.size() * sizeof(float)));
  };
  PyObject *out = PyTuple_New(Py_ssize_t(5 + step_idx.size()));
  /* Location and yaw (unwrapped, so it turns the short way). */
  for (int k = 1; k <= 4; k++) {
    std::vector<float> co;
    co.reserve(size_t(n) * 2);
    double prev = 0.0;
    for (Py_ssize_t i = 0; i < n; i++) {
      double y = at(i, k);
      if (k == 4) {
        if (i > 0) {
          while (y - prev > M_PI_VIZ) {
            y -= 2 * M_PI_VIZ;
          }
          while (y - prev < -M_PI_VIZ) {
            y += 2 * M_PI_VIZ;
          }
        }
        prev = y;
      }
      co.push_back(float(at(i, 0)));
      co.push_back(float(y));
    }
    PyTuple_SET_ITEM(out, k - 1, channel(co));
  }
  /* Step channels: a key where the value changes. */
  for (size_t j = 0; j < step_idx.size(); j++) {
    std::vector<float> co;
    double pv = 0.0;
    for (Py_ssize_t i = 0; i < n; i++) {
      const double x = at(i, step_idx[j]);
      if (i == 0 || x != pv) {
        co.push_back(float(at(i, 0)));
        co.push_back(float(x));
        pv = x;
      }
    }
    PyTuple_SET_ITEM(out, Py_ssize_t(4 + j), channel(co));
  }
  /* Hidden before it comes and after it goes. */
  std::vector<float> vis;
  if (n > 0) {
    const double first = at(0, 0), last = at(n - 1, 0);
    if (first > frame_start) {
      vis.insert(vis.end(), {float(first - 1), 1.0f});
    }
    vis.insert(vis.end(), {float(first), 0.0f});
    if (last < frame_end) {
      vis.insert(vis.end(), {float(last + 1), 1.0f});
    }
  }
  PyTuple_SET_ITEM(out, Py_ssize_t(4 + step_idx.size()), channel(vis));
  return out;
}

/* -------------------------------------------------------------------- */
/** \name Mesh simplification (car model stand-ins)
 *
 * Vertex clustering: points are merged per cell of a grid, faces that collapse are dropped. Fast
 * and robust on any mesh (also ones Decimate fails on); the cell grows until the mesh is under
 * the wanted face count. Used for the viewport stand-ins of detailed car models.
 * \{ */

static PyObject *viz_traffic_simplify(PyObject * /*self*/, PyObject *args)
{
  Py_buffer bco, bls, bcv, bmat;
  int target;
  if (!PyArg_ParseTuple(args, "y*y*y*y*i:simplify", &bco, &bls, &bcv, &bmat, &target)) {
    return nullptr;
  }
  const float *co = static_cast<const float *>(bco.buf);
  const int *ls = static_cast<const int *>(bls.buf);
  const int *cv = static_cast<const int *>(bcv.buf);
  const int *mat = static_cast<const int *>(bmat.buf);
  const int nv = int(bco.len / (3 * sizeof(float)));
  const int nf = int(bls.len / sizeof(int));
  const int nc = int(bcv.len / sizeof(int));
  const bool has_mat = bmat.len / sizeof(int) == size_t(nf);

  float lo[3] = {1e30f, 1e30f, 1e30f}, hi[3] = {-1e30f, -1e30f, -1e30f};
  for (int i = 0; i < nv; i++) {
    for (int k = 0; k < 3; k++) {
      lo[k] = std::min(lo[k], co[i * 3 + k]);
      hi[k] = std::max(hi[k], co[i * 3 + k]);
    }
  }
  const double diag = std::sqrt(double(hi[0] - lo[0]) * (hi[0] - lo[0]) +
                                double(hi[1] - lo[1]) * (hi[1] - lo[1]) +
                                double(hi[2] - lo[2]) * (hi[2] - lo[2]));
  std::vector<float> out_co;
  std::vector<int> out_ls, out_cv, out_mat;
  std::vector<int> remap(size_t(std::max(nv, 0)));
  double cell = std::max(1e-5, diag * 0.002);
  Py_BEGIN_ALLOW_THREADS;
  for (int attempt = 0; attempt < 40; attempt++) {
    std::unordered_map<uint64_t, int> cells;
    cells.reserve(size_t(nv / 4 + 16));
    std::vector<double> sum;
    std::vector<int> count;
    for (int i = 0; i < nv; i++) {
      const uint64_t x = uint64_t(int64_t(std::floor((co[i * 3] - lo[0]) / cell))) & 0x1FFFFF;
      const uint64_t y = uint64_t(int64_t(std::floor((co[i * 3 + 1] - lo[1]) / cell))) & 0x1FFFFF;
      const uint64_t z = uint64_t(int64_t(std::floor((co[i * 3 + 2] - lo[2]) / cell))) & 0x1FFFFF;
      const uint64_t key = (x << 42) | (y << 21) | z;
      auto it = cells.find(key);
      int c;
      if (it == cells.end()) {
        c = int(count.size());
        cells.emplace(key, c);
        sum.insert(sum.end(), {0.0, 0.0, 0.0});
        count.push_back(0);
      }
      else {
        c = it->second;
      }
      remap[i] = c;
      sum[size_t(c) * 3] += co[i * 3];
      sum[size_t(c) * 3 + 1] += co[i * 3 + 1];
      sum[size_t(c) * 3 + 2] += co[i * 3 + 2];
      count[c]++;
    }
    out_ls.clear();
    out_cv.clear();
    out_mat.clear();
    std::unordered_map<uint64_t, char> seen_tris;
    std::vector<int> f;
    for (int fi = 0; fi < nf; fi++) {
      const int a = ls[fi], b = fi + 1 < nf ? ls[fi + 1] : nc;
      f.clear();
      for (int k = a; k < b; k++) {
        const int v = remap[cv[k]];
        if (f.empty() || f.back() != v) {
          f.push_back(v);
        }
      }
      while (f.size() > 1 && f.front() == f.back()) {
        f.pop_back();
      }
      if (f.size() < 3) {
        continue;
      }
      /* Any repeated corner left makes a bad face: keep its triangles that are fine. */
      std::vector<int> sorted_f = f;
      std::sort(sorted_f.begin(), sorted_f.end());
      const bool repeats = std::adjacent_find(sorted_f.begin(), sorted_f.end()) != sorted_f.end();
      auto emit = [&](std::initializer_list<int> poly) {
        out_ls.push_back(int(out_cv.size()));
        out_cv.insert(out_cv.end(), poly);
        out_mat.push_back(has_mat ? mat[fi] : 0);
      };
      if (!repeats && f.size() <= 4) {
        if (f.size() == 3) {
          int t[3] = {f[0], f[1], f[2]};
          std::sort(t, t + 3);
          const uint64_t key = (uint64_t(t[0]) << 42) | (uint64_t(t[1]) << 21) | uint64_t(t[2]);
          if (!seen_tris.emplace(key, 1).second) {
            continue;
          }
          emit({f[0], f[1], f[2]});
        }
        else {
          emit({f[0], f[1], f[2], f[3]});
        }
        continue;
      }
      for (size_t k = 1; k + 1 < f.size(); k++) {
        const int t0 = f[0], t1 = f[k], t2 = f[k + 1];
        if (t0 == t1 || t1 == t2 || t0 == t2) {
          continue;
        }
        int t[3] = {t0, t1, t2};
        std::sort(t, t + 3);
        const uint64_t key = (uint64_t(t[0]) << 42) | (uint64_t(t[1]) << 21) | uint64_t(t[2]);
        if (seen_tris.emplace(key, 1).second) {
          emit({t0, t1, t2});
        }
      }
    }
    out_co.resize(count.size() * 3);
    for (size_t c = 0; c < count.size(); c++) {
      for (int k = 0; k < 3; k++) {
        out_co[c * 3 + k] = float(sum[c * 3 + k] / count[c]);
      }
    }
    if (int(out_ls.size()) <= target || nf <= target) {
      break;
    }
    cell *= 1.25;
  }
  /* Drop points no face uses. */
  std::vector<int> used(out_co.size() / 3, -1);
  std::vector<float> co2;
  for (int &v : out_cv) {
    if (used[v] < 0) {
      used[v] = int(co2.size() / 3);
      co2.insert(co2.end(), {out_co[v * 3], out_co[v * 3 + 1], out_co[v * 3 + 2]});
    }
    v = used[v];
  }
  out_co.swap(co2);
  Py_END_ALLOW_THREADS;
  PyBuffer_Release(&bco);
  PyBuffer_Release(&bls);
  PyBuffer_Release(&bcv);
  PyBuffer_Release(&bmat);
  auto bytes = [](const auto &v) {
    return PyBytes_FromStringAndSize(reinterpret_cast<const char *>(v.data()),
                                     Py_ssize_t(v.size() * sizeof(v[0])));
  };
  return Py_BuildValue("(NNNNd)", bytes(out_co), bytes(out_ls), bytes(out_cv), bytes(out_mat), cell);
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Wheel channels (spin and steering of car models)
 * \{ */

/** Keys (frame, value) as float32 pairs, dropping the ones a straight line between their
 * neighbours already gives (within tol). */
static std::vector<float> thin_keys(const std::vector<double> &f, const std::vector<double> &v, double tol)
{
  std::vector<float> out;
  const size_t n = f.size();
  if (n == 0) {
    return out;
  }
  size_t last = 0;
  out.insert(out.end(), {float(f[0]), float(v[0])});
  for (size_t i = 1; i + 1 < n; i++) {
    /* Would a line from the last kept key to the next one still pass every key in between? */
    bool ok = true;
    const double df = f[i + 1] - f[last];
    for (size_t k = last + 1; k <= i && ok; k++) {
      const double t = df > 1e-9 ? (f[k] - f[last]) / df : 0.0;
      ok = std::abs(v[last] + (v[i + 1] - v[last]) * t - v[k]) <= tol;
    }
    if (!ok) {
      out.insert(out.end(), {float(f[i]), float(v[i])});
      last = i;
    }
  }
  if (n > 1) {
    out.insert(out.end(), {float(f[n - 1]), float(v[n - 1])});
  }
  return out;
}

/**
 * wheel_keys(frames, radius, wheelbase, fps=24, lean=1) -> (spin, steer, roll, pitch): float32
 * (frame, value) buffers. Roll and pitch: the body's lean on its suspension.
 * frames: the car's frames (frame, x, y, z, yaw, ...). Spin: the wheels' roll (radians) from the
 * distance driven; steer: the front wheels' angle from the turning rate (bicycle model).
 */
static PyObject *viz_traffic_wheel_keys(PyObject * /*self*/, PyObject *args)
{
  PyObject *frames;
  double radius, wheelbase, fps = 24.0, lean = 1.0;
  if (!PyArg_ParseTuple(args, "Odd|dd:wheel_keys", &frames, &radius, &wheelbase, &fps, &lean)) {
    return nullptr;
  }
  PyObject *fast = PySequence_Fast(frames, "frames must be a sequence");
  if (fast == nullptr) {
    return nullptr;
  }
  const Py_ssize_t n = PySequence_Fast_GET_SIZE(fast);
  std::vector<double> fr(n), x(n), y(n), yaw(n);
  for (Py_ssize_t i = 0; i < n; i++) {
    PyObject *t = PySequence_Fast_GET_ITEM(fast, i);
    if (!PySequence_Check(t) || PySequence_Size(t) < 5) {
      Py_DECREF(fast);
      PyErr_SetString(PyExc_ValueError, "wheel_keys: frames need (frame, x, y, z, yaw)");
      return nullptr;
    }
    double vals[5];
    for (int k = 0; k < 5; k++) {
      PyObject *it = PySequence_GetItem(t, k);
      vals[k] = PyFloat_AsDouble(it);
      Py_XDECREF(it);
    }
    fr[i] = vals[0];
    x[i] = vals[1];
    y[i] = vals[2];
    yaw[i] = vals[4];
  }
  Py_DECREF(fast);
  if (PyErr_Occurred()) {
    return nullptr;
  }
  const double r = std::max(0.05, radius);
  std::vector<double> spin(n, 0.0), steer(n, 0.0), dist(n, 0.0), head(n, 0.0), curv(n, 0.0),
      vel(n, 0.0);
  head[0] = n ? yaw[0] : 0.0;
  fps = std::max(1.0, fps);
  for (Py_ssize_t i = 1; i < n; i++) {
    const double dx = x[i] - x[i - 1], dy = y[i] - y[i - 1];
    /* Signed distance along the heading (backing up turns the wheels back). */
    const double ds = dx * std::cos(yaw[i]) + dy * std::sin(yaw[i]);
    const double dt = (fr[i] - fr[i - 1]) / fps;
    vel[i] = dt > 1e-9 ? ds / dt : vel[i - 1];
    spin[i] = spin[i - 1] + ds / r;
    dist[i] = dist[i - 1] + std::abs(ds);
    double dyaw = yaw[i] - yaw[i - 1];
    while (dyaw > M_PI_VIZ) {
      dyaw -= 2 * M_PI_VIZ;
    }
    while (dyaw < -M_PI_VIZ) {
      dyaw += 2 * M_PI_VIZ;
    }
    head[i] = head[i - 1] + dyaw; /* Unwrapped heading. */
  }
  /* Steering from the curvature over about 1.5 m of road either side: the paths are made of
   * short straight pieces, so frame to frame the heading changes in steps. */
  const double span = 1.5;
  Py_ssize_t a0 = 0, b0 = 0;
  for (Py_ssize_t i = 0; i < n; i++) {
    while (a0 + 1 < i && dist[i] - dist[a0 + 1] >= span) {
      a0++;
    }
    if (b0 < i) {
      b0 = i;
    }
    while (b0 + 1 < n && dist[b0] - dist[i] < span) {
      b0++;
    }
    const double len = dist[b0] - dist[a0];
    if (len > 0.5) {
      curv[i] = (head[b0] - head[a0]) / len;
      steer[i] = std::clamp(std::atan(wheelbase * curv[i]), -0.6, 0.6);
    }
    else {
      steer[i] = i ? steer[i - 1] : 0.0; /* Standing: the wheels stay as they are. */
      curv[i] = i ? curv[i - 1] : 0.0;
    }
  }
  /* Smooth a little more over time (moving average over +-h frames). */
  auto smooth = [n](const std::vector<double> &v, int h) {
    std::vector<double> out(n, 0.0);
    for (Py_ssize_t i = 0; i < n; i++) {
      double s = 0.0;
      int c = 0;
      for (Py_ssize_t k = std::max<Py_ssize_t>(0, i - h); k <= std::min<Py_ssize_t>(n - 1, i + h); k++) {
        s += v[k];
        c++;
      }
      out[i] = s / c;
    }
    return out;
  };
  const std::vector<double> sm = smooth(steer, 3);

  /* Body lean on the suspension. Lateral acceleration (v * |v| * curvature) rolls the body to
   * the outside of the bend; braking dips the nose, pulling away lifts it. The body follows its
   * target through a soft spring with a little overshoot, so it settles after a bend or a stop. */
  std::vector<double> roll(n, 0.0), pitch(n, 0.0);
  if (n > 1 && lean > 0.0) {
    const double G = 9.81;
    const double ROLL_PER_G = 0.105 * lean;  /* About 6 degrees a g. */
    const double PITCH_PER_G = 0.07 * lean;  /* About 4 degrees a g. */
    const std::vector<double> v = smooth(vel, 2);
    std::vector<double> alon(n, 0.0), alat(n, 0.0);
    for (Py_ssize_t i = 0; i < n; i++) {
      const Py_ssize_t a = std::max<Py_ssize_t>(0, i - 1), b = std::min<Py_ssize_t>(n - 1, i + 1);
      const double dt = (fr[b] - fr[a]) / fps;
      alon[i] = dt > 1e-9 ? (v[b] - v[a]) / dt : 0.0;
      alat[i] = v[i] * std::abs(v[i]) * curv[i];
    }
    alon = smooth(alon, 2);
    alat = smooth(alat, 2);
    auto target = [&](Py_ssize_t i, double &tr, double &tp) {
      tr = std::clamp(ROLL_PER_G * alat[i] / G, -0.09, 0.09);
      tp = std::clamp(-PITCH_PER_G * alon[i] / G, -0.06, 0.06);
    };
    const double w = 2.0 * M_PI_VIZ * 1.3, zeta = 0.45; /* 1.3 Hz body, under-damped. */
    double r_ = 0, rv = 0, p_ = 0, pv = 0;
    target(0, r_, p_);
    roll[0] = r_;
    pitch[0] = p_;
    for (Py_ssize_t i = 1; i < n; i++) {
      double tr, tp;
      target(i, tr, tp);
      const double dt = (fr[i] - fr[i - 1]) / fps;
      if (dt > 0.5) { /* A gap (car out of sight): start settled. */
        r_ = tr;
        p_ = tp;
        rv = pv = 0.0;
      }
      else {
        const int sub = std::max(1, int(std::ceil(dt * 240.0)));
        const double h = dt / sub;
        for (int k = 0; k < sub; k++) {
          rv += (w * w * (tr - r_) - 2.0 * zeta * w * rv) * h;
          r_ += rv * h;
          pv += (w * w * (tp - p_) - 2.0 * zeta * w * pv) * h;
          p_ += pv * h;
        }
      }
      roll[i] = r_;
      pitch[i] = p_;
    }
  }

  const std::vector<float> a = thin_keys(fr, spin, 0.02), b = thin_keys(fr, sm, 0.005),
                           c = thin_keys(fr, roll, 0.0015), d = thin_keys(fr, pitch, 0.0015);
  auto bytes = [](const std::vector<float> &v) {
    return PyBytes_FromStringAndSize(reinterpret_cast<const char *>(v.data()),
                                     Py_ssize_t(v.size() * sizeof(float)));
  };
  return Py_BuildValue("(NNNN)", bytes(a), bytes(b), bytes(c), bytes(d));
}

/** \} */

static PyMethodDef viz_traffic_methods[] = {
    {"simulate",
     viz_traffic_simulate,
     METH_VARARGS,
     "simulate(description, rng, ped_rng=None) -> (cars, walkers)\n\nThe traffic simulation of viz_traffic, in C++."},
    {"wheel_keys",
     viz_traffic_wheel_keys,
     METH_VARARGS,
     "wheel_keys(frames, radius, wheelbase, fps=24, lean=1) -> (spin, steer, roll, pitch)\n\n"
     "Wheel roll, front-wheel steering and body lean (roll and pitch on the suspension, scaled by "
     "lean) keys of a car, as float32 (frame, value) buffers."},
    {"simplify",
     viz_traffic_simplify,
     METH_VARARGS,
     "simplify(co, loop_start, corner_verts, material_index, faces) -> (co, loop_start, corner_verts, "
     "material_index, cell)\n\nA mesh simplified (vertex clustering) to at most about `faces` faces."},
    {"keys",
     viz_traffic_keys,
     METH_VARARGS,
     "keys(frames, steps, frame_start, frame_end) -> (x, y, z, yaw, *steps, visibility)\n\n"
     "Keyframe channels as float32 (frame, value) pairs."},
    {nullptr, nullptr, 0, nullptr},
};

static PyModuleDef viz_traffic_module = {
    PyModuleDef_HEAD_INIT,
    "_viz_traffic",
    "BlenderViz traffic simulation, in C++.",
    -1,
    viz_traffic_methods,
    nullptr,
    nullptr,
    nullptr,
    nullptr,
};

}  // namespace

PyObject *BPyInit__viz_traffic()
{
  return PyModule_Create(&viz_traffic_module);
}

}  // namespace blender
