import bpy
camera = bpy.context.camera
lens = camera.cycles_lens

camera.sensor_fit = 'HORIZONTAL'
camera.sensor_width = 36.0
camera.sensor_height = 24.0
camera.lens = 50.0
camera.dof.use_dof = True
camera.dof.aperture_fstop = 2.0
camera.dof.aperture_blades = 9
lens.use_lens = True
lens.design = '1'
lens.squeeze = 2.0
lens.coating = '2'
