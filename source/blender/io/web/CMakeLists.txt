# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: GPL-2.0-or-later

set(INC
  .
  intern
  ../common
  ../../editors/include
  ../../makesrna
  ../../render
)

set(INC_SYS
)

set(SRC
  IO_web.cc
  intern/web_export.cc
  intern/web_bake.cc
  intern/web_glb.cc
  intern/web_lightmap.cc

  IO_web.hh
  intern/web_export.hh
  intern/web_bake.hh
  intern/web_glb.hh
  intern/web_lightmap.hh
)

# The viewer page template, built into the binary.
data_to_c_simple(viewer/viewer.html SRC)

set(LIB
  PRIVATE bf::blenkernel
  PRIVATE bf::blenlib
  PRIVATE bf::depsgraph
  PRIVATE bf::dna
  PRIVATE bf::imbuf
  PRIVATE bf::intern::clog
  PRIVATE bf::intern::guardedalloc
  bf_io_common
  PRIVATE bf::windowmanager
  PRIVATE bf::render
  PRIVATE bf::dependencies::optional::openimagedenoise
  PRIVATE bf::dependencies::zlib
)

if(WITH_MESHOPTIMIZER)
  list(APPEND LIB PRIVATE bf::dependencies::optional::meshoptimizer)
endif()

blender_add_lib(bf_io_web "${SRC}" "${INC}" "${INC_SYS}" "${LIB}")
