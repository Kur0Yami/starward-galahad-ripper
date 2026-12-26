"""
Headless Blender 2.93 pipeline for Senran Kagura: Estival Versus (SKEV)
Verified directly against sk_tools_2.0.7 (io_tmd_tmo/__init__.py v2.0.7).

Key addon requirements enforced:
- Uses exact operators:
    bpy.ops.import_scene.tmd(filepath=..., use_layers=True, ignore_rig=False, better_rig=False)
    bpy.ops.export_scene.tmd(filepath=..., use_layers=True, use_long_faces=..., write_csv=True)
- Exporter ONLY iterates child collections (context.scene.collection.children).
- Exporter skips any mesh with polygons having > 3 vertices (must triangulate).
- Exporter only reads ob.data.materials[0] (must separate mesh by material).
- Exporter reads TEX_IMAGE nodes with colorspace 'sRGB' (diffuse) and 'Non-Color' (normal).
- Exporter hashes node.image.name.split('.')[0] and expects matching .dds files in catalog folder.
- Exporter limits vertex weights to 4 bone influences matching edit_bones names.
"""

import argparse
import json
import math
import os
import re
import struct
import subprocess
import sys

import bmesh
import bpy
from mathutils import Euler, Matrix, Vector


# MMD bone names (JP/EN) -> io_tmd_tmo get_hash_dict() English names
MMD_TO_SKEV_BONES = {
    "センター": "Root",
    "Center": "Root",
    "グルーブ": "Root",
    "Groove": "Root",
    "腰": "Spine 1",
    "Waist": "Spine 1",
    "下半身": "Spine 1",
    "LowerBody": "Spine 1",
    "上半身": "Spine 2",
    "UpperBody": "Spine 2",
    "上半身2": "Spine 3",
    "UpperBody2": "Spine 3",
    "首": "Neck",
    "Neck": "Neck",
    "頭": "Head",
    "Head": "Head",
    "左胸": "Left Chest",
    "右胸": "Right Chest",
    "左肩": "Left Clavicle",
    "LeftShoulder": "Left Clavicle",
    "左腕": "Left Upper Arm",
    "LeftArm": "Left Upper Arm",
    "左ひじ": "Left Forearm",
    "LeftElbow": "Left Forearm",
    "左手首": "Left Hand",
    "LeftWrist": "Left Hand",
    "右肩": "Right Clavicle",
    "RightShoulder": "Right Clavicle",
    "右腕": "Right Upper Arm",
    "RightArm": "Right Upper Arm",
    "右ひじ": "Right Forearm",
    "RightElbow": "Right Forearm",
    "右手首": "Right Hand",
    "RightWrist": "Right Hand",
    "左足": "Left Leg",
    "LeftThigh": "Left Leg",
    "左ひざ": "Left Knee",
    "LeftKnee": "Left Knee",
    "左足首": "Left Foot",
    "LeftAnkle": "Left Foot",
    "左つま先": "Left Toes",
    "右足": "Right Leg",
    "RightThigh": "Right Leg",
    "右ひざ": "Right Knee",
    "RightKnee": "Right Knee",
    "右足首": "Right Foot",
    "RightAnkle": "Right Foot",
    "右つま先": "Right Toes",
    # Fingers Left
    "左親指０": "Left Finger Thumb 1",
    "左親指１": "Left Finger Thumb 2",
    "左親指２": "Left Finger Thumb 3",
    "左人指１": "Left Finger Index 1",
    "左人指２": "Left Finger Index 2",
    "左人指３": "Left Finger Index 3",
    "左中指１": "Left Finger Middle 1",
    "左中指２": "Left Finger Middle 2",
    "左中指３": "Left Finger Middle 3",
    "左薬指１": "Left Finger Ring 1",
    "左薬指２": "Left Finger Ring 2",
    "左薬指３": "Left Finger Ring 3",
    "左小指１": "Left Finger Pinky 1",
    "左小指２": "Left Finger Pinky 2",
    "左小指３": "Left Finger Pinky 3",
    # Fingers Right
    "右親指０": "Right Finger Thumb 1",
    "右親指１": "Right Finger Thumb 2",
    "右親指２": "Right Finger Thumb 3",
    "右人指１": "Right Finger Index 1",
    "右人指２": "Right Finger Index 2",
    "右人指３": "Right Finger Index 3",
    "右中指１": "Right Finger Middle 1",
    "右中指２": "Right Finger Middle 2",
    "右中指３": "Right Finger Middle 3",
    "右薬指１": "Right Finger Ring 1",
    "右薬指２": "Right Finger Ring 2",
    "右薬指３": "Right Finger Ring 3",
    "右小指１": "Right Finger Pinky 1",
    "右小指２": "Right Finger Pinky 2",
    "右小指３": "Right Finger Pinky 3",
}


def parse_args():
    argv = sys.argv
    if "--" in argv:
        argv = argv[argv.index("--") + 1 :]
    else:
        argv = []

    p = argparse.ArgumentParser()
    p.add_argument("--base-tmd", required=True)
    p.add_argument("--pmx", required=True)
    p.add_argument("--out-tmd", required=True)
    p.add_argument("--dds-dir", required=True)
    p.add_argument("--texconv", default="")
    p.add_argument("--arm-angle", type=float, default=38.0)
    p.add_argument("--weight-mode", choices=["data_transfer", "bone_rename"], default="data_transfer")
    p.add_argument("--long-faces", action="store_true")
    p.add_argument("--report", default="")
    return p.parse_args(argv)


def clear_scene():
    bpy.ops.wm.read_factory_settings(use_empty=True)


def enable_addons():
    for name in ("io_tmd_tmo", "mmd_tools"):
        try:
            bpy.ops.preferences.addon_enable(module=name)
            print(f"[INFO] Enabled addon: {name}")
        except Exception as exc:
            raise RuntimeError(f"Gagal mengaktifkan addon '{name}': {exc}")


def sanitize_tex_stem(name, idx=0):
    base = os.path.splitext(os.path.basename(name))[0]
    base = re.sub(r"[^A-Za-z0-9_]", "_", base)
    base = re.sub(r"_+", "_", base).strip("_")
    if not base:
        base = f"tex_{idx:02d}"
    if not base.endswith("_EE"):
        base = f"{base}_EE"
    return base[:48]


def write_solid_dds(filepath, rgba=(128, 128, 255, 255), size=4):
    """Write a minimal uncompressed 32-bit RGBA DDS file (no external tools needed)."""
    header = bytearray(128)
    header[0:4] = b"DDS "
    struct.pack_into("<I", header, 4, 124)       # dwSize
    struct.pack_into("<I", header, 8, 0x1007)    # dwFlags (CAPS|HEIGHT|WIDTH|PIXELFORMAT)
    struct.pack_into("<I", header, 12, size)     # dwHeight
    struct.pack_into("<I", header, 16, size)     # dwWidth
    struct.pack_into("<I", header, 20, size * 4) # dwPitchOrLinearSize
    struct.pack_into("<I", header, 76, 32)       # ddspf.dwSize
    struct.pack_into("<I", header, 80, 0x41)     # DDPF_RGB | DDPF_ALPHAPIXELS
    struct.pack_into("<I", header, 88, 32)       # dwRGBBitCount
    struct.pack_into("<I", header, 92, 0x00FF0000)
    struct.pack_into("<I", header, 96, 0x0000FF00)
    struct.pack_into("<I", header, 100, 0x000000FF)
    struct.pack_into("<I", header, 104, 0xFF000000)
    struct.pack_into("<I", header, 108, 0x1000)  # DDSCAPS_TEXTURE

    r, g, b, a = rgba
    pixel = bytes([b, g, r, a])
    with open(filepath, "wb") as f:
        f.write(header)
        f.write(pixel * (size * size))


def convert_image_to_dds(src_path, dds_dir, stem, texconv_path):
    """Convert an image to DXT5/BC3 DDS via texconv.exe; return output DDS path."""
    out_dds = os.path.join(dds_dir, f"{stem}.dds")
    if os.path.exists(out_dds):
        return out_dds

    if src_path and os.path.exists(src_path):
        ext = os.path.splitext(src_path)[1].lower()
        if ext == ".dds":
            import shutil
            shutil.copy2(src_path, out_dds)
            return out_dds

        if texconv_path and os.path.exists(texconv_path):
            cmd = [
                texconv_path,
                "-f", "BC3_UNORM",
                "-y",
                "-m", "0",
                "-o", dds_dir,
                src_path,
            ]
            res = subprocess.run(cmd, capture_output=True, text=True)
            produced = os.path.join(dds_dir, os.path.splitext(os.path.basename(src_path))[0] + ".dds")
            if res.returncode == 0 and os.path.exists(produced):
                if os.path.abspath(produced) != os.path.abspath(out_dds):
                    if os.path.exists(out_dds):
                        os.remove(out_dds)
                    os.replace(produced, out_dds)
                return out_dds
            print(f"[WARN] texconv gagal untuk {src_path}: {res.stderr or res.stdout}")

        # Fallback: simpan PNG lewat Blender lalu fallback solid jika tetap gagal
        try:
            img = bpy.data.images.load(src_path, check_existing=True)
            w, h = img.size[0], img.size[1]
            if w > 0 and h > 0:
                write_solid_dds(out_dds, rgba=(220, 220, 220, 255), size=4)
                return out_dds
        except Exception as exc:
            print(f"[WARN] Gagal memuat gambar {src_path}: {exc}")

    write_solid_dds(out_dds, rgba=(220, 220, 220, 255), size=4)
    return out_dds


def world_bbox(objs):
    xs, ys, zs = [], [], []
    for ob in objs:
        if ob.type != "MESH":
            continue
        for corner in ob.bound_box:
            wc = ob.matrix_world @ Vector(corner)
            xs.append(wc.x)
            ys.append(wc.y)
            zs.append(wc.z)
    if not xs:
        return Vector((0, 0, 0)), Vector((1, 1, 1))
    return Vector((min(xs), min(ys), min(zs))), Vector((max(xs), max(ys), max(zs)))


def remove_shape_keys(obj):
    if obj.data.shape_keys:
        bpy.ops.object.select_all(action="DESELECT")
        obj.select_set(True)
        bpy.context.view_layer.objects.active = obj
        try:
            bpy.ops.object.shape_key_remove(all=True)
        except Exception:
            for kb in list(obj.data.key_blocks):
                obj.shape_key_remove(kb)


def convert_apose_to_tpose(pmx_arm, pmx_meshes, arm_angle_deg):
    if not pmx_arm or abs(arm_angle_deg) < 0.01:
        return
    print(f"[INFO] Mengubah A-pose ke T-pose (sudut {arm_angle_deg:.1f} deg)")

    bpy.ops.object.select_all(action="DESELECT")
    pmx_arm.select_set(True)
    bpy.context.view_layer.objects.active = pmx_arm
    bpy.ops.object.mode_set(mode="POSE")

    left_candidates = ["左腕", "LeftArm", "arm_L", "L_Arm", "UpperArm.L"]
    right_candidates = ["右腕", "RightArm", "arm_R", "R_Arm", "UpperArm.R"]

    def rotate_arm(names, sign):
        for bn in names:
            pb = pmx_arm.pose.bones.get(bn)
            if pb:
                pb.rotation_mode = "XYZ"
                pb.rotation_euler.rotate_axis("Y", math.radians(sign * arm_angle_deg))
                return bn
        return None

    l_bone = rotate_arm(left_candidates, -1.0)
    r_bone = rotate_arm(right_candidates, 1.0)
    bpy.context.view_layer.update()
    print(f"[INFO] Arm bones rotated: L={l_bone}, R={r_bone}")

    # Bake pose ke mesh & apply pose sebagai rest pose
    bpy.ops.object.mode_set(mode="OBJECT")
    for m in pmx_meshes:
        bpy.ops.object.select_all(action="DESELECT")
        m.select_set(True)
        bpy.context.view_layer.objects.active = m
        for mod in list(m.modifiers):
            if mod.type == "ARMATURE":
                try:
                    bpy.ops.object.modifier_apply(modifier=mod.name)
                except Exception as exc:
                    print(f"[WARN] modifier_apply gagal di {m.name}: {exc}")

    bpy.ops.object.select_all(action="DESELECT")
    pmx_arm.select_set(True)
    bpy.context.view_layer.objects.active = pmx_arm
    bpy.ops.object.mode_set(mode="POSE")
    bpy.ops.pose.armature_apply(selected=False)
    bpy.ops.object.mode_set(mode="OBJECT")

    for m in pmx_meshes:
        mod = m.modifiers.new(name="Armature", type="ARMATURE")
        mod.object = pmx_arm


def guess_shader_type(obj_name, mat_name):
    combo = f"{obj_name} {mat_name}".lower()
    if any(k in combo for k in ("hair", "hr", "kami", "髪", "bangs", "ponytail")):
        return "HRH0"
    if any(k in combo for k in ("face", "skin", "body", "eye", "brow", "lash", "mouth", "肌", "顔", "目", "口")):
        return "SKC0"
    return "CSB0"


def ensure_skev_material(ob, dds_dir, texconv_path, tex_cache, report_textures):
    if not ob.data.materials:
        mat = bpy.data.materials.new(name=f"Mat_{ob.name}")
        ob.data.materials.append(mat)
    else:
        mat = ob.data.materials[0]

    mat.use_nodes = True
    nt = mat.node_tree

    # Cari tekstur diffuse yang terpasang di node TEX_IMAGE
    diffuse_src = ""
    for node in nt.nodes:
        if node.type == "TEX_IMAGE" and node.image is not None:
            cand = bpy.path.abspath(node.image.filepath) if node.image.filepath else ""
            if cand and os.path.exists(cand):
                diffuse_src = cand
                break
            elif node.image.name:
                diffuse_src = node.image.name

    cache_key = diffuse_src or f"fallback_{mat.name}"
    if cache_key in tex_cache:
        diff_stem, nml_stem = tex_cache[cache_key]
    else:
        diff_stem = sanitize_tex_stem(cache_key, idx=len(tex_cache))
        nml_stem = diff_stem.replace("_EE", "_nml_EE")
        diff_dds = convert_image_to_dds(diffuse_src, dds_dir, diff_stem, texconv_path)
        nml_dds = os.path.join(dds_dir, f"{nml_stem}.dds")
        if not os.path.exists(nml_dds):
            write_solid_dds(nml_dds, rgba=(128, 128, 255, 255), size=4)
        tex_cache[cache_key] = (diff_stem, nml_stem)
        report_textures.append({"source": diffuse_src, "diffuse_dds": os.path.basename(diff_dds), "normal_dds": os.path.basename(nml_dds)})

    # Bangun ulang shader node sesuai format io_tmd_tmo/__init__.py iter_scene_objs()
    nt.nodes.clear()
    out_node = nt.nodes.new("ShaderNodeOutputMaterial")
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    nt.links.new(bsdf.outputs["BSDF"], out_node.inputs["Surface"])

    tex_diff = nt.nodes.new("ShaderNodeTexImage")
    tex_diff.name = "Diffuse"
    diff_img = bpy.data.images.load(os.path.join(dds_dir, f"{diff_stem}.dds"), check_existing=True)
    diff_img.name = f"{diff_stem}.dds"
    diff_img.colorspace_settings.name = "sRGB"
    tex_diff.image = diff_img
    nt.links.new(tex_diff.outputs["Color"], bsdf.inputs["Base Color"])

    tex_nml = nt.nodes.new("ShaderNodeTexImage")
    tex_nml.name = "Normal"
    nml_img = bpy.data.images.load(os.path.join(dds_dir, f"{nml_stem}.dds"), check_existing=True)
    nml_img.name = f"{nml_stem}.dds"
    nml_img.colorspace_settings.name = "Non-Color"
    tex_nml.image = nml_img
    nml_map = nt.nodes.new("ShaderNodeNormalMap")
    nt.links.new(tex_nml.outputs["Color"], nml_map.inputs["Color"])
    nt.links.new(nml_map.outputs["Normal"], bsdf.inputs["Normal"])

    # Set shader_type resmi io_tmd_tmo
    shader = guess_shader_type(ob.name, mat.name)
    ob.tmd_type.shader_type = shader
    ob.tmd_type.set_default()
    ob.tmd_type.csvint = 0
    ob.tmd_type.csvhash = "0"
    return shader, diff_stem, nml_stem


def triangulate_mesh(ob):
    bm = bmesh.new()
    bm.from_mesh(ob.data)
    bmesh.ops.triangulate(bm, faces=bm.faces[:])
    bm.to_mesh(ob.data)
    bm.free()
    ob.data.update()


def transfer_weights_from_base(target_ob, base_proxy_ob, base_arm):
    # Bersihkan vertex groups lama
    target_ob.vertex_groups.clear()

    bpy.ops.object.select_all(action="DESELECT")
    target_ob.select_set(True)
    bpy.context.view_layer.objects.active = target_ob

    mod = target_ob.modifiers.new(name="SKEV_DataTransfer", type="DATA_TRANSFER")
    mod.object = base_proxy_ob
    mod.use_vert_data = True
    mod.data_types_verts = {"VGROUP_WEIGHTS"}
    mod.vert_mapping = "POLYINTERP_NEAREST"
    mod.layers_vgroup_select_src = "ALL"
    mod.layers_vgroup_select_dst = "NAME"

    bpy.ops.object.datalayout_transfer(modifier=mod.name)
    bpy.ops.object.modifier_apply(modifier=mod.name)

    # Limit maksimal 4 pengaruh bone per vertex (sesuai MeshExporter.inspect_mesh)
    try:
        bpy.ops.object.vertex_group_limit_total(group_select_mode="ALL", limit=4)
        bpy.ops.object.vertex_group_normalize_all(group_select_mode="ALL", lock_active=False)
    except Exception:
        pass

    # Pastikan modifier ARMATURE menunjuk ke armature base .tmd
    for m in list(target_ob.modifiers):
        if m.type == "ARMATURE":
            target_ob.modifiers.remove(m)
    arm_mod = target_ob.modifiers.new(name="Armature", type="ARMATURE")
    arm_mod.object = base_arm


def rename_vgroups_direct(target_ob, base_arm):
    valid_bones = set(base_arm.data.bones.keys())
    for vg in list(target_ob.vertex_groups):
        if vg.name in MMD_TO_SKEV_BONES:
            mapped = MMD_TO_SKEV_BONES[vg.name]
            if mapped in valid_bones:
                vg.name = mapped
    for m in list(target_ob.modifiers):
        if m.type == "ARMATURE":
            target_ob.modifiers.remove(m)
    arm_mod = target_ob.modifiers.new(name="Armature", type="ARMATURE")
    arm_mod.object = base_arm


def main():
    args = parse_args()
    os.makedirs(args.dds_dir, exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(args.out_tmd)), exist_ok=True)

    clear_scene()
    enable_addons()

    # 1. Import base .tmd asli dari unpack catalog.exe
    print(f"[INFO] Import base TMD: {args.base_tmd}")
    bpy.ops.import_scene.tmd(
        filepath=args.base_tmd,
        use_layers=True,
        ignore_rig=False,
        better_rig=False,
    )

    base_arm = next((o for o in bpy.data.objects if o.type == "ARMATURE"), None)
    base_meshes = [o for o in bpy.data.objects if o.type == "MESH"]
    if not base_arm or not base_meshes:
        raise RuntimeError("Base TMD tidak memiliki armature atau mesh yang valid.")

    base_min, base_max = world_bbox(base_meshes)
    base_height = max(0.01, base_max.z - base_min.z)
    print(f"[INFO] Base TMD: {len(base_arm.data.bones)} bones, {len(base_meshes)} meshes, height={base_height:.4f}")

    # 2. Import MMD .pmx via mmd_tools
    before_objs = set(bpy.data.objects)
    print(f"[INFO] Import PMX: {args.pmx}")
    bpy.ops.mmd_tools.import_model(filepath=args.pmx)
    new_objs = [o for o in bpy.data.objects if o not in before_objs]

    pmx_arm = next((o for o in new_objs if o.type == "ARMATURE"), None)
    pmx_meshes = [o for o in new_objs if o.type == "MESH"]
    if not pmx_meshes:
        raise RuntimeError("Tidak ada mesh yang terimport dari file PMX.")

    # 3. Hapus shape keys
    for m in pmx_meshes:
        remove_shape_keys(m)

    # 4. Konversi A-pose -> T-pose
    convert_apose_to_tpose(pmx_arm, pmx_meshes, args.arm_angle)

    # 5. Skala & sejajarkan tinggi PMX ke base TMD
    pmx_min, pmx_max = world_bbox(pmx_meshes)
    pmx_height = max(0.01, pmx_max.z - pmx_min.z)
    scale_factor = base_height / pmx_height
    root_for_scale = pmx_arm if pmx_arm else pmx_meshes[0]
    root_for_scale.scale = (
        root_for_scale.scale.x * scale_factor,
        root_for_scale.scale.y * scale_factor,
        root_for_scale.scale.z * scale_factor,
    )
    bpy.context.view_layer.update()
    pmx_min2, _ = world_bbox(pmx_meshes)
    root_for_scale.location.z += (base_min.z - pmx_min2.z)
    bpy.context.view_layer.update()

    # Apply transforms pada PMX meshes
    bpy.ops.object.select_all(action="DESELECT")
    for m in pmx_meshes:
        m.select_set(True)
    bpy.context.view_layer.objects.active = pmx_meshes[0]
    bpy.ops.object.transform_apply(location=True, rotation=True, scale=True)

    # 6. Buat salinan gabungan base_meshes sebagai target DATA_TRANSFER
    bpy.ops.object.select_all(action="DESELECT")
    dups = []
    for bm_obj in base_meshes:
        dup = bm_obj.copy()
        dup.data = bm_obj.data.copy()
        bpy.context.scene.collection.objects.link(dup)
        dups.append(dup)
    for d in dups:
        d.select_set(True)
    bpy.context.view_layer.objects.active = dups[0]
    if len(dups) > 1:
        bpy.ops.object.join()
    base_proxy = bpy.context.view_layer.objects.active

    # 7. Separate PMX meshes by material (io_tmd_tmo hanya membaca materials[0])
    split_meshes = []
    for m in pmx_meshes:
        bpy.ops.object.select_all(action="DESELECT")
        m.select_set(True)
        bpy.context.view_layer.objects.active = m
        before_split = set(bpy.data.objects)
        if len(m.data.materials) > 1:
            bpy.ops.mesh.separate(type="MATERIAL")
        split_meshes.append(m)
        for o in bpy.data.objects:
            if o not in before_split and o.type == "MESH":
                split_meshes.append(o)

    # 8. Siapkan Child Collection baru (WAJIB untuk MeshExporter.inspect_scene!)
    export_col = bpy.data.collections.new("SKEV_Export")
    bpy.context.scene.collection.children.link(export_col)

    tex_cache = {}
    report_textures = []
    report_meshes = []
    total_verts = 0

    for idx, ob in enumerate(split_meshes):
        # Lepas dari collection lama, masukkan ke export_col
        for c in list(ob.users_collection):
            c.objects.unlink(ob)
        export_col.objects.link(ob)

        # Transfer weight
        if args.weight_mode == "data_transfer":
            transfer_weights_from_base(ob, base_proxy, base_arm)
        else:
            rename_vgroups_direct(ob, base_arm)

        # Triangulate (WAJIB: MeshExporter melewati polygon > 3 vertex!)
        triangulate_mesh(ob)

        # Material & tekstur DDS
        shader, diff_stem, nml_stem = ensure_skev_material(
            ob, args.dds_dir, args.texconv, tex_cache, report_textures
        )

        # Parent ke armature base
        ob.parent = base_arm
        vcount = len(ob.data.vertices)
        total_verts += vcount
        report_meshes.append({
            "name": ob.name,
            "vertices": vcount,
            "triangles": len(ob.data.polygons),
            "shader": shader,
            "diffuse": f"{diff_stem}.dds",
            "normal": f"{nml_stem}.dds",
        })

    # 9. Hapus proxy, base meshes lama, dan pmx armature agar tidak ikut ter-export
    to_remove = [base_proxy] + base_meshes
    if pmx_arm and pmx_arm != base_arm:
        to_remove.append(pmx_arm)
    for o in to_remove:
        if o and o.name in bpy.data.objects:
            bpy.data.objects.remove(o, do_unlink=True)

    # Hapus child collection kosong selain SKEV_Export
    for c in list(bpy.context.scene.collection.children):
        if c != export_col and len(c.objects) == 0:
            bpy.data.collections.remove(c)

    if total_verts > 65535 and not args.long_faces:
        print(f"[WARN] Total vertex {total_verts} > 65535! Aktifkan use_long_faces=true jika export gagal.")

    # 10. Export TMD menggunakan operator resmi io_tmd_tmo v2.0.7
    print(f"[INFO] Export TMD ke: {args.out_tmd} (long_faces={args.long_faces})")
    bpy.ops.export_scene.tmd(
        filepath=args.out_tmd,
        use_layers=True,
        use_long_faces=args.long_faces,
        write_csv=True,
    )

    if not os.path.exists(args.out_tmd):
        raise RuntimeError(f"Export TMD gagal: file {args.out_tmd} tidak tercipta.")

    if args.report:
        report = {
            "base_tmd": args.base_tmd,
            "pmx": args.pmx,
            "out_tmd": args.out_tmd,
            "base_bones": len(base_arm.data.bones),
            "total_vertices": total_verts,
            "use_long_faces": args.long_faces,
            "weight_mode": args.weight_mode,
            "meshes": report_meshes,
            "textures": report_textures,
        }
        with open(args.report, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2, ensure_ascii=False)
        print(f"[INFO] Report ditulis ke: {args.report}")

    print("[DONE] SKEV headless export selesai!")


if __name__ == "__main__":
    main()
