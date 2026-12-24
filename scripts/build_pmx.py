import os
import shutil
import struct
import zipfile
from pathlib import Path

import requests

ZIP_URL = os.environ.get(
    "ZIP_URL",
    "https://github.com/Kur0Yami/starward-galahad-ripper/releases/download/rip-2-51475991369/starward_galahadblack_galahadwhite.zip",
).strip()

WORK = Path("_pmx_work")
EXTRACT = WORK / "extracted"
MODELS_ROOT = Path("models")

# Exact mapping from verified CharacterMesh_252 + Art3D_470 contents
TARGETS = {
    "galahadblack": {
        "name_jp": "加拉哈德(冥龙影侍)",
        "name_en": "Galahad Black (Nether Dragon)",
        "parts": [
            ("galahadblack_body01_high.obj", "galahadblack_body01_basecolor.png", "body01"),
            ("galahadblack_hair01_high.obj", "galahadblack_hair01_basecolor.png", "hair01"),
            ("galahadblack_acc01_1_high.obj", "galahadblack_acc01_basecolor.png", "acc01_1"),
            ("galahadblack_acc01_2_high.obj", "galahadblack_acc01_basecolor.png", "acc01_2"),
            ("galahadblack_engine01_1_high.obj", "galahadblack_engine01_basecolor.png", "engine01_1"),
            ("galahadblack_engine01_2_high.obj", "galahadblack_engine01_basecolor.png", "engine01_2"),
        ],
    },
    "galahadblack_weapon": {
        "name_jp": "加拉哈德(冥龙)-武器",
        "name_en": "Galahad Black Weapon",
        "parts": [
            ("sword_galahadblack_01_high.obj", "sword_galahadblack_01_basecolor.png", "sword_01"),
        ],
    },
    "galahadwhite": {
        "name_jp": "加拉哈德(白龙骑士)",
        "name_en": "Galahad White (White Dragon Knight)",
        "parts": [
            ("galahadwhite_body01_high.obj", "galahadwhite_body01_basecolor.png", "body01"),
            ("galahadwhite_hair01_high.obj", "galahadwhite_hair01_basecolor.png", "hair01"),
            ("galahadwhite_acc01_1_high.obj", "galahadwhite_acc01_basecolor.png", "acc01_1"),
            ("galahadwhite_acc01_2_high.obj", "galahadwhite_acc01_basecolor.png", "acc01_2"),
            ("galahadwhite_engine01_1_high.obj", "galahadwhite_engine01_basecolor.png", "engine01_1"),
            ("galahadwhite_engine01_2_high.obj", "galahadwhite_engine01_basecolor.png", "engine01_2"),
            ("galahadwhite_engine01_3_high.obj", "galahadwhite_engine01_basecolor.png", "engine01_3"),
            ("wrister_galahadwhit_01_L_high.obj", "wrister_galahadwhit_01_L_basecolor.png", "wrister_L"),
            ("wrister_galahadwhit_01_R_high.obj", "wrister_galahadwhit_01_L_basecolor.png", "wrister_R"),
        ],
    },
    "galahadwhite_weapon": {
        "name_jp": "加拉哈德(白龙)-武器",
        "name_en": "Galahad White Weapon",
        "parts": [
            ("sword_galahadwhite_01_1_high.obj", "sword_galahadwhite_01_basecolor.png", "sword_01_1"),
            ("sword_galahadwhite_01_2_high.obj", "sword_galahadwhite_01_basecolor.png", "sword_01_2"),
            ("sheld_galahadwhite_01_high.obj", "sword_galahadwhite_01_basecolor.png", "shield_01"),
        ],
    },
}


def pmx_str(s: str) -> bytes:
    raw = s.encode("utf-16-le")
    return struct.pack("<i", len(raw)) + raw


def parse_obj(obj_path: Path):
    pos = []
    uvs = []
    nrm = []
    vertices = []
    vmap = {}
    faces = []

    with obj_path.open("r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            tag = parts[0]
            if tag == "v" and len(parts) >= 4:
                # Mirror X for MMD coordinate convention
                pos.append((-float(parts[1]), float(parts[2]), float(parts[3])))
            elif tag == "vt" and len(parts) >= 3:
                # Flip V for MMD UV convention
                uvs.append((float(parts[1]), 1.0 - float(parts[2])))
            elif tag == "vn" and len(parts) >= 4:
                nrm.append((-float(parts[1]), float(parts[2]), float(parts[3])))
            elif tag == "f" and len(parts) >= 4:
                tri_ids = []
                for tok in parts[1:]:
                    if tok in vmap:
                        tri_ids.append(vmap[tok])
                        continue
                    sp = tok.split("/")
                    vi = int(sp[0]) - 1 if sp[0] else 0
                    ti = int(sp[1]) - 1 if len(sp) > 1 and sp[1] else -1
                    ni = int(sp[2]) - 1 if len(sp) > 2 and sp[2] else -1
                    p = pos[vi] if 0 <= vi < len(pos) else (0.0, 0.0, 0.0)
                    t = uvs[ti] if 0 <= ti < len(uvs) else (0.0, 0.0)
                    n = nrm[ni] if 0 <= ni < len(nrm) else (0.0, 1.0, 0.0)
                    idx = len(vertices)
                    vertices.append((p, n, t))
                    vmap[tok] = idx
                    tri_ids.append(idx)
                # Fan triangulate + flip winding to match mirrored X
                for i in range(1, len(tri_ids) - 1):
                    faces.append((tri_ids[0], tri_ids[i + 1], tri_ids[i]))
    return vertices, faces


def write_pmx(out_path: Path, name_jp: str, name_en: str, vertices, faces, textures, materials):
    buf = bytearray()
    # Header: PMX 2.0, UTF-16LE, 0 add UV, vertex=4B, tex=1B, mat=1B, bone=1B, morph=1B, rigid=1B
    buf += b"PMX "
    buf += struct.pack("<f", 2.0)
    buf += struct.pack("<B", 8)
    buf += bytes([0, 0, 4, 1, 1, 1, 1, 1])

    # Model info
    buf += pmx_str(name_jp)
    buf += pmx_str(name_en)
    buf += pmx_str(f"Starward Rip -> {name_en} (static high LOD)")
    buf += pmx_str(f"Starward Rip -> {name_en} (static high LOD)")

    # Vertices (all weighted to Bone 1: センター via BDEF1)
    buf += struct.pack("<i", len(vertices))
    for p, n, t in vertices:
        buf += struct.pack("<3f3f2fBbf", p[0], p[1], p[2], n[0], n[1], n[2], t[0], t[1], 0, 1, 1.0)

    # Faces
    buf += struct.pack("<i", len(faces) * 3)
    for a, b, c in faces:
        buf += struct.pack("<3I", a, b, c)

    # Textures
    buf += struct.pack("<i", len(textures))
    for tx in textures:
        buf += pmx_str(tx)

    # Materials
    buf += struct.pack("<i", len(materials))
    for m in materials:
        buf += pmx_str(m["name"])
        buf += pmx_str(m["name"])
        buf += struct.pack("<4f", 1.0, 1.0, 1.0, 1.0)  # diffuse
        buf += struct.pack("<3f", 0.25, 0.25, 0.25)    # specular
        buf += struct.pack("<f", 8.0)                  # spec power
        buf += struct.pack("<3f", 0.55, 0.55, 0.55)    # ambient
        buf += struct.pack("<B", 0x01)                 # double-sided
        buf += struct.pack("<4f", 0.0, 0.0, 0.0, 1.0)  # edge color
        buf += struct.pack("<f", 0.0)                  # edge size
        buf += struct.pack("<b", m["tex_idx"])         # texture idx
        buf += struct.pack("<b", -1)                   # sphere idx
        buf += struct.pack("<B", 0)                    # sphere mode
        buf += struct.pack("<B", 1)                    # shared toon
        buf += struct.pack("<b", 0)                    # toon idx
        buf += pmx_str("")                             # memo
        buf += struct.pack("<i", m["idx_count"])       # surface index count

    # Bones (2 minimal valid bones: 全ての親 -> センター)
    buf += struct.pack("<i", 2)
    # Bone 0: 全ての親
    buf += pmx_str("全ての親")
    buf += pmx_str("Mother")
    buf += struct.pack("<3f", 0.0, 0.0, 0.0)
    buf += struct.pack("<b", -1)
    buf += struct.pack("<i", 0)
    buf += struct.pack("<H", 0x001E)
    buf += struct.pack("<3f", 0.0, 0.0, 0.0)
    # Bone 1: センター
    buf += pmx_str("センター")
    buf += pmx_str("Center")
    buf += struct.pack("<3f", 0.0, 0.0, 0.0)
    buf += struct.pack("<b", 0)
    buf += struct.pack("<i", 0)
    buf += struct.pack("<H", 0x001E)
    buf += struct.pack("<3f", 0.0, 0.0, 0.0)

    # Morphs
    buf += struct.pack("<i", 0)

    # Display frames (Root + Center)
    buf += struct.pack("<i", 2)
    buf += pmx_str("Root")
    buf += pmx_str("Root")
    buf += struct.pack("<B", 1)
    buf += struct.pack("<i", 1)
    buf += struct.pack("<Bb", 0, 0)

    buf += pmx_str("センター")
    buf += pmx_str("Center")
    buf += struct.pack("<B", 0)
    buf += struct.pack("<i", 1)
    buf += struct.pack("<Bb", 0, 1)

    # Rigid bodies & Joints
    buf += struct.pack("<i", 0)
    buf += struct.pack("<i", 0)

    out_path.write_bytes(buf)


def index_files(root: Path, suffix: str):
    mapping = {}
    for p in root.rglob(f"*{suffix}"):
        # Strip bundle prefix before "__"
        short = p.name.split("__")[-1]
        mapping[short] = p
    return mapping


def main():
    if WORK.exists():
        shutil.rmtree(WORK)
    EXTRACT.mkdir(parents=True, exist_ok=True)
    MODELS_ROOT.mkdir(parents=True, exist_ok=True)

    zip_path = WORK / "source.zip"
    print(f"[*] Downloading {ZIP_URL} ...")
    with requests.get(ZIP_URL, stream=True, timeout=120) as r:
        r.raise_for_status()
        with zip_path.open("wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    f.write(chunk)

    print("[*] Extracting source zip ...")
    with zipfile.ZipFile(zip_path, "r") as z:
        z.extractall(EXTRACT)

    objs = index_files(EXTRACT, ".obj")
    texs = index_files(EXTRACT, ".png")
    print(f"[*] Indexed {len(objs)} OBJ and {len(texs)} PNG files.")

    for folder_name, spec in TARGETS.items():
        out_dir = MODELS_ROOT / folder_name
        if out_dir.exists():
            shutil.rmtree(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)

        all_verts = []
        all_faces = []
        tex_list = []
        tex_to_idx = {}
        materials = []

        for obj_short, tex_short, mat_name in spec["parts"]:
            obj_p = objs.get(obj_short)
            if not obj_p:
                print(f"  [WARN] Missing OBJ: {obj_short}")
                continue
            v_off = len(all_verts)
            vs, fs = parse_obj(obj_p)
            all_verts.extend(vs)
            all_faces.extend([(a + v_off, b + v_off, c + v_off) for a, b, c in fs])

            t_idx = -1
            tex_p = texs.get(tex_short)
            if tex_p:
                if tex_short not in tex_to_idx:
                    shutil.copy2(tex_p, out_dir / tex_short)
                    tex_to_idx[tex_short] = len(tex_list)
                    tex_list.append(tex_short)
                t_idx = tex_to_idx[tex_short]
            else:
                print(f"  [WARN] Missing TEX: {tex_short}")

            materials.append({
                "name": mat_name,
                "tex_idx": t_idx,
                "idx_count": len(fs) * 3,
            })

        pmx_out = out_dir / f"{folder_name}.pmx"
        write_pmx(pmx_out, spec["name_jp"], spec["name_en"], all_verts, all_faces, tex_list, materials)
        size_mb = pmx_out.stat().st_size / (1024 * 1024)
        print(f"[+] Built {pmx_out} ({size_mb:.2f} MB | verts={len(all_verts)} | tris={len(all_faces)} | mats={len(materials)} | tex={len(tex_list)})")

    shutil.rmtree(WORK, ignore_errors=True)
    print("[+] All 4 PMX models saved to models/ successfully!")


if __name__ == "__main__":
    main()
