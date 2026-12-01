# UVW Projection node (Geometry Nodes)

`GeometryNodeUVWProjection`, `node_geo_uvw_projection.cc`; settings and evaluation in `MOD_nodes.cc`; the
projection in `MOD_uvw_projection.cc` (`uvw_projection::apply`, shared with the UVW Projection modifier); gizmo tools
in `scripts/startup/bl_operators/uvw_projection.py`.

## Settings

All the settings of the UVW Projection modifier (projection, alignment, map channel / UV map, material,
size mode, tile, offset, flip, gizmo or gizmo object), except Selected Faces Only: the node has a
Selection input instead (the setting is ignored by nodes). They are stored per
object in the Geometry Nodes modifier (`NodesModifierData::uvw_projections`, one `UVWProjectionModifierData`
per nested node ID, created when the node tree changes), like the edits of Edit Mode nodes, and
shown in a UVW Projection panel of the modifier, drawn by the same code as the modifier's panel.
`NodesModifier.uvw_projection_settings(id)` gives them to Python as a `UVWProjectionModifier`, so the gizmo
tools work on either.

The node also has a Selection input (faces to map), e.g. Selected Faces of an Edit Mode node.

## Gizmo

The gizmo of the UVW Projection node closest to the output (or the active node, if it is a UVW Projection node)
is drawn while the Geometry Nodes modifier is active. Edit Gizmo, Fit, Center and View Align work
as for the modifier; Fit and Center use the mesh arriving at the node (captured during
evaluation). Tab edits the gizmo when the active node of the tree is a UVW Projection node, or when the
tree has UVW Projection nodes and no Edit Mode nodes; Tab again returns to the object.

The projection uses positions only, not stable IDs, so it keeps working whatever the nodes before
it do.

Check: `tests/python/bl_node_uvw_projection.py`.
