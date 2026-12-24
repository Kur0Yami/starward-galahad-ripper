import os
import re
import shutil
import struct
import zipfile
from pathlib import Path

import requests
import UnityPy

CDN_HOST = "cdn-xzy-cp.shengtiangames.com"
ART_VER = int(os.environ.get("ART_VER", "470").strip() or "470")

WORK = Path("_head_work")
DIR_RAW = WORK / "decrypted_bundles"
DIR_OBJ = WORK / "meshes_obj"
DIR_TEX = WORK / "textures_png"
MODELS_OUT = Path("models") / "female01_head"
TEX_OUT = MODELS_OUT / "textures"

for d in (DIR_RAW, DIR_OBJ, DIR_TEX, MODELS_OUT, TEX_OUT):
    d.mkdir(parents=True, exist_ok=True)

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


def parse_entries(data: bytes):
    entries = []
    seen = set()
    for m in re.finditer(rb"([a-zA-Z0-9_./\-]{6,220}\.bundle)", data):
        nb = m.group(1)
        st, ed = m.start(1), m.end(1)
        if st < 2 or ed + 56 > len(data):
            continue
        if struct.unpack_from("<H", data, st - 2)[0] != len(nb):
            continue
        if struct.unpack_from("<H", data, ed + 4)[0] != 32:
            continue
        fhash_b = data[ed + 6 : ed + 38]
        if not re.fullmatch(rb"[0-9a-f]{32}", fhash_b):
            continue
        if struct.unpack_from("<H", data, ed + 38)[0] != 8:
            continue
        fsize = struct.unpack_from("<Q", data, ed + 48)[0]
        bn = nb.decode("ascii", "ignore")
        fh = fhash_b.decode("ascii")
        if (bn, fh) in seen:
            continue
        seen.add((bn, fh))
        entries.append((bn, fh, fsize))
    return entries


def pmx_str(s: str) -> bytes:
    raw = s.encode("utf-16-le")
    return struct.pack("<i", len(raw)) + raw


def parse_obj_text(obj_text: str):
    pos, uvs, nrm = [], [], []
    verts, vmap, faces = [], {}, []
    for line in obj_text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        p = line.split()
        t = p[0]
        if t == "v" and len(p) >= 4:
            pos.append((-float(p[1]), float(p[2]), float(p[3])))
        elif t == "vt" and len(p) >= 3:
            uvs.append((float(p[1]), 1.0 - float(p[2])))
        elif t == "vn" and len(p) >= 4:
            nrm.append((-float(p[1]), float(p[2]), float(p[3])))
        elif t == "f" and len(p) >= 4:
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


def write_pmx(out_path: Path, name: str, verts, faces, tex_rel: str):
    buf = bytearray()
    buf += b"PMX " + struct.pack("<fB", 2.0, 8) + bytes([0, 0, 4, 1, 1, 1, 1, 1])
    buf += pmx_str(name) + pmx_str(name) + pmx_str(f"Starward shared {name}") + pmx_str(f"Starward shared {name}")

    buf += struct.pack("<i", len(verts))
    for p, n, t in verts:
        buf += struct.pack("<3f3f2fBbf", p[0], p[1], p[2], n[0], n[1], n[2], t[0], t[1], 0, 1, 1.0)

    buf += struct.pack("<i", len(faces) * 3)
    for a, b, c in faces:
        buf += struct.pack("<3I", a, b, c)

    if tex_rel:
        buf += struct.pack("<i", 1) + pmx_str(tex_rel)
        tidx = 0
    else:
        buf += struct.pack("<i", 0)
        tidx = -1

    buf += struct.pack("<i", 1)
    buf += pmx_str(name) + pmx_str(name)
    buf += struct.pack("<4f3ff3fB4ffbBBb",
        1.0, 1.0, 1.0, 1.0,
        0.2, 0.2, 0.2, 6.0,
        0.55, 0.55, 0.55,
        0x01,
        0.0, 0.0, 0.0, 1.0, 0.0,
        tidx, -1, 0, 1, 0,
    )
    buf += pmx_str("") + struct.pack("<i", len(faces) * 3)

    buf += struct.pack("<i", 2)
    buf += pmx_str("全ての親") + pmx_str("Mother") + struct.pack("<3fbiH3f", 0, 0, 0, -1, 0, 0x001E, 0, 0, 0)
    buf += pmx_str("センター") + pmx_str("Center") + struct.pack("<3fbiH3f", 0, 0, 0, 0, 0, 0x001E, 0, 0, 0)
    buf += struct.pack("<i", 0)
    buf += struct.pack("<i", 2)
    buf += pmx_str("Root") + pmx_str("Root") + struct.pack("<BiBb", 1, 1, 0, 0)
    buf += pmx_str("センター") + pmx_str("Center") + struct.pack("<BiBb", 0, 1, 0, 1)
    buf += struct.pack("<ii", 0, 0)
    out_path.write_bytes(buf)


def pick_texture(mesh_name: str, all_tex_names):
    ml = mesh_name.lower()
    if "head01" in ml:
        keys = ["head01_face", "head01_color", "head01"]
    elif "head02" in ml:
        keys = ["head02_face", "head02_color", "head02"]
    elif "head03" in ml:
        keys = ["head03_color", "head03_face", "head03"]
    else:
        keys = ["eye", "face"]
    for k in keys:
        for tn in all_tex_names:
            if k in tn.lower():
                return f"textures/{tn}"
    return ""


def main():
    man_url = f"https://{CDN_HOST}/Bundles/Android/Art3D/{ART_VER}/Art3D_{ART_VER}.bytes"
    print(f"[*] Downloading {man_url} ...")
    man_data = SESSION.get(man_url, timeout=60).content
    entries = parse_entries(man_data)
    targets = [e for e in entries if "unit_head_female01_" in e[0].lower()]
    print(f"[*] Matched {len(targets)} shared female01 head/eye bundles.")

    report = [f"Starward female01 Head/Eye Rip (Art3D_{ART_VER})", f"Matched bundles: {len(targets)}", ""]
    saved_objs = []
    saved_texs = []

    for bn, fh, fsize in targets:
        url = f"https://{CDN_HOST}/Bundles/Android/Art3D/{ART_VER}/{fh}.bundle"
        r = SESSION.get(url, timeout=60)
        if r.status_code != 200:
            report.append(f"MISS HTTP {r.status_code}: {bn}")
            continue
        dec, mode = xor_decrypt_tail16(r.content)
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", bn)
        (DIR_RAW / safe).write_bytes(dec)

        mc = tc = 0
        try:
            env = UnityPy.load(dec)
            for obj in env.objects:
                try:
                    if obj.type.name == "Mesh":
                        d = obj.read()
                        nm = re.sub(r"[^A-Za-z0-9_.-]+", "_", getattr(d, "m_Name", None) or f"mesh_{obj.path_id}")
                        ot = d.export()
                        (DIR_OBJ / f"{nm}.obj").write_text(ot, encoding="utf-8", errors="ignore")
                        saved_objs.append((nm, ot))
                        mc += 1
                    elif obj.type.name == "Texture2D":
                        d = obj.read()
                        nm = re.sub(r"[^A-Za-z0-9_.-]+", "_", getattr(d, "m_Name", None) or f"tex_{obj.path_id}")
                        img = d.image
                        if img is not None:
                            fn = f"{nm}.png"
                            img.save(DIR_TEX / fn)
                            img.save(TEX_OUT / fn)
                            if fn not in saved_texs:
                                saved_texs.append(fn)
                            tc += 1
                except Exception as ex:
                    report.append(f"  [OBJ ERR] {bn}: {ex}")
        except Exception as ex:
            report.append(f"  [UNITYPY ERR] {bn}: {ex}")

        report.append(f"OK: {bn} ({len(r.content)}B, {mode}) -> meshes={mc}, tex={tc}")
        print(f"  OK: {bn} -> meshes={mc}, tex={tc}")

    # Clean old pmx inside models/female01_head before writing fresh ones
    for old_pmx in MODELS_OUT.glob("*.pmx"):
        old_pmx.unlink()

    built = []
    for nm, ot in saved_objs:
        vs, fs = parse_obj_text(ot)
        if not vs or not fs:
            continue
        tex_rel = pick_texture(nm, saved_texs)
        out_pmx = MODELS_OUT / f"{nm}.pmx"
        write_pmx(out_pmx, nm, vs, fs, tex_rel)
        built.append(f"{out_pmx.name} (verts={len(vs)}, tris={len(fs)}, tex={tex_rel or 'none'})")
        print(f"[+] Built {out_pmx}")

    report += ["", "Built PMX files:"] + [f"  {b}" for b in built]
    (WORK / "report.txt").write_text("\n".join(report), encoding="utf-8")

    zip_name = "starward_female01_head.zip"
    with zipfile.ZipFile(zip_name, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for p in WORK.rglob("*"):
            if p.is_file():
                zf.write(p, p.relative_to(WORK))

    gh_env = os.environ.get("GITHUB_ENV")
    if gh_env:
        with open(gh_env, "a", encoding="utf-8") as f:
            f.write(f"HEAD_ZIP={zip_name}\n")
            f.write(f"HEAD_SUMMARY=pmx={len(built)}, meshes={len(saved_objs)}, tex={len(saved_texs)}\n")
    print(f"[+] Done! pmx={len(built)}, textures={len(saved_texs)}")


if __name__ == "__main__":
    main()
