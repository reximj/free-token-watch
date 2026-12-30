#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日巡检：抓取官方源页面，比对快照，输出变更摘要与复核队列。

用法：
    python scripts/check.py            # 巡检全部源
    python scripts/check.py --only aliyun-bailian,minimax-code
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import re
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
SNAP_DIR = DATA / "snapshots"
CHANGE_DIR = DATA / "changes"
LAST_CHECK = DATA / "last_check.json"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"
)
TIMEOUT = 25
MAX_TEXT = 60000

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def fetch(url: str) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
    )
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with urllib.request.urlopen(req, timeout=TIMEOUT, context=ctx) as resp:
        raw = resp.read()
    for enc in ("utf-8", "gb18030", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "ignore")


def html_to_lines(source: str) -> list[str]:
    source = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", source)
    source = re.sub(r"(?i)<br\s*/?>", "\n", source)
    source = re.sub(r"(?i)</(p|div|li|tr|h[1-6]|section|article)>", "\n", source)
    text = re.sub(r"(?s)<[^>]+>", " ", source)
    text = html.unescape(text)
    lines = []
    for line in text.splitlines():
        line = re.sub(r"[\s\u3000\xa0]+", " ", line).strip()
        if len(line) >= 4:
            lines.append(line)
    return lines


def pick_snippets(lines: list[str], keywords: list[str], limit: int = 12) -> list[str]:
    hits: list[str] = []
    seen: set[str] = set()
    for line in lines:
        if len(line) > 400:
            continue
        if not any(k.lower() in line.lower() for k in keywords):
            continue
        key = line[:80]
        if key in seen:
            continue
        seen.add(key)
        hits.append(line)
        if len(hits) >= limit:
            break
    return hits


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", default="", help="只巡检指定 id，逗号分隔")
    args = parser.parse_args()
    only = {x.strip() for x in args.only.split(",") if x.strip()}

    config = json.loads((ROOT / "sources.json").read_text(encoding="utf-8"))
    default_keywords = config["meta"].get("keywords", [])
    sources = [s for s in config["sources"] if not only or s["id"] in only]

    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    CHANGE_DIR.mkdir(parents=True, exist_ok=True)

    previous: dict = {}
    if LAST_CHECK.exists():
        try:
            previous = json.loads(LAST_CHECK.read_text(encoding="utf-8")).get("sources", {})
        except json.JSONDecodeError:
            previous = {}

    now = dt.datetime.now()
    report: dict[str, dict] = {}
    changed: list[dict] = []
    failed: list[dict] = []
    review_ids: set[str] = set()

    for src in sources:
        sid = src["id"]
        keywords = src.get("keywords") or default_keywords
        record = {
            "platform": src["platform"],
            "url": src["url"],
            "status": "ok",
            "http": None,
            "hash": None,
            "summary": [],
            "error": None,
            "deals": src.get("deals", []),
        }
        print(f"[巡检] {src['platform']:<12} {src['url']}")
        try:
            raw = fetch(src["url"])
            record["http"] = 200
            lines = html_to_lines(raw)
            text = "\n".join(lines)[:MAX_TEXT]
            record["thin"] = len(lines) < 5
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            record["hash"] = digest
            record["summary"] = pick_snippets(lines, keywords)

            snap_file = SNAP_DIR / f"{sid}.txt"
            old_hash = None
            if snap_file.exists() and previous.get(sid, {}).get("hash"):
                old_hash = previous[sid]["hash"]
            snap_file.write_text(text, encoding="utf-8")

            if old_hash and old_hash != digest:
                record["status"] = "changed"
                changed.append({"id": sid, "record": record})
                review_ids.update(src.get("deals", []))
                print("       -> 有变更")
            elif old_hash is None:
                record["status"] = "first-run"
                print(f"       -> 建立基线（{len(lines)} 行）")
            else:
                print("       -> 无变更")
            if record["thin"]:
                print("       -> 注意：静态抓取内容过少，页面可能由前端渲染，建议人工打开核对")

        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError) as exc:
            record["status"] = "failed"
            record["error"] = f"{type(exc).__name__}: {exc}"
            failed.append({"id": sid, "record": record})
            # 失败时保留上一次的 hash 与摘要，避免误判
            if sid in previous:
                record["hash"] = previous[sid].get("hash")
            print(f"       -> 失败：{record['error']}")

        report[sid] = record

    payload = {
        "checked_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "sources": report,
        "changed": [c["id"] for c in changed],
        "failed": [f["id"] for f in failed],
        "thin": [sid for sid, rec in report.items() if rec.get("thin")],
        "review_queue": sorted(review_ids),
    }
    LAST_CHECK.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    # 写当日报告（同日多次运行则追加）
    report_file = CHANGE_DIR / f"{now:%Y-%m-%d}.md"
    cache = len(sources) - len(failed)
    lines_out = [
        f"# 巡检报告 {now:%Y-%m-%d %H:%M}",
        "",
        f"- 巡检源：{len(sources)}　成功：{cache}　失败：{len(failed)}　有变更：{len(changed)}",
        "",
    ]
    if changed:
        lines_out.append("## 有变更的源")
        lines_out.append("")
        for item in changed:
            rec = item["record"]
            lines_out.append(f"### {rec['platform']}")
            lines_out.append(f"- 链接：{rec['url']}")
            if rec["summary"]:
                lines_out.append("- 当前页面命中内容：")
                for sn in rec["summary"]:
                    lines_out.append(f"  - {sn}")
            lines_out.append(f"- 关联条目：{', '.join(rec['deals']) or '无'}")
            lines_out.append("")
    if failed:
        lines_out.append("## 抓取失败的源")
        lines_out.append("")
        for item in failed:
            rec = item["record"]
            lines_out.append(f"- {rec['platform']}：{rec['error']}　{rec['url']}")
        lines_out.append("")
    thin_ids = [
        sid for sid, rec in report.items()
        if rec.get("thin") and sid not in payload["changed"] and sid not in payload["failed"]
    ]
    if thin_ids:
        lines_out.append("## 静态抓取内容过少（前端渲染，需人工打开）")
        lines_out.append("")
        for sid in thin_ids:
            rec = report[sid]
            lines_out.append(f"- {rec['platform']}：{rec['url']}")
        lines_out.append("")
    if not changed and not failed:
        lines_out.append("全部源均无变化。")
        lines_out.append("")

    text_out = "\n".join(lines_out)
    report_file.write_text(text_out, encoding="utf-8")

    print()
    print(f"完成：成功 {cache} / 失败 {len(failed)} / 变更 {len(changed)}")
    print(f"报告：{report_file}")
    if review_ids:
        print(f"待复核条目 {len(review_ids)} 个，见 data/last_check.json 的 review_queue")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
