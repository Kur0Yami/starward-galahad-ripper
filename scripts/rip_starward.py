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
CATEGORIES = [c.strip() for c in os.environ.get("CATEGORIES", "CharacterMesh,Art3D").split(",") if c.strip()]
SCAN_SPAN = max(20, min(600, int(os.environ.get("SCAN_SPAN", "220"))))
MAX_BUNDLES = max(1, min(150, int(os.environ.get("MAX_BUNDLES", "40"))))
SKIP_EFFECTS = os.environ.get("SKIP_EFFECTS", "1").strip() in ("1", "true", "True", "yes")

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
    """Decrypt Starward YooAsset bundle using last 16 bytes as XOR key."""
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


def parse_yooasset_bundle_entries(data: bytes):
    """
    Parse YooAsset 2.3.1 (OOY\x00) bundle records:
      [2B len][bundle_name (.bundle)]
      [4B UnityCRC]
      [2B len==32][32B FileHash (hex)]
      [2B len==8][8B FileCRC (hex)]
      [8B FileSize uint64 LE]
    """
    entries = []
    seen = set()
    pattern = re.compile(rb"([a-zA-Z0-9_./\-]{6,220}\.bundle)")
    for m in pattern.finditer(data):
        name_b = m.group(1)
        start = m.start(1)
        end = m.end(1)
        if start < 2:
            continue
        rec_len = struct.unpack_from("<H", data, start - 2)[0]
        if rec_len != len(name_b):
            continue
        # Expect: 4B CRC + 0x0020 + 32 hex chars + 0x0008 + 8 hex chars + 8B size
        if end + 4 + 2 + 32 + 2 + 8 + 8 > len(data):
            continue
        hlen = struct.unpack_from("<H", data, end + 4)[0]
        if hlen != 32:
            continue
        fhash_b = data[end + 6 : end + 38]
        if not re.fullmatch(rb"[0-9a-f]{32}", fhash_b):
            continue
        clen = struct.unpack_from("<H", data, end + 38)[0]
        if clen != 8:
            continue
        fcrc_b = data[end + 40 : end + 48]
        fsize = struct.unpack_from("<Q", data, end + 48)[0]
        bname = name_b.decode("ascii", "ignore")
        fhash = fhash_b.decode("ascii")
        if (bname, fhash) in seen:
            continue
        seen.add((bname, fhash))
        entries.append({
            "bundle_name": bname,
            "file_hash": fhash,
            "file_crc": fcrc_b.decode("ascii", "ignore"),
            "file_size": fsize,
        })
    return entries


def extract_unity_assets(bundle_bytes: bytes, tag: str, report_lines: list):
    mesh_count = 0
    tex_count = 0
    txt_count = 0
    try:
        env = UnityPy.load(bundle_bytes)
    except Exception as e:
        report_lines.append(f"    [UnityPy ERROR] {tag}: {e}")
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
            report_lines.append(f"    [OBJ ERROR] {tag} ({t} {obj.path_id}): {e}")
    return mesh_count, tex_count, txt_count


def main():
    report = [
        "Starward Rip Report (v2 YooAsset Hash Parser)",
        f"CDN_HOST: {CDN_HOST}",
        f"KEYWORDS: {KEYWORDS}",
        f"CATEGORIES: {CATEGORIES}",
        f"SCAN_SPAN: +{SCAN_SPAN}",
        f"MAX_BUNDLES: {MAX_BUNDLES}",
        f"SKIP_EFFECTS: {SKIP_EFFECTS}",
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

        msg = f"[{cat}] Versi terbaru: {latest_ver} (ditemukan {len(all_vers)} versi) -> {latest_url}"
        print(msg)
        report.append(msg)

        r = SESSION.get(latest_url, timeout=30)
        if r.status_code != 200:
            report.append(f"  Gagal mengunduh manifest: HTTP {r.status_code}")
            continue

        raw_man = r.content
        (DIR_MAN / f"{cat}_{latest_ver}.bytes").write_bytes(raw_man)

        header = raw_man[:12]
        entries = parse_yooasset_bundle_entries(raw_man)
        matched = []
        for e in entries:
            bn = e["bundle_name"].lower()
            if not any(k in bn for k in KEYWORDS):
                continue
            if SKIP_EFFECTS and ("effectprefabs" in bn or "effect_skill" in bn or "effect_trail" in bn or "effect_transition" in bn or "bullets_" in bn):
                continue
            matched.append(e)

        report.append(f"  Header: {header!r} | Total bundle parsed: {len(entries)} | Matched: {len(matched)}")
        print(f"  Parsed {len(entries)} entries, matched {len(matched)}")

        # Prioritize character meshes & share bundles first
        matched.sort(key=lambda e: (0 if "meshes" in e["bundle_name"] else (1 if "share_assets" in e["bundle_name"] else 2), e["bundle_name"]))

        for e in matched:
            if total_downloaded >= MAX_BUNDLES:
                report.append("  Mencapai batas MAX_BUNDLES.")
                break
            bname = e["bundle_name"]
            fhash = e["file_hash"]
            url = f"https://{CDN_HOST}/Bundles/Android/{cat}/{latest_ver}/{fhash}.bundle"
            print(f"  -> Downloading {bname} ({e['file_size']}B) [{fhash}]")
            try:
                resp = SESSION.get(url, timeout=60)
                if resp.status_code != 200:
                    report.append(f"    MISS HTTP {resp.status_code}: {bname} -> {url}")
                    continue
                bdata = resp.content
                dec_b, bmode = xor_decrypt_tail16(bdata)
                safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", bname)
                (DIR_RAW / f"{cat}_{latest_ver}__{safe_name}").write_bytes(dec_b)
                total_downloaded += 1
                mc, tc, xc = extract_unity_assets(dec_b, f"{cat}__{safe_name}", report)
                total_meshes += mc
                total_tex += tc
                report.append(f"    OK: {bname} ({len(bdata)}B, {bmode}) -> meshes={mc}, tex={tc}, txt={xc}")
            except Exception as ex:
                report.append(f"    ERR: {bname} -> {ex}")

        report.append("")

    report.append(f"SUMMARY: bundles={total_downloaded}, meshes={total_meshes}, textures={total_tex}")
    (OUT / "report.txt").write_text("\n".join(report), encoding="utf-8")

    kw_slug = re.sub(r"[^a-z0-9]+", "_", "_".join(KEYWORDS)).strip("_") or "starward"
    zip_name = f"starward_{kw_slug}.zip"
    with zipfile.ZipFile(zip_name, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for p in OUT.rglob("*"):
            if p.is_file():
                zf.write(p, p.relative_to(OUT))

    print(f"[+] Done! {zip_name} (bundles={total_downloaded}, meshes={total_meshes}, textures={total_tex})")
    gh_env = os.environ.get("GITHUB_ENV")
    if gh_env:
        with open(gh_env, "a", encoding="utf-8") as f:
            f.write(f"RIP_ZIP={zip_name}\n")
            f.write(f"RIP_SUMMARY=bundles={total_downloaded}, meshes={total_meshes}, textures={total_tex}\n")


if __name__ == "__main__":
    main()
