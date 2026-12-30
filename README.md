# 免费 Token 情报站

国内外大模型免费额度 / 签到积分 / 限时活动集合，每日自动更新并发布：

- 站点：https://reximj.github.io/free-token-watch/
- Markdown 清单：https://reximj.github.io/free-token-watch/data/deals.md

## 每天怎么更新

`.github/workflows/daily.yml` 每天北京时间 09:00（UTC 01:00）自动运行：

1. `scripts/check.py`：抓取 `sources.json` 里的官方源页面（国内 + 海外平台），与上次快照比对，写入 `data/changes/`。
2. `scripts/ai_update.py`：调用 `LLM_API_KEY` 对应的 OpenAI 兼容模型（默认 `https://api-maas.teleai.com.cn/v1` 的 `Xing4.1-Preview`），中英文搜索并抓取官方页面，发现新的免费活动或权益变化；新条目和改动均标记「待复核」。未配置 `LLM_API_KEY` 时自动跳过。
3. `scripts/build.py`：由 `data/deals.json` 生成 `index.html` 与 `data/deals.md`。
4. 自动提交数据变更并发布到 GitHub Pages。

也可以在 Actions 页手动点 **Run workflow** 立即跑一次。

## 数据维护

- 条目数据：`data/deals.json`（确认过的条目把 `needs_review` 改为 `false`）
- 监控源：`sources.json`
- 页面模板：`scripts/template.html`

本地运行：

```bash
python scripts/check.py
python scripts/ai_update.py   # 需要设置环境变量 LLM_API_KEY
python scripts/build.py
```
