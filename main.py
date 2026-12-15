#!/usr/bin/env python3
"""
Сборщик квартир (Новокайдакский р-н, Днепр).

Что делает за один запуск:
  1. Открывает поисковые ссылки из config.json (OLX, DOM.RIA, Rieltor, LUN).
  2. Находит новые объявления и присваивает каждому номер (#к1, #к2, ...).
  3. Публикует каждое новое объявление в закрытый Telegram-канал
     (фото, параметры, телефон продавца, ссылка на оригинал, ссылка для клиента).
  4. Пересобирает сайт-витрину в папке docs/ (карточки с ВАШИМ телефоном).

Работает только на стандартной библиотеке Python — ничего ставить не нужно.

Запуск:
  python main.py            # обычный запуск
  python main.py --dry      # без отправки в Telegram (проверка)
  python main.py --site     # только пересобрать сайт
"""
import datetime
import gzip
import html
import json
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

_HERE = pathlib.Path(__file__).resolve().parent
ROOT = _HERE if (_HERE / "config.json").exists() else _HERE.parent
CONFIG_FILE = ROOT / "config.json"
DATA_FILE = ROOT / "data" / "objects.json"
DOCS = ROOT / "docs"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

SOURCES = {
    # домен: (код, название, база для относительных ссылок, шаблон ссылки на объявление)
    "olx.ua": ("olx", "OLX", "https://www.olx.ua",
               r'href="((?:https://(?:www\.|m\.)?olx\.ua)?/d/(?:uk/)?obyavlenie/[^"?#]+?\.html)'),
    "dom.ria.com": ("domria", "DOM.RIA", "https://dom.ria.com",
                    r'href="((?:https://dom\.ria\.com)?/(?:uk/|ru/)?realty-[^"?#]+?\.html)'),
    "rieltor.ua": ("rieltor", "Rieltor.ua", "https://rieltor.ua",
                   r'href="((?:https://rieltor\.ua)?/flats-sale/view/\d+/?)'),
    "m2bomber.com": ("m2b", "M2bomber", "https://ua.m2bomber.com",
                     r'href="((?:https://ua\.m2bomber\.com)?/obj/\d+/view/[^"?#]+)'),
    "lun.ua": ("lun", "LUN", "https://lun.ua",
               r'href="((?:https://lun\.ua)?/(?:uk/|ru/)?[^"?#]*?\d{6,}[^"?#]*)'),
}

DRY = "--dry" in sys.argv
SITE_ONLY = "--site" in sys.argv


# ----------------------------------------------------------------- утилиты

def log(*a):
    print(*a, flush=True)


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_json(path, default):
    try:
        return json.loads(pathlib.Path(path).read_text("utf-8"))
    except FileNotFoundError:
        return default


def save_json(path, obj):
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=1), "utf-8")


def source_of(url):
    host = urllib.parse.urlparse(url).netloc.lower()
    for dom, info in SOURCES.items():
        if host == dom or host.endswith("." + dom):
            return info
    return None


def fetch(url, tries=3):
    headers = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "uk-UA,uk;q=0.9,ru;q=0.8,en;q=0.6",
        "Accept-Encoding": "gzip, deflate",
    }
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                enc = (r.headers.get("Content-Encoding") or "").lower()
                if enc == "gzip":
                    raw = gzip.decompress(raw)
                elif enc == "deflate":
                    raw = zlib.decompress(raw)
                cs = r.headers.get_content_charset() or "utf-8"
                return raw.decode(cs, "replace")
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (403, 404, 410):
                break
        except Exception as e:  # noqa
            last = e
        time.sleep(3 * (i + 1))
    raise RuntimeError(f"не удалось открыть {url}: {last}")


def fetch_bytes(url, limit=9_000_000):
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": UA, "Accept": "image/jpeg,image/png,image/*;q=0.8"})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = r.read(limit + 1)
            return data if 1000 < len(data) <= limit else None
    except Exception:  # noqa
        return None


def with_page(url, n):
    if n <= 1:
        return url
    p = urllib.parse.urlparse(url)
    q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True) if k != "page"]
    q.append(("page", str(n)))
    return urllib.parse.urlunparse(p._replace(query=urllib.parse.urlencode(q)))


def strip_tags(s):
    s = re.sub(r"<br\s*/?>|</p>|</div>|</li>", "\n", s or "", flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t ]+", " ", s)
    s = re.sub(r"\n\s*\n\s*\n+", "\n\n", s)
    return s.strip()


PHONE_RE = re.compile(r"(?:\+?3?8?[\s\-]?)?\(?0\d{2}\)?[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}")


def hide_contacts(text):
    """Убирает телефоны, ссылки и ники из описания для клиента."""
    text = PHONE_RE.sub("", text or "")
    text = re.sub(r"https?://\S+|www\.\S+|t\.me/\S+|@[A-Za-z0-9_]{4,}", "", text)
    text = re.sub(r"(?im)^\s*(?:тел|телефон|звоните|дзвоніть|viber|вайбер|telegram)[\s.:]*$", "", text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


def norm_phone(p):
    d = re.sub(r"\D", "", p or "")
    if len(d) == 10 and d.startswith("0"):
        d = "38" + d
    if len(d) == 12 and d.startswith("380"):
        return "+" + d
    return None


def fmt_price(v):
    try:
        return f"{int(float(v)):,}".replace(",", " ")
    except (TypeError, ValueError):
        return str(v or "")


CUR = {"USD": "$", "UAH": "грн", "EUR": "€", "$": "$", "грн": "грн", "€": "€"}
RATES = {"USD": 41.5, "EUR": 45.0}  # запасной курс, обновляется с НБУ при каждом запуске


def load_rates(db):
    try:
        for r in json.loads(fetch("https://bank.gov.ua/NBUStatService/v1/statdirectory/exchange?json")):
            if r.get("cc") in ("USD", "EUR"):
                RATES[r["cc"]] = float(r["rate"])
        db["rates"] = dict(RATES)
    except Exception as ex:  # noqa
        log(f"курс НБУ не получен ({ex}), беру прошлый")
        RATES.update(db.get("rates") or {})


USD_RE = re.compile(r"(?:\$\s*(\d[\d\s.,]{2,9}\d)|(\d[\d\s.,]{2,9}\d)\s*(?:\$|usd|у\.?\s?е|дол))", re.I)


def usd_in_text(o, approx):
    """Ищет в тексте объявления цену в $, близкую к пересчитанной (±25%)."""
    text = f'{o.get("title", "")}\n{o.get("description", "")}'
    best = None
    for m in USD_RE.finditer(text):
        raw = (m.group(1) or m.group(2)).strip()
        raw = re.sub(r"[.,]\d{1,2}$", "", raw)  # копейки/центы
        try:
            val = int(re.sub(r"\D", "", raw))
        except ValueError:
            continue
        if 3000 <= val <= 3000000 and abs(val - approx) <= approx * 0.25:
            if best is None or abs(val - approx) < abs(best - approx):
                best = val
    return best


def price_usd(o):
    """Цена в долларах (гривны и евро переводятся по курсу НБУ)."""
    try:
        v = float(str(o.get("price")).replace(" ", "").replace(",", "."))
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    cur = (o.get("currency") or "").upper()
    if cur in ("UAH", "ГРН"):
        approx = v / RATES["USD"]
        exact = usd_in_text(o, approx)
        return exact if exact else round(approx / 100) * 100
    if cur in ("EUR", "€"):
        return round(v * RATES["EUR"] / RATES["USD"] / 100) * 100
    return v


def to_usd_text(v):
    """«48 000 грн» -> «1 100 $» в любом тексте параметра."""
    def rep(m):
        try:
            n = float(re.sub(r"[^\d.]", "", m.group(1).replace(",", ".")))
        except ValueError:
            return m.group(0)
        usd = n / RATES["USD"]
        return f"{fmt_price(round(usd / 10) * 10 if usd >= 100 else round(usd))} $"
    return re.sub(r"(\d[\d\s.,]*)\s*(?:грн|uah|₴)\.?", rep, str(v), flags=re.I)


def price_str(o):
    p = price_usd(o)
    return f"{fmt_price(p)} $" if p else "Цена по запросу"


# --------------------------------------------------------- разбор страниц

def meta_tags(page):
    out = {}
    for tag in re.findall(r"<meta\b[^>]*>", page, re.I):
        k = re.search(r'(?:property|name|itemprop)\s*=\s*["\']([^"\']+)', tag, re.I)
        v = re.search(r'content\s*=\s*"([^"]*)"', tag, re.I) or re.search(r"content\s*=\s*'([^']*)'", tag, re.I)
        if k and v:
            out.setdefault(k.group(1).lower(), html.unescape(v.group(1)))
    return out


def json_ld(page):
    out = []
    for block in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', page, re.S | re.I):
        try:
            out.append(json.loads(block.strip()))
        except Exception:  # noqa
            pass
    return out


def walk(o):
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from walk(v)


def as_list(x):
    if x is None:
        return []
    return x if isinstance(x, list) else [x]


def olx_state(page):
    m = re.search(r'__PRERENDERED_STATE__\s*=\s*"((?:[^"\\]|\\.)*)"', page)
    if not m:
        return None
    try:
        return json.loads(json.loads('"' + m.group(1) + '"'))
    except Exception:  # noqa
        return None


def parse_listing(src_code, url, page):
    d = {"title": "", "description": "", "price": None, "currency": "", "photos": [],
         "params": {}, "address": "", "seller_phone": None, "seller_name": ""}

    # 1) OLX — у него вся информация лежит в JSON внутри страницы
    if src_code == "olx":
        st = olx_state(page) or {}
        ad = (st.get("ad") or {}).get("ad") or {}
        if ad:
            d["title"] = ad.get("title") or ""
            d["description"] = strip_tags(ad.get("description") or "")
            pr = ad.get("price") or {}
            rp = pr.get("regularPrice") or {}
            d["price"], d["currency"] = rp.get("value"), rp.get("currencyCode") or rp.get("currencySymbol") or ""
            dv = str(pr.get("displayValue") or "")
            if "$" in dv and re.search(r"\d", dv):
                d["price"], d["currency"] = re.sub(r"\D", "", dv), "USD"
            for ph in ad.get("photos") or []:
                u = ph if isinstance(ph, str) else (ph.get("link") or ph.get("url") or "")
                if u:
                    d["photos"].append(u.replace("{width}", "1000").replace("{height}", "750"))
            for p in ad.get("params") or []:
                name = p.get("name") or p.get("key")
                val = p.get("value")
                if isinstance(val, dict):
                    val = val.get("label") or val.get("value")
                val = val or p.get("normalizedValue")
                if name and val not in (None, ""):
                    d["params"][str(name)] = str(val)
            loc = ad.get("location") or {}
            d["address"] = ", ".join(x for x in [
                (loc.get("cityName") or ""), (loc.get("districtName") or "")] if x)
            d["seller_name"] = ((ad.get("user") or {}).get("name") or "")
            for src in (ad, ad.get("user") or {}):
                if isinstance(src.get("isBusiness"), bool):
                    d["is_business"] = src["isBusiness"]
                    break

    # 2) Общие данные: Open Graph + JSON-LD (есть почти на всех сайтах)
    mt = meta_tags(page)
    d["title"] = d["title"] or mt.get("og:title") or mt.get("twitter:title") or ""
    if not d["title"]:
        t = re.search(r"<title>(.*?)</title>", page, re.S | re.I)
        d["title"] = strip_tags(t.group(1)) if t else ""
    for o in walk(json_ld(page)):
        if not d["description"] and isinstance(o.get("description"), str) and len(o["description"]) > 40:
            d["description"] = strip_tags(o["description"])
        for im in as_list(o.get("image")):
            u = im if isinstance(im, str) else (im.get("url") or im.get("contentUrl") if isinstance(im, dict) else None)
            if u and u.startswith("http") and u not in d["photos"]:
                d["photos"].append(u)
        if d["price"] is None and o.get("@type") in ("Offer", "AggregateOffer") and o.get("price"):
            d["price"], d["currency"] = o.get("price"), o.get("priceCurrency") or ""
        if "numberOfRooms" in o and o["numberOfRooms"] not in (None, "", {}):
            r = o["numberOfRooms"]
            d["params"].setdefault("Комнат", str(r.get("value") if isinstance(r, dict) else r))
        if isinstance(o.get("floorSize"), dict) and o["floorSize"].get("value"):
            d["params"].setdefault("Площадь", f'{o["floorSize"]["value"]} м²')
        if isinstance(o.get("address"), dict) and not d["address"]:
            a = o["address"]
            d["address"] = ", ".join(x for x in [a.get("addressLocality"), a.get("streetAddress")] if isinstance(x, str) and x)
        if isinstance(o.get("telephone"), str) and not d["seller_phone"]:
            d["seller_phone"] = norm_phone(o["telephone"])
    d["description"] = d["description"] or mt.get("og:description") or mt.get("description") or ""
    if mt.get("og:image") and mt["og:image"] not in d["photos"]:
        d["photos"].append(mt["og:image"])
    if d["price"] is None:
        for k in ("product:price:amount", "og:price:amount", "price"):
            if mt.get(k):
                d["price"] = mt[k]
                d["currency"] = mt.get(k.replace("amount", "currency"), "")
                break

    # 3) Телефон продавца — если он есть прямо в странице
    if not d["seller_phone"]:
        for cand in re.findall(r'tel:(\+?\d[\d\s\-()]{8,})', page) + \
                re.findall(r'"(?:phone|phoneNumber|telephone|phones?)"\s*:\s*"(\+?\d[\d\s\-()]{8,})"', page):
            p = norm_phone(cand)
            if p:
                d["seller_phone"] = p
                break
    if not d["seller_phone"]:
        m = PHONE_RE.search(d["description"])
        if m:
            d["seller_phone"] = norm_phone(m.group(0))

    # 4) Параметры из текста, если сайт их не отдал
    text = f'{d["title"]}\n{d["description"]}'
    have = " ".join(d["params"].keys()).lower()
    if not re.search(r"комнат|кімнат", have):
        m = re.search(r"\b([1-6])\s*-?\s*(?:х\s*)?(?:к\b|кк\b|комн|кімн|room)", text, re.I)
        if m:
            d["params"]["Комнат"] = m.group(1)
    if not re.search(r"площ", have):
        m = re.search(r"(\d{2,3}(?:[.,]\d)?)\s*(?:м²|м2|кв\.?\s*м)", text, re.I)
        if m:
            d["params"]["Площадь"] = m.group(1).replace(",", ".") + " м²"
    if not re.search(r"этаж|поверх", have):
        m = re.search(r"\b(\d{1,2})\s*/\s*(\d{1,2})\s*(?:эт|пов)", text, re.I) or \
            re.search(r"(?:эт|пов)\w*\.?\s*(\d{1,2})\s*(?:/|из|з)\s*(\d{1,2})", text, re.I)
        if m:
            d["params"]["Этаж"] = f"{m.group(1)} из {m.group(2)}"
    body_text = strip_tags(re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", page, flags=re.S | re.I))[:20000]
    if not re.search(r"этаж|поверх", " ".join(d["params"].keys()), re.I):
        m = re.search(r"(?:поверх|этаж)\w*\s*:?\s*(\d{1,2})\s*(?:/|из|з)\s*(\d{1,2})", body_text, re.I)
        if m:
            d["params"]["Этаж"] = f"{m.group(1)} из {m.group(2)}"
    if d["price"] is None and src_code == "m2b":
        m = re.search(r"(\d{1,3}(?:[ \u00a0]\d{3})+|\d{4,7})\s*\$", body_text)
        if m:
            d["price"], d["currency"] = re.sub(r"\D", "", m.group(1)), "USD"
    if d["price"] is None:
        m = re.search(r"(\d[\d\s]{3,9})\s*(\$|usd|у\.?\s?е|грн|€)", text, re.I)
        if m:
            d["price"] = re.sub(r"\s", "", m.group(1))
            c = m.group(2).lower()
            d["currency"] = "USD" if c in ("$", "usd") or c.startswith("у") else ("EUR" if c == "€" else "UAH")

    d["photos"] = [u for i, u in enumerate(d["photos"]) if u not in d["photos"][:i]][:20]
    d["title"] = strip_tags(d["title"])[:200]
    return d


OWNER_RE = re.compile(r"від власника|от собственника|от хозяина|від господаря|власник|собственник|хозяин|без комісі|без комисси|без посредник|без посередник", re.I)
AGENT_RE = re.compile(r"від агентства|от агентства|агентств|агенция|рі[еє]лтор|риелтор|риэлтор|посредник|посередник|комісія|комиссия|\bАН\b|послуги агент|услуги агент", re.I)


def card_label(chunk):
    """Метка продавца в карточке поисковой выдачи (m2bomber и др.)."""
    t = strip_tags(chunk)[:1500]
    if re.search(r"від агентства|от агентства|агентство", t, re.I):
        return "agent"
    if re.search(r"від власника|от собственника|власник|собственник", t, re.I):
        return "owner"
    return None


def seller_kind(d, label):
    """agent / owner / None + откуда взято."""
    if d.get("is_business") is True:
        return "agent", "OLX: бизнес-аккаунт"
    if label:
        return label, "метка на сайте"
    text = f'{d.get("title", "")}\n{d.get("description", "")}'
    a, o = AGENT_RE.search(text), OWNER_RE.search(text)
    if a and not re.search(r"без (?:комісі|комисси|посредник|посередник)", text, re.I):
        return "agent", f"в тексте: «{a.group(0)}»"
    if o:
        return "owner", f"в тексте: «{o.group(0)}»"
    if d.get("is_business") is False:
        return "owner", "OLX: частное лицо"
    return None, ""


def listing_key(src_code, url):
    m = re.search(r"/obj/(\d+)/", url)
    if m:
        return f"{src_code}:{m.group(1)}"
    m = re.search(r"-ID([A-Za-z0-9]+)\.html", url)
    if m:
        return f"{src_code}:{m.group(1)}"
    nums = re.findall(r"\d{5,}", url)
    return f"{src_code}:{nums[-1] if nums else url}"


def find_links(page, pattern, base):
    out = []
    for h in re.findall(pattern, page):
        u = h if h.startswith("http") else base + h
        u = u.replace("://m.olx.ua", "://www.olx.ua").replace("://m2bomber.com", "://ua.m2bomber.com")
        if u not in out:
            out.append(u)
    return out


# ------------------------------------------------------------ Telegram

def tg(method, **params):
    return _tg_send(method, json.dumps(params).encode(), "application/json")


def tg_files(method, fields, files):
    """Отправка с загрузкой файлов (фото), когда Telegram не может скачать их по ссылке."""
    boundary = f"----kv{int(time.time() * 1000)}"
    body = bytearray()
    for k, v in fields.items():
        body += f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    for name, data in files.items():
        body += (f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{name}.jpg"\r\n'
                 f'Content-Type: image/jpeg\r\n\r\n').encode() + data + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    return _tg_send(method, bytes(body), f"multipart/form-data; boundary={boundary}")


def _tg_send(method, body, ctype):
    token = os.environ.get("TG_TOKEN")
    if not token or DRY:
        log(f"  [telegram:{method}] (пропущено)")
        return {"ok": True}
    url = f"https://api.telegram.org/bot{token}/{method}"
    for _ in range(4):
        req = urllib.request.Request(url, data=body, headers={"Content-Type": ctype})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            info = json.loads(e.read() or b"{}")
            wait = (info.get("parameters") or {}).get("retry_after")
            if wait:
                time.sleep(int(wait) + 1)
                continue
            log(f"  telegram {method}: {info.get('description')}")
            return info
        except Exception as e:  # noqa
            log(f"  telegram {method}: {e}")
            time.sleep(5)
    return {"ok": False}


def e(s):
    return html.escape(str(s or ""), quote=False)


def params_line(o):
    p = o.get("params") or {}
    parts = []
    r = rooms_of(o)
    if r:
        parts.append(f"{r}-комн")
    for k, v in p.items():
        if "площ" in k.lower():
            v = str(v)
            parts.append(v if "м" in v else v + " м²")
            break
    fl, tot = None, building_floors(o)
    for k, v in p.items():
        if re.search(r"этаж|поверх", k, re.I) and not re.search(r"поверховість|этажность|этажей|поверхів", k, re.I):
            m = re.search(r"\d{1,2}", str(v))
            fl = m.group(0) if m else None
            break
    if fl and tot:
        parts.append(f"{fl}/{tot} эт.")
    elif fl:
        parts.append(f"{fl} эт.")
    elif tot:
        parts.append(f"дом {tot} эт.")
    return ", ".join(parts)


def send_photos(chat, urls):
    urls = urls[:10]
    if not urls:
        return
    # 1) скачиваем сами и загружаем в Telegram — так надёжнее всего
    files = {}
    for i, u in enumerate(urls):
        data = fetch_bytes(u)
        if data:
            files[f"p{i}"] = data
    if len(files) >= 2:
        media = [{"type": "photo", "media": f"attach://{k}"} for k in files]
        if tg_files("sendMediaGroup", {"chat_id": chat, "media": json.dumps(media)}, files).get("ok"):
            return
    if len(files) == 1:
        k = next(iter(files))
        if tg_files("sendPhoto", {"chat_id": chat}, {"photo": files[k]}).get("ok"):
            return
    # 2) запасной вариант — по ссылкам
    if len(urls) >= 2 and tg("sendMediaGroup", chat_id=chat,
                             media=[{"type": "photo", "media": u} for u in urls]).get("ok"):
        return
    tg("sendPhoto", chat_id=chat, photo=urls[0])


def post_to_channel(cfg, o, seller_phone, card_url, dup_of):
    chat = os.environ.get("TG_CHAT_ID")
    if not chat and not DRY:
        log("  нет TG_CHAT_ID — пропускаю отправку")
        return
    send_photos(chat, o.get("photos") or [])

    price = price_str(o)
    lines = [f'<b>#к{o["num"]}</b>  🏠 {e(params_line(o) or o["title"])}']
    if price_usd(o):
        lines.append(f"💰 <b>{e(price)}</b>")
    if o.get("address"):
        lines.append(f'📍 {e(o["address"])}')
    lines.append(f'<i>{e(o["title"])}</i>')
    lines.append("")
    sk = o.get("seller_kind")
    if sk == "owner":
        lines.append(f'👤 Продаёт: <b>ВЛАДЕЛЕЦ</b> ({e(o.get("seller_why"))})')
    elif sk == "agent":
        lines.append(f'🏢 Продаёт: <b>РИЕЛТОР / агентство</b> ({e(o.get("seller_why"))})')
    else:
        lines.append("❔ Кто продаёт — не указано")
    if seller_phone:
        lines.append(f'☎️ Продавец: <code>{e(seller_phone)}</code>' + (f' ({e(o.get("seller_name"))})' if o.get("seller_name") else ""))
    else:
        lines.append("☎️ Телефон продавца — в оригинале объявления (кнопка «Показать телефон»)"
                     if o.get("source") != "m2b" else "☎️ Телефон продавца — на странице M2bomber (нужен вход)")
    lines.append(f'🔗 Оригинал ({e(o["source_name"])}): {e(o["url"])}')
    lines.append(f"👤 Ссылка для клиента:\n<code>{e(card_url)}</code>")
    if cfg.get("min_building_floors", 9) and building_floors(o) is None:
        lines.append("ℹ️ Этажность дома не указана — проверьте")
    if dup_of:
        lines.append(f"⚠️ Возможно, та же квартира, что и #к{dup_of}")
    desc = o.get("description") or ""
    text = "\n".join(lines)
    room = 4000 - len(text) - 10
    if desc and room > 200:
        text += "\n\n" + e(desc[:room] + ("…" if len(desc) > room else ""))
    tg("sendMessage", chat_id=chat, text=text, parse_mode="HTML", disable_web_page_preview=True)
    time.sleep(4)  # чтобы Telegram не ругался на частые сообщения


# ---------------------------------------------------------------- сайт

CSS = """
:root{--bg:#f6f4ef;--card:#fff;--ink:#1d1d1f;--mute:#6b6b70;--acc:#0b6e4f;--acc2:#e8f3ee;--line:#e6e2d8}
*{box-sizing:border-box}body{margin:0;font:16px/1.5 -apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;background:var(--bg);color:var(--ink)}
a{color:var(--acc)}.wrap{max-width:860px;margin:0 auto;padding:16px}
header.top{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:14px 16px;background:var(--card);border-bottom:1px solid var(--line);position:sticky;top:0;z-index:5}
header.top b{font-size:15px}header.top a.call{white-space:nowrap}
.gal{display:flex;gap:8px;overflow-x:auto;scroll-snap-type:x mandatory;border-radius:14px}
.gal img{height:300px;max-width:90%;object-fit:cover;border-radius:14px;scroll-snap-align:start;background:#ddd;flex:0 0 auto}
h1{font-size:24px;line-height:1.25;margin:18px 0 6px}.num{display:inline-block;background:var(--acc2);color:var(--acc);font-weight:700;border-radius:8px;padding:2px 10px;font-size:14px}
.price{font-size:28px;font-weight:800;margin:6px 0 2px}.addr{color:var(--mute)}
table{width:100%;border-collapse:collapse;margin:16px 0;background:var(--card);border-radius:12px;overflow:hidden}
td{padding:9px 12px;border-bottom:1px solid var(--line);vertical-align:top}td:first-child{color:var(--mute);width:45%}
.desc{white-space:pre-line;background:var(--card);padding:14px 16px;border-radius:12px}
.btns{display:flex;flex-wrap:wrap;gap:10px;margin:18px 0}.btn{flex:1 1 160px;text-align:center;padding:13px 16px;border-radius:12px;font-weight:700;text-decoration:none;background:var(--acc);color:#fff}
.btn.alt{background:var(--card);color:var(--acc);border:2px solid var(--acc)}
.note{color:var(--mute);font-size:14px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:14px}
.item{background:var(--card);border-radius:14px;overflow:hidden;text-decoration:none;color:inherit;border:1px solid var(--line)}
.item img{width:100%;height:170px;object-fit:cover;background:#ddd;display:block}.item div{padding:10px 12px}
.item .p{font-weight:800;font-size:18px}.item .t{color:var(--mute);font-size:14px}
.filters{display:flex;gap:8px;flex-wrap:wrap;margin:6px 0 16px}.filters select,.filters input{padding:9px 10px;border-radius:10px;border:1px solid var(--line);font-size:15px;background:#fff}
"""


def contact_block(cfg, num):
    ph = cfg["contact_phone"]
    digits = re.sub(r"\D", "", ph)
    msg = urllib.parse.quote(f"Здравствуйте! Интересует объект №{num}" if num else "Здравствуйте!")
    return f"""<div class="btns">
<a class="btn" href="tel:+{digits}">📞 Позвонить {e(ph)}</a>
<a class="btn alt" href="viber://chat?number=%2B{digits}">Viber</a>
<a class="btn alt" href="https://t.me/+{digits}?text={msg}">Telegram</a>
</div>"""


def page_shell(cfg, title, body, desc="", image=""):
    og = f'<meta property="og:image" content="{e(image)}">' if image else ""
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>{e(title)}</title><meta property="og:title" content="{e(title)}">
<meta property="og:description" content="{e(desc[:200])}">{og}
<style>{CSS}</style></head><body>
<header class="top"><b>{e(cfg.get("contact_name") or "Продажа квартир")} · {e(cfg.get("area_name", ""))}</b>
<a class="call" href="tel:+{re.sub(r"[^0-9]", "", cfg["contact_phone"])}">{e(cfg["contact_phone"])}</a></header>
<div class="wrap">{body}</div></body></html>"""


def build_card(cfg, o):
    price = price_str(o)
    imgs = "".join(f'<img src="{e(u)}" loading="lazy" referrerpolicy="no-referrer" alt="">' for u in o.get("photos") or [])
    rows = "".join(f"<tr><td>{e(k)}</td><td>{e(to_usd_text(v))}</td></tr>" for k, v in (o.get("params") or {}).items())
    desc = to_usd_text(hide_contacts(o.get("description") or ""))
    body = f"""
{f'<div class="gal">{imgs}</div>' if imgs else ''}
<span class="num">Объект №{o["num"]}</span>
<h1>{e(o["title"])}</h1>
<div class="price">{e(price)}</div>
{f'<div class="addr">📍 {e(o["address"])}</div>' if o.get("address") else ''}
{contact_block(cfg, o["num"])}
{f'<table>{rows}</table>' if rows else ''}
{f'<div class="desc">{e(desc)}</div>' if desc else ''}
<p class="note">Чтобы договориться о просмотре, позвоните или напишите и назовите номер объекта: <b>№{o["num"]}</b>.</p>
"""
    title = f'№{o["num"]} · {params_line(o) or o["title"]} · {price}'
    return page_shell(cfg, title, body, desc, (o.get("photos") or [""])[0])


def building_floors(o):
    """Сколько этажей в доме (None, если неизвестно)."""
    p = o.get("params") or {}
    for k, v in p.items():
        if re.search(r"поверховість|этажность|этажей|поверхів|floors", k, re.I):
            m = re.search(r"\d{1,2}", str(v))
            if m:
                return int(m.group(0))
    for k, v in p.items():
        if re.search(r"этаж|поверх", k, re.I):
            m = re.search(r"\d{1,2}\s*(?:/|из|з)\s*(\d{1,2})", str(v))
            if m:
                return int(m.group(1))
    text = f'{o.get("title", "")}\n{o.get("description", "")}'
    m = re.search(r"\b\d{1,2}\s*/\s*(\d{1,2})\b", text) or \
        re.search(r"(?:эт|пов)\w*\.?\s*\d{1,2}\s*(?:/|из|з)\s*(\d{1,2})", text, re.I) or \
        re.search(r"\b(\d{1,2})\s*-?\s*(?:ти|ми|х|и|ох|ех)?\s*(?:этажн|поверхов)", text, re.I)
    if m and 1 <= int(m.group(1)) <= 40:
        return int(m.group(1))
    return None


def floor_ok(cfg, o):
    need = int(cfg.get("min_building_floors", 9) or 0)
    if not need:
        return True
    f = building_floors(o)
    return f is None or f >= need


def rooms_of(o):
    for k, v in (o.get("params") or {}).items():
        if re.search(r"комнат|кімнат", k, re.I):
            m = re.search(r"\d", str(v))
            if m:
                return m.group(0)
    return None


def build_index(cfg, objs):
    items = []
    for o in sorted(objs, key=lambda x: -x["num"]):
        items.append({
            "n": o["num"], "t": params_line(o) or o["title"][:60], "a": o.get("address", ""),
            "p": price_usd(o), "c": "$",
            "i": (o.get("photos") or [""])[0],
            "r": rooms_of(o),
        })
    data = json.dumps(items, ensure_ascii=False).replace("</", "<\\/")
    body = f"""<h1>Квартиры на продажу</h1>
<p class="note">{e(cfg.get("area_name", ""))}. Назовите номер объекта при звонке.</p>
{contact_block(cfg, None)}
<div class="filters">
<select id="r"><option value="">Комнат: все</option><option>1</option><option>2</option><option>3</option><option value="4">4+</option></select>
<input id="mx" type="number" inputmode="numeric" placeholder="Цена до, $">
<input id="q" placeholder="Поиск: №, улица…">
</div>
<div class="grid" id="g"></div>
<script>
const D={data};
const g=document.getElementById('g'),r=document.getElementById('r'),mx=document.getElementById('mx'),q=document.getElementById('q');
const f=v=>v==null?'':Number(v).toLocaleString('ru-RU');
const esc=s=>String(s||'').replace(/[&<>"]/g,c=>({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}}[c]));
function draw(){{const rv=r.value,m=+mx.value||0,s=q.value.trim().toLowerCase();
g.innerHTML=D.filter(o=>(!rv||(rv==='4'?+o.r>=4:o.r===rv))&&(!m||!o.p||+o.p<=m)&&(!s||(('№'+o.n+' '+o.n+' '+o.t+' '+o.a).toLowerCase().includes(s)))).map(o=>
`<a class="item" href="o/${{o.n}}.html">${{o.i?`<img src="${{esc(o.i)}}" loading="lazy" referrerpolicy="no-referrer" alt="">`:''}}<div><span class="num">№${{o.n}}</span><div class="p">${{o.p?f(o.p)+' '+esc(o.c):'Цена по запросу'}}</div><div class="t">${{esc(o.t)}}</div><div class="t">${{esc(o.a)}}</div></div></a>`).join('')||'<p class="note">Ничего не найдено</p>';}}
[r,mx,q].forEach(x=>x.addEventListener('input',draw));draw();
</script>"""
    return page_shell(cfg, "Квартиры на продажу · " + cfg.get("area_name", ""), body)


def build_site(cfg, db):
    (DOCS / "o").mkdir(parents=True, exist_ok=True)
    (DOCS / ".nojekyll").write_text("")
    objs = [o for o in db["objects"].values() if floor_ok(cfg, o)]
    keep = {f'{o["num"]}.html' for o in objs}
    for f in (DOCS / "o").glob("*.html"):  # убираем старые/отфильтрованные страницы
        if f.name not in keep:
            f.unlink()
    for o in objs:
        (DOCS / "o" / f'{o["num"]}.html').write_text(build_card(cfg, o), "utf-8")
    (DOCS / "index.html").write_text(build_index(cfg, objs), "utf-8")
    log(f"Сайт: {len(objs)} карточек")


def site_url(cfg):
    if cfg.get("site_url"):
        return cfg["site_url"].rstrip("/")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" in repo:
        owner, name = repo.split("/", 1)
        if name.lower() == f"{owner.lower()}.github.io":
            return f"https://{owner.lower()}.github.io"
        return f"https://{owner.lower()}.github.io/{name}"
    return "https://ВАШ-ЛОГИН.github.io/kvartiry"


# ---------------------------------------------------------------- главное

def signature(o):
    p = o.get("params") or {}
    area = next((v for k, v in p.items() if "площ" in k.lower()), "")
    area = re.search(r"\d+", str(area))
    p = price_usd(o)
    if not area or not p:
        return None
    return f'{area.group(0)}|{int(p)}'


def main():
    cfg = load_json(CONFIG_FILE, None)
    if not cfg:
        sys.exit("Нет config.json")
    db = load_json(DATA_FILE, {"next_num": 1, "objects": {}, "warned": ""})
    base = site_url(cfg)
    load_rates(db)

    if SITE_ONLY:
        build_site(cfg, db)
        return

    sigs = {signature(o): o["num"] for o in db["objects"].values() if signature(o)}
    new_total, limit, problems = 0, int(cfg.get("max_new_per_run", 25)), []

    for s in cfg.get("searches", []):
        url = (s.get("url") or "").strip()
        if not url.startswith("http"):
            continue
        info = source_of(url)
        if not info:
            log(f"Неизвестный сайт: {url}")
            continue
        code, name, base_url, pattern = info
        pattern = s.get("link_regex") or pattern
        log(f"\n== {name}: {url}")
        links, labels = [], {}
        for n in range(1, int(s.get("pages", cfg.get("pages", 2))) + 1):
            try:
                page = fetch(with_page(url, n))
            except Exception as ex:  # noqa
                log(f"  ошибка: {ex}")
                break
            found = [u for u in find_links(page, pattern, base_url) if u not in links]
            hrefs = [(m.start(), m.group(1)) for m in re.finditer(pattern, page)]
            for i, (pos, h) in enumerate(hrefs):
                u = (h if h.startswith("http") else base_url + h).replace("://m.olx.ua", "://www.olx.ua")
                end = hrefs[i + 1][0] if i + 1 < len(hrefs) else pos + 3000
                if u not in labels:
                    labels[u] = card_label(page[pos:end])
            log(f"  стр. {n}: ссылок {len(found)}")
            if not found:
                break
            links += found
            time.sleep(2)
        if not links:
            problems.append(name)
            continue

        for link in links:
            if new_total >= limit:
                break
            key = listing_key(code, link)
            if key in db["objects"] or key in db.setdefault("skipped", []):
                continue
            try:
                page = fetch(link)
            except Exception as ex:  # noqa
                log(f"  {link}: {ex}")
                continue
            d = parse_listing(code, link, page)
            d["seller_kind"], d["seller_why"] = seller_kind(d, labels.get(link))
            if not d["title"]:
                log(f"  {link}: не удалось разобрать")
                continue
            if not floor_ok(cfg, d):
                log(f"  пропуск (дом {building_floors(d)} эт.): {d['title'][:60]}")
                db["skipped"].append(key)
                db["skipped"] = db["skipped"][-5000:]
                continue
            num = db["next_num"]
            db["next_num"] += 1
            o = {"num": num, "key": key, "source": code, "source_name": name, "url": link,
                 "added": now_iso(), "title": d["title"], "description": d["description"],
                 "price": d["price"], "currency": d["currency"], "photos": d["photos"],
                 "params": d["params"], "address": d["address"], "seller_name": d["seller_name"],
                 "seller_kind": d["seller_kind"], "seller_why": d["seller_why"]}
            # телефон продавца НЕ сохраняем в файл (репозиторий публичный) — только в Telegram
            sig = signature(o)
            dup = sigs.get(sig) if sig else None
            if sig and not dup:
                sigs[sig] = num
            card = f"{base}/o/{num}.html"
            log(f"  + #к{num} {d['title'][:70]} | {d['price']} {d['currency']} | тел: {d['seller_phone'] or '—'}")
            post_to_channel(cfg, o, d["seller_phone"], card, dup)
            db["objects"][key] = o
            new_total += 1
            save_json(DATA_FILE, db)  # сохраняем после каждого, чтобы не потерять номера
            time.sleep(2)

    today = datetime.date.today().isoformat()
    if problems and db.get("warned") != today:
        tg("sendMessage", chat_id=os.environ.get("TG_CHAT_ID"),
           text="⚠️ Сегодня не получилось собрать объявления с: " + ", ".join(problems) +
                ".\nСкорее всего, сайт временно не пустил сборщик или изменил страницу.")
        db["warned"] = today

    save_json(DATA_FILE, db)
    build_site(cfg, db)
    log(f"\nГотово. Новых: {new_total}. Всего в базе: {len(db['objects'])}")


if __name__ == "__main__":
    main()
