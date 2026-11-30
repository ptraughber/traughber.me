#!/usr/bin/env python3
"""Rebuild the houses table on /hensman from hensman/houses.csv.

Usage (from the repo root):
    python3 _tools/build_hensman.py

Optionally pull the latest transcript first:
    python3 _tools/build_hensman.py --transcript ~/Downloads/"Hensman Oral History"/Don-Hensman-Oral-History-2002-Transcript.md

Jekyll (GitHub Pages) skips folders starting with "_", so this script is not published.
"""
import csv
import html
import json
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CSV = ROOT / "hensman" / "houses.csv"
PAGE = ROOT / "hensman" / "index.html"
TRANSCRIPT = ROOT / "hensman" / "transcript.md"
START, END = "<!-- houses:start -->", "<!-- houses:end -->"


def year_key(y):
    m = re.search(r"\d{4}", y)
    return m.group(0) if m else ""


def esc(s):
    return html.escape(s, quote=True)


# Media column: links separated by " ; ". Each is a URL, or "Label | URL" to set the link text.
LABELS = {
    "usmodernist.org": "USModernist", "pcad.lib.washington.edu": "PCAD", "youtube.com": "YouTube",
    "youtu.be": "YouTube", "vimeo.com": "Vimeo", "latimes.com": "LA Times", "dwell.com": "Dwell",
    "curbed.com": "Curbed", "architecturaldigest.com": "Architectural Digest", "dirt.com": "Dirt",
    "mansionglobal.com": "Mansion Global", "wikipedia.org": "Wikipedia", "wikimedia.org": "Wikimedia",
    "getty.edu": "Getty", "archive.org": "Internet Archive", "modernlivingla.com": "Modern Living LA",
    "beyondshelter.com": "Beyond Shelter", "arroyocasa.com": "Arroyo Casa",
    "pasadenaheritage.org": "Pasadena Heritage", "themodernhouse.com": "The Modern House",
    "wallpaper.com": "Wallpaper", "nps.gov": "National Park Service", "nytimes.com": "New York Times",
    "wsj.com": "Wall Street Journal", "pasadenanow.com": "Pasadena Now", "buffsmithandhensman.com": "Buff, Smith & Hensman",
}
VIDEO_HOSTS = ("youtube.com", "youtu.be", "vimeo.com")


def host(u):
    h = re.sub(r"^https?://", "", u).split("/")[0].split(":")[0].lower()
    return h[4:] if h.startswith("www.") else h


def media(cell):
    """Return [(label, url, is_video)] from a Media cell."""
    out = []
    for item in (x.strip() for x in cell.split(" ; ")):
        if not item:
            continue
        label, _, url = item.rpartition(" | ")
        url = url.strip()
        h = host(url)
        if not label:
            label = next((v for k, v in LABELS.items() if h == k or h.endswith("." + k)), None)
            label = label or h.rsplit(".", 1)[0].split(".")[-1].capitalize()
        out.append((label.strip(), url, any(h == v or h.endswith("." + v) for v in VIDEO_HOSTS)))
    return out


def media_html(cell):
    vid = ' class="vid"'
    return " ".join(
        f'<a href="{esc(u)}" rel="noopener"{vid if v else ""}>{esc(l)}</a>'
        for l, u, v in media(cell)
    )


def row_html(r):
    links = [u.strip() for u in r["Google Maps"].split(" ; ") if u.strip()]
    addr = esc(r["Address"])
    if addr and links:
        addr = f'<a href="{esc(links[0])}" rel="noopener">{addr}</a>'
        for i, u in enumerate(links[1:], 2):
            addr += f' <a class="more" href="{esc(u)}" rel="noopener" aria-label="Map {i}">{i}</a>'
    status = r["Status"]
    tag = f' <span class="tag">{esc(status)}</span>' if status in ("Demolished", "Destroyed", "Damaged") else ""
    return (
        f'<tr data-year="{year_key(r["Year"])}" data-city="{esc(r["City"].lower())}" data-arch="{esc(r["Architect"].lower())}">'
        f'<td class="name">{esc(r["House"])}{tag}</td>'
        f'<td class="addr">{addr}</td>'
        f'<td class="yr">{esc(r["Year"])}</td>'
        f'<td class="arch">{esc(r["Architect"])}</td>'
        f'<td>{esc(r["City"])}</td>'
        f'<td>{esc(r["State"])}</td>'
        f'<td class="media">{media_html(r.get("Media", ""))}</td>'
        "</tr>"
    )


def main():
    args = sys.argv[1:]
    if args[:1] == ["--transcript"] and len(args) > 1:
        shutil.copyfile(Path(args[1]).expanduser(), TRANSCRIPT)
        print(f"Copied transcript to {TRANSCRIPT.relative_to(ROOT)}")
    rows = list(csv.DictReader(CSV.open(encoding="utf-8")))
    rows.sort(key=lambda r: (year_key(r["Year"]) or "9999", r["House"]))
    body = "\n".join(row_html(r) for r in rows)
    page = PAGE.read_text(encoding="utf-8")
    pre, rest = page.split(START, 1)
    _, post = rest.split(END, 1)
    page = f"{pre}{START}\n{body}\n{END}{post}"
    points = []
    for r in rows:
        if not r.get("Latitude"):
            continue
        links = [u.strip() for u in r["Google Maps"].split(" ; ") if u.strip()]
        points.append({
            "n": r["House"], "y": r["Year"], "a": r["Architect"],
            "ad": r["Address"], "c": r["City"], "s": r["State"],
            "st": r["Status"] if r["Status"] in ("Demolished", "Destroyed", "Damaged") else "",
            "g": links[0] if links else "",
            "ll": [float(r["Latitude"]), float(r["Longitude"])],
            "ap": 1 if r.get("Location", "").startswith("approximate") else 0,
            "m": [[l, u, 1 if v else 0] for l, u, v in media(r.get("Media", ""))],
        })
    data = json.dumps(points, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    page = re.sub(r'(<script id="map-data" type="application/json">).*?(</script>)',
                  lambda m: m.group(1) + data + m.group(2), page, flags=re.S)
    page = re.sub(r'<span id="map-count">\d+</span>', f'<span id="map-count">{len(points)}</span>', page)
    page = re.sub(r'<span id="count">\d+</span>', f'<span id="count">{len(rows)}</span>', page)
    PAGE.write_text(page, encoding="utf-8")
    print(f"Wrote {len(rows)} rows to {PAGE.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
