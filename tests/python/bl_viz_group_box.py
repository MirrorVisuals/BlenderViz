# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: GPL-2.0-or-later

# BlenderViz: group boxes, checks in a window (selection, Local View, export, collections, animation).
# blender --factory-startup --no-window-focus --window-geometry 100 100 1500 900 --python bl_viz_group_box.py

import bpy,sys,os,shutil,tempfile,traceback
from mathutils import Matrix,Vector
bpy.context.preferences.view.show_splash=False
TMP=tempfile.mkdtemp(prefix="grp_"); bad=[]
C=bpy.context
def check(n,ok,i=""): print("GRP %s %s (%s)"%("PASS" if ok else "FAIL",n,i),flush=True); bad.extend([] if ok else [n])
def ov():
    w=bpy.context.window_manager.windows[0]; a=max((a for a in w.screen.areas if a.type=='VIEW_3D'),key=lambda a:a.width*a.height)
    return dict(window=w,area=a,region=next(r for r in a.regions if r.type=='WINDOW'))
def clear():
    for o in list(bpy.data.objects): bpy.data.objects.remove(o)
    for c in list(bpy.data.collections): bpy.data.collections.remove(c)
def cube(n,loc,col=None):
    me=bpy.data.meshes.get("cube")
    if me is None:
        import bmesh; me=bpy.data.meshes.new("cube"); b=bmesh.new(); bmesh.ops.create_cube(b,size=1); b.to_mesh(me); b.free()
    o=bpy.data.objects.new(n,me); o.location=loc; (col or bpy.context.scene.collection).objects.link(o); return o
def sel(*l):
    bpy.ops.object.select_all(action='DESELECT')
    for o in l: o.select_set(True)
    if l: bpy.context.view_layer.objects.active=l[0]
    upd()
def upd(): bpy.context.view_layer.update()
def op(f,**k):
    with bpy.context.temp_override(**ov()): return f(**k)
def group(*l): sel(*l); op(bpy.ops.object.group_box_make); upd(); return bpy.context.view_layer.objects.active
def same(a,b,e=1e-4): return max(abs(a[i][j]-b[i][j]) for i in range(4) for j in range(4))<e
def box(o): v=list(o.bl_system_properties_get()["viz_group_box"]); return Vector(v[:3]),Vector(v[3:])
def isopen(o): return o.bl_system_properties_get()["viz_group"]
def T(f):
    try: clear(); r=f(); 
    except Exception: traceback.print_exc(); check(f.__name__,False,"exception"); r=None
    return r
def constraint():
    a,b,t=cube("a",(0,0,0)),cube("b",(3,0,0)),cube("t",(0,5,0))
    c=a.constraints.new('COPY_LOCATION'); c.target=t; c.use_offset=True; a.location=(1,0,0); upd(); w=a.matrix_world.copy()
    g=group(a,b); check("object with an offset constraint stays",same(w,a.matrix_world),(w.translation[:],a.matrix_world.translation[:]))
    op(bpy.ops.object.group_box_explode); upd(); check("explode: object with an offset constraint stays",same(w,a.matrix_world),a.matrix_world.translation[:])
def animated():
    p=cube("p",(1,2,3)); p.rotation_euler=(0,0,.5); a,b=cube("a",(0,0,0)),cube("b",(3,0,0)); a.parent=p; upd()
    a.location=(0,0,0); a.keyframe_insert("location",frame=1); a.location=(5,0,0); a.keyframe_insert("location",frame=10)
    S=bpy.context.scene; ws=[]
    for f in (1,10): S.frame_set(f); ws.append(a.matrix_world.copy())
    S.frame_set(1); g=group(a,b); r=[]
    for f in (1,10): S.frame_set(f); r.append(a.matrix_world.copy())
    check("animated child of another object keeps its motion",all(same(x,y) for x,y in zip(ws,r)),[tuple(round(v,2) for v in m.translation) for m in ws+r]); S.frame_set(1)
def bone():
    ar=bpy.data.armatures.new("A"); rig=bpy.data.objects.new("rig",ar); bpy.context.scene.collection.objects.link(rig); sel(rig)
    op(bpy.ops.object.mode_set,mode='EDIT'); eb=ar.edit_bones.new("B"); eb.head=(0,0,0); eb.tail=(0,0,1); op(bpy.ops.object.mode_set,mode='OBJECT')
    a,b=cube("a",(1,0,0)),cube("b",(2,0,0))
    for o in (a,b): o.parent=rig; o.parent_type='BONE'; o.parent_bone="B"
    upd(); w=a.matrix_world.copy(); g=group(a,b); check("objects on a bone stay",same(w,a.matrix_world),a.matrix_world.translation[:])
    rig.pose.bones["B"].location=(3,0,0); upd(); check("objects on a bone still follow it",(a.matrix_world.translation-w.translation).length>2.9,a.matrix_world.translation[:])
def scaled():
    a,b=cube("a",(0,0,0)),cube("b",(3,0,0)); a.rotation_euler=(.3,.2,.1); g=group(a,b); g.scale=(2,2,2); g.rotation_euler=(0,.4,.6); upd()
    c=cube("c",(9,0,0)); g2=group(g,c); g2.scale=(-1,1,1); upd(); w=a.matrix_world.copy()
    sel(g2); op(bpy.ops.object.group_box_open); op(bpy.ops.object.group_box_close); upd(); check("mirrored nested group: close moves nothing",same(w,a.matrix_world))
    lo,hi=box(g2); P=[g2.matrix_world.inverted()@(o.matrix_world@Vector(c)) for o in (a,b,c2) for c in o.bound_box] if (c2:=c) else []
    check("mirrored nested group: box fits",(lo-Vector(map(min,zip(*P)))).length<1e-3 and (hi-Vector(map(max,zip(*P)))).length<1e-3,(lo[:],hi[:]))
    op(bpy.ops.object.group_box_explode); upd(); op(bpy.ops.object.group_box_explode); upd(); check("explode nested, scaled and mirrored",same(w,a.matrix_world) and not [o for o in bpy.data.objects if o.type=='EMPTY'])
def hide_unselected():
    a,b,c=cube("a",(0,0,0)),cube("b",(3,0,0)),cube("c",(9,0,0)); g=group(a,b); sel(g); op(bpy.ops.object.hide_view_set,unselected=True); upd()
    check("Shift+H keeps the objects of the selected group",a.visible_get() and b.visible_get() and not c.visible_get(),(a.visible_get(),c.visible_get()))
def local_view():
    a,b,c=cube("a",(0,0,0)),cube("b",(3,0,0)),cube("c",(9,0,0)); g=group(a,b); sel(g); o=ov(); v=o["area"].spaces.active
    op(bpy.ops.view3d.localview,frame_selected=False); check("Local View shows the objects of the group",a.local_view_get(v) and b.local_view_get(v) and not c.local_view_get(v),(a.local_view_get(v),c.local_view_get(v)))
    op(bpy.ops.view3d.localview,frame_selected=False); sel(g,c); op(bpy.ops.view3d.localview,frame_selected=False); sel(g); op(bpy.ops.view3d.localview_remove_from); r=(a.local_view_get(v),b.local_view_get(v),c.local_view_get(v))
    check("Remove from Local View takes the objects along",r==(False,False,True),r)
    op(bpy.ops.view3d.localview,frame_selected=False)
def frame():
    a,b=cube("a",(-20,0,0)),cube("b",(20,0,0)); g=group(a,b); sel(g); o=ov(); r3=o["area"].spaces.active.region_3d
    op(bpy.ops.view3d.view_axis,type='TOP'); op(bpy.ops.view3d.view_selected,use_all_regions=False); check("Frame Selected shows the whole group",r3.view_distance>20,"distance %.1f"%r3.view_distance)
def pick():
    a,b,c=cube("a",(0,0,0)),cube("b",(3,0,0)),cube("c",(9,0,0)); g=group(a,b); o=ov(); op(bpy.ops.view3d.view_axis,type='TOP'); op(bpy.ops.view3d.view_all); r3=o["area"].spaces.active.region_3d; r3.update()
    from bpy_extras.view3d_utils import location_3d_to_region_2d as px
    def names(): return sorted(x.name for x in bpy.context.selected_objects)
    p=px(o["region"],r3,b.matrix_world.translation); x,y=int(p.x),int(p.y); R=dict(xmin=x-8,xmax=x+8,ymin=y-8,ymax=y+8)
    q=px(o["region"],r3,b.matrix_world.translation+Vector((.5,0,0))); hw=abs(q.x-p.x)
    for shade in ('SOLID','WIREFRAME'):
        o["area"].spaces.active.shading.type=shade; pad=8 if shade=='SOLID' else int(hw)+4; R=dict(xmin=x-pad,xmax=x+pad,ymin=y-pad,ymax=y+pad)
        sel(); op(bpy.ops.view3d.select_box,mode='SET',wait_for_input=False,**R); check("box select picks the closed group, "+shade,names()==["Group"],names())
        sel(); op(bpy.ops.view3d.select_circle,x=x,y=y,radius=8,wait_for_input=False,mode='SET'); check("circle select picks the closed group, "+shade,names()==["Group"],names())
        sel(); op(bpy.ops.view3d.select_lasso,mode='SET',path=[dict(name="",loc=l,time=0) for l in ((x-8,y-8),(x+8,y-8),(x+8,y+8),(x-8,y+8))]); check("lasso select picks the closed group, "+shade,names()==["Group"],names())
    o["area"].spaces.active.shading.type='SOLID'; R=dict(xmin=x-8,xmax=x+8,ymin=y-8,ymax=y+8)
    sel(g); op(bpy.ops.view3d.select_box,mode='SUB',wait_for_input=False,**R); check("box deselect drops the group",names()==[],names())
    sel(g); op(bpy.ops.object.group_box_open); sel(); op(bpy.ops.view3d.select_box,mode='SET',wait_for_input=False,**R); check("box select in an open group picks the object",names()==["b"],names())
def collection():
    a,b=cube("a",(0,0,0)),cube("b",(3,0,0)); g=group(a,b); sel(g); 
    with bpy.context.temp_override(**ov()): bpy.ops.object.move_to_collection(collection_uid=bpy.context.scene.collection.session_uid,is_new=True,new_collection_name="New")
    c=bpy.data.collections.get("New"); check("Move to Collection takes the objects along",c and set(c.objects)=={a,b,g},c and [o.name for o in c.objects])
def exports():
    a,b,c=cube("a",(0,0,0)),cube("b",(3,0,0)),cube("c",(9,0,0)); g=group(a,b); sel(g); 
    def imp(f,**k): 
        old=set(bpy.data.objects); f(**k); new=[o for o in bpy.data.objects if o not in old]; n=sum(o.type=='MESH' and len(o.data.polygons) for o in new)
        for o in new: bpy.data.objects.remove(o)
        return n
    p=lambda e:os.path.join(TMP,"x."+e)
    for n,e,i,k in (("OBJ",lambda:bpy.ops.wm.obj_export(filepath=p("obj"),export_selected_objects=True),lambda:bpy.ops.wm.obj_import(filepath=p("obj")),12),
      ("STL",lambda:bpy.ops.wm.stl_export(filepath=p("stl"),export_selected_objects=True),lambda:bpy.ops.wm.stl_import(filepath=p("stl")),24),
      ("PLY",lambda:bpy.ops.wm.ply_export(filepath=p("ply"),export_selected_objects=True),lambda:bpy.ops.wm.ply_import(filepath=p("ply")),12),
      ("USD",lambda:bpy.ops.wm.usd_export(filepath=p("usdc"),selected_objects_only=True),lambda:bpy.ops.wm.usd_import(filepath=p("usdc")),12),
      ("Alembic",lambda:bpy.ops.wm.alembic_export(filepath=p("abc"),selected=True),lambda:bpy.ops.wm.alembic_import(filepath=p("abc"),as_background_job=False),12),
      ("glTF",lambda:bpy.ops.export_scene.gltf(filepath=p("glb"),use_selection=True),lambda:bpy.ops.import_scene.gltf(filepath=p("glb")),24),
      ("FBX",lambda:bpy.ops.export_scene.fbx(filepath=p("fbx"),use_selection=True),lambda:(bpy.ops.wm.fbx_import if hasattr(bpy.ops.wm,"fbx_import") else bpy.ops.import_scene.fbx)(filepath=p("fbx")),12)):
        try:
            sel(g)
            with bpy.context.temp_override(**ov()): e()
            r=imp(i)
        except Exception as x: r=str(x).strip()[-90:]
        check("%s export of the selected group"%n,r==k,r)
def apply():
    a,b=cube("a",(0,0,0)),cube("b",(3,0,0)); g=group(a,b); g.scale=(2,2,2); g.location.x+=5; upd(); w=a.matrix_world.copy(); sel(g)
    W=lambda:[g.matrix_world@v for v in box(g)]; bw=W()
    try: op(bpy.ops.object.transform_apply,location=True,rotation=True,scale=True)
    except Exception as e: print("GRP apply:",e)
    upd(); check("Apply on a group: objects stay",same(w,a.matrix_world),(w.translation[:],a.matrix_world.translation[:])); check("Apply on a group: box stays",all((x-y).length<1e-3 for x,y in zip(bw,W())),[v[:] for v in bw+W()])
def instance():
    col=bpy.data.collections.new("Lib"); k=cube("k",(0,0,0),col); k.scale=(4,4,4); e=bpy.data.objects.new("inst",None); e.instance_type='COLLECTION'; e.instance_collection=col; bpy.context.scene.collection.objects.link(e); b=cube("b",(10,0,0)); g=group(e,b)
    lo,hi=box(g); check("box fits collection instances",abs((hi-lo).y-4)<.01 and abs((hi-lo).x-12.5)<.01,(hi-lo)[:])
def excluded():
    S=bpy.context.scene; col=bpy.data.collections.new("Off"); S.collection.children.link(col); a,b=cube("a",(0,0,0)),cube("b",(3,0,0),col); g=group(a,b); bpy.context.view_layer.layer_collection.children["Off"].exclude=True; upd()
    sel(g); op(bpy.ops.object.duplicate); d=bpy.context.view_layer.objects.active; check("Duplicate also copies objects in an excluded collection",len(d.children)==2,[o.name for o in d.children])
def dup():
    a,b=cube("a",(0,0,0)),cube("b",(3,0,0)); g=group(a,b); h=group(g,cube("c",(6,0,0))); sel(h); op(bpy.ops.object.duplicate,linked=True); d=bpy.context.view_layer.objects.active; upd()
    check("Alt+D of a nested group",len(d.children_recursive)==4 and d is not h,[o.name for o in d.children_recursive]); check("Alt+D: only the group is selected",bpy.context.selected_objects==[d],[o.name for o in bpy.context.selected_objects])
    d.location.x+=5; upd(); check("the copy moves alone",abs(a.matrix_world.translation.x)<1e-4)
def undo():
    a,b=cube("a",(0,0,0)),cube("b",(3,0,0)); upd(); bpy.ops.ed.undo_push(message="x"); sel(a,b); bpy.ops.ed.undo_push(message="s"); op(bpy.ops.object.group_box_make); bpy.ops.ed.undo_push(message="g"); op(bpy.ops.ed.undo); 
    n=[o.name for o in bpy.data.objects if o.type=='EMPTY']; check("undo removes the group",not n and bpy.data.objects["a"].parent is None,n)
    op(bpy.ops.ed.redo); check("redo brings it back",bpy.data.objects["a"].parent is not None)
def empty_group():
    a,b=cube("a",(0,0,0)),cube("b",(3,0,0)); g=group(a,b); op(bpy.ops.object.group_box_open); sel(a,b); op(bpy.ops.object.delete); 
    try: op(bpy.ops.object.group_box_close)
    except Exception: pass
    check("a group without objects goes away when closed","Group" not in bpy.data.objects,[o.name for o in bpy.data.objects])
def selall():
    a,b=cube("a",(0,0,0)),cube("b",(3,0,0)); g=group(a,b); op(bpy.ops.object.select_all,action='SELECT'); op(bpy.ops.transform.translate,value=(1,0,0)); upd(); check("select all and move moves objects once",abs(a.matrix_world.translation.x-1)<1e-4,a.matrix_world.translation[:])
    # box deselect after Select All drops the group and its objects
    op(bpy.ops.object.duplicate); check("select all and duplicate",len(bpy.data.objects)==6,len(bpy.data.objects))
    op(bpy.ops.object.select_all,action='SELECT'); op(bpy.ops.object.group_box_make); check("select all and group",len(bpy.context.view_layer.objects.active.children)==2)
def append():
    a,b=cube("a",(0,0,0)),cube("b",(3,0,0)); b.scale=(2,2,2); g=group(a,b); h=group(g,cube("c",(6,0,0))); h.location=(5,5,5); h.rotation_euler=(0,0,.5); upd(); k=cube("k",(9,0,0)); k.parent=b; cube("other",(20,0,0)); upd()
    W={o.name:o.matrix_world.copy() for o in bpy.data.objects}; want=sorted(n for n in W if n!="other"); f=os.path.join(TMP,"g.blend"); names=(g.name,h.name)
    bpy.data.libraries.write(f,{bpy.context.scene},fake_user=False); N=lambda:sorted(o.name for o in bpy.context.scene.objects)
    def load(fn,name): clear(); [bpy.data.libraries.remove(l) for l in list(bpy.data.libraries)]; op(fn,filepath=f+"/Object/"+name,directory=f+"/Object/",filename=name); upd()
    load(bpy.ops.wm.append,names[1]); check("append brings a group with everything in it",N()==want,N())
    check("append: everything in place and visible",all(same(W[o.name],o.matrix_world) and o.visible_get() and not o.library for o in bpy.context.scene.objects))
    m=Matrix.Translation((1,2,3)); op(bpy.ops.object.transform_to_mouse,name=names[1],matrix=m); upd(); D=bpy.data.objects
    check("placing the appended group moves everything once",same(D[names[1]].matrix_world,m) and all(same(W[names[1]].inverted()@W[o.name],m.inverted()@o.matrix_world,1e-3) for o in D),[(o.name,o.matrix_world.translation[:]) for o in D])
    load(bpy.ops.wm.append,names[0]); check("append of the inner group brings its objects",{"a","b","k",names[0]}<=set(N()) and "c" not in N() and "other" not in N(),N())
    load(bpy.ops.wm.append,"other"); check("append of a single object brings nothing else",N()==["other"],N())
    load(bpy.ops.wm.link,names[1]); check("link brings a group with everything in it",N()==want and all(o.library for o in bpy.context.scene.objects),N())
    load(bpy.ops.wm.append,names[1]); m=Matrix.Translation((1,2,3)); op(bpy.ops.object.add_named,name=names[1],matrix=m); upd(); d=bpy.context.view_layer.objects.active
    check("dropping a group of this file copies its objects",len(N())==2*len(want) and len(d.children_recursive)==len(want)-1 and same(d.matrix_world,m),N())
    check("the dropped copy keeps its own layout",all(same(W[names[1]].inverted()@W[o.name.split(".0")[0]],m.inverted()@o.matrix_world,1e-3) for o in d.children_recursive if o.type=='MESH')); clear(); [bpy.data.libraries.remove(l) for l in list(bpy.data.libraries)]
def more():
    # nothing left of the exploded group, in any scene; its place in the parent
    S=bpy.context.scene; a,b=cube("a",(0,0,0)),cube("b",(3,0,0)); g=group(a,b); s2=bpy.data.scenes.new("two"); s2.collection.objects.link(g); s2.collection.objects.link(a)
    sel(g); op(bpy.ops.object.group_box_explode); check("explode removes the group from every scene",len(bpy.data.objects)==2,[o.name for o in bpy.data.objects]); bpy.data.scenes.remove(s2)
    check("explode selects the objects and has an active one",len(bpy.context.selected_objects)==2 and bpy.context.view_layer.objects.active in (a,b))
    g=group(a,b); S.collection.objects.unlink(g); upd(); check("a group taken out of the scene doesn't hide its objects",a.visible_get() and b.visible_get())
    clear(); c1=bpy.data.collections.new("C1"); c2=bpy.data.collections.new("C2"); S.collection.children.link(c1); S.collection.children.link(c2); a,b=cube("a",(0,0,0),c1),cube("b",(3,0,0),c1)
    lc=bpy.context.view_layer.layer_collection.children; bpy.context.view_layer.active_layer_collection=lc["C2"]; g=group(a,b); check("a group goes to the collection of its objects",[c.name for c in g.users_collection]==["C1"] and g.select_get() and bpy.context.view_layer.objects.active==g,[c.name for c in g.users_collection])
    lc["C2"].hide_viewport=True; upd(); check("hiding another collection leaves the group",a.visible_get())
    clear(); a,b,c=cube("a",(0,0,0)),cube("b",(3,0,0)),cube("c",(9,0,0)); g=group(a,b); sel(g); op(bpy.ops.object.group_box_open); sel(a); op(bpy.ops.object.hide_view_set,unselected=True); upd(); check("Shift+H with one object of an open group",a.visible_get() and not b.visible_get() and not c.visible_get(),(a.visible_get(),b.visible_get()))
def armature():
    ar=bpy.data.armatures.new("A"); rig=bpy.data.objects.new("rig",ar); bpy.context.scene.collection.objects.link(rig); a,b=cube("a",(0,0,0)),cube("b",(3,0,0)); a.parent=rig; a.parent_type='ARMATURE'; g=group(a,b)
    check("an object deformed by its rig keeps it",a.parent==rig and a.parent_type=='ARMATURE' and b.parent==g,(a.parent.name,a.parent_type))
    bpy.ops.object.select_all(action='SELECT'); g=None; sel(a,rig); op(bpy.ops.object.group_box_make); check("rig and object together",a.parent==rig and rig.parent is not None)
def nested_anim():
    a,b,c=cube("a",(0,0,0)),cube("b",(3,0,0)),cube("c",(6,1,0)); g=group(a,b); g.location.x+=4; g.rotation_euler=(0,0,.7); upd(); h=group(g,c); h.scale=(1.5,1.5,1.5); upd()
    a.keyframe_insert("location",frame=1); a.location.x+=2; a.keyframe_insert("location",frame=10); S=bpy.context.scene; W=[]
    for f in (1,10): S.frame_set(f); W.append(a.matrix_world.copy())
    sel(g); op(bpy.ops.object.group_box_explode); upd(); r=[]
    for f in (1,10): S.frame_set(f); r.append(a.matrix_world.copy())
    check("explode inside a group keeps animation",all(same(x,y,1e-3) for x,y in zip(W,r)),[m.translation[:] for m in W+r]); S.frame_set(1)
    for t in ('BOX_CENTER','BOTTOM_CENTER','CURSOR'):
        sel(h); op(bpy.ops.object.group_box_origin_set,type=t); upd(); check("set origin moves nothing "+t,same(W[0],a.matrix_world,1e-3))
def mirror_hide():
    a,b=cube("a",(0,0,0)),cube("b",(3,0,0)); g=group(a,b); sel(g); op(bpy.ops.object.hide_view_set); upd(); check("hide hides objects",not a.visible_get()); op(bpy.ops.object.hide_view_clear); upd(); check("show shows objects",a.visible_get() and g.visible_get()); 
    n=sorted(o.name for o in bpy.context.selected_objects); check("show selects only the group",n==["Group"],n)
L=[constraint,animated,bone,scaled,hide_unselected,local_view,frame,pick,collection,exports,apply,instance,excluded,dup,undo,empty_group,selall,append,mirror_hide,more,armature,nested_anim]
def run():
    only=os.environ.get("ONLY"); 
    for f in L:
        if not only or f.__name__ in only.split(","): T(f)
    shutil.rmtree(TMP,ignore_errors=True)
    print("RESULT:","ALL PASSED" if not bad else "%d FAILED"%len(bad),flush=True); sys.stdout.flush(); os._exit(1 if bad else 0)
bpy.app.timers.register(run,first_interval=1.5)
