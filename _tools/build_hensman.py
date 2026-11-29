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
        f'<td class="yr">{esc(r["Year"])}</td>'
        f'<td class="arch">{esc(r["Architect"])}</td>'
        f'<td>{addr}</td>'
        f'<td>{esc(r["City"])}</td>'
        f'<td>{esc(r["State"])}</td>'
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
