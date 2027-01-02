<!--
Keep this document short & concise,
linking to external resources instead of including content in-line.
See 'release/text/readme.html' for the end user read-me.
-->

BlenderViz
==========

An experimental fork of **Blender 5.3.1** that brings a modifier workflow familiar from other
DCCs to Blender: editable modeling levels in the modifier stack, UVW Projection and Unwrap
modifiers, a solid Extrude Manifold, a Slice Plane, camera tilt correction, a frame buffer with
interactive render and Light Mix, mesh and cylinder lights, sun caustics, architectural
sections, decals, direct spline drawing (Bezier Line), a floor generator, a batch camera renderer, and a
few more rendering extras, for architectural visualization.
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

### Edit Mode modifier

- **Tab edits a modifier level, not the base mesh.** It edits the active Edit Mode modifier, or the
  nearest Edit Mode modifier below the active modifier. Objects without an Edit Mode modifier or node
  get Blender's usual Edit Mode, so nothing changes until you place one. While you
  edit, the modifiers above stay visible. Tab again stores the edits in the modifier, and the
  base mesh is never changed.
- **Any modeling tool can be used.** Vertex moves are stored as moves. Topology changes
  (delete, extrude, inset, bevel and so on) are stored as a patch anchored to the mesh below.
- **Re-runnable operations.** Extrude, inset and bevel are also logged. If the mesh below
  changes (for example a Subdivision level), they are re-applied to the matching faces.
- **Several levels.** You can stack several Edit Mode levels and edit any of them. Click a level
  (or hover its panel) and press Tab.
- **Element data.** Bevel weights, creases, sharp edges, seams, sharp faces and material
  indices set in a level are stored in it by stable ID, like the moves. So are vertex weights,
  colors, UV maps and other attributes.
- **Selection passing.** The vertices, edges and faces selected when you leave a level are
  passed up the stack, as in other DCCs (see UVW Projection: Selected Faces Only and Bevel:
  Selection). They are also in a vertex group, "Edit Mode Selection", so any modifier with a vertex group field (Solidify, Displace, Smooth...) can work on the selection.
- **Collapse to Here** (modifier menu) bakes everything up to a modifier into the mesh while
  keeping the stable IDs.

### Edit Mode node (Geometry Nodes)

- **The same edits inside a node tree.** Add it with Shift+A (Mesh > Operations > Edit Mode) at
  any point of a Geometry Nodes tree. It is never added automatically.
- **Tab edits the node.** With the Geometry Nodes modifier active, Tab edits the mesh as it
  arrives at the active Edit Mode node, or else the one closest to the output, with any tool.
  The nodes after it update live. Without Edit Mode nodes, Tab works as before.
- **Stored per object.** The edits are stored in each object's Geometry Nodes modifier (like
  baked data), so objects sharing a node group keep their own edits.
- **Panel.** The Geometry Nodes modifier lists its Edit Mode nodes with what is stored, an
  Edit button and Reset.
- **Selection outputs.** Selected Points / Edges / Faces pass the node's selection on, e.g.
  Selected Edges into a Bevel node's Selection bevels only those edges (live while editing).
- **Tab in the node editor** edits the active Edit Mode node; on other nodes it enters groups
  as before.
- **Mute to switch off.** M on the node turns its edits off (they are kept); Tab skips muted
  nodes.

### UVW Projection node (Geometry Nodes)

- **The UVW Projection modifier as a node.** Shift+A > Mesh > UV > UVW Projection. All the modifier's settings
  (projection, alignment, map channel, material, size modes, tile, offset, flip, gizmo or gizmo
  object) are in a UVW Projection section of the Geometry Nodes modifier, stored per object.
- **Selection input** instead of Selected Faces Only, e.g. Selected Faces of an Edit Mode node.
- **Gizmo.** Drawn while the modifier is active; Edit Gizmo, Fit, Center and View Align work as
  for the modifier, and Tab edits the gizmo when the UVW Projection node is the active node.
- **Never pauses.** The projection uses positions, so it keeps working whatever the nodes before
  it do.

### UVW Projection modifier

- **Projections:** Planar, Box, Cylindrical (with optional Cap), Spherical, Shrink Wrap and Face.
- **Map controls:** X / Y / Z alignment, tile, offset and flip.
- **Size:** from the gizmo, as a Real-World Size (metres per texture tile), or as a Pixel
  Density (px/m for a texture size), with presets for common texture sizes and densities.
- **Material ID:** maps only the faces of one material slot of the object.
- **Map Channel,** as in other DCCs: 1 is the default UV map, 2 and up are UV maps
  "UVChannel_2" and so on, added when needed. Several UVW Projections on different channels give the
  textures of one material their own sizes. **Connect to Texture** makes the selected texture
  node of the material read the modifier's UV map. Unwrap has the same channel and button.
- **Selected Faces Only:** maps only the faces passed up by the Edit Mode level below.
- **Gizmo:** drawn in the viewport. Tab (or Edit Gizmo) lets you move, rotate and scale it,
  with snapping, and the texture follows live. Fit, Center and View Align are available, and
  the alignment buttons reset the gizmo rotation. With several UVW Projections, Tab over another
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

Bevels only the edges (or vertices) selected in the Edit Mode level below.

### Extrude Manifold: solid extrude, as in other DCCs

On a closed mesh, Extrude Manifold now works on the volume:

- **Pushing faces in** cuts away the volume they pass through. Side walls that end up against
  existing faces disappear, at any depth, and pushing through the mesh opens a hole.
- **Pulling faces out** adds the volume, merging with any closed part of the mesh it runs into.
- **Hollow meshes** open up when a face is pushed into the empty space inside. Pushing never cuts
  other, separate parts of the mesh.
- **Only faces that change are replaced:** materials, UVs, weights, shape keys and marks stay.
- **Open meshes,** or the **Solid** option turned off (in the operator panel), work exactly as
  Blender's Extrude Manifold always did.

It uses the fast Manifold Boolean solver on the part being edited only. With 50,000 faces it
takes about 0.2 s; other parts of the mesh add little.

### Add Plane tool

The Add tool in the toolbar (Object and Edit Mode) can draw a plane, like the cube and the
other primitives: drag its base and it is added with the size drawn.

### Bezier Line: draw splines directly, as in other DCCs

Built in (it started as an extension), always available in Object Mode: the
**Bezier Line** tools in the toolbar, one group below the Add tools (hold or click the corner for
Line, Curve, Circle, Arc, Rectangle and NGon; a click in the viewport starts drawing, the
options are in the tool settings), **Add > Curve**, and **Shift+Alt+L** for a line. The
**Bezier Line** panel in the sidebar's Tool tab has the settings.

- **Line** (in C, `editcurve_bezier_line.cc`): click to place points, joined by straight segments
  (drawn smooth, anti-aliased). Backspace removes the last point, clicking the first point (or C)
  closes the spline, Enter or right-click finishes.
- **Placed like the Add tools:** the same cursor with the grid on the surface or the placement
  plane, and the same settings in the header (Depth, Orientation, Snap To). **Ctrl** toggles
  snapping. The spline takes the space of the object it was drawn on (Bezier Line settings).
- **Shapes:** Circle, Arc, Rectangle (with corner radius) and NGon, dragged out on the surface or
  plane, all adjustable afterwards in the Adjust Last Operation panel.
- **Edit Mode tools**, in a floating panel in the corner of the 3D Viewport that shows by itself
  while a curve is in Edit Mode (also in the sidebar and the Control Points menu): **Refine**
  (click a segment to add a point), **Fillet** and **Chamfer**, and **Outline** (a second, offset
  spline in the same object).
- **Fillet, Chamfer and Outline act live:** select corners or splines and drag the value; the
  result follows the drag (Shift for fine steps, a click without dragging to type it). When you
  let go the value goes back to 0 and the result is ordinary points, as with spinners in other
  DCCs. Outline offsets in the spline's own plane, so it also works on lines drawn on a wall;
  Center and Close Ends exclude each other.
- **Shapes** show the same placement grid on the surface as the Line, with Depth, Orientation
  and Snap To in the header.
- The extension it started as is not loaded any more in BlenderViz (it would add everything
  twice): it can be uninstalled.

### Floor Generator

A modifier (Add Modifier > Generate) and a Geometry Nodes node (Mesh > Operations) that fill the
flat faces of a mesh, a closed curve (a room outline drawn with Bezier Line) or closed edge loops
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
- **Texturing:** UVs per board (a full board spans 0 to 1) with random flip and offset,
  `board_id` and `board_random` attributes per face (an Attribute node gives each board its own
  color), and Random Materials over the first material slots.

### Scatter: forests, plants and rocks over surfaces, as scatter tools in other DCCs

A built-in scatter (`MOD_scatter.cc` with its sidebar in `viz_scatter.py`), not an add-on.
Work in the **Scatter** tab of the 3D Viewport sidebar (N): select the items, then the surface
(active), and click **New Scatter** (also Add > Scatter). The scatter is an object with the
Scatter modifier, which places instances, so large scatters stay light.

- **Modes:** Area (fill the areas or surfaces), Path (along the include curves at a spacing, or one
  item on every point of the curves; rows, side offset, random spacing, align to the path; with
  several rows, Side grows them from the middle of the path to its left or right) and
  Reference (one item on every object of a marker collection, optionally with its rotation and
  scale). Path and Reference items stay at the curve or marker, or drop onto the surfaces.
- **Geometry:** objects or collections, each with a probability, scale, Z offset and collision
  radius, and Disabled (keeps its share as gaps). Global Scale.
- **Distribution:** Layout Random: density in items per square meter, randomness (grid to random);
  or Layout Grid: rows and columns at a spacing in X and Y, with a row shift (0.5 staggers the rows,
  for bricks or triangular planting), an angle, jitter and an offset, anchored at the scatter
  object: orchards, vineyards, plantations, lamp posts, tiles. A seed, Max
  Items; a distribution map (an image laid over the plane, with size, offset, rotation, threshold,
  or used as a density map); collisions with a radius factor. The positions come from a grid
  anchored at the scatter object, each with its own random values, so adding an area or a surface
  does not shuffle the items elsewhere.
- **Areas:** curves (closed: their inside, open: a band of the thickness along them) and meshes
  (their footprint, with a margin), each Include or Exclude; Boundary Check by point or by the
  item's whole radius. Side moves the band of an open curve to one side of it (a hedge along one
  edge of a road). Override gives an include area its own density, scale and set of items, so one
  scatter can have a denser corner with only some of its plants.
- **Avoid:** other scatters this one keeps clear of, each with a margin: no grass under the rocks
  or bushes of another scatter. Each item's size comes from its collision radius and scale
  (`scatter_radius`).
- **Patterns:** Distribution > Pattern offers built-in tileable maps with thumbnails, as the
  standard bitmaps in other DCCs: Dense, Scattered, Very Scattered, Small Groups, Large Patches,
  Clearings, Random Bands, Rows and Natural Density (a density map). Each comes with a sensible
  Size (how often it repeats) and is packed into the file; switching keeps the scale you set.
  Full takes the pattern away; any image can still be used instead. Invert swaps black and
  white; Fill the Opposite Part makes a second scatter with the selected objects on the inverted
  pattern (same areas, surfaces and size), so two kinds of items share the ground without overlap.
- **Painted areas:** one paint layer with two brushes. Paint Include paints where items go, Paint
  Exclude where they do not; the latest stroke wins, so either one paints back over the other, and
  Ctrl erases back to no paint. While painting, the other button switches the brush and the same
  button stops; F and a mouse move, [ and ], Ctrl+wheel or Brush Size change the size, and the
  sidebar keeps working. The paint is kept as dabs in stroke order; falloff works from the painted
  edge too. Place Items works the same way, and dragging after a click turns the new item.
  The + and x buttons of the list add the selected curves or meshes as include or exclude areas.
- **UV mode** (Surfaces): spread the items over the surfaces themselves by their UVs, along their
  normals: walls, round and overhanging shapes. The density stays per square meter; the
  distribution map covers one UV tile.
- **Surfaces:** meshes the items drop onto, along the scatter's -Z; Direction from the surface
  normal to straight up; altitude and slope limits. Without include areas the surfaces are the
  area.
- **Diversity:** Random (by probability) or Clusters: natural patches of the same item, with size,
  roughness (ragged borders), blurry edge (neighbouring patches mix) and noise (random items in
  between).
- **Falloff:** fewer (density) and/or smaller (scale, or height only) items near the edges of include
  curves and around exclude curves, over a distance, each with an editable curve and a strength.
- **Transform:** random translation, rotation and scale per axis, Lock Aspect Ratio. Look At turns
  every item around its up axis to face the camera or an object (cards, billboards, sunflowers).
- **Camera:** the scene camera or a chosen one. Limit to Visibility keeps only what the camera sees
  (with an expand margin, and items within the back offset behind it, for shadows), Far Clipping
  drops items beyond a distance, Distance Density and Scale thin out or resize items between a
  start and an end distance, and LOD swaps each item for its LOD object beyond the LOD distance.
  In renders only, unless Also in Viewport is on.
- **Material:** every instance gets a tint (`scatter_color`): a random color between Tint A and B,
  with random hue, saturation and brightness, and a strength. Tint Materials multiplies the items'
  Base Color by it (the source objects keep their color), or use an Attribute node (Instancer,
  scatter_color) yourself.
- **Items Editor:** Edit Items turns the items into objects (linked to the items' data) to move,
  rotate, scale, delete or duplicate one by one; Place Items clicks the active item onto the
  surfaces; Finish stores them as hand placed items, which no longer follow the generator settings
  until Back to Generated.
- **Proxy display:** items are instances (each mesh is stored once, every item is only a
  transform), and Display > Viewport: Proxy draws each one as a light stand-in of about 100 faces
  that follows its outline, or as its LOD object when it has one; renders use the full items.
  A new scatter with an item over 50,000 faces starts in Proxy. Cast Shadows switches the
  scatter's shadows off for renders.
- **Shadows:** Cast Shadows per item (off for grass and ground cover) and Shadow Distance (only
  items near the camera cast shadows), for Cycles: the scatter marks those items with a
  `scatter_shadow` instance attribute that Cycles reads when it syncs the instances.
- **Effects:** rules that change the density or scale of the items by what they read at each item:
  distance to an object (a mesh's surface, a curve, or an origin), distance to the area edge,
  distance to the camera, altitude, slope or noise, mapped from a From..To range to two values.
  For example: no items on a path, smaller plants on steep ground, patches of big and small.
- **Animation:** Make Animation Variants copies an animated item a few times with its timing
  shifted (object, armature and shape key actions through NLA, Alembic caches through their frame
  offset, Wave modifiers), and scatters them together so the items do not move in step.
- **Library:** ready-made setups at the top of the Scatter tab, with thumbnails: Meadow, Lawn,
  Wildflower Field, Forest Floor, Young Forest, Shrub Border, Rocky Ground and Orchard. A setup is
  one or more scatters (layers) with their settings, effects, patterns and avoid links: select
  the ground (and curves for areas or paths) and click Scatter Setup. Apply Settings copies one
  layer's settings onto the scatter you have. Save Setup keeps your own scatters as a setup with a
  thumbnail from the viewport, and their items in a .blend next to it, so they work in any file.
  The setups are .json files in `scripts/startup/viz_scatter_setups` (written by
  `make_setups.py`) and in the user's `datafiles/scatter_setups` folder.
- **Models:** real plants, trees and rocks from Poly Haven (CC0): grass, flowers, ferns, shrubs,
  young firs and pines, trees, rocks, stumps and debris. They are downloaded through the Poly
  Haven API the first time a setup needs them (in the background, with progress, and only the
  models missing), then kept in `datafiles/blenderviz_nature` for every later file, so BlenderViz
  itself stays small. Each variant becomes an item and its lighter LOD its stand-in; the parts
  Poly Haven's generators use (trunks, leaf cards, twigs) are left out. Add from Library (under the
  items) adds a single model. Models: Powered by Poly Haven.
- **Make Real:** turns the items into real objects in a collection and switches the scatter off.
- **Display:** the viewport shows a percentage of the items, at most a maximum, as the items, boxes
  or points; renders always use all of them in full. Each instance has `scatter_item` and
  `scatter_random` attributes for materials.

### Ivy: draw a stroke and ivy grows from it

`viz_ivy.py`, in the Scatter tab (Draw Ivy) and Add > Ivy. Drag over walls, fences, rocks or trees:
the stroke is the main vine, following the surfaces under it, and side branches grow from it by
simple rules: they keep their direction, climb, cling to the nearest surface, slide along what
they run into and hang down where nothing holds them. Three- and five-lobed ivy leaves sit along
the stems, facing away from the surface, each with a random value (`ivy_random`) for its color.
The ivy is one mesh object; its strokes are kept on the object (in its own space, so moving it
moves them), and every setting grows it again live:
- Growth: Branch Length, Branches, Sub-Branches, Climb, Cling, Wander, Gravity (pulls every branch
  down, for ivy that hangs like a curtain) and Hang (droop where nothing holds a branch).
- Stems: thickness and color.
- Leaves: shape (Ivy with three and five lobes, Heart, Round, Long, or your own mesh object: +Y
  along the leaf, +Z its front, the origin at the stalk), size, density, size random, and colors
  A and B (each leaf a random mix).
- Flowers & Fruit: Flowers (five petals, facing out), Grapes (bunches hanging straight down, not
  on stems lying on the ground), Berries, or your own object (hanging from its origin along -Z, or
  facing out), with density, size and color.
- Colors are stored per face (`ivy_color`), so every ivy has its own while the materials (Ivy
  Stem, Leaf, Petal, Fruit, Flower Center) are shared.
The surfaces are read once and kept while they do not change, so changing a setting regrows
the ivy without reading the scene again. Draw Ivy with an ivy selected adds strokes to it; Remove Last Stroke
takes one back.

### Slice Plane, as in other DCCs

- **Plane empty:** Add > Empty > Plane, or the **Add Slice Plane** tool in the Object Mode
  toolbar (drag it on a surface like the Add Plane tool). It is a helper for an infinite plane:
  its size is only for display, and the line from its center is the normal.
- **Mesh > Slice** (also in the right-click menu) in Edit Mode cuts the selected geometry of
  every object in Edit Mode with the selected Plane empties, or with every visible Plane empty
  when none is selected: **Slice** (add edges), **Split** (two parts), **Remove Above** /
  **Remove Below** (Above is the side the normal points to), and the same with **Fill**. The
  cut edges are selected afterwards, as with Bisect. Mode, Fill and threshold can be changed
  in the Adjust Last Operation panel.

### Lighting toolbar, Light Lister and Camera Lister, as in other DCCs

One-click buttons in the 3D Viewport header (Object Mode), like the lighting toolbars of
other DCCs. They are also in the sidebar's **Lighting** tab, and
**View > Lighting Toolbar** hides them.

- **Camera from View:** a camera that sees what the viewport sees: position, direction and
  focal length (an orthographic view gives an orthographic camera). It becomes the active
  camera. Looking through a camera copies that camera.
- **A button per light:** Point, Spot, Sun, and a button per area light shape: Square,
  Rectangle, Disk, Ellipse and Cylinder (a tube, like a fluorescent tube). Lights go to the
  3D cursor; **Place: From View** (in the Adjust Last Operation panel) puts the light at the
  viewpoint, pointing where you look. **Mesh Light** turns the active mesh into a light.
- **Material Preset** dropdown: a new material with a ready node setup for the selected
  objects (into their active slot), in four columns: General (Principled, Blend, Emission,
  Hair, Two-Sided, Subsurface, Curvature Wear, Random Color), Glass & Water (Glass, Tinted,
  Frosted, Diamond, Ice, Water, Ocean), Metal (Metal, Chrome, Gold, Copper, Aluminium, Bronze,
  Brushed Bronze, Rusted Metal, Car Paint) and Surfaces (Plastic, Rubber, Ceramic, Wall Paint,
  Concrete, Marble, Wood, Carpet, Velvet, Leather). Textures are procedural and sized in meters
  (Object coordinates). Curvature Wear finds the edges with ambient occlusion (Cycles).
- **Light Lister:** every light of the scene in one table: viewport and render visibility,
  name, color (or temperature), power, exposure, size (or radius, sun angle, spot angle) and
  shadow. Clicking a row selects the light.
- **Camera Lister:** every camera: active camera, name, type, focal length (or orthographic
  scale), sensor, clipping and depth of field. **Look Through** views the selected camera.
- **Dome Light** (Cycles): an HDRI World placed by a sphere empty, like the dome lights of
  other DCCs. The button asks for the HDRI and makes a World of its own (the previous World is
  kept). Move the dome to set the projection center, rotate it to turn the HDRI, scale it (or
  set Radius) for the dome size. Settings in World Properties > Dome Light and the Lighting tab.
  - **Infinite:** a normal World that turns with the dome.
  - **Finite:** the HDRI is on a sphere of the dome radius, so the view and the light shift
    with the position, as inside a real dome.
  - **Ground Projection:** a flat ground at the Ground Height under a hemisphere of the dome
    radius, as if the photo was taken from the dome's position (put the dome at the height the
    photo was shot from, 1.7 m by default). Objects stand on the photo's ground instead of
    floating over it.
  - **Shadow Catcher Ground:** with Ground Projection, the dome comes with a disc on the ground
    (Add Shadow Catcher adds one later) that catches the objects' shadows. Only the camera sees
    it: reflections and bounce light still see the projected ground.
  - The projection is done in the Cycles kernel for camera rays, reflections and lighting.
    EEVEE shows a normal World.

### Camera: Tilt Correction

Keeps lines parallel when the camera is tilted (two-point perspective), like a shift lens or
the tilt correction of physical cameras in other DCCs. It is in the camera's Lens panel.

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
  Distance, like Decay Start in other DCCs); from there it fades to zero at Max Distance, with the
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

The Image Editor header (also the render window) gets the controls of the frame buffers of other renderers:

- **Interactive Render:** renders the Render Result again whenever something in the render
  changes (objects, materials, lights, the camera, the frame, the resolution or the region),
  with the final render settings, so the result can be saved like any render. Persistent Data
  is on meanwhile and Lock Interface off; both are put back when it stops.
- **Pause** holds the render in progress, changes made meanwhile render on resume. **Stop**
  ends it.
- **Resolution %** menu, **Region** render (draw the region on the image: only it renders, the
  rest keeps the previous render) and a **Render** button.
- No black frame between one render and the next, and the display refreshes as in the viewport.

### Cycles: Light Mix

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

### Cycles: Light Bake for real-time engines (experimental)

Render Properties > **Light Bake for Real Time**. Bakes the light of every light group into its own
picture, so an engine or a web page can still dim and switch the lights of a baked scene. Code in
`scripts/startup/viz_light_bake.py`.

- **One picture per light group** (half float EXR, all objects in one atlas): the groups of Light
  Mix, or Sun, Lights, Emission (glowing materials) and World where nothing is assigned. In the
  engine: `base colour * (slider 1 * picture 1 + slider 2 * picture 2 + ...)`.
- **Meshes** as FBX or glTF, with modifiers applied. The second UV map is for the light.
  `light_bake.json` lists the pictures, the lights in each and what was not baked.
- **Runs in the background** on a temporary copy: the scene is not changed, work goes on meanwhile.
- **Sun: Bounce Light Only** for engines that draw the sun and its shadow in real time.
- **Not baked:** glass, objects with instances (scatters) and objects above **Max Faces**. They
  still give shadow and bounce light.
- **Known limits:** one atlas of up to 8192 px for everything; light only, no reflections and no
  direction for normal maps; materials that use Object or Generated coordinates bounce a slightly
  different colour; light linking is ignored on baked objects; dim corners need more than the
  default 256 samples. The engine material is up to you.

### Cycles: DEYES denoiser for animations (experimental)

Render Properties > **DEYES Animation Denoiser**. Renders the frame range with few samples and cleans it
with [DEYES](https://github.com/vibe007/DEYES) by Vaibhav Vavilala and D. A. Forsyth, which also looks at
the frames before and after. Code in `scripts/startup/viz_deyes/`.

- **Result:** `denoised/` with linear EXR frames, `png/` with the color management of the scene, and
  `frames/` with the noisy frames, for **Denoise Again** with the other model. About 80 MB a frame in Full HD.
- **Runs in the background** on a temporary copy: the scene is not changed. With Overwrite off in the
  output settings, a stopped render goes on where it was.
- **Cleaner in fog, grass and depth of field:** albedo and normal go through Open Image Denoise first.
- **Measured** on one exterior with a moving camera, 4 samples, PSNR against a clean render: OptiX 30.3,
  Open Image Denoise 30.7, DEYES 32.6, with about half the flicker. In a simple scene with moving objects
  DEYES and Open Image Denoise were equal.
- **Graphics memory:** Best needs about 8 GB in Full HD and 14 GB in 2560 x 1440, and does not fit in
  32 GB in 4K. Light needs 20 GB in 4K.
- **Known limits:** perspective cameras only; no motion blur, no transparent background, no compositing
  (use the EXR frames for that). Moving instances and bending objects work, their depth is estimated.

DEYES is not part of BlenderViz. The code is Apache 2.0, the models are under the DINOv3 License of Meta:
read it before you use them. To install it on Windows with an NVIDIA card, Git and Python 3.11:

```
git clone https://github.com/vibe007/DEYES
cd DEYES
py -3.11 -m venv venv
venv\Scripts\pip install torch==2.9.1 torchvision==0.24.1 --index-url https://download.pytorch.org/whl/cu128
venv\Scripts\pip install transformers==4.57.3 numpy "OpenEXR>=3.3"
```

Then put `deyes_default.pt` and `deyes_interactive.pt` from the
[models page](https://huggingface.co/vv1233/DEYES) into the folder `weights`, and choose the DEYES folder
in the panel.

`scripts/startup/viz_deyes/run.py` works without Blender. The top of the file describes the frames it
reads, for use with other renderers.

### Cycles: Sky clouds

World Properties > Clouds (or the Sky Texture node, Single and Multiple Scattering): cirrus as
part of the physical sky, with no objects or volumes, so it renders noise-free and at once.

- **Photo clouds:** real clouds, taken from a photo of the sky, lit by this sky's sun (the same
  clouds at noon, golden hour or sunset). Seven come with BlenderViz (six from Sentinel-2
  satellite images, one from a CC0 Poly Haven HDRI); **From HDRI** makes a cloud map out of any HDRI with clouds (the clear sky is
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

### Cycles: Texture Randomizer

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

### Cycles: Mesh Light and Cylinder Light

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

### Cycles: Sun Caustics

Sunlight through water onto what is below it, without tracing caustic paths: quick and free of
noise, on CPU and GPU. It is in Material Properties > Settings > Sun Caustics.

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

### Cycles: Sections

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

### Cycles: Decals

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

### Mesh Blend: blend materials where meshes meet

A soft transition between two materials where objects touch or cut into each other: a rock
sunk into the ground, a wall meeting the floor, a log on sand. Two nodes, with the same
controls: **Distance**, **Falloff** (0 is a hard edge, 1 fades over the whole distance) and
**Falloff Type** (Linear, Smooth, Sphere, Sharp). They output a 0..1 **Factor** for a Mix in
the material.

- **Shader node** (Add > Input > Mesh Blend): no modifier and no dense mesh needed. Cycles
  traces a few short rays around each shading point (**Samples**) and ignores the object's own
  surface. EEVEE ray-casts in screen space, so it only finds objects visible on screen.
- **Geometry Nodes node** (Add > Geometry > Sample > Mesh Blend): the distance to a Target mesh
  (Object Info, Relative) per vertex. Store the Factor as an attribute and read it with an
  Attribute node in the material. Exact, the same from every view, works in every engine and can
  be baked or exported, but the edge is only as fine as the mesh. Also outputs the Distance and
  the closest Position on the target.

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

### 360 Tour Editor: panoramas as a web virtual tour

Editor Type menu > **360 Tour Editor**. A node editor for web virtual tours made from any 2:1
equirectangular images (renders from any renderer), independent of the scene. Publish them to
your own free website in one click and share or embed them for clients. Code in
`scripts/startup/viz_tour` (`__init__.py` the editor, `viewer.html` the web viewer).

**Building a tour** (sidebar, Tour tab)
- **Import Panoramas:** one Panorama node per image of a folder, with a thumbnail.
- **Connect nodes** to make hotspots. Every connection has its own socket, with a free one
  always at the end; the arrow toggle on a connection makes it two-way (a hotspot back) or
  one-way. Hotspots can also be added and removed in the Panorama panel.
- **360 View** (header or Ctrl+Tab): look around the active panorama (drag, wheel zoom), drag
  hotspots and info points into place, double-click a hotspot to walk to it. The sidebar stays
  usable: the **Panoramas** list and the arrow on each hotspot switch panorama without leaving
  the view. Set Start View and Plan North from the current view.
- **Info points:** a title and text (HTML allowed) that open in a side panel.
- **Floor Plan:** choose a plan image (Tour Settings), click to pin the active panorama. Shown as
  a minimap in the viewer, turned to each panorama's north.
- **Style** (Tour Settings): Modern (glass rings, pulse), Classic (walking arrows, serif, solid
  bars) or Minimal (thin rings, no boxes). Changes hotspots, info points, title and controls; the
  360 View in Blender draws the same hotspots.
- Also in Tour Settings: title, accent colour, logo, autorotate, gyroscope / VR, image size and
  JPEG quality. The active node is the start panorama.

**Viewing and publishing**
- **Preview in Browser** exports to a temporary folder and opens it, served on this computer.
  **Export** writes the static site (`index.html`, `tour.json`, `panos/`, `thumbs/`) for any web
  host. The viewer library loads from a public CDN.
- **Publish Online:** one click. The first time it asks you to sign in to GitHub (free account),
  then makes the repository, uploads the tour and turns on its website (GitHub Pages). Publishing
  again uploads only the changes; the bin button takes a tour off the web. Needs Git installed.
- **Client sites:** **Account** and **Site** choose where a tour goes (dropdowns of your account,
  your organisations and accounts that invited you, and their repositories, tour sites first).
  Each site is a repository with a home page of its tours: `https://<account>.github.io/<site>/`,
  a tour at `.../<site>/<tour>/` (Web Name in Tour Settings). Empty Site: `tours`.
- **Account area:** shows who is signed in, with Sign in / Switch.
- **Use Existing Repository** (Tour Settings) adds a tour folder to a repository made elsewhere
  (for example a client's, after they invite you), using its Pages branch and folder and leaving
  everything else alone. **Own Repository** publishes to any other git host.
- **Safety:** it never writes into a repository it didn't make (unless you tick Use Existing), and
  asks before replacing an online tour with the same name (**Replace Online Tour**, for a tour
  published from another file or before saving). Tours on free GitHub websites are public.
- **Share / Embed:** Copy Link and Copy Embed Code (an iframe for a client's website) in the
  sidebar after publishing; every tour card on a site's home page has Share and Embed buttons.
- Test: `tests/python/bl_viz_tour_editor.py <panorama folder> <output folder>` (ends with
  `RESULT: ALL PASSED`).

### Import: AutoCAD DWG

File > Import > **AutoCAD DWG** (.dwg, .dxf), or drag a file into the 3D Viewport. Built in
(`scripts/startup/viz_dwg_import`), it reads the drawing with the bundled ezdxf library.

- **DWG through the ODA File Converter,** a free program from the Open Design Alliance that
  each user installs once (it may not be redistributed). The first import without it opens a
  window with a link to the download, and carries on once it is installed. Its location is in
  Preferences > File Paths > Applications > **ODA File Converter**, found automatically in the
  usual install folders. DXF files import without it.
- **Options:** mesh or curves, text, dimensions, hatches, points, paper space, blocks as
  instances or exploded, external references, units and placement. The options of the last
  import are remembered between sessions.

### Import: SketchUp (.skp)

File > Import > **SketchUp (.skp)**, or drag a file into the 3D Viewport. Built in
(`scripts/startup/viz_skp_import`), it reads the file with the bundled openskp library (MIT), so
neither SketchUp nor its SDK is needed.

- **Faces** become triangles (holes included), or single polygons where they have no holes
  with Triangulate off. Soft and smooth edges shade smooth, the others stay crisp.
- **Materials and textures** come with their color, opacity and texture placement as UVs; the
  images are packed into the .blend file.
- **Components** share one mesh between their copies; groups and components keep their nesting
  as parented objects, and a component painted as a whole passes its material to its faces.
- **Tags** become collections (hidden tags start hidden), **scenes** become cameras.
- **Units**: File Units is Automatic by default, which keeps the model's real size from the
  unit it is drawn in (meters, millimeters, inches, ...). Picking a unit instead reads the
  lengths as that unit, for a model drawn at the wrong scale. Match Scene Units follows the
  scene's Unit Scale, so a model keeps its size in a scene where one unit is a millimeter.
- Everything goes in a collection named after the file, under an empty that moves it all.
  The import options are remembered between sessions.

### Import and Export: 3D Studio (.3ds)

File > Import and File > Export > **3D Studio (.3ds)**, or drag a file into the 3D Viewport.
Built in (`scripts/startup/viz_3ds`), without other libraries.

- **Import** reads meshes with their materials, textures, UVs and smoothing groups, the hierarchy
  with pivots, dummies (as empties) and instances (sharing one mesh), cameras and lights.
  Vertices split along UV seams are joined again (Merge Vertices). Textures are looked for next to
  the file and in its subfolders. Animation is not read: objects take their first pose.
- **Export** writes what the viewport shows, modifiers and instances included, for all objects or
  the selected ones. Textures are copied next to the file, never over another file. Sun lights
  have no place in the format.
- **Limits of the format:** 65535 triangles per object (larger ones are split), and names of 10
  characters for objects and 16 for materials. Short Names turns the name limits off.
  Greek and Cyrillic names are spelled in Latin letters. A file holds at most 4 GB (about 150
  million triangles); instances are written out in full, so export scattered plants separately.
- **Units:** the format does not store them, so File Units says what one unit means. Some programs
  take every file to be in inches: export in Inches for those, or turn off their unit conversion.
- Test: `tests/python/bl_viz_3ds.py`.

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

- **Design notes:** [`doc/edit_mode_stack/`](doc/edit_mode_stack/).
- **Build and check scripts (Windows):** [`tools/edit_mode_stack/`](tools/edit_mode_stack/).
  `BUILD_WINDOWS.bat` builds Blender. `RUN_ALL_CHECKS.bat` runs the unit tests and one check
  per feature in background Blender. `BENCHMARK.bat` times the features on big scenes (meshes
  of up to a million faces, 400 objects with full stacks, Extrude Manifold on up to 200,000
  faces) and appends the results to `benchmark_results.txt`.

Status
------

Experimental. Files saved with the new modifiers only open in this build. Known limits are
listed in the design notes.

---

Blender
=======

Blender is the free and open source 3D creation suite.
It supports the entirety of the 3D pipeline—modeling, rigging, animation, simulation, rendering, compositing,
motion tracking and video editing.

![Blender screenshot](https://code.blender.org/wp-content/uploads/2018/12/springrg.jpg "Blender screenshot")

Project Pages
-------------

- [Main Website](https://www.blender.org)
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
