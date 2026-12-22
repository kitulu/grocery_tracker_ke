#!/usr/bin/env python3
"""
Kenya grocery price monitor + dashboard (Naivas, Jumia, Carrefour, Quickmart).

  pip install requests beautifulsoup4
  pip install playwright && playwright install chromium   # only for Carrefour/Quickmart

  python grocery_monitor.py run          # scrape, save, alert, rebuild docs/index.html
  python grocery_monitor.py dashboard    # just rebuild docs/index.html from saved data
  python grocery_monitor.py probe URL    # show what the parser finds on one page

Open docs/index.html in your browser, or host it with GitHub Pages (see README). Phone alerts: install the free
ntfy app and `export NTFY_TOPIC=your-secret-topic`.
Schedule daily, e.g. cron:  0 7 * * *  python /path/grocery_monitor.py run
"""
import json, os, re, sqlite3, sys, time, datetime
from urllib.parse import urljoin
import requests
from bs4 import BeautifulSoup

HERE = os.path.dirname(os.path.abspath(__file__))
DB, OUT = os.path.join(HERE, "prices.db"), os.path.join(HERE, "docs", "index.html")
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

# ---------------- WHAT TO WATCH ----------------
# include: all must appear in title | any: at least one | size: one of these | exclude: none of these
# target: alert when price (KES) <= target. None = alert only on new lows.
WATCHLIST = [
    {"name": "Maize flour 2kg", "include": ["flour"], "any": ["maize", "ugali", "sifted", "jogoo", "soko", "dola", "pembe"],
     "size": ["2kg", "2 kg"], "exclude": ["wheat", "cake", "self raising"], "target": None},
    {"name": "Cooking oil 5L", "include": ["oil"], "any": ["cooking", "vegetable", "sunflower", "corn", "rina", "fresh fri", "golden drop", "masterchef", "avena"],
     "size": ["5l", "5 l", "5ltr", "5 ltr", "5 litre", "5litre", "5 litres"], "exclude": ["olive", "spray", "palm", "coconut"], "target": None},
    {"name": "Pasta", "include": [], "any": ["pasta", "spaghetti", "macaroni", "penne", "fusilli"],
     "size": [], "exclude": ["sauce"], "target": None},
]
DEAL_ALERT_PCT = 30      # phone-alert any product marked down this much (max 5 per run)

# ---------------- WHERE TO LOOK ----------------
# Naivas + Jumia verified to serve plain HTML. Carrefour/Quickmart: URLs are best guesses and
# render=True (needs Playwright). Use `probe URL` to check each one, fix URLs as needed.
def jq(q): return f"https://www.jumia.co.ke/catalog/?q={q}"
SITES = {
    "naivas": {"render": False, "pages": 3, "param": "page", "urls": [
        "https://www.naivas.online/food-cupboard/fats-oils/vegetable-oils",
        "https://www.naivas.online/food-cupboard/commodities/flour",
        "https://www.naivas.online/food-cupboard/commodities/pasta-noodles",
        "https://www.naivas.online/promos/food-cupboard-deals"]},
    "jumia": {"render": False, "pages": 2, "param": "page", "urls": [
        jq("cooking+oil+5l"), jq("maize+flour+2kg"), jq("pasta+spaghetti"), jq("supermarket+deals")]},
    "carrefour": {"render": True, "pages": 1, "param": "page", "urls": [
        "https://www.carrefour.ke/mafken/en/search?keyword=cooking+oil+5l",
        "https://www.carrefour.ke/mafken/en/search?keyword=maize+flour",
        "https://www.carrefour.ke/mafken/en/search?keyword=pasta"]},
    "quickmart": {"render": True, "pages": 1, "param": "page", "urls": [
        "https://www.quickmart.co.ke/search?q=cooking+oil+5l",
        "https://www.quickmart.co.ke/search?q=maize+flour",
        "https://www.quickmart.co.ke/search?q=pasta"]},
}

# ---------------- FETCH + PARSE ----------------
def fetch(url, render=False):
    if render:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise RuntimeError("needs Playwright (pip install playwright && playwright install chromium)")
        with sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page(user_agent=UA)
            pg.goto(url, wait_until="networkidle", timeout=60000)
            pg.wait_for_timeout(1500)
            html = pg.content()
            b.close()
            return html
    r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "en"}, timeout=30)
    r.raise_for_status()
    return r.text

PRICE = re.compile(r"(?:KES|KSh|Ksh|KSH)\.?\s*([\d,]+(?:\.\d+)?)")
SIZE = re.compile(r"(\d+(?:\.\d+)?)\s*(kgs?|gm|grams?|g|ml|ltrs?|litres?|liters?|l)\b", re.I)

def find_card(a):
    """Climb from a link to the smallest ancestor that contains a price (a product card)."""
    node = a
    for _ in range(4):
        if node is None:
            return None
        prices = PRICE.findall(node.get_text(" ", strip=True))
        if prices:
            return (node, prices) if len(prices) <= 3 else None
        node = node.parent
    return None

def card_title(node, a):
    for sel in ("h1", "h2", "h3", "h4", "[class*=name]", "[class*=title]"):
        el = node.select_one(sel)
        if el and len(el.get_text(strip=True)) > 3:
            return el.get_text(" ", strip=True)
    t = a.get_text(" ", strip=True) or a.get("title", "")
    if not t:
        img = node.find("img")
        t = img.get("alt", "") if img else ""
    return PRICE.sub("", t).strip()

def unit_price(title, price):
    m = SIZE.search(title)
    if not m:
        return None, None
    q, u = float(m[1]), m[2].lower()
    if q <= 0:
        return None, None
    if u.startswith("k"): return price / q, "kg"
    if u in ("g", "gm") or u.startswith("gram"): return price / (q / 1000), "kg"
    if u == "ml": return price / (q / 1000), "L"
    return price / q, "L"

def parse_products(html, base):
    soup, out, seen = BeautifulSoup(html, "html.parser"), [], set()
    for a in soup.find_all("a", href=True):
        if a["href"].startswith(("#", "javascript", "tel:", "mailto:")):
            continue
        card = find_card(a)
        if not card:
            continue
        node, raw = card
        title = card_title(node, a)
        if len(title) < 4 or title.lower() in seen:
            continue
        nums = [float(x.replace(",", "")) for x in raw[:2]]
        price, old = min(nums), (max(nums) if len(nums) > 1 and max(nums) > min(nums) else None)
        if price <= 0:
            continue
        up, unit = unit_price(title, price)
        seen.add(title.lower())
        out.append({"title": title, "price": price, "old": old, "unit_price": up, "unit": unit,
                    "url": urljoin(base, a["href"])})
    return out

def watch_for(title):
    t = title.lower()
    for w in WATCHLIST:
        if all(x in t for x in w["include"]) and (not w["any"] or any(x in t for x in w["any"])) \
           and (not w["size"] or any(x in t for x in w["size"])) and not any(x in t for x in w["exclude"]):
            return w["name"]
    return None

# ---------------- STORAGE + ALERTS ----------------
def db():
    c = sqlite3.connect(DB)
    c.execute("""CREATE TABLE IF NOT EXISTS prices(ts TEXT, site TEXT, watch TEXT, title TEXT, price REAL,
                 old REAL, unit_price REAL, unit TEXT, url TEXT)""")
    c.execute("CREATE TABLE IF NOT EXISTS runs(ts TEXT, site TEXT, status TEXT)")
    return c

def notify(msg):
    print(msg)
    topic = os.environ.get("NTFY_TOPIC")
    if topic:
        try:
            requests.post(f"https://ntfy.sh/{topic}", data=msg.encode(), timeout=15)
        except Exception as e:
            print("ntfy failed:", e)

def scrape():
    c, now = db(), datetime.datetime.now().isoformat(timespec="seconds")
    for sname, s in SITES.items():
        rows, err = {}, None
        for base in s["urls"]:
            for p in range(1, s["pages"] + 1):
                url = base if p == 1 else base + ("&" if "?" in base else "?") + f"{s['param']}={p}"
                try:
                    found = parse_products(fetch(url, s["render"]), url)
                except Exception as e:
                    err = str(e)[:120]
                    print(f"[{sname}] {url}: {err}")
                    break
                new = [f for f in found if f["title"].lower() not in rows]
                print(f"[{sname}] {url}: {len(found)} found, {len(new)} new")
                if not new:
                    break
                for f in new:
                    rows[f["title"].lower()] = f
                time.sleep(2)
        for f in rows.values():
            c.execute("INSERT INTO prices VALUES(?,?,?,?,?,?,?,?,?)",
                      (now, sname, watch_for(f["title"]), f["title"], f["price"], f["old"], f["unit_price"], f["unit"], f["url"]))
        status = f"{len(rows)} products" if rows else (err or "0 products - selectors/URL need tuning")
        c.execute("INSERT INTO runs VALUES(?,?,?)", (now, sname, status))
    c.commit()
    alerts(c, now)

def alerts(c, now):
    for w in WATCHLIST:
        best = c.execute("""SELECT site,title,price,COALESCE(unit_price,price) r,url FROM prices
                            WHERE ts=? AND watch=? ORDER BY r LIMIT 1""", (now, w["name"])).fetchone()
        if not best:
            continue
        prev = c.execute("SELECT MIN(COALESCE(unit_price,price)) FROM prices WHERE watch=? AND ts<?", (w["name"], now)).fetchone()[0]
        tag = "BELOW TARGET" if w["target"] and best[2] <= w["target"] else (f"NEW LOW (was {prev:.0f})" if prev and best[3] < prev else "")
        print(f"cheapest {w['name']}: KES {best[2]:.0f} @ {best[0]} - {best[1]}")
        if tag:
            notify(f"{w['name']}: KES {best[2]:.0f} at {best[0]} - {tag}\n{best[4]}")
    q = """SELECT site,title,price,old,url FROM prices WHERE ts=? AND old>price AND (old-price)*100.0/old>=?
           ORDER BY (old-price)/old DESC LIMIT 5"""
    for s, t, p, o, u in c.execute(q, (now, DEAL_ALERT_PCT)):
        notify(f"DEAL {s}: {t} KES {p:.0f} (was {o:.0f}, -{(o-p)/o:.0%})\n{u}")

# ---------------- DASHBOARD ----------------
def build_dashboard():
    c = db()
    c.row_factory = sqlite3.Row
    cur = []
    for r in c.execute("SELECT site, MAX(ts) m FROM prices GROUP BY site").fetchall():
        cur += [dict(x) for x in c.execute("SELECT * FROM prices WHERE site=? AND ts=?", (r["site"], r["m"]))]
    hist = [dict(x) for x in c.execute("""SELECT substr(ts,1,10) d, watch, site, MIN(COALESCE(unit_price,price)) v
                FROM prices WHERE watch IS NOT NULL GROUP BY d, watch, site ORDER BY d""")]
    runs = [dict(x) for x in c.execute("SELECT site, MAX(ts) ts, status FROM runs GROUP BY site")]
    data = {"generated": datetime.datetime.now().strftime("%d %b %Y %H:%M"), "watch": [w["name"] for w in WATCHLIST],
            "current": cur, "hist": hist, "runs": runs}
    blob = json.dumps(data).replace("</", "<\\/")
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    open(OUT, "w", encoding="utf-8").write(TEMPLATE.replace("__DATA__", blob))
    print("Wrote", OUT)

TEMPLATE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Grocery prices</title>
<style>
:root{--bg:#fafaf7;--card:#fff;--tx:#1d1d1b;--mu:#6b6b66;--bd:#e4e2da;--ac:#2f7d4f;--red:#c0392b;--amb:#b7791f}
@media(prefers-color-scheme:dark){:root{--bg:#161614;--card:#201f1d;--tx:#eceae3;--mu:#98968d;--bd:#34332f;--ac:#5fbf86;--red:#ef7a6d;--amb:#e0b050}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--tx);font:15px/1.45 system-ui,sans-serif;padding:16px;max-width:1100px;margin-inline:auto}
h1{font-size:22px;margin:0}h2{font-size:17px;margin:28px 0 10px}.mu{color:var(--mu);font-size:13px}
.chips,.grid{display:flex;flex-wrap:wrap;gap:8px}.chip{border:1px solid var(--bd);background:var(--card);border-radius:8px;padding:6px 10px;font-size:13px}
.grid>.card{flex:1 1 300px}.card{background:var(--card);border:1px solid var(--bd);border-radius:12px;padding:14px}
.big{font-size:26px;font-weight:650;color:var(--ac)}a{color:inherit}table{width:100%;border-collapse:collapse;font-size:14px}
th,td{text-align:left;padding:7px 8px;border-bottom:1px solid var(--bd)}th{color:var(--mu);font-weight:500;font-size:12px}
.tw{overflow-x:auto;background:var(--card);border:1px solid var(--bd);border-radius:12px}
.off{color:var(--red);font-weight:600}.num{text-align:right;white-space:nowrap}
input,select{background:var(--card);color:var(--tx);border:1px solid var(--bd);border-radius:8px;padding:7px 9px;font:inherit}
.bar{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:10px}.bad{color:var(--red)}.ok{color:var(--ac)}
</style></head><body>
<h1>Grocery prices</h1><div class="mu" id="gen"></div>
<div class="chips" id="runs" style="margin-top:10px"></div>
<h2>Your watchlist</h2><div class="grid" id="watch"></div>
<h2>Deals &amp; all products</h2>
<div class="bar"><input id="q" placeholder="Search e.g. rina, pasta" style="flex:1;min-width:180px">
<select id="st"></select><select id="off"><option value="0">Any discount</option><option value="10">10%+ off</option>
<option value="20" selected>20%+ off</option><option value="30">30%+ off</option></select>
<label class="mu" style="align-self:center"><input type="checkbox" id="wo"> watchlist only</label></div>
<div class="tw"><table><thead><tr><th>Store</th><th>Product</th><th class="num">Price</th><th class="num">Was</th>
<th class="num">Off</th><th class="num">Per unit</th></tr></thead><tbody id="rows"></tbody></table></div>
<div class="mu" id="cnt" style="margin-top:8px"></div>
<script>
const D=__DATA__;
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const kes=n=>n==null?'–':'KES '+Math.round(n).toLocaleString();
const rank=r=>r.unit_price??r.price, off=r=>r.old&&r.old>r.price?Math.round(100*(r.old-r.price)/r.old):0;
const unit=r=>r.unit_price?kes(r.unit_price)+'/'+r.unit:'–';
document.getElementById('gen').textContent='Updated '+D.generated;
document.getElementById('runs').innerHTML=D.runs.map(r=>{const bad=/^0|error|needs/.test(r.status);
 return `<div class="chip"><b>${esc(r.site)}</b> <span class="${bad?'bad':'ok'}">${esc(r.status)}</span></div>`}).join('');
function spark(name){const by={};D.hist.filter(h=>h.watch===name).forEach(h=>{by[h.d]=Math.min(by[h.d]??1e12,h.v)});
 const k=Object.keys(by).sort(),v=k.map(d=>by[d]);if(v.length<2)return '<div class="mu">Collecting history – trend appears after a few runs.</div>';
 const mn=Math.min(...v),mx=Math.max(...v),W=260,H=44,p=v.map((y,i)=>`${(i/(v.length-1)*W).toFixed(1)},${(H-4-(mx==mn?.5:(y-mn)/(mx-mn))*(H-8)).toFixed(1)}`).join(' ');
 return `<svg viewBox="0 0 ${W} ${H}" width="100%" height="${H}"><polyline fill="none" stroke="var(--ac)" stroke-width="2" points="${p}"/></svg><div class="mu">${k[0]} → ${k.at(-1)} · low ${kes(mn)}, high ${kes(mx)}</div>`}
document.getElementById('watch').innerHTML=D.watch.map(n=>{
 const rs=D.current.filter(r=>r.watch===n).sort((a,b)=>rank(a)-rank(b));
 if(!rs.length)return `<div class="card"><b>${esc(n)}</b><div class="mu">No matches in the latest run.</div></div>`;
 const best={};rs.forEach(r=>{if(!best[r.site])best[r.site]=r});const b=rs[0];
 return `<div class="card"><b>${esc(n)}</b><div class="big">${kes(b.price)}</div>
 <div class="mu">${esc(b.site)} · <a href="${esc(b.url)}" target="_blank" rel="noopener">${esc(b.title)}</a></div>
 <table style="margin:8px 0">${Object.values(best).map(r=>`<tr><td>${esc(r.site)}</td><td class="num">${kes(r.price)}</td><td class="num mu">${unit(r)}</td></tr>`).join('')}</table>${spark(n)}</div>`}).join('');
const st=document.getElementById('st');st.innerHTML='<option value="">All stores</option>'+[...new Set(D.current.map(r=>r.site))].map(s=>`<option>${esc(s)}</option>`).join('');
function draw(){const q=document.getElementById('q').value.toLowerCase(),s=st.value,m=+document.getElementById('off').value,w=document.getElementById('wo').checked;
 const rs=D.current.filter(r=>(!s||r.site===s)&&(!q||r.title.toLowerCase().includes(q))&&off(r)>=m&&(!w||r.watch)).sort((a,b)=>off(b)-off(a)||rank(a)-rank(b));
 document.getElementById('rows').innerHTML=rs.slice(0,300).map(r=>`<tr><td>${esc(r.site)}</td><td><a href="${esc(r.url)}" target="_blank" rel="noopener">${esc(r.title)}</a></td>
 <td class="num">${kes(r.price)}</td><td class="num mu">${r.old?kes(r.old):'–'}</td><td class="num off">${off(r)?'-'+off(r)+'%':''}</td><td class="num mu">${unit(r)}</td></tr>`).join('');
 document.getElementById('cnt').textContent=`Showing ${Math.min(rs.length,300)} of ${rs.length} (of ${D.current.length} scraped)`}
['q','st','off','wo'].forEach(i=>document.getElementById(i).addEventListener('input',draw));draw();
</script></body></html>"""

if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd == "run":
        scrape(); build_dashboard()
    elif cmd == "dashboard":
        build_dashboard()
    elif cmd == "probe":
        url = sys.argv[2]
        render = len(sys.argv) > 3 and sys.argv[3] == "render"
        html = fetch(url, render)
        found = parse_products(html, url)
        print(f"{len(html)} bytes, {len(found)} products")
        for f in found[:10]:
            print(" ", f["title"], "|", f["price"], "| was", f["old"], "|", f["unit_price"], f["unit"], "|", watch_for(f["title"]))
        if not found:
            open("probe.html", "w", encoding="utf-8").write(html)
            print("Nothing parsed - saved probe.html. Page is probably JS-rendered: retry with `probe URL render`.")
