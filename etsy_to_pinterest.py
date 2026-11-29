"""Etsy mağazalarındaki yeni ürünlerden Pinterest'in otomatik yayınlayacağı bir RSS akışı üretir.

Çalışma mantığı:
1. Her mağazanın herkese açık Etsy RSS akışını okur (giriş yok, en son 10 ürün).
2. Pinterest profil akışındaki son pinlerin hangi Etsy ürününe gittiğine bakar.
3. Zaten pinlenmiş ürünleri ayıklar, kalanları docs/feed.xml dosyasına ekler.
   Pinterest "RSS'ten otomatik yayınla" bu dosyayı okuyup yeni ürünleri pinler.

Durum data/state.json içinde tutulur; ürünler akıştan düşse bile feed.xml'de kalır.
Sadece Python standart kütüphanesini kullanır.
"""

import html
import json
import re
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path

SHOPS = ["LyluneCreativeArt", "InkyraDesigns"]
PINTEREST_USER = "LyluneCreativeArt"

FEED_TITLE = "LyluneCreativeArt & InkyraDesigns - New on Etsy"
FEED_LINK = "https://www.etsy.com/shop/LyluneCreativeArt"
MAX_FEED_ITEMS = 100          # akışta tutulan en fazla ürün
TITLE_LIMIT = 100             # Pinterest pin başlığı sınırı
DESC_LIMIT = 500              # Pinterest pin açıklaması sınırı

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "data" / "state.json"
FEED_FILE = ROOT / "docs" / "feed.xml"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
LISTING_RE = re.compile(r"etsy\.com/(?:[a-z\-]+/)?listing/(\d+)")


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M}] {msg}", flush=True)


def fetch(url, retries=2):
    last = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA,
                "Accept": "application/rss+xml, application/xml, text/html;q=0.9, */*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            })
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8", errors="replace")
        except Exception as e:  # ağ hatası, 403 vb.
            last = e
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"{url} alınamadı: {last}")


def clean_text(s):
    """Etsy metinleri bazen iki kez kodlanmış (&amp;#39;) geliyor."""
    s = html.unescape(html.unescape(s or ""))
    s = re.sub(r"<br\s*/?>", "\n", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n\n", s).strip()
    # Açıklamanın başındaki "🔥 DESCRIPTION" gibi başlık satırını at
    s = re.sub(r"^[^\w\n]*DESCRIPTION[^\w\n]*\n+", "", s, flags=re.I)
    return s


def shorten(s, limit):
    s = s.strip()
    if len(s) <= limit:
        return s
    cut = s[: limit - 1]
    if " " in cut:
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip(" ,.;:-•|") + "…"


def full_size_image(url):
    # il_570xN.123_abc.jpg -> il_fullxfull.123_abc.jpg
    return re.sub(r"/il_[^./]+\.(\d+)", r"/il_fullxfull.\1", url)


def read_etsy_shop(shop):
    xml = fetch(f"https://www.etsy.com/shop/{shop}/rss")
    root = ET.fromstring(xml)
    items = []
    for it in root.iter("item"):
        link = (it.findtext("link") or "").strip()
        m = LISTING_RE.search(link)
        if not m:
            continue
        listing_id = m.group(1)
        raw_desc = it.findtext("description") or ""
        desc_html = html.unescape(raw_desc)
        img = re.search(r'<img[^>]+src="([^"]+)"', desc_html)
        body = re.search(r'<p class="description">(.*?)</p>', desc_html, re.S)
        title = clean_text(it.findtext("title"))
        title = re.sub(r"\s+by\s+" + re.escape(shop) + r"\s*$", "", title)
        pub = it.findtext("pubDate")
        try:
            pub_dt = parsedate_to_datetime(pub).astimezone(timezone.utc)
        except Exception:
            pub_dt = datetime.now(timezone.utc)
        items.append({
            "id": listing_id,
            "shop": shop,
            "title": title,
            "link": link.split("?")[0],
            "image": full_size_image(img.group(1)) if img else "",
            "description": clean_text(body.group(1) if body else ""),
            "pub": pub_dt.isoformat(),
        })
    return items


def pinned_listing_ids(state):
    """Pinterest profilindeki son pinlerin gittiği Etsy ürün numaraları.

    Profil akışı yalnızca son ~25 pini veriyor; daha önce görülen pinler
    state içinde saklandığı için liste zamanla birikiyor.
    """
    pin_map = state.setdefault("pins", {})  # pin_id -> listing_id ("" = Etsy dışı)
    xml = fetch(f"https://www.pinterest.com/{PINTEREST_USER}/feed.rss")
    root = ET.fromstring(xml)
    for it in root.iter("item"):
        m = re.search(r"/pin/(\d+)", it.findtext("link") or "")
        if not m or m.group(1) in pin_map:
            continue
        pin_id = m.group(1)
        try:
            page = fetch(f"https://www.pinterest.com/pin/{pin_id}/", retries=1)
            found = LISTING_RE.search(page)
            pin_map[pin_id] = found.group(1) if found else ""
        except Exception as e:
            log(f"  pin {pin_id} okunamadı, sonraki çalışmada denenecek: {e}")
        time.sleep(1)
    return {v for v in pin_map.values() if v}


def build_feed(items):
    rss = ET.Element("rss", {
        "version": "2.0",
        "xmlns:media": "http://search.yahoo.com/mrss/",
    })
    ch = ET.SubElement(rss, "channel")
    ET.SubElement(ch, "title").text = FEED_TITLE
    ET.SubElement(ch, "link").text = FEED_LINK
    ET.SubElement(ch, "description").text = "New listings from my Etsy shops"
    ET.SubElement(ch, "language").text = "en-us"
    # Sabit tutuluyor ki ürün değişmedikçe dosya da değişmesin (gereksiz commit olmasın)
    newest = max((p["pub"] for p in items), default=datetime.now(timezone.utc).isoformat())
    ET.SubElement(ch, "lastBuildDate").text = format_datetime(datetime.fromisoformat(newest))
    for p in items:
        it = ET.SubElement(ch, "item")
        ET.SubElement(it, "title").text = shorten(p["title"], TITLE_LIMIT)
        ET.SubElement(it, "link").text = p["link"] + "?utm_source=pinterest&utm_medium=rss"
        ET.SubElement(it, "description").text = shorten(p["description"] or p["title"], DESC_LIMIT)
        ET.SubElement(it, "guid", {"isPermaLink": "false"}).text = f"etsy-{p['id']}"
        ET.SubElement(it, "pubDate").text = format_datetime(datetime.fromisoformat(p["pub"]))
        ET.SubElement(it, "enclosure", {"url": p["image"], "type": "image/jpeg", "length": "0"})
        ET.SubElement(it, "media:content", {"url": p["image"], "medium": "image", "type": "image/jpeg"})
    ET.indent(rss)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(rss, encoding="unicode") + "\n"


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    state =json.loads(STATE_FILE.read_text("utf-8")) if STATE_FILE.exists() else {}
    feed_items = state.setdefault("feed", {})    # listing_id -> ürün (akışta)
    skipped = set(state.setdefault("skipped", []))  # zaten pinli olduğu için atlananlar

    fresh = []
    errors = 0
    for shop in SHOPS:
        try:
            got = read_etsy_shop(shop)
            log(f"{shop}: Etsy akışında {len(got)} ürün")
            fresh += got
        except Exception as e:
            errors += 1
            log(f"{shop}: HATA {e}")

    try:
        pinned = pinned_listing_ids(state)
        log(f"Pinterest: {len(pinned)} Etsy ürünü zaten pinli görünüyor")
    except Exception as e:
        # Pin kontrolü yapılamadan ürün eklersek zaten pinli bir ürün tekrar pinlenebilir;
        # bu turda yeni ürün eklenmez, bir sonraki çalışmada tekrar denenir.
        log(f"Pinterest profil akışı okunamadı, bu turda yeni ürün eklenmiyor: {e}")
        errors += 1
        fresh = [p for p in fresh if p["id"] in feed_items]
        pinned = set()

    added = []
    for p in fresh:
        if not p["image"]:
            continue
        if p["id"] in feed_items:
            feed_items[p["id"]].update(p)   # başlık/görsel değiştiyse güncelle
            continue
        if p["id"] in pinned or p["id"] in skipped:
            skipped.add(p["id"])
            continue
        feed_items[p["id"]] = p
        added.append(p)

    for p in added:
        log(f"  + yeni: [{p['shop']}] {shorten(p['title'], 70)}")
    if not added:
        log("Yeni ürün yok.")

    ordered = sorted(feed_items.values(), key=lambda p: p["pub"], reverse=True)[:MAX_FEED_ITEMS]
    state["feed"] = {p["id"]: p for p in ordered}
    state["skipped"] = sorted(skipped)
    state.pop("last_run", None)

    FEED_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    FEED_FILE.write_text(build_feed(ordered), "utf-8")
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), "utf-8")
    log(f"feed.xml: {len(ordered)} ürün ({len(added)} yeni)")
    # Bir kaynak okunamadıysa iş hata versin ki GitHub Actions'ta kırmızı görünsün
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
