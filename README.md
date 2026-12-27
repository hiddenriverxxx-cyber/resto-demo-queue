# resto-demo-queue（云端流水线）

全自动餐厅 Demo 流水线，跑在 GitHub Actions 上（公开仓库 = 免费不限分钟 + 免费 GitHub Pages），预算 0。
每天 07:30 JST 自动跑一次；笔记本合上也会跑，你只需要看邮件和审核页。

- **固定审核页（Muse 用，网址永不变）**：https://hiddenriverxxx-cyber.github.io/resto-demo-queue/
- **私有数据仓库**：`hiddenriverxxx-cyber/resto-leads-data`（master.csv、watchlist、日报、content.json、sites.csv、qa、dist 图片与署名等全部数据；公开仓库不放任何名单/数据）
- **大模型**：Gemini 免费层（默认自动选 `gemini-3.5-flash-lite` 一类轻量模型，可写 `GEMINI_MODEL` 覆盖）
- **发信**：Gmail 应用专用密码（SMTP 465 SSL，587 STARTTLS 回退）

## 每天自动做什么

| 阶段 | 脚本 | 做什么 |
|---|---|---|
| ① leads | `pipeline/leads.py` | 抓 9 个公开来源（Eater / The Infatuation / Enjoy OC / OCGrub / L.A. TACO / Greer's OC / California New Openings / OC Register 等，遵守 robots）→ Gemini 抽取新店 → 去重 → 官网/联系渠道核查 → 100 分制打分 → 写 `master.csv` / `watchlist.csv` / `excluded_log.csv` / `sources_status.csv` / `daily_reports/<日期>.md` / `master.xlsx` |
| ② build | `pipeline/build.py` | 从主表选（餐厅优先 · A/B 级 · 未联系 · 未建站）最多 3 家 → Gemini 写英文文案（程序硬清洗：无价格/无营业时间/无第一人称/菜单 3 条 Sample 占位/检索词必须是通用食物词）→ `build_sites.py` 抓 CC 授权图并渲染 → `look.mjs` 无头 Chrome 截图自检 |
| ③ review | `pipeline/review.py` | 硬规则（DEMO 横幅、免责声明、robots noindex、CC 署名、电话一致、图片文件存在、无价格/无第一人称…）+ Gemini 看图（逐张照片 + 截图）→ 照片不合格自动换图修 1 次 → 通过/扣下写回 `sites.csv` → 只把「通过」的站推到 `gh-pages`（审核页 + 各站）→ 追加日报 → 发邮件日报 |

规则细节（评分、排除、照片标准、扣下原因）都在私有仓库的 `daily_reports/`、`site-builder/sites.csv` 的 `notes`、`site-builder/qa/held.json` 里。

## 手动触发 / 运维

仓库 Actions → **Cloud Pipeline** → **Run workflow**：

- `stage = all`：三阶段全跑（等同于定时任务）
- `stage = leads` / `build` / `review`：只跑某一段
- `stage = ping`：只自检 Gemini + Gmail + 数据仓库读写
- `build_limit`：本次建站家数上限（默认 3）

**退回某个 Demo**：在私有仓库 `resto-leads-data` 的 `site-builder/sites.csv` 里把该行 `review_status` 改成 `退回`，下次 review 阶段会自动把它从审核页下线。
**重新审核某站**：把 `review_status` 改回 `待审核`（若想连图一起重抓，把该行删掉再触发 build）。

## Secrets（Settings → Secrets and variables → Actions）

| 名称 | 用途 |
|---|---|
| `GEMINI_API_KEY` | Gemini API Key（免费层） |
| `GMAIL_ADDRESS` | 发信 Gmail 地址 |
| `GMAIL_APP_PASSWORD` | Gmail 16 位应用专用密码（4+4+4+4，空格会自动去掉） |
| `TO_EMAIL` | 收日报邮箱（留空则发给自己） |
| `DATA_REPO_TOKEN` | 读写私有数据仓库 `resto-leads-data` 的 PAT（Fine-grained，Contents: Read and write） |

说明：`gh-pages` 推送用 GitHub 自带的 `github.token`（workflow 里已设 `permissions: contents: write`），不需要额外 PAT。
公开仓库的 Actions 日志对所有人可见，所以脚本不打印完整线索名单，也不打印邮箱、密码、令牌；密钥在日志里自动打码 `***`（审核阶段只打印站点 slug 与结论）。

## 目录

```
.github/workflows/cloud-pipeline.yml   # 定时 + 手动触发
pipeline/gemini.py                     # Gemini 调用（JSON schema、多图、重试、模型自动发现）
pipeline/mailer.py                     # Gmail SMTP 发信
pipeline/sources.py                    # 11 个来源抓取器（含 robots 检查）
pipeline/leads.py                      # ① 找店筛选 + 评分 + 报表
pipeline/build.py                      # ② 建站文案 + 抓图 + 截图
pipeline/review.py                     # ③ 审核 + 发布 gh-pages + 日报 + 邮件
pipeline/site-builder/                 # 站点渲染器 + 模板（restaurant.html）
pipeline/look/                         # look.mjs 无头截图自检（taste-skill，MIT，见 LICENSE-taste-skill.txt）
pipeline/cloud_ping.py                 # 自检脚本
```

## 已知限制（如实记录）

- 定时任务是 GitHub 免费 cron，高峰时可能延迟 5–20 分钟；不是精确到分的闹钟。
- Gemini 免费层有每分钟/每天请求上限，偶尔 429/503 会自动退避重试；Google Search grounding 免费额度为 0，已不使用。
- `news.google.com`、`whatnow.la` 的 robots.txt 禁止抓取，已跳过并在 `sources_status.csv` 记录，不绕过。
- 自动审核拿不准就扣下（宁缺勿滥）；扣下的站会写进邮件和 `sites.csv` 的 `notes`，人工看过后可改回 `待审核`。
- 只生成 Demo 与审核页，**不会联系任何商家**。
