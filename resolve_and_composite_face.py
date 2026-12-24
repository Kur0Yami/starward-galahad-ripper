#!/usr/bin/env python3
"""
resolve_and_composite_face.py
1. Reads decrypted Starward UnityFS .bundle files via UnityPy.
2. Lists every external CAB- dependency referenced by head/eye material bundles
   and reports which ones are missing locally.
3. Optional (--fetch-cdn): parses an Art3D_*.bytes manifest using Starward's
   exact (bundle_name, 32-hex hash) table, downloads + tail-16 XOR decrypts
   candidate bundles from https://{cdn_host}/Bundles/Android/Art3D/{ver}/{hash}.bundle
   until every missing CAB- hash is resolved.
4. Extracts head/eye textures and auto-composites Starward face material layers
   (_FaceMap / _headTex, _LipTex / _lips, _NoseTex / _Nose, _CheekMap,
   _EyeShadowTex) using the exact material tint colors into ready-to-use PNGs.
"""
import argparse
import concurrent.futures
import glob
import os
import re
import struct
import sys
import urllib.request
from typing import Dict, List, Set, Tuple

import numpy as np
from PIL import Image

try:
    import UnityPy
except ImportError:
    print("ERROR: UnityPy is required. Install with: pip install UnityPy", file=sys.stderr)
    sys.exit(1)

DEFAULT_CDN_HOST = "cdn-xzy-cp.shengtiangames.com"


def xor_decrypt_tail16(data: bytes) -> bytes:
    """Decrypt Starward tail-16 XOR obfuscation."""
    if data[:7] == b"UnityFS":
        return data
    if len(data) <= 16:
        return data
    key, body = data[-16:], data[:-16]
    dec = bytes(b ^ key[i & 15] for i, b in enumerate(body))
    if dec[:7] == b"UnityFS":
        return dec
    dec_full = bytes(b ^ key[i & 15] for i, b in enumerate(data))
    if dec_full[:7] == b"UnityFS":
        return dec_full
    return dec


def parse_entries(data: bytes) -> List[Tuple[str, str]]:
    """Parse (bundle_name, 32-hex file_hash) entries from Starward Art3D_*.bytes."""
    entries: List[Tuple[str, str]] = []
    seen: Set[Tuple[str, str]] = set()
    for m in re.finditer(rb"([a-zA-Z0-9_./\\-]{6,220}\.bundle)", data):
        nb, st, ed = m.group(1), m.start(1), m.end(1)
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
        bn, fh = nb.decode("ascii", "ignore"), fhash_b.decode("ascii")
        if (bn, fh) not in seen:
            seen.add((bn, fh))
            entries.append((bn, fh))
    return entries


def collect_cab_map(bundle_paths: List[str]) -> Tuple[Dict[str, str], Dict[int, Tuple[str, str, object]]]:
    """Build CAB -> bundle_path and path_id -> (bundle_name, tex_name, Texture2D)."""
    cab_map: Dict[str, str] = {}
    tex_by_pid: Dict[int, Tuple[str, str, object]] = {}

    for bpath in bundle_paths:
        bname = os.path.basename(bpath)
        try:
            env = UnityPy.load(bpath)
        except Exception as exc:
            print(f"[WARN] Failed to load {bname}: {exc}")
            continue

        for k, sf in env.files.items():
            if hasattr(sf, "files"):
                for sk in sf.files.keys():
                    if sk.startswith("CAB-") and not sk.endswith((".resS", ".resource")):
                        cab_map[sk] = bpath
            elif k.startswith("CAB-") and not k.endswith((".resS", ".resource")):
                cab_map[k] = bpath

        for obj in env.objects:
            if obj.type.name == "Texture2D":
                try:
                    d = obj.read()
                    tex_by_pid[obj.path_id] = (bname, d.m_Name, d)
                except Exception:
                    pass
    return cab_map, tex_by_pid


def collect_missing_cabs(bundle_paths: List[str], cab_map: Dict[str, str]) -> Dict[str, List[str]]:
    """Return {missing_cab: [referencing_bundle_names]} for head/eye/mat/prefab bundles."""
    missing: Dict[str, List[str]] = {}
    for bpath in bundle_paths:
        bname = os.path.basename(bpath)
        if not any(k in bname.lower() for k in ("head", "eye", "mat", "prefab")):
            continue
        try:
            env = UnityPy.load(bpath)
        except Exception:
            continue
        for _, sf in env.files.items():
            subfiles = sf.files.values() if hasattr(sf, "files") else [sf]
            for ssf in subfiles:
                if not hasattr(ssf, "externals"):
                    continue
                for ext in ssf.externals:
                    cab = ext.path.split("/")[-1]
                    if cab.startswith("CAB-") and cab not in cab_map:
                        missing.setdefault(cab, []).append(bname)
    return missing


def _probe_one(args: Tuple[str, str, str, str, Set[str]]) -> Tuple[str, str, bytes, List[str]]:
    cdn_host, art_ver, bn, fh, missing_set = args
    url = f"https://{cdn_host}/Bundles/Android/Art3D/{art_ver}/{fh}.bundle"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            if resp.status != 200:
                return (bn, fh, b"", [])
            raw = resp.read()
    except Exception:
        return (bn, fh, b"", [])
    dec = xor_decrypt_tail16(raw)
    if dec[:7] != b"UnityFS":
        return (bn, fh, b"", [])
    try:
        env = UnityPy.load(dec)
        found_cabs: Set[str] = set()
        for k, sf in env.files.items():
            if hasattr(sf, "files"):
                for sk in sf.files.keys():
                    if sk.startswith("CAB-") and not sk.endswith((".resS", ".resource")):
                        found_cabs.add(sk)
            elif k.startswith("CAB-"):
                found_cabs.add(k)
        hit = sorted(found_cabs & missing_set)
        return (bn, fh, dec if hit else b"", hit)
    except Exception:
        return (bn, fh, b"", [])


def fetch_missing_from_manifest(
    manifest_path: str,
    cdn_host: str,
    art_ver: str,
    out_dir: str,
    missing_cabs: Set[str],
) -> List[str]:
    """
    Scan Art3D_*.bytes entries for head/eye/face/lip/nose/sdf/brow/lash/share/shader
    candidates, download by 32-hex hash, decrypt, and save any bundle that supplies a missing CAB-.
    """
    if not os.path.exists(manifest_path):
        print(f"[WARN] Manifest not found: {manifest_path}")
        return []
    raw = open(manifest_path, "rb").read()
    entries = parse_entries(raw)
    print(f"[INFO] Parsed {len(entries)} (bundle, hash) entries from {os.path.basename(manifest_path)}.")

    # Prioritize likely shared/head/eye/texture/shader bundles
    priority_kw = (
        "head", "eye", "face", "lip", "nose", "sdf", "brow", "lash", "cheek",
        "share", "common", "shader", "global", "render_v2_texture", "female02",
        "galahad", "skysaber", "ramp", "mask", "material",
    )
    candidates = [
        (bn, fh) for bn, fh in entries
        if any(k in bn.lower() for k in priority_kw)
        and "effectprefabs" not in bn.lower()
        and "animations" not in bn.lower()
        and "audio" not in bn.lower()
    ]
    print(f"[INFO] Probing {len(candidates)} candidate bundles for {len(missing_cabs)} missing CABs...")

    os.makedirs(out_dir, exist_ok=True)
    saved: List[str] = []
    remaining = set(missing_cabs)

    tasks = [(cdn_host, art_ver, bn, fh, remaining) for bn, fh in candidates]
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        for bn, fh, dec, hits in ex.map(_probe_one, tasks):
            if not hits:
                continue
            new_hits = [h for h in hits if h in remaining]
            if not new_hits:
                continue
            safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", bn)
            final_path = os.path.join(out_dir, f"resolved_Art3D_{art_ver}__{safe_name}")
            with open(final_path, "wb") as f:
                f.write(dec)
            saved.append(final_path)
            remaining -= set(new_hits)
            print(f"[RESOLVED] {safe_name} ({len(dec)/1024:.1f} KB) -> {new_hits}")

    print(f"[INFO] Resolved {len(missing_cabs) - len(remaining)}/{len(missing_cabs)} missing CABs.")
    if remaining:
        print(f"[WARN] Still missing CABs ({len(remaining)}): {sorted(remaining)}")
    return saved


def color_tuple(col_obj) -> Tuple[float, float, float, float]:
    return (float(col_obj.r), float(col_obj.g), float(col_obj.b), float(col_obj.a))


def tint_and_blend(
    canvas: np.ndarray,
    layer_img: Image.Image,
    color: Tuple[float, float, float, float],
    mode: str = "alpha",
) -> np.ndarray:
    """Blend an RGBA layer onto an RGB float32 canvas [0..1] using material tint color."""
    if layer_img.size != (canvas.shape[1], canvas.shape[0]):
        layer_img = layer_img.resize((canvas.shape[1], canvas.shape[0]), Image.Resampling.LANCZOS)
    arr = np.array(layer_img.convert("RGBA"), dtype=np.float32) / 255.0
    rgb = arr[..., :3] * np.array(color[:3], dtype=np.float32)
    alpha = arr[..., 3:4]
    if mode == "multiply":
        out = canvas * (1.0 - alpha) + (canvas * rgb) * alpha
    elif mode == "luma_mask":
        mask = np.maximum(alpha[..., 0], arr[..., 0])[..., None]
        out = canvas * (1.0 - mask) + np.array(color[:3], dtype=np.float32) * mask
    else:
        out = canvas * (1.0 - alpha) + rgb * alpha
    return np.clip(out, 0.0, 1.0)


def composite_face_materials(
    bundle_paths: List[str],
    tex_by_pid: Dict[int, Tuple[str, str, object]],
    out_dir: str,
    filter_substr: str = "galahad",
) -> List[str]:
    """Composite every matching Material in head*mat.bundle into a single RGB PNG."""
    os.makedirs(out_dir, exist_ok=True)
    exported: List[str] = []

    for bpath in bundle_paths:
        bname = os.path.basename(bpath)
        if "head" not in bname.lower() or "mat" not in bname.lower():
            continue
        try:
            env = UnityPy.load(bpath)
        except Exception:
            continue
        for obj in env.objects:
            if obj.type.name != "Material":
                continue
            mat = obj.read()
            mname = mat.m_Name
            if filter_substr and filter_substr.lower() not in mname.lower():
                continue

            sp = getattr(mat, "m_SavedProperties", None)
            if not sp:
                continue

            tex_map = {k: v.m_Texture.m_PathID for k, v in sp.m_TexEnvs if v.m_Texture.m_PathID != 0}
            col_map = {k: color_tuple(v) for k, v in sp.m_Colors}

            base_color = col_map.get("_FaceColor", col_map.get("_Face_Color", (1.0, 0.90, 0.86, 1.0)))
            canvas = np.ones((512, 512, 3), dtype=np.float32) * np.array(base_color[:3], dtype=np.float32)

            report_lines = [f"Material: {mname} ({bname})"]

            layers = [
                (("_FaceMap", "_headTex", "_MainTex"), ("_FaceColor", "_headTex_Color", "_BaseColor"), "alpha"),
                (("_CheekMap",), ("_CheekColor",), "alpha"),
                (("_EyeShadowTex", "_eyeShadow"), ("_EyeShadowColor", "_eyeShadow_Color"), "alpha"),
                (("_NoseTex", "_Nose"), ("_NoseColor", "_nose_color"), "luma_mask"),
                (("_LipTex", "_lips"), ("_LipColor", "_lips_Color"), "luma_mask"),
            ]

            for tex_keys, col_keys, mode in layers:
                pid = next((tex_map[k] for k in tex_keys if k in tex_map), 0)
                if pid == 0:
                    continue
                tcol = next((col_map[k] for k in col_keys if k in col_map), (1.0, 1.0, 1.0, 1.0))
                info = tex_by_pid.get(pid)
                if info is None:
                    report_lines.append(f"  [MISSING] {tex_keys[0]} pid={pid} tint={tuple(round(c,3) for c in tcol)}")
                    continue
                _, tname, tobj = info
                img = tobj.image
                # Always dump the raw resolved texture layer
                raw_path = os.path.join(out_dir, f"{mname}_{tex_keys[0].lstrip('_')}_{tname}.png")
                img.save(raw_path)
                if tex_keys[0] == "_FaceMap":
                    canvas = np.ones((img.height, img.width, 3), dtype=np.float32) * np.array(base_color[:3], dtype=np.float32)
                    canvas = tint_and_blend(canvas, img, (1.0, 1.0, 1.0, 1.0), mode="alpha")
                else:
                    canvas = tint_and_blend(canvas, img, tcol, mode=mode)
                report_lines.append(f"  [BLENDED] {tex_keys[0]} -> {tname} ({img.size[0]}x{img.size[1]}) tint={tuple(round(c,3) for c in tcol)}")

            out_png = os.path.join(out_dir, f"{mname}_composited.png")
            Image.fromarray((canvas * 255.0).astype(np.uint8), mode="RGB").save(out_png)
            exported.append(out_png)
            print("\n".join(report_lines))
            print(f"  -> Saved: {out_png}")

    # Also dump any resolved eye textures matching filter_substr
    for bpath in bundle_paths:
        bname = os.path.basename(bpath)
        if "eye" not in bname.lower():
            continue
        try:
            env = UnityPy.load(bpath)
        except Exception:
            continue
        for obj in env.objects:
            if obj.type.name != "Material":
                continue
            mat = obj.read()
            if filter_substr and filter_substr.lower() not in mat.m_Name.lower():
                continue
            sp = getattr(mat, "m_SavedProperties", None)
            if not sp:
                continue
            for k, v in sp.m_TexEnvs:
                pid = v.m_Texture.m_PathID
                if pid == 0:
                    continue
                info = tex_by_pid.get(pid)
                if info is None:
                    print(f"EyeMat {mat.m_Name}: [MISSING] {k} pid={pid}")
                else:
                    _, tname, tobj = info
                    ep = os.path.join(out_dir, f"{mat.m_Name}_{k.lstrip('_')}_{tname}.png")
                    tobj.image.save(ep)
                    print(f"EyeMat {mat.m_Name}: [SAVED] {k} -> {ep}")

    return exported


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bundles-dir", required=True, help="Folder containing decrypted .bundle files")
    ap.add_argument("--out-dir", default="composited_faces", help="Output folder for composited face PNGs")
    ap.add_argument("--filter", default="galahad", help="Substring filter for Material names (empty = all)")
    ap.add_argument("--manifest", default="", help="Optional path to Art3D_*.bytes manifest")
    ap.add_argument("--art-ver", default="470", help="Art3D manifest version (e.g. 470)")
    ap.add_argument("--cdn-host", default=DEFAULT_CDN_HOST, help="Starward CDN host")
    ap.add_argument("--fetch-cdn", action="store_true", help="Fetch missing CAB- bundles from CDN via Art3D manifest hashes")
    args = ap.parse_args()

    bundle_paths = sorted(glob.glob(os.path.join(args.bundles_dir, "**", "*.bundle"), recursive=True))
    print(f"[INFO] Loaded {len(bundle_paths)} .bundle files from {args.bundles_dir}")

    cab_map, tex_by_pid = collect_cab_map(bundle_paths)
    missing = collect_missing_cabs(bundle_paths, cab_map)
    print(f"[INFO] Mapped {len(cab_map)} CABs, {len(tex_by_pid)} Texture2D objects, {len(missing)} missing external CABs.")
    for cab, refs in sorted(missing.items()):
        print(f"  MISSING {cab} <- {', '.join(sorted(set(refs)))}")

    if args.fetch_cdn and missing and args.manifest:
        resolved = fetch_missing_from_manifest(
            manifest_path=args.manifest,
            cdn_host=args.cdn_host,
            art_ver=args.art_ver,
            out_dir=os.path.join(args.bundles_dir, "_resolved_deps"),
            missing_cabs=set(missing.keys()),
        )
        if resolved:
            bundle_paths.extend(resolved)
            cab_map, tex_by_pid = collect_cab_map(bundle_paths)

    composite_face_materials(bundle_paths, tex_by_pid, args.out_dir, filter_substr=args.filter)


if __name__ == "__main__":
    main()