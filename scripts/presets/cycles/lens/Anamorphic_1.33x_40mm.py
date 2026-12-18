import bpy
camera = bpy.context.camera
lens = camera.cycles_lens

camera.sensor_fit = 'HORIZONTAL'
camera.sensor_width = 33.1
camera.sensor_height = 14.0
camera.lens = 40.0
camera.dof.use_dof = True
camera.dof.aperture_fstop = 2.8
camera.dof.aperture_blades = 11
lens.use_lens = True
lens.design = '4'
lens.squeeze = 1.33
lens.coating = '1'
