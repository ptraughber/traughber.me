#!/usr/bin/env python3
"""Rebuild /movies from an IMDb ratings export.

Usage (from the repo root):
    python3 _tools/build_films.py ratings.csv                # IMDb: Your Ratings -> ... -> Export
    python3 _tools/build_films.py ratings.csv watched.csv    # optional: any other IMDb list export
                                                             # (a "watched" list) for films you saw
                                                             # but never rated
    add --offline to skip the poster lookups and use only what is already cached

Where each film goes:
    rated 10           the marquee
    rated 7, 8 or 9    a poster case on the front of the theater
    everything else    "Other movies I've rated", a plain list on the sidewalk out front

Only feature-length kinds of titles are kept (Movie, TV Movie, Video, Short); series and episodes
are left out.

Posters: for each new film the script looks up, once, the film's Wikidata item by its IMDb id,
follows it to the English Wikipedia article and saves that article's lead image (almost always
the theatrical poster) to movies/posters/<imdb id>.jpg. A film with no poster found gets a
hand-lettered placeholder drawn by the page itself. Everything is remembered in
_tools/films_cache.json, so later runs only look up films that are new.

To fix a film, edit its entry in _tools/films_cache.json and run the script again:
  "poster"   an image URL to use instead (also delete movies/posters/<id>.jpg)
  "title"    the title to show, when IMDb's is not the one you want on the marquee
  "hide"     true to leave the film off the page

Jekyll (GitHub Pages) skips folders starting with "_", so this script and the template are not
published.
"""
import csv
import html
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "_tools" / "films_template.html"
PAGE = ROOT / "movies" / "index.html"
POSTERS = ROOT / "movies" / "posters"
CACHE = ROOT / "_tools" / "films_cache.json"
UA = "traughber.me-films-builder/1.0 (+https://traughber.me/movies/)"
KINDS = {"movie", "tv movie", "video", "short", "tvmovie", "tvshort", "tvspecial", "tv special"}
POSTER_WIDTH = 400


def esc(s):
    return html.escape(s or "", quote=True)


def get(url):
    r = subprocess.run(["curl", "-sSfL", "--max-time", "30", "-A", UA, url], capture_output=True)
    if r.returncode:
        raise OSError(r.stderr.decode().strip() or f"curl exit {r.returncode}")
    return r.stdout


def get_json(url):
    return json.loads(get(url).decode("utf-8"))


def q(s):
    return urllib.parse.quote(s, safe="")


# ---------------------------------------------------------------- reading the exports

def read_csv(path):
    """Read an IMDb ratings or list export. Column names have shifted over the years, so match loosely."""
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    films = []
    for r in rows:
        r = {(k or "").strip().lower(): (v or "").strip() for k, v in r.items()}
        const = r.get("const") or ""
        if not re.fullmatch(r"tt\d+", const):
            continue
        kind = (r.get("title type") or r.get("type") or "movie").lower()
        if kind not in KINDS:
            continue
        rating = r.get("your rating") or ""
        films.append({
            "id": const,
            "title": r.get("title") or r.get("original title") or const,
            "year": (r.get("year") or "")[:4],
            "rating": int(rating) if rating.isdigit() else None,
            "rated": (r.get("date rated") or r.get("created") or "")[:10],
            "directors": r.get("directors") or "",
            "genres": r.get("genres") or "",
            "runtime": r.get("runtime (mins)") or "",
        })
    return films


def merge(lists):
    """Ratings win over a plain list entry for the same film."""
    out = {}
    for films in lists:
        for f in films:
            old = out.get(f["id"])
            if old is None or (old["rating"] is None and f["rating"] is not None):
                out[f["id"]] = f
    return list(out.values())


# ---------------------------------------------------------------- posters

def find_poster_url(imdb_id):
    """IMDb id -> Wikidata item -> English Wikipedia article -> its lead image."""
    hits = get_json("https://www.wikidata.org/w/api.php?action=query&list=search&format=json&srlimit=1"
                    f"&srsearch={q('haswbstatement:P345=' + imdb_id)}")["query"]["search"]
    if not hits:
        return None, None
    qid = hits[0]["title"]
    ent = get_json(f"https://www.wikidata.org/w/api.php?action=wbgetentities&format=json&props=sitelinks"
                   f"&sitefilter=enwiki&ids={qid}")["entities"][qid]
    title = ent.get("sitelinks", {}).get("enwiki", {}).get("title")
    if not title:
        return None, None
    page = get_json(f"https://en.wikipedia.org/api/rest_v1/page/summary/{q(title.replace(' ', '_'))}")
    img = (page.get("originalimage") or page.get("thumbnail") or {}).get("source")
    if img and re.search(r"\.(svg|gif)$", img, re.I):
        img = None  # logos and title cards, not posters
    return img, title


def resize(path):
    """Shrink a saved poster to POSTER_WIDTH wide with whatever this machine has."""
    if shutil.which("sips"):
        subprocess.run(["sips", "-s", "format", "jpeg", "-s", "formatOptions", "78",
                        "--resampleWidth", str(POSTER_WIDTH), str(path), "--out", str(path)],
                       capture_output=True)
        return
    try:
        from PIL import Image
    except ImportError:
        return
    with Image.open(path) as im:
        im = im.convert("RGB")
        if im.width > POSTER_WIDTH:
            im = im.resize((POSTER_WIDTH, round(im.height * POSTER_WIDTH / im.width)), Image.LANCZOS)
        im.save(path, "JPEG", quality=78, optimize=True)


def sized(url):
    """An IMDb (Amazon) image URL, asked for at poster-case size."""
    return re.sub(r"\._V1_.*?\.(jpg|png)$", f"._V1_QL80_UX{POSTER_WIDTH}_.\\1", url) if "media-amazon.com" in url else url


def ensure_poster(film, entry, offline):
    """Return the poster's src for the page: a saved copy if there is one, else its web address, else None."""
    dest = POSTERS / f"{film['id']}.jpg"
    if dest.exists():
        return f"posters/{dest.name}"
    url = entry.get("poster")
    if not url and not entry.get("looked_up") and not offline:
        try:
            url, wiki = find_poster_url(film["id"])
            entry["wiki"] = wiki
            entry["poster_found"] = url
        except Exception as e:  # noqa: BLE001 — a lookup failure just means a placeholder this time
            print(f"  lookup failed for {film['title']}: {e}", file=sys.stderr)
            return None
        entry["looked_up"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        time.sleep(0.3)
    url = url or entry.get("poster_found")
    if not url:
        return None
    url = sized(url)
    if offline:
        return url
    try:
        data = get(url)
    except OSError as e:
        print(f"  could not save the poster for {film['title']} ({e}); linking to it instead", file=sys.stderr)
        return url
    POSTERS.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(delete=False, suffix=".img", dir=POSTERS) as t:
        t.write(data)
    Path(t.name).replace(dest)
    resize(dest)
    print(f"  poster: {film['title']}")
    return f"posters/{dest.name}"


# ---------------------------------------------------------------- the page

def sort_key_title(t):
    return re.sub(r"^(the|a|an)\s+", "", t.lower())


PALETTE = ["#7a1f2b", "#1f3d5c", "#2f5d50", "#8a5a1c", "#4b2a5e", "#23474f", "#6b2d1a", "#3a3f1f"]


def poster_html(f, src):
    who = f["directors"].split(",")[0].strip()
    meta = " · ".join(x for x in [f["year"], who] if x)
    label = f"{f['title']} ({f['year']}), rated {f['rating']} out of 10" if f["rating"] else f["title"]
    if src:
        art = f'<img src="{esc(src)}" alt="" referrerpolicy="no-referrer" loading="lazy" decoding="async" width="400" height="600">'
    else:
        color = PALETTE[int(f["id"][2:]) % len(PALETTE)]
        art = (f'<span class="placard" style="--c:{color}"><span class="pl-top">Now playing</span>'
               f'<span class="pl-title">{esc(f["title"])}</span><span class="pl-meta">{esc(meta)}</span></span>')
    return (f'<li class="case"><a href="https://www.imdb.com/title/{f["id"]}/" aria-label="{esc(label)}">'
            f'<span class="frame">{art}</span>'
            f'<span class="caption"><span class="cap-title">{esc(f["title"])}</span>'
            f'<span class="cap-meta">{esc(meta)}</span>'
            f'<span class="cap-stars" aria-hidden="true">{f["rating"]}/10</span></span></a></li>')


def marquee_html(films):
    lines = []
    for f in films:
        lines.append(f'<li><a href="https://www.imdb.com/title/{f["id"]}/">'
                     f'<span class="letters">{esc(f["title"])}</span></a></li>')
    return "\n".join(lines)


def list_html(films):
    out = []
    for f in films:
        r = f'<span class="r r{f["rating"]}">{f["rating"]}</span>' if f["rating"] else '<span class="r r0">–</span>'
        out.append(f'<li><a href="https://www.imdb.com/title/{f["id"]}/">{esc(f["title"])}</a>'
                   f' <span class="y">{esc(f["year"])}</span>{r}</li>')
    return "\n".join(out)


SIDE_MAX = 20  # characters; longer titles only fit on the front of the marquee


def split_marquee(films):
    """Share the titles out across the marquee's three faces, by length, so they run around the corners.

    The side panels are each a bit under half as wide as the front. Titles keep their order on each face.
    """
    share = {"left": .23, "front": .54, "right": .23}
    total = sum(len(f["title"]) + 3 for f in films) or 1
    fill = {k: 0 for k in share}
    faces = {k: [] for k in share}
    for f in films:
        n = len(f["title"]) + 3
        options = [k for k in share if k == "front" or len(f["title"]) <= SIDE_MAX]
        k = min(options, key=lambda k: (fill[k] + n) / (share[k] * total))
        faces[k].append(f)
        fill[k] += n
    return faces["left"], faces["front"], faces["right"]


def build(paths, offline=False):
    films = merge([read_csv(p) for p in paths])
    if not films:
        sys.exit("No films found in that export. Is it an IMDb ratings or list CSV?")
    cache = json.loads(CACHE.read_text()) if CACHE.exists() else {}
    shown = []
    for f in films:
        entry = cache.setdefault(f["id"], {})
        if entry.get("hide"):
            continue
        f["title"] = entry.get("title") or f["title"]
        shown.append(f)

    by_rated = lambda f: (f["rated"], f["title"])  # noqa: E731
    marquee = sorted([f for f in shown if f["rating"] == 10], key=by_rated, reverse=True)
    posters = sorted([f for f in shown if f["rating"] in (7, 8, 9)],
                     key=lambda f: (-f["rating"], f["rated"] and -int(f["rated"].replace("-", "")) or 0, f["title"]))
    others = sorted([f for f in shown if f["rating"] not in (7, 8, 9, 10)],
                    key=lambda f: (sort_key_title(f["title"]), f["year"]))

    print(f"{len(shown)} films: {len(marquee)} on the marquee, {len(posters)} posters, "
          f"{len(shown) - len(marquee) - len(posters)} more in the list")
    have = {}
    for f in marquee + posters:
        have[f["id"]] = ensure_poster(f, cache[f["id"]], offline)
        CACHE.write_text(json.dumps(cache, indent=1, sort_keys=True, ensure_ascii=False) + "\n")

    page = TEMPLATE.read_text()
    updated = datetime.now(timezone.utc).strftime("%B %-d, %Y")
    # Four posters flank the doors, two on each side; the rest line the wall around the corner.
    flank, wall = posters[:4], posters[4:]
    mq_left, mq_front, mq_right = split_marquee(marquee)
    fills = {
        "MARQUEE_LEFT": marquee_html(mq_left),
        "MARQUEE": marquee_html(mq_front),
        "MARQUEE_RIGHT": marquee_html(mq_right),
        "FLANK_LEFT": "\n".join(poster_html(f, have[f["id"]]) for f in flank[:2]),
        "FLANK_RIGHT": "\n".join(poster_html(f, have[f["id"]]) for f in flank[2:]),
        "POSTERS": "\n".join(poster_html(f, have[f["id"]]) for f in wall),
        "ALL": list_html(others),
        "COUNT_OTHER": f"{len(others)} film" + ("" if len(others) == 1 else "s"),
        "COUNT_MARQUEE": str(len(marquee)),
        "COUNT_POSTERS": str(len(posters)),
        "UPDATED": updated,
    }
    for k, v in fills.items():
        page = page.replace("{{" + k + "}}", v)
    PAGE.parent.mkdir(parents=True, exist_ok=True)
    PAGE.write_text(page)
    CACHE.write_text(json.dumps(cache, indent=1, sort_keys=True, ensure_ascii=False) + "\n")
    print(f"wrote {PAGE.relative_to(ROOT)}")


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        sys.exit(__doc__)
    build(args, offline="--offline" in sys.argv)
