import concurrent.futures
import os
import re
import sys
import zipfile
from pathlib import Path
from urllib.parse import quote

import requests
import UnityPy

CDN_HOST = os.environ.get("CDN_HOST", "cdn-xzy-cp.shengtiangames.com").strip()
KEYWORDS = [k.strip().lower() for k in os.environ.get("KEYWORDS", "galahad").split(",") if k.strip()]
CATEGORIES = [c.strip() for c in os.environ.get("CATEGORIES", "CharacterMesh,Art3D").split(",") if c.strip()]
SCAN_SPAN = max(20, min(600, int(os.environ.get("SCAN_SPAN", "220"))))
MAX_BUNDLES = max(1, min(100, int(os.environ.get("MAX_BUNDLES", "30"))))

BASE_START = {
    "CharacterMesh": 124,
    "Art3D": 347,
    "AnimationPacket": 173,
}

OUT = Path("rip_out")
DIR_MAN = OUT / "manifests"
DIR_RAW = OUT / "decrypted_bundles"
DIR_MESH = OUT / "meshes_obj"
DIR_TEX = OUT / "textures_png"
DIR_TXT = OUT / "text_assets"
for d in (DIR_MAN, DIR_RAW, DIR_MESH, DIR_TEX, DIR_TXT):
    d.mkdir(parents=True, exist_ok=True)

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
})


def xor_decrypt_tail16(data: bytes):
    """Decrypt Starward bundle using last 16 bytes as XOR key."""
    if data[:7] == b"UnityFS":
        return data, "plain_unityfs"
    if len(data) <= 16:
        return data, "too_short"
    key = data[-16:]
    body = data[:-16]
    dec_strip = bytes(b ^ key[i & 15] for i, b in enumerate(body))
    if dec_strip[:7] == b"UnityFS":
        return dec_strip, "xor_tail16_stripped"
    dec_full = bytes(b ^ key[i & 15] for i, b in enumerate(data))
    if dec_full[:7] == b"UnityFS":
        return dec_full, "xor_tail16_full"
    return dec_strip, "xor_tail16_unknown_header"


def check_manifest_ver(cat: str, ver: int):
    url = f"https://{CDN_HOST}/Bundles/Android/{cat}/{ver}/{cat}_{ver}.bytes"
    try:
        r = SESSION.head(url, timeout=8, allow_redirects=True)
        if r.status_code == 200:
            return ver, url
        if r.status_code in (403, 405):
            g = SESSION.get(url, timeout=8, stream=True)
            code = g.status_code
            g.close()
            if code == 200:
                return ver, url
    except Exception:
        pass
    return None


def find_latest_manifest(cat: str):
    start = BASE_START.get(cat, 100)
    vers = list(range(start, start + SCAN_SPAN + 1))
    found = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        for res in ex.map(lambda v: check_manifest_ver(cat, v), vers):
            if res:
                found.append(res)
    if not found:
        return None, None, []
    found.sort(key=lambda x: x[0])
    latest_ver, latest_url = found[-1]
    return latest_ver, latest_url, [v for v, _ in found]


def extract_ascii_strings(data: bytes):
    return [m.decode("ascii", "ignore") for m in re.findall(rb"[\x20-\x7e]{5,}", data)]


def find_bundle_candidates(data: bytes, cat: str, ver: int):
    strings = extract_ascii_strings(data)
    hits = set()
    kw_hits = set()
    bundle_re = re.compile(r"[A-Za-z0-9_./\-]{3,}\.(?:bundle|ab|bytes|unity3d)", re.I)
    for s in strings:
        sl = s.lower()
        if any(k in sl for k in KEYWORDS):
            kw_hits.add(s[:220])
            for bm in bundle_re.findall(s):
                hits.add(bm)
    return sorted(hits), sorted(kw_hits)


def try_download_bundle(cat: str, ver: int, rel_path: str):
    clean = rel_path.lstrip("/")
    candidates = [
        f"https://{CDN_HOST}/Bundles/Android/{cat}/{ver}/{quote(clean)}",
        f"https://{CDN_HOST}/Bundles/Android/{cat}/{quote(clean)}",
        f"https://{CDN_HOST}/Bundles/Android/{quote(clean)}",
    ]
    base = os.path.basename(clean)
    if base != clean:
        candidates.append(f"https://{CDN_HOST}/Bundles/Android/{cat}/{ver}/{quote(base)}")
    for url in candidates:
        try:
            r = SESSION.get(url, timeout=20)
            if r.status_code == 200 and len(r.content) > 64:
                return url, r.content
        except Exception:
            pass
    return None, None


def extract_unity_assets(bundle_bytes: bytes, tag: str, report_lines: list):
    mesh_count = 0
    tex_count = 0
    txt_count = 0
    try:
        env = UnityPy.load(bundle_bytes)
    except Exception as e:
        report_lines.append(f"  [UnityPy ERROR] {tag}: {e}")
        return mesh_count, tex_count, txt_count

    for obj in env.objects:
        t = obj.type.name
        try:
            if t == "Mesh":
                d = obj.read()
                name = re.sub(r"[^A-Za-z0-9_.-]+", "_", getattr(d, "m_Name", None) or f"mesh_{obj.path_id}")
                out_file = DIR_MESH / f"{tag}__{name}.obj"
                out_file.write_text(d.export(), encoding="utf-8", errors="ignore")
                mesh_count += 1
            elif t == "Texture2D":
                d = obj.read()
                name = re.sub(r"[^A-Za-z0-9_.-]+", "_", getattr(d, "m_Name", None) or f"tex_{obj.path_id}")
                img = d.image
                if img is not None:
                    img.save(DIR_TEX / f"{tag}__{name}.png")
                    tex_count += 1
            elif t == "TextAsset":
                d = obj.read()
                name = re.sub(r"[^A-Za-z0-9_.-]+", "_", getattr(d, "m_Name", None) or f"txt_{obj.path_id}")
                raw = d.m_Script
                if isinstance(raw, str):
                    (DIR_TXT / f"{tag}__{name}.txt").write_text(raw, encoding="utf-8", errors="ignore")
                else:
                    (DIR_TXT / f"{tag}__{name}.bin").write_bytes(bytes(raw))
                txt_count += 1
        except Exception as e:
            report_lines.append(f"  [OBJ ERROR] {tag} ({t} {obj.path_id}): {e}")
    return mesh_count, tex_count, txt_count


def main():
    report = [
        f"Starward Rip Report",
        f"CDN_HOST: {CDN_HOST}",
        f"KEYWORDS: {KEYWORDS}",
        f"CATEGORIES: {CATEGORIES}",
        f"SCAN_SPAN: +{SCAN_SPAN}",
        f"MAX_BUNDLES: {MAX_BUNDLES}",
        "",
    ]

    total_downloaded = 0
    total_meshes = 0
    total_tex = 0

    for cat in CATEGORIES:
        print(f"[*] Scanning latest manifest for {cat} on {CDN_HOST}...")
        latest_ver, latest_url, all_vers = find_latest_manifest(cat)
        if not latest_ver:
            msg = f"[{cat}] Tidak ada manifest HTTP 200 di rentang scan."
            print(msg)
            report.append(msg)
            continue

        msg = f"[{cat}] Versi terbaru terdeteksi: {latest_ver} (total ditemukan: {len(all_vers)}) -> {latest_url}"
        print(msg)
        report.append(msg)

        r = SESSION.get(latest_url, timeout=30)
        if r.status_code != 200:
            report.append(f"  Gagal mengunduh manifest: HTTP {r.status_code}")
            continue

        raw_man = r.content
        man_path = DIR_MAN / f"{cat}_{latest_ver}.bytes"
        man_path.write_bytes(raw_man)

        dec_man, dec_mode = xor_decrypt_tail16(raw_man)
        report.append(f"  Manifest size: {len(raw_man)} bytes | decrypt mode: {dec_mode}")

        # Search both raw and decrypted manifest bytes
        b_raw, k_raw = find_bundle_candidates(raw_man, cat, latest_ver)
        b_dec, k_dec = find_bundle_candidates(dec_man, cat, latest_ver)
        candidates = sorted(set(b_raw) | set(b_dec))
        kw_strings = sorted(set(k_raw) | set(k_dec))

        report.append(f"  Keyword string hits: {len(kw_strings)} | Bundle candidate hits: {len(candidates)}")
        for ks in kw_strings[:80]:
            report.append(f"    STR: {ks}")

        for rel in candidates:
            if total_downloaded >= MAX_BUNDLES:
                report.append("  Mencapai batas MAX_BUNDLES, menghentikan unduhan tambahan.")
                break
            print(f"  -> Trying bundle: {rel}")
            dl_url, bdata = try_download_bundle(cat, latest_ver, rel)
            if not bdata:
                report.append(f"    MISS: {rel}")
                continue
            dec_b, bmode = xor_decrypt_tail16(bdata)
            safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", os.path.basename(rel))
            out_bundle = DIR_RAW / f"{cat}_{latest_ver}__{safe_name}"
            out_bundle.write_bytes(dec_b)
            total_downloaded += 1
            mc, tc, xc = extract_unity_assets(dec_b, f"{cat}__{safe_name}", report)
            total_meshes += mc
            total_tex += tc
            report.append(f"    OK: {dl_url} ({len(bdata)}B, {bmode}) -> meshes={mc}, tex={tc}, txt={xc}")

        report.append("")

    report.append(f"SUMMARY: bundles={total_downloaded}, meshes={total_meshes}, textures={total_tex}")
    (OUT / "report.txt").write_text("\n".join(report), encoding="utf-8")

    kw_slug = re.sub(r"[^a-z0-9]+", "_", "_".join(KEYWORDS)).strip("_") or "starward"
    zip_name = f"starward_{kw_slug}.zip"
    with zipfile.ZipFile(zip_name, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for p in OUT.rglob("*"):
            if p.is_file():
                zf.write(p, p.relative_to(OUT))

    print(f"[+] Done! Packaged {zip_name} (bundles={total_downloaded}, meshes={total_meshes}, textures={total_tex})")
    if os.path.exists("GITHUB_ENV"):
        pass
    gh_env = os.environ.get("GITHUB_ENV")
    if gh_env:
        with open(gh_env, "a", encoding="utf-8") as f:
            f.write(f"RIP_ZIP={zip_name}\n")
            f.write(f"RIP_SUMMARY=bundles={total_downloaded}, meshes={total_meshes}, textures={total_tex}\n")


if __name__ == "__main__":
    main()
