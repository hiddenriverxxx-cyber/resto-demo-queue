#!/usr/bin/env python3
"""任务① 云端版：洛杉矶/橙县新开业餐厅线索 · 每日筛选（v2 云端移植）。

流程：
  1. 读取 master / watchlist / excluded_log / sources_status 与历史统计
  2. 抓取公开来源（sources.py）
  3. 预过滤：去重（已在主表/待核查/排除日志）、标题含关店词
  4. Gemini 结构化抽取候选（严格 JSON schema）
  5. 逐条核实（证据链接可打开、独立官网判定、域名探测）、评分分级
  6. 写回 CSV（UTF-8-SIG，字段顺序不变）、sources_status、daily_reports/YYYY-MM-DD.md、master.xlsx、pipeline-state
只做筛选，不联系任何商家。
"""
import csv
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import gemini  # noqa: E402
import sources  # noqa: E402

JST = timezone(timedelta(hours=9))
DATA_DIR = Path(os.environ.get("DATA_DIR", "data")).resolve()
LEADS_DIR = Path(os.environ.get("LEADS_DIR", str(DATA_DIR / "restaurant-leads"))).resolve()
STATE_DIR = DATA_DIR / "pipeline-state"

MASTER_COLS = ["首次发现日期", "最近更新日期", "名单分区", "商家名称", "业态", "城市", "县", "地址", "开业状态", "预计或实际开业日期",
               "开业证据摘要", "开业证据链接", "官网状态", "官网或社交媒体链接", "官网缺口证据链接", "公开联系邮箱", "邮箱来源链接", "电话",
               "Instagram 链接", "Google Maps / Yelp 链接", "首选联系渠道", "首选联系链接", "联系渠道证据链接", "Instagram 粉丝数",
               "最近活跃日期", "关联品牌或经营者", "官网核查日期", "官网核查方法", "总分", "等级", "得分理由", "建议切入点", "证据链接",
               "跟进状态", "备注", "去重键", "今日新增"]
WATCH_COLS = MASTER_COLS + ["待核查原因"]
EXCL_COLS = ["日期", "商家名称", "城市", "县", "业态", "排除原因", "详情", "证据链接", "可复评"]
SRC_COLS = ["来源", "URL", "本次状态", "本次获取内容", "备注"]

LA_CITIES = {x.lower() for x in """Los Angeles, West Hollywood, Beverly Hills, Santa Monica, Venice, Culver City, Pasadena, Long Beach, Glendale, Burbank,
Silver Lake, Echo Park, Highland Park, Eagle Rock, Koreatown, Downtown, DTLA, Chinatown, Arts District, Fairfax, Melrose, Hollywood,
North Hollywood, Studio City, Sherman Oaks, Van Nuys, Encino, Tarzana, Woodland Hills, Canoga Park, Reseda, Northridge, Chatsworth,
Granada Hills, Porter Ranch, Agoura Hills, Calabasas, Malibu, Pacific Palisades, Brentwood, Westwood, West LA, Sawtelle, Mar Vista,
Palms, Playa Vista, Marina del Rey, El Segundo, Manhattan Beach, Hermosa Beach, Redondo Beach, Torrance, Gardena, Inglewood,
Hawthorne, Lawndale, Compton, Carson, Lakewood, Cerritos, Downey, Norwalk, Whittier, Pico Rivera, Montebello, Alhambra, San Gabriel,
San Marino, Arcadia, Monrovia, Duarte, Azusa, Covina, West Covina, Glendora, Claremont, Pomona, Diamond Bar, Walnut, Rowland Heights,
Hacienda Heights, La Mirada, Altadena, Sierra Madre, La Canada Flintridge, La Crescenta, Montrose, Sunland, Tujunga, Sylmar,
San Fernando, Pacoima, Mission Hills, La Verne, San Dimas, Temple City, Rosemead, El Monte, South Pasadena, Vernon, Maywood, Bell,
Bell Gardens, Huntington Park, South Gate, Lynwood, Paramount, Bellflower, Artesia, Hawaiian Gardens, Signal Hill, Lomita,
Rancho Palos Verdes, Palos Verdes Estates, Rolling Hills, Universal City, Toluca Lake, Valley Village, Valley Glen, Lake Balboa,
Winnetka, Woodland Hills, Tarzana, Sun Valley, Verdugo City, Montrose, La Tuna Canyon, Toluca Lake, Atwater Village, Glassell Park,
Mount Washington, Cypress Park, Lincoln Heights, Boyle Heights, El Sereno, Monterey Park, East Los Angeles, Commerce, Cudahy,
Walnut Park, Westmont, West Athens, Lennox, Del Aire, Alondra Park, Ladera Heights, View Park, Windsor Hills, Baldwin Hills""".replace("\n", " ").split(",")}
OC_CITIES = {x.lower() for x in """Anaheim, Santa Ana, Irvine, Huntington Beach, Newport Beach, Costa Mesa, Orange, Fullerton, Garden Grove, Westminster,
Fountain Valley, Tustin, Lake Forest, Mission Viejo, Aliso Viejo, Laguna Niguel, Laguna Beach, Laguna Hills, Laguna Woods, Dana Point,
San Juan Capistrano, San Clemente, Rancho Santa Margarita, Ladera Ranch, Coto de Caza, Trabuco Canyon, Placentia, Brea, La Habra,
Buena Park, Cypress, Stanton, La Palma, Los Alamitos, Seal Beach, Yorba Linda, Villa Park, North Tustin, Corona del Mar, Balboa Island,
Newport Coast, Crystal Cove, Foothill Ranch, Portola Hills, Las Flores, Silverado, El Toro, Rossmoor, Midway City, Sunset Beach,
Surfside, La Habra Heights, Orange County""".replace("\n", " ").split(",")}

CLOSE_TITLE_WORDS = ("closes", "closing", "closed", "shuttered", "shuts down", "shutting", "closure", "last day", "layoffs", "lay off")
SOCIAL_ORDER_HOSTS = ("instagram.com", "facebook.com", "fb.me", "tiktok.com", "twitter.com", "x.com", "linktr.ee", "youtube.com", "threads.net",
                      "google.com/maps", "maps.app.goo.gl", "yelp.com", "tripadvisor.", "doordash.", "ubereats.", "grubhub.", "toasttab.",
                      "toast.app", "square.site", "square.com", "chownow.", "order.online", "slicelife.", "clover.com", "olo.com",
                      "opentable.", "resy.com", "exploretock.com", "caviar.", "postmates.", "seamless.com", "menupages.", "zmenu.",
                      "allmenus.", "restaurantji.", "restaurantguru.", "sirved.", "sluurpy.", "wanderlog.", "tripadvisor.com")
PARKED_WORDS = ("domain for sale", "domain is for sale", "buy this domain", "this domain is parked", "parked domain", "website coming soon",
                "under construction", "coming soon", "future home", "site is launching soon", "launching soon", "godaddy", "sedo.com",
                "hugedomains", "afternic", "dan.com", "default web site page", "index of /", "account suspended", "expired")
PARKED_URL_HOSTS = ("godaddy.com", "sedo.com", "hugedomains.com", "afternic.com", "dan.com", "parkingcrew", "bodis.com", "above.com", "domainmarket.com")
ORDERING_HOSTS = ("doordash.", "ubereats.", "grubhub.", "toasttab.", "toast.app", "square.site", "square.com", "chownow.", "order.online",
                  "slicelife.", "clover.com", "olo.com", "opentable.", "resy.com", "exploretock.com", "caviar.", "postmates.", "seamless.com")


def now_jst():
    return datetime.now(JST)


def today_jst():
    return now_jst().date()


def norm(s):
    s = unicodedata.normalize("NFKD", (s or "").lower())
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.replace("&", " and ")
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", s)).strip()


def slugify(name):
    s = norm(name)
    return "-".join(s.split())[:60].strip("-") or "place"


def names_same(a, b):
    """店名同一性：完全相同，或较短一方的所有词元都包含在较长一方里（Agiit ⊂ Agiit Coffee），且短名 ≥4 字符。"""
    na, nb = norm(a), norm(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    ta, tb = na.split(), nb.split()
    short, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    if len(" ".join(short)) < 4:
        return False
    return all(t in long_ for t in short)


def find_existing(name, rows):
    for r in rows:
        if names_same(name, r.get("商家名称", "")):
            return r
    return None


def digits(s):
    d = re.sub(r"\D", "", s or "")
    return d[-10:] if len(d) >= 10 else ""


def ig_handle(url):
    m = re.search(r"instagram\.com/([A-Za-z0-9_.]+)", url or "")
    if not m:
        return ""
    h = m.group(1).strip(".").lower()
    return "" if h in ("p", "reel", "explore", "accounts", "stories") else h


def is_http(u):
    return isinstance(u, str) and u.strip().startswith("http")


def host_of(u):
    try:
        return urllib.parse.urlparse(u).netloc.lower().removeprefix("www.")
    except Exception:
        return ""


def load_csv(path, cols):
    if not path.exists():
        return []
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    return [{c: (r.get(c) or "") for c in cols} for r in rows]


def save_csv(path, cols, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in cols})


def load_history():
    p = STATE_DIR / "leads_history.json"
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"days": {}}


def is_backfill(hist, today_s):
    """连续 3 天新增可联系候选为 0 → 进入 90 天回填模式。"""
    days = sorted(d for d in hist.get("days", {}) if d < today_s)[-3:]
    if len(days) < 3:
        return False
    return all(int(hist["days"][d].get("new_contactable", 0)) == 0 for d in days)


def http_check(url, timeout=15):
    """返回 (status_code or None, final_url, text_snippet)。"""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": sources.UA, "Accept": "text/html,*/*;q=0.8", "Accept-Language": "en-US,en;q=0.9"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read(300_000)
            return r.status, r.geturl(), raw.decode("utf-8", "replace")[:6000]
    except urllib.error.HTTPError as e:
        return e.code, url, ""
    except Exception:
        return None, url, ""


def direct_website_kind(url):
    """判断 URL 是否商家自己的独立官网候选（排除社交/点餐/地图/文章站）。"""
    if not is_http(url):
        return False
    u = url.lower()
    if any(h in u for h in SOCIAL_ORDER_HOSTS):
        return False
    if any(h in u for h in ("eater.com", "theinfatuation.com", "ocgrub.com", "lataco.com", "enjoyorangecounty.com", "greersoc.com",
                            "ocregister.com", "californianewopenings.com", "news.google.com", "whatnow", "conejovalleyguide.com", "instagram",
                            "facebook.com", "tiktok.com", "google.com", "yelp.com", "wikipedia.org")):
        return False
    return True


def classify_website(url):
    """live / parked / error"""
    st, final, text = http_check(url, timeout=15)
    if st is None or st >= 400:
        return "error", st, final
    host = host_of(final)
    if any(h in host for h in PARKED_URL_HOSTS):
        return "parked", st, final
    low = text.lower()
    if len(re.sub(r"<[^>]+>", "", low).strip()) < 400 and any(w in low for w in PARKED_WORDS):
        return "parked", st, final
    if any(w in low[:4000] for w in ("domain for sale", "this domain is for sale", "website coming soon", "under construction", "coming soon", "site is launching soon", "godaddy")):
        # 只有页面正文很短才当作停放页，避免正常餐厅页出现 "coming soon" 菜单
        if len(re.sub(r"<[^>]+>", "", low).strip()) < 1200:
            return "parked", st, final
    return "live", st, final


def probe_domains(name, city):
    """对疑似无官网的商家做轻量域名探测；命中需同时出现店名与城市/餐饮词，避免同名无关公司。"""
    base = re.sub(r"[^a-z0-9]", "", norm(name))
    if len(base) < 4:
        return None
    tokens = [w for w in norm(name).split() if len(w) >= 3]
    city_l = (city or "").lower()
    for dom in (f"{base}.com", f"{base}.la", f"{base}.co"):
        try:
            st, final, text = http_check("https://" + dom, timeout=8)
            if st != 200:
                continue
            low = text.lower()
            if any(h in host_of(final) for h in SOCIAL_ORDER_HOSTS):
                continue
            has_name = base in re.sub(r"[^a-z0-9]", "", low) or all(t in low for t in tokens)
            has_ctx = (city_l and city_l in low) or any(w in low for w in ("menu", "restaurant", "cafe", "café", "coffee", "pizza", "order", "reservation", "dine", "food"))
            if has_name and has_ctx:
                return {"domain": "https://" + dom, "final": final, "evidence": text[:400]}
        except Exception:
            continue
    return None


EXTRACT_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "candidates": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "name": {"type": "STRING"},
                    "cuisine": {"type": "STRING"},
                    "category": {"type": "STRING", "enum": ["餐厅优先", "酒吧/夜生活"]},
                    "venue_type": {"type": "STRING", "enum": ["独立餐厅", "本地小连锁", "大型连锁", "酒店内餐厅", "共享厨房", "店中店", "咖啡烘焙甜品", "摊位", "非餐饮", "已关闭", "其他"]},
                    "city": {"type": "STRING"},
                    "county": {"type": "STRING", "enum": ["Los Angeles County", "Orange County", "其他/未确认"]},
                    "address": {"type": "STRING"},
                    "opening_status": {"type": "STRING", "enum": ["已开业", "即将开业", "日期未定", "已关闭", "非新开业"]},
                    "open_date": {"type": "STRING"},
                    "evidence_summary": {"type": "STRING"},
                    "evidence_url": {"type": "STRING"},
                    "website_url": {"type": "STRING"},
                    "instagram_url": {"type": "STRING"},
                    "facebook_url": {"type": "STRING"},
                    "ordering_url": {"type": "STRING"},
                    "phone": {"type": "STRING"},
                    "email": {"type": "STRING"},
                    "is_chain": {"type": "BOOLEAN"},
                    "notes": {"type": "STRING"},
                    "pitch": {"type": "STRING"},
                },
                "required": ["name", "cuisine", "category", "venue_type", "city", "county", "opening_status", "open_date",
                             "evidence_summary", "evidence_url", "is_chain", "notes", "pitch"],
            },
        }
    },
    "required": ["candidates"],
}

EXTRACT_PROMPT = """你是洛杉矶/橙县新开业餐厅线索分析助手。下面是从公开来源抓取的原始条目（JSON 数组，每条含 source/url/title/snippet/date/links/address_hint）。
请逐条判断，只对「洛杉矶县（Los Angeles County）或橙县（Orange County）的餐饮商家（餐厅/咖啡/烘焙/甜品/酒吧/小吃摊等），且是近期新开业（过去约 90 天内）或即将开业（未来约 60 天内）」提取结构化信息。

严格要求：
1. 只使用条目文字里出现的事实；没写的写「未确认」，绝不猜测或补全地址、日期、电话、邮箱、官网、Instagram、粉丝数、店主姓名。
2. 排除（不要输出）：已关店/停业/搬迁、大型连锁或全国连锁（只有全国/多州/10+ 分店或知名连锁品牌才算；本地 2–4 家分店请归为「本地小连锁」，不要当大型连锁排除）、酒店内餐厅、非餐饮（美容/零售/服务/律所/超市/纯零售）、旧店翻新/改名不是新开、招聘/活动/菜单汇总/榜单盘点（除非明确提到新店开业）、纯新闻评论无具体新店信息、活动快闪（pop-up 除非明确转为实体店）。
3. 酒吧/夜店/纯饮品店（无明确餐饮菜单）→ category 填「酒吧/夜生活」，cuisine 以「酒吧/夜生活｜」开头；其余填「餐厅优先」。
4. venue_type 选一个：独立餐厅、本地小连锁、大型连锁、酒店内餐厅、共享厨房、店中店、咖啡烘焙甜品、摊位、非餐饮、已关闭、其他。共享厨房/美食广场内店铺选「共享厨房」并在 notes 写园区/母品牌；店中店选「店中店」并写母品牌；2–4 家本地分店选「本地小连锁」。
5. opening_status 选：已开业 / 即将开业 / 日期未定 / 已关闭 / 非新开业。open_date：能确定到日写 YYYY-MM-DD；只有年月写 YYYY-MM-01 并在 notes 注明「月份精度」；不知道写「未确认」。
6. website_url 只填商家自己的独立官网（不能是 Instagram/Facebook/Yelp/Google Maps/Toast/Square/DoorDash/UberEats/ChowNow/Grubhub/order.online/OpenTable/Resy/linktr.ee 等点餐、社交或链接聚合页）；没有留空字符串。instagram_url / facebook_url / ordering_url / phone / email 同理，只填原文出现过的，没有留空字符串。
7. evidence_summary 用中文写 1–3 句，包含来源名称与日期（条目有日期时），只写原文信息。evidence_url 填该条目的 url 字段（如果条目链接缺失才留空）。
8. cuisine 用中文简短描述业态（例：「越南菜（Pho / 河粉）」「披萨｜纽约风酸面团披萨」「咖啡｜特色拿铁/抹茶」）。
9. pitch 用中文写一句建站切入点（例：「在线菜单 + 营业时间/定位页；英越双语菜单加分」），结合业态，不要泛泛而谈。
10. 每条原始条目最多输出 1 个 candidate；条目里没有具体新餐厅就不要输出。同一家店出现在多个条目时合并为一条，证据取更详细的那条。
11. notes 写中文补充（关联品牌/经营者、共享厨房/店中店母品牌、信息冲突、日期精度等），没有写空字符串。

只输出 JSON：{"candidates":[...]}"""


def prefilter_raw(raw_items, master, watch, excl, log=print):
    """预过滤：已知店名、关店标题、明显重复。返回 (待抽取 items, 跳过数)。"""
    known = []
    for r in master + watch + excl:
        n = norm(r.get("商家名称", ""))
        if len(n) >= 4:
            known.append(set(n.split()))
    seen_keys = set()
    out, skipped = [], 0
    for it in raw_items:
        title_n = norm(it.get("title", ""))
        if not title_n:
            continue
        if it.get("_closed") and it["_closed"] not in ("Open", "Opening Soon"):
            skipped += 1
            continue
        low_t = (it.get("title") or "").lower()
        if any(w in low_t for w in CLOSE_TITLE_WORDS):
            skipped += 1
            continue
        tt = set(title_n.split())
        # 已知店名（词元全部出现，双向包含，如 "Uchi – Newport Beach" 含 Uchi；"Agiit" 含于 Agiit Coffee）
        is_known = False
        for kt in known:
            if kt <= tt or (tt <= kt and len(" ".join(tt)) >= 4):
                is_known = True
                break
        if is_known:
            skipped += 1
            continue
        key = (it.get("source"), it.get("url"), title_n)
        if key in seen_keys:
            skipped += 1
            continue
        seen_keys.add(key)
        out.append(it)
    log(f"[prefilter] 原始 {len(raw_items)} 条 → 待抽取 {len(out)} 条（跳过已知/关店/重复 {skipped} 条）")
    return out, skipped


def extract_candidates(items, log=print):
    """把原始条目分批交给 Gemini 抽取结构化候选。"""
    batches, cur, cur_len = [], [], 0
    for it in items:
        slen = len(it.get("snippet", "")) + len(it.get("title", ""))
        if slen > 2500:
            if cur:
                batches.append(cur)
                cur, cur_len = [], 0
            batches.append([it])
            continue
        if cur and (len(cur) >= 8 or cur_len + slen > 9000):
            batches.append(cur)
            cur, cur_len = [], 0
        cur.append(it)
        cur_len += slen
    if cur:
        batches.append(cur)
    log(f"[extract] {len(items)} 条 → {len(batches)} 批交给 Gemini")
    all_cands, errors = [], []
    for bi, batch in enumerate(batches):
        payload = []
        for it in batch:
            payload.append({"source": it.get("source", ""), "url": it.get("url", ""), "title": it.get("title", ""),
                            "snippet": it.get("snippet", "")[:12000], "date": it.get("date", ""),
                            "links": it.get("links", [])[:8], "address_hint": it.get("address_hint", "")})
        prompt = EXTRACT_PROMPT + "\n\n原始条目：\n" + json.dumps(payload, ensure_ascii=False)
        try:
            res = gemini.generate_json(prompt, EXTRACT_SCHEMA, max_tokens=8192, temperature=0.1, tag=f"leads-extract-{bi + 1}")
            cands = res.get("candidates") or []
            for c in cands:
                if isinstance(c, dict) and (c.get("name") or "").strip():
                    all_cands.append(c)
            log(f"  [extract] 批次 {bi + 1}/{len(batches)}：{len(batch)} 条原始 → {len(cands)} 个候选")
        except Exception as e:  # noqa: BLE001
            errors.append(f"批次 {bi + 1}: {type(e).__name__}: {e}")
            log(f"  [extract] 批次 {bi + 1} 失败：{e}")
        time.sleep(1)
    # 合并同名候选（保留证据更长的）
    merged = {}
    for c in all_cands:
        k = norm(c.get("name", ""))
        if not k:
            continue
        if k not in merged or len(c.get("evidence_summary", "")) > len(merged[k].get("evidence_summary", "")):
            merged[k] = c
    return list(merged.values()), errors


def parse_date(s):
    m = re.search(r"(\d{4})-(\d{2})(?:-(\d{2}))?", s or "")
    if not m:
        return None
    y, mo = int(m.group(1)), int(m.group(2))
    d = int(m.group(3) or 1)
    try:
        return date(y, mo, d)
    except Exception:
        return None


def maps_url(name, addr, city):
    q = ", ".join(x for x in [name, addr if addr and addr != "未确认" else "", city, "CA"] if x)
    return "https://www.google.com/maps/search/?api=1&query=" + urllib.parse.quote_plus(q)


def yelp_url(name, city):
    return "https://www.yelp.com/search?find_desc=" + urllib.parse.quote_plus(name) + "&find_loc=" + urllib.parse.quote_plus(city or "")


def clean_cand_text(s, limit=400):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    if s.lower() in ("none", "null", "n/a", "na", "-"):
        return ""
    return s[:limit]


def process_candidate(c, ctx, log=print):
    """返回 dict：{"kind": "master"|"watchlist"|"excluded"|"skip"|"updated", ...}"""
    today = ctx["today"]
    today_s = today.isoformat()
    name = clean_cand_text(c.get("name"), 80).strip(" \"'“”")
    if not name or len(name) < 2:
        return {"kind": "skip", "reason": "空店名"}
    nkey = norm(name)
    addr = clean_cand_text(c.get("address"), 160)
    city = clean_cand_text(c.get("city"), 60)
    county = clean_cand_text(c.get("county"), 40)
    cuisine = clean_cand_text(c.get("cuisine"), 80) or "未确认"
    category = clean_cand_text(c.get("category"), 20) or "餐厅优先"
    venue_type = clean_cand_text(c.get("venue_type"), 20) or "其他"
    opening_status = clean_cand_text(c.get("opening_status"), 20) or "日期未定"
    open_date_s = clean_cand_text(c.get("open_date"), 30)
    ev_summary = clean_cand_text(c.get("evidence_summary"), 600) or "未确认"
    ev_url = clean_cand_text(c.get("evidence_url"), 300)
    if not is_http(ev_url):
        ev_url = ctx["source_url_by_name"].get(nkey, "") or ""
    website = clean_cand_text(c.get("website_url"), 300)
    ig = clean_cand_text(c.get("instagram_url"), 300)
    fb = clean_cand_text(c.get("facebook_url"), 300)
    ordering = clean_cand_text(c.get("ordering_url"), 300)
    phone_raw = clean_cand_text(c.get("phone"), 40)
    email = clean_cand_text(c.get("email"), 120)
    notes = clean_cand_text(c.get("notes"), 400)
    pitch = clean_cand_text(c.get("pitch"), 200) or "品牌介绍页 + 菜单 + 营业时间/定位页"
    is_chain = bool(c.get("is_chain"))
    ig = ig if is_http(ig) else (f"https://www.instagram.com/{ig.lstrip('@')}" if ig and re.match(r"^@?[A-Za-z0-9_.]+$", ig) else "")
    fb = fb if is_http(fb) else ""
    if email and not re.match(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$", email):
        email = ""

    # ---- 1. 去重：已存在（主表 / watchlist / 排除日志）
    hit = find_existing(name, ctx["master"])
    if hit:
        return {"kind": "updated", "row": hit, "name": hit["商家名称"], "summary": f"已在主表（{hit['商家名称']}）", "ev_url": ev_url}
    hit = find_existing(name, ctx["watch"])
    if hit:
        return {"kind": "skip", "reason": f"已在 watchlist（{hit['商家名称']}）"}
    hit = find_existing(name, ctx["excl"])
    if hit:
        return {"kind": "skip", "reason": f"已在排除日志（{hit['商家名称']}）"}

    # ---- 2. 基本排除条件
    def excl(reason, detail="", recheck="否"):
        return {"kind": "excluded", "name": name, "city": city, "county": county, "cuisine": cuisine, "reason": reason,
                "detail": (detail or notes or ev_summary)[:300], "ev_url": ev_url, "recheck": recheck}

    if opening_status == "已关闭" or venue_type == "已关闭":
        return excl("已关闭/停业", "", "是")
    if venue_type == "非餐饮" or category not in ("餐厅优先", "酒吧/夜生活"):
        return excl("非餐饮/非目标业态")
    if venue_type == "大型连锁" or is_chain:
        return excl("大型连锁/全国连锁")
    if venue_type == "酒店内餐厅":
        return excl("酒店内餐厅")

    # ---- 3. 位置
    city_l = re.sub(r"\s*\(.*?\)", "", city or "").strip().lower()
    if city_l in LA_CITIES:
        county = "Los Angeles County"
    elif city_l in OC_CITIES:
        county = "Orange County"
    if county not in ("Los Angeles County", "Orange County"):
        return excl("不在洛杉矶县/橙县或位置未确认", f"county={county}, city={city}")

    # ---- 4. 开业时间窗口
    od = parse_date(open_date_s)
    window_past = 90 if ctx["backfill"] else 60
    window_future = 60
    days = None
    if od:
        delta = (today - od).days
        if opening_status == "即将开业" or delta < 0:
            if delta < -window_future:
                return excl("开业日期超过未来 60 天", f"open_date={od.isoformat()}")
            if opening_status == "已开业" and delta < 0:
                opening_status = "即将开业"
        else:
            days = delta
            if days > window_past:
                return excl(f"开业超过 {window_past} 天", f"open_date={od.isoformat()}（{days} 天前）", "是")
    else:
        if opening_status == "即将开业" and not od:
            opening_status = "日期未定"

    # ---- 5. 官网核查
    website_status = ""
    gap_score = 25
    gap_links = []
    web_links = []
    verify_note = []
    parent_site = False
    if is_http(website) and direct_website_kind(website):
        kind, st, final = classify_website(website)
        if kind == "live":
            return excl("已有独立官网", f"{website}（HTTP {st}）")
        if kind == "parked":
            website_status = f"官网建设中/停放页（{host_of(final or website)}）"
            gap_score = 20
            gap_links.append(website)
            web_links.append(website)
            verify_note.append(f"探测 {website} → 停放/建设中页")
        else:
            website_status = "官网无法访问（未确认）"
            verify_note.append(f"探测 {website} → HTTP {st}")
            web_links.append(website)
            gap_links.append(website)
            gap_score = 12
    elif is_http(website) and not direct_website_kind(website):
        website = ""  # 模型把社交/点餐链接误填进 website_url

    if not website_status:
        has_ig = bool(ig)
        has_fb = bool(fb)
        has_ord = is_http(ordering)
        if has_ord and has_ig:
            website_status = f"只有点餐平台（{host_of(ordering)}）+ Instagram"
            gap_score = 18
            gap_links.append(ordering)
            web_links.append(ordering)
        elif has_ig and not has_fb:
            website_status = "仅 Instagram（无独立官网）"
            gap_score = 22
        elif has_fb and not has_ig:
            website_status = "仅 Facebook 主页（无独立官网）"
            gap_score = 14
        elif has_fb and has_ig:
            website_status = "仅 Instagram + Facebook（无独立官网）"
            gap_score = 20
        elif has_ord:
            website_status = f"只有点餐平台（{host_of(ordering)}）"
            gap_score = 15
            gap_links.append(ordering)
            web_links.append(ordering)
        else:
            website_status = "无任何线上入口"
            gap_score = 25
        # 域名探测（仅当无独立官网线索且店名足够具体）
        probe = None
        if ctx["probe_budget"][0] > 0 and len(ctx["probe_cache"]) < 40:
            probe = probe_domains(name, city)
            ctx["probe_budget"][0] -= 1
        if probe:
            verify_note.append(f"域名探测 {probe['domain']} 命中疑似官网（页面含店名+城市/餐饮词）")
            return {"kind": "watchlist", "name": name, "city": city, "county": county, "cuisine": cuisine,
                    "reason": f"域名探测疑似官网：{probe['domain']}（需人工确认是否独立官网）", "ev_url": ev_url, "cand": c}
        verify_note.append(f"来源未给独立官网；域名探测未命中")
    for l in [ig, fb]:
        if is_http(l):
            web_links.append(l)
    web_links = list(dict.fromkeys(web_links))
    gap_links = list(dict.fromkeys([x for x in gap_links if is_http(x)] + [x for x in [ig, fb] if is_http(x)]))
    if not gap_links:
        gap_links = [ev_url] if is_http(ev_url) else []
    if not gap_links and is_http(ev_url):
        gap_links = [ev_url]

    # ---- 6. 联系渠道
    email_src = ""
    if email:
        email_src = ev_url if is_http(ev_url) else ""
    if email:
        ch, ch_link, ch_score = "邮箱", f"mailto:{email}", 20
        ch_ev = email_src or ev_url
    elif ig:
        ch, ch_link, ch_score = "Instagram 私信", ig, 12
        ch_ev = ev_url
    elif fb:
        ch, ch_link, ch_score = "Facebook 消息", fb, 14
        ch_ev = ev_url
    elif is_http(ordering):
        ch, ch_link, ch_score = "联系表单", ordering, 12
        ch_ev = ordering
    elif digits(phone_raw):
        d10 = digits(phone_raw)
        ch, ch_link, ch_score = "电话", f"tel:+1{d10}", 8
        ch_ev = ev_url
    else:
        ch, ch_link, ch_score = "无", "", 0
        ch_ev = ev_url

    # ---- 7. 评分（100）
    reasons = []
    # 开业时间 25
    if opening_status == "已开业" and days is not None:
        if days <= 30:
            t_score = 25
            t_txt = f"{days} 天前，0–30 天档"
        elif days <= 60:
            t_score = 20
            t_txt = f"{days} 天前，31–60 天档"
        else:
            t_score = 14
            t_txt = f"{days} 天前，61–90 天档"
    elif opening_status == "已开业" and days is None:
        t_score, t_txt = 16, "已开业日期未确认"
    elif opening_status == "即将开业" and od:
        t_score, t_txt = 20, f"即将开业（{od.isoformat()}）"
    else:
        t_score, t_txt = 8, "日期未定"
    reasons.append(f"开业时间 {t_score}/25（{t_txt}）")
    reasons.append(f"官网缺口 {gap_score}/25（{website_status}）")
    reasons.append(f"联系方式 {ch_score}/20（{'公开邮箱' if ch == '邮箱' else ch}）")
    # 规模 10
    vt = venue_type
    if vt == "本地小连锁":
        s_score, s_txt = 6, "本地 2–4 家分店"
    elif vt in ("共享厨房", "店中店"):
        s_score, s_txt = 6, vt + "内单店"
    elif vt == "摊位":
        s_score, s_txt = 4, "摊位"
    elif vt in ("咖啡烘焙甜品",):
        s_score, s_txt = 6, "咖啡/烘焙/甜品小店"
    elif category == "酒吧/夜生活":
        s_score, s_txt = 6, "独立酒吧/夜生活"
    elif vt == "独立餐厅":
        s_score, s_txt = 8, "独立正餐"
    else:
        s_score, s_txt = 6, vt or "其他"
    reasons.append(f"规模 {s_score}/10（{s_txt}）")
    # 网站需求 10
    cz = cuisine.lower()
    if any(w in cz for w in ("咖啡", "烘焙", "面包", "甜品", "奶茶", "茶饮")):
        n_score, n_txt = 7, "饮品/烘焙菜单、定位与营业时间"
    elif any(w in cz for w in ("摊位", "小吃", "food truck", "餐车")):
        n_score, n_txt = 6, "菜单 + 出摊地点/时间"
    elif category == "酒吧/夜生活":
        n_score, n_txt = 7, "酒单、主题、活动与定位"
    else:
        n_score, n_txt = 8, "菜单、定位/营业时间、在线点餐/预约入口"
    reasons.append(f"网站需求 {n_score}/10（{n_txt}）")
    # 活跃度 10
    if opening_status == "即将开业" or opening_status == "日期未定":
        a_score, a_txt = 3, "即将开业/日期未定"
    elif days is not None:
        if days <= 30:
            a_score, a_txt = 8, "近 30 天"
        elif days <= 60:
            a_score, a_txt = 6, "31–60 天"
        else:
            a_score, a_txt = 4, "61–90 天"
    else:
        a_score, a_txt = 4, "日期未确认"
    reasons.append(f"活跃度 {a_score}/10（{a_txt}）")
    total = t_score + gap_score + ch_score + s_score + n_score + a_score
    grade = "A" if total >= 80 else "B" if total >= 65 else "C" if total >= 50 else "D"

    # 统一格式化的字段
    county_full = county
    date_display = od.isoformat() if od else (open_date_s if open_date_s and open_date_s != "未确认" else "未确认")
    if od and re.fullmatch(r"\d{4}-\d{2}-01", open_date_s or "") and "月份精度" not in notes:
        notes = (notes + "；" if notes else "") + "日期为月份精度（仅知年月）"
    ig_display = ig or "未确认"
    ig_link = ig or "未确认"
    email_display = email or "未确认"
    phone_display = phone_raw if digits(phone_raw) else "未确认"
    web_links_s = " ; ".join(web_links) if web_links else "未确认"
    gap_links_s = " ; ".join(gap_links) if gap_links else "未确认"
    ch_ev_s = (ch_ev or ev_url or "未确认")
    if ev_url and ch_ev_s != ev_url and is_http(ch_ev_s):
        ch_ev_s = f"{ch_ev_s} ; {ev_url}"
    ev_all = " ; ".join(dict.fromkeys(x for x in [ev_url, ordering if is_http(ordering) else ""] if x)) or "未确认"
    map_link = maps_url(name, addr, city) + " ; " + yelp_url(name, city)
    dedupe_key = f"{name.lower()}|{(addr if addr and addr != '未确认' else city).lower()}"
    method = "自动核查：Gemini 抽取来源页 + 链接判定" + ("；" + "；".join(verify_note) if verify_note else "")
    status_display = opening_status
    if od and opening_status == "已开业" and days is not None:
        status_display = f"刚开业（{od.isoformat()} 开业，{days} 天前）"
    elif od and opening_status == "即将开业":
        status_display = f"即将开业（{od.isoformat()}）"
    remark_bits = [notes] if notes else []
    if opening_status == "日期未定":
        remark_bits.append("开业日期未确认，仅有近期开业信号")
    if vt in ("共享厨房", "店中店"):
        remark_bits.append(f"业态类型：{vt}")
    remark = "；".join(b for b in remark_bits if b)

    row = {
        "首次发现日期": today_s, "最近更新日期": today_s, "名单分区": category, "商家名称": name, "业态": cuisine, "城市": city or "未确认",
        "县": county_full, "地址": addr or "未确认", "开业状态": status_display, "预计或实际开业日期": date_display,
        "开业证据摘要": ev_summary, "开业证据链接": ev_url or "未确认", "官网状态": website_status, "官网或社交媒体链接": web_links_s,
        "官网缺口证据链接": gap_links_s, "公开联系邮箱": email_display, "邮箱来源链接": (email_src if email else "未确认"),
        "电话": phone_display, "Instagram 链接": ig_link, "Google Maps / Yelp 链接": map_link, "首选联系渠道": ch,
        "首选联系链接": ch_link, "联系渠道证据链接": ch_ev_s, "Instagram 粉丝数": "未确认（IG 登录墙）",
        "最近活跃日期": "未确认（IG 登录墙）", "关联品牌或经营者": notes or "未确认", "官网核查日期": today_s,
        "官网核查方法": method, "总分": str(total), "等级": grade, "得分理由": "；".join(reasons) + "。", "建议切入点": pitch,
        "证据链接": ev_all, "跟进状态": "未联系", "备注": remark, "去重键": dedupe_key, "今日新增": "是",
    }

    # ---- 8. 硬规则
    if ch == "无":
        return {"kind": "watchlist", "name": name, "city": city, "county": county_full, "cuisine": cuisine,
                "reason": "无任何可用联系渠道（无公开邮箱/IG/FB/点餐页/电话）", "ev_url": ev_url, "cand": c, "row": row}
    if grade == "D":
        return excl(f"总分<50（{total} 分，D 级），暂不进主表", "；".join(reasons), "是")
    missing_ev = [k for k, v in (("开业证据链接", ev_url), ("官网缺口证据链接", gap_links_s), ("联系渠道证据链接", ch_ev_s)) if not is_http(v)]
    if grade in ("A", "B") and missing_ev:
        return {"kind": "watchlist", "name": name, "city": city, "county": county_full, "cuisine": cuisine,
                "reason": f"A/B 级缺少可打开证据链接：{'、'.join(missing_ev)}", "ev_url": ev_url, "cand": c, "row": row}
    return {"kind": "master", "row": row, "name": name, "cand": c}


def make_watch_row(res, ctx, reason_override=None):
    today_s = ctx["today"].isoformat()
    c = res.get("cand") or {}
    row = res.get("row")
    if not row:
        name = res["name"]
        ev_url = res.get("ev_url", "")
        cuisine = res.get("cuisine", "未确认")
        city = res.get("city", "未确认")
        county = res.get("county", "未确认")
        row = {k: "" for k in MASTER_COLS}
        row.update({
            "首次发现日期": today_s, "最近更新日期": today_s, "名单分区": "待核查", "商家名称": name, "业态": cuisine, "城市": city or "未确认",
            "县": county or "未确认", "地址": clean_cand_text(c.get("address"), 160) or "未确认",
            "开业状态": clean_cand_text(c.get("opening_status"), 20) or "日期未定",
            "预计或实际开业日期": clean_cand_text(c.get("open_date"), 30) or "未确认",
            "开业证据摘要": clean_cand_text(c.get("evidence_summary"), 600) or "未确认", "开业证据链接": ev_url or "未确认",
            "官网状态": "未确认", "官网或社交媒体链接": "未确认", "官网缺口证据链接": ev_url or "未确认", "公开联系邮箱": "未确认",
            "邮箱来源链接": "未确认", "电话": "未确认", "Instagram 链接": "未确认", "Google Maps / Yelp 链接": "未确认",
            "首选联系渠道": "无", "首选联系链接": "", "联系渠道证据链接": ev_url or "未确认", "Instagram 粉丝数": "未确认（IG 登录墙）",
            "最近活跃日期": "未确认（IG 登录墙）", "关联品牌或经营者": "未确认", "官网核查日期": today_s,
            "官网核查方法": "自动核查：Gemini 抽取来源页", "总分": "", "等级": "", "得分理由": "", "建议切入点": clean_cand_text(c.get("pitch"), 200),
            "证据链接": ev_url or "未确认", "跟进状态": "未联系", "备注": clean_cand_text(c.get("notes"), 400), "去重键": f"{name.lower()}|{city.lower()}",
            "今日新增": "是", "待核查原因": reason_override or res.get("reason", ""),
        })
    else:
        row = dict(row)
        row["名单分区"] = "待核查"
        row["待核查原因"] = reason_override or res.get("reason", "")
    return row


def build_report(ctx, stats):
    today_s = ctx["today"].isoformat()
    master = ctx["master"]
    new_master = [r for r in master if r["今日新增"] == "是"]
    lines = [f"# 洛杉矶/橙县新开业餐厅线索日报 · {today_s}", ""]
    lines.append("> 云端自动生成（GitHub Actions + Gemini）。只做筛选/核实/评分，不联系任何商家。")
    lines.append("")
    lines.append("## 1. 今日新增候选")
    lines.append(f"- 今日新进主表 **{len(new_master)}** 家（A 级 {sum(1 for r in new_master if r['等级'] == 'A')} / B 级 {sum(1 for r in new_master if r['等级'] == 'B')} / C 级 {sum(1 for r in new_master if r['等级'] == 'C')}）")
    lines.append(f"- 其中 餐厅优先 {sum(1 for r in new_master if r['名单分区'] == '餐厅优先')} 家，酒吧/夜生活 {sum(1 for r in new_master if r['名单分区'] == '酒吧/夜生活')} 家")
    lines.append(f"- 今日新增待核查（watchlist）**{stats['new_watch']}** 家；今日新增排除 {stats['new_excl']} 条")
    lines.append("")
    lines.append("## 2. 今日新增且有可用联系渠道")
    new_contactable = [r for r in new_master if r["首选联系渠道"] not in ("无", "", "未确认")]
    lines.append(f"- **{len(new_contactable)}** 家")
    for r in new_contactable:
        lines.append(f"  - {r['商家名称']}（{r['城市']}，{r['等级']} {r['总分']}）— {r['首选联系渠道']}：{r['首选联系链接']}")
    lines.append("")
    lines.append("## 3. 主表累计")
    contactable_all = [r for r in master if r["首选联系渠道"] not in ("无", "", "未确认")]
    lines.append(f"- 主表累计 **{len(master)}** 家，其中可联系 **{len(contactable_all)}** 家；watchlist {len(ctx['watch'])} 家；排除日志 {len(ctx['excl'])} 条")
    lines.append("")
    lines.append("## 4. 今日最值得跟进的前 5 家（仅餐厅优先）")
    pool = [r for r in new_master if r["名单分区"] == "餐厅优先"]
    if len(pool) < 5:
        extra = [r for r in master if r["名单分区"] == "餐厅优先" and r["跟进状态"] == "未联系" and r["今日新增"] != "是"]
        extra.sort(key=lambda r: int(r["总分"] or 0), reverse=True)
        pool = pool + extra[: 5 - len(pool)]
    pool.sort(key=lambda r: int(r["总分"] or 0), reverse=True)
    if not pool:
        lines.append("- 暂无")
    for i, r in enumerate(pool[:5], 1):
        lines.append(f"{i}. **{r['商家名称']}**（{r['城市']}｜{r['业态']}｜{r['等级']} {r['总分']}）")
        lines.append(f"   - 首选联系渠道：{r['首选联系渠道']}（{r['首选联系链接']}）")
        lines.append(f"   - 切入点：{r['建议切入点']}")
    lines.append("")
    lines.append("## 5. 首选联系渠道分布（主表）")
    dist = {}
    for r in master:
        dist[r["首选联系渠道"] or "未确认"] = dist.get(r["首选联系渠道"] or "未确认", 0) + 1
    lines.append("- " + "；".join(f"{k} {v}" for k, v in sorted(dist.items(), key=lambda kv: -kv[1])))
    lines.append("")
    lines.append("## 6. 来源成功/失败")
    lines.append("| 来源 | 状态 | 本次获取内容 | 备注 |")
    lines.append("|---|---|---|---|")
    for s in ctx["statuses"]:
        lines.append(f"| {s['来源']} | {s['本次状态']} | {s['本次获取内容'].replace('|', '/')} | {s['备注'].replace('|', '/')[:120]} |")
    if stats["extract_errors"]:
        lines.append("")
        lines.append("抽取失败批次：" + "；".join(stats["extract_errors"]))
    lines.append("")
    lines.append("## 7. 排除原因统计（今日）")
    reasons = {}
    for e in ctx["excl"]:
        if e.get("日期") == today_s:
            reasons[e["排除原因"]] = reasons.get(e["排除原因"], 0) + 1
    if reasons:
        lines.append("- " + "；".join(f"{k} {v}" for k, v in sorted(reasons.items(), key=lambda kv: -kv[1])))
    else:
        lines.append("- 今日无新增排除")
    lines.append("")
    lines.append("## 8. 重复 / 关闭 / 信息变化")
    lines.append(f"- 原始条目 {stats['raw_total']} 条 → 预过滤跳过已知/关店/重复 {stats['prefilter_skipped']} 条 → 送抽取 {stats['raw_new']} 条 → 候选 {stats['cand_total']} 个")
    lines.append(f"- 候选去重后：新增主表 {len(new_master)}、新增待核查 {stats['new_watch']}、新增排除 {stats['new_excl']}、更新已有主表 {stats['updated']}、跳过 {stats['skipped']}")
    if stats["updated_names"]:
        lines.append("- 信息更新：" + "；".join(stats["updated_names"][:10]))
    lines.append("")
    lines.append("## 9. 数据限制")
    lines.append("- Gemini 免费层：联网搜索（grounding）免费额度为 0，本流程只用直接抓取的公开页面 + 模型抽取，不用搜索 grounding。")
    lines.append("- Yelp / Instagram / Facebook 有登录墙或反爬：未绕过；IG 粉丝数与最近活跃日期一律记「未确认（IG 登录墙）」。")
    lines.append("- 官网判定基于来源链接与轻量域名探测（店名+城市/餐饮词同时命中才提示），域名探测命中的候选只进 watchlist 等人工确认。")
    lines.append("- 评分由脚本按 v2 规则确定性计算；模型只负责抽取原文事实，查不到的字段一律写「未确认」。")
    if ctx["backfill"]:
        lines.append("- **本次为 90 天回填模式**（连续 3 天新增可联系候选为 0 触发，时间窗放宽到过去 90 天至未来 60 天）。")
    lines.append("")
    lines.append(f"- 主表：restaurant-leads/master.csv（37 列 × {len(master)} 行）")
    lines.append(f"- 待核查：restaurant-leads/watchlist.csv（38 列 × {len(ctx['watch'])} 行）")
    lines.append(f"- 排除日志：restaurant-leads/excluded_log.csv（9 列 × {len(ctx['excl'])} 行）")
    lines.append(f"- 来源状态：restaurant-leads/sources_status.csv（5 列 × {len(ctx['srcs'])} 行）")
    lines.append(f"- 下次运行：云端每日 07:30 JST（GitHub Actions 定时，可能延迟 5–20 分钟）")
    lines.append("")
    return "\n".join(lines)


def write_xlsx(path, master, watch, excl, srcs):
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment
        from openpyxl.utils import get_column_letter
    except Exception as e:  # noqa: BLE001
        print(f"[xlsx] openpyxl 不可用，跳过 master.xlsx（{e}）")
        return
    wb = Workbook()
    ws = wb.active
    ws.title = "主表(A-B-C)"
    yellow = PatternFill("solid", fgColor="FFF2CC")
    green = PatternFill("solid", fgColor="E2EFDA")
    head_font = Font(bold=True)
    head_fill = PatternFill("solid", fgColor="EDEDED")

    def fill_sheet(ws, cols, rows, highlight=None):
        ws.append(cols)
        for i in range(1, len(cols) + 1):
            c = ws.cell(row=1, column=i)
            c.font = head_font
            c.fill = head_fill
        for r in rows:
            ws.append([r.get(c, "") for c in cols])
            if highlight:
                hl = highlight(r)
                if hl:
                    for i in range(1, len(cols) + 1):
                        ws.cell(row=ws.max_row, column=i).fill = hl
        ws.freeze_panes = "A2"
        for i in range(1, len(cols) + 1):
            ws.column_dimensions[get_column_letter(i)].width = 18 if i > 6 else 14
        ws.row_dimensions[1].height = 24

    def hl(r):
        if r.get("今日新增") == "是":
            return green
        if r.get("名单分区") == "酒吧/夜生活":
            return yellow
        return None

    fill_sheet(ws, MASTER_COLS, master, hl)
    ws2 = wb.create_sheet("待人工核查")
    fill_sheet(ws2, WATCH_COLS, watch)
    ws3 = wb.create_sheet("排除日志")
    fill_sheet(ws3, EXCL_COLS, excl)
    ws4 = wb.create_sheet("来源状态")
    fill_sheet(ws4, SRC_COLS, srcs)
    ws5 = wb.create_sheet("v2规则说明")
    rules = [
        ["项目", "说明"],
        ["时间窗", "过去 60 天新开业 / 未来 60 天即将开业（连续 3 天无新增可联系候选自动扩为过去 90 天回填）"],
        ["评分", "开业时间 25 + 官网缺口 25 + 联系方式 20 + 规模 10 + 网站需求 10 + 活跃度 10 = 100"],
        ["等级", "A 80–100；B 65–79；C 50–64；<50 不进主表"],
        ["硬规则", "无任何联系渠道只进 watchlist；A/B 级必须有开业证据/官网缺口证据/联系渠道证据链接"],
        ["分区", "餐厅优先 / 酒吧/夜生活（酒吧/夜生活单列）"],
        ["官网", "仅 IG/FB/点餐平台不算独立官网；独立官网存在则排除；停放/建设中页保留"],
        ["合规", "只抓公开合法页面，遵守 robots，不绕登录/付费墙/验证码；不联系任何商家"],
        ["生成", "云端 GitHub Actions + Gemini 免费层（pipeline/leads.py）"],
    ]
    for row in rules:
        ws5.append(row)
    ws5.column_dimensions["A"].width = 14
    ws5.column_dimensions["B"].width = 110
    for c in ws5[1]:
        c.font = head_font
    wb.save(path)


def main():
    today = today_jst()
    today_s = today.isoformat()
    print(f"=== leads run {today_s} {now_jst().strftime('%H:%M JST')} ===")
    master = load_csv(LEADS_DIR / "master.csv", MASTER_COLS)
    watch = load_csv(LEADS_DIR / "watchlist.csv", WATCH_COLS)
    excl = load_csv(LEADS_DIR / "excluded_log.csv", EXCL_COLS)
    srcs = load_csv(LEADS_DIR / "sources_status.csv", SRC_COLS)
    hist = load_history()
    backfill = is_backfill(hist, today_s)
    if backfill:
        print("[mode] 90 天回填模式")

    raw_items, statuses = sources.fetch_all()
    new_items, skipped_pre = prefilter_raw(raw_items, master, watch, excl)

    # 记录每个候选的 source url 兜底
    source_url_by_name = {}
    for it in new_items:
        source_url_by_name.setdefault(norm(it.get("title", "")), it.get("url", ""))

    ctx = {"today": today, "backfill": backfill, "master": master, "watch": watch, "excl": excl, "srcs": srcs,
           "statuses": statuses, "source_url_by_name": source_url_by_name, "probe_budget": [8], "probe_cache": {}}

    cands, extract_errors = extract_candidates(new_items)
    stats = {"raw_total": len(raw_items), "raw_new": len(new_items), "prefilter_skipped": skipped_pre, "cand_total": len(cands),
             "extract_errors": extract_errors, "new_watch": 0, "new_excl": 0, "updated": 0, "skipped": 0, "updated_names": []}

    for c in cands:
        try:
            res = process_candidate(c, ctx)
        except Exception as e:  # noqa: BLE001
            print(f"  [warn] 处理候选失败 {c.get('name')}: {type(e).__name__}: {e}")
            continue
        kind = res["kind"]
        if kind == "master":
            row = res["row"]
            master.append(row)
            print(f"  [+] 主表：{row['商家名称']}（{row['等级']} {row['总分']}，{row['城市']}）")
        elif kind == "watchlist":
            wrow = make_watch_row(res, ctx)
            watch.append(wrow)
            stats["new_watch"] += 1
            print(f"  [w] watchlist：{res['name']} — {res.get('reason', '')}")
        elif kind == "excluded":
            excl.append({"日期": today_s, "商家名称": res["name"], "城市": res.get("city", ""), "县": res.get("county", ""),
                         "业态": res.get("cuisine", ""), "排除原因": res["reason"], "详情": res.get("detail", ""),
                         "证据链接": res.get("ev_url", ""), "可复评": res.get("recheck", "否")})
            stats["new_excl"] += 1
            print(f"  [x] 排除：{res['name']} — {res['reason']}")
        elif kind == "updated":
            row = res["row"]
            row["最近更新日期"] = today_s
            stats["updated"] += 1
            stats["updated_names"].append(res["name"])
            print(f"  [~] 已在主表：{res['name']}")
        else:
            stats["skipped"] += 1
            print(f"  [-] 跳过：{res.get('reason', '')}")

    # 今日新增标记：首次发现日期 == today
    for r in master:
        r["今日新增"] = "是" if r["首次发现日期"] == today_s else "否"

    # 写回 CSV
    save_csv(LEADS_DIR / "master.csv", MASTER_COLS, master)
    save_csv(LEADS_DIR / "watchlist.csv", WATCH_COLS, watch)
    save_csv(LEADS_DIR / "excluded_log.csv", EXCL_COLS, excl)
    # 来源状态：替换本次抓取的来源，保留其他行
    fetched_names = {s["来源"] for s in statuses}
    srcs = [s for s in srcs if s.get("来源") not in fetched_names] + statuses
    save_csv(LEADS_DIR / "sources_status.csv", SRC_COLS, srcs)
    ctx["srcs"] = srcs

    # 日报
    report = build_report(ctx, stats)
    rep_path = LEADS_DIR / "daily_reports" / f"{today_s}.md"
    rep_path.parent.mkdir(parents=True, exist_ok=True)
    old = rep_path.read_text(encoding="utf-8") if rep_path.exists() else ""
    # 若同日重跑且已有「## 今日 Demo 站」段，保留它（由 review 阶段追加）
    tail = ""
    if "## 今日 Demo 站" in old:
        tail = "\n---\n\n" + old.split("## 今日 Demo 站", 1)[1].lstrip()
        tail = "## 今日 Demo 站" + tail
        report = report.rstrip() + "\n\n---\n\n" + tail
    rep_path.write_text(report, encoding="utf-8")

    # xlsx
    write_xlsx(LEADS_DIR / "master.xlsx", master, watch, excl, srcs)

    # 历史统计
    new_master = [r for r in master if r["今日新增"] == "是"]
    new_contactable = [r for r in new_master if r["首选联系渠道"] not in ("无", "", "未确认")]
    hist.setdefault("days", {})[today_s] = {
        "new_master": len(new_master), "new_contactable": len(new_contactable), "new_watch": stats["new_watch"],
        "new_excl": stats["new_excl"], "updated": stats["updated"], "backfill": backfill,
        "source_ok": sum(1 for s in statuses if s["本次状态"] == "可用"), "source_fail": sum(1 for s in statuses if s["本次状态"] != "可用"),
    }
    hist["last_run"] = now_jst().isoformat(timespec="seconds")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / "leads_history.json").write_text(json.dumps(hist, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = {"date": today_s, "new_master": len(new_master), "new_contactable": len(new_contactable), "new_watch": stats["new_watch"],
               "new_excl": stats["new_excl"], "updated": stats["updated"], "master_total": len(master), "watch_total": len(watch),
               "excl_total": len(excl), "backfill": backfill, "extract_errors": extract_errors,
               "sources": [{"name": s["来源"], "status": s["本次状态"], "got": s["本次获取内容"]} for s in statuses],
               "new_master_names": [r["商家名称"] for r in new_master]}
    (STATE_DIR / "leads_last.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in summary.items() if k not in ("sources", "new_master_names")}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
