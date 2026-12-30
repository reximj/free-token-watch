#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""由 data/deals.json 生成 index.html 仪表盘与 data/deals.md 清单。

用法：
    python scripts/build.py
"""

from __future__ import annotations

import html
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
CHANGE_DIR = DATA / "changes"

TYPE_ORDER = ["signin", "daily", "oneoff", "forever", "promo", "trial"]
TYPE_LABEL = {
    "signin": "签到积分",
    "daily": "每日刷新",
    "oneoff": "新用户赠送",
    "forever": "永久免费",
    "promo": "限时活动",
    "trial": "限时试用",
}
TYPE_DESC = {
    "signin": "每天签到领积分",
    "daily": "每天 0 点重置额度",
    "oneoff": "注册即送，有到期日",
    "forever": "定价为 0，长期有效",
    "promo": "活动期内的叠加福利",
    "trial": "限时试用套餐",
}

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def esc(value: object) -> str:
    return html.escape(str(value), quote=True)


def load() -> dict:
    return json.loads((DATA / "deals.json").read_text(encoding="utf-8"))


def render_cards(deals: list[dict]) -> str:
    chunks: list[str] = []
    for d in sorted(
        deals,
        key=lambda x: (TYPE_ORDER.index(x["type"]) if x["type"] in TYPE_ORDER else 99, x["platform"]),
    ):
        label = TYPE_LABEL.get(d["type"], d["type"])
        flag = '<span class="flag">需复核</span>' if d.get("needs_review") else ""
        search_blob = " ".join(
            [d["platform"], d["product"], d["benefit"], d["detail"], " ".join(d.get("tags", []))]
        ).lower()
        chunks.append(
            f"""
      <article class="card" data-type="{esc(d['type'])}" data-platform="{esc(d['platform'])}"
               data-search="{esc(search_blob)}">
        <div class="card-top">
          <div class="titles">
            <h3>{esc(d['platform'])}</h3>
            <p class="product">{esc(d['product'])}</p>
          </div>
          <span class="badge t-{esc(d['type'])}">{esc(label)}</span>
        </div>
        <p class="benefit">{esc(d['benefit'])}{flag}</p>
        <p class="detail">{esc(d['detail'])}</p>
        <dl class="meta">
          <div><dt>有效期</dt><dd>{esc(d['validity'])}</dd></div>
          <div><dt>领取条件</dt><dd>{esc(d['condition'])}</dd></div>
        </dl>
        <div class="card-bottom">
          <span class="verified">{esc(d['source'])} · 核实 {esc(d['verified_at'])}</span>
          <a href="{esc(d['url'])}" target="_blank" rel="noopener">官方来源 →</a>
        </div>
      </article>"""
        )
    return "\n".join(chunks)


def render_stats(deals: list[dict]) -> str:
    chunks = []
    for t in TYPE_ORDER:
        n = sum(1 for d in deals if d.get("type") == t)
        if not n:
            continue
        chunks.append(
            f'<button class="stat" data-jump="{esc(t)}">'
            f'<span class="stat-num">{n}</span><span class="stat-label">{esc(TYPE_LABEL[t])}</span>'
            f"</button>"
        )
    return "\n".join(chunks)


def render_chips(deals: list[dict]) -> str:
    present = [t for t in TYPE_ORDER if any(d.get("type") == t for d in deals)]
    chips = ['<button class="chip active" data-filter="all">全部</button>']
    for t in present:
        chips.append(f'<button class="chip" data-filter="{esc(t)}">{esc(TYPE_LABEL[t])}</button>')
    return "\n".join(chips)


def render_platforms(deals: list[dict]) -> str:
    names = sorted({d["platform"] for d in deals})
    opts = ['<option value="all">全部平台</option>']
    opts += [f'<option value="{esc(n)}">{esc(n)}</option>' for n in names]
    return "\n".join(opts)


def render_review(deals: list[dict]) -> str:
    todo = [d for d in deals if d.get("needs_review")]
    if not todo:
        return ""
    items = "".join(
        f'<li><b>{esc(d["platform"])}</b> · {esc(d["product"])} — {esc(d["benefit"])} '
        f'<a href="{esc(d["url"])}" target="_blank" rel="noopener">核实</a></li>'
        for d in todo
    )
    return f"""
    <section class="panel review">
      <h2>待复核条目 <span class="count">{len(todo)}</span></h2>
      <p class="panel-note">以下条目来自第三方汇总或存在口径冲突，建议点开官方页面确认后再长期依赖。</p>
      <ul>{items}</ul>
    </section>"""


def render_changelog() -> str:
    files = sorted(CHANGE_DIR.glob("*.md"), reverse=True)[:3] if CHANGE_DIR.exists() else []
    if not files:
        return ""
    blocks = []
    for f in files:
        text = f.read_text(encoding="utf-8", errors="replace")
        blocks.append(
            f"<details><summary>{esc(f.name)}</summary><pre>{esc(text)}</pre></details>"
        )
    return f"""
    <section class="panel">
      <h2>巡检日志</h2>
      <p class="panel-note">由 <code>scripts/check.py</code> 自动写入，记录每日源页面变化与抓取失败情况。</p>
      {''.join(blocks)}
    </section>"""


def render_markdown(deals: list[dict], meta: dict) -> str:
    out = [
        "# 免费 Token 情报站 · 清单",
        "",
        f"> 更新日期：{meta['updated_at']}　共 {len(deals)} 条。免费政策变动频繁，请以官方页面为准。",
        "",
        "| 平台 | 产品 | 类型 | 免费权益 | 有效期 | 领取条件 | 来源 | 核实 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for d in sorted(deals, key=lambda x: TYPE_ORDER.index(x["type"]) if x["type"] in TYPE_ORDER else 99):
        cells = [
            d["platform"],
            d["product"],
            TYPE_LABEL.get(d["type"], d["type"]),
            d["benefit"],
            d["validity"],
            d["condition"],
            f"[官方]({d['url']})",
            d["verified_at"],
        ]
        cells = [c.replace("|", "/").replace("\n", " ") for c in cells]
        out.append("| " + " | ".join(cells) + " |")
    out.append("")
    return "\n".join(out)


def main() -> int:
    data = load()
    deals = data["deals"]
    meta = data["meta"]
    platforms = len({d["platform"] for d in deals})

    tpl = (ROOT / "scripts" / "template.html").read_text(encoding="utf-8")
    page = (
        tpl.replace("{{TITLE}}", esc(meta["title"]))
        .replace("{{SUBTITLE}}", esc(meta["subtitle"]))
        .replace("{{NOTE}}", esc(meta["note"]))
        .replace("{{UPDATED}}", esc(meta["updated_at"]))
        .replace("{{COUNT}}", str(len(deals)))
        .replace("{{PLATFORM_COUNT}}", str(platforms))
        .replace("{{STATS}}", render_stats(deals))
        .replace("{{CHIPS}}", render_chips(deals))
        .replace("{{PLATFORMS}}", render_platforms(deals))
        .replace("{{CARDS}}", render_cards(deals))
        .replace("{{REVIEW}}", render_review(deals))
        .replace("{{CHANGELOG}}", render_changelog())
        .replace("{{JSON}}", json.dumps(deals, ensure_ascii=False))
    )

    (ROOT / "index.html").write_text(page, encoding="utf-8")
    (DATA / "deals.md").write_text(render_markdown(deals, meta), encoding="utf-8")
    print(f"已生成 index.html 与 data/deals.md：{len(deals)} 条 / {platforms} 个平台")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
