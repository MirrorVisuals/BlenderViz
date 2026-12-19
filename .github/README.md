<!--
Keep this document short & concise,
linking to external resources instead of including content in-line.
See 'release/text/readme.html' for the end user read-me.
-->

BlenderViz
==========

An experimental fork of **Blender 5.3.1** that brings a 3ds Max style modifier workflow to
Blender: editable modeling levels in the modifier stack, UVW Map and Unwrap modifiers, a solid
Extrude Manifold, a Slice Plane, camera tilt correction, a V-Ray style frame buffer with
interactive render and Light Mix, mesh and cylinder lights, quick sun caustics, architectural
sections, decals, 3ds Max style spline drawing (Max Line), a floor generator, a batch camera
renderer, and a few more rendering extras, for architectural visualization.
Experimental and unofficial: not affiliated with the Blender Foundation.

**Versions** (all on the [Releases page](https://github.com/MirrorVisuals/BlenderViz/releases)):

| BlenderViz | Based on | Branch |
| --- | --- | --- |
| **v0.4.0 and newer** | **Blender 5.3.1** | `blenderviz-5.3` |
| v0.1.0 to v0.3.0 | Blender 5.2.5 LTS | `edit-poly-stack` |

What is different from Blender
-----------------------------

### Stable element IDs

Vertices, edges and faces carry stable IDs (hidden attributes such as `.stable_id_point`).
Elements that survive an operation keep their ID; new elements get an ID derived from where
they came from. Subdivision Surface, Mirror and Array follow this rule. Edits stored by ID stay
on the same elements when the modifiers below them change, which is what makes the features
below possible.

### Edit Poly modifier

- **Tab edits a modifier level, not the base mesh.** It edits the active Edit Poly, or the
  nearest Edit Poly below the active modifier. Objects without an Edit Poly modifier or node
  get Blender's usual Edit Mode, so nothing changes until you place one. While you
  edit, the modifiers above stay visible. Tab again stores the edits in the modifier, and the
  base mesh is never changed.
- **Any modeling tool can be used.** Vertex moves are stored as moves. Topology changes
  (delete, extrude, inset, bevel and so on) are stored as a patch anchored to the mesh below.
- **Re-runnable operations.** Extrude, inset and bevel are also logged. If the mesh below
  changes (for example a Subdivision level), they are re-applied to the matching faces.
- **Several levels.** You can stack several Edit Poly levels and edit any of them. Click a level
  (or hover its panel) and press Tab.
- **Element data.** Bevel weights, creases, sharp edges, seams, sharp faces and material
  indices set in a level are stored in it by stable ID, like the moves.
- **Selection passing.** The vertices, edges and faces selected when you leave a level are
  passed up the stack, as with Edit Poly in 3ds Max (see UVW Map: Selected Faces Only and Bevel:
  Selection). They are also in a vertex group, "Edit Poly Selection", so any modifier with a
  vertex group field (Solidify, Displace, Smooth...) can work on the selection.
- **Collapse to Here** (modifier menu) bakes everything up to a modifier into the mesh while
  keeping the stable IDs.

### Edit Poly node (Geometry Nodes)

- **The same edits inside a node tree.** Add it with Shift+A (Mesh > Operations > Edit Poly) at
  any point of a Geometry Nodes tree. It is never added automatically.
- **Tab edits the node.** With the Geometry Nodes modifier active, Tab edits the mesh as it
  arrives at the active Edit Poly node, or else the one closest to the output, with any tool.
  The nodes after it update live. Without Edit Poly nodes, Tab works as before.
- **Stored per object.** The edits are stored in each object's Geometry Nodes modifier (like
  baked data), so objects sharing a node group keep their own edits.
- **Panel.** The Geometry Nodes modifier lists its Edit Poly nodes with what is stored, an
  Edit button and Reset.
- **Selection outputs.** Selected Points / Edges / Faces pass the node's selection on, e.g.
  Selected Edges into a Bevel node's Selection bevels only those edges (live while editing).
- **Tab in the node editor** edits the active Edit Poly node; on other nodes it enters groups
  as before.
- **Mute to switch off.** M on the node turns its edits off (they are kept); Tab skips muted
  nodes.

### UVW Map node (Geometry Nodes)

- **The UVW Map modifier as a node.** Shift+A > Mesh > UV > UVW Map. All the modifier's settings
  (projection, alignment, map channel, material, size modes, tile, offset, flip, gizmo or gizmo
  object) are in a UVW Map section of the Geometry Nodes modifier, stored per object.
- **Selection input** instead of Selected Faces Only, e.g. Selected Faces of an Edit Poly node.
- **Gizmo.** Drawn while the modifier is active; Edit Gizmo, Fit, Center and View Align work as
  for the modifier, and Tab edits the gizmo when the UVW Map node is the active node.
- **Never pauses.** The projection uses positions, so it keeps working whatever the nodes before
  it do.

### UVW Map modifier

- **Projections:** Planar, Box, Cylindrical (with optional Cap), Spherical, Shrink Wrap and Face.
- **Map controls:** X / Y / Z alignment, tile, offset and flip.
- **Size:** from the gizmo, as a Real-World Size (metres per texture tile), or as a Pixel
  Density (px/m for a texture size), with presets for common texture sizes and densities.
- **Material ID:** maps only the faces of one material slot of the object.
- **Map Channel,** as in 3ds Max: 1 is the default UV map, 2 and up are UV maps
  "UVChannel_2" and so on, added when needed. Several UVW Maps on different channels give the
  textures of one material their own sizes. **Connect to Texture** makes the selected texture
  node of the material read the modifier's UV map. Unwrap has the same channel and button.
- **Selected Faces Only:** maps only the faces passed up by the Edit Poly level below.
- **Gizmo:** drawn in the viewport. Tab (or Edit Gizmo) lets you move, rotate and scale it,
  with snapping, and the texture follows live. Fit, Center and View Align are available, and
  the alignment buttons reset the gizmo rotation. With several UVW Maps, Tab over another
  map's panel switches to its gizmo.

### Unwrap modifier

- **Stored UVs:** Tab opens a UV session in the UV Editor, where all of Blender's UV tools work.
  Tab again stores the UVs by stable ID.
- **Follows the stack:** the stored UVs follow the mesh below. Subdivision level up or down,
  Mirror and Array copies all keep their UVs.
- **New faces:** faces added below are either auto-unwrapped and attached to the stored UVs
  around them, or keep the UVs that arrive from below. Either way they are flagged and
  pre-selected in the next session.
- **Quick buttons:** Smart Project, Unwrap and Pack, without a session.

### Bevel modifier: Limit Method Selection

Bevels only the edges (or vertices) selected in the Edit Poly level below.

### Extrude Manifold: solid extrude, as in 3ds Max

On a closed mesh, Extrude Manifold now works on the volume:

- **Pushing faces in** cuts away the volume they pass through. Side walls that end up against
  existing faces disappear, at any depth, and pushing through the mesh opens a hole.
- **Pulling faces out** adds the volume, merging with any part of the mesh it runs into.
- **Open meshes,** or the **Solid** option turned off (in the operator panel), work exactly as
  Blender's Extrude Manifold always did.

It uses the fast Manifold Boolean solver (with the exact solver as a fallback) on the
connected part being edited only. With 50,000 faces it takes about 0.15 s; other parts of the
mesh add almost nothing.

### Add Plane tool

The Add tool in the toolbar (Object and Edit Mode) can draw a plane, like the cube and the
other primitives: drag its base and it is added with the size drawn.

### Max Line: draw splines directly, as the 3ds Max Line tool

Built in (it started as the Max Line extension), always available in Object Mode: the
**Max Line** tools in the toolbar, one group below the Add tools (hold or click the corner for
Line, Curve, Circle, Arc, Rectangle and NGon; a click in the viewport starts drawing, the
options are in the tool settings), **Add > Curve**, and **Shift+Alt+L** for a line. The
**Max Line** panel in the sidebar's Tool tab has the settings.

- **Line** (in C, `editcurve_maxline.cc`): click to place points, joined by straight segments
  (drawn smooth, anti-aliased). Backspace removes the last point, clicking the first point (or C)
  closes the spline, Enter or right-click finishes.
- **Placed like the Add tools:** the same cursor with the grid on the surface or the placement
  plane, and the same settings in the header (Depth, Orientation, Snap To). **Ctrl** toggles
  snapping. The spline takes the space of the object it was drawn on (Max Line settings).
- **Shapes:** Circle, Arc, Rectangle (with corner radius) and NGon, dragged out on the surface or
  plane, all adjustable afterwards in the Adjust Last Operation panel.
- **Edit Mode tools** (sidebar and Control Points menu): **Refine** (click a segment to add a
  point), **Fillet** and **Chamfer** on the selected corners, and **Outline** (a second, offset
  spline in the same object), by dragging in the viewport or by typing the amount.
- The old **maxline** extension is not loaded any more in BlenderViz (it would add everything
  twice): it can be uninstalled.

### Floor Generator, as FloorGenerator for 3ds Max

A modifier (Add Modifier > Generate) and a Geometry Nodes node (Mesh > Operations) that fill the
flat faces of a mesh, a closed curve (a room outline drawn with Max Line) or closed edge loops
with boards or tiles, cut to the edges. Faces in the same plane share the pattern, so it
continues across a floor made of several faces; walls get their own.

- **Patterns:** Standard (running bond with Row Offset), Stacked, Herringbone (Parallel Boards 2:
  double herringbone), Chevron (Angle), Basket Weave (Sub Boards), Hexagon (Radius), Versailles
  (Panel Size: a mitred frame around a diagonal basket weave).
- **Boards:** length and width, each with a minimum and a spread to vary them (Standard and
  Stacked), grout along and across, height, and a bevel (45 degrees, or a width of its own).
- **Variation per board:** rotation, offset along and across, and tilt, each from a minimum to
  a maximum with a spread, kept within the grout unless Overlap allows more; Missing Boards for
  a damaged floor.
- **Placement:** scale, direction, offset and seed of the whole pattern; Weld Threshold drops
  the slivers at the edges.
- **Texturing:** UVs per board (a full board spans 0 to 1) with a UV Rotation (90°: the
  texture runs across the boards), random quarter turns, random flip and offset,
  `board_id` and `board_random` attributes per face (an Attribute node gives each board its own
  color, as MultiTexture does), and Random Materials over the first material slots.

### Slice Plane, as in 3ds Max

- **Plane empty:** Add > Empty > Plane, or the **Add Slice Plane** tool in the Object Mode
  toolbar (drag it on a surface like the Add Plane tool). It is a helper for an infinite plane:
  its size is only for display, and the line from its center is the normal.
- **Mesh > Slice** (also in the right-click menu) in Edit Mode cuts the selected geometry of
  every object in Edit Mode with the selected Plane empties, or with every visible Plane empty
  when none is selected: **Slice** (add edges), **Split** (two parts), **Remove Above** /
  **Remove Below** (Above is the side the normal points to), and the same with **Fill**. The
  cut edges are selected afterwards, as with Bisect. Mode, Fill and threshold can be changed
  in the Adjust Last Operation panel.

### Camera: Tilt Correction

Keeps lines parallel when the camera is tilted (two-point perspective), like a shift lens or
the tilt correction of 3ds Max's Physical Camera. It is in the camera's Lens panel.

- **Automatic:** corrects the camera's own tilt up or down, so vertical lines stay vertical.
  It follows the camera as it moves or is animated. **Amount** sets how much is corrected.
- **Manual:** corrects by the angles given, **Tilt Vertical** and **Horizontal** (for a wall
  seen from the side), whatever the camera's direction.

The point the camera aims at stays in the middle of the frame. The camera's rotation and its
own Shift are not changed. It works in the camera view, Cycles, EEVEE and Workbench, and the
camera can still be tilted with Fly/Walk navigation or Lock Camera to View.

### Cycles: Map Range and Light Falloff on lights

- **Distance limits as light settings**, instead of a Light Path > Map Range node setup. Point,
  spot and area lights get two Cycles panels, both off by default.
- **Map Range:** up to Min Distance there is no falloff (the light is as bright as at Min
  Distance, as Decay Start in 3ds Max); from there it fades to zero at Max Distance, with the
  interpolation types of the Map Range node. No shadow ray is traced beyond Max Distance.
- **To Min / To Max:** the brightness at Min and at Max Distance (1 and 0 by default). Lower
  To Min, or swap them, to change or reverse the fade.
- **Light Falloff:** the Quadratic, Linear and Constant outputs and Smooth of the Light Falloff
  node.
- **Full Visible Surface** keeps the surface of an area light as seen unchanged by them.

### Cycles: Full Visible Surface for area lights

When an area light is seen directly by the camera (or in sharp mirrors and clear glass), this
option shows its whole surface at the brightness it has without Spread. The light it casts
still uses Spread. It is in the light's Beam Shape panel and under Object > Visibility > Ray
Visibility.

### Frame buffer: interactive render (IPR)

The Image Editor header (also the render window) gets the controls of the V-Ray frame buffer:

- **Interactive Render:** renders the Render Result again whenever something in the render
  changes (objects, materials, lights, the camera, the frame, the resolution or the region),
  with the final render settings, so the result can be saved like any render. Persistent Data
  is on meanwhile and Lock Interface off; both are put back when it stops.
- **Pause** holds the render in progress, changes made meanwhile render on resume. **Stop**
  ends it.
- **Resolution %** menu, **Region** render (draw the region on the image: only it renders, the
  rest keeps the previous render) and a **Render** button.
- No black frame between one render and the next, and the display refreshes as in the viewport.

### Batch Camera Renderer

Render setups rendered one after the other: 3D Viewport sidebar > Batch Render, Render >
Batch Camera Renderer, or Render Properties. Built in from the Batch Camera Renderer add-on
(files made with it keep their setups; the add-on is no longer loaded and can be removed).

- **Per setup:** camera, view layer, world, single frame or animation, aspect ratio and
  resolution presets, and objects to exclude. Selecting a setup shows it in the viewport.
- **Collections:** a checklist of all collections of the scene. Unchecked ones are not
  rendered in that setup (nor their child collections) and are hidden in the viewport while
  the setup is active. Shift-click keeps only that collection. No extra view layers needed.
- **Light Mix:** a Light Mix setup saved in the file, or a `.json` exported from Light Mix,
  applied to the setup's view layer for its render (and shown when the setup is selected).
  The mix of the view layer is put back after the batch.
- **Output:** a folder with optional setup, date and view layer sub-folders, file names with
  the setup, camera and view layer, and Save Passes (a file per pass, or a multilayer EXR).
- Duplicate, reorder and hide setups; the batch renders the visible ones and shows the status
  of each. From a script, `bpy.ops.bcr.batch_render()` renders them without a window.

### Cycles: Light Mix, as V-Ray LightMix

Re-balances the light groups of a view layer without rendering again. It is in View Layer
Properties > Light Mix, in a Light Mix tab of the Image Editor, 3D Viewport and Compositor
sidebars, and in a Light Mix button of the Image Editor header.

- **Scan Lights** builds the light groups and assigns them: linked duplicates and collection
  instances share a group, real copies get their own. Options: grouping by object data, name
  prefix or regex, a group prefix, the World, lights inside collection instances, emissive
  objects (per material, per object or one group), and removing unused groups.
- **Per light group:** On/Off, Solo, Value, Exposure and Tint, and Select Objects. A
  **Master** Value, Exposure and Tint applies to all of them.
- **Live everywhere:** in the rendered viewport, in the frame buffer while rendering, and on a
  finished render: changing the mix afterwards mixes the Render Result again in milliseconds
  (from the Combined pass as rendered, which is kept), and runs the compositor again.
- **Denoise Light Groups** (off by default) denoises every light group pass of a finished
  render once, guided by albedo and normal, so even large changes stay clean.
- **Setups:** save the mix under a name in the scene, load it (light groups are matched by
  name), update or remove it, and export or import it as a `.json` file.
- **Bake Mix into Scene** writes the mix into the lights, World and emissive materials.
  **Reset Mix**, **Clear All Light Groups** and **Quick Render** (low samples and resolution,
  just to have something to mix) are there too.
- **From the Light Mix add-on:** Import Light Mix Add-on Mix takes over its settings and
  removes its compositor nodes. Disable the add-on afterwards.

### Cycles: Sky clouds, as the clouds of V-Ray Sun & Sky

World Properties > Clouds (or the Sky Texture node, Single and Multiple Scattering): cirrus as
part of the physical sky, with no objects or volumes, so it renders noise-free and at once.

- **Photo clouds:** real clouds, taken from a photo of the sky, lit by this sky's sun (the same
  clouds at noon, golden hour or sunset). One comes with BlenderViz (Waterkloof Farm, from a CC0
  Poly Haven HDRI); **From HDRI** makes a cloud map out of any HDRI with clouds (the clear sky is
  told apart from the clouds by how much of its blue they hide), packed into the file.
  **Density**, **Photo Shading** (how much of the photo's own light and shade they keep),
  **Rotation**, **Edge Softness** (a gradual falloff instead of cut-out edges) and **Edge
  Detail** (noise only along the edges, so they fray into wisps), and **Detail** with **Detail
  Size**: fine noise on the cloud layer for close-ups,
  finer than the photo, that never adds clouds to clear sky and fades out where it would be
  smaller than a pixel. The sun's glare in the photo is filled with matching clouds from beside
  it. Cloud maps of your own go in `scripts/presets/cycles/cloud_maps`.
- **Procedural cirrus** (no cloud map) as a thin layer about 9 km up, curving with the Earth: the clouds crowd together
  toward the horizon and fade into its haze, as in photos. Detail smaller than a pixel is left
  out, so the horizon doesn't shimmer.
- **Shapes:** long torn bands along the wind with fibres combed through them, or with **Dapple**
  small cloudlets in rows (cirrocumulus, "mackerel sky"). **Amount**, **Density**, **Wind
  Direction**, **Fibre Angle**, **Turbulence** (bends and hooks), **Scale**, **Altitude**,
  **Offset** (animate it for wind) and **Seed**.
- **Lit by the sky's sun as seen from the clouds:** white at noon, golden at sunset, still lit
  just after the sun has set. Ice crystals make them glow toward the sun; the sky above lights
  them from all sides. Thicker parts turn a little grey, and they dim the sun behind them.
- Cycles only (EEVEE shows the sky without them).

### Cycles: Texture Randomizer, as the V-Ray UVW Randomizer

A shader node (Add > Texture > Texture Randomizer) placed before a texture: it gives the
texture coordinates a random offset, rotation, scale and flip, so repeated objects, boards,
tiles or the repeats of a tiled texture don't all look the same.

- **Randomize by** (any combination): Object (each object and instance), Object Index (pass
  index), Element (each unconnected part, such as the boards of the Floor Generator), Face ID
  (material index), Particle, and Stochastic Tiling (each UV tile). A **Seed** changes them all.
- **U/V Offset, Rotation, U/V Scale %:** a From and To range, and Steps for set values (Rotation
  0° to 360° in 4 steps: quarter turns). Separate V Scale, or one scale for both. Random Flip U
  and V.
- **Tile Blend** (with Stochastic Tiling): an Image Texture connected to it blends the edges
  between the tiles, so the seams don't show (it reads the image up to four times).
- A **Random** output (0 to 1, per element/object/tile) to vary colors as well.
- Cycles only, also with Open Shading Language. EEVEE uses the coordinates unchanged.

### Cycles: Mesh Light and Cylinder Light, as in V-Ray

- **Mesh Light** (Object > Mesh Light, Cycles): any mesh, curve or text object becomes a light.
  Its faces emit with the light's color or temperature and its power in watts (spread over the
  surface as for an area light, so a mesh light and an area light of the same size and power
  light the scene the same) or a strength. One sided (along the normals) or double sided,
  visible to the camera or not; the materials are kept for when it is turned off. Light Mix
  scans and bakes it as a light.
- **Cylinder Light** (Add > Light > Cylinder, or Shape: Cylinder of an area light): a tube along
  the light's Z axis that emits all around, like a fluorescent tube or a neon, with a length and
  a radius and its power in watts. Cycles renders it as an emissive tube; EEVEE shows it as a
  rectangle.

### Cycles: Quick Caustics, as V-Ray's quick sun caustics

Sunlight through water onto what is below it, without tracing caustic paths: quick and free of
noise, on CPU and GPU. It is in Material Properties > Settings > Quick Caustics.

- **Strength** (contrast of the pattern), **Depth** (the pattern fades out over this distance
  below the surface) and **IOR** (1.33 for water).
- Shadow rays of the sun and the sky go through the surface. The brightness of the light
  below it comes from how its ripples focus the parallel light of the sun: bright lines where
  they focus it, darker cells where they spread it. A flat surface lets the light through
  evenly, less what it reflects.
- The caustics are sunlight: in the Combined and direct light passes, and in the light group
  of the sun (so the Light Mix and the denoiser handle them).
- The ripples must be geometry (modeled, a Displace or Ocean modifier, or true displacement),
  not bump mapping. Other lights are shadowed by the surface as before.
- **Caustics per material:** Material > Settings > Surface > Caustics (Reflective, Refractive)
  lets the light through or off this material make real caustics while they stay off in Light
  Paths for the rest of the scene, so one pool or glass gets them without their noise everywhere.

### Cycles: Sections, as the ArchViz Clipper

Architectural sections and cut-aways rendered by Cycles, without booleans or changes to the
materials. Add > Section (or Section Box), or the Sections tab of the 3D View sidebar.

- **A section is an empty:** a plane cuts away the side its normal points to, a box its inside
  (Invert keeps the other side, or only the inside of the box). Move or rotate it and the render
  follows at once.
- **The lighting stays:** the camera sees the building cut open, while the sun and the bounced
  light still see the whole building, so the inside stays lit as it is. **Keep Lighting** off
  lets the light in through the cut too.
- **Caps:** the cut of closed objects is filled on the section, with a **Flat Color**, a **Lit
  Color**, the **Object Material** or a **Custom Material**, also where objects touch or overlap
  (a column on the floor, walls meeting at a corner).
- **Targets:** the objects (and collection instances) and collections a section cuts, or every
  object. **Only Camera Rays** keeps reflections and refractions uncut.
- Several sections at once, each with on/off, and **Clean All**. Cycles only for now: Solid
  view and EEVEE do not show the cut yet.

### Cycles: Decals, as V-Ray Decal

A material projected onto the surfaces inside a box, without changing them: signs, labels,
stains, cracks. Add > Decal (Cylindrical, Spherical), or the Decals tab of the 3D View sidebar.

- **A decal is an empty:** it projects along its -Z axis (**Planar**, a cube), wraps around its
  Z axis (**Cylindrical**, as a label on a bottle), or is projected from its center outwards by
  longitude and latitude (**Spherical**, as a print on a ball). **Span** sets how far around a
  cylinder or sphere it goes. Move, rotate and scale it to place it.
- **Any material:** its default UV and generated coordinates are the decal's, so Image
  Textures, procedural textures and Normal Maps follow it. Its alpha shows the surface under
  it; **Opacity** fades the whole decal. The + button makes a material with an Image Texture
  and its alpha.
- **Bump:** **Surface Bump** keeps the bump of the surface under the decal (a sign painted on
  bricks), and the decal's own bump or normal map is added (a recessed or embossed decal).
- **Projection:** **Angle Limit** and **Angle Fade** keep it off the surfaces turned away,
  **Depth Fade** fades it at the ends of the box, **Back Faces** projects through. **Order**
  layers decals over each other.
- **Objects:** exclude objects and collections, or project only on them.
- **Any number of decals:** a BVH of their boxes finds the few around each shading point, so
  thousands of scattered decals (dirt, stains, puddles) render about as fast as a few. With many,
  the sidebar lists only the selected ones.
- Cycles only for now, without displacement.

### Outliner: Sort Collections

With **Sort Alphabetically** on, the collections are sorted by name too, at every level, with
numbers in natural order (Floor 2 before Floor 10); they stay above the objects. **Sort
Collections** (Outliner filter menu, on by default) turns that off to keep your own order of
the collections.

### Preferences: Scene Selector Position

Interface > Editors > **Scene Selector Position** puts the Scene and View Layer selectors at
the left of the Top Bar, before the menus, for layouts with the Outliner on the left. Right
is the default, as in Blender.

### Build

`BUILD_WINDOWS.bat` builds the Cycles CUDA kernels for RTX 50 series cards (sm_120) when
CUDA 12.8 or newer is installed.

### Fixes

- Vulkan: no crash when snapping with Face Midpoint (the snap cursor's midpoint dot).
- No crash in builds with asserts when a move switches to scale or rotate (G then S or R) while
  an add-on holds the running operator: Blender warns and carries on, as release builds do.

Documentation and tests
-----------------------

- **Design notes:** [`doc/edit_poly_stack/`](../doc/edit_poly_stack/).
- **Build and check scripts (Windows):** [`tools/edit_poly_stack/`](../tools/edit_poly_stack/).
  `BUILD_WINDOWS.bat` builds Blender. `RUN_ALL_CHECKS.bat` runs the unit tests and one check
  per feature in background Blender. `BENCHMARK.bat` times the features on big scenes (meshes
  of up to a million faces, 400 objects with full stacks, Extrude Manifold on up to 200,000
  faces) and appends the results to `benchmark_results.txt`.

Status
------

Experimental. Files saved with the new modifiers only open in this build. Known limits are
listed in the design notes.

---

> [!IMPORTANT]
> Cloning from this [GitHub mirror](https://github.com/blender/blender) may cause Git LFS errors. To avoid this, use `GIT_LFS_SKIP_SMUDGE=1` when doing your initial clone.  
> See [the documentation](https://developer.blender.org/docs/handbook/contributing/using_git/#github-mirror) for full instructions.

Blender
=======

Blender is the free and open source 3D creation suite.
It supports the entirety of the 3D pipeline—modeling, rigging, animation, simulation, rendering, compositing,
motion tracking and video editing.

![Blender screenshot](https://code.blender.org/wp-content/uploads/2018/12/springrg.jpg "Blender screenshot")

Project Pages
-------------

- [Main Website](http://www.blender.org)
- [Reference Manual](https://docs.blender.org/manual/en/latest/index.html)
- [User Community](https://www.blender.org/community/)

Development
-----------

- [Build Instructions](https://developer.blender.org/docs/handbook/building_blender/)
- [Code Review & Bug Tracker](https://projects.blender.org)
- [Developer Forum](https://devtalk.blender.org)
- [Developer Documentation](https://developer.blender.org/docs/)


License
-------

Blender as a whole is licensed under the GNU General Public License, Version 3.
Individual files may have a different but compatible license.

See [blender.org/about/license](https://www.blender.org/about/license) for details.
The changes in this fork are under the same license.
