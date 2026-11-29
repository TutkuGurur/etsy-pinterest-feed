"""Etsy mağazalarındaki yeni ürünlerden Pinterest'e toplu yüklenecek CSV dosyaları üretir.

Çalışma mantığı:
1. Her mağazanın herkese açık Etsy RSS akışını okur (giriş yok, en son 10 ürün).
2. Pinterest profil akışındaki son pinlerin hangi Etsy ürününe gittiğine bakar.
3. Zaten pinlenmiş ürünleri ayıklar; kalan yeni ürünleri bulunduğu günün CSV
   dosyasına ekler (docs/csv/pinler-YYYY-AA-GG.csv). Her ürün yalnızca bir
   dosyada yer alır, böylece her dosyayı bir kez yüklemek yeterli olur.
4. docs/index.html dosyaları ve kaçının Pinterest'te göründüğünü listeler.

Durum data/state.json içinde tutulur. Sadece Python standart kütüphanesini kullanır.
"""

import csv
import html
import io
import json
import re
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

SHOPS = ["LyluneCreativeArt", "InkyraDesigns"]
PINTEREST_USER = "LyluneCreativeArt"
BOARD = "EYTS"                # pinlerin kaydedileceği Pinterest panosunun tam adı

TITLE_LIMIT = 100             # Pinterest pin başlığı sınırı
DESC_LIMIT = 500              # Pinterest pin açıklaması sınırı
KEEP_DAYS = 60                # index sayfasında gösterilen gün sayısı
TR = timezone(timedelta(hours=3))

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "data" / "state.json"
DOCS = ROOT / "docs"
CSV_DIR = DOCS / "csv"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
LISTING_RE = re.compile(r"etsy\.com/(?:[a-z\-]+/)?listing/(\d+)")
CSV_HEADER = ["Title", "Media URL", "Pinterest board", "Thumbnail",
              "Description", "Link", "Publish date", "Keywords"]


def log(msg):
    print(f"[{datetime.now(TR):%Y-%m-%d %H:%M}] {msg}", flush=True)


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
    root = ET.fromstring(fetch(f"https://www.etsy.com/shop/{shop}/rss"))
    items = []
    for it in root.iter("item"):
        link = (it.findtext("link") or "").strip()
        m = LISTING_RE.search(link)
        if not m:
            continue
        desc_html = html.unescape(it.findtext("description") or "")
        img = re.search(r'<img[^>]+src="([^"]+)"', desc_html)
        body = re.search(r'<p class="description">(.*?)</p>', desc_html, re.S)
        title = clean_text(it.findtext("title"))
        title = re.sub(r"\s+by\s+" + re.escape(shop) + r"\s*$", "", title)
        try:
            pub = parsedate_to_datetime(it.findtext("pubDate")).astimezone(timezone.utc)
        except Exception:
            pub = datetime.now(timezone.utc)
        items.append({
            "id": m.group(1),
            "shop": shop,
            "title": title,
            "link": link.split("?")[0],
            "image": full_size_image(img.group(1)) if img else "",
            "description": clean_text(body.group(1) if body else ""),
            "pub": pub.isoformat(),
        })
    return items


def pinned_listing_ids(state):
    """Pinterest profilindeki pinlerin gittiği Etsy ürün numaraları.

    Profil akışı yalnızca son ~25 pini veriyor; daha önce görülen pinler
    state içinde saklandığı için liste zamanla birikiyor.
    """
    pin_map = state.setdefault("pins", {})  # pin_id -> listing_id ("" = Etsy dışı)
    root = ET.fromstring(fetch(f"https://www.pinterest.com/{PINTEREST_USER}/feed.rss"))
    for it in root.iter("item"):
        m = re.search(r"/pin/(\d+)", it.findtext("link") or "")
        if not m or m.group(1) in pin_map:
            continue
        pin_id = m.group(1)
        try:
            found = LISTING_RE.search(fetch(f"https://www.pinterest.com/pin/{pin_id}/", retries=1))
            pin_map[pin_id] = found.group(1) if found else ""
        except Exception as e:
            log(f"  pin {pin_id} okunamadı, sonraki çalışmada denenecek: {e}")
        time.sleep(1)
    return {v for v in pin_map.values() if v}


def csv_rows(items):
    out = io.StringIO()
    w = csv.writer(out, quoting=csv.QUOTE_ALL, lineterminator="\n")
    w.writerow(CSV_HEADER)
    for p in items:
        w.writerow([
            shorten(p["title"], TITLE_LIMIT),
            p["image"],
            BOARD,
            "",
            # Satır sonları CSV yüklemesinde sorun çıkarmasın diye tek satıra indiriliyor
            shorten(re.sub(r"\s+", " ", p["description"] or p["title"]), DESC_LIMIT),
            p["link"] + "?utm_source=pinterest&utm_medium=social",
            "",
            "",
        ])
    return out.getvalue()


def build_index(batches, pinned):
    rows = []
    for day in sorted(batches, reverse=True)[:KEEP_DAYS]:
        items = batches[day]
        done = sum(1 for p in items if p["id"] in pinned)
        status = ("✓ Pinterest'te" if done == len(items)
                  else f"{done}/{len(items)} pinli" if done else "Yüklenmedi")
        cls = "ok" if done == len(items) else "part" if done else "new"
        rows.append(
            f'<tr class="{cls}"><td>{day}</td><td>{len(items)}</td><td>{status}</td>'
            f'<td><a href="csv/pinler-{day}.csv" download>CSV indir</a></td></tr>')
    body = "\n".join(rows) or '<tr><td colspan="4">Henüz dosya yok.</td></tr>'
    return f"""<!doctype html>
<html lang="tr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Pinterest CSV</title>
<style>
:root {{ --bg:#faf8f5; --fg:#1f1d1a; --muted:#6b665f; --line:#e4dfd7; --ok:#2f7a4a; --new:#b3401e; }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#191816; --fg:#eeeae4; --muted:#a39d94; --line:#33302c; --ok:#6cc08b; --new:#ef8a68; }} }}
body {{ background:var(--bg); color:var(--fg); font:16px/1.5 system-ui, sans-serif; margin:0; padding:32px 16px; }}
main {{ max-width:640px; margin:0 auto; }}
h1 {{ font-size:22px; margin:0 0 4px; }} p {{ color:var(--muted); margin:0 0 24px; }}
table {{ width:100%; border-collapse:collapse; }}
th, td {{ text-align:left; padding:10px 8px; border-bottom:1px solid var(--line); }}
th {{ font-size:13px; color:var(--muted); font-weight:500; }}
tr.new td:nth-child(3) {{ color:var(--new); font-weight:600; }}
tr.ok td:nth-child(3) {{ color:var(--ok); }}
a {{ color:inherit; }}
</style></head><body><main>
<h1>Pinterest'e yüklenecek ürünler</h1>
<p>Her gün bulunan yeni Etsy ürünleri ayrı bir dosyada. "Yüklenmedi" yazan dosyaları indirip
Pinterest → Ayarlar → Toplu Pin oluştur → .csv dosyası yükle kutusuna bırak. Her dosyayı bir kez yüklemen yeterli.</p>
<table><thead><tr><th>Gün</th><th>Ürün</th><th>Durum</th><th></th></tr></thead>
<tbody>
{body}
</tbody></table>
</main></body></html>
"""


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    state = json.loads(STATE_FILE.read_text("utf-8")) if STATE_FILE.exists() else {}
    known = state.setdefault("items", {})          # listing_id -> ürün (+ "day": CSV günü)
    skipped = set(state.setdefault("skipped", []))  # dosyaya girmeden önce zaten pinliydi
    today = datetime.now(TR).strftime("%Y-%m-%d")

    # Eski RSS sürümünden kalan ürünleri bugünün dosyasına taşı
    for p in state.pop("feed", {}).values():
        known.setdefault(p["id"], {**p, "day": today})

    fresh, errors = [], 0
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
        log(f"Pinterest: {len(pinned)} Etsy ürünü pinli görünüyor")
        pin_check_ok = True
    except Exception as e:
        # Pin kontrolü yapılamadan ürün eklersek zaten pinli bir ürün tekrar dosyaya girebilir;
        # bu turda yeni ürün eklenmez, bir sonraki çalışmada tekrar denenir.
        log(f"Pinterest profil akışı okunamadı, bu turda yeni ürün eklenmiyor: {e}")
        errors += 1
        pinned, pin_check_ok = set(), False

    added = []
    for p in fresh:
        if not p["image"]:
            continue
        if p["id"] in known:
            known[p["id"]].update(p)        # başlık/görsel değiştiyse güncelle
            continue
        if not pin_check_ok:
            continue
        if p["id"] in pinned or p["id"] in skipped:
            skipped.add(p["id"])
            continue
        known[p["id"]] = {**p, "day": today}
        added.append(p)

    for p in added:
        log(f"  + yeni: [{p['shop']}] {shorten(p['title'], 70)}")
    if not added:
        log("Yeni ürün yok.")

    # Günlere göre dosyalar
    batches = {}
    for p in known.values():
        batches.setdefault(p["day"], []).append(p)
    cutoff = (datetime.now(TR) - timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    CSV_DIR.mkdir(parents=True, exist_ok=True)
    for day, items in batches.items():
        if day < cutoff:
            continue
        items.sort(key=lambda p: p["pub"])
        (CSV_DIR / f"pinler-{day}.csv").write_text(csv_rows(items), "utf-8")
    for f in CSV_DIR.glob("pinler-*.csv"):
        if f.stem.removeprefix("pinler-") < cutoff:
            f.unlink()
    state["items"] = {k: v for k, v in known.items() if v["day"] >= cutoff}
    state["skipped"] = sorted(skipped)

    if pin_check_ok:
        state["pinned_seen"] = sorted(pinned | set(state.get("pinned_seen", [])))
    all_pinned = set(state.get("pinned_seen", []))
    (DOCS / "index.html").write_text(
        build_index({d: b for d, b in batches.items() if d >= cutoff}, all_pinned), "utf-8")
    old_feed = DOCS / "feed.xml"
    if old_feed.exists():
        old_feed.unlink()

    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), "utf-8")
    waiting = sum(1 for p in state["items"].values() if p["id"] not in all_pinned)
    log(f"{len(added)} yeni ürün eklendi; Pinterest'te henüz görünmeyen: {waiting}")
    # Bir kaynak okunamadıysa iş hata versin ki GitHub Actions'ta kırmızı görünsün
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
