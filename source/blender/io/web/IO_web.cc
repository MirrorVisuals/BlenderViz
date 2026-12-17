/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup web
 */

#include "BLI_timeit.hh"

#include "IO_web.hh"
#include "web_export.hh"

namespace blender {

bool WEB_export(bContext *C, const WebExportParams *params)
{
  SCOPED_TIMER("Web Export");
  return io::web::export_web(C, *params);
}

}  // namespace blender
