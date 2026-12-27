#!/usr/bin/env python3
"""公开来源抓取（纯标准库）：只抓公开合法页面，遵守 robots.txt，不绕登录/验证码/反爬。

每个抓取函数返回 (items, status)：
  items  = [raw_item, ...]  raw_item 字段见下
  status = {"来源","URL","本次状态","本次获取内容","备注"}  对应 sources_status.csv
raw_item = {"source","url","title","snippet","date","links","address_hint","ig","website","phone"}
"""
import html as htmlmod
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
JST = timezone(timedelta(hours=9))
_ROBOTS = {}
LAST_ERROR = {}


def now_jst():
    return datetime.now(JST)


def _robots_ok(url):
    try:
        p = urllib.parse.urlparse(url)
        host = f"{p.scheme}://{p.netloc}"
        if host not in _ROBOTS:
            rp = urllib.robotparser.RobotFileParser()
            rp.set_url(host + "/robots.txt")
            try:
                rp.read()
            except Exception:
                rp = None
            _ROBOTS[host] = rp
        rp = _ROBOTS[host]
        return True if rp is None else rp.can_fetch(UA, url)
    except Exception:
        return True


def http_get(url, timeout=40, max_bytes=6_000_000, check_robots=True):
    if check_robots and not _robots_ok(url):
        raise RuntimeError("robots.txt disallow")
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read(max_bytes)
        ctype = r.headers.get("Content-Type") or ""
        status = r.status
    return status, raw.decode("utf-8", "replace"), ctype


class _TextParser(HTMLParser):
    BLOCKS = {"p", "div", "h1", "h2", "h3", "h4", "h5", "li", "tr", "br", "section", "article", "header", "footer", "blockquote"}

    def __init__(self):
        super().__init__()
        self.out = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "svg", "iframe"):
            self.skip += 1
        if tag in self.BLOCKS:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg", "iframe") and self.skip:
            self.skip -= 1
        if tag in self.BLOCKS:
            self.out.append("\n")

    def handle_data(self, d):
        if not self.skip:
            self.out.append(d)


def html_to_text(s, limit=20000):
    p = _TextParser()
    try:
        p.feed(s or "")
    except Exception:
        pass
    txt = "".join(p.out)
    txt = re.sub(r"[ \t\r\f\v]+", " ", txt)
    txt = re.sub(r"\n\s*\n+", "\n", txt).strip()
    return txt[:limit]


def strip_tags(s):
    return re.sub(r"\s+", " ", htmlmod.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def _short(s, n=1200):
    s = re.sub(r"\s+", " ", s or "").strip()
    return s[:n]


def _iso_date(s):
    if not s:
        return ""
    m = re.search(r"(\d{4}-\d{2}-\d{2})", s)
    if m:
        return m.group(1)
    try:
        from email.utils import parsedate_to_datetime

        return parsedate_to_datetime(s).strftime("%Y-%m-%d")
    except Exception:
        return ""


def _link_kind(url):
    u = (url or "").lower()
    if not u.startswith("http"):
        return "other"
    if "instagram.com" in u:
        return "instagram"
    if "facebook.com" in u or "fb.me" in u:
        return "facebook"
    if any(h in u for h in ("google.com/maps", "maps.app.goo.gl", "yelp.com", "tripadvisor.")):
        return "maps"
    if any(h in u for h in ("doordash.", "ubereats.", "grubhub.", "toasttab.", "toast.app", "square.site", "square.com", "chownow.", "order.online", "slicelife.", "clover.com", "olo.com", "opentable.", "resy.com", "exploretock.com")):
        return "ordering"
    if any(h in u for h in ("tiktok.com", "twitter.com", "x.com", "linktr.ee", "youtube.com", "threads.net")):
        return "social_other"
    if any(h in u for h in ("eater.com", "theinfatuation.com", "ocgrub.com", "lataco.com", "enjoyorangecounty.com", "greersoc.com", "ocregister.com", "californianewopenings.com", "news.google.com", "whatnow")):
        return "article"
    return "website"


def _addr_from_maps(link):
    try:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(link).query)
        s = (q.get("query") or [""])[0]
        parts = [p.strip() for p in s.split(",")]
        if len(parts) >= 3:
            return ", ".join(parts[1:]).strip()
    except Exception:
        pass
    return ""


def _status(name, url, ok, got, note=""):
    return {"来源": name, "URL": url, "本次状态": "可用" if ok else "失败", "本次获取内容": got, "备注": note[:300]}


# ---------------------------------------------------------------- Eater LA maps
def eater_maps():
    name = "Eater LA — 新开业地图"
    url = "https://la.eater.com/maps/all-the-new-restaurant-openings-to-know-in-los-angeles"
    try:
        st, h, _ = http_get(url, timeout=50)
        parts = h.split('data-slug="')[1:]
        items = []
        for part in parts:
            slug = part.split('"', 1)[0].strip()
            if not slug:
                continue
            m = re.search(r"<h2[^>]*>(.*?)</h2>", part, re.S)
            if not m:
                continue
            nm = strip_tags(m.group(1))
            descs = re.findall(r'<p class="duet--article--dangerously-set-cms-markup[^"]*"[^>]*>(.*?)</p>', part, re.S)
            desc = _short(" ".join(strip_tags(d) for d in descs), 900)
            links = [htmlmod.unescape(x) for x in re.findall(r'href="([^"]+)"', part)]
            links = [("https://la.eater.com" + x if x.startswith("/") else x) for x in links]
            links = [x for x in dict.fromkeys(links) if x.startswith("http") or x.startswith("tel:")]
            venue = next((x for x in links if "la.eater.com/venue/" in x), "")
            ev_url = venue or f"{url}#{slug}"
            addr = next((_addr_from_maps(x) for x in links if "google.com/maps" in x and _addr_from_maps(x)), "")
            it = {"source": name, "url": ev_url, "title": nm, "snippet": desc, "date": "", "links": links, "address_hint": addr}
            for x in links:
                k = _link_kind(x)
                if k == "instagram" and not it.get("ig"):
                    it["ig"] = x
                elif k == "website" and not it.get("website"):
                    it["website"] = x
                elif x.startswith("tel:") and not it.get("phone"):
                    it["phone"] = x[4:]
            items.append(it)
        return items, _status(name, url, True, f"解析 {len(items)} 张卡片（data-slug 切分）", f"页面字节 {len(h)}")
    except Exception as e:  # noqa: BLE001
        return [], _status(name, url, False, f"抓取失败：{type(e).__name__}: {e}")


# ---------------------------------------------------------------- Eater LA RSS
def eater_rss():
    name = "Eater LA — 开业/预告文章"
    feeds = [
        ("https://la.eater.com/rss/index.xml", "index"),
        ("https://la.eater.com/rss/restaurant-openings/index.xml", "openings"),
        ("https://la.eater.com/rss/coming-attractions/index.xml", "coming"),
    ]
    items, errs = [], []
    for furl, tag in feeds:
        try:
            st, x, _ = http_get(furl, timeout=40)
            entries = re.findall(r"<entry>(.*?)</entry>", x, re.S)
            for e in entries[:10]:
                tm = re.search(r"<title[^>]*>(.*?)</title>", e, re.S)
                lm = re.search(r'<link[^>]+href="([^"]+)"', e)
                pm = re.search(r"<published>(.*?)</published>", e)
                cm = re.search(r"<content[^>]*>(.*?)</content>", e, re.S) or re.search(r"<summary[^>]*>(.*?)</summary>", e, re.S)
                if not (tm and lm):
                    continue
                title = strip_tags(tm.group(1).replace("<![CDATA[", "").replace("]]>", ""))
                text = _short(html_to_text(cm.group(1).replace("<![CDATA[", "").replace("]]>", ""), 4000), 1300)
                items.append({"source": name, "url": htmlmod.unescape(lm.group(1)), "title": title, "snippet": text, "date": _iso_date(pm.group(1) if pm else ""), "links": [], "address_hint": ""})
        except Exception as e:  # noqa: BLE001
            errs.append(f"{tag}: {type(e).__name__}: {e}")
    # 去重（同文章可能出现在多个 feed）
    seen, uniq = set(), []
    for it in items:
        if it["url"] in seen:
            continue
        seen.add(it["url"])
        uniq.append(it)
    ok = bool(uniq)
    return uniq, _status(name, "https://la.eater.com/rss/index.xml", ok, f"3 个 RSS 共 {len(uniq)} 篇（含正文摘要）", "; ".join(errs))


# ---------------------------------------------------------------- The Infatuation
def infatuation():
    name = "The Infatuation — 新餐厅指南"
    url = "https://www.theinfatuation.com/los-angeles/guides/new-la-restaurants-openings"
    try:
        st, h, _ = http_get(url, timeout=60)
        items, seen = [], set()
        for m in re.finditer(r'"closedStatus":"(Open|Closed|Opening Soon|Temporarily Closed)"', h):
            pos = m.start()
            start = h.rfind('"venue":{', 0, pos)
            if start < 0:
                continue
            start = h.find("{", start)
            depth, i, in_str, esc = 0, start, False, False
            while i < len(h):
                ch = h[i]
                if in_str:
                    if esc:
                        esc = False
                    elif ch == "\\":
                        esc = True
                    elif ch == '"':
                        in_str = False
                else:
                    if ch == '"':
                        in_str = True
                    elif ch == "{":
                        depth += 1
                    elif ch == "}":
                        depth -= 1
                        if depth == 0:
                            break
                i += 1
            try:
                v = json.loads(h[start : i + 1])
            except Exception:
                continue
            nm = (v.get("name") or "").strip()
            if not nm or nm.lower() in seen:
                continue
            seen.add(nm.lower())
            city = v.get("city") or ""
            addr = ", ".join(x for x in [v.get("street"), city, v.get("state") or "CA", v.get("postalCode")] if x)
            snip = f"The Infatuation 新餐厅指南收录（closedStatus={m.group(1)}）：{nm} — {addr or '地址未列出'}"
            if v.get("phone"):
                snip += f"；电话 {v['phone']}"
            if v.get("instagram"):
                snip += f"；Instagram {v['instagram']}"
            if v.get("url"):
                snip += f"；官网/链接 {v['url']}"
            if v.get("price"):
                snip += f"；价位 {'$' * int(v['price'])}"
            it = {"source": name, "url": url, "title": nm, "snippet": _short(snip, 700), "date": "", "links": [x for x in [v.get("url"), v.get("instagram")] if x], "address_hint": addr}
            if v.get("instagram"):
                it["ig"] = v["instagram"]
            if v.get("url"):
                it["website"] = v["url"]
            if v.get("phone"):
                it["phone"] = v["phone"]
            it["_closed"] = m.group(1)
            items.append(it)
        return items, _status(name, url, True, f"内嵌 JSON：{len(items)} 家（closedStatus=Open 等）", "按 venue 对象花括号配对解析")
    except Exception as e:  # noqa: BLE001
        return [], _status(name, url, False, f"抓取失败：{type(e).__name__}: {e}")


# ---------------------------------------------------------------- Enjoy Orange County
def enjoy_oc():
    name = "Enjoy Orange County — New Restaurants"
    url = "https://enjoyorangecounty.com/best-new-restaurants"
    try:
        st, h, _ = http_get(url, timeout=50)
        # 按标题顺序切块：h2 月份/分区，h3 店名 – 城市
        toks = list(re.finditer(r"<(h2|h3)[^>]*>(.*?)</\1>", h, re.S))
        items = []
        section = ""
        for idx, m in enumerate(toks):
            tag, txt = m.group(1), strip_tags(m.group(2))
            if tag == "h2":
                section = txt
                continue
            if " – " not in txt and " - " not in txt:
                continue
            if not (section.lower().startswith("new orange county restaurants") or "opening soon" in section.lower()):
                continue
            end = toks[idx + 1].start() if idx + 1 < len(toks) else min(len(h), m.end() + 4000)
            body = html_to_text(h[m.end() : end], 1200)
            opening = "coming" if "opening soon" in section.lower() else "opened"
            snip = f"Enjoy Orange County（{section}）：{txt}。{body}"
            items.append({"source": name, "url": url, "title": txt, "snippet": _short(snip, 900), "date": "", "links": [], "address_hint": "", "_section": opening})
        return items, _status(name, url, True, f"解析 {len(items)} 家（按 h2 月份/h3 店名）", "含 New Orange County Restaurants 与 Opening Soon 两区")
    except Exception as e:  # noqa: BLE001
        return [], _status(name, url, False, f"抓取失败：{type(e).__name__}: {e}")


# ---------------------------------------------------------------- OCGrub
def ocgrub():
    name = "OCGrub"
    base = "https://ocgrub.com"
    url = "https://ocgrub.com/news/articles.js"
    try:
        st, js, _ = http_get(url, timeout=30)
        arts = []
        for m in re.finditer(r"\{([^{}]*)\}", js):
            blk = m.group(1)
            fields = {}
            for fm in re.finditer(r'(\w+):\s*"((?:[^"\\]|\\.)*)"', blk):
                try:
                    fields[fm.group(1)] = json.loads('"' + fm.group(2) + '"')
                except Exception:
                    fields[fm.group(1)] = fm.group(2)
            if fields.get("slug") and fields.get("title"):
                arts.append(fields)
        items = []
        for a in arts[:10]:
            link = f"{base}/news/{a['slug']}"
            text, date = "", ""
            try:
                st2, page, _ = http_get(link, timeout=25)
                text = _short(html_to_text(page, 6000), 1600)
                dm = re.search(r'"datePublished"\s*:\s*"([^"]+)"', page) or re.search(r"<time[^>]+datetime=\"([^\"]+)\"", page)
                date = _iso_date(dm.group(1) if dm else "")
            except Exception:
                pass
            snip = f"OCGrub：{a.get('title', '')}（{a.get('meta', '')}）— {a.get('excerpt', '')} {text}"
            items.append({"source": name, "url": link, "title": a.get("title", ""), "snippet": _short(snip, 1200), "date": date, "links": [], "address_hint": ""})
        return items, _status(name, url, True, f"articles.js 解析 {len(arts)} 篇，抓取前 {len(items)} 篇正文", f"共 {len(arts)} 篇")
    except Exception as e:  # noqa: BLE001
        return [], _status(name, url, False, f"抓取失败：{type(e).__name__}: {e}")


# ---------------------------------------------------------------- RSS 通用（L.A. TACO / Google News）
def _rss_items(xml_text, source_name, limit=12):
    items = []
    for raw in re.findall(r"<item>(.*?)</item>", xml_text, re.S)[:limit]:
        tm = re.search(r"<title>(.*?)</title>", raw, re.S)
        lm = re.search(r"<link>(.*?)</link>", raw, re.S)
        dm = re.search(r"<pubDate>(.*?)</pubDate>", raw, re.S)
        desc = re.search(r"<description>(.*?)</description>", raw, re.S)
        srcm = re.search(r'<source url="([^"]+)">(.*?)</source>', raw, re.S)
        if not (tm and lm):
            continue
        title = strip_tags(tm.group(1).replace("<![CDATA[", "").replace("]]>", ""))
        link = lm.group(1).replace("<![CDATA[", "").replace("]]>", "").strip()
        snippet = strip_tags((desc.group(1) if desc else "").replace("<![CDATA[", "").replace("]]>", ""))
        if srcm:
            snippet = f"{title} — 来源：{strip_tags(srcm.group(2))}（{srcm.group(1)}）"
        items.append({"source": source_name, "url": link, "title": title, "snippet": _short(snippet, 400), "date": _iso_date(dm.group(1) if dm else ""), "links": [], "address_hint": ""})
    return items


def lataco():
    name = "L.A. TACO"
    url = "https://lataco.com/feed"
    try:
        st, x, _ = http_get(url, timeout=30)
        items = _rss_items(x, name, limit=12)
        return items, _status(name, url, True, f"RSS {len(items)} 条（标题/导语）", "正文多在会员墙后，仅用标题与导语")
    except Exception as e:  # noqa: BLE001
        return [], _status(name, url, False, f"抓取失败：{type(e).__name__}: {e}")


GNEWS_QUERIES = [
    "new restaurant opening Los Angeles when:14d",
    "new restaurant opening Orange County when:14d",
    '"now open" restaurant Los Angeles when:14d',
    "restaurant coming soon Los Angeles when:14d",
    "restaurant opening Orange County California when:14d",
    "new cafe bakery opening Los Angeles when:14d",
]
OPEN_WORDS = ("open", "opens", "opening", "opened", "now open", "coming soon", "debut", "debuts", "launch", "launches", "arrives", "arriving", "expands", "expansion", "new ")
FOOD_WORDS = ("restaurant", "cafe", "café", "coffee", "bakery", "pizzeria", "pizza", "taqueria", "taco", "bar", "eatery", "bistro", "deli", "kitchen", "grill", "diner", "noodle", "ramen", "sushi", "brunch", "food", "creamery", "churro", "bagel", "dumpling", "kebab", "bbq", "barbecue", "steak", "seafood", "wine", "brewery", "taproom", "tea ", "matcha", "juice", "sandwich", "burger", "thai", "vietnamese", "mexican", "italian", "french", "korean", "japanese", "chinese", "mediterranean", "indian")
CLOSE_WORDS = ("closes", "closing", "closed", "shuttered", "shuts", "shutting", "closure", "closing down", "last day", "lays off")


def google_news():
    name = "Google News RSS"
    url = "https://news.google.com/rss/search?q=new+restaurant+opening+Los+Angeles"
    if not _robots_ok(url):
        return [], _status(name, url, False, "遵守 robots：news.google.com/robots.txt 不允许抓取 /rss/search，已跳过", "不绕过；该来源仅作标题线索，跳过不影响其余来源")
    items, errs = [], []
    seen = set()
    for q in GNEWS_QUERIES:
        try:
            u = "https://news.google.com/rss/search?" + urllib.parse.urlencode({"q": q, "hl": "en-US", "gl": "US", "ceid": "US:en"})
            st, x, _ = http_get(u, timeout=30)
            for it in _rss_items(x, name, limit=40):
                t = it["title"].lower()
                if any(w in t for w in CLOSE_WORDS):
                    continue
                if not (any(w in t for w in OPEN_WORDS) and any(w in t for w in FOOD_WORDS)):
                    continue
                if it["title"] in seen:
                    continue
                seen.add(it["title"])
                items.append(it)
        except Exception as e:  # noqa: BLE001
            errs.append(f"{q}: {type(e).__name__}")
    items = items[:30]
    return items, _status(name, url, True, f"6 组查询过滤后 {len(items)} 条标题线索", "; ".join(errs))


# ---------------------------------------------------------------- Greer's OC Dining
def greers_oc():
    name = "Greer's OC Dining"
    url = "https://greersoc.com/index.php/goc/untitled/category/dining"
    try:
        st, h, _ = http_get(url, timeout=35)
        links = re.findall(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', h, re.S)
        cand = []
        seen = set()
        for u, t in links:
            t = strip_tags(t)
            if "greersoc.com" not in u or len(t) < 22 or u in seen or "/post-single/" not in u:
                continue
            seen.add(u)
            cand.append((u, t))
        items = []
        for u, t in cand[:10]:
            text = ""
            try:
                st2, page, _ = http_get(u, timeout=20)
                text = _short(html_to_text(page, 5000), 1200)
            except Exception:
                pass
            items.append({"source": name, "url": u, "title": t, "snippet": _short(f"Greer's OC Dining：{t}。{text}", 1200), "date": "", "links": [], "address_hint": ""})
        return items, _status(name, url, True, f"列表 {len(cand)} 篇，抓取前 {len(items)} 篇", "")
    except Exception as e:  # noqa: BLE001
        return [], _status(name, url, False, f"抓取失败：{type(e).__name__}: {e}")


# ---------------------------------------------------------------- California New Openings（免费层）
def california_new_openings():
    name = "California New Openings"
    urls = ["https://californianewopenings.com/los-angeles", "https://californianewopenings.com/orange-county"]
    items, errs = [], []
    for u in urls:
        try:
            st, h, _ = http_get(u, timeout=40)
            txt = html_to_text(h, 14000)
            city = "Los Angeles" if u.endswith("los-angeles") else "Orange County"
            items.append({"source": name, "url": u, "title": f"California New Openings — {city}", "snippet": txt, "date": now_jst().strftime("%Y-%m-%d"), "links": [], "address_hint": ""})
        except Exception as e:  # noqa: BLE001
            errs.append(f"{u}: {type(e).__name__}")
    ok = bool(items)
    return items, _status(name, urls[0], ok, f"免费层页面 {len(items)} 个（名称/类别/城市/信号/日期）", "地址电话持证人需 Pro，不购买；" + "; ".join(errs))


# ---------------------------------------------------------------- OC Register（仅标题）
def ocregister():
    name = "OC Register"
    url = "https://www.ocregister.com/?s=new+restaurant"
    try:
        st, h, _ = http_get(url, timeout=35)
        links = re.findall(r'<a[^>]+href="(https://www\.ocregister\.com/20\d\d/\d\d/\d\d/[^"]+)"[^>]*>(.*?)</a>', h, re.S)
        items, seen = [], set()
        for u, t in links:
            t = strip_tags(t)
            if len(t) < 20 or u in seen:
                continue
            seen.add(u)
            items.append({"source": name, "url": u, "title": t, "snippet": f"OC Register 标题线索：{t}", "date": _iso_date(u), "links": [], "address_hint": ""})
            if len(items) >= 12:
                break
        return items, _status(name, url, True, f"仅标题 {len(items)} 条", "正文 consent 墙，未绕过")
    except Exception as e:  # noqa: BLE001
        return [], _status(name, url, False, f"抓取失败：{type(e).__name__}: {e}")


# ---------------------------------------------------------------- What Now LA
def whatnow():
    name = "What Now LA"
    url = "https://whatnowlosangeles.com/"
    try:
        st, h, _ = http_get(url, timeout=25)
        links = re.findall(r'<a[^>]+href="(https://whatnow\.com/los-angeles/[^"]+|https://whatnowlosangeles\.com/[^"]+)"[^>]*>(.*?)</a>', h, re.S)
        items, seen = [], set()
        for u, t in links:
            t = strip_tags(t)
            if len(t) < 22 or u in seen:
                continue
            seen.add(u)
            items.append({"source": name, "url": u, "title": t, "snippet": f"What Now LA 首页标题：{t}", "date": "", "links": [], "address_hint": ""})
            if len(items) >= 10:
                break
        return items, _status(name, url, True, f"首页标题 {len(items)} 条", "")
    except Exception as e:  # noqa: BLE001
        return [], _status(name, url, False, f"抓取失败：{type(e).__name__}: {e}", "站点偶发 522，属正常失败，其他来源继续")


ALL_FETCHERS = [eater_maps, eater_rss, infatuation, enjoy_oc, ocgrub, lataco, google_news, greers_oc, california_new_openings, ocregister, whatnow]


def fetch_all(log=print):
    items, statuses = [], []
    for fn in ALL_FETCHERS:
        t0 = time.time()
        try:
            its, st = fn()
        except Exception as e:  # noqa: BLE001
            its, st = [], {"来源": fn.__name__, "URL": "", "本次状态": "失败", "本次获取内容": f"未预期异常：{type(e).__name__}: {e}", "备注": ""}
        items.extend(its)
        statuses.append(st)
        log(f"[source] {st['来源']}: {st['本次状态']} — {st['本次获取内容']} ({time.time() - t0:.1f}s)")
    return items, statuses


if __name__ == "__main__":
    its, sts = fetch_all()
    print("total raw items:", len(its))
    for it in its[:5]:
        print("-", it["source"], "|", it["title"][:60], "|", it["url"][:80], "|", it["date"])
