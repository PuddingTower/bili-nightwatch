#!/usr/bin/env python3
"""
Optional Local Helper: Scan Bilibili QR Code -> Store 1080P Auto-Renewing Cookie in GitHub Secrets
==================================================================================================
Usage (run locally with a Bilibili alt account whenever you want 1080P qn=80 instead of 720P):
    python scripts/bili_qr_to_github_secret.py --repo PuddingTower/bili-nightwatch

Never saves plaintext cookies to disk or Google Drive; pushes directly to GitHub Actions Secret
`BILI_COOKIE_JSON` via `gh secret set`, completely isolated from Gemini Task.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import time
import urllib.parse
import webbrowser
import requests

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


def main():
    parser = argparse.ArgumentParser(description="Bilibili QR Login -> GitHub Actions Secret (BILI_COOKIE_JSON)")
    parser.add_argument("--repo", default="PuddingTower/bili-nightwatch")
    args = parser.parse_args()

    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Referer": "https://www.bilibili.com/"})

    gen = s.get("https://passport.bilibili.com/x/passport-login/web/qrcode/generate", timeout=10).json()["data"]
    qr_url = gen["url"]
    qrcode_key = gen["qrcode_key"]

    qr_img_api = "https://api.qrserver.com/v1/create-qr-code/?size=320x320&data=" + urllib.parse.quote(qr_url, safe="")
    print("\n=== B站小号 1080P 扫码授权（凭证仅加密存入 GitHub Secrets，Gemini 永不可见）===")
    print("正在浏览器打开二维码（用 B 站手机客户端扫一扫确认登录）：")
    print(qr_img_api)
    try:
        webbrowser.open(qr_img_api)
    except Exception:
        pass

    for _ in range(90):
        time.sleep(2)
        poll = s.get(
            "https://passport.bilibili.com/x/passport-login/web/qrcode/poll",
            params={"qrcode_key": qrcode_key},
            timeout=10,
        ).json().get("data") or {}
        code = poll.get("code")
        if code == 86101:
            continue
        elif code == 86090:
            print("已扫码，请在手机上点击「确认登录」...")
        elif code == 0:
            refresh_token = poll.get("refresh_token", "")
            cookie_payload = {
                "SESSDATA": s.cookies.get("SESSDATA", ""),
                "bili_jct": s.cookies.get("bili_jct", ""),
                "DedeUserID": s.cookies.get("DedeUserID", ""),
                "DedeUserID__ckMd5": s.cookies.get("DedeUserID__ckMd5", ""),
                "ac_time_value": refresh_token,
            }
            proc = subprocess.run(
                ["gh", "secret", "set", "BILI_COOKIE_JSON", "-R", args.repo],
                input=json.dumps(cookie_payload, ensure_ascii=False),
                text=True,
                encoding="utf-8",
                check=True,
            )
            if proc.returncode == 0:
                print(f"\n[OK] 1080P 凭证 + refresh_token 已安全写入 {args.repo} 的 BILI_COOKIE_JSON Secret！")
            return
        elif code == 86038:
            raise SystemExit("二维码已过期，请重新运行脚本。")


if __name__ == "__main__":
    main()
