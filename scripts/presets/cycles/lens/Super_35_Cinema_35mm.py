import bpy
camera = bpy.context.camera
lens = camera.cycles_lens

camera.sensor_fit = 'HORIZONTAL'
camera.sensor_width = 24.89
camera.sensor_height = 18.66
camera.lens = 35.0
camera.dof.use_dof = True
camera.dof.aperture_fstop = 2.0
camera.dof.aperture_blades = 11
lens.use_lens = True
lens.design = '1'
lens.squeeze = 2.0
lens.coating = '2'
