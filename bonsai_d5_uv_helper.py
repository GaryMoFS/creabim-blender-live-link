bl_info = {
    "name": "Bonsai Auto-UV & D5 Sync",
    "author": "Custom Workflow",
    "version": (1, 0),
    "blender": (4, 0, 0),
    "location": "View3D > Sidebar > D5",
    "description": "Batch Cube-Projects all visible meshes for D5 Displacement and triggers D5 Sync",
    "category": "3D View",
}

import bpy

class OBJECT_OT_bonsai_uv_and_d5_sync(bpy.types.Operator):
    bl_idname = "object.bonsai_uv_and_d5_sync"
    bl_label = "Fix UVs & Sync to D5"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        if context.mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')

        bpy.ops.object.select_all(action='DESELECT')
        mesh_objects = [
            obj for obj in context.view_layer.objects
            if obj.type == 'MESH' and obj.visible_get()
        ]

        if not mesh_objects:
            self.report({'WARNING'}, "No visible mesh objects found.")
            return {'CANCELLED'}

        for obj in mesh_objects:
            obj.select_set(True)
        context.view_layer.objects.active = mesh_objects[0]

        bpy.ops.object.mode_set(mode='EDIT')
        bpy.ops.mesh.select_all(action='SELECT')
        bpy.ops.uv.cube_project(cube_size=1.0)
        bpy.ops.object.mode_set(mode='OBJECT')
        bpy.ops.object.select_all(action='DESELECT')

        d5_ops = [op for op in dir(bpy.ops.d5) if "sync" in op.lower()] if hasattr(bpy.ops, "d5") else []
        if d5_ops:
            try:
                getattr(bpy.ops.d5, d5_ops[0])()
            except Exception:
                pass

        self.report({'INFO'}, f"Generated UVs for {len(mesh_objects)} objects.")
        return {'FINISHED'}

class VIEW3D_PT_bonsai_d5_helper(bpy.types.Panel):
    bl_label = "IFC UV Helper"
    bl_idname = "VIEW3D_PT_bonsai_d5_helper"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'D5'

    def draw(self, context):
        layout = self.layout
        row = layout.row()
        row.scale_y = 1.4
        row.operator("object.bonsai_uv_and_d5_sync", icon='UV')

def register():
    bpy.utils.register_class(OBJECT_OT_bonsai_uv_and_d5_sync)
    bpy.utils.register_class(VIEW3D_PT_bonsai_d5_helper)

def unregister():
    bpy.utils.unregister_class(VIEW3D_PT_bonsai_d5_helper)
    bpy.utils.unregister_class(OBJECT_OT_bonsai_uv_and_d5_helper)

if __name__ == "__main__":
    register()
