"""Pokémon / Riftbound restock watcher for Romanian shops.

Runs in a loop on the Oracle server (loop.sh), checks each shop in shops.json and
sends a Telegram message when a product is NEW, BACK IN STOCK or CHEAPER.

Env vars:
  TELEGRAM_TOKEN    - bot token from @BotFather
  TELEGRAM_CHAT_ID  - your chat id (see SETUP.md)
  REPORT=1          - send a summary of what every shop returned (for testing)
  DRY_RUN=1         - print messages instead of sending them
  PROXY_URL         - http://user:pass@host:port, used only by shops with "use_proxy": true
"""

import html
import json
import os
import random
import re
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from zoneinfo import ZoneInfo
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup

HERE = os.path.dirname(os.path.abspath(__file__))
SHOPS_FILE = os.path.join(HERE, "shops.json")
STATE_FILE = os.environ.get("STATE_FILE", os.path.join(HERE, "state", "state.json"))

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
TIMEOUT = 25

KEYWORD = re.compile(r"pok[eé]\u0301?mon|\bpkm\b|\bptcg\b|riftbound|league of legends", re.I)

# What a product is. Order matters: see classify().
GRADED = re.compile(r"\b(?:psa|cgc|bgs|sgc|ace|graad|tag|gg|beckett)\b[^|]{0,14}?\b\d{1,2}(?:\.5)?\b|"
                    r"\bgraded\b[^|]{0,14}?\b\d{1,2}(?:\.5)?\b", re.I)
ACCESSORY = re.compile(r"^up - |alcove|suport de joac|sleeve|top ?loader|binder|\balbum|portofoliu|portofolio|portfolio|playmat|deck ?box|"
                       r"card ?case|acrylic|acrilic|magnetic|protec[tț]i|one[- ]touch|card saver|"
                       r"\bdice\b|\bzaruri\b|divider|pagini|buzunare|depozitare|storage|carcas", re.I)
TCG_SEALED = re.compile(r"booster|elite trainer|\betb\b|blister|\bdecks?\b|\btins?\b|ultra[- ]premium|"
                        r"super[- ]premium|premium collection|starter|\bpack\b|\bpachet|\btcg\b|"
                        r"trading card game|build (?:and|&) battle|\bchest\b|trainer kit|pre-?rift|"
                        r"pre-?release|event kit|showdown|poster collection|figure (?:collection|box)|"
                        r"c[aă]r[tț]i de joc|cartona[sș]e|colec[tț]i[ae] de postere|holiday calendar|"
                        r"toolkit|\bvault\b|proving grounds", re.I)
MERCH = re.compile(r"rucsac|ghiozdan|backpack|\bgeant|\bbag\b|\bpenar|portofel|wallet|\bplu[sș]\b|plush|"
                   r"jucari|figurin|\bfigure|statuet|tricou|t-shirt|hanorac|hoodie|[sș]apc[aă]|\bcan[aă]\b|"
                   r"\bcani\b|\bmug\b|sticl[aă]|bottle|puzzle|lego|construx|stavebnice|\blamp|\bceas|"
                   r"\bpern[aă]|pillow|costum|pijama|[sș]osete|caiet|agend[aă]|breloc|keychain|poster|"
                   r"diecast|\bmagnet\b|benzi desenate|manga|\bcarte\b|jocuri? de societate|board game|funko|"
                   r"\bcap\b|de construit|\bpiese\b|joc interactiv|guess who|labyrinth|\bbol\b|ceramic|"
                   r"p[aă]tur[aă]|creioane|c[aă]ciul|cizme|bluz[aă]|e[sș]arf|pantaloni|cool club|lenjerie|"
                   r"prosop|halat|\d\s*(?:cm|ml)\b", re.I)
WEAK_SEALED = re.compile(r"collection|colec[tț]i[ae]|bundle|display|premium|\bbox\b|cutie|tcg", re.I)
SET_CODE = re.compile(r"\b[A-Z][A-Z0-9]{1,4} \d{2,3}\b")    # "EVS 111", "S12A 234"
SINGLE = re.compile(r"#\s?\d{1,3}\b|\b\d{1,3}/\d{2,3}\b|\([a-z0-9-]{2,8} \d{1,3}\)|"
                    r"[-|] ?(?:nm|lp|mp|hp)\b|\b(?:holo|reverse|illustration rare|full art)\b", re.I)
KIND_LABEL = {"sealed": "📦 Sealed", "single": "🃏 Single", "graded": "💎 Graded",
              "accessory": "🧰 Accessory", "unsure": "❔ Not sure what this is"}
PRICE = re.compile(r"\d[\d.,]*\s*(?:lei|ron|eur|€)(?![a-z])|(?<![a-z])(?:lei|ron|eur|€)\s*\d", re.I)
OOS = re.compile(r"stoc epuizat|epuizat|indisponibil|out of stock|sold out|"
                 r"nu (?:este|e)(?: momentan)? [iî]n stoc|vyprod[aá]no|stoc 0\b|"
                 r"currently unavailable|notify me|anun[tț][aă]-m[aă]", re.I)
PRE = re.compile(r"precomand|pre-?order|pre-comand", re.I)
INSTOCK = re.compile(r"[iî]n stoc|adaug[aă] [iî]n co[sș]|add to cart|skladem|stoc limitat|"
                     r"ultimele buc", re.I)

# Prices in a product card that are NOT what you pay: left out before reading the card.
RON_AMOUNT = r"\d[\d.,]*\s*(?:lei|ron)\b"
PRICE_NOISE = re.compile(
    rf"{RON_AMOUNT}\s*(?:\(?\s*(?:f[aă]r[aă]|excl\w*|ex\.?|\+)\s*tva|/\s*(?:lun[aă]|rat[aă]))"   # "155 Lei fără TVA"
    rf"|(?:economise[sș]ti|salvezi|reducere|discount|transport|livrare|peste|minim|rate?)\b"
    rf"[^\d]{{0,25}}{RON_AMOUNT}"                                     # "economisești 20 lei"
    rf"|(?<!\S)[-−–]{RON_AMOUNT}", re.I)                              # "-20 lei"
RON_PRICE = re.compile(r"(\d[\d.,]*)\s*(?:lei|ron)\b|\b(?:lei|ron)\s*(\d[\d.,]*)", re.I)

# "1 028 Lei" (Fyft): a space as the thousands separator, only right before the currency
SPACED_THOUSANDS = re.compile(r"(?<![\d.,])(\d{1,3})[ \u00a0\u202f](\d{3}(?:[.,]\d{1,2})?\s*(?:lei|ron|eur\b|€))", re.I)
EUR_PRICE = re.compile(r"(\d[\d.,]*)\s*(?:eur\b|€)|(?:\beur|€)\s*(\d[\d.,]*)", re.I)

STORE_ONLY = re.compile(r"disponibil [iî]n loca[tț]ii", re.I)

PRICE_DROP_MIN_PCT = 3     # smaller changes are usually rounding or currency updates
PRICE_DROP_MIN_LEI = 2
SINGLE_DROP_MIN_PCT = 10   # card prices move all the time, so singles need a bigger change
SINGLE_DROP_MIN_LEI = 20
SINGLE_MIN_PRICE = 50      # singles cheaper than this are tracked but never alerted
SUSPECT_DROP_PCT = 60      # a drop this big must show up in 2 runs (could be a misread page)
MAX_DROP_ALERTS = 5        # more drops than this from one shop arrive as one list
DROP_LIST_LINES = 20
PRICE_REPEAT_HOURS = 24    # a price bouncing up and down alerts once a day, not every bounce
RESTOCK_REPEAT_HOURS = 12  # same product back in stock again: alert at most once per 12 hours

READER_VERSION = 4         # bump when the shop readers change: every shop re-learns silently once
MIN_PAGE_DELAY = 1.5       # seconds between pages of one shop, on top of its own "delay"
MAX_EXTRA_PAGES = 30       # safety limit for "paged_urls"
INERTIA = {}               # site build ids, kept in the saved state
PAGE_STATS = {}            # (shop name, page) -> items found, or -1 on error
SKIPPED_PAGES = set()      # (shop name, page) of "slow_urls" left out this round (not due yet)
PARTIAL_SHOPS = set()      # shops that left out a slow page this round: not a complete read
SLOW_LOCK = threading.Lock()
PAGES_BAD_BEFORE_WARNING = 360  # ~6 hours of failed 1-minute runs for one page: short outages aren't news
DAILY_HOUR = 9             # daily health report, Romanian time
MISSES_FOR_GONE = 3        # runs an item must be missing before "reappear" counts
FAILS_BEFORE_WARNING = 360  # kept for reference; shop outages now warn after 6 hours by the clock
MAX_ALERTS_PER_SHOP = 12


# ---------------------------------------------------------------- helpers

def clean(text):
    return re.sub(r"\s+", " ", html.unescape(text or "")).strip()


LANG_PREFIX = re.compile(r"^(?:/(?:en|ro|hu|de|fr))+(?=/)", re.I)   # all of /ro/ro/... at once


def norm_url(url):
    """Stable product key: same product = same key, whatever link form the shop used
    (http/https, www, /en/ language prefix, trailing slash, query string)."""
    p = urlsplit(url)
    path = LANG_PREFIX.sub("", p.path).rstrip("/") or "/"
    return urlunsplit(("https", p.netloc.lower().replace("www.", ""), path, "", ""))


def avail_from_text(text):
    """True / False / None (unknown) + preorder flag, from visible card text."""
    pre = bool(PRE.search(text))
    if OOS.search(text):
        return False, pre
    if pre or INSTOCK.search(text):
        return True, pre
    return None, pre


def avail_from_schema(value):
    v = str(value or "").rsplit("/", 1)[-1].lower()
    if not v:
        return None, False
    if v in ("outofstock", "soldout", "discontinued"):
        return False, False
    if v in ("preorder", "presale", "backorder"):
        return True, True
    return True, False


def to_price(value):
    """Number from a shop's price: 56.69, "1.019,92", "1,199.90", "375,00", "1.200"."""
    if isinstance(value, (int, float)):
        return float(value) if value > 0 else None
    t = re.sub(r"[^\d.,]", "", str(value or "")).strip(".,")
    if not t:
        return None
    last = max(t.rfind("."), t.rfind(","))
    if last >= 0 and len(t) - last - 1 in (1, 2):      # the last separator is the decimal one
        t = re.sub(r"[.,]", "", t[:last]) + "." + t[last + 1:]
    else:
        t = re.sub(r"[.,]", "", t)
    try:
        return float(t) or None
    except ValueError:
        return None


def prices_from_text(text, pattern=RON_PRICE):
    """(current price, crossed-out price) from a product card's visible text.
    Shops print the two in either order, so the lower one is what you pay."""
    text = SPACED_THOUSANDS.sub(r"\1\2", PRICE_NOISE.sub(" ", text))
    found = [to_price(a or b) for a, b in pattern.findall(text)]
    found = sorted({p for p in found if p})
    if not found:
        return None, None
    old = found[-1] if len(found) > 1 and found[0] >= found[-1] * 0.2 else None
    return found[0], old


def pause(shop):
    """A person doesn't open pages at fixed intervals, and neither should the bot."""
    time.sleep(max(shop.get("delay") or 0, MIN_PAGE_DELAY) * random.uniform(0.7, 1.6))


def classify(title, url="", hint=None):
    """sealed / single / graded / accessory / merch (dropped) / unsure (reported, and marked).
    "hint" is what the shop's page says it lists. Graded wins, since it's in the title."""
    if GRADED.search(title):
        return "graded"
    if hint:
        return hint
    path = urlsplit(url).path.lower()
    if "graded" in path:
        return "graded"
    if re.search(r"singles|raw-cards|tcg-cards/|(?:^|/)carti-(?:raw|riftbound|pokemon)", path):
        return "single"
    if ACCESSORY.search(title):
        return "accessory"
    if TCG_SEALED.search(title):
        return "sealed"
    if MERCH.search(title):
        return "merch"
    if SINGLE.search(title) or SET_CODE.search(title):
        return "single"
    if re.search(r"\bpromo card\b|\bcard$", title, re.I):
        return "single"
    return "sealed" if WEAK_SEALED.search(title) else "unsure"


def hint_for(shop, url):
    """The product type a shop's page lists, from "kinds": {"part of the url": "single"}."""
    return next((k for part, k in (shop.get("kinds") or {}).items() if part in url), None)


def make_session():
    s = requests.Session()
    s.headers.update({
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "ro-RO,ro;q=0.9,en-US;q=0.8,en;q=0.7",
        "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "sec-ch-ua": '"Chromium";v="130", "Google Chrome";v="130", "Not?A_Brand";v="99"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
    })
    return s


def get(session, url, as_json=False):
    r = session.get(url, timeout=TIMEOUT,
                    headers={"Accept": "application/json"} if as_json else None)
    r.raise_for_status()
    if not as_json:
        return r.text
    try:
        return r.json()
    except ValueError:
        head = " ".join(r.text[:300].split())
        raise ValueError(f"not JSON (HTTP {r.status_code}, {r.headers.get('content-type')}, "
                         f"{len(r.text)} bytes, server={r.headers.get('server')}): {head}")


# ---------------------------------------------------------------- readers

def read_shopify(session, shop):
    base = shop["base"].rstrip("/")
    items, errors = {}, []

    def add(p, require_keyword):
        tags = p.get("tags") or []
        tags = " ".join(tags) if isinstance(tags, list) else str(tags)
        blob = " ".join([p.get("title", ""), p.get("product_type", ""),
                         p.get("vendor", ""), tags])
        if require_keyword and not KEYWORD.search(blob):
            return
        variants = p.get("variants") or [{}]
        buyable = [v for v in variants if v.get("available")] or variants
        cheapest = min(buyable, key=lambda v: to_price(v.get("price")) or float("inf"))
        url = norm_url(f"{base}/products/{p['handle']}")
        items[url] = {
            "title": clean(p.get("title")),
            "url": f"{base}/products/{p['handle']}",
            "price": cheapest.get("price"),
            "old": cheapest.get("compare_at_price"),
            "available": any(v.get("available") for v in variants),
            "preorder": bool(PRE.search(p.get("title", "") + " " + tags)),
        }

    kw_colls = set(shop.get("filter_collections", []))
    sources = [(f"{base}/collections/{c}/products.json", c in kw_colls)
               for c in shop.get("collections", [])]
    if shop.get("scan_all"):
        sources.append((f"{base}/products.json", True))
    for src, need_kw in sources:
        before = len(items)
        failed = False
        for page in range(1, int(shop.get("max_pages", 2)) + 1):
            try:
                data = get(session, f"{src}?limit=250&page={page}", as_json=True)
            except Exception as e:  # noqa: BLE001
                errors.append(f"{src}: {e}")
                failed = page == 1
                break
            prods = data.get("products", [])
            for p in prods:
                add(p, need_kw)
            if len(prods) < 250:
                break
        PAGE_STATS[(shop["name"], src)] = -1 if failed else len(items) - before
    return items, errors, len(sources)


def read_woo(session, shop):
    base = shop["base"].rstrip("/")
    items, errors = {}, []
    per_page = int(shop.get("per_page", 100))
    for page in range(1, int(shop.get("max_pages", 2)) + 1):
        url = (f"{base}/wp-json/wc/store/v1/products?per_page={per_page}&page={page}"
               f"&orderby=date&order=desc"
               f"&_fields=id,name,permalink,prices,is_in_stock,is_on_backorder,categories")
        try:
            data = get(session, url, as_json=True)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{url}: {e}")
            if page == 1:
                PAGE_STATS[(shop["name"], base + " (product feed)")] = -1
            break
        if page == 1:
            PAGE_STATS[(shop["name"], base + " (product feed)")] = len(data)
        for p in data:
            cats = " ".join(c.get("name", "") for c in p.get("categories", []))
            name = clean(p.get("name"))
            if not KEYWORD.search(f"{name} {cats}"):
                continue
            prices = p.get("prices") or {}
            unit = 10 ** int(prices.get("currency_minor_unit", 2))
            price = int(prices["price"]) / unit if prices.get("price") else None
            regular = int(prices["regular_price"]) / unit if prices.get("regular_price") else None
            items[norm_url(p["permalink"])] = {
                "title": name,
                "url": p["permalink"],
                "price": price,
                "old": regular,
                "available": bool(p.get("is_in_stock")),
                "preorder": bool(p.get("is_on_backorder")) or bool(PRE.search(name)),
            }
        if len(data) < per_page:
            break
    return items, errors, 1


def jsonld_products(soup, page_url):
    found = []

    def walk(node):
        if isinstance(node, list):
            for n in node:
                walk(n)
            return
        if not isinstance(node, dict):
            return
        types = node.get("@type")
        types = types if isinstance(types, list) else [types]
        if "Product" in types:
            offers = node.get("offers") or {}
            if isinstance(offers, list):
                offers = offers[0] if offers else {}
            url = node.get("url") or offers.get("url")
            if url and node.get("name"):
                a, pre = avail_from_schema(offers.get("availability"))
                found.append({
                    "title": clean(node["name"]),
                    "url": urljoin(page_url, url),
                    "price": offers.get("price") or offers.get("lowPrice"),
                    "available": a,
                    "preorder": pre or bool(PRE.search(node["name"])),
                })
        for v in node.values():
            if isinstance(v, (dict, list)):
                walk(v)

    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            walk(json.loads(tag.string or tag.get_text() or "null"))
        except (ValueError, TypeError):
            continue
    return found


def card_of(a, page_url, pattern=None):
    """Climb from a product link to its product card, stopping before the
    element that also contains other products."""
    def key(x):
        return norm_url(urljoin(page_url, x.get("href")))

    def is_product(x):
        return pattern.search(urlsplit(key(x)).path) if pattern else x.find("img")

    href = key(a)
    card = a
    for _ in range(6):
        parent = card.parent
        if parent is None or len(clean(parent.get_text(" "))) >= 400:
            break
        others = {key(x) for x in parent.find_all("a", href=True) if is_product(x)}
        others.discard(href)
        if others:
            break
        card = parent
    return card


SKU_PREFIX = re.compile(r"^[0-9a-f]{10,}\s+")


def title_of(a, card):
    name = card.select_one("a.name")           # Fyft: image names are camera file names
    if name and len(clean(name.get_text(" "))) > 5:
        return clean(name.get_text(" "))
    img = a.find("img")
    for cand in (a.get("title"), img.get("alt") if img else None):
        cand = SKU_PREFIX.sub("", clean(cand))
        if len(cand) > 5 and " " in cand:      # "boosterbox" is a file name, not a title
            return cand
    for h in card.find_all(["h2", "h3", "h4", "h5"]):
        t = clean(h.get_text(" "))
        if len(t) > 5:
            return t
    t = clean(a.get_text(" "))
    if len(t) > 5:
        return t
    t = PRICE.sub("", clean(card.get_text(" ")))
    return t[:120]


def html_products(soup, page_url, link_regex=None):
    host = urlsplit(page_url).netloc.replace("www.", "")
    out = {}
    pattern = re.compile(link_regex) if link_regex else None
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        full = urljoin(page_url, href)
        if host not in urlsplit(full).netloc:
            continue
        if pattern:
            if not pattern.search(urlsplit(full).path):
                continue
        elif not a.find("img") or len(clean(a.get_text(" "))) > 200:
            continue
        card = card_of(a, page_url, pattern)
        text = clean(card.get_text(" "))
        # a picture link is a product if its card has a price or a buy/stock label
        # (shops often hide the price of sold-out or pre-order items)
        av, pre = avail_from_text(text)
        if not pattern and (len(text) >= 400 or not (PRICE.search(text) or av is not None or pre)):
            continue
        key = norm_url(full)
        if key == norm_url(page_url) or key in out:
            continue
        title = title_of(a, card)
        if not title and pattern:
            title = urlsplit(full).path.rsplit("/", 1)[-1].replace("-", " ")
        price, old = prices_from_text(text)
        cur = None
        if not price:      # some shops show euros to visitors outside Romania
            price, old = prices_from_text(text, EUR_PRICE)
            cur = "€" if price else None
        out[key] = {"title": title, "url": full, "price": price, "old": old, "cur": cur,
                    "available": av, "preorder": pre, "card": text[:200]}
    return out

PRESTA_KEYS = {}
PRESTA_KEY_RE = re.compile(r'"secure_key"\s*:\s*"([a-f0-9]{16,})"')


def fetch_listing(session, shop, url):
    """A list page. URLs with {KEY} are a PrestaShop filter request (Regatul's "In stoc"
    filter): it needs the shop's public filter key, which every page of the shop carries,
    so the bot takes it from a plain page of the same shop read earlier in the round."""
    if "{KEY}" not in url:
        page = get(session, url)
        m = PRESTA_KEY_RE.search(page)
        if m:
            PRESTA_KEYS[shop["name"]] = m.group(1)
        return page
    key = PRESTA_KEYS.get(shop["name"])
    if not key:
        raise ValueError("filter key not found (a plain page of this shop must be read first)")
    parts, n = [], 1
    while n <= 5:
        data = get(session, url.replace("{KEY}", key) + (f"&p={n}" if n > 1 else ""), as_json=True)
        parts.append(data.get("rendered_products") or "")
        pg = data.get("pagination") or {}
        if int(pg.get("items_shown_to") or 0) >= int(pg.get("total_items") or 0):
            break
        n += 1
        pause(shop)
    return "<html><body>" + "".join(parts) + "</body></html>"


def read_html_page(session, shop, url, track=True, template=None):
    """Products on one page, or None if it couldn't be read. Raises nothing."""
    try:
        page = fetch_listing(session, shop, url)
    except Exception as e:  # noqa: BLE001
        code = e.response.status_code if isinstance(e, requests.HTTPError) and e.response is not None else 0
        return {"gone": code == 404, "slow_down": code in (403, 429, 503), "error": f"{url}: {e}"}
    soup = BeautifulSoup(page, "html.parser")
    found = {}
    if not shop.get("link_regex"):
        for p in jsonld_products(soup, url):
            found[norm_url(p["url"])] = p
    for k, v in html_products(soup, url, shop.get("link_regex")).items():
        if k not in found:
            found[k] = v           # shop data can leave products out: the page itself has them
            continue
        # shop data often says InStock for pre-orders, and rarely has the crossed-out price
        found[k]["preorder"] = found[k]["preorder"] or v["preorder"]
        if not found[k].get("price"):
            found[k]["price"], found[k]["cur"] = v["price"], v["cur"]
        found[k]["old"] = v["old"]
        if found[k].get("available") is None or v["available"] is False:
            found[k]["available"] = v["available"]   # the visible card wins over "sold out": some
                                                     # shops' hidden data says InStock for everything (Krit)
    everything = set(found)
    fu = shop.get("filter_urls") or []
    if fu == "all" or url in fu or template in fu:
        found = {k: v for k, v in found.items() if KEYWORD.search(v["title"] + " " + k)}
    for v in found.values():
        v["src"], v["hint"] = template or url, hint_for(shop, url)
    if not found and track:
        title = soup.title.get_text(" ", strip=True)[:60] if soup.title else ""
        print(f"    [debug] {url}: 0 products, {len(page)} bytes, title={title!r}")
    return {"found": found, "everything": everything}


def read_html(session, shop, urls=None):
    items, errors, listed = {}, [], set()
    stopped = False                      # the shop said "slow down": no more pages this round
    instock, instock_read = set(), 0     # "instock_urls": the shop's own in-stock list decides stock
    preorder, preorder_read = set(), 0   # "preorder_urls": the shop's own pre-order list (PokeMANIA,
                                         # TCGMania: the PRE-ORDER badge is part of the product photo)
    is_fallback = urls is not None
    urls = urls or shop["urls"]
    pre_urls = shop.get("preorder_urls") or []
    pre_cache_file = os.path.join(os.path.dirname(STATE_FILE), "preorders.json")
    pre_fresh = False
    if pre_urls and not is_fallback:      # the pre-order list is re-read every "preorder_every" s
        try:
            rec = json.load(open(pre_cache_file)).get(shop["name"]) or {}
        except (OSError, ValueError):
            rec = {}
        if rec and time.time() - rec.get("t", 0) < shop.get("preorder_every", 0):
            pre_fresh = True
            urls = [u for u in urls if u not in pre_urls]
            preorder, preorder_read = set(rec.get("keys", [])), len(pre_urls)
    slow = set(shop.get("slow_urls") or []) if not is_fallback else set()
    slow_due = set()
    if slow:
        # "slow_urls" + "slow_every" (s): heavy pages (paid proxy traffic) are read less often.
        # A round that leaves one out is not a complete read: nothing counts as missing then.
        slow_file = os.path.join(os.path.dirname(STATE_FILE) or ".", "slow_pages.json")
        with SLOW_LOCK:
            try:
                last = json.load(open(slow_file)).get(shop["name"]) or {}
            except (OSError, ValueError):
                last = {}
        every = shop.get("slow_every", 900)
        slow_due = {u for u in slow if time.time() - last.get(u, 0) >= every - 30}
        for u in slow - slow_due:
            SKIPPED_PAGES.add((shop["name"], u))
        if slow - slow_due:
            PARTIAL_SHOPS.add(shop["name"])
        urls = [u for u in urls if u not in slow or u in slow_due]
    if not is_fallback and shop.get("rotate_urls") and not (pre_urls and not pre_fresh):
        # (a round that reads the pre-order list skips the rotation: same number of pages)
        # small shops rate-limit: read the main pages every run, and the rest a few at a time
        spare, size = shop["rotate_urls"], int(shop.get("rotate_per_run", 4))
        start = int(time.time() // 300) * size % len(spare)
        urls = urls + (spare + spare)[start:start + size]
    for i, url in enumerate(urls):
        if i:
            pause(shop)
        res = read_html_page(session, shop, url)
        if "found" not in res:
            if res["gone"] and url in (shop.get("may_be_empty") or []):
                PAGE_STATS[(shop["name"], url)] = 0   # optional page that doesn't exist: fine
                continue
            errors.append(res["error"])
            PAGE_STATS[(shop["name"], url)] = -1
            if res["slow_down"]:                      # the shop said stop: leave it alone until next run
                stopped = True                        # (but still apply the stock / pre-order lists below)
                break
            continue
        PAGE_STATS[(shop["name"], url)] = len(res["found"])
        if url in slow_due:                          # read OK: next one in "slow_every" seconds
            with SLOW_LOCK:
                try:
                    saved = json.load(open(slow_file))
                except (OSError, ValueError):
                    saved = {}
                saved.setdefault(shop["name"], {})[url] = time.time()
                tmp = slow_file + ".tmp"
                with open(tmp, "w") as fh:
                    json.dump(saved, fh)
                os.replace(tmp, slow_file)
        items.update(res["found"])
        listed |= res["everything"]
        if url in (shop.get("instock_urls") or []):
            instock |= set(res["found"])
            instock_read += 1
        if url in (shop.get("preorder_urls") or []):
            preorder |= set(res["found"])
            preorder_read += 1
    # Listings that span several pages: keep going until a page brings nothing new.
    for template in [] if (is_fallback or stopped) else shop.get("paged_urls", []):
        first = int(shop.get("paged_from", 2))
        for n in range(first, first + MAX_EXTRA_PAGES):
            if stopped:
                break
            pause(shop)
            url = template.replace("{n}", str(n))
            res = read_html_page(session, shop, url, track=False, template=template)
            if "found" not in res:
                if not res["gone"]:
                    errors.append(res["error"])
                if res["slow_down"]:
                    stopped = True
                break
            # stop when the page itself has nothing new, not when nothing passes the filter:
            # mixed lists have whole pages of other games between the Pokémon ones
            if not res["everything"] - listed:
                break
            listed |= res["everything"]
            items.update({k: v for k, v in res["found"].items() if k not in items})
    if not is_fallback and shop.get("instock_urls") and instock_read == len(shop["instock_urls"]):
        for k, v in items.items():       # e.g. Bebe Tei: its cards don't say clearly what's buyable
            v["available"] = k in instock
    if not is_fallback and pre_urls and preorder_read < len(pre_urls):
        # a pre-order page failed (e.g. "Too Many Requests"): use the last good list, never
        # "nothing is a pre-order" (that fired fake NOW IN STOCK alerts for every pre-order)
        try:
            rec = json.load(open(pre_cache_file)).get(shop["name"]) or {}
        except (OSError, ValueError):
            rec = {}
        if rec.get("keys"):
            preorder, pre_fresh = set(rec["keys"]), True
        else:
            for v in items.values():
                v["preorder"] = None          # unknown: keep what the bot knew before
    if not is_fallback and pre_urls and (preorder_read == len(pre_urls) or pre_fresh):
        if not pre_fresh:
            # a product leaves the pre-order list only when it's missing from 2 reads in a row:
            # one bad page load (e.g. an empty last page) must not fire NOW IN STOCK alerts
            try:
                saved = json.load(open(pre_cache_file))
            except (OSError, ValueError):
                saved = {}
            old = saved.get(shop["name"]) or {}
            if old.get("keys") and len(preorder) < 0.5 * len(old["keys"]):
                preorder = set(old["keys"]) | preorder   # half the list vanished: a bad read, not news
            missed = {k: n + 1 for k, n in (old.get("missed") or {}).items() if k not in preorder}
            for k in old.get("keys", []):
                if k not in preorder and k not in missed:
                    missed[k] = 1
            keep = {k for k, n in missed.items() if n < 2}
            preorder = preorder | keep
            saved[shop["name"]] = {"t": time.time(), "keys": sorted(preorder),
                                   "missed": {k: missed[k] for k in keep}}
        for k, v in items.items():
            v["preorder"] = k in preorder
        if not pre_fresh:
            tmp = pre_cache_file + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(saved, fh)
            os.replace(tmp, pre_cache_file)
    return items, errors, len(urls)


def inertia_props(session, shop, url):
    """Just the product data of a page, a fraction of the page's size (paid proxy traffic).
    The request needs the site's build id; it's kept in the saved state and refreshed on change."""
    for _ in range(2):
        info = INERTIA.get(shop["name"])
        if not info:
            tag = BeautifulSoup(get(session, url), "html.parser").find("script", attrs={"data-page": True})
            page = json.loads(tag.get_text())
            info = INERTIA[shop["name"]] = {"version": page["version"], "component": page["component"]}
        r = session.get(url, timeout=TIMEOUT, headers={
            "X-Inertia": "true", "X-Inertia-Version": str(info["version"]),
            "X-Inertia-Partial-Component": info["component"],
            "X-Inertia-Partial-Data": "products,currency",
            "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"})
        if r.status_code == 409:        # the site was updated: fetch the new build id
            INERTIA.pop(shop["name"], None)
            continue
        r.raise_for_status()
        return r.json()["props"]
    raise ValueError("site build id keeps changing")


def read_inertia(session, shop):
    """Shops that send their product list as JSON (Secret Cards): exact stock and sale prices.
    The currency depends on the visitor's country, so "currency" rejects any other answer.
    "hourly_urls" are long lists where only what's new matters: their first page, once an hour."""
    base = shop["base"].rstrip("/")
    items, errors = {}, []

    def read_page(src, page):
        """Returns the list's last page number, or None if this page failed."""
        url = f"{src}{'&' if '?' in src else '?'}page={page}"
        try:
            props = inertia_props(session, shop, url)
            products = props["products"]
            currency = props.get("currency") or {}
            last = min(int(products.get("last_page") or 1), MAX_EXTRA_PAGES)
        except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as e:
            errors.append(f"{url}: {e}")
            return None
        code = currency.get("code", "RON")
        if shop.get("currency") and code != shop["currency"]:
            errors.append(f"{url}: got prices in {code}")
            return None
        cur = None if code == "RON" else currency.get("symbol")
        for p in products.get("data", []):
            link = f"{base}/products/{p['slug']}"
            items[norm_url(link)] = {
                "title": clean(p.get("name")),
                "url": link,
                "price": p.get("current_price"),
                "old": p.get("base_price") if p.get("has_discount") else None,
                "cur": cur,
                "available": bool(p.get("is_in_stock")),
                "preorder": bool(p.get("is_preorder")),
                "src": src,
                "hint": hint_for(shop, src),
            }
        return last

    for src in shop["urls"]:
        before, page, last = len(items), 1, 1
        while page <= last:
            if page > 1:
                pause(shop)
            result = read_page(src, page)
            if result is None:
                break
            last, page = result, page + 1
        PAGE_STATS[(shop["name"], src)] = len(items) - before if len(items) > before or not errors else -1
    for src in shop.get("first_page_urls", []):      # long lists where only the newest matter
        before = len(items)
        pause(shop)
        ok = read_page(src, 1) is not None
        PAGE_STATS[(shop["name"], src)] = len(items) - before if ok else -1
    if datetime.now().minute < 5:
        for src in shop.get("hourly_urls", []):
            pause(shop)
            read_page(src, 1)
    return items, errors, len(shop["urls"]) + len(shop.get("first_page_urls", []))


NEXT_CHUNK = re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)')


def next_products(html):
    """Next.js shops (NOX Legacy): the category's product list sits in the page's data
    chunks as "initial":{"products":[...]}, with real stock / pre-order flags."""
    data = "".join(json.loads(m.group(1)) for m in NEXT_CHUNK.finditer(html))
    i = data.find('"initial":{"products":[')
    if i < 0:
        raise ValueError("no product list in the page (site changed?)")
    products, _ = json.JSONDecoder().raw_decode(data, i + len('"initial":{"products":'))
    return products


def read_next(session, shop):
    """Each url is read once (the shop sends a category's whole first page, filters and
    sorting are done in the browser, so the flags in the data are what counts)."""
    base = shop["base"].rstrip("/")
    items, errors = {}, []
    urls = shop["urls"]
    for n, src in enumerate(urls):
        if n:
            pause(shop)
        try:
            products = next_products(get(session, src))
        except (requests.RequestException, ValueError, TypeError) as e:
            errors.append(f"{src}: {e}")
            PAGE_STATS[(shop["name"], src)] = -1
            continue
        for p in products:
            if not isinstance(p, dict) or not p.get("handle"):
                continue
            link = f"{base}/shop/{p['handle']}"
            old = p.get("originalPrice")
            items[norm_url(link)] = {
                "title": clean(p.get("title")),
                "url": link,
                "price": to_price(p.get("price")),
                "old": to_price(old) if old else None,
                "cur": None,
                "available": bool(p.get("inStock")) or (bool(p.get("isPreorder")) and not p.get("preorderClosed")),
                "preorder": bool(p.get("isPreorder")),
                "src": src,
                "hint": hint_for(shop, src),
            }
        PAGE_STATS[(shop["name"], src)] = len(products)
    return items, errors, len(urls)


EMAG_LIMITED = re.compile(r"ultim|limitat", re.I)


def read_emag(session, shop):
    """eMAG list pages (only products SOLD BY eMAG, via the /vendor/emag/ filter in the link:
    marketplace sellers can sell fakes). Read from the product grid itself: eMAG writes prices as
    326<sup>,70</sup> Lei, which the general reader would take for 70 lei. The grid also holds
    empty placeholder cards (no name) that are skipped."""
    items, errors = {}, []
    for i, url in enumerate(shop["urls"]):
        if i:
            pause(shop)
        try:
            page = get(session, url)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{url}: {e}")
            PAGE_STATS[(shop["name"], url)] = -1
            if isinstance(e, requests.HTTPError) and e.response is not None \
                    and e.response.status_code in (403, 429, 503, 511):
                break                        # eMAG said stop: leave it alone until next run
            continue
        soup = BeautifulSoup(page, "html.parser")
        found = 0
        for card in soup.select(".card-item[data-name]"):
            a = card.select_one("a.js-product-url[href]") or card.select_one("a[href*='/pd/']")
            title = clean(card.get("data-name"))
            if not a or not title:
                continue
            full = urljoin(url, a["href"])
            p = card.select_one(".product-new-price")
            price = to_price(re.sub(r"\s+", "", p.get_text(""))) if p else None
            old = None
            for el in card.select(".pricing .rrp-lp30d-content, .product-old-price"):
                m = re.search(r"\d[\d.]*,\d{2}", el.get_text(""))
                if m:
                    old = max(old or 0, to_price(m.group(0)) or 0) or None
            av_el = card.select_one("[class*='text-availability-']")
            av_cls = " ".join(av_el.get("class", [])) if av_el else ""
            av_txt = clean(av_el.get_text(" ")) if av_el else ""
            pre = "pre_order" in av_cls or bool(PRE.search(av_txt))
            if "out_of_stock" in av_cls or "unavailable" in av_cls or OOS.search(av_txt):
                avail = False
            elif av_el or price:
                avail = True
            else:
                avail = None
            items[norm_url(full)] = {
                "title": title, "url": full.split("?")[0], "price": price, "old": old, "cur": None,
                "available": avail, "preorder": pre, "src": url, "hint": hint_for(shop, url),
                "card": (av_txt + " " + (p.get_text("") if p else "")).strip()[:200]}
            found += 1
        PAGE_STATS[(shop["name"], url)] = found
        if not found:
            title = soup.title.get_text(" ", strip=True)[:60] if soup.title else ""
            print(f"    [debug] {url}: 0 products, {len(page)} bytes, title={title!r}")
    return items, errors, len(shop["urls"])


READERS = {"shopify": read_shopify, "woo": read_woo, "html": read_html, "inertia": read_inertia,
           "next": read_next, "emag": read_emag}


def shop_session(shop):
    session = make_session()
    if shop.get("use_proxy"):
        proxy = os.environ.get("PROXY_URL", "").strip().strip('"').strip("'")
        if proxy.lower().startswith("curl -x"):
            proxy = proxy[7:].strip().split()[0].strip('"')
        if "://" not in proxy:
            proxy = "http://" + proxy   # accept the plain login:pass@host:port format too
        session.proxies.update({"http": proxy, "https": proxy})
    return session


SIBLING_HOURS = 2           # another address of a product in stock this recently = not a restock
CONFIRM_EVERY = 30 * 60      # a product page that said "sold out" is asked again after this long


def page_in_stock(shop, url):
    """"confirm_on_page": shops whose list calls everything buyable (Bookcity): before a NEW /
    BACK IN STOCK alert, the product's own page decides. True / False / None (couldn't tell)."""
    try:
        soup = BeautifulSoup(get(shop_session(shop), url), "html.parser")
    except requests.RequestException as e:
        print(f"    confirm {url}: {e}")
        return None
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    sel = shop.get("confirm_on_page")
    part = soup.select_one(sel) if isinstance(sel, str) else None
    avail, _ = avail_from_text(clean((part or soup.body or soup).get_text(" ")))
    return avail


def product_keys(title, url, price):
    """Keys that tie one product's addresses together (Lex Shop shows a product under
    /trading-card-games/ and /pokemon-tcg/, with and without -englez or -65394): the page name
    without those endings, and the title (without a leading "Pokemon TCG -") with its price."""
    def plain(x):
        return unicodedata.normalize("NFKD", x or "").encode("ascii", "ignore").decode().lower()
    slug = plain(re.sub(r"\.html?$", "", urlsplit(url or "").path.rstrip("/").rsplit("/", 1)[-1]))
    slug = re.sub(r"-(englez|engleza|english|en|eng)$", "", re.sub(r"-\d{3,}$", "", slug))
    slug = re.sub(r"-\d{3,}$", "", slug)
    t = re.sub(r"^(pokemon tcg|pokemon|riftbound)\s*[-:]\s*", "", plain(title).strip())
    t = re.sub(r"\W+", "", t)
    keys = {"s:" + slug} if len(slug) > 15 else set()
    if len(t) > 12 and price:
        keys.add(f"t:{t}|{price}")
    return keys


def same_product_sig(it):
    """Two listings of one product (Lex Shop lists some tins twice, Ram Cards shows one product
    under two paths): same title and price, or same page name."""
    slug = re.sub(r"\.html?$", "", urlsplit(it["url"]).path.rstrip("/").rsplit("/", 1)[-1].lower())
    slug = re.sub(r"-\d{3,}$", "", slug)      # Lex Shop: ...-zeraora, ...-zeraora-65394, ...-65395
    return re.sub(r"\W+", "", it["title"].lower()), it.get("price"), slug


def check_shop(shop):
    session = shop_session(shop)
    try:
        items, errors, n_sources = READERS[shop["type"]](session, shop)
        if not items and shop.get("fallback_urls"):
            items, errors2, n2 = read_html(session, shop, shop["fallback_urls"])
            errors = errors2 if items else errors + errors2
            n_sources += n2
    except Exception as e:  # noqa: BLE001
        return shop, {}, [str(e)], 1
    if shop.get("exclude"):
        ex = re.compile(shop["exclude"], re.I)
        items = {k: v for k, v in items.items() if not ex.search(v["title"] + " " + k)}
    plain = {v["title"].strip().lower() for v in items.values()}
    items = {k: v for k, v in items.items()
             if not (re.match(r"(?i)raw cards\s*-\s*", v["title"])
                     and re.sub(r"(?i)^raw cards\s*-\s*", "", v["title"]).strip().lower() in plain)}
    for v in items.values():
        v["kind"] = classify(v["title"], v["url"], v.get("hint"))
    merch = [v["title"] for v in items.values() if v["kind"] == "merch"]
    if merch:
        print(f"    [merch left out] {shop['name']}: " + " ; ".join(t[:48] for t in merch[:40]))
    items = {k: v for k, v in items.items() if v["kind"] != "merch"}
    weak = [v["title"] for v in items.values() if v["kind"] == "sealed" and not v.get("hint")
            and not TCG_SEALED.search(v["title"])]
    if weak:
        print(f"    [sealed, by name only] {shop['name']}: " + " ; ".join(t[:48] for t in weak[:40]))
    unsure = [v["title"] for v in items.values() if v["kind"] == "unsure"]
    if unsure:
        print(f"    [unsure] {shop['name']}: " + " ; ".join(t[:48] for t in unsure[:40]))
    for v in items.values():
        v["price"] = to_price(v.get("price"))
        v["old"] = to_price(v.get("old"))
        if not v["price"] or not v["old"] or v["old"] <= v["price"]:
            v["old"] = None
    if shop.get("unknown_is_in_stock"):
        # shop only labels sold-out items; anything without the label is buyable
        for v in items.values():
            if v["available"] is None:
                v["available"] = True
    return shop, items, errors, n_sources


# ---------------------------------------------------------------- telegram

def send(text):
    token = os.environ.get("TELEGRAM_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if os.environ.get("DRY_RUN") or not token or not chat:
        print("---- message ----\n" + text)
        return
    for attempt in range(6):
        try:
            r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                              data={"chat_id": chat, "text": text[:4000],
                                    "parse_mode": "HTML",
                                    "disable_web_page_preview": "false"},
                              timeout=20)
            if r.status_code == 429:
                time.sleep(int(r.json().get("parameters", {}).get("retry_after", 3)))
                continue
            if not r.ok:
                print("Telegram error:", r.text, file=sys.stderr)
            return
        except requests.RequestException as e:
            print("Telegram error:", e, file=sys.stderr)
            time.sleep(2)


def lei(p, cur=None):
    return f"{p:.2f}".replace(".00", "") + " " + (cur or "lei")


def pct(old, new):
    return round((old - new) / old * 100)


def fmt_price(it):
    p, old = it.get("price"), it.get("old")
    if not p:
        return " · in stores only" if STORE_ONLY.search(it.get("card", "")) else " · price not shown"
    cur = it.get("cur")
    return f" · {lei(p, cur)}" + (f" (was {lei(old, cur)}, -{pct(old, p)}%)" if old else "")


def item_msg(kind, shop, it):
    label = {"new": "🆕 NEW", "restock": "🔁 BACK IN STOCK",
             "instock": "📦 NOW IN STOCK (was pre-order)",
             "possible": "👀 POSSIBLE DROP (just listed, not buyable yet)"}[kind]
    pre = " (pre-order)" if it.get("preorder") else ""
    if kind == "restock" and it.get("preorder"):
        label, pre = "🔁 BACK AS PRE-ORDER", ""   # orderable again, but not shipping yet
    return (f"<b>{label}{pre}</b> · {html.escape(shop)}\n"
            f"{KIND_LABEL.get(it.get('kind'), '')}\n"
            f"{html.escape(it['title'])}{html.escape(fmt_price(it))}\n"
            f"{html.escape(it['url'])}")


def alerts_list_msg(shop, alerts):
    """Big drop: one message that still lists every item it can, with links."""
    head = (f"<b>📦 {len(alerts)} new or restocked</b> · {html.escape(shop)} "
            f"(big drop, or the shop changed its site)")
    lines, room = [], 3700 - len(head)
    for _, it in alerts:
        line = (f"• {KIND_LABEL.get(it.get('kind'), '')[:1]} "
                f"<a href=\"{html.escape(it['url'], quote=True)}\">{html.escape(it['title'][:60])}</a>"
                f"{html.escape(fmt_price(it))}")
        room -= len(line) + 1
        if room < 0:
            break
        lines.append(line)
    if len(alerts) > len(lines):
        lines.append(f"…and {len(alerts) - len(lines)} more")
    return "\n".join([head] + lines)


def deals_msg(shop, deals):
    """What one shop has on sale right now, biggest discounts first."""
    deals = sorted(deals, key=lambda it: pct(it["old"], it["price"]), reverse=True)
    head = f"<b>🏷 {len(deals)} on sale</b> · {html.escape(shop)}"
    lines, room = [], 3700 - len(head)
    for it in deals[:DROP_LIST_LINES]:
        cur = it.get("cur")
        line = (f"• {KIND_LABEL.get(it.get('kind'), '')[:1]} -{pct(it['old'], it['price'])}% "
                f"<a href=\"{html.escape(it['url'], quote=True)}\">{html.escape(it['title'][:60])}</a> "
                f"{lei(it['price'], cur)} (was {lei(it['old'], cur)})")
        room -= len(line) + 1
        if room < 0:
            break
        lines.append(line)
    if len(deals) > len(lines):
        lines.append(f"…and {len(deals) - len(lines)} more")
    return "\n".join([head] + lines)


def drop_msg(shop, it, before):
    return (f"<b>💸 PRICE DROP -{pct(before, it['price'])}%</b> · {html.escape(shop)}\n"
            f"{KIND_LABEL.get(it.get('kind'), '')}\n"
            f"{html.escape(it['title'])}\n"
            f"{lei(before, it.get('cur'))} → <b>{lei(it['price'], it.get('cur'))}</b>\n"
            f"{html.escape(it['url'])}")


def drops_list_msg(shop, drops):
    """Shop-wide sale: one message, biggest discounts first, within Telegram's size limit."""
    drops = sorted(drops, key=lambda d: pct(d[1], d[0]["price"]), reverse=True)
    head = f"<b>💸 {len(drops)} PRICE DROPS</b> · {html.escape(shop)}"
    lines, room = [], 3700 - len(head)
    for it, before in drops[:DROP_LIST_LINES]:
        line = (f"• {KIND_LABEL.get(it.get('kind'), '')[:1]} -{pct(before, it['price'])}% "
                f"<a href=\"{html.escape(it['url'], quote=True)}\">{html.escape(it['title'][:60])}</a> "
                f"{lei(before, it.get('cur'))} → {lei(it['price'], it.get('cur'))}")
        room -= len(line) + 1
        if room < 0:
            break
        lines.append(line)
    if len(drops) > len(lines):
        lines.append(f"…and {len(drops) - len(lines)} more")
    return "\n".join([head] + lines)


# ---------------------------------------------------------------- health

def health_text(state, shops, title):
    now = time.time()
    runs = [t for t in state.get("runs", []) if now - t < 24 * 3600]
    pages = state.get("pages", {})
    lines = [f"<b>{html.escape(title)}</b>",
             f"Checks in the last 24h: {len(runs)} (target ~{86400 // max(1, int(os.environ.get('FAST', '60') or 60))}, one about every {int(os.environ.get('FAST', '60') or 60)} s)",
             os.environ.get("SPEED_NOTE", ""), ""]
    problems = 0
    for s in shops:
        name = s["name"]
        st = state.get("shops", {}).get(name, {})
        bad = [k.split(" | ", 1)[1] for k, r in pages.items()
               if k.startswith(name + " | ") and r.get("bad", 0) >= 3]
        if not st.get("last_ok"):
            lines.append(f"⏸ {html.escape(name)}: not checked yet")
            continue
        down = st.get("fails", 0) >= 3
        icon = "❌" if down else ("⚠️" if bad else "✅")
        problems += down or bool(bad)
        line = (f"{icon} {html.escape(name)}: {st.get('last_n', 0)} products "
                f"({st.get('last_av', 0)} in stock, {st.get('last_pr', 0)} priced)")
        if down:
            mins = int((now - st["last_ok"]) / 60)
            line += f" · not loading for {mins} min"
        elif bad:
            line += f" · {len(bad)} page(s) failing"
        lines.append(line)
    lines += ["", "All good 👍" if not problems else f"{problems} shop(s) need attention."]
    return "\n".join(lines)


def poll_commands(state):
    """Which of /status and /deals you sent to the bot since the last run."""
    token = os.environ.get("TELEGRAM_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    wanted = set()
    if os.environ.get("NO_COMMANDS"):
        return wanted
    if not token or not chat:
        return wanted
    try:
        r = requests.get(f"https://api.telegram.org/bot{token}/getUpdates",
                         params={"offset": state.get("tg_offset", 0), "timeout": 0,
                                 "allowed_updates": json.dumps(["message"])},
                         timeout=15).json()
    except (requests.RequestException, ValueError):
        return wanted
    for u in r.get("result", []):
        state["tg_offset"] = u["update_id"] + 1
        m = u.get("message") or {}
        text = (m.get("text") or "").strip().lower().lstrip("/")
        if str(m.get("chat", {}).get("id")) != str(chat):
            continue
        if text.startswith("status"):
            wanted.add("status")
        elif text.startswith(("deals", "promo", "oferte", "reduceri")):
            wanted.add("deals")
    return wanted


# ---------------------------------------------------------------- main

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"shops": {}}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, STATE_FILE)


def worth_alerting(it):
    return it.get("kind") != "single" or not it.get("price") or it["price"] >= SINGLE_MIN_PRICE


def check_drop(price, before, prev, rec, now, kind=None):
    """Decide on a lower price and update the saved record. Returns "alert" or None."""
    drop = before - price
    rec["pr"] = price
    rec.pop("pend", None)
    card = kind in ("single", "graded")
    if (drop < (SINGLE_DROP_MIN_LEI if card else PRICE_DROP_MIN_LEI)
            or drop / before * 100 < (SINGLE_DROP_MIN_PCT if card else PRICE_DROP_MIN_PCT)):
        return None
    if drop / before * 100 >= SUSPECT_DROP_PCT and prev.get("pend") != price:
        rec["pr"], rec["pend"] = before, price     # wait for the next run to confirm it
        return None
    if (prev.get("drop_p") and price >= prev["drop_p"]
            and now - prev.get("drop_t", 0) < PRICE_REPEAT_HOURS * 3600):
        return None                                # same offer already sent today
    rec["drop_p"], rec["drop_t"] = price, now
    return "alert"


SLOW_DELAY = 5   # shops that need this many seconds (or more) between pages go to the slow lane


def shop_lane(shop):
    """ "lane": "fast" / "slow" in shops.json decides; otherwise a delay of SLOW_DELAY s or more = slow."""
    return shop.get("lane") or ("slow" if (shop.get("delay") or 0) >= SLOW_DELAY else "fast")


def main():
    with open(SHOPS_FILE, encoding="utf-8") as f:
        shops = [s for s in json.load(f)["shops"] if s.get("enabled", True)]
    only = [x.strip() for x in os.environ.get("ONLY_SHOPS", "").split(",") if x.strip()]
    skip = [x.strip() for x in os.environ.get("SKIP_SHOPS", "").split(",") if x.strip()]
    if only:
        shops = [s for s in shops if s["name"] in only]
    all_shops = list(shops)
    if not only:   # "github_only" shops run only on GitHub (listed in ONLY_SHOPS in watch.yml)
        shops = [s for s in shops if not s.get("github_only")]
    if skip:
        shops = [s for s in shops if s["name"] not in skip]
    lane = os.environ.get("LANE", "").strip()
    if lane:   # the server runs one loop per lane, so slow shops can't hold up the fast ones
        shops = [s for s in shops if shop_lane(s) == lane]
    not_here = [s["name"] for s in all_shops if s not in shops]   # checked by another loop
    if not os.environ.get("PROXY_URL", "").strip():
        shops = [s for s in shops if not s.get("use_proxy")]  # no proxy saved yet
    state = load_state()
    # results of the shops checked elsewhere (GitHub, the slow lane), so /status shows every shop
    for ext_file in [x.strip() for x in os.environ.get("EXTERNAL_STATE", "").split(",") if x.strip()]:
        if (not not_here or not os.path.exists(ext_file)
                or os.path.abspath(ext_file) == os.path.abspath(STATE_FILE)):   # not our own file
            continue
        try:
            with open(ext_file, encoding="utf-8") as f:
                ext = json.load(f)
            for n in not_here:
                # Each loop saves the copies it read, so an old copy of a shop can sit in another
                # file (a shop the slow lane once saved, 11 days old): keep the newest record only.
                rec, cur = ext.get("shops", {}).get(n), state.get("shops", {}).get(n)
                if not rec or (cur and cur.get("last_ok", 0) > rec.get("last_ok", 0)):
                    continue
                state.setdefault("shops", {})[n] = rec
                for k, v in ext.get("pages", {}).items():
                    if k.startswith(n + " | "):
                        state.setdefault("pages", {})[k] = v
        except (OSError, ValueError):
            pass
    commands = poll_commands(state)
    if os.environ.get("FAST_RUN") and "deals" not in commands:
        shops = [s for s in shops if not s.get("use_proxy")]  # proxy shops run every PROXY_EVERY s
    INERTIA.clear()
    INERTIA.update(state.get("inertia", {}))
    report = bool(os.environ.get("REPORT"))
    messages, report_lines = [], []
    usable_shops = set()
    now = time.time()
    # per-shop interval: a shop with "every": N (seconds) is checked at most every N seconds
    last_try = state.setdefault("last_try", {})
    shops = [s for s in shops if now - last_try.get(s["name"], 0) >= s.get("every", 0) - 5]
    for s in shops:
        last_try[s["name"]] = now

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(check_shop, shops))

    for shop, items, errors, n_sources in results:
        name = shop["name"]
        st = state["shops"].setdefault(name, {"items": {}, "fails": 0, "warned": False, "init": False})
        sig = json.dumps({"reader": READER_VERSION,
                          **{k: v for k, v in shop.items() if k not in ("note", "_help", "may_be_empty")}},
                         sort_keys=True)
        if st.get("sig") != sig:
            st["init"] = False   # shop settings changed: re-learn silently, no alert flood
            st["sig"] = sig
        complete = not errors and name not in PARTIAL_SHOPS   # a slow page left out = partial read
        usable = bool(items)

        line = f"{'✅' if usable else '❌'} {name}: {len(items)} items"
        if usable:
            n_av = sum(1 for i in items.values() if i["available"])
            n_pr = sum(1 for i in items.values() if i["price"])
            line += f" ({n_av} in stock, {n_pr} priced)"
            kinds = {}
            for i in items.values():
                kinds[i["kind"]] = kinds.get(i["kind"], 0) + 1
            line += " [" + " ".join(f"{k}:{n}" for k, n in sorted(kinds.items())) + "]"
            line += f" e.g. {next(iter(items.values()))['title'][:50]}"
        if errors:
            line += f" | errors: {len(errors)}/{n_sources}"
        report_lines.append(line)
        print(line)
        if usable and not n_pr:
            print(f"    [debug] no prices read, card text: {next(iter(items.values())).get('card', '')!r}")
        for e in errors:
            print("   ", e[:700])

        if not usable:
            st["fails"] += 1
            if now - st.get("last_ok", now) >= 6 * 3600 and not st["warned"] and st["init"]:
                messages.append(f"⚠️ <b>{html.escape(name)}</b> hasn't loaded for about 6 hours. "
                                f"The shop may be down or blocking the bot.")
                st["warned"] = True
            continue
        if st["warned"]:
            messages.append(f"✅ <b>{html.escape(name)}</b> is reachable again.")
        st["fails"], st["warned"] = 0, False
        usable_shops.add(name)
        n_now = len(items)
        base = st.get("base_n")
        if complete:   # a round where a page failed to load naturally shows fewer products: ignore it
            low = bool(base and base >= 10 and n_now < base * 0.6)
            st["low_runs"] = st.get("low_runs", 0) + 1 if low else 0
            if st["low_runs"] >= 3 and st.get("init") and not st.get("drop_warned"):
                messages.append(f" <b>{html.escape(name)}</b> shows only {n_now} products (usually ~{round(base)}). "
                                f"Its page may have changed, so alerts from it could be missed.")
                st["drop_warned"] = True
            elif st.get("drop_warned") and base and n_now >= base * 0.8:
                messages.append(f" <b>{html.escape(name)}</b> is back to normal ({n_now} products).")
                st["drop_warned"] = False
            if not low or st["low_runs"] >= 3:
                st["base_n"] = n_now if not base else base * 0.995 + n_now * 0.005  # slow-moving usual count
        st["last_n"] = len(items)
        st["last_av"] = sum(1 for i in items.values() if i["available"])
        st["last_pr"] = sum(1 for i in items.values() if i["price"])
        st["last_ok"] = now

        # re-key saved items with the current key rules (so a rule change never fakes "new" items)
        rekeyed = {}
        for k, rec in st["items"].items():
            nk = norm_url(k)
            old = rekeyed.get(nk)
            if old is None or rec.get("m", 0) < old.get("m", 0):
                rekeyed[nk] = rec
        st["items"] = rekeyed
        known = st["items"]
        if not st["init"]:
            for key, it in items.items():
                known[key] = {"t": it["title"][:120], "a": it["available"], "m": 0,
                              "p": bool(it.get("preorder")), "pr": it["price"]}
            st["pages_seen"] = sorted({it["src"] for it in items.values() if it.get("src")})
            st["init"] = True
            continue

        reappear = shop.get("reappear_is_restock", shop["type"] == "woo")
        alerts, drops = [], []
        pages_seen = set(st.get("pages_seen", []))
        by_product = {}      # product key -> addresses already known (one product, several addresses)
        for k, r in known.items():
            for pk in product_keys(r.get("t"), k, r.get("pr")):
                by_product.setdefault(pk, set()).add(k)
        for key, it in items.items():
            prev = known.get(key)
            n_before = len(alerts)
            if prev is None:
                # a page read for the first time isn't news: learn it, don't announce it
                first_look = it.get("src") and it["src"] not in pages_seen
                # the same product already known under another address isn't a NEW product
                twins = {a for pk in product_keys(it["title"][:120], key, it["price"])
                         for a in by_product.get(pk, ()) if a != key}
                twin_buyable = any(known[a].get("a") is not False and known[a].get("m", 0) < MISSES_FOR_GONE
                                   for a in twins)
                if twins and not first_look and (twin_buyable or it["available"] is False):
                    print(f"    another address of a known product, no NEW alert: {it['title'][:60]}")
                elif it["available"] is not False and not first_look:
                    # known product, every other address sold out or gone: it's back, not new
                    alerts.append(("restock" if twins else "new", it))
                elif not first_look and it.get("kind") != "single":
                    alerts.append(("possible", it))   # listed but sold out / coming soon: a drop may follow
            elif prev.get("a") is False and it["available"] is True:
                if now - prev.get("rs_t", 0) >= RESTOCK_REPEAT_HOURS * 3600:
                    alerts.append(("restock", it))
            elif reappear and prev.get("m", 0) >= MISSES_FOR_GONE and it["available"] is not False:
                if now - prev.get("rs_t", 0) >= RESTOCK_REPEAT_HOURS * 3600:
                    alerts.append(("restock", it))
            elif prev.get("p") and it.get("preorder") is False and it["available"] is True:
                if now - prev.get("rs_t", 0) >= RESTOCK_REPEAT_HOURS * 3600:
                    alerts.append(("instock", it))   # pre-order is now shipping / in stock
            if (shop.get("confirm_on_page") and len(alerts) > n_before
                    and alerts[-1][0] in ("new", "restock", "instock")):
                recent = prev and now - prev.get("cf_t", 0) < CONFIRM_EVERY
                confirmed = False if recent else page_in_stock(shop, it["url"])
                if confirmed is False:              # its page says sold out (now, or a moment ago)
                    print(f"    page says sold out, no alert: {it['title'][:60]}")
                    alerts.pop()
                    it["available"] = False
                    it["cf_t"] = prev["cf_t"] if recent else now
            rec = {"t": it["title"][:120], "a": it["available"], "m": 0,
                   "p": bool(it.get("preorder")) if it.get("preorder") is not None
                        else bool((prev or {}).get("p")),
                   "pr": (prev or {}).get("pr")}
            for k in ("drop_p", "drop_t", "rs_t"):
                if prev and k in prev:
                    rec[k] = prev[k]
            if it.get("cf_t"):
                rec["cf_t"] = it["cf_t"]
            if len(alerts) > n_before and alerts[-1][0] in ("restock", "instock"):
                rec["rs_t"] = now
            if it["price"]:
                before = rec["pr"]
                if (not before or it["price"] >= before or len(alerts) > n_before
                        or it["available"] is False):
                    rec["pr"] = it["price"]    # first price seen, a rise, or it's alerting anyway
                else:
                    if check_drop(it["price"], before, prev, rec, now, it.get("kind")) == "alert":
                        drops.append((it, before))
            known[key] = rec

        st["pages_seen"] = sorted(pages_seen | {it["src"] for it in items.values() if it.get("src")})
        alerts = [a for a in alerts if worth_alerting(a[1])]
        uniq, sigs = [], set()
        for kind, it in alerts:
            t, p, slug = same_product_sig(it)
            if (kind, t, p) in sigs or (len(slug) > 15 and (kind, slug) in sigs):
                print(f"    same product listed twice, one alert: {it['title'][:60]}")
                continue
            sigs |= {(kind, t, p), (kind, slug)}
            uniq.append((kind, it))
        alerts = uniq
        # One product, several addresses (Lex Shop's Mega Forces Tin has 4): whichever address shows
        # up, a product gets one BACK IN STOCK / NOW IN STOCK per RESTOCK_REPEAT_HOURS, not one each.
        cool = {k: t for k, t in st.get("rs_sigs", {}).items() if now - t < RESTOCK_REPEAT_HOURS * 3600}
        # When another address of the same product was buyable a moment ago, nothing came back in
        # stock: the shop only showed a different address this time.
        seen_in = {k: v for k, v in st.get("in_sigs", {}).items() if now - v[0] < SIBLING_HOURS * 3600}
        kept = []
        for kind, it in alerts:
            if kind in ("restock", "instock"):
                t, p, slug = same_product_sig(it)
                keys = ["t:" + t] + (["s:" + slug] if len(slug) > 15 else [])
                me = norm_url(it["url"])
                if any(k in seen_in and seen_in[k][1] != me for k in keys):
                    print(f"    another address of it was in stock < {SIBLING_HOURS} h ago, skipped: {it['title'][:60]}")
                    continue
                if any(k in cool for k in keys):
                    print(f"    same product alerted < {RESTOCK_REPEAT_HOURS} h ago, skipped: {it['title'][:60]}")
                    continue
                for k in keys:
                    cool[k] = now
            kept.append((kind, it))
        alerts = kept
        st["rs_sigs"] = cool
        for key, it in items.items():
            if it["available"] is not False:        # listed and not marked sold out
                t, p, slug = same_product_sig(it)
                for k in ["t:" + t] + (["s:" + slug] if len(slug) > 15 else []):
                    seen_in[k] = [now, norm_url(it["url"])]
        st["in_sigs"] = seen_in
        drops = [d for d in drops if worth_alerting(d[0])]

        if complete:
            for key, rec in known.items():
                if key not in items:
                    rec["m"] = min(rec.get("m", 0) + 1, 999)

        for kind, it in alerts:
            print(f"    alert {kind}: {it['title'][:70]}")
        if len(alerts) > MAX_ALERTS_PER_SHOP:
            messages.append(alerts_list_msg(name, alerts))
        else:
            messages.extend(item_msg(kind, name, it) for kind, it in alerts)
        for it, before in drops:
            print(f"    price drop: {it['title'][:60]} {before} -> {it['price']}")
        if len(drops) > MAX_DROP_ALERTS:
            messages.append(drops_list_msg(name, drops))
        else:
            messages.extend(drop_msg(name, it, before) for it, before in drops)

    # ------------------------------------------------ health check per page
    runs = [t for t in state.get("runs", []) if now - t < 26 * 3600]
    runs.append(now)
    state["runs"] = runs
    pages = state.setdefault("pages", {})
    for (sname, page), n in PAGE_STATS.items():
        shop = next((x for x in shops if x["name"] == sname), {})
        allowed_empty = shop.get("may_be_empty") or []
        empty_ok = allowed_empty == "all" or page in allowed_empty
        key = f"{sname} | {page}"
        rec = pages.setdefault(key, {"bad": 0, "warned": False})
        rec["n"] = n
        if n < 0 or (n == 0 and not empty_ok):
            rec["bad"] += 1
            # whole-shop outages already get their own warning above
            if (rec["bad"] >= PAGES_BAD_BEFORE_WARNING and not rec["warned"]
                    and sname in usable_shops):
                what = "keeps failing to load" if n < 0 else "keeps showing 0 products"
                messages.append(f"⚠️ <b>{html.escape(sname)}</b>: one page {what} (~6 hours).\n"
                                f"{html.escape(page)}")
                rec["warned"] = True
        else:
            if rec["warned"]:
                messages.append(f"✅ <b>{html.escape(sname)}</b>: page works again.\n{html.escape(page)}")
            rec.update(bad=0, warned=False, last_ok=now)
    current = {f"{a} | {b}" for a, b in PAGE_STATS} | {f"{a} | {b}" for a, b in SKIPPED_PAGES}
    ran = {x["name"] for x in shops}
    for key in list(pages):
        if key.split(" | ", 1)[0] in ran and key not in current:
            del pages[key]

    # ------------------------------------------------ daily report + /status
    local = datetime.now(ZoneInfo("Europe/Bucharest"))
    today = local.strftime("%Y-%m-%d")
    if local.hour >= DAILY_HOUR and state.get("daily") != today and not os.environ.get("NO_DAILY"):
        messages.append(health_text(state, all_shops, f"📊 Daily health check · {local:%d %b}"))
        state["daily"] = today
    if "status" in commands:
        messages.append(health_text(state, all_shops, f"📋 Status · {local:%d %b %H:%M}"))
    if "deals" in commands or not state.get("deals_intro"):
        # sent once by itself, so promotions already running aren't missed; then on /deals
        state["deals_intro"] = True
        on_sale = [(shop["name"], [it for it in items.values()
                                   if it["old"] and it["available"] and worth_alerting(it)])
                   for shop, items, _, _ in results]
        on_sale = [(name, deals) for name, deals in on_sale if deals]
        messages.append(f"🏷 <b>Running promotions</b> in {len(on_sale)} shops. "
                        f"Send /deals any time for this list." + (" (Krit, Noriel and Smyk run on GitHub: their price drops still alert live, but are not listed here.)" if skip else "")
                        if on_sale else "🏷 No promotions found right now.")
        messages.extend(deals_msg(name, deals) for name, deals in on_sale)

    state["inertia"] = dict(INERTIA)
    save_state(state)

    if report:
        messages.append("📋 <b>Restock bot report</b>\n" + "\n".join(html.escape(l) for l in report_lines))
    for m in messages:
        send(m)
        time.sleep(0.4)


if __name__ == "__main__":
    main()
