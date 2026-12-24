import os
import re
import shutil
import struct
import zipfile
from pathlib import Path

import requests
import UnityPy

ZIP_URL = os.environ.get(
    "ZIP_URL",
    "https://github.com/Kur0Yami/starward-galahad-ripper/releases/download/rip-2-51475991369/starward_galahadblack_galahadwhite.zip",
).strip()

CDN_HEAD_BUNDLES = {
    "head01_model": "https://cdn-xzy-cp.shengtiangames.com/Bundles/Android/Art3D/470/52afc2ab27df461d778f8c65f1d9f95e.bundle",
    "eye_model": "https://cdn-xzy-cp.shengtiangames.com/Bundles/Android/Art3D/470/80688fadb5738c3cf39febdbbfc9528f.bundle",
    "head01_face_tex": "https://cdn-xzy-cp.shengtiangames.com/Bundles/Android/Art3D/470/bb82bf6d3d92a9f7b51a6663e82f2e5b.bundle",
}

WORK = Path("_pmx_v3_work")
EXTRACT = WORK / "extracted"
HEAD_DIR = WORK / "head_extracted"
MODELS_ROOT = Path("models")

TARGETS = {
    "galahadblack": {
        "name_jp": "加拉哈德(冥龙影侍)",
        "name_en": "Galahad Black Full (v3)",
        "attach_head": True,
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
        "name_en": "Galahad Black Weapon (v3)",
        "attach_head": False,
        "parts": [
            ("sword_galahadblack_01_high.obj", "sword_galahadblack_01_basecolor.png", "sword_01"),
        ],
    },
    "galahadwhite": {
        "name_jp": "加拉哈德(白龙骑士)",
        "name_en": "Galahad White Full (v3)",
        "attach_head": True,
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
        "name_en": "Galahad White Weapon (v3)",
        "attach_head": False,
        "parts": [
            ("sword_galahadwhite_01_1_high.obj", "sword_galahadwhite_01_basecolor.png", "sword_01_1"),
            ("sword_galahadwhite_01_2_high.obj", "sword_galahadwhite_01_basecolor.png", "sword_01_2"),
            ("sheld_galahadwhite_01_high.obj", "sword_galahadwhite_01_basecolor.png", "shield_01"),
        ],
    },
}

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})


def xor_decrypt_tail16(data: bytes):
    if data[:7] == b"UnityFS":
        return data, "plain_unityfs"
    if len(data) <= 16:
        return data, "too_short"
    key = data[-16:]
    body = data[:-16]
    dec = bytes(b ^ key[i & 15] for i, b in enumerate(body))
    if dec[:7] == b"UnityFS":
        return dec, "xor_tail16_stripped"
    dec_full = bytes(b ^ key[i & 15] for i, b in enumerate(data))
    if dec_full[:7] == b"UnityFS":
        return dec_full, "xor_tail16_full"
    return dec, "xor_tail16_unknown"


def pmx_str(s: str) -> bytes:
    raw = s.encode("utf-16-le")
    return struct.pack("<i", len(raw)) + raw


def parse_obj_text(text: str):
    pos, uvs, nrm = [], [], []
    verts, vmap, faces = [], {}, []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        p = line.split()
        tag = p[0]
        if tag == "v" and len(p) >= 4:
            pos.append((-float(p[1]), float(p[2]), float(p[3])))
        elif tag == "vt" and len(p) >= 3:
            uvs.append((float(p[1]), 1.0 - float(p[2])))
        elif tag == "vn" and len(p) >= 4:
            nrm.append((-float(p[1]), float(p[2]), float(p[3])))
        elif tag == "f" and len(p) >= 4:
            ids = []
            for tok in p[1:]:
                if tok in vmap:
                    ids.append(vmap[tok])
                    continue
                sp = tok.split("/")
                vi = int(sp[0]) - 1 if sp[0] else 0
                ti = int(sp[1]) - 1 if len(sp) > 1 and sp[1] else -1
                ni = int(sp[2]) - 1 if len(sp) > 2 and sp[2] else -1
                idx = len(verts)
                verts.append((
                    pos[vi] if 0 <= vi < len(pos) else (0.0, 0.0, 0.0),
                    nrm[ni] if 0 <= ni < len(nrm) else (0.0, 1.0, 0.0),
                    uvs[ti] if 0 <= ti < len(uvs) else (0.0, 0.0),
                ))
                vmap[tok] = idx
                ids.append(idx)
            for i in range(1, len(ids) - 1):
                faces.append((ids[0], ids[i + 1], ids[i]))
    return verts, faces


def shift_verts(verts, dx, dy, dz):
    return [((p[0] + dx, p[1] + dy, p[2] + dz), n, t) for p, n, t in verts]


def bbox_y(verts):
    ys = [p[1] for p, _, _ in verts]
    xs = [p[0] for p, _, _ in verts]
    zs = [p[2] for p, _, _ in verts]
    return min(ys), max(ys), (min(xs) + max(xs)) / 2.0, (min(zs) + max(zs)) / 2.0


def write_pmx(out_path: Path, name_jp: str, name_en: str, vertices, faces, textures, materials):
    buf = bytearray()
    buf += b"PMX " + struct.pack("<fB", 2.0, 8) + bytes([0, 0, 4, 1, 1, 1, 1, 1])
    buf += pmx_str(name_jp) + pmx_str(name_en)
    buf += pmx_str(f"Starward v3 {name_en} (body+head+eye)") + pmx_str(f"Starward v3 {name_en}")

    buf += struct.pack("<i", len(vertices))
    for p, n, t in vertices:
        buf += struct.pack("<3f3f2fBbf", p[0], p[1], p[2], n[0], n[1], n[2], t[0], t[1], 0, 1, 1.0)

    buf += struct.pack("<i", len(faces) * 3)
    for a, b, c in faces:
        buf += struct.pack("<3I", a, b, c)

    buf += struct.pack("<i", len(textures))
    for tx in textures:
        buf += pmx_str(tx)

    buf += struct.pack("<i", len(materials))
    for m in materials:
        buf += pmx_str(m["name"]) + pmx_str(m["name"])
        buf += struct.pack("<4f3ff3fB4ffbbBBb",
            1.0, 1.0, 1.0, 1.0,
            0.25, 0.25, 0.25, 8.0,
            0.55, 0.55, 0.55,
            0x01,
            0.0, 0.0, 0.0, 1.0, 0.0,
            m["tex_idx"], -1, 0, 1, 0,
        )
        buf += pmx_str("") + struct.pack("<i", m["idx_count"])

    buf += struct.pack("<i", 2)
    buf += pmx_str("全ての親") + pmx_str("Mother") + struct.pack("<3fbiH3f", 0, 0, 0, -1, 0, 0x001E, 0, 0, 0)
    buf += pmx_str("センター") + pmx_str("Center") + struct.pack("<3fbiH3f", 0, 0, 0, 0, 0, 0x001E, 0, 0, 0)
    buf += struct.pack("<i", 0)
    buf += struct.pack("<i", 2)
    buf += pmx_str("Root") + pmx_str("Root") + struct.pack("<BiBb", 1, 1, 0, 0)
    buf += pmx_str("センター") + pmx_str("Center") + struct.pack("<BiBb", 0, 1, 0, 1)
    buf += struct.pack("<ii", 0, 0)
    out_path.write_bytes(buf)


def fetch_head_assets(report):
    HEAD_DIR.mkdir(parents=True, exist_ok=True)
    head_objs = {}
    eye_objs = {}
    face_texs = {}

    for label, url in CDN_HEAD_BUNDLES.items():
        print(f"[*] Downloading shared {label}...")
        r = SESSION.get(url, timeout=60)
        if r.status_code != 200:
            report.append(f"MISS {label}: HTTP {r.status_code}")
            continue
        dec, mode = xor_decrypt_tail16(r.content)
        report.append(f"OK {label}: {len(r.content)}B ({mode})")
        env = UnityPy.load(dec)
        for obj in env.objects:
            if obj.type.name == "Mesh":
                d = obj.read()
                nm = re.sub(r"[^A-Za-z0-9_.-]+", "_", getattr(d, "m_Name", None) or f"mesh_{obj.path_id}")
                txt = d.export()
                if "eye" in label:
                    eye_objs[nm] = txt
                else:
                    head_objs[nm] = txt
                (HEAD_DIR / f"{nm}.obj").write_text(txt, encoding="utf-8", errors="ignore")
            elif obj.type.name == "Texture2D":
                d = obj.read()
                nm = re.sub(r"[^A-Za-z0-9_.-]+", "_", getattr(d, "m_Name", None) or f"tex_{obj.path_id}")
                img = d.image
                if img is not None:
                    fn = f"{nm}.png"
                    p = HEAD_DIR / fn
                    img.save(p)
                    face_texs[fn] = p

    report.append(f"Shared loaded: head_meshes={len(head_objs)}, eye_meshes={len(eye_objs)}, face_texs={len(face_texs)}")
    return head_objs, eye_objs, face_texs


def index_files(root: Path, suffix: str):
    out = {}
    for p in root.rglob(f"*{suffix}"):
        out[p.name.split("__")[-1]] = p
    return out


def main():
    if WORK.exists():
        shutil.rmtree(WORK)
    EXTRACT.mkdir(parents=True, exist_ok=True)
    MODELS_ROOT.mkdir(parents=True, exist_ok=True)

    report = ["Starward Galahad v3 Build Report (Full Body + Shared female01 Head/Eye)", ""]

    zip_path = WORK / "source.zip"
    print(f"[*] Downloading body/weapon zip: {ZIP_URL}")
    with SESSION.get(ZIP_URL, stream=True, timeout=120) as r:
        r.raise_for_status()
        with zip_path.open("wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    f.write(chunk)

    with zipfile.ZipFile(zip_path, "r") as z:
        z.extractall(EXTRACT)

    objs = index_files(EXTRACT, ".obj")
    texs = index_files(EXTRACT, ".png")
    head_objs, eye_objs, face_texs = fetch_head_assets(report)

    # Pick primary face diffuse texture
    face_tex_name = ""
    for k in ("face", "color", "head01"):
        for fn in sorted(face_texs.keys()):
            if k in fn.lower():
                face_tex_name = fn
                break
        if face_tex_name:
            break

    report.append(f"Primary face texture: {face_tex_name or 'NONE'}")
    report.append("")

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
        body_bbox = None

        for obj_short, tex_short, mat_name in spec["parts"]:
            obj_p = objs.get(obj_short)
            if not obj_p:
                report.append(f"  [WARN] Missing OBJ: {obj_short}")
                continue
            vs, fs = parse_obj_text(obj_p.read_text(encoding="utf-8", errors="ignore"))
            if mat_name == "body01" and vs:
                body_bbox = bbox_y(vs)
            v_off = len(all_verts)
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

            materials.append({"name": mat_name, "tex_idx": t_idx, "idx_count": len(fs) * 3})

        # Attach shared female01 head + eye aligned to body neck
        if spec["attach_head"] and head_objs:
            head_parsed = []
            for hname, htxt in sorted(head_objs.items()):
                hvs, hfs = parse_obj_text(htxt)
                if hvs and hfs:
                    head_parsed.append((hname, hvs, hfs))
            eye_parsed = []
            for ename, etxt in sorted(eye_objs.items()):
                evs, efs = parse_obj_text(etxt)
                if evs and efs:
                    eye_parsed.append((ename, evs, efs))

            dx, dy, dz = 0.0, 0.0, 0.0
            if head_parsed and body_bbox:
                all_hverts = [v for _, hv, _ in head_parsed for v in hv]
                h_ymin, h_ymax, h_cx, h_cz = bbox_y(all_hverts)
                b_ymin, b_ymax, b_cx, b_cz = body_bbox
                if h_ymin < 0.8:
                    # Head is in local origin -> move onto body neck
                    dx = b_cx - h_cx
                    dy = (b_ymax - 0.03) - h_ymin
                    dz = b_cz - h_cz
                report.append(f"  [{folder_name}] body_y=({b_ymin:.3f},{b_ymax:.3f}) head_y=({h_ymin:.3f},{h_ymax:.3f}) shift=({dx:.3f},{dy:.3f},{dz:.3f})")

            # Ensure face texture copied
            face_tidx = -1
            if face_tex_name and face_tex_name in face_texs:
                if face_tex_name not in tex_to_idx:
                    shutil.copy2(face_texs[face_tex_name], out_dir / face_tex_name)
                    tex_to_idx[face_tex_name] = len(tex_list)
                    tex_list.append(face_tex_name)
                face_tidx = tex_to_idx[face_tex_name]

            for hname, hvs, hfs in head_parsed:
                hvs_s = shift_verts(hvs, dx, dy, dz)
                v_off = len(all_verts)
                all_verts.extend(hvs_s)
                all_faces.extend([(a + v_off, b + v_off, c + v_off) for a, b, c in hfs])
                materials.append({"name": f"head_{hname}", "tex_idx": face_tidx, "idx_count": len(hfs) * 3})

            for ename, evs, efs in eye_parsed:
                evs_s = shift_verts(evs, dx, dy, dz)
                v_off = len(all_verts)
                all_verts.extend(evs_s)
                all_faces.extend([(a + v_off, b + v_off, c + v_off) for a, b, c in efs])
                materials.append({"name": f"eye_{ename}", "tex_idx": face_tidx, "idx_count": len(efs) * 3})

        pmx_out = out_dir / f"{folder_name}.pmx"
        write_pmx(pmx_out, spec["name_jp"], spec["name_en"], all_verts, all_faces, tex_list, materials)
        mb = pmx_out.stat().st_size / (1024 * 1024)
        line = f"[+] {pmx_out} ({mb:.2f} MB | verts={len(all_verts)} | tris={len(all_faces)} | mats={len(materials)} | tex={len(tex_list)})"
        print(line)
        report.append(line)

    (WORK / "v3_report.txt").write_text("\n".join(report), encoding="utf-8")

    # Package full v3 release ZIP containing all 4 folders
    zip_out = "starward_galahad_v3_full_pmx.zip"
    with zipfile.ZipFile(zip_out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for p in MODELS_ROOT.rglob("*"):
            if p.is_file() and p.parts[1] in TARGETS:
                zf.write(p, p.as_posix())
        zf.write(WORK / "v3_report.txt", "v3_report.txt")

    gh_env = os.environ.get("GITHUB_ENV")
    if gh_env:
        with open(gh_env, "a", encoding="utf-8") as f:
            f.write(f"V3_ZIP={zip_out}\n")

    print(f"[+] Packaged {zip_out}")


if __name__ == "__main__":
    main()
