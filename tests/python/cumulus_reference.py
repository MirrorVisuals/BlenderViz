# BlenderViz: cumulus lighting against a path-traced reference.
#
# The same cluster of uniform spheres as `cumulus_density_test()` in
# intern/cycles/kernel/svm/sky_cumulus.h, rendered two ways:
#   ours: the Sky Texture cumulus (run with BLENDERVIZ_CUMULUS_TEST=1 in the environment),
#   ref:  a Cycles volume object, every bounce traced, no clamping.
# blender -b --factory-startup --python cumulus_reference.py -- <ours|ref> <out.png> [sun_rot_deg] [sun_el_deg]
import math, os, sys, bpy

args = sys.argv[sys.argv.index("--") + 1:]
mode, out = args[0], args[1]
sun_rot = float(args[2]) if len(args) > 2 else -60.0
sun_el = float(args[3]) if len(args) > 3 else 30.0
samples = int(args[4]) if len(args) > 4 else 1024
DENSITY = float(os.environ.get("CREF_DENSITY", "0.06"))  # Sky Texture cumulus Density
SIGMA = 60.0 * DENSITY / 1000.0       # extinction per metre (kernel: 60 * density per km)
BASE = 1000.0
SPHERES = ((0.0, 5.0, 1.8, 0.7), (0.6, 5.2, 1.6, 0.5), (-0.55, 4.9, 1.55, 0.5), (0.1, 5.1, 2.4, 0.45))

bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene
scene.render.engine = 'CYCLES'
prefs = bpy.context.preferences.addons['cycles'].preferences
prefs.compute_device_type = 'CUDA'
prefs.get_devices()
for d in prefs.devices:
    d.use = (d.type == 'CUDA')
cy = scene.cycles
cy.device = 'GPU'
cy.samples = samples if mode == "ref" else 64
cy.use_denoising = False
cy.max_bounces = 512
cy.volume_bounces = 512
cy.diffuse_bounces = 4
cy.transparent_max_bounces = 64
cy.sample_clamp_direct = 0.0
cy.sample_clamp_indirect = 0.0
scene.render.resolution_x = 480
scene.render.resolution_y = 270
scene.view_settings.view_transform = 'AgX'
scene.view_settings.exposure = -1.0

cam = bpy.data.objects.new("Cam", bpy.data.cameras.new("Cam"))
scene.collection.objects.link(cam)
scene.camera = cam
cam.data.lens = 40
cam.data.clip_end = 100000.0
cam.location = (0.0, 0.0, 2.0)
cam.rotation_euler = (math.radians(90 + 20), 0.0, 0.0)

bpy.ops.cycles.world_sky_clouds_add()
sky = next(n for n in scene.world.node_tree.nodes if n.bl_idname == "ShaderNodeTexSky")
sky.use_clouds = False
sky.sun_elevation = math.radians(sun_el)
sky.sun_rotation = math.radians(sun_rot)
sky.use_cumulus = (mode == "ours")
sky.sun_intensity = float(os.environ.get("CREF_SUN", "1.0"))
sky.cumulus_altitude = BASE
sky.cumulus_thickness = 2200.0
sky.cumulus_density = DENSITY

# The ground: grey, lit by the sun and sky in both.
bpy.ops.mesh.primitive_plane_add(size=400000.0, location=(0.0, 0.0, 0.0))
ground = bpy.context.active_object
gm = bpy.data.materials.new("Ground")
gm.use_nodes = True
gm.node_tree.nodes["Principled BSDF"].inputs["Base Color"].default_value = (0.2, 0.2, 0.2, 1.0)
gm.node_tree.nodes["Principled BSDF"].inputs["Roughness"].default_value = 1.0
ground.data.materials.append(gm)

if mode == "ref":
    # The spheres as one uniform volume.
    objs = []
    for (x, y, z, r) in SPHERES:
        bpy.ops.mesh.primitive_uv_sphere_add(segments=96, ring_count=48, radius=r * 1000.0,
                                             location=(x * 1000.0, y * 1000.0, z * 1000.0))
        objs.append(bpy.context.active_object)
    for o in objs:
        o.select_set(True)
    bpy.context.view_layer.objects.active = objs[0]
    bpy.ops.object.join()
    cloud = objs[0]
    tree = bpy.data.node_groups.new("ToVolume", 'GeometryNodeTree')
    tree.interface.new_socket("Geometry", in_out='INPUT', socket_type='NodeSocketGeometry')
    tree.interface.new_socket("Geometry", in_out='OUTPUT', socket_type='NodeSocketGeometry')
    gi = tree.nodes.new("NodeGroupInput")
    go = tree.nodes.new("NodeGroupOutput")
    mv = tree.nodes.new("GeometryNodeMeshToVolume")
    if "Resolution Mode" in mv.inputs:
        mv.inputs["Resolution Mode"].default_value = 'Size'
    elif hasattr(mv, "resolution_mode"):
        mv.resolution_mode = 'VOXEL_SIZE'
    mv.inputs["Voxel Size"].default_value = 12.0
    mv.inputs["Density"].default_value = 1.0
    sm = tree.nodes.new("GeometryNodeSetMaterial")
    tree.links.new(gi.outputs[0], mv.inputs["Mesh"])
    tree.links.new(mv.outputs[0], sm.inputs["Geometry"])
    tree.links.new(sm.outputs[0], go.inputs[0])
    mod = cloud.modifiers.new("ToVolume", 'NODES')
    mod.node_group = tree
    # Our phase: 0.8 HG(0.8) + 0.2 HG(-0.3), white (no absorption).
    vm = bpy.data.materials.new("Cloud")
    vm.use_nodes = True
    nt = vm.node_tree
    nt.nodes.remove(nt.nodes["Principled BSDF"])
    outn = nt.nodes["Material Output"]
    attr = nt.nodes.new("ShaderNodeAttribute")
    attr.attribute_name = "density"
    s1 = nt.nodes.new("ShaderNodeVolumeScatter")
    s2 = nt.nodes.new("ShaderNodeVolumeScatter")
    for s, w, g in ((s1, 0.8, 0.8), (s2, 0.2, -0.3)):
        s.inputs["Color"].default_value = (1.0, 1.0, 1.0, 1.0)
        mul = nt.nodes.new("ShaderNodeMath")
        mul.operation = 'MULTIPLY'
        mul.inputs[1].default_value = SIGMA * w
        nt.links.new(attr.outputs["Fac"], mul.inputs[0])
        nt.links.new(mul.outputs[0], s.inputs["Density"])
        s.inputs["Anisotropy"].default_value = g
    add = nt.nodes.new("ShaderNodeAddShader")
    nt.links.new(s1.outputs[0], add.inputs[0])
    nt.links.new(s2.outputs[0], add.inputs[1])
    nt.links.new(add.outputs[0], outn.inputs["Volume"])
    sm.inputs["Material"].default_value = vm

if out.endswith(".exr"):
    scene.render.image_settings.file_format = 'OPEN_EXR'
    scene.render.image_settings.color_depth = '32'
scene.render.filepath = out
bpy.ops.render.render(write_still=True)
print("DONE", mode, out, flush=True)
