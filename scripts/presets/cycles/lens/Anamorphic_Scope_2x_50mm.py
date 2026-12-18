import bpy
camera = bpy.context.camera
lens = camera.cycles_lens

camera.sensor_fit = 'HORIZONTAL'
camera.sensor_width = 44.0
camera.sensor_height = 18.6
camera.lens = 50.0
camera.dof.use_dof = True
camera.dof.aperture_fstop = 2.8
camera.dof.aperture_blades = 11
lens.use_lens = True
lens.design = '4'
lens.squeeze = 2.0
lens.coating = '1'
