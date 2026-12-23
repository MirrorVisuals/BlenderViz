/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup pythonintern
 */

#pragma once

#include <Python.h>

namespace blender {

/** The `_viz_street` module: shelters, traffic signals, street lamps and the city bus in C++. */
PyObject *BPyInit__viz_street();

}  // namespace blender
