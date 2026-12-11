#!/usr/bin/env python3
"""
BiliNightWatch Report Harvester & Site Builder (apply_reports.py)
=================================================================
1. Decodes incoming report JSON(s) from Google Apps Script repository_dispatch.
2. Enforces zero-secret guard before writing anything to git.
3. Updates data/queue.json (status: ready -> done) and writes human-readable Markdown under reports/.
4. Outputs /tmp/cleanup_assets.txt so consumed temporary MP4 Release assets are deleted automatically.
5. Compiles data/site_data.js for the PWA Morning Reading Room (index.html).
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import gzip
import json
import re
from pathlib import Path
from typing import Any

SECRET_RE = re.compile(
    r"(ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|gho_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z\-_]{30,}|SESSDATA=[A-Za-z0-9%]{16,})"
)


def now_iso() -> str:
    tz = dt.timezone(dt.timedelta(hours=8))
    return dt.datetime.now(tz).isoformat(timespec="seconds")


def assert_no_secrets(text: str, label: str = "payload"):
    if SECRET_RE.search(text or ""):
        raise ValueError(f"[security] Secret-like token detected in {label}; aborting commit!")


def bvid_time_url(base_url: str, ts_str: str) -> str:
    m = re.search(r"(?:(\d+):)?(\d{1,2}):(\d{2})", ts_str or "")
    if not m:
        return base_url
    hrs = int(m.group(1) or 0)
    mins = int(m.group(2) or 0)
    secs = int(m.group(3) or 0)
    total = hrs * 3600 + mins * 60 + secs
    sep = "&" if "?" in base_url else "?"
    return f"{base_url}{sep}t={total}"


def render_markdown_report(rep: dict[str, Any]) -> str:
    title = rep.get("title") or rep.get("bvid") or rep.get("job_id", "未命名视频")
    bvid = rep.get("bvid", "")
    owner = rep.get("owner", "")
    url = rep.get("url") or (f"https://www.bilibili.com/video/{bvid}" if bvid else "")
    lines = [
        f"# {title}",
        "",
        f"- **BV号**：`{bvid}` | **UP主**：{owner or '未知'} | **分析时间**：{rep.get('analyzed_at', now_iso())}",
        f"- **原视频链接**：{url}",
        f"- **任务编号**：`{rep.get('job_id', '')}`",
        "",
        "## 一句话核心结论",
        "",
        rep.get("one_liner") or rep.get("summary") or "（无摘要）",
        "",
    ]

    takeaways = rep.get("key_takeaways") or []
    if takeaways:
        lines.extend(["## 核心要点提炼", ""])
        for idx, t in enumerate(takeaways, 1):
            lines.append(f"{idx}. {t}")
        lines.append("")

    timeline = rep.get("timeline_notes") or []
    if timeline:
        lines.extend(["## 时间轴逐段拆解（点击时间可跳回原片对应秒数）", ""])
        for node in timeline:
            if isinstance(node, dict):
                ts = str(node.get("timestamp") or node.get("time") or "00:00")
                topic = str(node.get("topic") or node.get("heading") or "")
                detail = str(node.get("detail") or node.get("content") or "")
                visual = str(node.get("visual_evidence") or node.get("screen_detail") or "")
                jump = bvid_time_url(url, ts) if url else ""
                ts_md = f"[{ts}]({jump})" if jump else f"`{ts}`"
                head = f"**{topic}**：" if topic else ""
                lines.append(f"- {ts_md} {head}{detail}")
                if visual:
                    lines.append(f"  - *画面/图表细节*：{visual}")
            else:
                lines.append(f"- {node}")
        lines.append("")

    visuals = rep.get("visual_board_details") or []
    if visuals:
        lines.extend(["## 关键画面 / 板书 / 图表数据还原", ""])
        for v in visuals:
            lines.append(f"- {v}")
        lines.append("")

    deep_analysis = rep.get("deep_analysis") or ""
    if deep_analysis:
        lines.extend(["## 深度逻辑与审视分析", "", deep_analysis, ""])

    caveats = rep.get("blindspots_or_risks") or []
    if caveats:
        lines.extend(["## 局限性、风险与待验证点", ""])
        for c in caveats:
            lines.append(f"- {c}")
        lines.append("")

    return "\n".join(lines).strip() + "\n"


def compile_site_data(queue_data: dict[str, Any], bundle_data: dict[str, Any], out_js: Path):
    payload = {
        "generatedAt": now_iso(),
        "queue": queue_data,
        "reports": bundle_data.get("reports", []),
        "batchSummaries": bundle_data.get("batchSummaries", []),
    }
    raw = json.dumps(payload, ensure_ascii=False, indent=2)
    assert_no_secrets(raw, "site_data.js")
    out_js.parent.mkdir(parents=True, exist_ok=True)
    out_js.write_text(f"window.BILI_NIGHTWATCH_DATA = {raw};\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description="Apply Gemini Task video reports & rebuild PWA data")
    parser.add_argument("--payload-gz-b64", default="", help="gzip+base64 JSON payload from Apps Script")
    parser.add_argument("--payload-file", default="", help="Direct JSON file path")
    parser.add_argument("--queue-file", default="data/queue.json")
    parser.add_argument("--bundle-file", default="data/reports_bundle.json")
    parser.add_argument("--reports-dir", default="reports")
    parser.add_argument("--site-js", default="data/site_data.js")
    parser.add_argument("--cleanup-out", default="/tmp/cleanup_assets.txt")
    parser.add_argument("--rebuild-only", action="store_true")
    args = parser.parse_args()

    queue_path = Path(args.queue_file)
    bundle_path = Path(args.bundle_file)
    reports_dir = Path(args.reports_dir)
    reports_dir.mkdir(parents=True, exist_ok=True)

    queue_data = json.loads(queue_path.read_text(encoding="utf-8")) if queue_path.exists() else {"updatedAt": now_iso(), "batches": [], "items": []}
    bundle_data = json.loads(bundle_path.read_text(encoding="utf-8")) if bundle_path.exists() else {"updatedAt": now_iso(), "reports": [], "batchSummaries": []}

    incoming_list: list[dict[str, Any]] = []
    if not args.rebuild_only:
        raw_json = ""
        if args.payload_gz_b64.strip():
            raw_bytes = gzip.decompress(base64.b64decode(args.payload_gz_b64.strip()))
            raw_json = raw_bytes.decode("utf-8")
        elif args.payload_file.strip() and Path(args.payload_file).exists():
            raw_json = Path(args.payload_file).read_text(encoding="utf-8")

        if raw_json:
            assert_no_secrets(raw_json, "incoming_report")
            parsed = json.loads(raw_json)
            if isinstance(parsed, dict) and "items" in parsed and isinstance(parsed["items"], list):
                incoming_list = parsed["items"]
            elif isinstance(parsed, list):
                incoming_list = parsed
            elif isinstance(parsed, dict):
                incoming_list = [parsed]

    cleanup_assets: list[str] = []
    existing_by_job = {r.get("job_id"): idx for idx, r in enumerate(bundle_data.get("reports", [])) if r.get("job_id")}
    queue_by_job = {it.get("job_id"): it for it in queue_data.get("items", []) if it.get("job_id")}

    for entry in incoming_list:
        kind = entry.get("kind") or ("batch_summary" if entry.get("batch_id") and not entry.get("job_id") else "video_report")
        if kind == "batch_summary":
            bid = entry.get("batch_id", f"batch_{int( dt.datetime.now().timestamp() )}")
            entry["analyzed_at"] = entry.get("analyzed_at") or now_iso()
            summaries = [s for s in bundle_data.get("batchSummaries", []) if s.get("batch_id") != bid]
            summaries.insert(0, entry)
            bundle_data["batchSummaries"] = summaries
            md_file = reports_dir / f"SUMMARY_{bid}.md"
            md_lines = [
                f"# {entry.get('title') or ('批次跨视频总评 ' + bid)}",
                "",
                f"- **批次编号**：`{bid}` | **生成时间**：{entry['analyzed_at']}",
                "",
                "## 跨视频核心结论汇总",
                "",
                entry.get("synthesis") or entry.get("summary") or "",
                "",
            ]
            for sec_item in (entry.get("common_patterns") or []):
                md_lines.append(f"- {sec_item}")
            md_file.write_text("\n".join(md_lines).strip() + "\n", encoding="utf-8")
            continue

        job_id = str(entry.get("job_id") or "").strip()
        q_item = queue_by_job.get(job_id)
        if not q_item and entry.get("bvid"):
            # Fallback match by bvid if Gemini omitted exact job_id
            for cand in queue_data.get("items", []):
                if cand.get("bvid") == entry.get("bvid") and cand.get("status") == "ready":
                    q_item = cand
                    job_id = cand["job_id"]
                    entry["job_id"] = job_id
                    break

        if q_item:
            entry.setdefault("bvid", q_item.get("bvid", ""))
            entry.setdefault("page", q_item.get("page", 1))
            entry.setdefault("title", q_item.get("title", ""))
            entry.setdefault("owner", q_item.get("owner", ""))
            entry.setdefault("url", q_item.get("url", ""))
            entry.setdefault("batch_id", q_item.get("batch_id", ""))
            entry.setdefault("duration_sec", q_item.get("duration_sec", 0))
            q_item["status"] = "done"
            q_item["completed_at"] = now_iso()
            for u in (q_item.get("mp4_urls") or []) + [q_item.get("keyframes_url", ""), q_item.get("meta_url", "")]:
                if u:
                    cleanup_assets.append(u.rsplit("/", 1)[-1])

        entry["analyzed_at"] = entry.get("analyzed_at") or now_iso()
        if job_id and job_id in existing_by_job:
            bundle_data["reports"][existing_by_job[job_id]] = entry
        else:
            bundle_data.setdefault("reports", []).insert(0, entry)
            if job_id:
                existing_by_job = {r.get("job_id"): i for i, r in enumerate(bundle_data["reports"]) if r.get("job_id")}

        safe_slug = re.sub(r"[^A-Za-z0-9_\-]", "_", job_id or entry.get("bvid") or "report")
        md_path = reports_dir / f"{safe_slug}.md"
        md_text = render_markdown_report(entry)
        assert_no_secrets(md_text, str(md_path))
        md_path.write_text(md_text, encoding="utf-8")

    queue_data["updatedAt"] = now_iso()
    queue_data["ready_count"] = sum(1 for it in queue_data.get("items", []) if it.get("status") == "ready")
    queue_data["done_count"] = sum(1 for it in queue_data.get("items", []) if it.get("status") == "done")

    bundle_data["updatedAt"] = now_iso()

    q_raw = json.dumps(queue_data, ensure_ascii=False, indent=2)
    b_raw = json.dumps(bundle_data, ensure_ascii=False, indent=2)
    assert_no_secrets(q_raw, "queue.json")
    assert_no_secrets(b_raw, "reports_bundle.json")

    queue_path.parent.mkdir(parents=True, exist_ok=True)
    bundle_path.parent.mkdir(parents=True, exist_ok=True)
    queue_path.write_text(q_raw, encoding="utf-8")
    bundle_path.write_text(b_raw, encoding="utf-8")

    if cleanup_assets and args.cleanup_out:
        Path(args.cleanup_out).write_text("\n".join(sorted(set(cleanup_assets))) + "\n", encoding="utf-8")

    compile_site_data(queue_data, bundle_data, Path(args.site_js))
    print(
        f"[apply_reports] Processed {len(incoming_list)} incoming report(s) | "
        f"ready={queue_data['ready_count']} done={queue_data['done_count']} cleanup_assets={len(set(cleanup_assets))}"
    )


if __name__ == "__main__":
    main()
