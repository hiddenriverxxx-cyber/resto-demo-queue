#!/usr/bin/env python3
"""新店 Demo 站自动生成器。

输入:
  - restaurant-leads/master.csv        (上游筛选结果, 只读)
  - content.json                       (每家店的英文文案 / 配色 / 图片检索词)
输出:
  - dist/sites/<slug>/index.html       (单页 demo 站)
  - dist/index.html                    (审核队列页 = Muse 读取的同步页)
  - dist/handoff.txt                   (给 Muse 的纯文本同步包)
  - dist/manifest.json                 (机器可读清单)
  - sites.csv                          (建站状态表, 唯一事实源)

用法:
  python3 build_sites.py                 # 构建 content.json 里尚未建站的店
  python3 build_sites.py --limit 3
  python3 build_sites.py --only pho-haus,mieve --rebuild
  python3 build_sites.py --base-url https://xxx  # 把绝对 URL 写进审核页
"""
import argparse
import csv
import html
import json
import os
import re
import string
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
# 云端：数据（content.json / sites.csv / dist）放在私有数据仓库，代码与模板留在公开仓库
BUILDER_DATA = Path(os.environ.get("BUILDER_DATA", str(BASE))).resolve()
TEMPLATE_DIR = Path(os.environ.get("TEMPLATE_DIR", str(BASE / "templates"))).resolve()
LEADS_DIR = Path(os.environ.get("LEADS_DIR", str(BUILDER_DATA.parent / "restaurant-leads"))).resolve()
DIST = BUILDER_DATA / "dist"
SITES_DIR = DIST / "sites"
CONTENT_PATH = BUILDER_DATA / "content.json"
STATE_PATH = BUILDER_DATA / "sites.csv"
JST = timezone(timedelta(hours=9))
UA = "Mozilla/5.0 (compatible; demo-site-builder/0.1; +https://example.invalid)"
STATE_COLS = ["slug", "商家名称", "等级", "总分", "城市", "业态", "首选联系渠道", "首选联系链接", "电话", "demo_path", "demo_url", "built_at", "review_status", "notes"]


def now_jst():
    return datetime.now(JST)


def http_get(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(), (r.headers.get("Content-Type") or "")


def strip_html(s):
    return re.sub(r"<[^>]+>", "", s or "").strip()


OPENVERSE_LICENSES = {"cc0": "CC0", "pdm": "Public Domain Mark", "by": "CC BY", "by-sa": "CC BY-SA"}


def clean_title(t, fallback=""):
    """Wikimedia 的 ObjectName 常混入 'title QS:...' 之类的标签垃圾：截断并压平空白。"""
    t = strip_html(t or "")
    for marker in ("title QS:", "label QS:", "QS:"):
        i = t.find(marker)
        if i > 0:
            t = t[:i]
    t = re.sub(r"\s+", " ", t).strip(" -–—:|,")
    return t[:110] or fallback


def _norm(s):
    s = unicodedata.normalize("NFKD", (s or "").lower())
    return "".join(c for c in s if not unicodedata.combining(c))


def license_ok(lic):
    """只接受允许商用 + 修改的许可：CC0 / 公有领域 / CC BY / CC BY-SA；NC、ND、GFDL 等一律拒绝。"""
    s = _norm(lic).strip().replace("_", "-")
    if not s:
        return False
    words = re.findall(r"[a-z]+", s)
    if "nc" in words or "nd" in words or "-nc" in s or "-nd" in s:
        return False
    return s.startswith(("cc0", "cc by", "cc-by", "public domain", "pdm", "pd-", "pd "))


def needs_attribution(lic):
    s = _norm(lic)
    return not (s.startswith("cc0") or "public domain" in s or s.startswith("pdm"))


def license_url_of(credit):
    u = (credit.get("license_url") or "").strip()
    if u.startswith("http"):
        return u
    lic = _norm(credit.get("license") or "")
    ver = (credit.get("license_version") or "").strip()
    if not ver:
        m = re.search(r"(\d\.\d)", lic)
        ver = m.group(1) if m else ""
    if lic.startswith("cc0"):
        return "https://creativecommons.org/publicdomain/zero/1.0/"
    if "public domain" in lic or lic.startswith("pdm"):
        return "https://creativecommons.org/publicdomain/mark/1.0/"
    m = re.match(r"cc[ -]by([ -]sa)?", lic)
    if m:
        kind = "by-sa" if m.group(1) else "by"
        return f"https://creativecommons.org/licenses/{kind}/{ver}/" if ver else f"https://creativecommons.org/licenses/{kind}/"
    return ""


def source_name_of(credit):
    sn = (credit.get("source_name") or "").strip()
    if sn:
        return sn
    src = credit.get("source") or ""
    for host, name in (("commons.wikimedia.org", "Wikimedia Commons"), ("flickr.com", "Flickr"), ("rawpixel.com", "Rawpixel"),
                       ("stocksnap.io", "StockSnap"), ("wordpress.org/photos", "WordPress Photo Directory"), ("openverse.org", "Openverse")):
        if host in src:
            return name
    return urllib.parse.urlparse(src).netloc if src.startswith("http") else ""


def relevant(title, query):
    """标题与检索词至少共享一个实词（去重音、前 5 个字符做粗略词干），挡掉完全不相关的图（如油画、别家门店）。
    3 个字母的短词（pho、tea、pie…）要求整词命中，避免误配。"""
    stop = {"the", "and", "for", "with", "from", "this", "that", "photo", "image", "view", "closeup", "shot", "pic"}
    qs = [w for w in re.findall(r"[a-z]+", _norm(query)) if len(w) >= 3 and w not in stop]
    if not qs:
        return True
    nt = _norm(title)
    toks = set(re.findall(r"[a-z]+", nt))
    for w in qs:
        if len(w) <= 3:
            if w in toks:
                return True
        elif w[:5] in nt:
            return True
    return False


# 标题里出现这些词 = 大概率是「别家门店 / 街景 / 活动现场」，不适合放在 demo 里
VENUE_RE = re.compile(
    r"\b(interior|exterior|storefront|store front|shop front|shopfront|facade|façade|entrance|station|railway|"
    r"airport|hotel|museum|mall|campus|university|street|avenue|boulevard|road|square|plaza|market|festival|"
    r"parade|cathedral|church|temple|bridge|park|terrace|patio|dining room|display case|price tag|menu board|"
    r"signage|view towards|view of|view on|panorama|aerial|skyline|booth|trade show|conference)\b",
    re.I,
)
NAMED_RE = re.compile(r"\b(?:at|from|inside|in|of|near|outside|towards|@)\s+([A-Z][A-Za-z'’&.-]{2,})")
NAMED_ALLOW = {"the", "a", "an", "this", "that", "unsplash", "pexels", "pixabay"}
POSSESSIVE_RE = re.compile(r"\b[A-Z][a-z]{2,}['’]s\b")


def risky_title(title):
    """挡掉别家门店/街景/活动现场类图片（如 'Café Picnic at Pasila railway station'、'Hog's Breath Cafe'）。"""
    t = clean_title(title)
    if VENUE_RE.search(t):
        return True
    if POSSESSIVE_RE.search(t):
        return True
    for m in NAMED_RE.finditer(t):
        if m.group(1).lower() not in NAMED_ALLOW:
            return True
    return False


def creator_ok(c):
    """有作者名（且不是 Unknown / Anonymous）才允许需要署名的许可。"""
    s = re.sub(r"\s+", " ", (c or "").strip())
    return bool(s) and not s.lower().startswith(("unknown", "anonymous", "n/a"))


def clean_creator(c, limit=60):
    s = re.sub(r"\s+", " ", (c or "").strip())
    if not creator_ok(s):
        return ""
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"


def _get_json(url, tries=4, base_sleep=3.0, timeout=25):
    """带退避重试的 JSON 请求：Wikimedia 会偶发 cirrussearch-too-busy，Openverse 会 429。"""
    last = None
    for attempt in range(tries):
        try:
            raw, _ = http_get(url, timeout=timeout)
            data = json.loads(raw)
            if isinstance(data, dict) and data.get("error") and "code" in data["error"]:
                last = RuntimeError(f"{data['error'].get('code')}: {data['error'].get('info', '')[:80]}")
            else:
                return data
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(base_sleep * (attempt + 1))
    raise RuntimeError(f"request failed after {tries} tries: {last}")


def _search_openverse(query):
    params = {"q": query, "page_size": 20, "license_type": "commercial,modification"}
    url = "https://api.openverse.org/v1/images/?" + urllib.parse.urlencode(params)
    raw = _get_json(url, tries=4, base_sleep=4.0, timeout=20)
    out = []
    for r in (raw.get("results") or []):
        lic_code = (r.get("license") or "").lower()
        out.append({
            "image": r.get("url"), "title": clean_title(r.get("title") or "Untitled"),
            "creator": r.get("creator") or "Unknown",
            "license": OPENVERSE_LICENSES.get(lic_code, lic_code.upper()),
            "license_version": r.get("license_version") or "",
            "license_url": r.get("license_url") or "",
            "source": r.get("foreign_landing_url") or "",
            "source_name": "Openverse",
            "width": r.get("width") or 0, "height": r.get("height") or 0,
        })
    return out


def _search_wikimedia(query):
    params = {
        "action": "query", "format": "json", "generator": "search",
        "gsrsearch": f"filetype:bitmap {query}", "gsrnamespace": "6", "gsrlimit": "14",
        "prop": "imageinfo", "iiprop": "url|extmetadata|size", "iiurlwidth": "1600",
    }
    url = "https://commons.wikimedia.org/w/api.php?" + urllib.parse.urlencode(params)
    try:
        data = _get_json(url, tries=4, base_sleep=4.0, timeout=25)
    except Exception as e:  # noqa: BLE001
        print(f"  [photo] wikimedia error for {query!r}: {e}")
        data = {}
    pages = data.get("query", {}).get("pages") or {}
    out = []
    for p in sorted(pages.values(), key=lambda x: x.get("index", 99)):
        ii = (p.get("imageinfo") or [{}])[0]
        em = ii.get("extmetadata") or {}
        out.append({
            "image": ii.get("thumburl") or ii.get("url"),
            "title": clean_title(em.get("ObjectName", {}).get("value") or p.get("title", "").removeprefix("File:")),
            "creator": strip_html(em.get("Artist", {}).get("value")) or "Unknown",
            "license": strip_html(em.get("LicenseShortName", {}).get("value")),
            "license_version": "",
            "license_url": strip_html(em.get("LicenseUrl", {}).get("value")),
            "source": ii.get("descriptionurl") or "",
            "source_name": "Wikimedia Commons",
            "width": ii.get("width") or 0, "height": ii.get("height") or 0,
        })
    return out


def fetch_photo(query, site_dir, idx, credits):
    for ext in (".jpg", ".jpeg", ".png", ".webp"):
        p = site_dir / f"photo{idx}{ext}"
        if p.exists() and p.stat().st_size > 15000:
            return p.name, credits.get(p.name, {})
    candidates = []
    for fn in (_search_wikimedia, _search_openverse):
        try:
            candidates = fn(query)
        except Exception as e:  # noqa: BLE001
            print(f"  [photo] {fn.__name__} failed for {query!r}: {e}")
            candidates = []
        if candidates:
            break
    # 优先横图、大图
    candidates = sorted(candidates, key=lambda r: (0 if (r["width"] or 0) > (r["height"] or 0) else 1, -(r["width"] or 0)))
    for r in candidates[:12]:
        if r["width"] and r["width"] < 1000:
            continue
        if not license_ok(r.get("license")):
            print(f"  [photo] skip {r.get('title', '')[:40]!r}: license not allowed ({r.get('license')!r})")
            continue
        if needs_attribution(r.get("license")) and not creator_ok(r.get("creator")):
            print(f"  [photo] skip {r.get('title', '')[:40]!r}: attribution required but author unknown")
            continue
        if not relevant(r.get("title") or "", query):
            print(f"  [photo] skip {r.get('title', '')[:40]!r}: title unrelated to {query!r}")
            continue
        if risky_title(r.get("title") or ""):
            print(f"  [photo] skip {r.get('title', '')[:40]!r}: looks like another venue / street / event")
            continue
        u = r["image"]
        if not u:
            continue
        try:
            blob, ctype = http_get(u, timeout=30)
        except Exception:  # noqa: BLE001
            continue
        if len(blob) < 20000:
            continue
        is_jpg = blob[:3] == b"\xff\xd8\xff"
        is_png = blob[:8] == b"\x89PNG\r\n\x1a\n"
        is_webp = blob[:4] == b"RIFF" and blob[8:12] == b"WEBP"
        if not (is_jpg or is_png or is_webp or ctype.startswith("image/")):
            continue
        ext = ".png" if is_png else ".webp" if is_webp else ".jpg"
        name = f"photo{idx}{ext}"
        (site_dir / name).write_bytes(blob)
        credit = {"title": r["title"], "creator": r["creator"], "license": r["license"],
                  "license_version": r.get("license_version", ""), "license_url": r.get("license_url", ""),
                  "source": r["source"], "source_name": r.get("source_name", "")}
        credits[name] = credit
        return name, credit
    print(f"  [photo] no usable result for {query!r}; slot left empty")
    return None, {}


def esc(s):
    return html.escape(str(s or ""), quote=True)


def load_master():
    path = LEADS_DIR / "master.csv"
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def load_state():
    if not STATE_PATH.exists():
        return {}
    with open(STATE_PATH, encoding="utf-8-sig", newline="") as f:
        return {r["slug"]: r for r in csv.DictReader(f)}


def save_state(state):
    with open(STATE_PATH, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=STATE_COLS)
        w.writeheader()
        for row in state.values():
            w.writerow({k: row.get(k, "") for k in STATE_COLS})


def credit_short_html(c):
    """页面图注用：Title by Author (CC BY-SA 4.0 → 链接到许可页)"""
    if not c:
        return ""
    title = esc(clean_title(c.get("title") or "Untitled"))
    creator = clean_creator(c.get("creator"))
    lic = " ".join(x for x in [c.get("license", ""), c.get("license_version", "")] if x).strip()
    out = title + (f" by {esc(creator)}" if creator else "")
    if lic:
        lu = license_url_of(c)
        out += f' (<a href="{esc(lu)}" target="_blank" rel="license noopener">{esc(lic)}</a>)' if lu else f" ({esc(lic)})"
    return out


def credits_block(names, credits):
    """页脚完整署名：标题(链接到来源页) by 作者 — 许可(链接到许可页) (来源平台)"""
    items = []
    for i in range(5):
        nm = names[i] if i < len(names) else None
        if not nm:
            continue
        c = credits.get(nm) or {}
        if not c:
            continue
        title = esc(clean_title(c.get("title") or "Untitled"))
        src = c.get("source") or ""
        title_html = f'<a href="{esc(src)}" target="_blank" rel="noopener">{title}</a>' if src.startswith("http") else title
        creator = clean_creator(c.get("creator"))
        by = f" by {esc(creator)}" if creator else ""
        lic = " ".join(x for x in [c.get("license", ""), c.get("license_version", "")] if x).strip()
        lu = license_url_of(c)
        lic_html = f'<a href="{esc(lu)}" target="_blank" rel="license noopener">{esc(lic)}</a>' if (lic and lu) else esc(lic)
        sn = source_name_of(c)
        tail = f" — {lic_html}" if lic_html else ""
        tail += f" ({esc(sn)})" if sn else ""
        items.append(f"{title_html}{by}{tail}")
    if not items:
        return ""
    lis = "".join(f"<li>{x}</li>" for x in items)
    return ('<div class="credits"><p><strong>Photo credits.</strong> Licensed stock images, resized or cropped for this layout — '
            f'not photos of the restaurant.</p><ul>{lis}</ul></div>')


def render_site(slug, cfg, master_row, sites_dir):
    site_dir = sites_dir / slug
    assets = site_dir / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    credits_path = site_dir / "credits.json"
    credits = json.loads(credits_path.read_text(encoding="utf-8")) if credits_path.exists() else {}

    queries = cfg.get("photo_queries") or ["restaurant food"]
    names = []
    for i in range(5):
        q = queries[i % len(queries)]
        name, _ = fetch_photo(q, assets, i, credits)
        names.append(name)
    credits_path.write_text(json.dumps(credits, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  [photos] {slug}: {sum(1 for n in names if n)}/5")

    # 文本字段
    ig_url = master_row.get("首选联系链接", "").strip()
    if not ig_url.startswith("http"):
        ig_url = master_row.get("官网或社交媒体链接", "").split(" ; ")[0].strip()
    if not ig_url.startswith("http"):
        ig_url = "#"
    ig_handle = "@" + ig_url.rstrip("/").split("/")[-1] if "instagram.com" in ig_url else "Instagram"
    maps_url = master_row.get("Google Maps / Yelp 链接", "").split(" ; ")[0].strip() or "#"
    phone = (cfg.get("phone") or "").strip()
    if not phone:
        raw_phone = master_row.get("电话", "")
        if raw_phone and raw_phone[0].isdigit():
            phone = raw_phone
    phone_cell = (
        f'<div class="visit-cell"><span class="label">Phone</span><p class="value"><a href="tel:{esc(phone)}">{esc(phone)}</a></p></div>'
        if phone else ""
    )
    theme = cfg["theme"]
    name = cfg["name"]

    about_html = "".join(f'<p class="story-p">{esc(p)}</p>' for p in cfg.get("about", []))
    menu_html = "".join(
        f'<article class="dish"><p class="dish-tag">{esc(m["tag"])}</p>'
        f'<div><h3>{esc(m["name"])}</h3><p class="dish-desc">{esc(m["desc"])}</p></div></article>'
        for m in cfg.get("menu", [])
    )

    def credit_of(i):
        return credits.get(names[i], {}) if names[i] else {}

    def alt_of(i):
        c = credit_of(i)
        return f'Illustrative photo: {clean_title(c.get("title") or "sample photo")} — not {name}'

    def caption_of(i):
        c = credit_of(i)
        bits = ['<span class="ill">Illustrative photo — not of this restaurant.</span>']
        if c:
            bits.append(credit_short_html(c))
        return " ".join(bits)

    hero_img_html = ""
    hero_note_html = ""
    if names[0]:
        hero_img_html = f'<img class="hero-photo" src="assets/{esc(names[0])}" alt="{esc(alt_of(0))}">'
        hero_note_html = f'<p class="photo-note">{caption_of(0)}</p>'

    gallery_parts = []
    for i in range(2, 5):
        if names[i]:
            gallery_parts.append(
                f'<figure class="shot"><img src="assets/{esc(names[i])}" alt="{esc(alt_of(i))}" loading="lazy">'
                f'<figcaption>{caption_of(i)}</figcaption></figure>'
            )
    gallery_html = "".join(gallery_parts)

    story_figure = ""
    if names[1]:
        story_figure = (
            f'<figure class="story-fig"><img src="assets/{esc(names[1])}" alt="{esc(alt_of(1))}" loading="lazy">'
            f'<figcaption>{caption_of(1)}</figcaption></figure>'
        )

    credits_html = credits_block(names, credits)

    order_extra = cfg.get("order_extra") or ""
    # A demo page must not speak as the restaurant ("Message us…") or assert unverified facts.
    raw_hours = re.sub(r"\bMessage us on Instagram\b", "Check Instagram", cfg.get("hours_line") or "")
    if not raw_hours.strip():
        raw_hours = "Hours not confirmed — check Instagram before you go"
    raw_status = (cfg.get("status_line") or "").strip()
    if not raw_status or raw_status.lower() in ("now open", "open now", "open"):
        raw_status = "Newly opened · hours unconfirmed"
    footer_status = f'{raw_status} · {master_row.get("城市", "")}'

    values = {
        "name": esc(name),
        "eyebrow": esc(cfg.get("eyebrow", "")),
        "headline": esc(cfg.get("headline") or name),
        "closing_heading": esc(cfg.get("closing_heading") or "Come by."),
        "tagline": esc(cfg.get("tagline", "")),
        "story_heading": esc(cfg.get("story_heading", "")),
        "about_html": about_html,
        "menu_html": menu_html,
        "menu_note": esc(cfg.get("menu_note", "")),
        "gallery_html": gallery_html,
        "gallery_hidden": "" if gallery_html else "hidden",
        "address": esc(master_row.get("地址", "")),
        "hours_line": esc(raw_hours),
        "status_line": esc(raw_status),
        "phone_cell": phone_cell,
        "ig_url": esc(ig_url),
        "ig_handle": esc(ig_handle),
        "maps_url": esc(maps_url),
        "hero_img_html": hero_img_html,
        "hero_note_html": hero_note_html,
        "story_figure": story_figure,
        "credits_html": credits_html,
        "order_extra": esc(order_extra),
        "footer_status": esc(footer_status),
        "bg": theme["bg"], "ink": theme["ink"], "muted": theme["muted"], "accent": theme["accent"],
        "accent_ink": theme["accent_ink"], "line": theme["line"], "card": theme["card"],
    }
    page = string.Template((TEMPLATE_DIR / "restaurant.html").read_text(encoding="utf-8")).safe_substitute(values)
    (site_dir / "index.html").write_text(page, encoding="utf-8")
    return f"sites/{slug}/index.html"


def join_url(base, path):
    if not base:
        return path
    if "?" in base:
        root, q = base.split("?", 1)
        return f"{root.rstrip('/')}/{path}?{q}"
    return f"{base.rstrip('/')}/{path}"


def build_hub(state, base_url, run_date):
    def demo_url(slug):
        return join_url(base_url, f"sites/{slug}/index.html")

    rows = list(state.values())
    hub_url = join_url(base_url, "index.html")

    lines = [f"【今日 Demo 队列】{run_date}", f"共 {len(rows)} 家新开业餐厅的 demo 站已生成，等待审核："]
    for i, r in enumerate(rows, 1):
        lines.append(f"{i}. {r['商家名称']}（{r['城市']}）— {r['业态'].split('｜')[0]} — {r['总分']}分 {r['等级']}")
        lines.append(f"   Demo: {demo_url(r['slug'])}")
        lines.append(f"   联系: {r['首选联系渠道']} {r['首选联系链接']}")
    lines.append(f"审核页: {hub_url}")
    handoff = "\n".join(lines) + "\n"
    (DIST / "handoff.txt").write_text(handoff, encoding="utf-8")

    cards = []
    for r in rows:
        cfg = json.loads(CONTENT_PATH.read_text(encoding="utf-8"))["leads"].get(r["slug"], {})
        cards.append(f"""
    <article class="card">
      <div class="card-top"><span class="score">{esc(r['等级'])} · {esc(r['总分'])}</span><span class="city">{esc(r['城市'])}</span></div>
      <h3>{esc(r['商家名称'])}</h3>
      <p class="cuisine">{esc(r['业态'])}</p>
      <p class="pitch">{esc(cfg.get('pitch', ''))}</p>
      <div class="meta"><span>联系渠道：{esc(r['首选联系渠道'])}</span><span>状态：{esc(r['review_status'])}</span></div>
      <div class="actions">
        <a class="btn primary" href="{esc(demo_url(r['slug']))}" target="_blank" rel="noopener">打开 Demo</a>
        <a class="btn" href="{esc(r['首选联系链接'])}" target="_blank" rel="noopener">联系链接</a>
      </div>
    </article>""")

    page = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>新店 Demo 队列 · {esc(run_date)}</title>
<style>
*{{box-sizing:border-box;margin:0;padding:0}}
body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;background:#f6f4ef;color:#1f1c18;line-height:1.65;padding:40px 20px 64px}}
.wrap{{max-width:920px;margin:0 auto}}
h1{{font-family:Georgia,"Songti SC",serif;font-weight:500;font-size:30px;letter-spacing:.01em;margin-bottom:6px}}
.sub{{color:#7a7268;font-size:13px;margin-bottom:28px}}
.handoff{{background:#1f1c18;color:#f6f4ef;border-radius:14px;padding:20px 22px;margin-bottom:34px}}
.handoff h2{{font-size:12px;letter-spacing:.16em;text-transform:uppercase;font-weight:600;color:#c9bfae;margin-bottom:10px}}
.handoff pre{{white-space:pre-wrap;word-break:break-word;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px;line-height:1.75}}
.grid{{display:grid;gap:16px}}
.card{{background:#fff;border:1px solid #e6e0d4;border-radius:16px;padding:22px 24px}}
.card-top{{display:flex;justify-content:space-between;font-size:12px;color:#7a7268;margin-bottom:8px}}
.score{{background:#1f1c18;color:#fff;border-radius:999px;padding:2px 10px;font-weight:600}}
h3{{font-family:Georgia,serif;font-weight:500;font-size:22px;margin-bottom:2px}}
.cuisine{{font-size:13px;color:#7a7268;margin-bottom:10px}}
.pitch{{font-size:14px;margin-bottom:14px}}
.meta{{display:flex;flex-wrap:wrap;gap:18px;font-size:12px;color:#7a7268;border-top:1px solid #eee8dc;padding-top:12px;margin-bottom:14px}}
.actions{{display:flex;gap:10px;flex-wrap:wrap}}
.btn{{display:inline-block;padding:9px 18px;border-radius:999px;font-size:13px;font-weight:600;text-decoration:none;border:1px solid #1f1c18;color:#1f1c18}}
.btn.primary{{background:#1f1c18;color:#fff}}
footer{{margin-top:34px;font-size:12px;color:#8a8176}}
</style>
</head>
<body>
<div class="wrap">
<h1>新店 Demo 队列</h1>
<div class="sub">生成于 {esc(run_date)} · 仅供内部审核 · 每个 Demo 页顶部有固定 DEMO 横幅与页脚免责声明 · 图片只用 CC0 / 公有领域 / CC BY / CC BY-SA，并逐张署名（作者 + 许可链接 + 来源）</div>
<section class="handoff">
<h2>给 Muse 的同步文本</h2>
<pre>{esc(handoff)}</pre>
</section>
<div class="grid">{''.join(cards)}
</div>
<footer>由 GitHub Actions 云端流水线自动生成 · 审核结论写 sites.csv 的 review_status：通过 / 扣下 / 退回</footer>
</div>
</body>
</html>
"""
    (DIST / "index.html").write_text(page, encoding="utf-8")
    manifest = {
        "generated_at": now_jst().isoformat(timespec="seconds"),
        "hub": hub_url,
        "handoff": handoff,
        "demos": [
            {"slug": r["slug"], "name": r["商家名称"], "city": r["城市"], "grade": r["等级"], "score": r["总分"],
             "demo_url": demo_url(r["slug"]), "contact_channel": r["首选联系渠道"], "contact_link": r["首选联系链接"]}
            for r in rows
        ],
    }
    (DIST / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return handoff


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--only", default="")
    ap.add_argument("--rebuild", action="store_true")
    ap.add_argument("--base-url", default="")
    ap.add_argument("--preview", action="store_true", help="只写到 preview/<slug>/，不改 sites.csv，不生成审核页")
    args = ap.parse_args()

    content = json.loads(CONTENT_PATH.read_text(encoding="utf-8"))["leads"]
    master = load_master()
    by_name = {r["商家名称"]: r for r in master}
    state = load_state()
    run_date = now_jst().strftime("%Y-%m-%d")

    only = [s.strip() for s in args.only.split(",") if s.strip()]
    todo = []
    for slug, cfg in content.items():
        if only and slug not in only:
            continue
        # 发布前同步可能会把未过审的站从 dist/ 删掉；这里发现磁盘上缺了 HTML 就自动补建。
        missing_on_disk = not (SITES_DIR / slug / "index.html").exists()
        if slug in state and not args.rebuild and not only and not missing_on_disk:
            continue
        row = by_name.get(cfg.get("match", ""))
        if not row:
            print(f"  [skip] {slug}: not found in master.csv ({cfg.get('match')})")
            continue
        todo.append((slug, cfg, row))
    if args.limit:
        todo = todo[: args.limit]
    if not todo:
        print("nothing to build")
    sites_dir = (BASE / "preview") if args.preview else SITES_DIR
    for slug, cfg, row in todo:
        print(f"[build] {slug} <- {cfg['name']}")
        path = render_site(slug, cfg, row, sites_dir)
        if args.preview:
            print(f"  [preview] preview/{slug}/index.html (未写 sites.csv，未生成审核页，未发布)")
            continue
        state[slug] = {
            "slug": slug,
            "商家名称": cfg["name"],
            "等级": row.get("等级", ""),
            "总分": row.get("总分", ""),
            "城市": row.get("城市", ""),
            "业态": row.get("业态", ""),
            "首选联系渠道": row.get("首选联系渠道", ""),
            "首选联系链接": row.get("首选联系链接", ""),
            "电话": row.get("电话", ""),
            "demo_path": path,
            "demo_url": join_url(args.base_url, path),
            "built_at": now_jst().strftime("%Y-%m-%d %H:%M"),
            "review_status": state.get(slug, {}).get("review_status", "待审核"),
            "notes": "",
        }
    if args.preview:
        return
    # 刷新已有行的 demo_url
    for slug, r in state.items():
        if args.base_url:
            r["demo_url"] = join_url(args.base_url, r["demo_path"])
    save_state(state)
    handoff = build_hub(state, args.base_url, run_date)
    print("\n----- handoff -----\n" + handoff)


if __name__ == "__main__":
    main()
