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
#include <map>
#include <set>
#include <string>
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
enum { STOP_SIGNAL = 0, STOP_ZEBRA = 1, STOP_JSIGNAL = 2, STOP_GIVEWAY = 3, STOP_LIGHT = 4 };

struct Stop {
  double ss = 0;
  int kind = 0;
  /* Signal: the crossing's lights; light: a drawn traffic light (cycle). */
  double green = 0, walk = 0, offset = 0, cycle = 0;
  /* The crossing (index into the walkers' counts), -1: none. */
  int key = -1;
  /* Junction stops. */
  int junction = -1, arm = -1, n = 0, g = 0;
};

struct Track {
  bool lane = true;
  double length = 0, vmax = 99;
  bool cyclic = false;
  /* Lane. */
  int line = -1, d = 1, k = 0;
  double a = 0, b = 0, off = 0, flow = 0;
  int road = -1;
  int start_kind = END_NONE, start_j = -1, start_arm = -1;
  int end_kind = END_NONE, end_j = -1, end_arm = -1;
  std::vector<int> turns;
  std::vector<Stop> stops;
  std::vector<std::pair<int, int>> siblings; /* (k, track), in the Python dict's order. */
  /* Turn. */
  char turn = 0;
  int junction = -1, arm_in = -1, exit = -1, yield_to = -1;
  std::vector<V3> pts;
  std::vector<double> acc;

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
  int holder = -1, banned = -1;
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
  std::vector<std::array<double, 8>> frames;
};

/** \} */

/* -------------------------------------------------------------------- */
/** \name The simulation
 * \{ */

struct Sim {
  Consts K;
  std::vector<Line> lines;
  std::vector<Track> tracks;
  std::vector<Junction> juncs;
  std::vector<double> car_weights, car_L, car_W;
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
    fwd = d;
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
    c.next = c.want ? match(c.track, c.want) : -1;
    c.stuck = 0.0;
  }

  int new_car(int track, double s, double v)
  {
    Car c;
    c.id = int(cars.size());
    c.kind = choices(car_weights);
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
    return c.id;
  }

  /* -- Neighbours. */

  void sort_tracks()
  {
    for (auto &l : on) {
      l.clear();
    }
    for (int ci : alive) {
      const Car &c = cars[ci];
      on[c.track].push_back(ci);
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
            if (oi == ci || (g != nxt && cars[oi].s > 8.0)) {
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
    r_gap = bd - (c.L + cars[best].L) / 2;
    return best;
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
    r_gap = bd - (c.L + cars[best].L) / 2;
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
  std::vector<int> ped_alive, ped_done;
  std::vector<std::array<double, 3>> arrive;      /* (pavement, end_b, time) */
  std::vector<std::array<double, 3>> line_arrive; /* (walk line, end_b, time) */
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

  void peds_init()
  {
    on_zebra.assign(on_zebra.size(), 0);
    if (types.empty()) {
      return;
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

  void start_crossing(Ped &p, double s_c, int xi)
  {
    const Pavement &w = pavs[p.walk.index];
    const WalkRef o{0, w.other};
    const Pavement &ow = pavs[w.other];
    const int key = xrefs[xi].key;
    const int idx = take_slot(key, w.side, 64);
    const int row = idx / 3, j = idx % 3;
    const double off = -w.side * (0.25 + 0.55 * j) + rp.uniform(-0.05, 0.05);
    const double sk = s_c + off;
    const V3 cur = pav_point(w, p.s, p.u);
    const V3 kerb = pav_point(w, sk, 0.3 + 0.55 * row);
    p.has_slot = true;
    p.slot_key = key;
    p.slot_side = w.side;
    p.slot_idx = idx;
    p.slot_s = sk;
    p.slot_u = 0.3 + 0.55 * row;
    const V3 edge = pav_point(w, sk, -0.15);
    const V3 edge2 = pav_point(ow, sk, -0.15);
    const V3 kerb2 = pav_point(ow, sk, 0.3);
    const int d2 = rp.random() < 0.7 ? p.dir : -p.dir;
    const double u2 = keep_right(o, d2);
    const double s2 = sk + d2 * 1.5;
    const V3 exitp = pav_point(ow, s2, u2);
    const V3 back = pav_point(ow, sk, std::min(std::max(u2, 1.5), std::max(0.4, ow.pw - 0.45)));
    const double u_app = std::min(std::max(1.4, 0.3 + 0.55 * row + 0.6), std::max(0.4, w.pw - 0.45));
    std::vector<V3> pts{cur};
    int n_app = 0;
    if (u_app > 0.3 + 0.55 * row + 0.3) {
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
    const Xref &cx = xrefs[xi];
    const WLine &wl = wlines[p.walk.index];
    const int d = p.dir;
    const double entry = d > 0 ? cx.in : cx.out;
    const double leave = d > 0 ? cx.out : cx.in;
    const double sp = cx.has_light ? cx.spacing : 0.8;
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
    const double u = cols[j];
    const double s_slot = entry - d * (0.4 + row * sp);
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
      if (p.on_road && p.wait >= 0 && p.ps >= p.acc[p.wait + 3]) {
        p.on_road = false;
        p.wait = -1; /* Across: no more waiting on this path. */
        const int key = xrefs[p.xref].key;
        on_zebra[key] = std::max(0, on_zebra[key] - 1);
        p.standing = false;
      }
      if (p.ps >= p.acc.back()) {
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
      const double yaw = std::atan2(head.y, head.x) - 1.57079632679489661923;
      const int state = !p.has_path ? 0 : (p.xref >= 0 ? 1 : 2);
      p.frames.push_back({frame, pos.x, pos.y, pos.z, yaw, double(mode), double(fi), double(state)});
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
    if (peds_on) {
      peds_init();
    }
    on.assign(tracks.size(), {});
    merging.assign(tracks.size(), {});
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
        s += spacing * uniform(0.7, 1.3);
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
    std::vector<int> crossing(nj * 64), coming(nj * 64), far_in(nj * 64), far_wait(nj * 64);

    int step = 0;
    while (t <= t_end + 1e-9 && !error) {
      sort_tracks();
      /* Arrivals at open road ends. */
      for (int tr : entries) {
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
          else if (c.s < 0.8 * tr.length) {
            far_in[key(tr.junction, tr.arm_in)]++;
          }
        }
        else if (tr.end_kind == END_JUNCTION) {
          const double rem = tr.length - (c.s + c.L / 2);
          if (c.next >= 0 && tracks[c.next].yield_to < 0 && rem < c.v * 6.0 + 10.0 &&
              (c.v > 1.0 || rem < 2.0) && c.a > -1.0)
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
        for (int ci : alive) {
          const Car &c = cars[ci];
          const Track &tr = tracks[c.track];
          if (tr.lane && tr.end_kind == END_JUNCTION && tr.end_j == j &&
              tr.length - (c.s + c.L / 2) < 6.0)
          {
            if (std::find(near.begin(), near.end(), tr.end_arm) == near.end()) {
              near.push_back(tr.end_arm);
            }
          }
        }
        const auto &in = inside[j];
        if (std::find(in.begin(), in.end(), char(J.holder)) == in.end()) {
          const bool holder_near = std::find(near.begin(), near.end(), J.holder) != near.end();
          const bool others = int(near.size()) > (holder_near ? 1 : 0);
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
        for (const Stop &st : tr.stops) {
          double gap = st.ss - (c.s + c.L / 2);
          if (gap > 120.0) {
            continue;
          }
          if (st.kind == STOP_SIGNAL) {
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
            if (J.holder == st.arm) {
              continue;
            }
            if (J.holder < 0 && (J.banned != st.arm || t >= J.ban_until)) {
              bool others_inside = false;
              for (char x : inside[st.junction]) {
                if (int(x) != st.arm) {
                  others_inside = true;
                }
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
        c.s += (c.v + v) / 2 * dt;
        c.v = v;
        if (c.lc.active) {
          LaneChange &lc = c.lc;
          if (!lc.moving && t >= lc.t0 + K.LC_SIGNAL) {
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
    if (t.lane) {
      t.line = R.integer(d, "line");
      t.a = R.num(d, "a");
      t.b = R.num(d, "b");
      t.d = R.integer(d, "d");
      t.k = R.integer(d, "k");
      t.off = R.num(d, "off");
      t.flow = R.num(d, "flow");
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
      t.pts = R.v3s(R.item(d, "pts"));
      t.acc = R.doubles(R.item(d, "acc"));
    }
    sim.tracks.push_back(std::move(t));
  }

  /* Walkers. */
  PyObject *peds = PyDict_GetItemString(desc, "peds");
  if (peds != nullptr && peds != Py_None) {
    sim.peds_on = true;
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
/** \name Car bodies
 *
 * A car body lofted from its profiles: the side view (roof line and bottom line along the
 * length), the plan view (half width along the length), the beltline and a cross-section
 * template, with wheel arches cut into the sections, wheels, mirrors and material zones (glass,
 * lights, indicators). Forward is +X, left +Y, standing on z = 0, centred in X and Y.
 * \{ */

struct Profile {
  std::vector<double> x, v;
  double at(double s) const
  {
    if (x.empty()) {
      return 0.0;
    }
    if (s <= x.front()) {
      return v.front();
    }
    if (s >= x.back()) {
      return v.back();
    }
    const int i = std::max(0, int(std::upper_bound(x.begin(), x.end(), s) - x.begin()) - 1);
    const double f = (s - x[i]) / std::max(1e-9, x[i + 1] - x[i]);
    return v[i] + (v[i + 1] - v[i]) * f;
  }
};

struct CarZone {
  int mat = 0;
  double x0 = 0, x1 = 0, z0 = 0, z1 = 0, r0 = 0, r1 = 0;
};

struct CarMesh {
  std::vector<float> co;
  std::vector<int> loop_start, corner, mat;
  int vert(double x, double y, double z)
  {
    co.insert(co.end(), {float(x), float(y), float(z)});
    return int(co.size() / 3) - 1;
  }
  void face(std::initializer_list<int> f, int m)
  {
    loop_start.push_back(int(corner.size()));
    corner.insert(corner.end(), f);
    mat.push_back(m);
  }
  void face(const std::vector<int> &f, int m)
  {
    loop_start.push_back(int(corner.size()));
    corner.insert(corner.end(), f.begin(), f.end());
    mat.push_back(m);
  }
};

struct CarBody {
  double L = 4.7, roof = 1.44, crown = 0.04, well = 0.30, x_ws = 1.2, x_rw = 4.1;
  double r = 0.33, track = 1.58, tire_w = 0.235, arch_gap = 0.045;
  std::vector<double> axles;
  Profile top, bottom, half, belt, side_rel, green_rel;
  std::vector<CarZone> zones;
  int stations = 120;
  double mirror_x = 1.3, mirror_z = 1.02;

  /** z of the wheel arch at x (from the front), or -1 where there is none. */
  double arch(double x) const
  {
    const double R = r + arch_gap;
    for (double xa : axles) {
      const double d = x - xa;
      if (std::abs(d) < R) {
        return r + std::sqrt(R * R - d * d);
      }
    }
    return -1.0;
  }

  /** Material of a body face by where it is. */
  int material(double x, double y, double z, double w, bool underside) const
  {
    if (underside) {
      return 6;
    }
    const double rel = w > 1e-6 ? std::abs(y) / w : 0.0;
    for (const CarZone &zn : zones) {
      if (x >= zn.x0 && x <= zn.x1 && z >= zn.z0 && z <= zn.z1 && rel >= zn.r0 && rel <= zn.r1) {
        if (zn.mat == 4) {
          return y > 0 ? 4 : 5; /* Indicators: left and right. */
        }
        return zn.mat;
      }
    }
    /* Glass above the beltline, where there is a glasshouse (not over the boot lid). */
    if (z > belt.at(x) + 0.03 && x >= x_ws && x <= x_rw && top.at(x) > belt.at(x) + 0.08) {
      return 1;
    }
    return 0;
  }

  /** One cross-section: the right half, from the bottom centre to the top centre. */
  void section(double x, std::vector<std::pair<double, double>> &out, std::vector<char> &under) const
  {
    out.clear();
    under.clear();
    const double w = std::max(0.05, half.at(x));
    const double zb = bottom.at(x), zt = std::max(zb + 0.05, top.at(x));
    const double zbelt = std::min(belt.at(x), zt);
    const double za = arch(x);
    const double wi = std::max(w * 0.35, w - well);
    const bool has_arch = za > zb;
    const double zside0 = has_arch ? za : zb + 0.05;
    /* Bottom and wheel well. */
    out.push_back({0.0, zb});
    under.push_back(1);
    out.push_back({wi, zb});
    under.push_back(1);
    if (has_arch) {
      out.push_back({wi, za});
      under.push_back(1);
      out.push_back({w * 0.97, za});
      under.push_back(1);
    }
    else {
      out.push_back({wi + (w * 0.97 - wi) * 0.5, zb});
      under.push_back(1);
      out.push_back({w * 0.97, zb});
      under.push_back(1);
    }
    /* The side, up to the beltline, then the shoulder and the glasshouse. */
    std::vector<std::pair<double, double>> tmpl;
    for (size_t i = 0; i < side_rel.x.size(); i++) {
      const double u = side_rel.x[i];
      tmpl.push_back({w * side_rel.v[i], zside0 + (zbelt - zside0) * u});
    }
    for (size_t i = 0; i < green_rel.x.size(); i++) {
      const double v = green_rel.x[i];
      tmpl.push_back({w * green_rel.v[i], zbelt + (std::max(roof, zbelt + 0.01) - zbelt) * v});
    }
    /* Clip at the top line: what is above becomes the (crowned) top, towards the centre. */
    double w_top = tmpl.back().first;
    for (size_t i = 0; i + 1 < tmpl.size(); i++) {
      const auto &a = tmpl[i], &b = tmpl[i + 1];
      if (a.second <= zt && b.second >= zt) {
        const double f = (zt - a.second) / std::max(1e-9, b.second - a.second);
        w_top = a.first + (b.first - a.first) * f;
        break;
      }
    }
    if (tmpl.front().second >= zt) {
      w_top = tmpl.front().first;
    }
    int above = 0;
    for (const auto &p : tmpl) {
      if (p.second > zt - crown) {
        above++;
      }
    }
    int k = 0;
    for (const auto &p : tmpl) {
      if (p.second <= zt - crown) {
        out.push_back(p);
      }
      else {
        k++;
        const double y = w_top * (1.0 - double(k) / (above + 1));
        const double t = w_top > 1e-6 ? y / w_top : 0.0;
        out.push_back({y, zt - crown * t * t});
      }
      under.push_back(0);
    }
    out.push_back({0.0, zt});
    under.push_back(0);
  }

  void build(CarMesh &m) const
  {
    std::vector<std::vector<int>> rings;
    std::vector<std::vector<char>> unders;
    std::vector<double> xs;
    for (int i = 0; i <= stations; i++) {
      const double t = double(i) / stations;
      /* Denser at the ends, where the shape turns fastest. */
      const double s = 0.5 - 0.5 * std::cos(M_PI_CAR * t);
      xs.push_back(L * (0.15 * s + 0.85 * t));
    }
    std::vector<std::pair<double, double>> sec;
    std::vector<char> und;
    for (double x : xs) {
      section(x, sec, und);
      std::vector<int> ring;
      /* Right half (-Y), then the left half (+Y) back down, sharing the centre points. */
      for (const auto &p : sec) {
        ring.push_back(m.vert(L / 2 - x, -p.first, p.second));
      }
      std::vector<char> u2(und.begin(), und.end());
      for (int j = int(sec.size()) - 2; j >= 1; j--) {
        ring.push_back(m.vert(L / 2 - x, sec[j].first, sec[j].second));
        u2.push_back(und[j]);
      }
      rings.push_back(ring);
      unders.push_back(u2);
    }
    const int n = int(rings[0].size());
    auto pos = [&](int v) { return &m.co[size_t(v) * 3]; };
    for (size_t i = 0; i + 1 < rings.size(); i++) {
      for (int j = 0; j < n; j++) {
        const int j2 = (j + 1) % n;
        const int a = rings[i][j], b = rings[i][j2], c = rings[i + 1][j2], d = rings[i + 1][j];
        double cx = 0, cy = 0, cz = 0;
        for (int v : {a, b, c, d}) {
          cx += pos(v)[0] / 4;
          cy += pos(v)[1] / 4;
          cz += pos(v)[2] / 4;
        }
        const double x = L / 2 - cx;
        const bool underside = unders[i][j] && unders[i][j2];
        m.face({a, d, c, b}, material(x, cy, cz, half.at(x), underside));
      }
    }
    /* Ends: fans to the middle of the first and last sections. */
    for (int e = 0; e < 2; e++) {
      const std::vector<int> &ring = e == 0 ? rings.front() : rings.back();
      double cx = 0, cy = 0, cz = 0;
      for (int v : ring) {
        cx += pos(v)[0] / n;
        cy += pos(v)[1] / n;
        cz += pos(v)[2] / n;
      }
      const int c = m.vert(cx, cy, cz);
      for (int j = 0; j < n; j++) {
        const int a = ring[j], b = ring[(j + 1) % n];
        const double x = L / 2 - (pos(a)[0] + pos(b)[0] + cx) / 3;
        const int mat = material(x, (pos(a)[1] + pos(b)[1]) / 2, (pos(a)[2] + pos(b)[2] + cz) / 3,
                                 half.at(x), false);
        if (e == 0) {
          m.face({a, b, c}, mat);
        }
        else {
          m.face({b, a, c}, mat);
        }
      }
    }
    /* Mirrors. */
    for (int sy = -1; sy <= 1; sy += 2) {
      const double w = half.at(mirror_x);
      box(m, L / 2 - mirror_x, sy * (w + 0.06), mirror_z, 0.09, 0.08, 0.05, 0);
    }
    /* Wheels: tyre, with the rim on the outside. */
    for (double xa : axles) {
      for (int sy = -1; sy <= 1; sy += 2) {
        wheel(m, L / 2 - xa, sy * track / 2, sy);
      }
    }
  }

  static void box(CarMesh &m, double x, double y, double z, double hx, double hy, double hz, int mat)
  {
    int v[8];
    for (int i = 0; i < 8; i++) {
      v[i] = m.vert(x + ((i & 1) ? hx : -hx), y + ((i & 2) ? hy : -hy), z + ((i & 4) ? hz : -hz));
    }
    m.face({v[0], v[2], v[3], v[1]}, mat);
    m.face({v[4], v[5], v[7], v[6]}, mat);
    m.face({v[0], v[1], v[5], v[4]}, mat);
    m.face({v[2], v[6], v[7], v[3]}, mat);
    m.face({v[0], v[4], v[6], v[2]}, mat);
    m.face({v[1], v[3], v[7], v[5]}, mat);
  }

  void wheel(CarMesh &m, double x, double y, int side) const
  {
    const int seg = 20;
    const double y_out = y + side * tire_w / 2, y_in = y - side * tire_w / 2;
    const double rim = r * 0.64;
    std::vector<int> out, in, rim_ring, rim_in;
    for (int k = 0; k < seg; k++) {
      const double a = 2 * M_PI_CAR * k / seg;
      const double cx = std::cos(a), cz = std::sin(a);
      out.push_back(m.vert(x + r * cx, y_out, r + r * cz));
      in.push_back(m.vert(x + r * cx, y_in, r + r * cz));
      rim_ring.push_back(m.vert(x + rim * cx, y_out, r + rim * cz));
      rim_in.push_back(m.vert(x + rim * cx, y_out - side * 0.03, r + rim * cz));
    }
    for (int k = 0; k < seg; k++) {
      const int k2 = (k + 1) % seg;
      /* Tread, sidewall, rim face (set in a little). */
      if (side > 0) {
        m.face({in[k], in[k2], out[k2], out[k]}, 6);
        m.face({out[k], out[k2], rim_ring[k2], rim_ring[k]}, 6);
        m.face({rim_ring[k], rim_ring[k2], rim_in[k2], rim_in[k]}, 6);
      }
      else {
        m.face({out[k], out[k2], in[k2], in[k]}, 6);
        m.face({rim_ring[k], rim_ring[k2], out[k2], out[k]}, 6);
        m.face({rim_in[k], rim_in[k2], rim_ring[k2], rim_ring[k]}, 6);
      }
    }
    std::vector<int> disc(rim_in), back(in);
    if (side < 0) {
      std::reverse(disc.begin(), disc.end());
    }
    else {
      std::reverse(back.begin(), back.end());
    }
    m.face(disc, 7);
    m.face(back, 6);
  }

  static constexpr double M_PI_CAR = 3.14159265358979323846;
};

static bool read_profile(PyObject *d, const char *key, Profile &p)
{
  PyObject *seq = PyDict_GetItemString(d, key);
  if (seq == nullptr) {
    PyErr_Format(PyExc_KeyError, "car_body: missing '%s'", key);
    return false;
  }
  PyObject *fast = PySequence_Fast(seq, "profile must be a sequence of (x, value)");
  if (fast == nullptr) {
    return false;
  }
  for (Py_ssize_t i = 0; i < PySequence_Fast_GET_SIZE(fast); i++) {
    double a, b;
    if (!PyArg_ParseTuple(PySequence_Fast_GET_ITEM(fast, i), "dd", &a, &b)) {
      Py_DECREF(fast);
      return false;
    }
    p.x.push_back(a);
    p.v.push_back(b);
  }
  Py_DECREF(fast);
  return true;
}

/**
 * car_body(description) -> (co, loop_start, corner_verts, material_index) as float32 / int32
 * buffers. Materials: 0 body, 1 glass, 2 headlight, 3 rear light, 4/5 indicators left/right,
 * 6 tyre and underside, 7 wheel rim.
 */
static PyObject *viz_traffic_car_body(PyObject * /*self*/, PyObject *args)
{
  PyObject *d;
  if (!PyArg_ParseTuple(args, "O!:car_body", &PyDict_Type, &d)) {
    return nullptr;
  }
  CarBody car;
  auto num = [&](const char *k, double def) {
    PyObject *v = PyDict_GetItemString(d, k);
    return v ? PyFloat_AsDouble(v) : def;
  };
  car.L = num("length", 4.7);
  car.roof = num("roof", 1.44);
  car.crown = num("crown", 0.04);
  car.well = num("well", 0.30);
  car.x_ws = num("glass_from", 1.2);
  car.x_rw = num("glass_to", 4.1);
  car.r = num("wheel_radius", 0.33);
  car.track = num("track", 1.58);
  car.tire_w = num("tyre_width", 0.235);
  car.arch_gap = num("arch_gap", 0.045);
  car.mirror_x = num("mirror_x", 1.3);
  car.mirror_z = num("mirror_z", 1.02);
  car.stations = int(num("stations", 120));
  if (!read_profile(d, "top", car.top) || !read_profile(d, "bottom", car.bottom) ||
      !read_profile(d, "half_width", car.half) || !read_profile(d, "belt", car.belt) ||
      !read_profile(d, "side_section", car.side_rel) || !read_profile(d, "glass_section", car.green_rel))
  {
    return nullptr;
  }
  if (PyObject *ax = PyDict_GetItemString(d, "axles")) {
    PyObject *fast = PySequence_Fast(ax, "axles");
    for (Py_ssize_t i = 0; fast && i < PySequence_Fast_GET_SIZE(fast); i++) {
      car.axles.push_back(PyFloat_AsDouble(PySequence_Fast_GET_ITEM(fast, i)));
    }
    Py_XDECREF(fast);
  }
  if (PyObject *zs = PyDict_GetItemString(d, "zones")) {
    PyObject *fast = PySequence_Fast(zs, "zones");
    for (Py_ssize_t i = 0; fast && i < PySequence_Fast_GET_SIZE(fast); i++) {
      CarZone z;
      if (!PyArg_ParseTuple(PySequence_Fast_GET_ITEM(fast, i), "idddddd", &z.mat, &z.x0, &z.x1, &z.z0,
                            &z.z1, &z.r0, &z.r1))
      {
        Py_DECREF(fast);
        return nullptr;
      }
      car.zones.push_back(z);
    }
    Py_XDECREF(fast);
  }
  if (PyErr_Occurred()) {
    return nullptr;
  }
  CarMesh m;
  car.build(m);
  auto bytes = [](const auto &v) {
    return PyBytes_FromStringAndSize(reinterpret_cast<const char *>(v.data()),
                                     Py_ssize_t(v.size() * sizeof(v[0])));
  };
  return Py_BuildValue("(NNNN)", bytes(m.co), bytes(m.loop_start), bytes(m.corner), bytes(m.mat));
}

/** \} */

static PyMethodDef viz_traffic_methods[] = {
    {"simulate",
     viz_traffic_simulate,
     METH_VARARGS,
     "simulate(description, rng, ped_rng=None) -> (cars, walkers)\n\nThe traffic simulation of viz_traffic, in C++."},
    {"car_body",
     viz_traffic_car_body,
     METH_VARARGS,
     "car_body(description) -> (co, loop_start, corner_verts, material_index)\n\n"
     "A car body lofted from its side, plan and section profiles, with arches, wheels and mirrors."},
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
