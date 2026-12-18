import bpy
camera = bpy.context.camera
lens = camera.cycles_lens

camera.sensor_fit = 'HORIZONTAL'
camera.sensor_width = 17.3
camera.sensor_height = 13.0
camera.lens = 25.0
camera.dof.use_dof = True
camera.dof.aperture_fstop = 2.0
camera.dof.aperture_blades = 7
lens.use_lens = True
lens.design = '1'
lens.squeeze = 2.0
lens.coating = '2'
