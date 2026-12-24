import concurrent.futures
import os
import re
import struct
import zipfile
from pathlib import Path

import requests
import UnityPy

CDN_HOST = os.environ.get("CDN_HOST", "cdn-xzy-cp.shengtiangames.com").strip()
KEYWORDS = [k.strip().lower() for k in os.environ.get("KEYWORDS", "galahadblack,galahadwhite").split(",") if k.strip()]
INCLUDE_HEAD = os.environ.get("INCLUDE_HEAD", "1").strip() in ("1", "true", "True", "yes")
SKIP_EFFECTS = os.environ.get("SKIP_EFFECTS", "1").strip() in ("1", "true", "True", "yes")
SCAN_SPAN = max(20, min(600, int(os.environ.get("SCAN_SPAN", "220"))))
MAX_BUNDLES = max(1, min(200, int(os.environ.get("MAX_BUNDLES", "80"))))

CATEGORIES = ["CharacterMesh", "Art3D"]
BASE_START = {
    "CharacterMesh": 124,
    "Art3D": 347,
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
    return dec, "xor_tail16_unknown_header"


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
    return found[-1][0], found[-1][1], [v for v, _ in found]


def parse_yooasset_entries(data: bytes):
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
        entries.append({"bundle_name": bn, "file_hash": fh, "file_size": fsize})
    return entries


def extract_unity_assets(bundle_bytes: bytes, tag: str, report_lines: list):
    mc = tc = xc = 0
    try:
        env = UnityPy.load(bundle_bytes)
    except Exception as e:
        report_lines.append(f"    [UnityPy ERROR] {tag}: {e}")
        return mc, tc, xc

    for obj in env.objects:
        t = obj.type.name
        try:
            if t == "Mesh":
                d = obj.read()
                name = re.sub(r"[^A-Za-z0-9_.-]+", "_", getattr(d, "m_Name", None) or f"mesh_{obj.path_id}")
                (DIR_MESH / f"{tag}__{name}.obj").write_text(d.export(), encoding="utf-8", errors="ignore")
                mc += 1
            elif t == "Texture2D":
                d = obj.read()
                name = re.sub(r"[^A-Za-z0-9_.-]+", "_", getattr(d, "m_Name", None) or f"tex_{obj.path_id}")
                img = d.image
                if img is not None:
                    img.save(DIR_TEX / f"{tag}__{name}.png")
                    tc += 1
            elif t == "TextAsset":
                d = obj.read()
                name = re.sub(r"[^A-Za-z0-9_.-]+", "_", getattr(d, "m_Name", None) or f"txt_{obj.path_id}")
                raw = d.m_Script
                if isinstance(raw, str):
                    (DIR_TXT / f"{tag}__{name}.txt").write_text(raw, encoding="utf-8", errors="ignore")
                else:
                    (DIR_TXT / f"{tag}__{name}.bin").write_bytes(bytes(raw))
                xc += 1
        except Exception as e:
            report_lines.append(f"    [OBJ ERROR] {tag} ({t} {obj.path_id}): {e}")
    return mc, tc, xc


def main():
    report = [
        "Starward Rip Report (v3 Raw Release + Shared female01 Head/Eye)",
        f"CDN_HOST: {CDN_HOST}",
        f"KEYWORDS: {KEYWORDS}",
        f"INCLUDE_HEAD: {INCLUDE_HEAD}",
        f"SKIP_EFFECTS: {SKIP_EFFECTS}",
        f"MAX_BUNDLES: {MAX_BUNDLES}",
        "",
    ]

    total_dl = total_mesh = total_tex = 0

    for cat in CATEGORIES:
        print(f"[*] Scanning latest manifest for {cat}...")
        latest_ver, latest_url, all_vers = find_latest_manifest(cat)
        if not latest_ver:
            report.append(f"[{cat}] Tidak ada manifest HTTP 200 di rentang scan.")
            continue

        msg = f"[{cat}] Versi terbaru: {latest_ver} (ditemukan {len(all_vers)} versi) -> {latest_url}"
        print(msg)
        report.append(msg)

        raw_man = SESSION.get(latest_url, timeout=60).content
        (DIR_MAN / f"{cat}_{latest_ver}.bytes").write_bytes(raw_man)

        entries = parse_yooasset_entries(raw_man)
        matched = []
        for e in entries:
            bn = e["bundle_name"].lower()
            is_kw = any(k in bn for k in KEYWORDS)
            is_head = INCLUDE_HEAD and (cat == "Art3D") and ("unit_head_female01_" in bn)
            if not (is_kw or is_head):
                continue
            if is_kw and not is_head and SKIP_EFFECTS:
                if any(x in bn for x in ("effectprefabs", "effect_skill", "effect_trail", "effect_transition", "bullets_")):
                    continue
            matched.append(e)

        report.append(f"  Header: {raw_man[:12]!r} | Total parsed: {len(entries)} | Matched: {len(matched)}")
        print(f"  Parsed {len(entries)}, matched {len(matched)}")

        # Prioritize character meshes & head models first
        def sort_key(item):
            bn = item["bundle_name"].lower()
            if "meshes" in bn:
                return (0, bn)
            if "unit_head_female01_" in bn and "model" in bn:
                return (1, bn)
            if "unit_head_female01_" in bn:
                return (2, bn)
            return (3, bn)

        matched.sort(key=sort_key)

        for e in matched:
            if total_dl >= MAX_BUNDLES:
                report.append("  Mencapai batas MAX_BUNDLES.")
                break
            bname = e["bundle_name"]
            fhash = e["file_hash"]
            url = f"https://{CDN_HOST}/Bundles/Android/{cat}/{latest_ver}/{fhash}.bundle"
            try:
                resp = SESSION.get(url, timeout=60)
                if resp.status_code != 200:
                    report.append(f"    MISS HTTP {resp.status_code}: {bname}")
                    continue
                dec_b, bmode = xor_decrypt_tail16(resp.content)
                safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", bname)
                (DIR_RAW / f"{cat}_{latest_ver}__{safe_name}").write_bytes(dec_b)
                total_dl += 1
                mc, tc, xc = extract_unity_assets(dec_b, f"{cat}__{safe_name}", report)
                total_mesh += mc
                total_tex += tc
                report.append(f"    OK: {bname} ({len(resp.content)}B, {bmode}) -> meshes={mc}, tex={tc}, txt={xc}")
            except Exception as ex:
                report.append(f"    ERR: {bname} -> {ex}")

        report.append("")

    report.append(f"SUMMARY: bundles={total_dl}, meshes={total_mesh}, textures={total_tex}")
    (OUT / "report.txt").write_text("\n".join(report), encoding="utf-8")

    kw_slug = re.sub(r"[^a-z0-9]+", "_", "_".join(KEYWORDS)).strip("_") or "starward"
    suffix = "_with_head" if INCLUDE_HEAD else ""
    zip_name = f"starward_{kw_slug}{suffix}_v3.zip"
    with zipfile.ZipFile(zip_name, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for p in OUT.rglob("*"):
            if p.is_file():
                zf.write(p, p.relative_to(OUT))

    print(f"[+] Done! {zip_name} (bundles={total_dl}, meshes={total_mesh}, textures={total_tex})")
    gh_env = os.environ.get("GITHUB_ENV")
    if gh_env:
        with open(gh_env, "a", encoding="utf-8") as f:
            f.write(f"RIP_ZIP={zip_name}\n")
            f.write(f"RIP_SUMMARY=bundles={total_dl}, meshes={total_mesh}, textures={total_tex}\n")


if __name__ == "__main__":
    main()
