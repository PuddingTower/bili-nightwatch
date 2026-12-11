#!/usr/bin/env python3
"""
BiliNightWatch Cloud Packer (bili_packer.py)
============================================
Runs in GitHub Actions (isolated from Gemini Task so Gemini never touches cookies/tokens):
1. Expands Bilibili inputs (BV IDs, URLs, b23.tv shortlinks, multi-P, seasons/collections, UP latest N).
2. Optionally uses BILI_COOKIE_JSON for true 1080P (qn=80) + auto Web refresh_token renewal;
   seamlessly falls back to zero-cookie WBI try_look=1 (720P muxed MP4) when no cookie is configured.
3. Transcodes full video + audio into Gemini Carbon native multimodal format:
   1.5 FPS @ full 1080P/720P resolution + 16kHz mono speech AAC (<85 MB per MP4 segment).
4. Extracts 12 deduplicated high-contrast keyframes from the video stream + danmaku/comments/subtitles meta.json.
5. Updates data/queue.json with clean public Release asset URLs ready for Gemini Task hourly consumption.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import numpy as np
import requests
from PIL import Image

CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]

OVERSEAS_CDN_MIRRORS = [
    "upos-hz-mirrorakam.akamaized.net",
    "upos-sz-mirroraliov.bilivideo.com",
    "upos-sz-mirrorcos.bilivideo.com",
    "upos-sz-estgcos.bilivideo.com",
]

BILI_RSA_PEM = b"""-----BEGIN PUBLIC KEY-----
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDLgd2OAkcGVtoE3ThUREbio0Eg
Uc/prcajMKXvkCKFCWhJYJcLkcM2DKKcSeFpD/j6Boy538YXnR6VhcuUJOhH2x71
nzPjfdTcqMz7djHum0qSZA0AyCBDABUqCrfNgCiJ00Ra7GmRj+YCK1NJEuewlb40
JNrRuoEUXpabUzGB8QIDAQAB
-----END PUBLIC KEY-----"""


def now_iso() -> str:
    tz = dt.timezone(dt.timedelta(hours=8))
    return dt.datetime.now(tz).isoformat(timespec="seconds")


def create_bili_session(cookie_dict: dict[str, str] | None = None) -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": CHROME_UA,
        "Referer": "https://www.bilibili.com/",
        "Accept": "application/json, text/plain, */*",
    })
    try:
        spi = s.get("https://api.bilibili.com/x/frontend/finger/spi", timeout=10).json().get("data", {})
        if spi.get("b_3"):
            s.cookies.set("buvid3", spi["b_3"], domain=".bilibili.com")
        if spi.get("b_4"):
            s.cookies.set("buvid4", spi["b_4"], domain=".bilibili.com")
    except Exception as exc:
        print(f"[warn] finger/spi fetch skipped: {exc}")

    if cookie_dict:
        for k in ("SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5"):
            v = (cookie_dict.get(k) or "").strip()
            if v:
                s.cookies.set(k, v, domain=".bilibili.com")
    return s


def load_cookie_from_env() -> dict[str, str]:
    raw = (os.environ.get("BILI_COOKIE_JSON") or "").strip()
    if raw:
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict) and obj.get("SESSDATA"):
                return {str(k): str(v) for k, v in obj.items() if v}
        except Exception:
            print("[warn] BILI_COOKIE_JSON is not valid JSON; ignoring.")
    sess = (os.environ.get("BILI_SESSDATA") or "").strip()
    if sess:
        return {
            "SESSDATA": sess,
            "bili_jct": (os.environ.get("BILI_JCT") or "").strip(),
            "ac_time_value": (os.environ.get("BILI_AC_TIME_VALUE") or "").strip(),
        }
    return {}


def maybe_refresh_cookie(s: requests.Session, cookie_dict: dict[str, str], refreshed_out: str = "") -> dict[str, str]:
    """Auto-renews Bilibili Web cookie via refresh_token when near expiry. Never logs secrets."""
    if not cookie_dict.get("SESSDATA") or not cookie_dict.get("bili_jct"):
        return cookie_dict
    try:
        info = s.get(
            "https://passport.bilibili.com/x/passport-login/web/cookie/info",
            params={"csrf": cookie_dict["bili_jct"]},
            timeout=10,
        ).json()
        if info.get("code") != 0:
            print(f"[auth] Cookie check returned code={info.get('code')}; will fallback if expired.")
            return cookie_dict
        need_refresh = bool((info.get("data") or {}).get("refresh"))
        if not need_refresh:
            print("[auth] Bilibili login cookie is valid and fresh.")
            return cookie_dict
        refresh_token = (cookie_dict.get("ac_time_value") or cookie_dict.get("refresh_token") or "").strip()
        if not refresh_token:
            print("[auth] Cookie flagged for refresh, but ac_time_value not provided; using current cookie.")
            return cookie_dict

        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding

        pub_key = serialization.load_pem_public_key(BILI_RSA_PEM)
        ts_ms = int(time.time() * 1000)
        enc = pub_key.encrypt(
            f"refresh_{ts_ms}".encode("utf-8"),
            padding.OAEP(
                mgf=padding.MGF1(algorithm=hashes.SHA256()),
                algorithm=hashes.SHA256(),
                label=None,
            ),
        )
        correspond_path = enc.hex()
        corr_html = s.get(f"https://www.bilibili.com/correspond/1/{correspond_path}", timeout=10).text
        m = re.search(r'<div id="1-name">([^<]+)</div>', corr_html)
        if not m:
            print("[auth] Could not parse refresh_csrf from correspond page; keeping existing cookie.")
            return cookie_dict
        refresh_csrf = m.group(1).strip()
        old_refresh_token = refresh_token
        resp = s.post(
            "https://passport.bilibili.com/x/passport-login/web/cookie/refresh",
            data={
                "csrf": cookie_dict["bili_jct"],
                "refresh_csrf": refresh_csrf,
                "source": "main_web",
                "refresh_token": old_refresh_token,
            },
            timeout=12,
        ).json()
        if resp.get("code") != 0:
            print(f"[auth] Cookie refresh failed code={resp.get('code')}; keeping existing cookie.")
            return cookie_dict

        new_refresh_token = (resp.get("data") or {}).get("refresh_token") or old_refresh_token
        updated = dict(cookie_dict)
        for ck in s.cookies:
            if ck.name in ("SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5"):
                updated[ck.name] = ck.value
        updated["ac_time_value"] = new_refresh_token

        # Confirm renewal so old refresh_token is cleanly retired
        s.post(
            "https://passport.bilibili.com/x/passport-login/web/cookie/confirm",
            data={"csrf": updated.get("bili_jct", ""), "refresh_token": old_refresh_token},
            timeout=10,
        )
        if refreshed_out:
            Path(refreshed_out).write_text(json.dumps(updated, ensure_ascii=False), encoding="utf-8")
        print("[auth] Successfully auto-refreshed Bilibili 1080P cookie.")
        return updated
    except Exception as exc:
        print(f"[auth] Cookie refresh check non-fatal error: {exc}")
        return cookie_dict


def get_wbi_mixin_key(s: requests.Session) -> tuple[str, bool]:
    nav = s.get("https://api.bilibili.com/x/web-interface/nav", timeout=10).json()
    data = nav.get("data") or {}
    is_login = bool(data.get("isLogin"))
    wbi_img = data.get("wbi_img") or {}
    img_key = wbi_img.get("img_url", "").rsplit("/", 1)[-1].split(".")[0]
    sub_key = wbi_img.get("sub_url", "").rsplit("/", 1)[-1].split(".")[0]
    raw = img_key + sub_key
    mixin = "".join(raw[i] for i in MIXIN_KEY_ENC_TAB)[:32]
    return mixin, is_login


def sign_wbi(params: dict[str, Any], mixin_key: str) -> dict[str, Any]:
    p = dict(params)
    p["wts"] = int(time.time())
    clean = {
        k: re.sub(r"[!'()*]", "", str(v))
        for k, v in sorted(p.items())
    }
    query = urllib.parse.urlencode(clean)
    w_rid = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
    clean["w_rid"] = w_rid
    return clean


def resolve_short_urls(s: requests.Session, text: str) -> str:
    def _repl(match: re.Match[str]) -> str:
        short_u = match.group(0)
        try:
            r = s.head(short_u, allow_redirects=True, timeout=10)
            if r.url and "bilibili.com" in r.url:
                return r.url
            r = s.get(short_u, allow_redirects=True, timeout=10)
            return r.url or short_u
        except Exception:
            return short_u

    return re.sub(r"https?://b23\.tv/[A-Za-z0-9_-]+", _repl, text)


def fetch_up_latest_bvids(s: requests.Session, mixin_key: str, mid: str, limit: int = 5) -> list[str]:
    bvids: list[str] = []
    try:
        signed = sign_wbi({"mid": mid, "ps": max(1, min(limit, 30)), "pn": 1, "order": "pubdate"}, mixin_key)
        r = s.get("https://api.bilibili.com/x/space/wbi/arc/search", params=signed, timeout=12).json()
        vlist = (((r.get("data") or {}).get("list") or {}).get("vlist")) or []
        for v in vlist[:limit]:
            if v.get("bvid"):
                bvids.append(v["bvid"])
    except Exception as exc:
        print(f"[warn] WBI space search failed for mid={mid}: {exc}")
    if not bvids:
        # Fallback via season/archives API
        try:
            r2 = s.get(
                "https://api.bilibili.com/x/polymer/web-space/home/seasons_series",
                params={"mid": mid, "page_num": 1, "page_size": 5},
                timeout=12,
            ).json()
            items = (((r2.get("data") or {}).get("items_lists") or {}).get("seasons_list")) or []
            for sec in items:
                for arc in (sec.get("archives") or []):
                    if arc.get("bvid") and len(bvids) < limit:
                        bvids.append(arc["bvid"])
        except Exception:
            pass
    return bvids


def fetch_season_or_series_bvids(s: requests.Session, kind: str, mid: str, sid: str, limit: int = 30) -> list[str]:
    bvids: list[str] = []
    try:
        if kind == "season":
            r = s.get(
                "https://api.bilibili.com/x/polymer/web-space/seasons_archives_list",
                params={"mid": mid, "season_id": sid, "sort_reverse": "false", "page_num": 1, "page_size": min(limit, 100)},
                timeout=12,
            ).json()
            for a in ((r.get("data") or {}).get("archives") or [])[:limit]:
                if a.get("bvid"):
                    bvids.append(a["bvid"])
        else:
            r = s.get(
                "https://api.bilibili.com/x/series/archives",
                params={"mid": mid, "series_id": sid, "only_normal": "true", "sort": "asc", "pn": 1, "ps": min(limit, 100)},
                timeout=12,
            ).json()
            for a in ((r.get("data") or {}).get("archives") or [])[:limit]:
                if a.get("bvid"):
                    bvids.append(a["bvid"])
    except Exception as exc:
        print(f"[warn] Failed expanding {kind} {sid}: {exc}")
    return bvids


def fetch_favlist_bvids(s: requests.Session, media_id: str, limit: int = 25) -> list[str]:
    bvids: list[str] = []
    try:
        r = s.get(
            "https://api.bilibili.com/x/v3/fav/resource/list",
            params={"media_id": media_id, "pn": 1, "ps": min(limit, 20), "platform": "web"},
            timeout=12,
        ).json()
        for m in ((r.get("data") or {}).get("medias") or [])[:limit]:
            if m.get("bvid"):
                bvids.append(m["bvid"])
    except Exception as exc:
        print(f"[warn] Failed expanding favlist {media_id}: {exc}")
    return bvids


def parse_targets_and_focus(s: requests.Session, mixin_key: str, raw_targets: str, explicit_focus: str = "", max_items: int = 24) -> tuple[list[dict[str, Any]], str]:
    """Parses arbitrary user paste (links, BV IDs, UP UIDs, playlists, optional focus lines) into (bvid, page) items."""
    expanded_text = resolve_short_urls(s, raw_targets or "")
    focus_lines: list[str] = []
    if explicit_focus.strip():
        focus_lines.append(explicit_focus.strip())

    for line in expanded_text.splitlines():
        stripped = line.strip()
        m_focus = re.match(r"^(?:分析要求|分析重点|关注重点|重点关注|focus|prompt)\s*[:：]\s*(.+)$", stripped, re.I)
        if m_focus:
            focus_lines.append(m_focus.group(1).strip())

    focus = "；".join(dict.fromkeys(x for x in focus_lines if x))

    items: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()

    def _add_bvid(bvid: str, page_no: int = 1, all_pages: bool = False, expand_ugc_season: bool = False):
        if len(items) >= max_items:
            return
        try:
            view = s.get("https://api.bilibili.com/x/web-interface/view", params={"bvid": bvid}, timeout=10).json().get("data") or {}
        except Exception:
            view = {}
        if expand_ugc_season and view.get("ugc_season"):
            sections = (view["ugc_season"].get("sections") or [])
            for sec in sections:
                for ep in (sec.get("episodes") or []):
                    ep_bv = ep.get("bvid")
                    if ep_bv and (ep_bv, 1) not in seen and len(items) < max_items:
                        seen.add((ep_bv, 1))
                        items.append({"bvid": ep_bv, "page": 1})
            return

        pages = view.get("pages") or [{"page": 1}]
        if all_pages:
            for p in pages:
                pno = int(p.get("page", 1))
                if (bvid, pno) not in seen and len(items) < max_items:
                    seen.add((bvid, pno))
                    items.append({"bvid": bvid, "page": pno})
        else:
            if (bvid, page_no) not in seen and len(items) < max_items:
                seen.add((bvid, page_no))
                items.append({"bvid": bvid, "page": page_no})

    # 1. uid:<mid>:latest=<N> shorthand
    for m in re.finditer(r"uid\s*[:：]\s*(\d+)(?:\s*[:：]\s*latest\s*=\s*(\d+))?", expanded_text, re.I):
        mid = m.group(1)
        lim = int(m.group(2) or 5)
        for bv in fetch_up_latest_bvids(s, mixin_key, mid, min(lim, max_items)):
            _add_bvid(bv, 1)

    # 2. Season / Series lists URLs: space.bilibili.com/<mid>/lists/<sid>?type=season|series
    for m in re.finditer(r"space\.bilibili\.com/(\d+)/lists/(\d+)(?:\?[^\s]*type=(season|series))?", expanded_text):
        mid, sid, kind = m.group(1), m.group(2), (m.group(3) or "season")
        for bv in fetch_season_or_series_bvids(s, kind, mid, sid, max_items):
            _add_bvid(bv, 1)

    # 3. Public favorite list: fid=<id> or ml<id>
    for m in re.finditer(r"(?:fid=|/ml)(\d{5,})", expanded_text):
        for bv in fetch_favlist_bvids(s, m.group(1), max_items):
            _add_bvid(bv, 1)

    # 4. Plain space.bilibili.com/<mid> (not /lists/)
    for m in re.finditer(r"space\.bilibili\.com/(\d+)(?!/lists/)(?:\?[^\s]*latest=(\d+))?", expanded_text):
        mid = m.group(1)
        lim = int(m.group(2) or 5)
        for bv in fetch_up_latest_bvids(s, mixin_key, mid, min(lim, max_items)):
            _add_bvid(bv, 1)

    # 5. Direct video URLs / BV tokens (supports ?p=2, #all, #season)
    token_re = re.compile(
        r"(?:https?://(?:www\.|m\.)?bilibili\.com/video/)?(BV[0-9A-Za-z]{10})([^\s,，;；]*)"
    )
    for m in token_re.finditer(expanded_text):
        bvid = m.group(1)
        tail = m.group(2) or ""
        all_p = "#all" in tail.lower()
        expand_season = "#season" in tail.lower() or "collection" in tail.lower()
        p_match = re.search(r"[?&]p=(\d+)", tail)
        page_no = int(p_match.group(1)) if p_match else 1
        _add_bvid(bvid, page_no=page_no, all_pages=all_p, expand_ugc_season=expand_season)

    return items, focus


def build_mirror_candidates(urls: list[str]) -> list[str]:
    in_actions = os.environ.get("GITHUB_ACTIONS") == "true"
    raw_clean = [u for u in urls if u and "mcdn.bilivideo" not in u and ":8000" not in u and ":8080" not in u]
    base_list = raw_clean or [u for u in urls if u]

    mirrors: list[str] = []
    for u in base_list:
        parsed = urllib.parse.urlsplit(u)
        if ".bilivideo." in parsed.netloc or ".akamaized.net" in parsed.netloc:
            for host in OVERSEAS_CDN_MIRRORS:
                mirrors.append(urllib.parse.urlunsplit((parsed.scheme, host, parsed.path, parsed.query, parsed.fragment)))

    ordered = (mirrors + base_list) if in_actions else (base_list + mirrors)
    out: list[str] = []
    seen: set[str] = set()
    for u in ordered:
        if u and u not in seen:
            seen.add(u)
            out.append(u)
    return out


def download_stream_to_file(s: requests.Session, urls: list[str], dest: Path, min_bytes: int = 32768) -> bool:
    candidates = build_mirror_candidates(urls)
    headers = {
        "User-Agent": CHROME_UA,
        "Referer": "https://www.bilibili.com/",
        "Origin": "https://www.bilibili.com",
    }
    for idx, url in enumerate(candidates):
        host = urllib.parse.urlsplit(url).netloc
        try:
            with s.get(url, headers=headers, stream=True, timeout=(6, 20)) as r:
                if r.status_code not in (200, 206):
                    print(f"  [cdn {idx+1}/{len(candidates)}] {host} -> HTTP {r.status_code}")
                    continue
                total = 0
                with open(dest, "wb") as f:
                    for chunk in r.iter_content(chunk_size=262144):
                        if chunk:
                            f.write(chunk)
                            total += len(chunk)
                if total >= min_bytes:
                    print(f"  [cdn ok] {host} -> {total / (1024*1024):.2f} MB")
                    return True
        except Exception as exc:
            print(f"  [cdn {idx+1}/{len(candidates)}] {host} error: {exc}")
    return False


def extract_keyframes_from_video(video_path: Path, out_dir: Path, max_frames: int = 12) -> list[Path]:
    """Samples frames from the high-res video and picks the sharpest, most distinct chart/slide frames."""
    sample_dir = out_dir / "_raw_samples"
    sample_dir.mkdir(parents=True, exist_ok=True)
    # Sample 1 frame every 8 seconds at native resolution
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-i", str(video_path),
            "-vf", "fps=1/8",
            "-q:v", "2",
            str(sample_dir / "sample_%04d.jpg"),
        ],
        check=False,
    )
    samples = sorted(sample_dir.glob("sample_*.jpg"))
    candidates = []
    for idx, sp in enumerate(samples):
        try:
            im = Image.open(sp).convert("RGB")
            # Downscale solely for fast scoring; save full-res image!
            thumb = im.resize((320, 180))
            arr = np.asarray(thumb, dtype=np.float32)
            if arr.mean() < 6.0:
                continue
            maxc, minc = arr.max(axis=2), arr.min(axis=2)
            ink = ((maxc > 115) & ((maxc - minc) > 45)).mean()
            contrast = arr.std() / 64.0
            edges = np.abs(np.diff(arr, axis=1)).mean() / 32.0
            score = ink * 10.0 + contrast + edges
            t_sec = idx * 8
            candidates.append((score, t_sec, sp, arr))
        except Exception:
            continue

    candidates.sort(key=lambda x: -x[0])
    picked = []
    for item in candidates:
        if all(np.abs(item[3] - p[3]).mean() >= 11.0 for p in picked):
            picked.append(item)
        if len(picked) >= max_frames:
            break
    picked.sort(key=lambda x: x[1])

    saved: list[Path] = []
    for rank, (_, t_sec, sp, _) in enumerate(picked, 1):
        mm, ss = divmod(t_sec, 60)
        dst = out_dir / f"kf_{rank:02d}_{mm:02d}m{ss:02d}s.jpg"
        shutil.copy2(sp, dst)
        saved.append(dst)

    shutil.rmtree(sample_dir, ignore_errors=True)
    return saved


def extract_videoshot_fallback(s: requests.Session, bvid: str, cid: int, out_dir: Path, max_frames: int = 12) -> list[Path]:
    vs = s.get(
        "https://api.bilibili.com/x/player/videoshot",
        params={"bvid": bvid, "cid": cid, "index": 1},
        timeout=10,
    ).json().get("data") or {}
    candidates = []
    f_idx = 0
    for img_u in (vs.get("image") or []):
        full_u = "https:" + img_u if img_u.startswith("//") else img_u
        ir = s.get(full_u, timeout=15)
        if ir.status_code != 200:
            continue
        sheet = out_dir / f"_sheet_{f_idx}.jpg"
        sheet.write_bytes(ir.content)
        im = Image.open(sheet).convert("RGB")
        cw, ch = im.size[0] // 10, im.size[1] // 10
        for ry in range(10):
            for rx in range(10):
                f_idx += 1
                crop = im.crop((rx * cw, ry * ch, (rx + 1) * cw, (ry + 1) * ch))
                arr = np.asarray(crop, dtype=np.float32)
                if arr.mean() < 5.0:
                    continue
                maxc, minc = arr.max(axis=2), arr.min(axis=2)
                ink = ((maxc > 120) & ((maxc - minc) > 50)).mean()
                score = ink * 12.0 + arr.std() / 80.0
                candidates.append((score, f_idx, crop, arr))
        sheet.unlink(missing_ok=True)

    candidates.sort(key=lambda x: -x[0])
    picked = []
    for item in candidates:
        if all(np.abs(item[3] - p[3]).mean() >= 12.0 for p in picked):
            picked.append(item)
        if len(picked) >= max_frames:
            break
    picked.sort(key=lambda x: x[1])
    saved: list[Path] = []
    for rank, (_, fno, crop, _) in enumerate(picked, 1):
        dst = out_dir / f"kf_{rank:02d}_shot{fno:04d}.jpg"
        crop.save(dst, quality=92)
        saved.append(dst)
    return saved


def fetch_side_channel_metadata(s: requests.Session, bvid: str, page_no: int) -> dict[str, Any]:
    view = s.get("https://api.bilibili.com/x/web-interface/view", params={"bvid": bvid}, timeout=10).json().get("data") or {}
    if not view:
        raise RuntimeError(f"Video {bvid} not found or inaccessible.")

    aid = view.get("aid")
    owner = (view.get("owner") or {}).get("name", "")
    owner_mid = (view.get("owner") or {}).get("mid", "")
    main_title = view.get("title", bvid)
    desc = view.get("desc", "")
    pubdate = view.get("pubdate", 0)
    pages = view.get("pages") or []
    chosen_page = next((p for p in pages if int(p.get("page", 1)) == page_no), pages[0] if pages else {"cid": view.get("cid"), "part": main_title, "duration": view.get("duration", 0), "page": 1})
    cid = int(chosen_page["cid"])
    part_title = chosen_page.get("part") or ""
    duration = int(chosen_page.get("duration") or view.get("duration") or 0)
    full_title = main_title if (len(pages) <= 1 or part_title == main_title) else f"{main_title} [P{page_no}: {part_title}]"

    pv2 = s.get("https://api.bilibili.com/x/player/v2", params={"bvid": bvid, "cid": cid}, timeout=10).json().get("data") or {}
    chapters = [
        {"from": vp.get("from"), "to": vp.get("to"), "content": vp.get("content")}
        for vp in (pv2.get("view_points") or [])
    ]

    # Fetch subtitle text if publicly returned
    subtitle_lines: list[str] = []
    for sub in ((pv2.get("subtitle") or {}).get("subtitles") or [])[:2]:
        sub_u = sub.get("subtitle_url") or ""
        if sub_u:
            full_su = "https:" + sub_u if sub_u.startswith("//") else sub_u
            try:
                sj = s.get(full_su, timeout=10).json()
                for b in (sj.get("body") or [])[:600]:
                    sec = int(float(b.get("from", 0)))
                    subtitle_lines.append(f"[{sec//60:02d}:{sec%60:02d}] {b.get('content', '').strip()}")
                if subtitle_lines:
                    break
            except Exception:
                pass

    # Comments (pinned + top hot comments)
    comments: list[dict[str, Any]] = []
    if aid:
        try:
            rep = s.get(
                "https://api.bilibili.com/x/v2/reply",
                params={"type": 1, "oid": aid, "sort": 2, "ps": 15},
                timeout=10,
            ).json().get("data") or {}
            top_upper = (rep.get("upper") or {}).get("top")
            if top_upper:
                comments.append({
                    "author": top_upper["member"]["uname"],
                    "pinned": True,
                    "likes": top_upper.get("like", 0),
                    "message": top_upper["content"]["message"][:1000],
                })
            for r in (rep.get("replies") or [])[:12]:
                comments.append({
                    "author": r["member"]["uname"],
                    "pinned": False,
                    "likes": r.get("like", 0),
                    "message": r["content"]["message"][:600],
                })
        except Exception:
            pass

    # Timestamped danmaku
    danmaku_formatted: list[str] = []
    try:
        dm_resp = s.get(f"https://comment.bilibili.com/{cid}.xml", timeout=10)
        dm_resp.encoding = "utf-8"
        root = ET.fromstring(dm_resp.text)
        raw_dm = sorted(
            [
                (round(float(d.attrib["p"].split(",")[0]), 1), (d.text or "").strip())
                for d in root.findall("d")
                if (d.text or "").strip()
            ],
            key=lambda x: x[0],
        )
        # Uniformly sample up to 150 danmaku across the video timeline
        step = max(1, len(raw_dm) // 150)
        for t, txt in raw_dm[::step][:150]:
            sec = int(t)
            danmaku_formatted.append(f"[{sec//60:02d}:{sec%60:02d}] {txt}")
    except Exception:
        pass

    return {
        "bvid": bvid,
        "aid": aid,
        "cid": cid,
        "page": page_no,
        "total_pages": max(1, len(pages)),
        "title": full_title,
        "owner": owner,
        "owner_mid": owner_mid,
        "pubdate": pubdate,
        "pubdate_iso": dt.datetime.fromtimestamp(pubdate, dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M") if pubdate else "",
        "duration_sec": duration,
        "is_upower_exclusive": bool(view.get("is_upower_exclusive")),
        "description": desc[:2000],
        "url": f"https://www.bilibili.com/video/{bvid}" + (f"?p={page_no}" if page_no > 1 else ""),
        "pic": view.get("pic", ""),
        "chapters": chapters,
        "subtitles": subtitle_lines,
        "top_comments": comments,
        "danmaku_timeline": danmaku_formatted,
    }


def transcode_for_gemini_carbon(raw_video: Path, raw_audio: Path | None, out_dir: Path, job_id: str, duration_sec: int) -> list[Path]:
    """
    Transcodes into Gemini Carbon native multimodal format:
    - 1.5 FPS @ native 1080P/720P resolution (Gemini samples video at 1 FPS natively!)
    - 16kHz mono 32kbps AAC speech audio
    - Splits into 30-min segments when duration > 45 min so every MP4 stays well under 85 MB.
    """
    vf = "fps=1.5,scale='min(1920,iw)':-2"
    inputs = ["-i", str(raw_video)]
    maps = []
    if raw_audio and raw_audio.exists():
        inputs += ["-i", str(raw_audio)]
        maps = ["-map", "0:v:0", "-map", "1:a:0"]

    if duration_sec > 2700:
        seg_pattern = str(out_dir / f"{job_id}_part%02d.mp4")
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            *inputs, *maps,
            "-vf", vf,
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "24", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-ac", "1", "-ar", "16000", "-b:a", "32k",
            "-f", "segment", "-segment_time", "1800", "-reset_timestamps", "1",
            seg_pattern,
        ]
        subprocess.run(cmd, check=True)
        parts = sorted(out_dir.glob(f"{job_id}_part*.mp4"))
        return parts
    else:
        out_mp4 = out_dir / f"{job_id}.mp4"
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            *inputs, *maps,
            "-vf", vf,
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "24", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-ac", "1", "-ar", "16000", "-b:a", "32k",
            "-movflags", "+faststart",
            str(out_mp4),
        ]
        subprocess.run(cmd, check=True)
        # Safety check: if an unusually noisy 40-min video exceeded 88 MB, split into 2 halves
        if out_mp4.stat().st_size > 88 * 1024 * 1024:
            seg_pattern = str(out_dir / f"{job_id}_part%02d.mp4")
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(out_mp4),
                    "-c", "copy",
                    "-f", "segment", "-segment_time", "1200", "-reset_timestamps", "1",
                    seg_pattern,
                ],
                check=True,
            )
            out_mp4.unlink(missing_ok=True)
            return sorted(out_dir.glob(f"{job_id}_part*.mp4"))
        return [out_mp4]


def pack_single_video(
    s: requests.Session,
    mixin_key: str,
    is_login: bool,
    bvid: str,
    page_no: int,
    job_id: str,
    work_dir: Path,
) -> tuple[dict[str, Any], list[Path]]:
    meta = fetch_side_channel_metadata(s, bvid, page_no)
    cid = meta["cid"]
    duration_sec = meta["duration_sec"]

    tmp_dir = Path(tempfile.mkdtemp(prefix=f"pack_{bvid}_"))
    assets_to_upload: list[Path] = []
    actual_quality = 0
    quality_label = "keyframes_only"

    try:
        raw_v: Path | None = None
        raw_a: Path | None = None

        # 1. Try DASH (fnval=4048) first: gives 1080P (qn=80) when logged in, and full-length 720P (qn=64) + clean separate audio on public videos!
        if not meta.get("is_upower_exclusive") or is_login:
            q_params = sign_wbi(
                {"bvid": bvid, "cid": cid, "qn": 80, "fnval": 4048, "fourk": 1},
                mixin_key,
            )
            play = s.get("https://api.bilibili.com/x/player/wbi/playurl", params=q_params, timeout=12).json().get("data") or {}
            dash = play.get("dash") or {}
            videos = [v for v in (dash.get("video") or []) if int(v.get("id", 0)) <= (80 if is_login else 64)]
            if videos:
                videos.sort(key=lambda v: (int(v.get("id", 0)), 1 if "avc" in str(v.get("codecs", "")) else 0), reverse=True)
                chosen_v = videos[0]
                v_urls = [chosen_v.get("baseUrl", ""), chosen_v.get("base_url", "")] + (chosen_v.get("backupUrl") or chosen_v.get("backup_url") or [])
                cand_v = tmp_dir / "raw_video.m4s"
                if download_stream_to_file(s, [u for u in v_urls if u], cand_v):
                    raw_v = cand_v
                    actual_quality = int(chosen_v.get("id", 64))
                    quality_label = f"{chosen_v.get('width', 1280)}x{chosen_v.get('height', 720)}_DASH_q{actual_quality}"

                audios = dash.get("audio") or []
                if raw_v and audios:
                    audios.sort(key=lambda a: int(a.get("id", 0)), reverse=True)
                    chosen_a = audios[0]
                    a_urls = [chosen_a.get("baseUrl", ""), chosen_a.get("base_url", "")] + (chosen_a.get("backupUrl") or chosen_a.get("backup_url") or [])
                    cand_a = tmp_dir / "raw_audio.m4s"
                    if download_stream_to_file(s, [u for u in a_urls if u], cand_a, min_bytes=8192):
                        raw_a = cand_a

        # 2. Fallback: WBI try_look=1 muxed MP4
        if raw_v is None:
            q_params = sign_wbi(
                {"bvid": bvid, "cid": cid, "qn": 80, "fnval": 1, "fourk": 1, "try_look": 1},
                mixin_key,
            )
            play = s.get("https://api.bilibili.com/x/player/wbi/playurl", params=q_params, timeout=12).json().get("data") or {}
            durls = play.get("durl") or []
            if durls:
                d0 = durls[0]
                m_urls = [d0.get("url", "")] + (d0.get("backup_url") or [])
                cand_mp4 = tmp_dir / "raw_muxed.mp4"
                if download_stream_to_file(s, [u for u in m_urls if u], cand_mp4):
                    raw_v = cand_mp4
                    actual_quality = int(play.get("quality", 64))
                    quality_label = f"720P_try_look_q{actual_quality}"

        kf_dir = tmp_dir / "keyframes"
        kf_dir.mkdir(parents=True, exist_ok=True)
        mp4_parts: list[Path] = []

        if raw_v is not None:
            mp4_parts = transcode_for_gemini_carbon(raw_v, raw_a, work_dir, job_id, duration_sec)
            assets_to_upload.extend(mp4_parts)
            keyframes = extract_keyframes_from_video(mp4_parts[0], kf_dir, max_frames=12)
        else:
            print(f"[warn] Direct video stream unavailable for {bvid}; falling back to HD videoshot keyframes.")
            keyframes = extract_videoshot_fallback(s, bvid, cid, kf_dir, max_frames=12)

        kf_tar = work_dir / f"{job_id}_keyframes.tar.gz"
        with tarfile.open(kf_tar, "w:gz") as tf:
            for kf in keyframes:
                tf.add(kf, arcname=kf.name)
        assets_to_upload.append(kf_tar)

        meta["job_id"] = job_id
        meta["quality"] = actual_quality
        meta["quality_label"] = quality_label
        meta["mp4_files"] = [p.name for p in mp4_parts]
        meta["mp4_sizes_mb"] = [round(p.stat().st_size / (1024 * 1024), 2) for p in mp4_parts]
        meta["keyframes_archive"] = kf_tar.name
        meta["keyframe_count"] = len(keyframes)
        meta["packed_at"] = now_iso()

        meta_path = work_dir / f"{job_id}_meta.json"
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        assets_to_upload.append(meta_path)
        return meta, assets_to_upload
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser(description="BiliNightWatch Cloud Video Packer")
    parser.add_argument("--targets", required=True, help="Bilibili URLs / BV IDs / UP UIDs / newline list")
    parser.add_argument("--focus", default="", help="Custom user analysis prompt / focus questions")
    parser.add_argument("--batch-title", default="", help="Optional human label for this overnight batch")
    parser.add_argument("--queue-file", default="data/queue.json", help="Path to queue.json")
    parser.add_argument("--out-dir", default="/tmp/bili_pack_assets", help="Output folder for Release assets")
    parser.add_argument("--repo", default="PuddingTower/bili-nightwatch", help="owner/repo for public Release URLs")
    parser.add_argument("--release-tag", default="media-inbox", help="GitHub Release tag hosting temporary MP4s")
    parser.add_argument("--max-items", type=int, default=40, help="Max videos to expand per submission")
    parser.add_argument("--workers", type=int, default=3, help="Parallel ffmpeg/download workers")
    parser.add_argument("--force", action="store_true", help="Re-queue even if same BV was recently queued")
    parser.add_argument("--refreshed-cookie-out", default="", help="Optional path to save auto-refreshed cookie JSON")
    parser.add_argument("--plan-shards-out", default="", help="Only expand targets and write shard JSON matrix, no video download")
    parser.add_argument("--shards", type=int, default=8, help="Max parallel matrix shards when --plan-shards-out is used")
    parser.add_argument("--merge-metas-dir", default="", help="Finalize queue.json from directory of *_meta.json files without downloading")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    queue_path = Path(args.queue_file)
    queue_path.parent.mkdir(parents=True, exist_ok=True)

    if queue_path.exists():
        queue_data = json.loads(queue_path.read_text(encoding="utf-8"))
    else:
        queue_data = {"updatedAt": now_iso(), "batches": [], "items": []}

    if args.merge_metas_dir:
        metas_root = Path(args.merge_metas_dir)
        meta_files = sorted(metas_root.rglob("*_meta.json"))
        ts_tag = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y%m%d_%H%M%S")
        batch_id = f"batch_{ts_tag}"
        base_dl = f"https://github.com/{args.repo}/releases/download/{args.release_tag}"
        existing_by_job_id = {it.get("job_id"): it for it in queue_data.get("items", [])}
        focus_val = args.focus.strip() or "全面提取视频核心结论、时间轴关键信息（带 MM:SS 时间戳）、画面/图表/板书细节还原、方法论逻辑拆解与潜在局限审视。"
        added_count = 0
        for idx, mf in enumerate(meta_files, 1):
            meta = json.loads(mf.read_text(encoding="utf-8"))
            job_id = meta["job_id"]
            item_record = {
                "job_id": job_id,
                "batch_id": batch_id,
                "order": idx,
                "status": "ready",
                "bvid": meta["bvid"],
                "page": int(meta.get("page", 1)),
                "title": meta["title"],
                "owner": meta["owner"],
                "duration_sec": meta["duration_sec"],
                "pubdate_iso": meta.get("pubdate_iso", ""),
                "url": meta["url"],
                "quality_label": meta["quality_label"],
                "mp4_urls": [f"{base_dl}/{fname}" for fname in meta["mp4_files"]],
                "mp4_sizes_mb": meta["mp4_sizes_mb"],
                "keyframes_url": f"{base_dl}/{meta['keyframes_archive']}",
                "meta_url": f"{base_dl}/{job_id}_meta.json",
                "focus": focus_val,
                "queued_at": now_iso(),
                "completed_at": None,
            }
            if job_id in existing_by_job_id:
                existing_by_job_id[job_id].update(item_record)
            else:
                queue_data["items"].append(item_record)
            added_count += 1
        if added_count > 0:
            queue_data.setdefault("batches", []).insert(0, {
                "batch_id": batch_id,
                "title": args.batch_title.strip() or f"夜巡批次 {ts_tag}（共 {added_count} 集）",
                "focus": focus_val,
                "total_items": added_count,
                "created_at": now_iso(),
            })
            queue_data["updatedAt"] = now_iso()
            queue_data["ready_count"] = sum(1 for it in queue_data["items"] if it.get("status") == "ready")
            queue_data["done_count"] = sum(1 for it in queue_data["items"] if it.get("status") == "done")
            queue_path.write_text(json.dumps(queue_data, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[merge] Merged {added_count} packed video bundle(s) into {queue_path}.")
        return

    cookie_dict = load_cookie_from_env()
    s = create_bili_session(cookie_dict)
    if cookie_dict:
        cookie_dict = maybe_refresh_cookie(s, cookie_dict, refreshed_out=args.refreshed_cookie_out)

    mixin_key, is_login = get_wbi_mixin_key(s)
    print(f"[init] WBI ready | logged_in_1080p={is_login}")

    parsed_items, focus = parse_targets_and_focus(
        s, mixin_key, args.targets, explicit_focus=args.focus, max_items=args.max_items
    )
    if not parsed_items:
        if args.plan_shards_out:
            Path(args.plan_shards_out).write_text(json.dumps({"focus": focus, "shards": []}, ensure_ascii=False), encoding="utf-8")
        print("[pack] No valid Bilibili targets found in input.")
        return

    existing_ready_keys = {
        (it["bvid"], int(it.get("page", 1)))
        for it in queue_data.get("items", [])
        if it.get("status") == "ready"
    }

    if args.plan_shards_out:
        filtered = [
            it for it in parsed_items
            if args.force or (it["bvid"], int(it["page"])) not in existing_ready_keys
        ]
        n_shards = min(max(1, args.shards), max(1, len(filtered)))
        shards_out = []
        if filtered:
            for s_idx in range(n_shards):
                chunk = filtered[s_idx::n_shards]
                if chunk:
                    tokens = " ".join(
                        f"{c['bvid']}?p={c['page']}" if int(c["page"]) > 1 else c["bvid"]
                        for c in chunk
                    )
                    shards_out.append({"shard": s_idx, "targets": tokens})
        Path(args.plan_shards_out).write_text(
            json.dumps({"focus": focus, "total": len(filtered), "shards": shards_out}, ensure_ascii=False),
            encoding="utf-8",
        )
        print(f"[plan] Planned {len(filtered)} video(s) across {len(shards_out)} parallel shard(s).")
        return

    ts_tag = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y%m%d_%H%M%S")
    batch_id = f"batch_{ts_tag}"
    base_dl = f"https://github.com/{args.repo}/releases/download/{args.release_tag}"
    to_pack: list[tuple[int, str, int, str]] = []
    for idx, entry in enumerate(parsed_items, 1):
        bvid = entry["bvid"]
        page_no = int(entry["page"])
        if not args.force and (bvid, page_no) in existing_ready_keys:
            print(f"[skip] {bvid} P{page_no} is already in ready queue.")
            continue
        job_id = f"ep_{bvid}_p{page_no}"
        to_pack.append((idx, bvid, page_no, job_id))

    def _worker(task_tuple: tuple[int, str, int, str]) -> tuple[int, str, int, str, dict[str, Any] | None]:
        idx, bvid, page_no, job_id = task_tuple
        ws = create_bili_session(cookie_dict)
        print(f"[pack {idx}/{len(parsed_items)}] Packing {bvid} P{page_no} -> {job_id} ...")
        try:
            meta, _ = pack_single_video(ws, mixin_key, is_login, bvid, page_no, job_id, out_dir)
            return (idx, bvid, page_no, job_id, meta)
        except Exception as exc:
            print(f"[error] Failed packing {bvid} P{page_no}: {exc}")
            return (idx, bvid, page_no, job_id, None)

    results: list[tuple[int, str, int, str, dict[str, Any] | None]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(args.workers, 8))) as pool:
        for res_item in pool.map(_worker, to_pack):
            results.append(res_item)

    results.sort(key=lambda x: x[0])
    existing_by_job_id = {it.get("job_id"): it for it in queue_data.get("items", [])}
    added_count = 0

    for idx, bvid, page_no, job_id, meta in results:
        if meta is None:
            continue
        item_record = {
            "job_id": job_id,
            "batch_id": batch_id,
            "order": idx,
            "status": "ready",
            "bvid": bvid,
            "page": page_no,
            "title": meta["title"],
            "owner": meta["owner"],
            "duration_sec": meta["duration_sec"],
            "pubdate_iso": meta["pubdate_iso"],
            "url": meta["url"],
            "quality_label": meta["quality_label"],
            "mp4_urls": [f"{base_dl}/{fname}" for fname in meta["mp4_files"]],
            "mp4_sizes_mb": meta["mp4_sizes_mb"],
            "keyframes_url": f"{base_dl}/{meta['keyframes_archive']}",
            "meta_url": f"{base_dl}/{job_id}_meta.json",
            "focus": focus or "全面提取视频核心结论、时间轴关键信息（带 MM:SS 时间戳）、画面/图表/板书细节还原、方法论逻辑拆解与潜在局限审视。",
            "queued_at": now_iso(),
            "completed_at": None,
        }
        if job_id in existing_by_job_id:
            existing_by_job_id[job_id].update(item_record)
        else:
            queue_data["items"].append(item_record)
        added_count += 1

    if added_count > 0:
        queue_data.setdefault("batches", []).insert(0, {
            "batch_id": batch_id,
            "title": args.batch_title.strip() or f"夜巡批次 {ts_tag}（共 {added_count} 集）",
            "focus": focus,
            "total_items": added_count,
            "created_at": now_iso(),
        })
        queue_data["updatedAt"] = now_iso()
        queue_data["ready_count"] = sum(1 for it in queue_data["items"] if it.get("status") == "ready")
        queue_data["done_count"] = sum(1 for it in queue_data["items"] if it.get("status") == "done")
        queue_path.write_text(json.dumps(queue_data, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[done] Added {added_count} ready video job(s) to {queue_path}.")
    else:
        print("[done] No new items added.")


if __name__ == "__main__":
    main()
