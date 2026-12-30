#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日 AI 检索更新：调用 OpenAI 兼容接口，让模型搜索并整理新的免费 Token 活动。

环境变量：
    LLM_API_BASE  默认 https://api-maas.teleai.com.cn/v1
    LLM_MODEL     默认 Xing4.1-Preview
    LLM_API_KEY   必填；未配置时跳过，不报错退出

用法：
    python scripts/ai_update.py            # 正常更新 data/deals.json
    python scripts/ai_update.py --dry-run  # 只打印模型输出，不写入
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
DEALS_FILE = DATA / "deals.json"
CHANGE_DIR = DATA / "changes"

DEFAULT_BASE = "https://api-maas.teleai.com.cn/v1"
DEFAULT_MODEL = "Xing4.1-Preview"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"
)
HTTP_TIMEOUT = 25
LLM_TIMEOUT = 180
MAX_TOOL_ROUNDS = 7
MAX_TOOL_CALLS = 12
ALLOWED_TYPES = {"signin", "daily", "oneoff", "forever", "promo", "trial"}
ALLOWED_UPDATE_FIELDS = {"benefit", "detail", "validity", "condition", "url"}
MAX_NEW_DEALS = 4
MAX_UPDATES = 6

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def log(message: str) -> None:
    print(f"[AI] {message}", flush=True)


def llm_config() -> tuple[str, str, str]:
    base = os.environ.get("LLM_API_BASE", DEFAULT_BASE).strip().rstrip("/")
    key = os.environ.get("LLM_API_KEY", "").strip()
    model = os.environ.get("LLM_MODEL", DEFAULT_MODEL).strip()
    return base, key, model


def http_get(url: str, timeout: int = HTTP_TIMEOUT, max_bytes: int = 2_000_000) -> str:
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
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        raw = resp.read(max_bytes)
    for enc in ("utf-8", "gb18030", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "ignore")


def strip_html(source: str) -> str:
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
    return "\n".join(lines)


def is_safe_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    host = (parsed.hostname or "").lower()
    if not host or host == "localhost":
        return False
    if host.startswith(("127.", "10.", "192.168.", "169.254.", "0.")):
        return False
    if host.startswith("172."):
        parts = host.split(".")
        if len(parts) == 4 and parts[1].isdigit() and 16 <= int(parts[1]) <= 31:
            return False
    return True


def bing_search(query: str, count: int = 8) -> list[dict]:
    url = "https://www.bing.com/search?" + urllib.parse.urlencode(
        {"format": "rss", "q": query, "setlang": "zh-CN", "mkt": "zh-CN", "count": count}
    )
    raw = http_get(url)
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return []
    results = []
    for item in root.findall(".//item")[:count]:
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        desc = (item.findtext("description") or "").strip()
        if title and link:
            results.append({"title": title, "url": link, "snippet": desc})
    return results


def ddg_search(query: str, count: int = 8) -> list[dict]:
    url = "https://html.duckduckgo.com/html/?" + urllib.parse.urlencode({"q": query})
    raw = http_get(url)
    results = []
    pattern = re.compile(
        r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>.*?'
        r'class="result__snippet"[^>]*>(.*?)</a>',
        re.S,
    )
    for href, title, snippet in pattern.findall(raw):
        href = html.unescape(href)
        if "uddg=" in href:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
            href = qs.get("uddg", [href])[0]
        title = re.sub(r"<[^>]+>", "", html.unescape(title)).strip()
        snippet = re.sub(r"<[^>]+>", "", html.unescape(snippet)).strip()
        if title and href.startswith("http"):
            results.append({"title": title, "url": href, "snippet": snippet})
        if len(results) >= count:
            break
    return results


class Tools:
    def __init__(self) -> None:
        self.search_cache: dict[str, list[dict]] = {}
        self.page_cache: dict[str, str] = {}
        self.calls = 0

    def web_search(self, query: str) -> dict:
        query = (query or "").strip()
        if not query:
            return {"error": "query 为空"}
        if query in self.search_cache:
            return {"query": query, "results": self.search_cache[query], "cached": True}
        errors = []
        results: list[dict] = []
        for name, fn in (("bing", bing_search), ("duckduckgo", ddg_search)):
            try:
                results = fn(query)
                if results:
                    break
            except Exception as exc:  # noqa: BLE001 - 搜索源失败时回退
                errors.append(f"{name}: {type(exc).__name__}: {exc}")
        self.search_cache[query] = results[:8]
        log(f"搜索「{query}」-> {len(results[:8])} 条结果")
        payload = {"query": query, "results": results[:8]}
        if not results and errors:
            payload["errors"] = errors
        return payload

    def fetch_page(self, url: str) -> dict:
        url = (url or "").strip()
        if not is_safe_url(url):
            return {"error": "不支持的 URL"}
        if url in self.page_cache:
            return {"url": url, "text": self.page_cache[url], "cached": True}
        try:
            raw = http_get(url)
            text = strip_html(raw)[:6000]
        except Exception as exc:  # noqa: BLE001 - 抓取失败交回模型
            return {"url": url, "error": f"{type(exc).__name__}: {exc}"}
        self.page_cache[url] = text
        log(f"抓取 {url} -> {len(text)} 字符")
        return {"url": url, "text": text}


TOOLS_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "用搜索引擎搜索中文/英文互联网，返回标题、URL、摘要。适合发现新的免费额度活动。",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string", "description": "搜索关键词，中文或英文"}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_page",
            "description": "抓取一个网页的正文文本，用于核实活动权益、有效期和领取条件。",
            "parameters": {
                "type": "object",
                "properties": {"url": {"type": "string", "description": "要抓取的网页地址"}},
                "required": ["url"],
            },
        },
    },
]


def call_llm(
    messages: list[dict],
    tools: list[dict] | None = None,
    response_format: dict | None = None,
    max_completion_tokens: int = 2048,
) -> dict:
    base, key, model = llm_config()
    if not key:
        raise RuntimeError("未配置 LLM_API_KEY")
    payload: dict = {
        "model": model,
        "messages": messages,
        "stream": False,
        "temperature": 0.2,
        "max_completion_tokens": max_completion_tokens,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    if response_format:
        payload["response_format"] = response_format

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    last_error: Exception | None = None
    for attempt in range(3):
        req = urllib.request.Request(
            f"{base}/chat/completions",
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Authorization": f"Bearer {key}",
            },
        )
        try:
            ctx = ssl.create_default_context()
            with urllib.request.urlopen(req, timeout=LLM_TIMEOUT, context=ctx) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            choices = data.get("choices") or []
            if not choices:
                raise RuntimeError("接口返回中没有 choices")
            return choices[0].get("message") or {}
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "ignore")[:300]
            except Exception:  # noqa: BLE001
                pass
            last_error = RuntimeError(f"HTTP {exc.code}: {detail}")
            if exc.code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue
            raise last_error from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = RuntimeError(f"{type(exc).__name__}: {exc}")
            if attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue
            raise last_error from exc
    raise last_error or RuntimeError("LLM 调用失败")


def load_source_context() -> tuple[list[dict], dict]:
    sources = []
    try:
        config = json.loads((ROOT / "sources.json").read_text(encoding="utf-8"))
        sources = [
            {"id": s.get("id"), "platform": s.get("platform"), "url": s.get("url")}
            for s in config.get("sources", [])
        ]
    except Exception:  # noqa: BLE001
        sources = []
    check_info: dict = {}
    try:
        check_info = json.loads((DATA / "last_check.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        check_info = {}
    return sources, check_info


def build_system_prompt(deals: list[dict], today: str) -> str:
    compact = [
        {
            "id": d.get("id"),
            "platform": d.get("platform"),
            "product": d.get("product"),
            "type": d.get("type"),
            "benefit": d.get("benefit"),
            "validity": d.get("validity"),
            "condition": d.get("condition"),
            "url": d.get("url"),
            "verified_at": d.get("verified_at"),
        }
        for d in deals
    ]
    sources, check_info = load_source_context()
    changed = check_info.get("changed") or []
    review_queue = check_info.get("review_queue") or []
    source_lines = "\n".join(
        f"- {s['id']}｜{s['platform']}｜{s['url']}" for s in sources if s.get("url")
    )
    return f"""你是「免费 Token 情报站」的每日维护助手，今天是 {today}（北京时间）。
这个站点收集国内外大模型相关的免费 Token / 积分活动：每日签到送积分、每日免费调用额度、新用户赠送 Token / 免费 credits、永久免费模型（含长期免费层）、限时免费或试用活动。覆盖国内平台（智谱、阿里云、火山、硅基流动、魔搭、腾讯、百度、讯飞、Kimi、MiniMax 等）以及海外平台（Google Gemini、Groq、OpenRouter、GitHub Models、Cloudflare Workers AI、Mistral、Hugging Face、Cerebras、Cohere、Together 等）。

【已有条目】
{json.dumps(compact, ensure_ascii=False)}

【官方源列表】
{source_lines}

【今日自动巡检结果】
- 页面有变化的源：{', '.join(changed) if changed else '无'}
- 待复核条目：{', '.join(review_queue) if review_queue else '无'}

【工作方式】
1. 先查看「今日自动巡检结果」：有变化的源用 fetch_page 打开核实；没有变化时，从官方源列表挑 2-3 个最可能发布新活动的页面（活动页、定价页、免费额度文档）抓取核实。
2. 使用 web_search 搜索中文和英文互联网，寻找「新增」的免费活动，或者已有活动的重要变化（额度、有效期、条件、结束）。中文搜索带平台名和「免费」「签到」「积分」「赠送」「token」等词；海外平台用英文搜索，如「<平台名> free tier」「<平台名> free credits」「free API tokens」「rate limits」「pricing」。
3. 对搜索结果里的候选，使用 fetch_page 打开可信页面核实。优先官方页面（官网、官方文档、官方活动页）。
4. 最多调用 {MAX_TOOL_CALLS} 次工具；建议 5-6 次搜索 + 3-4 次官方页面抓取，不要全部用完在搜索上。
5. 必须严格基于搜索结果或抓取页面中真实出现的信息；不要凭空编造活动、额度、链接或日期。如果页面没写清楚，宁可不收或标为需要复核，也不要猜。
6. 不要收录：纯付费套餐、需要充值才送的活动、邀请返利/拉人头、已明确结束的旧活动、与免费 Token/积分无关的内容。海外免费层如果需要绑定信用卡/支付方式才能开通，可以收录，但必须在 condition 与 detail 中写明「需绑定支付方式」。
7. 已有条目若没有确凿新证据，不要改动。
8. 每个新条目必须给出能支撑权益说法的官方 URL 和 evidence。
9. 海外条目的 platform / product 用官方英文原名；额度、价格、rate limit 按官方页面原文写具体数字（如 RPM / RPD / tokens per day / 每月 credits），中文说明写清折算与限制，不要凭印象估算。
10. 海外平台长期存在的免费层（如 Google Gemini API free tier、Groq free tier、OpenRouter :free 模型、GitHub Models 免费调用、Cloudflare Workers AI 每日免费 Neurons、Hugging Face 每月免费 credits、Cerebras 免费层等）如果官方页面写明了具体额度或限制，就应当作为新条目收录（每轮最多 4 条），不要只写在 notes 里却不收录。

【最终输出】
停止工具调用后，只输出一个 JSON 对象（不要 Markdown 代码块），结构如下：
{{
  "new_deals": [
    {{
      "id": "小写英文/数字/连字符，如 aliyun-bailian-xxx",
      "platform": "平台名",
      "product": "产品名",
      "type": "signin|daily|oneoff|forever|promo|trial",
      "benefit": "一句话权益（具体数字）",
      "detail": "详细说明，包含限制与注意事项",
      "validity": "有效期",
      "condition": "领取条件",
      "url": "官方链接",
      "tags": ["标签1", "标签2"],
      "evidence": "来自哪个搜索结果/页面，原文依据摘要"
    }}
  ],
  "updates": [
    {{
      "id": "已有条目的 id",
      "fields": {{"benefit": "新值", "detail": "新值", "validity": "新值", "condition": "新值", "url": "新链接"}},
      "evidence": "变更依据"
    }}
  ],
  "notes": "本次检索的简短说明；没有新增或更新时说明检查了哪些方向"
}}
注意：type 只能是 signin（签到积分）、daily（每日刷新）、oneoff（新用户一次性赠送）、forever（永久免费）、promo（限时活动）、trial（限时试用）之一。
没有发现新内容时，new_deals 和 updates 返回空数组。"""


def extract_json(text: str) -> dict:
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        value = json.loads(text)
        if isinstance(value, dict):
            return value
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        value = json.loads(text[start : end + 1])
        if isinstance(value, dict):
            return value
    raise ValueError("模型输出不是合法 JSON")


def clean_text(value: object, limit: int = 600) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def make_id(raw: object, platform: str, product: str, existing: set[str]) -> str:
    candidate = clean_text(raw, 80).lower()
    candidate = re.sub(r"[^a-z0-9-]+", "-", candidate).strip("-")
    if len(candidate) < 3:
        digest = hashlib.md5(f"{platform}|{product}".encode("utf-8")).hexdigest()[:8]
        candidate = f"ai-{digest}"
    base = candidate
    suffix = 2
    while candidate in existing:
        candidate = f"{base}-{suffix}"
        suffix += 1
    return candidate


def apply_result(data: dict, result: dict, dry_run: bool) -> tuple[int, int, list[str]]:
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d")
    deals = data.setdefault("deals", [])
    existing_ids = {str(d.get("id", "")) for d in deals}
    existing_keys = {
        (str(d.get("platform", "")).lower(), str(d.get("product", "")).lower())
        for d in deals
    }
    notes = [clean_text(result.get("notes"), 500)] if result.get("notes") else []

    added = 0
    for raw in result.get("new_deals") or []:
        if added >= MAX_NEW_DEALS or not isinstance(raw, dict):
            break
        platform = clean_text(raw.get("platform"), 60)
        product = clean_text(raw.get("product"), 80)
        benefit = clean_text(raw.get("benefit"), 120)
        detail = clean_text(raw.get("detail"), 600)
        url = clean_text(raw.get("url"), 400)
        evidence = clean_text(raw.get("evidence"), 400)
        kind = clean_text(raw.get("type"), 20).lower()
        if not platform or not product or not benefit or not detail or not evidence:
            continue
        if kind not in ALLOWED_TYPES or not is_safe_url(url):
            continue
        if (platform.lower(), product.lower()) in existing_keys:
            continue
        new_id = make_id(raw.get("id"), platform, product, existing_ids)
        tags = [clean_text(t, 20) for t in (raw.get("tags") or []) if clean_text(t, 20)][:4]
        deal = {
            "id": new_id,
            "platform": platform,
            "product": product,
            "type": kind,
            "benefit": benefit,
            "detail": detail,
            "validity": clean_text(raw.get("validity"), 80) or "以官方页面为准",
            "condition": clean_text(raw.get("condition"), 120) or "以官方页面为准",
            "url": url,
            "source": "AI 自动检索（待复核）",
            "verified_at": today,
            "needs_review": True,
            "tags": tags or ["AI检索"],
        }
        log(f"新增：{platform} · {product} — {benefit}")
        notes.append(f"新增 {platform}：{benefit}（依据：{evidence}）")
        deals.append(deal)
        existing_ids.add(new_id)
        existing_keys.add((platform.lower(), product.lower()))
        added += 1

    updated = 0
    by_id = {str(d.get("id")): d for d in deals}
    for raw in result.get("updates") or []:
        if updated >= MAX_UPDATES or not isinstance(raw, dict):
            break
        deal_id = clean_text(raw.get("id"), 80)
        deal = by_id.get(deal_id)
        fields = raw.get("fields")
        if not deal or not isinstance(fields, dict):
            continue
        changed_fields = []
        for field, value in fields.items():
            if field not in ALLOWED_UPDATE_FIELDS:
                continue
            text = clean_text(value, 600 if field == "detail" else 300)
            if not text or text == str(deal.get(field, "")):
                continue
            if field == "url" and not is_safe_url(text):
                continue
            deal[field] = text
            changed_fields.append(field)
        if not changed_fields:
            continue
        deal["verified_at"] = today
        deal["needs_review"] = True
        deal["source"] = "AI 自动更新（待复核）"
        evidence = clean_text(raw.get("evidence"), 300)
        updated += 1
        log(f"更新：{deal.get('platform')} · {deal.get('product')}（{', '.join(changed_fields)}）")
        notes.append(f"更新 {deal_id}：{'/'.join(changed_fields)}（依据：{evidence or '模型检索'}）")

    meta = data.setdefault("meta", {})
    meta["updated_at"] = today
    if added or updated:
        meta["version"] = int(meta.get("version", 1)) + 1
    if not dry_run:
        DEALS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if not added and not updated:
        log("没有新增或更新")

    if notes and not dry_run:
        CHANGE_DIR.mkdir(parents=True, exist_ok=True)
        report_file = CHANGE_DIR / f"{today}.md"
        now = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%H:%M")
        block = [f"", f"## AI 检索 {now}", ""]
        block.append(f"- 新增：{added}　更新：{updated}")
        for note in notes[:12]:
            block.append(f"- {note}")
        existing = report_file.read_text(encoding="utf-8", errors="replace") if report_file.exists() else ""
        header = "" if existing else f"# 巡检报告 {today}\n"
        report_file.write_text(existing + header + "\n".join(block) + "\n", encoding="utf-8")
    return added, updated, notes


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    base, key, model = llm_config()
    if not key:
        log("未配置 LLM_API_KEY，跳过 AI 检索")
        return 0

    data = json.loads(DEALS_FILE.read_text(encoding="utf-8"))
    deals = data.get("deals", [])
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d")
    log(f"模型 {model} @ {base}，现有 {len(deals)} 条")

    messages: list[dict] = [
        {"role": "system", "content": build_system_prompt(deals, today)},
        {
            "role": "user",
            "content": (
                f"请开始今天的检索（{today}）。先抓取今日有变化的官方源或官方活动/定价页面，"
                "再搜索中文和英文平台是否出现新的免费 Token/积分活动（含海外免费层、免费 credits），"
                "或已有活动是否发生变化，最后输出 JSON。"
            ),
        },
    ]
    tools = Tools()
    tool_calls_total = 0

    try:
        for _ in range(MAX_TOOL_ROUNDS):
            message = call_llm(messages, tools=TOOLS_SCHEMA, max_completion_tokens=2048)
            tool_calls = message.get("tool_calls") or []
            assistant_msg: dict = {"role": "assistant", "content": message.get("content") or ""}
            if tool_calls:
                assistant_msg["tool_calls"] = tool_calls
            messages.append(assistant_msg)
            if not tool_calls:
                break
            for call in tool_calls:
                fn = (call.get("function") or {})
                name = fn.get("name", "")
                raw_args = fn.get("arguments") or "{}"
                try:
                    args_obj = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except json.JSONDecodeError:
                    args_obj = {}
                if tool_calls_total >= MAX_TOOL_CALLS:
                    payload = {"error": "工具调用预算已用完，请直接输出最终 JSON"}
                elif name == "web_search":
                    payload = tools.web_search(args_obj.get("query", ""))
                elif name == "fetch_page":
                    payload = tools.fetch_page(args_obj.get("url", ""))
                else:
                    payload = {"error": f"未知工具 {name}"}
                tool_calls_total += 1
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.get("id", ""),
                        "content": json.dumps(payload, ensure_ascii=False),
                    }
                )
            if tool_calls_total >= MAX_TOOL_CALLS:
                break

        messages.append(
            {
                "role": "user",
                "content": "现在停止调用工具。请只输出最终 JSON（new_deals、updates、notes），不要输出其他文字。",
            }
        )
        final_message = call_llm(
            messages,
            response_format={"type": "json_object"},
            max_completion_tokens=4096,
        )
        content = final_message.get("content") or ""
        if not content.strip():
            raise ValueError("模型返回空内容")
        result = extract_json(content)
    except Exception as exc:  # noqa: BLE001 - AI 步骤失败不应阻断站点构建
        log(f"调用失败，跳过本次 AI 更新：{type(exc).__name__}: {exc}")
        return 0

    log(f"模型输出：{len(result.get('new_deals') or [])} 个新增，{len(result.get('updates') or [])} 个更新")
    if args.dry_run:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    added, updated, _ = apply_result(data, result, dry_run=False)
    log(f"完成：新增 {added} 条，更新 {updated} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
