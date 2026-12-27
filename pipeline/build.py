#!/usr/bin/env python3
"""任务② 云端版：新店 Demo 站建站。

选店（餐厅优先 / A或B级 / 未联系 / 尚未建站，最多 3 家，总分降序、今日新增优先）
→ Gemini 写英文文案（严格校验，编造/第一人称/价格/违禁检索词会被程序替换）
→ 调用 build_sites.py 抓 CC 图、渲染站点、刷新审核页
→ look.mjs 无头截图做版面自检（不阻塞）
→ 写 qa/<today>-build-done.json 交给审核阶段。
不发布、不联系商家、不改 master.csv 的跟进状态。
"""
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import gemini  # noqa: E402
import leads  # noqa: E402

JST = timezone(timedelta(hours=9))
DATA_DIR = Path(os.environ.get("DATA_DIR", "data")).resolve()
LEADS_DIR = Path(os.environ.get("LEADS_DIR", str(DATA_DIR / "restaurant-leads"))).resolve()
BUILDER_DATA = Path(os.environ.get("BUILDER_DATA", str(DATA_DIR / "site-builder"))).resolve()
PAGES_URL = os.environ.get("PAGES_URL", "https://hiddenriverxxx-cyber.github.io/resto-demo-queue/").strip()
LOOK_JS = REPO_ROOT / "pipeline" / "look" / "look.mjs"
LIMIT = int(os.environ.get("BUILD_LIMIT") or "3")

THEMES = {
    "green": {"bg": "#f6f1e6", "ink": "#1c2b23", "muted": "#5d6e63", "accent": "#1e6b4a", "accent_ink": "#ffffff", "line": "#e3dccb", "card": "#fffdf7"},
    "red": {"bg": "#fbf3ea", "ink": "#2a1a16", "muted": "#7a5c52", "accent": "#b23a2a", "accent_ink": "#ffffff", "line": "#ead9c9", "card": "#fffaf3"},
    "sage": {"bg": "#f4f1ea", "ink": "#26221d", "muted": "#6f665c", "accent": "#3f5a44", "accent_ink": "#ffffff", "line": "#e0dacd", "card": "#fbf9f4"},
}
MENU_NOTE = "Placeholder dishes for preview only — your real menu, prices and photos drop straight in."
HOURS_LINE = "Hours not confirmed — check Instagram before you go"

FALLBACK_QUERIES = {
    "coffee": ["espresso pouring", "latte art cup", "iced latte glass", "croissant", "coffee beans"],
    "pizza": ["wood fired pizza", "margherita pizza", "pepperoni pizza", "pizza slices table", "pizza basil leaf"],
    "viet": ["pho noodle soup", "vietnamese spring rolls", "banh mi sandwich", "vietnamese iced coffee", "fresh herb bowl"],
    "dessert": ["frozen yogurt bowl", "berry parfait", "ice cream scoop", "waffle cone", "granola bowl"],
    "bakery": ["sourdough bread loaf", "croissant", "cinnamon roll", "baguette", "cupcake"],
    "breakfast": ["breakfast burrito", "pancakes stack", "avocado toast", "egg sandwich", "orange juice glass"],
    "korean": ["korean bbq grill", "galbi meat", "kimchi side dish", "bibimbap bowl", "korean cold noodles"],
    "japanese": ["sushi nigiri plate", "ramen bowl", "udon noodles", "sashimi platter", "matcha tea"],
    "mexican": ["street tacos", "guacamole bowl", "burrito", "quesadilla", "lime cilantro"],
    "italian": ["pasta plate", "spaghetti pomodoro", "risotto bowl", "tiramisu", "garlic bread"],
    "thai": ["pad thai noodles", "thai curry bowl", "tom yum soup", "spring rolls", "mango sticky rice"],
    "burger": ["burger fries", "cheeseburger closeup", "sandwich plate", "french fries", "milkshake glass"],
    "generic": ["grilled meat plate", "fresh salad bowl", "soup bowl", "pasta plate", "dessert plate"],
}
BANNED_QUERY_WORDS = {"interior", "exterior", "storefront", "store", "front", "counter", "sign", "signage", "facade", "building", "street",
                      "kitchen", "people", "chef", "crowd", "restaurant", "cafe", "room", "patio", "terrace", "window", "door", "entrance",
                      "neon", "logo", "dining", "bar", "night", "dark", "warm", "cozy", "place", "shop", "venue", "downtown",
                      "los", "angeles", "orange", "county", "california", "santa", "monica", "hollywood", "pasadena", "long", "beach"}
FIRST_PERSON_RE = re.compile(r"\b(we|we're|we've|we'll|our|ours|us|i'm|i've|i'd|i'll|my|me)\b", re.I)


def now_jst():
    return datetime.now(JST)


def classify_cuisine(cuisine):
    c = (cuisine or "").lower()
    rules = [
        ("coffee", ("咖啡", "coffee", "espresso", "latte", "matcha", "茶饮", "奶茶", "饮品", "juice")),
        ("pizza", ("披萨", "pizza", "pizzeria")),
        ("viet", ("越南", "pho", "viet")),
        ("dessert", ("甜品", "冻酸奶", "冰淇淋", "yogurt", "ice cream", "dessert", "gelato", "蛋糕", "烘焙")),
        ("bakery", ("烘焙", "面包", "bakery", "bagel", "贝果", "pastry", "croissant")),
        ("breakfast", ("早餐", "brunch", "早午餐", "breakfast", "diner")),
        ("korean", ("韩", "korean", "bbq", "烤肉")),
        ("japanese", ("日料", "寿司", "sushi", "ramen", "拉面", "乌冬", "japanese", "丼")),
        ("mexican", ("墨西哥", "taco", "mexican", "taqueria", "burrito")),
        ("italian", ("意大利", "意餐", "italian", "pasta", "risotto")),
        ("thai", ("泰", "thai")),
        ("burger", ("汉堡", "三明治", "burger", "sandwich", "deli", "美式")),
    ]
    for key, words in rules:
        if any(w in c for w in words):
            return key
    return "generic"


def fallback_queries(cuisine):
    return FALLBACK_QUERIES[classify_cuisine(cuisine)]


COPY_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "headline": {"type": "STRING"},
        "eyebrow": {"type": "STRING"},
        "tagline": {"type": "STRING"},
        "story_heading": {"type": "STRING"},
        "about": {"type": "ARRAY", "items": {"type": "STRING"}},
        "menu": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {"tag": {"type": "STRING"}, "name": {"type": "STRING"}, "desc": {"type": "STRING"}}, "required": ["tag", "name", "desc"]}},
        "photo_queries": {"type": "ARRAY", "items": {"type": "STRING"}},
        "theme_key": {"type": "STRING", "enum": ["green", "red", "sage"]},
    },
    "required": ["headline", "eyebrow", "tagline", "story_heading", "about", "menu", "photo_queries", "theme_key"],
}

COPY_PROMPT = """你是餐厅 Demo 网站的英文文案写手。根据下面这家店的已核实事实，写一套 demo 页面文案（全英文，简洁、有质感、不夸张）。

硬性规则（违反会被程序拒绝并自动替换）：
1. 只能写下面提供的事实（店名、业态、城市、地址、开业状态/日期、证据摘要、IG 账号）。禁止编造：菜单菜品、价格（任何 $ 金额）、营业时间（几点到几点）、店主/主厨姓名、评分、奖项、评价。
2. 不许用第一人称（we / our / us / I / my / me）——这是第三方设计概念页，不是店家自述。
3. about 写 2 段，每段 25–55 词：第一段说店开在哪、卖什么；第二段写「营业时间未确认，以 Instagram 为准」之类中性说明。可以提到 "reported by ..." 来源，但不要编造细节。
4. menu 固定 3 条占位：tag 以 "Sample · " 开头（如 "Sample · Coffee"、"Sample · Pastry"）；name 用通用占位名（如 "House Latte"、"Signature Plate"），不要声称是店家真实招牌菜；desc 写占位说明（如 "Placeholder for a house drink — swap in your real menu."）。绝不写价格。
5. photo_queries：5 个英文图库检索词，全部是食物/饮品/细节特写；必须用常见、图库容易搜到的通用词（如 "frozen yogurt bowl"、"ice cream scoop"、"berry parfait"、"iced latte glass"、"matcha latte"、"croissant"、"sourdough bread loaf"），不要用过于具体的口味/配料组合词（如 "pistachio butter drizzle"）。禁止：interior / exterior / storefront / counter / sign / facade / building / street / kitchen / people / chef / restaurant / 地名 / 年份 / 任何数字。
6. headline：2–7 个英文单词的 hero 大标题，只写核实事实（如 "Coffee in Santa Monica"、"Pho, now open in Laguna Niguel"）；拿不准就用店名。
7. eyebrow：格式 "<街区/城市>, California · <菜系英文>"（如 "Santa Monica, California · Specialty Coffee"）。
8. tagline：一句 12–22 词的英文副标题，只写事实。
9. story_heading：一句 4–9 词的英文小标题。
10. theme_key：从 green / red / sage 中选一个最贴近业态的（green=越南/亚洲菜/清新；red=披萨/意餐/暖色；sage=咖啡/烘焙/健康轻食）。

只输出 JSON。"""


def clean_en(s, limit=500):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s[:limit]


def has_bad_claim(s):
    low = (s or "").lower()
    if "$" in low or "€" in low or "£" in low:
        return True
    if re.search(r"\b\d{1,2}(:\d{2})?\s*(am|pm)\b", low) or "open 7 days" in low or "open daily" in low:
        return True
    if FIRST_PERSON_RE.search(low):
        return True
    if any(w in low for w in ("best in", "award", "michelin", "rated", "yelp", "#1 ")):
        return True
    return False


def clean_photo_query(q):
    q = re.sub(r"[^a-z ]+", " ", (q or "").lower())
    q = re.sub(r"\s+", " ", q).strip()
    if not q or len(q) < 4 or len(q.split()) > 4:
        return None
    if any(w in BANNED_QUERY_WORDS for w in q.split()):
        return None
    if any(ch.isdigit() for ch in q):
        return None
    return q


def sanitize_copy(res, lead):
    """把 Gemini 返回的文案按硬规则清洗；不合格字段用安全兜底值。"""
    name = lead["商家名称"]
    city = (lead.get("城市") or "Los Angeles").split("(")[0].strip()
    cuisine = lead.get("业态") or ""
    issues = []
    fb_q = fallback_queries(cuisine)

    headline = clean_en(res.get("headline"), 80)
    if not headline or len(headline.split()) > 8 or has_bad_claim(headline) or any(ch.isdigit() for ch in headline):
        headline = name
        issues.append("headline 兜底")
    eyebrow = clean_en(res.get("eyebrow"), 90)
    if "california" not in eyebrow.lower() or "·" not in eyebrow or has_bad_claim(eyebrow):
        eyebrow = f"{city}, California"
        issues.append("eyebrow 兜底")
    tagline = clean_en(res.get("tagline"), 180)
    if len(tagline) < 15 or len(tagline) > 220 or has_bad_claim(tagline):
        tagline = f"{name} is a new spot in {city}, California."
        issues.append("tagline 兜底")
    story_heading = clean_en(res.get("story_heading"), 90)
    if len(story_heading) < 6 or has_bad_claim(story_heading):
        story_heading = f"A new spot in {city}."
        issues.append("story_heading 兜底")

    about = []
    for p in (res.get("about") or [])[:3]:
        p = clean_en(p, 500)
        if len(p) >= 25 and not has_bad_claim(p):
            about.append(p)
    if len(about) < 2:
        addr = (lead.get("地址") or "").strip()
        p1 = f"{name} is a new spot in {city}, California" + (f", at {addr}." if addr and addr != "未确认" else ".")
        p2 = "Hours are not confirmed here — check the restaurant's Instagram before you go."
        about = [p1, p2]
        issues.append("about 兜底")

    menu = []
    for m in (res.get("menu") or [])[:3]:
        if not isinstance(m, dict):
            continue
        tag = clean_en(m.get("tag"), 40).replace("Sample · ", "").replace("Sample - ", "").strip() or "Menu"
        mname = clean_en(m.get("name"), 60)
        mdesc = clean_en(m.get("desc"), 160)
        if not mname or not mdesc or has_bad_claim(mdesc) or has_bad_claim(mname) or "$" in mdesc:
            continue
        menu.append({"tag": f"Sample · {tag}", "name": mname, "desc": mdesc})
    if len(menu) < 3:
        defaults = [
            {"tag": "Sample · Signature", "name": "Signature Plate", "desc": "Placeholder for the dish this spot is known for — swap in the real menu."},
            {"tag": "Sample · Drink", "name": "House Drink", "desc": "Placeholder for a house drink — your real list goes here."},
            {"tag": "Sample · Sweet", "name": "Something Sweet", "desc": "Placeholder for a dessert or side — edit with your real menu."},
        ]
        menu = (menu + defaults)[:3]
        issues.append("menu 兜底")

    queries = []
    for q in res.get("photo_queries") or []:
        cq = clean_photo_query(q)
        if cq and cq not in queries:
            queries.append(cq)
    i = 0
    while len(queries) < 5:
        cand = fb_q[i % len(fb_q)]
        i += 1
        if cand not in queries:
            queries.append(cand)
        if i > 20:
            break
    queries = queries[:5]
    if len(queries) < 5:
        issues.append("photo_queries 兜底")
    theme_key = res.get("theme_key") if res.get("theme_key") in THEMES else "sage"
    return {
        "headline": headline, "eyebrow": eyebrow, "tagline": tagline, "story_heading": story_heading,
        "about": about, "menu": menu, "photo_queries": queries, "theme_key": theme_key,
    }, issues


def write_copy(lead, slug, content, log=print):
    facts = {
        "店名": lead["商家名称"], "业态(中文)": lead.get("业态", ""), "城市": lead.get("城市", ""), "地址": lead.get("地址", ""),
        "开业状态": lead.get("开业状态", ""), "开业日期": lead.get("预计或实际开业日期", ""),
        "证据摘要(中文，仅供理解事实)": lead.get("开业证据摘要", "")[:700],
        "建议切入点(中文，仅供理解卖点)": lead.get("建议切入点", "")[:300],
        "Instagram": lead.get("Instagram 链接", ""), "官网状态": lead.get("官网状态", ""),
    }
    prompt = COPY_PROMPT + "\n\n已核实事实：\n" + json.dumps(facts, ensure_ascii=False, indent=2)
    res = gemini.generate_json(prompt, COPY_SCHEMA, max_tokens=4096, temperature=0.4, tag=f"copy-{slug}")
    copy, issues = sanitize_copy(res, lead)
    status = lead.get("开业状态", "")
    opening = "Opening soon · hours unconfirmed" if "即将" in status else "Newly opened · hours unconfirmed"
    phone = ""
    raw_phone = lead.get("电话", "")
    if raw_phone and raw_phone[0].isdigit():
        phone = raw_phone
    cfg = {
        "match": lead["商家名称"],
        "name": lead["商家名称"],
        "headline": copy["headline"],
        "eyebrow": copy["eyebrow"],
        "tagline": copy["tagline"],
        "story_heading": copy["story_heading"],
        "about": copy["about"],
        "menu": copy["menu"],
        "menu_note": MENU_NOTE,
        "hours_line": HOURS_LINE,
        "status_line": opening,
        "phone": phone,
        "order_extra": "",
        "photo_queries": copy["photo_queries"],
        "theme": THEMES[copy["theme_key"]],
        "pitch": (lead.get("建议切入点") or "").strip(),
    }
    log(f"  [copy] {slug}: 文案清洗问题={issues or '无'}; queries={copy['photo_queries']}")
    return cfg


def pick_leads(master, content, sites, held):
    built = [cfg.get("match", "") for cfg in content.values() if cfg.get("match")] + [r.get("商家名称", "") for r in sites if r.get("商家名称")]
    held_names = list(held.keys()) + [v.get("name", "") for v in held.values() if isinstance(v, dict)]
    out = []
    for r in master:
        if r.get("名单分区") != "餐厅优先":
            continue
        if r.get("等级") not in ("A", "B"):
            continue
        if r.get("跟进状态") != "未联系":
            continue
        nm = r.get("商家名称", "")
        if any(leads.names_same(nm, b) for b in built if b):
            continue
        if any(leads.names_same(nm, h) for h in held_names if h):
            continue
        out.append(r)
    out.sort(key=lambda r: (0 if r.get("今日新增") == "是" else 1, -int(r.get("总分") or 0)))
    return out[:LIMIT]


def run_look(slug, log=print):
    if not LOOK_JS.exists():
        return {"ok": False, "error": "look.mjs 不存在"}
    chrome = os.environ.get("CHROME_PATH", "").strip()
    if not chrome or not Path(chrome).exists():
        return {"ok": False, "error": "未找到 Chrome（CHROME_PATH 未设置或不存在），跳过截图"}
    env = dict(os.environ)
    env["CHROME_PATH"] = chrome
    cmd = ["node", str(LOOK_JS), f"dist/sites/{slug}/index.html", "--kind", "place", "--full", "--name", f"{slug}-qa"]
    try:
        r = subprocess.run(cmd, cwd=str(BUILDER_DATA), env=env, capture_output=True, text=True, timeout=240)
        out_dir = BUILDER_DATA / ".taste-skill" / "look" / f"{slug}-qa"
        ok = (out_dir / "overview.jpg").exists()
        tail = ((r.stdout or "") + (r.stderr or ""))[-500:]
        log(f"  [look] {slug}: {'ok' if ok else 'fail'} rc={r.returncode} {tail.splitlines()[-1] if tail else ''}")
        return {"ok": ok, "returncode": r.returncode, "tail": tail, "dir": str(out_dir)}
    except Exception as e:  # noqa: BLE001
        log(f"  [look] {slug}: 异常 {type(e).__name__}: {e}")
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def main():
    today_s = now_jst().strftime("%Y-%m-%d")
    print(f"=== build run {today_s} {now_jst().strftime('%H:%M JST')} ===")
    master = leads.load_csv(LEADS_DIR / "master.csv", leads.MASTER_COLS)
    sites = leads.load_csv(BUILDER_DATA / "sites.csv", ["slug", "商家名称", "等级", "总分", "城市", "业态", "首选联系渠道", "首选联系链接", "电话", "demo_path", "demo_url", "built_at", "review_status", "notes"])
    content_path = BUILDER_DATA / "content.json"
    content_all = json.loads(content_path.read_text(encoding="utf-8")) if content_path.exists() else {"leads": {}}
    content = content_all.setdefault("leads", {})
    held_path = BUILDER_DATA / "qa" / "held.json"
    held = json.loads(held_path.read_text(encoding="utf-8")) if held_path.exists() else {}
    if not isinstance(held, dict):
        held = {}

    picks = pick_leads(master, content, sites, held)
    print(f"[pick] 候选 {len(picks)} 家：" + "、".join(f"{r['商家名称']}({r['总分']}{r['等级']})" for r in picks) if picks else "[pick] 没有符合条件的新店")

    built_now = []
    for r in picks:
        name = r["商家名称"]
        base_slug = leads.slugify(name)
        slug = base_slug
        i = 2
        while slug in content:
            slug = f"{base_slug}-{i}"
            i += 1
        print(f"[build] {slug} <- {name}")
        try:
            cfg = write_copy(r, slug, content)
        except Exception as e:  # noqa: BLE001
            print(f"  [error] 文案生成失败 {slug}: {type(e).__name__}: {e}")
            continue
        content[slug] = cfg
        content_path.write_text(json.dumps(content_all, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        built_now.append({"slug": slug, "name": name, "status": "待审核"})

    # 生成站点（即使没有新店也跑一次以刷新审核页 / demo_url）
    env = dict(os.environ)
    env["BUILDER_DATA"] = str(BUILDER_DATA)
    env["LEADS_DIR"] = str(LEADS_DIR)
    env["TEMPLATE_DIR"] = str(HERE / "site-builder" / "templates")
    cmd = [sys.executable, str(HERE / "site-builder" / "build_sites.py"), "--base-url", PAGES_URL]
    if built_now:
        cmd += ["--only", ",".join(b["slug"] for b in built_now)]
    print("[run] " + " ".join(cmd))
    r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=900)
    print((r.stdout or "")[-3000:])
    if r.returncode != 0:
        print((r.stderr or "")[-1500:])

    # 照片不足 3 张时：给空图位换成通用食物检索词，自动补抓一次
    retry_slugs = []
    for b in built_now:
        slug = b["slug"]
        site_dir = BUILDER_DATA / "dist" / "sites" / slug
        assets = site_dir / "assets"
        have = {int(m.group(1)) for p in (assets.glob("photo*.*") if assets.exists() else []) if (m := re.match(r"photo(\d+)\.", p.name))}
        if len(have) < 3 and slug in content:
            fb = fallback_queries(content[slug].get("name", "") + " " + content[slug].get("eyebrow", ""))
            qs = list(content[slug].get("photo_queries") or [])
            changed = False
            for i in range(5):
                if i not in have:
                    cand = fb[i % len(fb)]
                    cur = qs[i] if i < len(qs) else None
                    if cur != cand:
                        while len(qs) <= i:
                            qs.append(cand)
                        qs[i] = cand
                        changed = True
            if changed:
                content[slug]["photo_queries"] = qs[:5]
                content_path.write_text(json.dumps(content_all, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                retry_slugs.append(slug)
                print(f"  [photos] {slug} 仅 {len(have)}/5，换通用检索词补抓：{qs[:5]}")
    if retry_slugs:
        cmd2 = [sys.executable, str(HERE / "site-builder" / "build_sites.py"), "--base-url", PAGES_URL, "--only", ",".join(retry_slugs), "--rebuild"]
        r2 = subprocess.run(cmd2, env=env, capture_output=True, text=True, timeout=900)
        print((r2.stdout or "")[-1500:])
        if r2.returncode != 0:
            print((r2.stderr or "")[-800:])

    look = {}
    for b in built_now:
        res = run_look(b["slug"])
        look[b["slug"]] = {k: v for k, v in res.items() if k != "dir"}

    qa_dir = BUILDER_DATA / "qa"
    qa_dir.mkdir(parents=True, exist_ok=True)
    done = {"date": today_s, "generated_at": now_jst().isoformat(timespec="seconds"), "built": built_now, "look": look}
    (qa_dir / f"{today_s}-build-done.json").write_text(json.dumps(done, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[done] 新建 {len(built_now)} 家：" + ", ".join(b["slug"] for b in built_now))
    return 0


if __name__ == "__main__":
    sys.exit(main())
