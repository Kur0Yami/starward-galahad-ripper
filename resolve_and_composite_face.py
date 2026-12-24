#!/usr/bin/env python3
"""
resolve_and_composite_face.py
1. Reads decrypted Starward UnityFS .bundle files via UnityPy.
2. Lists every external CAB- dependency referenced by head/eye material bundles
   and reports which ones are missing locally.
3. Optional (--fetch-cdn): scans an Art3D_*.bytes manifest, downloads + tail-16 XOR
   decrypts candidate shared/head/eye bundles from the Starward CDN until every
   referenced CAB- hash is resolved (intended for GitHub Actions / ubuntu-latest).
4. Extracts head/eye textures and auto-composites Starward face material layers
   (_FaceMap / _headTex, _LipTex / _lips, _NoseTex / _Nose, _CheekMap,
   _EyeShadowTex) using the exact material tint colors into ready-to-use PNGs.
"""
import argparse
import glob
import os
import re
import sys
import urllib.request
from typing import Dict, List, Optional, Set, Tuple

import numpy as np
from PIL import Image

try:
    import UnityPy
except ImportError:
    print("ERROR: UnityPy is required. Install with: pip install UnityPy", file=sys.stderr)
    sys.exit(1)

DEFAULT_CDN_BASE = "https://cdn-xzy-cp.shengtiangames.com/"


def xor_tail_16(data: bytes) -> bytes:
    """Decrypt Starward tail-16 XOR obfuscation if the header isn't already UnityFS."""
    if data[:7] == b"UnityFS":
        return data
    if len(data) < 32:
        return data
    key = data[-16:]
    body = bytearray(data[:-16])
    for i in range(min(len(body), 256)):
        body[i] ^= key[i % 16]
    if bytes(body[:7]) == b"UnityFS":
        return bytes(body)
    # Fallback: XOR full body with repeating tail-16 key
    body_full = bytearray(data[:-16])
    for i in range(len(body_full)):
        body_full[i] ^= key[i % 16]
    if bytes(body_full[:7]) == b"UnityFS":
        return bytes(body_full)
    return data


def collect_cab_map(bundle_paths: List[str]) -> Tuple[Dict[str, str], Dict[int, Tuple[str, str, object]]]:
    """Build CAB -> bundle_path and path_id -> (bundle_name, tex_name, PIL.Image)."""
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
    """Return {missing_cab: [referencing_bundle_names]} for head/eye/mat bundles."""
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


def fetch_missing_from_manifest(
    manifest_path: str,
    cdn_base: str,
    out_dir: str,
    missing_cabs: Set[str],
    extra_keywords: Tuple[str, ...] = ("head", "eye", "face", "lip", "nose", "sdf", "brow", "lash", "cheek", "share"),
) -> List[str]:
    """
    Scan Art3D_*.bytes for candidate bundle paths matching extra_keywords,
    download + decrypt them, and keep any that supply a missing CAB-.
    """
    if not os.path.exists(manifest_path):
        print(f"[WARN] Manifest not found: {manifest_path}")
        return []
    raw = open(manifest_path, "rb").read()
    all_bundles = sorted(set(m.decode("ascii", "ignore") for m in re.findall(rb"[a-zA-Z0-9_./-]+\.bundle", raw)))
    candidates = [
        b for b in all_bundles
        if any(k in b.lower() for k in extra_keywords)
        and "effectprefabs" not in b.lower()
        and "animation" not in b.lower()
    ]
    print(f"[INFO] Found {len(candidates)} candidate bundles in {os.path.basename(manifest_path)} for {len(missing_cabs)} missing CABs.")
    saved: List[str] = []
    remaining = set(missing_cabs)
    os.makedirs(out_dir, exist_ok=True)
    headers = {"User-Agent": "Mozilla/5.0"}

    for rel in candidates:
        if not remaining:
            break
        # Try common Art3D CDN path layouts
        urls = [
            f"{cdn_base.rstrip('/')}/Art3D/{rel}",
            f"{cdn_base.rstrip('/')}/{rel}",
        ]
        data = None
        for url in urls:
            try:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=15) as resp:
                    if resp.status == 200:
                        data = resp.read()
                        break
            except Exception:
                continue
        if not data:
            continue
        dec = xor_tail_16(data)
        if dec[:7] != b"UnityFS":
            continue
        tmp_path = os.path.join(out_dir, "_probe.bundle")
        with open(tmp_path, "wb") as f:
            f.write(dec)
        try:
            env = UnityPy.load(tmp_path)
            found_cabs = set()
            for k, sf in env.files.items():
                if hasattr(sf, "files"):
                    for sk in sf.files.keys():
                        if sk.startswith("CAB-") and not sk.endswith((".resS", ".resource")):
                            found_cabs.add(sk)
                elif k.startswith("CAB-"):
                    found_cabs.add(k)
            hit = found_cabs & remaining
            if hit:
                final_name = "resolved__" + rel.replace("/", "_")
                final_path = os.path.join(out_dir, final_name)
                os.replace(tmp_path, final_path)
                saved.append(final_path)
                remaining -= hit
                print(f"[RESOLVED] {final_name} -> {sorted(hit)}")
            else:
                os.remove(tmp_path)
        except Exception:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

    print(f"[INFO] Resolved {len(missing_cabs) - len(remaining)}/{len(missing_cabs)} missing CABs.")
    if remaining:
        print(f"[WARN] Still missing CABs: {sorted(remaining)}")
    return saved


def color_tuple(col_obj) -> Tuple[float, float, float, float]:
    return (float(col_obj.r), float(col_obj.g), float(col_obj.b), float(col_obj.a))


def tint_and_blend(canvas: np.ndarray, layer_img: Image.Image, color: Tuple[float, float, float, float], mode: str = "alpha") -> np.ndarray:
    """Blend an RGBA layer onto an RGB float32 canvas [0..1] using material tint color."""
    if layer_img.size != (canvas.shape[1], canvas.shape[0]):
        layer_img = layer_img.resize((canvas.shape[1], canvas.shape[0]), Image.Resampling.LANCZOS)
    arr = np.array(layer_img.convert("RGBA"), dtype=np.float32) / 255.0
    rgb = arr[..., :3] * np.array(color[:3], dtype=np.float32)
    alpha = arr[..., 3:4]
    if mode == "multiply":
        out = canvas * (1.0 - alpha) + (canvas * rgb) * alpha
    elif mode == "luma_mask":
        # Some Starward nose/lip masks store coverage in RGB luminance or R channel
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
        env = UnityPy.load(bpath)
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

            # Base skin color (fallback 512x512 solid peach if _FaceMap missing)
            base_color = col_map.get("_FaceColor", col_map.get("_Face_Color", (1.0, 0.90, 0.86, 1.0)))
            canvas = np.ones((512, 512, 3), dtype=np.float32) * np.array(base_color[:3], dtype=np.float32)

            report_lines = [f"Material: {mname} ({bname})"]

            # Order: base face map -> cheek -> eyeshadow -> nose -> lips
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
                if tex_keys[0] == "_FaceMap":
                    # Save raw base map alongside
                    raw_path = os.path.join(out_dir, f"{mname}_raw_{tname}.png")
                    img.save(raw_path)
                    # Blend raw FaceMap (preserving ear shading) over _FaceColor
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

    return exported


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bundles-dir", required=True, help="Folder containing decrypted .bundle files")
    ap.add_argument("--out-dir", default="composited_faces", help="Output folder for composited face PNGs")
    ap.add_argument("--filter", default="galahad", help="Substring filter for Material names (empty = all)")
    ap.add_argument("--manifest", default="", help="Optional path to Art3D_*.bytes manifest")
    ap.add_argument("--cdn-base", default=DEFAULT_CDN_BASE, help="Starward CDN base URL")
    ap.add_argument("--fetch-cdn", action="store_true", help="Attempt to fetch missing CAB- bundles from CDN")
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
            cdn_base=args.cdn_base,
            out_dir=os.path.join(args.bundles_dir, "_resolved_deps"),
            missing_cabs=set(missing.keys()),
        )
        if resolved:
            bundle_paths.extend(resolved)
            cab_map, tex_by_pid = collect_cab_map(bundle_paths)

    composite_face_materials(bundle_paths, tex_by_pid, args.out_dir, filter_substr=args.filter)


if __name__ == "__main__":
    main()