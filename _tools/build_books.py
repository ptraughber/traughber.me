#!/usr/bin/env python3
"""Rebuild the shelves on /books from Goodreads.

Usage (from the repo root):
    python3 _tools/build_books.py                 # read the "read" shelf's RSS feed
    python3 _tools/build_books.py export.csv      # or a library export (My Books -> Import and export)
    add --force to write the page even if far fewer books come back than are on it now

The books on the "currently-reading" shelf are stacked on a side table beside the shelves.

The RSS feed is public only while the Goodreads profile is visible to anyone (Settings ->
Privacy). A GitHub Action (.github/workflows/books.yml) runs this daily and publishes changes.
The feed has no binding or publisher: those are kept in the cache from a CSV import, or looked
up on Open Library by ISBN for new books.

Only books on the "read" shelf that are rated 4 or 5 stars, or not rated, are shown. They are shelved by the Dewey Decimal
Classification, the way a library catalogs them: one bookcase per main class,
books in call-number order, fiction classed under 800 Literature by language and
period (813.54 is American fiction of 1945-1999), then by author.

For each new book the script looks up, once:
  - Open Library: a cover, Dewey numbers, subjects and page count;
  - Wikipedia: the lead of the book's article, used as its short summary and,
    with the Dewey numbers and subjects, to decide which section it belongs in.
The cover is saved to books/covers/<id>.jpg (it is shown in the full-screen
view, and the colors down its left edge become the spine). Everything is remembered
in _tools/books_cache.json so later runs only look up books that are new.

To fix a book, edit its entry in _tools/books_cache.json and run the script again:
  "section"      force a Dewey number, like "823.914" or "973.7"
  "description"  the summary text
  "cover"        an image URL (also delete books/covers/<id>.jpg and its "color")
  "author_override"  the author's name, when Goodreads has it garbled
  "year_override"    the year first published, when Goodreads has it wrong
  "hide"         true to leave the book off the shelves
  "face"         true to stand the book face-out, its cover showing instead of its spine

Jekyll (GitHub Pages) skips folders starting with "_", so this script is not published.
"""
import colorsys
import csv
import email.utils
import hashlib
import html
import json
import re
import struct
import subprocess
import sys
import tempfile
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / "books" / "index.html"
COVERS = ROOT / "books" / "covers"
SPINES = ROOT / "books" / "spines"
# Photographs of the books' real spines, found by image search and cropped by hand (_tools/real_spines.md).
REAL_SPINES = SPINES / "real"
CACHE = ROOT / "_tools" / "books_cache.json"
GOODREADS_USER = "6672572"
RSS = "https://www.goodreads.com/review/list_rss/{user}?shelf={shelf}&page={page}"
READING = "currently-reading"
START, END = "<!-- shelves:start -->", "<!-- shelves:end -->"
DSTART, DEND = "<!-- data:start -->", "<!-- data:end -->"
RSTART, REND = "<!-- reading:start -->", "<!-- reading:end -->"
UA = "traughber.me-library-builder/1.0 (+https://traughber.me/books/)"

DEWEY = {
    "0": "Computer Science & General Works", "1": "Philosophy & Psychology", "2": "Religion",
    "3": "Social Sciences", "4": "Language", "5": "Science", "6": "Technology",
    "7": "Arts & Recreation", "8": "Literature", "9": "History & Geography",
}


def esc(s):
    return html.escape(s or "", quote=True)


def get(url):
    # curl uses the system's certificates, which some Python installs lack.
    r = subprocess.run(["curl", "-sSfL", "--max-time", "30", "-A", UA, url], capture_output=True)
    if r.returncode:
        raise OSError(r.stderr.decode().strip() or f"curl exit {r.returncode}")
    return r.stdout


def get_json(url):
    return json.loads(get(url).decode("utf-8"))


def q(s):
    return urllib.parse.quote(s, safe="")


def clean_isbn(s):
    return re.sub(r"[^0-9X]", "", s or "")


def split_title(t):
    """'Dune (Dune, #1)' -> ('Dune', 'Dune, #1')."""
    m = re.match(r"^(.*?)\s*\(([^()]*#\s*[\d.]+[^()]*)\)\s*$", t)
    return (m.group(1), m.group(2)) if m else (t, "")


def summarize(desc, limit=480):
    """Strip HTML and keep whole sentences up to about `limit` characters."""
    text = re.sub(r"<br\s*/?>", " ", desc or "", flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    sentences = re.findall(r".+?[.!?…][\"”’)]?(?=\s+[A-Z“\"'‘(]|$)", text)
    out = ""
    for s in sentences:
        if out and len(out) + len(s) + 1 > limit:
            break
        out = f"{out} {s}".strip()
    if len(out) > limit + 120 or not out:
        out = text[:limit].rsplit(" ", 1)[0].rstrip(",;:—-") + "…"
    return out


def last_name(author):
    parts = [p for p in re.sub(r"[.,]", " ", author).split() if p.lower() not in ("jr", "sr", "ii", "iii", "iv", "phd", "md")]
    return parts[-1] if parts else ""


BOOKISH = ("novel", "book", "memoir", "non-fiction", "nonfiction", "biography", "autobiography", "novella",
           "essay", "collection", "written by", "treatise", "play", "poem", "graphic", "manga", "work")
NOT_BOOK = ("film", "television", "tv ", "miniseries", "episode", "album", "song", "video game", "opera", "musical")


def wikipedia(title, author):
    """(lead, short description) of the book's English Wikipedia article, if one clearly matches."""
    lname = last_name(author).lower()
    norm = lambda t: re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", t.lower().replace("&", "and"))).strip()
    search = get_json("https://en.wikipedia.org/w/api.php?action=query&list=search&format=json&srlimit=4"
                      f"&srsearch={q(title + ' ' + author + ' book')}")
    for hit in search.get("query", {}).get("search", []):
        page = get_json(f"https://en.wikipedia.org/api/rest_v1/page/summary/{q(hit['title'].replace(' ', '_'))}")
        if page.get("type") != "standard":
            continue
        extract = page.get("extract") or ""
        desc = (page.get("description") or "").lower()
        lead = re.split(r"(?<=\.)\s", extract, 1)[0].lower()
        kind = desc or lead
        if any(w in kind for w in NOT_BOOK) or not any(w in kind for w in BOOKISH):
            continue
        named = norm(re.sub(r"\s*\(.*?\)$", "", page.get("title", "")))
        if lname and lname in f"{desc} {extract[:400].lower()}" and named in (norm(title.split(":")[0]), norm(title)):
            return extract, f"{desc} | {lead}"
    return "", ""


def author_description(author):
    """Wikipedia's short description of the author ('British author (born 1965)'), for their nationality."""
    search = get_json("https://en.wikipedia.org/w/api.php?action=query&list=search&format=json&srlimit=3"
                      f"&srsearch={q(author + ' writer')}")
    lname = last_name(author).lower()
    for hit in search.get("query", {}).get("search", []):
        page = get_json(f"https://en.wikipedia.org/api/rest_v1/page/summary/{q(hit['title'].replace(' ', '_'))}")
        first = re.split(r"(?<=[.])\s", page.get("extract") or "", 1)[0]
        about = f"{page.get('description', '')} | {first}"
        if lname in page.get("title", "").lower() and re.search(r"writer|author|novelist|journalist|poet|historian|scientist|professor|psycholog|economist|philosopher", about, re.I):
            return about
    return ""


def open_library(title, author, isbn):
    """Cover, description, first year, Dewey numbers, subjects and page count from Open Library."""
    fields = "&fields=key,cover_i,first_publish_year,ddc,subject,number_of_pages_median&limit=1"
    docs = []
    if isbn:
        docs = get_json(f"https://openlibrary.org/search.json?isbn={isbn}{fields}").get("docs", [])
    for t in dict.fromkeys([title, title.split(":")[0].strip()]):
        if not docs:
            docs = get_json(f"https://openlibrary.org/search.json?title={q(t)}&author={q(author)}{fields}").get("docs", [])
    if not docs:
        return {"ddc": [], "subjects": []}
    d = docs[0]
    desc = ""
    if d.get("key"):
        work = get_json(f"https://openlibrary.org{d['key']}.json")
        desc = work.get("description") or ""
        desc = desc.get("value", "") if isinstance(desc, dict) else desc
        # Drop the source notes and links Open Library often appends.
        desc = re.split(r"\r?\n\s*(?:-{3,}|\(\[source\]|\[source\]|Contains:|Also contained in)", desc)[0]
        desc = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", desc)
    return {
        "cover": f"https://covers.openlibrary.org/b/id/{d['cover_i']}-L.jpg" if d.get("cover_i") else "",
        "ol_description": desc,
        "year": str(d.get("first_publish_year") or ""),
        "ddc": (d.get("ddc") or [])[:12],
        "subjects": (d.get("subject") or [])[:40],
        "pages": d.get("number_of_pages_median") or 0,
    }


def find_cover(title, author):
    """Any edition's cover, for books whose own edition has none on Open Library."""
    for t in dict.fromkeys([title, title.split(":")[0].strip()]):
        docs = get_json(f"https://openlibrary.org/search.json?title={q(t)}&author={q(author)}&fields=cover_i&limit=10").get("docs", [])
        for d in docs:
            if d.get("cover_i"):
                return f"https://covers.openlibrary.org/b/id/{d['cover_i']}-L.jpg"
    return ""


def edition_info(isbn):
    """Binding and publisher of one edition, from Open Library."""
    try:
        d = get_json(f"https://openlibrary.org/isbn/{isbn}.json")
    except OSError:
        return {"binding": "", "publisher": ""}  # not in Open Library: remember that, don't ask again
    return {"binding": d.get("physical_format") or "", "publisher": (d.get("publishers") or [""])[0]}


def fetch_book(b):
    info = open_library(b["title"], b["author"], b["isbn"])
    try:
        lead, kind = wikipedia(b["title"], b["author"])
    except Exception as e:  # noqa: BLE001
        print(f"  wikipedia failed: {e}", file=sys.stderr)
        lead, kind = "", ""
    if not info.get("cover") and b["isbn"]:
        info["cover"] = f"https://covers.openlibrary.org/b/isbn/{b['isbn']}-L.jpg?default=false"
    info["description"] = lead or info.pop("ol_description", "")
    info.pop("ol_description", None)
    info["kind"] = kind
    info["source"] = "wikipedia" if lead else "openlibrary"
    return info


# ---------------------------------------------------------------- classification (Dewey Decimal)

DIVISIONS = {
    "000": "Computer science & general works", "010": "Bibliographies", "020": "Library & information sciences",
    "030": "Encyclopedias & books of facts", "050": "Magazines, journals & serials", "060": "Associations & museums",
    "070": "News media, journalism & publishing", "080": "Quotations", "090": "Manuscripts & rare books",
    "100": "Philosophy", "110": "Metaphysics", "120": "Epistemology", "130": "Parapsychology & occultism",
    "140": "Philosophical schools of thought", "150": "Psychology", "160": "Philosophical logic", "170": "Ethics",
    "180": "Ancient, medieval & eastern philosophy", "190": "Modern western philosophy",
    "200": "Religion", "210": "Philosophy & theory of religion", "220": "The Bible", "230": "Christianity",
    "240": "Christian practice & observance", "250": "Christian pastoral practice", "260": "Christian organization & worship",
    "270": "History of Christianity", "280": "Christian denominations", "290": "Other religions",
    "300": "Social sciences, sociology & anthropology", "310": "Statistics", "320": "Political science", "330": "Economics",
    "340": "Law", "350": "Public administration & military science", "360": "Social problems & social services",
    "370": "Education", "380": "Commerce, communications & transportation", "390": "Customs, etiquette & folklore",
    "400": "Language", "410": "Linguistics", "420": "English & Old English languages", "430": "German & related languages",
    "440": "French & related languages", "450": "Italian, Romanian & related languages", "460": "Spanish & Portuguese languages",
    "470": "Latin & Italic languages", "480": "Classical & modern Greek languages", "490": "Other languages",
    "500": "Science", "510": "Mathematics", "520": "Astronomy", "530": "Physics", "540": "Chemistry",
    "550": "Earth sciences & geology", "560": "Fossils & prehistoric life", "570": "Life sciences; biology",
    "580": "Plants (botany)", "590": "Animals (zoology)",
    "600": "Technology", "610": "Medicine & health", "620": "Engineering", "630": "Agriculture",
    "640": "Home & family management", "650": "Management & public relations", "660": "Chemical engineering",
    "670": "Manufacturing", "680": "Manufacture for specific uses", "690": "Construction of buildings",
    "700": "Arts", "710": "Area planning & landscape architecture", "720": "Architecture", "730": "Sculpture, ceramics & metalwork",
    "740": "Graphic arts & decorative arts", "750": "Painting", "760": "Printmaking & prints",
    "770": "Photography, computer art, film & video", "780": "Music", "790": "Sports, games & entertainment",
    "800": "Literature, rhetoric & criticism", "810": "American literature in English", "820": "English & Old English literatures",
    "830": "German & related literatures", "840": "French & related literatures", "850": "Italian, Romanian & related literatures",
    "860": "Spanish & Portuguese literatures", "870": "Latin & Italic literatures", "880": "Classical & modern Greek literatures",
    "890": "Other literatures",
    "900": "History", "910": "Geography & travel", "920": "Biography & genealogy", "930": "History of the ancient world",
    "940": "History of Europe", "950": "History of Asia", "960": "History of Africa", "970": "History of North America",
    "980": "History of South America", "990": "History of other areas",
}

# Fiction is classed by the literature it belongs to: 813 American fiction, 823 English fiction, and so on.
NATIONAL_FICTION = [
    (("american", "united states"), "813"), (("canadian",), "813"),
    (("english", "british", "scottish", "welsh", "irish", "australian", "new zealand", "south african"), "823"),
    (("german", "austrian", "swiss"), "833"), (("french", "belgian"), "843"), (("italian",), "853"),
    (("spanish", "mexican", "colombian", "argentine", "argentinian", "chilean", "peruvian", "cuban", "uruguayan"), "863"),
    (("portuguese", "brazilian"), "869.3"), (("latin", "roman"), "873"), (("greek",), "883"),
    (("swedish",), "839.73"), (("norwegian",), "839.823"), (("danish",), "839.813"), (("russian", "soviet"), "891.73"),
    (("polish",), "891.853"), (("czech",), "891.863"), (("israeli", "hebrew"), "892.43"), (("egyptian", "arabic"), "892.73"),
    (("turkish",), "894.353"), (("chinese",), "895.13"), (("japanese",), "895.63"), (("korean",), "895.73"),
    (("indian", "nigerian", "kenyan", "pakistani"), "823"),
]
AMERICAN_PERIODS = [(1776, ".1"), (1830, ".2"), (1861, ".3"), (1900, ".4"), (1945, ".52"), (2000, ".54"), (9999, ".6")]
ENGLISH_PERIODS = [(1745, ".5"), (1800, ".6"), (1837, ".7"), (1900, ".8"), (1945, ".912"), (2000, ".914"), (9999, ".92")]

# Used only when Open Library has no Dewey number for a nonfiction book.
SUBJECT_DEWEY = [
    (("computer", "software", "programming", "internet", "artificial intelligence"), "004"),
    (("psycholog", "logotherapy", "cognitive"), "150"),
    (("self-help", "habits", "happiness", "success"), "158"),
    (("philosophy", "ethics", "stoic"), "100"),
    (("religion", "christian", "buddhis", "bible", "god"), "200"),
    (("economics", "finance", "investing", "money"), "330"),
    (("politics", "political", "government"), "320"),
    (("sociology", "society", "education", "law"), "300"),
    (("science", "physics", "biology", "evolution", "chemistry", "mathematics", "astronomy"), "500"),
    (("medicine", "health", "nutrition", "diet"), "613"),
    (("business", "management", "leadership", "entrepreneur", "marketing", "startup"), "658"),
    (("cooking", "technology", "engineering"), "600"),
    (("art", "music", "sports", "design", "architecture", "photography", "film"), "700"),
    (("poetry", "essays", "literature"), "800"),
    (("biography", "autobiography", "memoir"), "920"),
    (("history", "war", "travel", "geography"), "900"),
]


def tidy(num):
    """'621.39092' -> '621.39'; Dewey call numbers on spine labels rarely run past three decimals."""
    whole, _, dec = num.partition(".")
    dec = dec[:3].rstrip("0")
    return f"{whole}.{dec}" if dec else whole


def dewey_numbers(ddcs):
    return [m.group(1) for m in (re.match(r"^\[?(\d{3}(?:\.\d+)?)", d.strip()) for d in ddcs) if m]


def most_specific(nums, prefix=""):
    """The most common class among an edition list (optionally within `prefix`), at its most specific."""
    nums = [n for n in nums if n.startswith(prefix)]
    if not nums:
        return ""
    top = max(dict.fromkeys(n[:3] for n in nums), key=lambda c: sum(n.startswith(c) for n in nums))
    return max((n for n in nums if n.startswith(top)), key=len)


def fiction_number(b, kind, author_kind, nums):
    """Dewey number for a work of fiction: its literature (from the author's nationality), then its period."""
    lead = kind.split("|")[-1]
    base = ""
    for text in (lead, author_kind):
        base = next((d for words, d in NATIONAL_FICTION if any(re.search(rf"\b{w}\b", text) for w in words)), "")
        if base:
            break
    lit = [n for n in nums if re.match(r"^8\d\d", n)]
    if not base:
        return most_specific(lit) or "813"
    year = int(b["year"]) if re.match(r"^\d+$", b["year"] or "") else 0
    periods = {"813": AMERICAN_PERIODS, "823": ENGLISH_PERIODS}.get(base)
    if not periods or not year:
        return most_specific(lit, base) or base
    names = [p for _, p in periods]
    want = names.index(next(p for limit, p in periods if year < limit))
    # Catalogers date an author by when they flourished, so allow the neighboring period too.
    for allowed in ([want], [want - 1, want + 1]):
        prefixes = [base + names[i] for i in allowed if 0 <= i < len(names)]
        found = [n for n in lit if any(n.startswith(pre) for pre in prefixes)]
        if found:
            return max(found, key=lambda n: (found.count(n), -len(n)))
    return base + names[want]


def classify(b, info):
    """The book's Dewey Decimal number, as a library catalog would give it ('' if unknown)."""
    forced = (info.get("section") or "").strip()
    if re.match(r"^\d{3}", forced):
        return forced

    kind = (info.get("kind") or "").lower()
    subjects = " | ".join(info.get("subjects") or []).lower()
    ddcs = info.get("ddc") or []
    nums = dewey_numbers(ddcs)
    nonfic_kind = any(w in kind for w in ("non-fiction", "nonfiction", "memoir", "biography", "history of", "essay"))
    fic_kind = not nonfic_kind and any(w in kind for w in ("novel", "novella", "short stor", "fiction", "fantasy", "graphic"))
    fic_ddc = any(re.match(r"^\[?(fic|j fic|e)\]?$", d.strip(), re.I) for d in ddcs) or bool(re.match(r"^8\d3(\.|$)", most_specific(nums)))
    fic_subject = re.search(r"(^|\| )(fiction|[a-z ,-]*fiction(, general)?)( \||$)", subjects) and "nonfiction" not in subjects

    if fic_kind or (not nonfic_kind and (fic_ddc or (fic_subject and not nums))):
        return tidy(fiction_number(b, kind, (info.get("author_kind") or "").lower(), nums))
    ddc = most_specific([n for n in nums if not re.match(r"^8\d3", n)])
    if not ddc:
        text = f"{kind} {subjects}"
        ddc = next((d for words, d in SUBJECT_DEWEY if any(re.search(r"\b" + re.escape(w), text) for w in words)), "")
    return tidy(ddc) if ddc else ""


def cutter(author):
    return re.sub(r"[^A-Za-z]", "", last_name(author))[:3].upper() or "ANON"


def sort_key(b):
    try:
        n = float(b["ddc"])
    except ValueError:
        n = 1000.0
    return (n, b["cutter"], last_name(b["author"]).lower(), b["series"].lower(), b["title"].lower())


# ---------------------------------------------------------------- covers and spines

def save_cover(book_id, url):
    dest = COVERS / f"{book_id}.jpg"
    if dest.exists():
        return True
    if not url:
        return False
    try:
        dest.write_bytes(get(url))
        # Shrink to at most 480px tall so the whole library stays light.
        subprocess.run(["sips", "-s", "format", "jpeg", "-s", "formatOptions", "72", "-Z", "480",
                        str(dest), "--out", str(dest)], check=True, capture_output=True)
        if dest.stat().st_size < 1500:  # Open Library's blank placeholder
            dest.unlink()
            return False
        return True
    except Exception as e:  # noqa: BLE001
        print(f"  cover failed for {book_id}: {e}", file=sys.stderr)
        if dest.exists():
            dest.unlink()
        return False


def image_size(path):
    out = subprocess.run(["sips", "-g", "pixelWidth", "-g", "pixelHeight", str(path)], capture_output=True, text=True, check=True).stdout
    return int(re.search(r"pixelWidth: (\d+)", out).group(1)), int(re.search(r"pixelHeight: (\d+)", out).group(1))


def bmp_pixels(path, height, width, crop=None):
    """The image (or a crop of it: (h, w, y, x)) shrunk to width x height, as rows of hex colors, top first."""
    with tempfile.TemporaryDirectory() as tmp:
        src, bmp = Path(path), Path(tmp) / "c.bmp"
        if crop:
            src = Path(tmp) / "c.jpg"
            ch, cw, cy, cx = crop
            subprocess.run(["sips", "-c", str(ch), str(cw), "--cropOffset", str(cy), str(cx), str(path), "--out", str(src)],
                           check=True, capture_output=True)
        subprocess.run(["sips", "-s", "format", "bmp", "-z", str(height), str(width), str(src), "--out", str(bmp)],
                       check=True, capture_output=True)
        data = bmp.read_bytes()
    off = struct.unpack_from("<I", data, 10)[0]
    bw, bh = struct.unpack_from("<ii", data, 18)
    step = struct.unpack_from("<H", data, 28)[0] // 8
    row = ((step * 8 * bw + 31) // 32) * 4
    rows = [[f"#{data[off + y * row + x * step + 2]:02x}{data[off + y * row + x * step + 1]:02x}{data[off + y * row + x * step]:02x}"
             for x in range(bw)] for y in range(abs(bh))]
    return rows[::-1] if bh > 0 else rows  # BMP rows run bottom-up unless the height is negative


def cover_strip(path, n=32):
    """Colors down the cover's left edge, top to bottom: where a jacket wraps onto the spine."""
    w, hgt = image_size(path)
    # Skip the first few pixels (scans often have a dark edge) and keep about a fifth of the width.
    rows = bmp_pixels(path, n, 1, crop=(hgt, max(1, w // 5), 0, max(0, w // 25)))
    return [r[0] for r in rows]


def spine_slice(src, dest):
    """A thin slice of the real cover from just inside its left edge, where the jacket's art wraps
    round onto the spine. Stretched across the spine on the page."""
    w, hgt = image_size(src)
    with tempfile.TemporaryDirectory() as tmp:
        crop = Path(tmp) / "s.jpg"
        subprocess.run(["sips", "-c", str(hgt), str(max(3, round(w * 0.05))), "--cropOffset", "0", str(max(1, round(w * 0.03))),
                        str(src), "--out", str(crop)], check=True, capture_output=True)
        subprocess.run(["sips", "-s", "format", "jpeg", "-s", "formatOptions", "80", "-z", "360", "16", str(crop), "--out", str(dest)],
                       check=True, capture_output=True)


def cover_palette(path):
    """The cover's main colors and their share of it, most common first."""
    pixels = [c for row in bmp_pixels(path, 36, 24) for c in row]
    buckets = {}
    for c in pixels:
        r, g, b = (int(c[i:i + 2], 16) for i in (1, 3, 5))
        buckets.setdefault((r // 48, g // 48, b // 48), []).append(c)
    pal = [[mix(cs), round(len(cs) / len(pixels), 3)] for cs in buckets.values()]
    return sorted(pal, key=lambda x: -x[1])[:16]


def spine_ink(palette, behind):
    """The lettering color: a color the cover itself uses that stands out from the spine's ground,
    as a printed title does. Falls back to cream or black."""
    best, score = None, 0
    for c, share in palette:
        if not 0.008 <= share <= 0.4:
            continue
        k = contrast(c, behind)
        sc = k * (1 + 0.5 * colorsys.rgb_to_hsv(*rgb(c))[1])
        if k >= 3.2 and sc > score:
            best, score = c, sc
    return best or max(("#f7efdc", "#16110c"), key=lambda c: contrast(c, behind))


def h(book_id, salt=""):
    return int(hashlib.md5(f"{book_id}{salt}".encode()).hexdigest(), 16)


CLOTHS = ["#5b1f1f", "#1f3b2e", "#22304f", "#4a3418", "#3d1f3f", "#2f2f2f", "#5a4a1c", "#6b2b1a"]


def rgb(c):
    return tuple(int(c[i:i + 2], 16) / 255 for i in (1, 3, 5))


def luminance(c):
    lin = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in rgb(c)]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contrast(a, b):
    la, lb = sorted((luminance(a), luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def mix(colors):
    vals = [rgb(c) for c in colors]
    return "#" + "".join(f"{round(sum(v[i] for v in vals) / len(vals) * 255):02x}" for i in range(3))


def spine_paint(strip, book_id):
    """(background, ink, base color) for a spine: the cover's color bands, and a legible text color."""
    if not strip:
        base = CLOTHS[h(book_id) % len(CLOTHS)]
        return base, "#e3c66e", base
    # Merge neighboring rows of similar color into bands, as a printed jacket would have.
    dist = lambda a, b: sum(abs(x - y) for x, y in zip(rgb(a), rgb(b))) * 255
    for threshold in (30, 45, 70, 110):
        bands = []
        for i, c in enumerate(strip):
            if bands and dist(mix(bands[-1][1]), c) < threshold:
                bands[-1][1].append(c)
            else:
                bands.append([i, [c]])
        if len(bands) <= 7:
            break
    n = len(strip)
    stops = []
    for start, cols in bands:
        a, b = start / n * 100, (start + len(cols)) / n * 100
        stops.append(f"{mix(cols)} {a:.0f}% {b:.0f}%")
    bg = f"linear-gradient({','.join(stops)})" if len(stops) > 1 else mix(strip)
    # The title runs down roughly the top two-thirds of the spine.
    behind = mix(strip[int(n * 0.05):int(n * 0.68)])
    options = ["#f7efdc", "#16110c"] + [mix(c) for _, c in bands]
    vivid = [c for c in options[2:] if contrast(c, behind) >= 4.5 and colorsys.rgb_to_hls(*rgb(c))[2] > 0.45]
    ink = vivid[0] if vivid else max(options[:2], key=lambda c: contrast(c, behind))
    return bg, ink, mix(strip)


def shelf_html(books):
    groups = {}
    for b in books:
        groups.setdefault(b["ddc"][:1] or "U", []).append(b)
    out = []
    for key in [k for k in "0123456789U" if k in groups]:
        items = sorted(groups[key], key=sort_key)
        num, name = (f"{key}00", DEWEY[key]) if key != "U" else ("", "Awaiting classification")
        out.append(f'<section class="bay" data-class="{esc(key)}" aria-label="{esc(num + " " + name)}">')
        out.append('<ul class="shelf">')
        for b in items:
            q_ = esc(f'{b["title"]} {b["author"]} {b["series"]} {b["call"]}'.lower())
            out.append(f'<li data-q="{q_}">{book_html(b)}</li>')
        out.append("</ul></section>")
    return "\n".join(out)


def stack_html(books):
    """The books being read, lying one on another on the side table, the longest at the bottom."""
    items = sorted(books, key=lambda b: (-book_size(b)[1], -book_size(b)[0], b["id"]))
    out = []
    for b in reversed(items):  # top of the stack first
        w, hf = book_size(b)
        nudge = h(b["id"], "s") % 17 - 8
        tilt = (h(b["id"], "t") % 7 - 3) / 4
        out.append(f'<li style="--w:{w};--hf:{hf:.2f};--sx:{nudge}px;--tilt:{tilt:.2f}deg">{book_html(b)}</li>')
    return "\n".join(out)


def book_size(b):
    """A spine's thickness (px at full scale) and height (as a fraction of the tallest spine)."""
    pages = b["pages"] or 180 + h(b["id"], "p") % 260
    kind = b["kind"]
    # Thickness from the page count (hardcover boards add a little; mass-market paper is thin),
    # height from the format, as fractions of the tallest spine.
    per, extra, lo, spread = {"hc": (15, 16, .92, 9), "pb": (16, 12, .81, 8), "mm": (19, 10, .70, 5)}.get(kind, (15, 14, .86, 12))
    width = max(18, min(64, round(extra + pages / per)))
    height = lo + (h(b["id"], "h") % spread) / 100
    if b.get("face"):
        # Standing face-out: as wide as its cover is, at the book's height.
        return max(round(b["face"] * 192 * height), 60), height
    real = b.get("real")
    if real:
        # The photo's own proportions give the book's thickness against its height (spines are 192px
        # at full height). A spine photographed at an angle comes out squeezed, so never go much
        # thinner than the page count suggests.
        width = max(round(real * 192 * height), round(width * .6), 10)
    return width, height


def book_html(b):
    kind = b["kind"]
    width, height = book_size(b)
    real = b.get("real")
    old = b["year"].isdigit() and int(b["year"]) < 1960
    face = "serif" if old else ("caps" if h(b["id"], "f") % 5 < 2 else "sans")
    serif = face == "serif"
    order = " af" if h(b["id"], "o") % 5 < 2 else ""
    pub = imprint(b.get("publisher", "")) if kind != "cloth" else ""
    pub_html = f'<span class="pub"><span class="mark">{esc(pub.upper())}</span></span>' if pub else ""
    paint = f'url(spines/real/{b["id"]}.jpg) 0 0/100% 100%,{b["paint"][2]}' if real else b["paint"][0]
    if b.get("face"):
        paint = f'url(covers/{b["id"]}.jpg) 0 0/100% 100%,{b["paint"][2]}'
    creases = f';--cx:{h(b["id"], "x") % 60}px;--cy:{h(b["id"], "y") % 300}px' if kind in ("pb", "mm") else ""
    year = f'<span class="y">{esc(b["year"])}</span>' if b["year"] else ""
    label = f'{b["title"]} by {b["author"]}' + (f', {b["year"]}' if b["year"] else "")
    title = b["title"] if serif else b["title"].upper()
    author = last_name(b["author"]) if serif else last_name(b["author"]).upper()
    return (
        f'<button class="book {face} {kind}{order}{" real" if real else ""}{" face" if b.get("face") else ""}" type="button" data-id="{esc(b["id"])}" '
        f'style="--w:{width};--hf:{height:.2f};--bg:{paint};--ink:{b["paint"][1]}{creases}" aria-label="{esc(label)}">'
        f'<span class="title"><span class="fit" data-max="18">{esc(title)}</span></span>'
        f'<span class="auth"><span class="fit" data-max="11" data-lines="1">{esc(author)}</span></span>'
        f'{pub_html}'
        f'<span class="slip" aria-hidden="true"><b>{esc(b["title"])}</b><span>{esc(b["author"])}</span>{year}</span>'
        f'</button>'
    )


# ---------------------------------------------------------------- main

def parse_date(s):
    for fmt in ("%Y/%m/%d", "%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(s.strip(), fmt)
        except ValueError:
            pass
    return None


def physical(binding):
    return bool(re.search(r"hardcover|paperback|library binding|leather|board", binding, re.I))


def binding_kind(b):
    """hc: hardcover in a dust jacket; pb: trade paperback; mm: mass-market paperback; cloth: no cover known."""
    s = b["binding"].lower()
    if "mass market" in s:
        return "mm"
    if "paperback" in s:
        return "pb"
    if physical(s):
        return "hc"
    # Ebooks and audiobooks: shelve them as the edition most people would own.
    return "hc" if (b["pages"] or 0) >= 300 else "pb"


def imprint(publisher):
    """The publisher's name as it is stamped at the foot of a spine: no "Books", "Publishing", "Audio"…"""
    p = re.sub(r"\(.*?\)", "", publisher)
    p = re.sub(r"\s*(?:and|&)\s+Company\b", "", p, flags=re.I)
    p = re.sub(r"\b(?:Audio|Books?|Publishing|Publishers|Publications|Hardcover|Paperbacks?|Inc\.?|LLC|Co\.|Group|Edition)\b", "", p, flags=re.I)
    p = re.sub(r"\s{2,}", " ", p).strip(" ,&-")
    # The short forms publishers actually stamp on their spines.
    p = p.split("/")[0].strip()
    p = re.sub(r"\s+(?:Modern Classics|International|Trade|Hardcovers?)$", "", p, flags=re.I)
    for pat, short in ((r"^Farrar, Straus", "FSG"), (r"^Simon,? &? ?Schuster", "Simon & Schuster"), (r"^New American Library", "NAL"),
                       (r"^University of (\w+) Press$", r"\1"), (r"^(\w+) University Press$", r"\1"), (r"^W\. ?W\. Norton", "W. W. Norton")):
        if re.search(pat, p, re.I):
            p = re.sub(pat + (".*" if "(" not in pat else ""), short, p, flags=re.I)
    return p


OVERRIDES = ("section", "description", "cover", "author_override", "year_override")


def wanted(rating):
    """Leave out books rated 1-3 stars; keep 4-5 stars and unrated (0)."""
    try:
        rating = float(rating or 0)
    except ValueError:
        rating = 0
    return not 0 < rating < 4


def book_row(book_id, title, author, isbn, year, orig, read, pages, binding="", publisher=""):
    title, series = split_title(title.strip())
    pages = re.sub(r"\D", "", str(pages or ""))
    return {
        "id": str(book_id).strip(), "title": title, "series": series,
        "author": re.sub(r"\s+", " ", author or "").strip(), "isbn": isbn,
        "year": (year or "").strip(), "orig": orig,
        "read": read.strftime("%Y-%m-%d") if read else "",
        "pages": int(pages) if pages else 0,
        "binding": (binding or "").strip(), "publisher": (publisher or "").strip(),
    }


def csv_rows(path, shelf="read"):
    rows = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            if (r.get("Exclusive Shelf") or "").strip() != shelf or (shelf == "read" and not wanted(r.get("My Rating"))):
                continue
            rows.append(book_row(
                r["Book Id"], r["Title"], r.get("Author"), clean_isbn(r.get("ISBN13")) or clean_isbn(r.get("ISBN")),
                r.get("Original Publication Year") or r.get("Year Published"), bool((r.get("Original Publication Year") or "").strip()),
                parse_date(r.get("Date Read") or ""), r.get("Number of Pages"), r.get("Binding"), r.get("Publisher")))
    return rows


def rss_rows(user=GOODREADS_USER, shelf="read"):
    """Every book on a shelf ("read" unless told otherwise), from its RSS feed, page by page."""
    rows, seen = [], set()
    for page in range(1, 60):
        root = ET.fromstring(get(RSS.format(user=user, shelf=shelf, page=page)))
        items = root.findall("./channel/item")
        new = [it for it in items if (it.findtext("book_id") or "").strip() not in seen]
        if not new:
            break
        for it in new:
            text = lambda tag: (it.findtext(tag) or "").strip()
            seen.add(text("book_id"))
            if shelf == "read" and not wanted(text("user_rating")):
                continue
            read = text("user_read_at")
            read = email.utils.parsedate_to_datetime(read) if read else None
            year = text("book_published")
            rows.append(book_row(text("book_id"), text("title"), text("author_name"), clean_isbn(text("isbn")),
                                 year, bool(year), read, it.findtext("book/num_pages")))
    return rows


def merge_editions(rows):    # The same book can be on the shelf more than once: audiobook volumes, or US and UK editions
    # with different subtitles. Merge them into one: the copy that was read (then the original
    # edition, then the shortest title), with the original year and the most recent read.
    def key(b):
        main = re.split(r":|,\s*volume\b", b["title"], flags=re.I)[0]
        return re.sub(r"\W+", "", main.lower()), (b["author"].split() or [""])[-1].lower()
    groups = {}
    for b in rows:
        groups.setdefault(key(b), []).append(b)
    merged = []
    for g in groups.values():
        best = min(g, key=lambda b: (not b["read"], not b["orig"], len(b["title"])))
        best["read"] = max(b["read"] for b in g)
        best["title"] = re.sub(r",\s*Volume \d+ of \d+$", "", best["title"], flags=re.I)
        if not best["orig"]:
            best["year"] = next((b["year"] for b in g if b["orig"]), best["year"])
        # An audiobook or ebook has no spine; borrow the print edition's, if one is on the shelf.
        if not physical(best["binding"]):
            prints = [b for b in g if physical(b["binding"])]
            if prints:
                best["binding"], best["publisher"] = prints[0]["binding"], prints[0]["publisher"]
        merged.append(best)
    return merged


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    force = "--force" in sys.argv
    cache = json.loads(CACHE.read_text()) if CACHE.exists() else {}
    save = lambda: CACHE.write_text(json.dumps(cache, indent=1, ensure_ascii=False, sort_keys=True))
    if args:
        path = Path(args[0]).expanduser()
        if not path.exists():
            sys.exit(f"No Goodreads export at {path}. Export it from Goodreads: My Books -> Import and export.")
        rows, reading = csv_rows(path), csv_rows(path, READING)
        # Remember each edition's binding and publisher: the RSS feed doesn't carry them.
        for r in rows + reading:
            if r["binding"] or r["publisher"]:
                cache.setdefault(r["id"], {})["edition"] = {"binding": r["binding"], "publisher": r["publisher"]}
        save()
    else:
        try:
            rows, reading = rss_rows(), rss_rows(shelf=READING)
        except (OSError, ET.ParseError) as e:
            sys.exit(f"Couldn't read the Goodreads RSS feed ({e}). Is the profile visible to anyone? Nothing was changed.")
        for r in rows + reading:
            ed = cache.get(r["id"], {}).get("edition")
            if ed is None and r["isbn"]:
                try:
                    ed = edition_info(r["isbn"])
                except Exception as e:  # noqa: BLE001
                    print(f"  edition lookup failed for {r['title']}: {e}", file=sys.stderr)
                    ed = None
                if ed is not None:
                    cache.setdefault(r["id"], {})["edition"] = ed
                    save()
            r.update(ed or {})
    books = [b for b in merge_editions(rows) if not cache.get(b["id"], {}).get("hide")]
    shelved = {b["id"] for b in books}
    reading = [b for b in merge_editions(reading) if b["id"] not in shelved and not cache.get(b["id"], {}).get("hide")]

    # A failed or partial fetch must never empty the shelves.
    m = re.search(r'<script id="books" type="application/json">(.*?)</script>', PAGE.read_text(), re.S)
    before = len(json.loads(m.group(1))) if m else 0
    if not force and len(books) < before * 0.8:
        sys.exit(f"Only {len(books)} books came back, against {before} on the page now. "
                 "Not writing anything; run with --force if that's right.")
    COVERS.mkdir(parents=True, exist_ok=True)

    for i, b in enumerate(books + reading, 1):
        if b["id"] not in cache or "ddc" not in cache[b["id"]]:
            print(f"[{i}/{len(books) + len(reading)}] {b['title']}")
            try:
                fresh = fetch_book(b)
            except Exception as e:  # noqa: BLE001
                print(f"  lookup failed: {e}", file=sys.stderr)
            else:
                # Keep any hand edits over fresh lookups.
                cache[b["id"]] = {**fresh, **{k: v for k, v in cache.get(b["id"], {}).items() if k in OVERRIDES}}
                save()
            time.sleep(0.3)
        info = cache.get(b["id"], {})
        if info and "author_kind" not in info:
            try:
                info["author_kind"] = author_description(b["author"])
                save()
            except Exception as e:  # noqa: BLE001
                print(f"  author lookup failed: {e}", file=sys.stderr)
        b["author"] = info.get("author_override") or b["author"]
        b["year"] = info.get("year_override") or b["year"] or info.get("year", "")
        b["pages"] = b["pages"] or info.get("pages") or 0
        b["summary"] = summarize(info.get("description", ""))
        b["cover"] = save_cover(b["id"], info.get("cover", ""))
        if not b["cover"] and "cover_search" not in info:
            try:
                info["cover_search"] = find_cover(b["title"], b["author"])
                save()
            except Exception as e:  # noqa: BLE001
                print(f"  cover search failed: {e}", file=sys.stderr)
        if not b["cover"] and info.get("cover_search"):
            b["cover"] = save_cover(b["id"], info["cover_search"])
        if b["cover"] and not info.get("strip"):
            try:
                info["strip"] = cover_strip(COVERS / f'{b["id"]}.jpg')
                save()
            except Exception as e:  # noqa: BLE001
                print(f"  strip failed for {b['id']}: {e}", file=sys.stderr)
        if b["cover"] and not (SPINES / f'{b["id"]}.jpg').exists():
            try:
                SPINES.mkdir(parents=True, exist_ok=True)
                spine_slice(COVERS / f'{b["id"]}.jpg', SPINES / f'{b["id"]}.jpg')
            except Exception as e:  # noqa: BLE001
                print(f"  spine slice failed for {b['id']}: {e}", file=sys.stderr)
        if b["cover"] and not info.get("palette"):
            try:
                info["palette"] = cover_palette(COVERS / f'{b["id"]}.jpg')
                save()
            except Exception as e:  # noqa: BLE001
                print(f"  palette failed for {b['id']}: {e}", file=sys.stderr)
        strip = info.get("strip") if b["cover"] else None
        if strip and (SPINES / f'{b["id"]}.jpg').exists():
            # The spine is the real cover's slice; its lettering, a color from the cover.
            ground = mix(strip[len(strip) // 20:len(strip) * 17 // 20])
            ink = spine_ink(info.get("palette") or [], ground)
            b["paint"] = (f'url(spines/{b["id"]}.jpg) 0 0/100% 100%,{mix(strip)}', ink, mix(strip))
        else:
            b["paint"] = spine_paint(strip, b["id"])
        b["kind"] = binding_kind(b) if b["cover"] else "cloth"
        # A photograph of the real spine, when there is one, replaces all of the above on the shelf.
        real = REAL_SPINES / f'{b["id"]}.jpg'
        b["real"] = None
        if real.exists():
            if info.get("real_size") is None or info.get("real_mtime") != int(real.stat().st_mtime):
                info["real_size"], info["real_mtime"] = list(image_size(real)), int(real.stat().st_mtime)
                save()
            w, hh = info["real_size"]
            b["real"] = w / hh
            if b["kind"] == "cloth":
                b["kind"] = "hc"
        # Face-out: the cover itself stands on the shelf, so its proportions are needed too.
        b["face"] = None
        cover = COVERS / f'{b["id"]}.jpg'
        if info.get("face") and b["cover"] and cover.exists():
            if info.get("cover_size") is None or info.get("cover_mtime") != int(cover.stat().st_mtime):
                info["cover_size"], info["cover_mtime"] = list(image_size(cover)), int(cover.stat().st_mtime)
                save()
            w, hh = info["cover_size"]
            b["face"] = w / hh
        b["spine"] = b["paint"][2]
        b["ddc"] = classify(b, info)
        b["cutter"] = cutter(re.split(r"\s*(?:&|,|\band\b)\s*", b["author"])[0])
        b["call"] = f'{b["ddc"]} {b["cutter"]}'.strip()
        b["shelf"] = (f'{b["ddc"][:2]}0 {DIVISIONS.get(b["ddc"][:2] + "0", "")}' if b["ddc"] else "Awaiting classification")
    for b in reading:  # on the table, not yet shelved
        b["shelf"], b["call"] = "Currently reading", ""

    keep = {f'{b["id"]}.jpg' for b in books + reading if b["cover"]}
    for f in [*COVERS.glob("*.jpg"), *SPINES.glob("*.jpg")]:
        if f.name not in keep:
            f.unlink()

    fields = ("title", "series", "author", "year", "read", "summary", "cover", "spine", "call", "shelf")
    data = {b["id"]: {k: b[k] for k in fields} for b in books + reading}
    page = PAGE.read_text()
    blob = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    page = re.sub(re.escape(START) + r".*?" + re.escape(END), lambda _: f"{START}\n{shelf_html(books)}\n{END}", page, flags=re.S)
    page = re.sub(re.escape(RSTART) + r".*?" + re.escape(REND), lambda _: f"{RSTART}\n{stack_html(reading)}\n{REND}", page, flags=re.S)
    page = re.sub(re.escape(DSTART) + r".*?" + re.escape(DEND),
                  lambda _: f'{DSTART}\n<script id="books" type="application/json">{blob}</script>\n{DEND}', page, flags=re.S)
    PAGE.write_text(page)
    counts = {}
    for b in books:
        counts[b["ddc"][:1] + "00"] = counts.get(b["ddc"][:1] + "00", 0) + 1
    print(f"Wrote {len(books)} books to {PAGE.relative_to(ROOT)}: " + ", ".join(f"{k} {v}" for k, v in counts.items()))


if __name__ == "__main__":
    main()
