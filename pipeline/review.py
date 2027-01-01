#!/usr/bin/env python3
"""任务③ 云端版：审核 → 发布到 GitHub Pages 固定网址 → 追加日报 → 发邮件。

审核 = 确定性硬规则（DEMO 横幅/免责声明/许可白名单/署名/价格/第一人称/电话/图片文件）
     + Gemini 多模态看图（逐张照片 + 截图）
     + 照片问题允许自动换图修复一次（拿不准就扣下）。
发布 = 只把 review_status=通过 的站推到公开仓库 gh-pages 分支（审核页链接用固定 PAGES_URL，永不变）。
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "site-builder"))
import build as build_mod  # noqa: E402
import gemini  # noqa: E402
import leads  # noqa: E402
import mailer  # noqa: E402
import build_sites as bs  # noqa: E402

JST = timezone(timedelta(hours=9))
DATA_DIR = Path(os.environ.get("DATA_DIR", "data")).resolve()
LEADS_DIR = Path(os.environ.get("LEADS_DIR", str(DATA_DIR / "restaurant-leads"))).resolve()
BUILDER_DATA = Path(os.environ.get("BUILDER_DATA", str(DATA_DIR / "site-builder"))).resolve()
STATE_DIR = DATA_DIR / "pipeline-state"
PAGES_URL = os.environ.get("PAGES_URL", "https://hiddenriverxxx-cyber.github.io/resto-demo-queue/").strip().rstrip("/") + "/"
GH_REPO = os.environ.get("GH_REPO", "").strip()
GH_TOKEN = os.environ.get("GH_TOKEN", "").strip()

SITE_COLS = ["slug", "商家名称", "等级", "总分", "城市", "业态", "首选联系渠道", "首选联系链接", "电话", "demo_path", "demo_url", "built_at", "review_status", "notes"]

REQUIRED_MARKERS = [
    ('data-type="place"', "缺少 place 页面标记 data-type=place"),
    ('<meta name="robots" content="noindex,nofollow">', "缺少 robots noindex"),
    ('class="demo-bar"', "缺少顶部 DEMO 横幅"),
    ("Unofficial design mock-up", "DEMO 横幅文案缺失"),
    ("not the real website of", "DEMO 横幅未声明非本店官网"),
    ("Demo preview — not the official website.", "页脚免责声明缺失"),
    ("not affiliated with, endorsed by, or authorised by the restaurant", "页脚不隶属声明缺失"),
    ("Photo credits.", "缺少 Photo credits 署名区块"),
    ("not photos of this restaurant", "缺少示意图声明"),
]

REVIEW_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "photos": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
            "label": {"type": "STRING"}, "ok": {"type": "BOOLEAN"},
            "issues": {"type": "ARRAY", "items": {"type": "STRING"}}, "desc": {"type": "STRING"}},
            "required": ["label", "ok", "issues", "desc"]}},
        "screenshot": {"type": "OBJECT", "properties": {
            "demo_banner_visible": {"type": "BOOLEAN"}, "layout_ok": {"type": "BOOLEAN"},
            "issues": {"type": "ARRAY", "items": {"type": "STRING"}}, "notes": {"type": "STRING"}},
            "required": ["demo_banner_visible", "layout_ok", "issues"]},
        "verdict": {"type": "STRING", "enum": ["pass", "fail", "unsure"]},
        "summary": {"type": "STRING"},
    },
    "required": ["photos", "screenshot", "verdict", "summary"],
}

REVIEW_PROMPT = """你在审核一个餐厅 Demo 网站（独立设计概念页，不是餐厅官方网站）。图片按以下顺序提供：
{img_list}

请严格审核：

A. 每张图库照片（label 为 photo*.jpg / photo*.webp 等）是否适合作为「示意食物/饮品图」：
   - 不合格（ok=false 并在 issues 写明）：
     * 出现别家餐厅的招牌、门面、店名、可读品牌 logo、杯身/包装上的可读品牌文字；
     * 门店外观/街景/建筑外立面、活动现场、人群；
     * 清晰可辨的人脸（主角是人的照片）；
     * 水印、文字叠加、明显拼贴；
     * 与餐饮无关（汽车、风景、宠物等）或与业态明显不符（例如咖啡店放披萨）。
   - 合格：画面主体是食物/饮品/食材特写；摆在桌上、有虚化背景、有餐具杯盘都可以；只要没有可读品牌文字、没有可辨认人脸、没有别家招牌/门面/街景，就 ok=true，issues=[]。
   - 拿不准也算不合格（写清疑点）。
   - 对每个 photo 标签都要输出一条记录：label 用文件名（如 "photo0.jpg"）。

B. 截图（overview.jpg / page.jpg）：
   - demo_banner_visible：页面顶部是否清晰可见 DEMO 横幅；
   - layout_ok：是否有文字重叠/溢出/被截断、图片破损或大片空白、明显错位；
   - issues 列出具体问题。

C. verdict：只有「所有照片 ok、screenshot 横幅可见且版面正常、没有任何 issues」才填 "pass"；有任何问题填 "fail"；无法判断填 "unsure"（同样按不通过处理）。

summary 用中文一句话总结。只输出 JSON。"""


def now_jst():
    return datetime.now(JST)


def strip_tags(s):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s or "")).strip()


def visible_text(html):
    h = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html or "", flags=re.S | re.I)
    return strip_tags(h)


def sanitize_msg(s):
    if GH_TOKEN and s:
        s = s.replace(GH_TOKEN, "***")
    return s


def deterministic_checks(slug, site_dir, cfg, master_row):
    """返回 (text_issues, photo_issues, photo_files)。text_issues 非空 → 直接扣下；photo_issues → 可尝试换图修复。"""
    text_issues, photo_issues = [], []
    html_path = site_dir / "index.html"
    if not html_path.exists():
        return ["缺少 index.html"], [], []
    html = html_path.read_text(encoding="utf-8")
    for marker, msg in REQUIRED_MARKERS:
        if marker not in html:
            text_issues.append(msg)
    if html.count("Sample · ") < 3:
        text_issues.append("菜单占位不足 3 条（Sample ·）")
    text = visible_text(html)
    if re.search(r"\$\s?\d", text) or re.search(r"[$€£]\s?\d", text):
        text_issues.append("页面出现价格金额（疑似编造价格）")
    if re.search(r"\bopen (7 days|daily|every day)\b", text, re.I):
        text_issues.append("页面出现未核实营业时间声明")
    for m in re.finditer(r'<p class="story-p">(.*?)</p>', html, re.S):
        p = strip_tags(m.group(1))
        if build_mod.FIRST_PERSON_RE.search(p):
            text_issues.append(f"about 段落出现第一人称：{p[:40]}")
            break
    for m in re.finditer(r'href="tel:([^"]+)"', html):
        d = leads.digits(m.group(1))
        md = leads.digits((master_row or {}).get("电话", ""))
        if not md or d[-10:] != md[-10:]:
            text_issues.append("页面电话与已核实数据不一致")
            break

    assets = site_dir / "assets"
    credits_path = site_dir / "credits.json"
    credits = json.loads(credits_path.read_text(encoding="utf-8")) if credits_path.exists() else {}
    photo_files = sorted([p for p in assets.glob("photo*.*") if p.is_file()], key=lambda p: p.name) if assets.exists() else []
    if len(photo_files) < 3:
        photo_issues.append(f"可用照片仅 {len(photo_files)} 张（少于 3 张）")
    for pf in photo_files:
        if pf.stat().st_size < 15000:
            photo_issues.append(f"{pf.name} 文件过小（疑似损坏）")
        c = credits.get(pf.name)
        if not c:
            photo_issues.append(f"{pf.name} 缺少署名记录")
            continue
        if not bs.license_ok(c.get("license")):
            photo_issues.append(f"{pf.name} 许可不允许：{c.get('license')}")
        if bs.needs_attribution(c.get("license")) and not bs.creator_ok(c.get("creator")):
            photo_issues.append(f"{pf.name} 需要署名但作者不明")
        if not str(c.get("source") or "").startswith("http"):
            photo_issues.append(f"{pf.name} 缺少来源链接")
        if not str(c.get("title") or "").strip():
            photo_issues.append(f"{pf.name} 缺少图片标题")
    for src in re.findall(r'<img[^>]+src="([^"]+)"', html):
        if src.startswith("http"):
            continue
        p = site_dir / src
        if not p.exists() or p.stat().st_size < 15000:
            photo_issues.append(f"页面引用的图片缺失或过小：{src}")
    return text_issues, photo_issues, photo_files


def collect_vision_images(site_dir, look_dir, photo_files):
    imgs = []
    if look_dir and look_dir.exists():
        # 只发 overview.jpg（桌面+手机+320 三合一截图）；整页长图 page.jpg 体积大、拖慢审核，不发
        p = look_dir / "overview.jpg"
        if p.exists() and 5000 < p.stat().st_size < 4_500_000:
            imgs.append(("overview.jpg", p.read_bytes(), "image/jpeg"))
    for pf in photo_files[:5]:
        if pf.stat().st_size > 4_500_000:
            continue
        mime = "image/png" if pf.suffix.lower() == ".png" else "image/webp" if pf.suffix.lower() == ".webp" else "image/jpeg"
        imgs.append((pf.name, pf.read_bytes(), mime))
    return imgs


def vision_check(slug, site_dir, look_dir, photo_files, log=print):
    imgs = collect_vision_images(site_dir, look_dir, photo_files)
    if not imgs:
        return {"verdict": "unsure", "summary": "没有可审核的图片", "photos": [], "screenshot": {"demo_banner_visible": False, "layout_ok": False, "issues": ["无图片"]}}, []
    has_shot = any(label == "overview.jpg" for label, _, _ in imgs)
    img_list = "\n".join(f"图片{i + 1}: {label}" + ("（截图）" if label == "overview.jpg" else "") for i, (label, _, _) in enumerate(imgs))
    prompt = REVIEW_PROMPT.format(img_list=img_list)
    if not has_shot:
        prompt += "\n\n注意：本次没有提供页面截图（只有图库照片）。screenshot 字段请填 demo_banner_visible=true、layout_ok=true、issues=[]（截图自检已跳过，由代码硬规则校验），verdict 只根据照片判定。"
    try:
        res = gemini.generate_json(prompt, REVIEW_SCHEMA, images=[(b, m) for _, b, m in imgs], max_tokens=4096, temperature=0.1, tag=f"review-{slug}")
    except Exception as e:  # noqa: BLE001
        log(f"  [vision] {slug} 调用失败：{type(e).__name__}: {e}")
        return {"verdict": "unsure", "summary": f"Gemini 看图失败：{e}", "photos": [], "screenshot": {"demo_banner_visible": False, "layout_ok": False, "issues": ["vision error"]}}, imgs
    res["_has_screenshot"] = has_shot
    return res, imgs


def vision_pass(v):
    if not isinstance(v, dict):
        return False
    if v.get("verdict") != "pass":
        return False
    ss = v.get("screenshot") or {}
    if v.get("_has_screenshot", True):
        if not ss.get("demo_banner_visible") or not ss.get("layout_ok") or ss.get("issues"):
            return False
    for p in v.get("photos") or []:
        if not p.get("ok") or p.get("issues"):
            return False
    return True


def vision_summary(v, imgs):
    """提取失败原因（中文短句列表）与问题照片标签。"""
    reasons, bad_labels = [], []
    if not isinstance(v, dict):
        return ["无审核结果"], []
    ss = v.get("screenshot") or {}
    if v.get("_has_screenshot", True):
        if not ss.get("demo_banner_visible"):
            reasons.append("截图看不到 DEMO 横幅")
        if not ss.get("layout_ok"):
            reasons.append("版面异常：" + "；".join(ss.get("issues") or ["layout"]))
        elif ss.get("issues"):
            reasons.append("截图问题：" + "；".join(ss["issues"]))
    for p in v.get("photos") or []:
        if not p.get("ok") or p.get("issues"):
            label = p.get("label") or ""
            bad_labels.append(label)
            reasons.append(f"{label}：" + "；".join(p.get("issues") or ["疑似不合格"]))
    if v.get("verdict") != "pass" and not reasons:
        reasons.append(v.get("summary") or f"verdict={v.get('verdict')}")
    return reasons[:8], bad_labels


def run_look(slug, log=print):
    return build_mod.run_look(slug, log=log)


def run_build_sites(only_slugs, log=print):
    env = dict(os.environ)
    env["BUILDER_DATA"] = str(BUILDER_DATA)
    env["LEADS_DIR"] = str(LEADS_DIR)
    env["TEMPLATE_DIR"] = str(HERE / "site-builder" / "templates")
    cmd = [sys.executable, str(HERE / "site-builder" / "build_sites.py"), "--base-url", PAGES_URL]
    if only_slugs:
        cmd += ["--only", ",".join(only_slugs), "--rebuild"]
    r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=900)
    log((r.stdout or "")[-1200:])
    if r.returncode != 0:
        log((r.stderr or "")[-800:])
    return r.returncode == 0


def repair_photos(slug, cfg, bad_labels, content_all, content_path, log=print):
    """删掉问题照片与署名，换成通用食物检索词，重建一次。返回是否做了修改。"""
    site_dir = BUILDER_DATA / "dist" / "sites" / slug
    assets = site_dir / "assets"
    credits_path = site_dir / "credits.json"
    credits = json.loads(credits_path.read_text(encoding="utf-8")) if credits_path.exists() else {}
    fb = build_mod.fallback_queries(cfg.get("name", "") + " " + cfg.get("eyebrow", "") + " " + cfg.get("pitch", ""))
    qs = list(cfg.get("photo_queries") or [])
    changed = False
    for label in bad_labels:
        m = re.match(r"photo(\d+)\.", label or "")
        if not m:
            continue
        i = int(m.group(1))
        for p in list(assets.glob(f"photo{i}.*")):
            p.unlink()
        for k in list(credits):
            if re.match(rf"photo{i}\.", k):
                credits.pop(k, None)
        repl = next((q for q in fb if q not in qs), fb[i % len(fb)])
        while len(qs) <= i:
            qs.append(repl)
        qs[i] = repl
        changed = True
    if not changed:
        return False
    credits_path.write_text(json.dumps(credits, ensure_ascii=False, indent=2), encoding="utf-8")
    cfg["photo_queries"] = qs[:5]
    content_all["leads"][slug] = cfg
    content_path.write_text(json.dumps(content_all, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    log(f"  [repair] {slug}: 换图 {bad_labels} → queries={qs[:5]}")
    run_build_sites([slug], log=log)
    return True


def review_one(slug, row, cfg, master_by_name, content_all, content_path, today_s, log=print):
    """返回 {"status": "通过"|"扣下", "issues": [...], "repaired": bool, "vision": summary}"""
    site_dir = BUILDER_DATA / "dist" / "sites" / slug
    look_dir = BUILDER_DATA / ".taste-skill" / "look" / f"{slug}-qa"
    master_row = master_by_name.get(cfg.get("match", ""), {})
    repaired = False
    issues = []

    text_issues, photo_issues, photo_files = deterministic_checks(slug, site_dir, cfg, master_row)
    if text_issues:
        return {"status": "扣下", "issues": ["硬规则：" + x for x in text_issues], "repaired": False}

    if photo_issues:
        # 照片/署名硬规则问题：能定位到具体照片的修一次；其余（如照片总数<3）也尝试用通用词补抓
        bad = [m.group(0) for x in photo_issues for m in [re.search(r"photo\d+\.\w+", x)] if m]
        if not bad:
            # 少于 3 张：把空位换通用词
            bad = []
            assets = site_dir / "assets"
            have = {int(m.group(1)) for p in assets.glob("photo*.*") if (m := re.match(r"photo(\d+)\.", p.name))}
            cfg2 = dict(cfg)
            fb = build_mod.fallback_queries(cfg.get("name", "") + " " + cfg.get("eyebrow", ""))
            qs = list(cfg.get("photo_queries") or [])
            changed = False
            for i in range(5):
                if i not in have and (qs[i] if i < len(qs) else None) != fb[i % len(fb)]:
                    while len(qs) <= i:
                        qs.append(fb[i % len(fb)])
                    qs[i] = fb[i % len(fb)]
                    changed = True
            if changed:
                cfg["photo_queries"] = qs[:5]
                content_all["leads"][slug] = cfg
                content_path.write_text(json.dumps(content_all, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                log(f"  [repair] {slug}: 照片不足，换通用词补抓 {qs[:5]}")
                run_build_sites([slug], log=log)
                repaired = True
        else:
            repaired = repair_photos(slug, cfg, bad, content_all, content_path, log=log)
        if repaired:
            text_issues, photo_issues, photo_files = deterministic_checks(slug, site_dir, cfg, master_row)
            if text_issues:
                return {"status": "扣下", "issues": ["硬规则：" + x for x in text_issues], "repaired": True}
        if photo_issues:
            return {"status": "扣下", "issues": ["照片/署名：" + x for x in photo_issues[:6]], "repaired": repaired}

    # 截图缓存不存在（例如历史站点）→ 现场补跑一次 look.mjs；起不来就跳过截图项
    if not (look_dir / "overview.jpg").exists():
        run_look(slug, log=log)

    # Gemini 看图
    v, imgs = vision_check(slug, site_dir, look_dir, photo_files, log=log)
    if vision_pass(v):
        return {"status": "通过", "issues": [], "repaired": repaired, "vision": v.get("summary", "")}
    reasons, bad_labels = vision_summary(v, imgs)
    log(f"  [vision] {slug} 未通过：{reasons}")
    # 照片问题允许修一次
    if bad_labels and not repaired:
        ok_repair = repair_photos(slug, cfg, bad_labels, content_all, content_path, log=log)
        if ok_repair:
            repaired = True
            run_look(slug, log=log)
            text_issues, photo_issues, photo_files = deterministic_checks(slug, site_dir, cfg, master_row)
            if text_issues or photo_issues:
                return {"status": "扣下", "issues": ["修后硬规则：" + x for x in (text_issues + photo_issues)[:5]], "repaired": True}
            v2, _ = vision_check(slug, site_dir, look_dir, photo_files, log=log)
            if vision_pass(v2):
                return {"status": "通过", "issues": [], "repaired": True, "vision": v2.get("summary", "")}
            reasons2, _ = vision_summary(v2, imgs)
            return {"status": "扣下", "issues": ["换图后仍不通过：" + x for x in reasons2[:6]], "repaired": True}
    return {"status": "扣下", "issues": reasons[:8], "repaired": repaired, "vision": v.get("summary", "") if isinstance(v, dict) else ""}


def push_gh_pages(publish_dir, approved, today_s, log=print):
    if not GH_TOKEN or not GH_REPO:
        return {"ok": False, "error": "GH_TOKEN / GH_REPO 未设置，无法推送 gh-pages"}
    url = f"https://x-access-token:{GH_TOKEN}@github.com/{GH_REPO}.git"
    tmp = Path(tempfile.mkdtemp(prefix="ghp-"))
    try:
        r = subprocess.run(["git", "clone", "--branch", "gh-pages", "--depth", "1", url, str(tmp / "repo")], capture_output=True, text=True, timeout=180)
        if r.returncode != 0:
            return {"ok": False, "error": sanitize_msg((r.stderr or r.stdout)[-400:])}
        rd = tmp / "repo"
        for p in list(rd.iterdir()):
            if p.name == ".git":
                continue
            if p.is_dir():
                shutil.rmtree(p)
            else:
                p.unlink()
        shutil.copy2(publish_dir / "index.html", rd / "index.html")
        shutil.copytree(publish_dir / "sites", rd / "sites", dirs_exist_ok=True)
        (rd / ".nojekyll").write_text("", encoding="utf-8")

        def git(*args):
            return subprocess.run(["git", "-C", str(rd), "-c", "user.name=cloud-pipeline", "-c", "user.email=actions@users.noreply.github.com", *args],
                                  capture_output=True, text=True, timeout=180)

        git("add", "-A")
        st = git("status", "--porcelain")
        if not (st.stdout or "").strip():
            return {"ok": True, "changed": False, "sites": approved}
        c = git("commit", "-m", f"publish: approved demos {today_s} ({len(approved)} sites)")
        if c.returncode != 0:
            return {"ok": False, "error": sanitize_msg((c.stderr or c.stdout)[-400:])}
        p = git("push", "origin", "gh-pages")
        if p.returncode != 0:
            # 远端有新提交：rebase 后再推一次
            git("pull", "--rebase", "origin", "gh-pages")
            p = git("push", "origin", "gh-pages")
        if p.returncode != 0:
            return {"ok": False, "error": sanitize_msg((p.stderr or p.stdout)[-400:])}
        return {"ok": True, "changed": True, "sites": approved}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def build_publish_dir(approved_rows, content_path, today_s):
    """生成发布目录：hub（只含通过站点，绝对 PAGES_URL 链接）+ 各通过站点的 dist 内容。"""
    pub = Path(tempfile.mkdtemp(prefix="pub-"))
    state = {r["slug"]: r for r in approved_rows}
    old_dist, old_content = bs.DIST, bs.CONTENT_PATH
    try:
        bs.DIST = pub
        bs.CONTENT_PATH = content_path
        bs.build_hub(state, PAGES_URL, today_s)
    finally:
        bs.DIST, bs.CONTENT_PATH = old_dist, old_content
    # 清掉 build_hub 顺带写的 handoff/manifest（公开 Pages 只放 index.html + sites）
    for f in ("handoff.txt", "manifest.json"):
        p = pub / f
        if p.exists():
            p.unlink()
    (pub / "sites").mkdir(exist_ok=True)
    for r in approved_rows:
        src = BUILDER_DATA / "dist" / "sites" / r["slug"]
        if src.exists():
            shutil.copytree(src, pub / "sites" / r["slug"], dirs_exist_ok=True)
    # 访问统计：给每个已发布 demo 注入 GoatCounter（模板已含时不重复注入）
    snippet = '<script data-goatcounter="https://johanna.goatcounter.com/count" async src="//gc.zgo.at/count.js"></script>'
    for page in (pub / "sites").glob("*/index.html"):
        html = page.read_text(encoding="utf-8", errors="ignore")
        if "goatcounter" not in html and "</body>" in html:
            page.write_text(html.replace("</body>", snippet + "\n</body>", 1), encoding="utf-8")
    return pub


def append_daily_report(today_s, published, held_today, log=print):
    rep = LEADS_DIR / "daily_reports" / f"{today_s}.md"
    if not rep.exists():
        rep.parent.mkdir(parents=True, exist_ok=True)
        rep.write_text(f"# 洛杉矶/橙县新开业餐厅线索日报 · {today_s}\n\n> 今日筛选阶段未产出日报（仅审核阶段运行）。\n", encoding="utf-8")
    txt = rep.read_text(encoding="utf-8")
    has_section = "## 今日 Demo 站" in txt
    # 同一天重复运行 review（例如手动补跑发布）且本次没有新通过/新扣下 → 保留已有段落，避免把今天的结果覆盖成「无」
    if has_section and not published and not held_today:
        return
    if has_section:
        txt = txt.split("## 今日 Demo 站")[0].rstrip() + "\n"
    lines = ["", "---", "", "## 今日 Demo 站", ""]
    if published:
        lines.append(f"审核通过并已上线 GitHub Pages 固定审核页（{len(published)} 家）：")
        lines.append("")
        for i, r in enumerate(published, 1):
            lines.append(f"{i}. **{r['商家名称']}** — {PAGES_URL}sites/{r['slug']}/index.html")
    else:
        lines.append("今日无新上线 Demo 站。")
    lines.append("")
    lines.append(f"审核页 URL：{PAGES_URL}")
    lines.append("")
    if held_today:
        lines.append("扣下的店和原因：")
        for h in held_today:
            lines.append(f"- **{h['name']}**：{'；'.join(h['issues'][:4])}")
    else:
        lines.append("扣下的店和原因：无（0 家）。")
    lines.append("")
    rep.write_text(txt.rstrip() + "\n" + "\n".join(lines) + "\n", encoding="utf-8")


def send_report_email(today_s, master, published, held_today, review_rows, leads_sum, log=print):
    new_master = [r for r in master if r.get("今日新增") == "是"]
    new_contactable = [r for r in new_master if r.get("首选联系渠道") not in ("无", "", "未确认")]
    lines = [f"【餐厅 Demo 流水线日报】{today_s}", "", "固定审核页（Muse 读这个，网址永远不变）：", PAGES_URL, ""]
    lines.append(f"一、今日上线 Demo（自动审核通过 {len(published)} 家）")
    if published:
        for r in published:
            lines.append(f"- {r['商家名称']}（{r['城市']}）：{PAGES_URL}sites/{r['slug']}/index.html")
    else:
        lines.append("- 无")
    lines.append("")
    lines.append(f"二、扣下待处理（{len(held_today)} 家）")
    if held_today:
        for h in held_today:
            lines.append(f"- {h['name']}：{'；'.join(h['issues'][:4])}")
    else:
        lines.append("- 无")
    lines.append("")
    lines.append("三、今日线索筛选")
    lines.append(f"- 新进主表 {len(new_master)} 家（A {sum(1 for r in new_master if r['等级'] == 'A')} / B {sum(1 for r in new_master if r['等级'] == 'B')} / C {sum(1 for r in new_master if r['等级'] == 'C')}），其中有可用联系渠道 {len(new_contactable)} 家")
    if leads_sum:
        lines.append(f"- 新增待核查 watchlist {leads_sum.get('new_watch', 0)} 家；新增排除 {leads_sum.get('new_excl', 0)} 条；更新已有 {leads_sum.get('updated', 0)} 家")
    lines.append(f"- 主表累计 {len(master)} 家；今日新增：" + ("、".join(f"{r['商家名称']}({r['等级']}{r['总分']})" for r in new_master) if new_master else "无"))
    top = [r for r in master if r.get("名单分区") == "餐厅优先" and r.get("跟进状态") == "未联系"]
    top.sort(key=lambda r: int(r.get("总分") or 0), reverse=True)
    lines.append("- 主表高分待跟进前 5：" + "、".join(f"{r['商家名称']}({r['等级']}{r['总分']})" for r in top[:5]))
    lines.append("")
    lines.append("四、说明")
    lines.append("- 所有 Demo 页均有顶部 DEMO 横幅、页脚免责声明、逐张 CC 图片署名；图片与文案经代码硬规则 + Gemini 看图审核，拿不准的已扣下。")
    lines.append("- 如要退回某个 Demo：在私有仓库 resto-leads-data 的 site-builder/sites.csv 把该行 review_status 改成「退回」，下次运行会自动从审核页下线。")
    lines.append("- 本邮件由 GitHub Actions 云端自动发送，无需打开笔记本。")
    text = "\n".join(lines)
    html_items = "".join(f'<li><b>{r["商家名称"]}</b>（{r["城市"]}）— <a href="{PAGES_URL}sites/{r["slug"]}/index.html">{PAGES_URL}sites/{r["slug"]}/index.html</a></li>' for r in published) or "<li>无</li>"
    held_html = "".join(f"<li><b>{h['name']}</b>：{'；'.join(h['issues'][:4])}</li>" for h in held_today) or "<li>无</li>"
    html = f"""<div style="font-family:-apple-system,'PingFang SC','Microsoft YaHei',sans-serif;line-height:1.7;color:#222">
<h2 style="margin:0 0 4px">餐厅 Demo 流水线日报 · {today_s}</h2>
<p>固定审核页（Muse 读这个，网址永远不变）：<br><a href="{PAGES_URL}"><b>{PAGES_URL}</b></a></p>
<h3>一、今日上线 Demo（{len(published)} 家）</h3><ul>{html_items}</ul>
<h3>二、扣下待处理（{len(held_today)} 家）</h3><ul>{held_html}</ul>
<h3>三、今日线索筛选</h3>
<p>新进主表 <b>{len(new_master)}</b> 家（可联系 {len(new_contactable)} 家）· 新增待核查 {leads_sum.get('new_watch', 0) if leads_sum else '—'} · 新增排除 {leads_sum.get('new_excl', 0) if leads_sum else '—'} · 主表累计 {len(master)} 家</p>
<p>高分待跟进：{("、".join(f"{r['商家名称']}({r['等级']}{r['总分']})" for r in top[:5]) or "—")}</p>
<p style="color:#777;font-size:12px">所有 Demo 页均有顶部 DEMO 横幅、页脚免责声明与逐张 CC 图片署名。如要退回某站：把私有仓库 site-builder/sites.csv 的 review_status 改为「退回」，下次运行自动下线。本邮件由 GitHub Actions 云端自动发送。</p>
</div>"""
    subj = f"【餐厅 Demo 流水线】{today_s} 日报 · 上线 {len(published)} / 扣下 {len(held_today)} / 新线索 {len(new_master)}"
    return mailer.send_email(os.environ.get("TO_EMAIL") or os.environ.get("GMAIL_ADDRESS", ""), subj, text, html=html)


def main():
    today_s = now_jst().strftime("%Y-%m-%d")
    print(f"=== review run {today_s} {now_jst().strftime('%H:%M JST')} ===")
    master = leads.load_csv(LEADS_DIR / "master.csv", leads.MASTER_COLS)
    master_by_name = {r["商家名称"]: r for r in master}
    sites = leads.load_csv(BUILDER_DATA / "sites.csv", SITE_COLS)
    content_path = BUILDER_DATA / "content.json"
    content_all = json.loads(content_path.read_text(encoding="utf-8"))
    content = content_all.get("leads", {})
    held_path = BUILDER_DATA / "qa" / "held.json"
    held = {}
    if held_path.exists():
        try:
            held = json.loads(held_path.read_text(encoding="utf-8")) or {}
        except Exception:
            held = {}
    if not isinstance(held, dict):
        held = {}

    pending = [r for r in sites if (r.get("review_status") or "待审核") in ("待审核", "")]
    print(f"[review] 待审核 {len(pending)} 家：" + "、".join(r["slug"] for r in pending))
    held_today, passed_today = [], []
    for row in pending:
        slug = row["slug"]
        cfg = content.get(slug)
        if not cfg:
            row["review_status"] = "扣下"
            row["notes"] = "content.json 缺少该店配置"
            held[slug] = {"date": today_s, "name": row.get("商家名称", slug), "reason": "content.json 缺少配置", "issues": ["content.json 缺少配置"]}
            held_today.append({"slug": slug, "name": row.get("商家名称", slug), "issues": ["content.json 缺少配置"]})
            continue
        print(f"[review] {slug} ...", flush=True)
        t0 = time.time()
        try:
            res = review_one(slug, row, cfg, master_by_name, content_all, content_path, today_s)
        except Exception as e:  # noqa: BLE001
            res = {"status": "扣下", "issues": [f"审核异常：{type(e).__name__}: {e}"], "repaired": False}
        row["review_status"] = res["status"]
        note = f"自动审核{res['status']} {today_s}" + ("（换图修复 1 次）" if res.get("repaired") else "")
        if res["status"] == "通过":
            row["notes"] = note
            held.pop(slug, None)
            passed_today.append({"slug": slug, "name": row.get("商家名称", slug)})
            print(f"  [ok] {slug} 通过（{time.time() - t0:.0f}s）{str(res.get('vision', ''))[:60]}", flush=True)
        else:
            reason = "；".join(res["issues"][:4])
            row["notes"] = f"{note}：{reason}"[:240]
            held[slug] = {"date": today_s, "name": row.get("商家名称", slug), "reason": reason[:200], "issues": res["issues"][:6]}
            held_today.append({"slug": slug, "name": row.get("商家名称", slug), "issues": res["issues"]})
            print(f"  [hold] {slug} 扣下（{time.time() - t0:.0f}s）：{reason}", flush=True)
        # 每审完一家立即落盘，避免超时丢失进度
        leads.save_csv(BUILDER_DATA / "sites.csv", SITE_COLS, sites)
        (BUILDER_DATA / "qa").mkdir(parents=True, exist_ok=True)
        held_path.write_text(json.dumps(held, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    leads.save_csv(BUILDER_DATA / "sites.csv", SITE_COLS, sites)
    (BUILDER_DATA / "qa").mkdir(parents=True, exist_ok=True)
    held_path.write_text(json.dumps(held, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # 发布：所有 review_status=通过 且有 index.html 的站
    approved = [r for r in sites if r.get("review_status") == "通过" and (BUILDER_DATA / "dist" / "sites" / r["slug"] / "index.html").exists()]
    print(f"[publish] 通过集合 {len(approved)} 家：" + "、".join(r["slug"] for r in approved))
    pub_result = {"ok": False, "error": "未执行"}
    pub_dir = None
    try:
        pub_dir = build_publish_dir(approved, content_path, today_s)
        pub_result = push_gh_pages(pub_dir, [r["slug"] for r in approved], today_s)
        print(f"[publish] {pub_result}")
    except Exception as e:  # noqa: BLE001
        pub_result = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        print(f"[publish] 异常：{pub_result['error']}")
    finally:
        if pub_dir and pub_dir.exists():
            shutil.rmtree(pub_dir, ignore_errors=True)

    # 今日扣下：本次新扣下的 + 今天早先运行已记录在 held.json 里的（补跑时不丢）
    held_for_report = list(held_today)
    seen_held = {h["slug"] for h in held_for_report}
    for k, v in held.items():
        if isinstance(v, dict) and v.get("date") == today_s and k not in seen_held:
            held_for_report.append({"slug": k, "name": v.get("name", k), "issues": v.get("issues") or [v.get("reason", "")]})

    # 今日通过：本次新通过的 + 今天早先运行记录（review_last.json）里的
    last_path = STATE_DIR / "review_last.json"
    prev_passed, prev_held = [], []
    if last_path.exists():
        try:
            lj0 = json.loads(last_path.read_text(encoding="utf-8"))
            if lj0.get("date") == today_s:
                prev_passed = lj0.get("passed_today") or []
                prev_held = lj0.get("held_today") or []
        except Exception:
            pass
    passed_for_report = list(passed_today)
    seen_passed = {p["slug"] for p in passed_for_report}
    for p in prev_passed:
        if p.get("slug") not in seen_passed:
            passed_for_report.append(p)
            seen_passed.add(p.get("slug"))
    seen_held = {h["slug"] for h in held_for_report}
    for h in prev_held:
        if h.get("slug") not in seen_held:
            held_for_report.append(h)
            seen_held.add(h.get("slug"))

    # 追加日报「今日 Demo 站」
    passed_slugs = {p["slug"] for p in passed_for_report}
    published_rows = [r for r in approved if r["slug"] in passed_slugs]
    append_daily_report(today_s, published_rows, held_for_report)

    # 邮件
    leads_sum = None
    lp = STATE_DIR / "leads_last.json"
    if lp.exists():
        try:
            lj = json.loads(lp.read_text(encoding="utf-8"))
            if lj.get("date") == today_s:
                leads_sum = lj
        except Exception:
            pass
    email_res = ""
    try:
        email_res = send_report_email(today_s, master, published_rows if passed_for_report else approved, held_for_report, [r for r in sites], leads_sum)
    except Exception as e:  # noqa: BLE001
        email_res = f"ERROR: {type(e).__name__}: {e}"
    print(f"[email] {email_res}")

    review_state = {"date": today_s, "generated_at": now_jst().isoformat(timespec="seconds"), "pending": len(pending),
                    "passed_today": passed_for_report, "held_today": held_for_report, "published_total": len(approved),
                    "publish": pub_result, "email": email_res}
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / "review_last.json").write_text(json.dumps(review_state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    run_state = {"date": today_s, "leads": leads_sum, "review": review_state}
    (STATE_DIR / f"run-{today_s}.json").write_text(json.dumps(run_state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if email_res.startswith("ERROR"):
        return 1
    if not pub_result.get("ok"):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
