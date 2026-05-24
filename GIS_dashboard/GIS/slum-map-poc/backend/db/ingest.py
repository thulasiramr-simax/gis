"""Ingest a KMZ into the Neon database.

Reads a .kmz, walks every Placemark, extracts the HTML description-table
attributes (LAYER, Name, Pole_Number, *_Date, Property_Tax_*, etc.), normalizes
the feature type, builds PostGIS geometry, and bulk-inserts.

Re-ingesting the same source replaces that slum's features (idempotent demo).

CLI:
    python -m db.ingest <kmz_path> --slum-name "Vijaypura"
    python -m db.ingest <kmz_path>     # slum_name inferred from top-level Folder
"""
from __future__ import annotations

import argparse
import re
import sys
import zipfile
from datetime import date, datetime
from pathlib import Path
from typing import Iterable
from xml.etree import ElementTree as ET

from bs4 import BeautifulSoup
from lxml import etree as LET  # tolerant XML parser for malformed survey KMZs
from shapely.geometry import LineString, Point, Polygon, MultiPolygon
from shapely.ops import unary_union

# Load backend/.env regardless of how this is invoked — both `python db/ingest.py`
# AND `python -m db.ingest` should pick up NEON_DATABASE_URL.
BACKEND_DIR = Path(__file__).resolve().parent.parent
from dotenv import load_dotenv  # noqa: E402
load_dotenv(BACKEND_DIR / ".env")

if __package__ in (None, ""):
    sys.path.insert(0, str(BACKEND_DIR))
    from db.connection import connect
else:
    from .connection import connect

KML_NS = {"k": "http://www.opengis.net/kml/2.2"}


# Substring -> canonical feature_type (case-insensitive). Order matters:
# more-specific keys first (e.g. "water tap" before "tap", "boundary (aoi)"
# before "boundary"). Each input candidate is matched against this list in
# order; the first hit wins.
TYPE_MAP = [
    ("hospital",          "hospital"),
    ("temple",            "temple"),
    ("mosque",            "mosque"),
    ("masjid",            "mosque"),
    ("church",            "church"),
    ("school",            "school"),
    ("lake",              "lake"),
    ("water body",        "lake"),
    ("water tank",        "water_tank"),
    ("water tap",         "water_tap"),
    ("toilet",            "toilet"),
    ("garbage",           "garbage"),
    ("drain",             "drain"),
    ("vulnerability",     "vulnerability_zone"),
    ("boundary (aoi)",    "boundary_aoi"),
    ("boundary",          "boundary"),
    ("road centerline",   "road"),
    ("road",              "road"),
    ("power pole",        "power_pole"),
    ("light pole",        "light_pole"),
    ("transformer",       "transformer"),
    ("manhole",           "manhole"),
    ("tree",              "tree"),
    ("wall",              "wall"),
    ("gate",              "gate"),
    ("gcp",               "gcp"),
    # Dayananda-style descriptors (Type_Of_Feature)
    ("building rcc",      "building_rcc"),
    ("building shed",     "building_shed"),
    ("building ruin",     "building_ruin"),
    ("building under",    "building_under_cons"),
    ("under construction","building_under_cons"),
    ("roof extension",    "roof_extension"),
    ("temporary shed",    "building_shed"),
    ("open site",         "open_site"),
    ("government building",   "building_government"),
    ("private building",      "building_private"),
    ("commercial building",   "building_commercial"),
    ("residential building",  "building_residential"),
    ("religious place",       "religious_place"),
    ("educational",           "school"),
    ("medical",               "hospital"),
    # Generic "household" fallback for synthetic
    ("household",         "household"),
    # Civic amenities (added 2026-05)
    ("anganwadi",         "anganwadi"),
    ("balwadi",           "anganwadi"),
    ("creche",            "anganwadi"),
    ("ration shop",       "ration_shop"),
    ("fair price shop",   "ration_shop"),
    ("pds",               "ration_shop"),
    ("fps",               "ration_shop"),
    ("bus stop",          "bus_stop"),
    ("bus shelter",       "bus_stop"),
    ("bus stand",         "bus_stop"),
    ("atm",               "atm"),
]

# Property keys (in priority order) we'll check for a type signal when a
# placemark has no LAYER field. Vijaypura uses LAYER; Dayananda uses
# Type_Of_Feature; some files use Layer or Type.
TYPE_PROPERTY_KEYS = ("LAYER", "Layer", "Type_Of_Feature", "Type", "Feature_Type")


def _match_in_map(text: str) -> str | None:
    if not text:
        return None
    text_l = text.lower()
    for needle, canonical in TYPE_MAP:
        if needle in text_l:
            return canonical
    return None


def normalize_type(layer_value: str | None, fallback_folder: str | None = None,
                   props: dict | None = None) -> str:
    """Map a placemark to a canonical feature_type.

    Resolution order:
      1. The explicit `layer_value` argument (typically props["LAYER"]).
      2. Any of the TYPE_PROPERTY_KEYS in `props` (Type_Of_Feature etc.).
      3. The enclosing folder name.
    A still-unrecognised value is slugified rather than dropped to "unknown"
    so the data isn't lost — e.g. "Roof Extension" -> "roof_extension".
    """
    hit = _match_in_map(layer_value or "")
    if hit:
        return hit
    if props:
        for k in TYPE_PROPERTY_KEYS:
            if k in props:
                hit = _match_in_map(props[k])
                if hit:
                    return hit
    hit = _match_in_map(fallback_folder or "")
    if hit:
        return hit
    # Slugify the most informative raw value we have, instead of "unknown".
    raw = (layer_value or "").strip()
    if not raw and props:
        for k in TYPE_PROPERTY_KEYS:
            if props.get(k):
                raw = str(props[k]).strip()
                break
    if raw:
        return re.sub(r"\W+", "_", raw.lower()).strip("_") or "unknown"
    return "unknown"


_KEY_TAIL_RE = re.compile(r"[:\-\s]+$")
_VAL_HEAD_RE = re.compile(r"^[:\-\s]+")


def parse_description_table(desc_html: str) -> dict[str, str]:
    """Extract <td>key</td><td>value</td> pairs from the HTML description.

    Different KMZs format keys differently:
      - Dayananda: "<td>Slum_Name</td><td>: India</td>" -> leading ": "
      - Vijaypura: "<td>LAYER:-</td><td>Government Building</td>" -> trailing ":-"
    We strip both decorations so both files surface the same canonical key
    ("LAYER", "Slum_Name", etc.).
    """
    if not desc_html:
        return {}
    soup = BeautifulSoup(desc_html, "lxml")
    out: dict[str, str] = {}
    for row in soup.find_all("tr"):
        # Skip rows whose first td contains nested tables — those produce a
        # garbage concatenated key with the whole inner table's text.
        first_cell_children = list(row.find_all("td", recursive=False)[:1])
        if first_cell_children and first_cell_children[0].find("table"):
            continue
        cells = row.find_all("td", recursive=False)
        if len(cells) >= 2:
            key = _KEY_TAIL_RE.sub("", cells[0].get_text(strip=True))
            val = _VAL_HEAD_RE.sub("", cells[1].get_text(strip=True))
            # Skip pathologically long keys — KMZ description tables sometimes
            # collapse newlines around nested elements producing one giant key.
            if key and len(key) <= 80:
                out[key] = val
    return out


def parse_date(value: str | None) -> date | None:
    if not value:
        return None
    value = value.strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def parse_amount(value: str | None) -> float | None:
    if not value:
        return None
    cleaned = re.sub(r"[^\d.]", "", str(value))
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def coords_from_text(text: str) -> list[tuple[float, float]]:
    """Parse KML coordinates element text into [(lon, lat), ...]."""
    if not text:
        return []
    out = []
    for tok in text.replace("\n", " ").split():
        parts = tok.split(",")
        if len(parts) >= 2:
            try:
                out.append((float(parts[0]), float(parts[1])))
            except ValueError:
                continue
    return out


def geometry_from_placemark(pm: ET.Element):
    """Extract the first geometry as a shapely shape. Returns None if none found."""
    # Point
    coord_el = pm.find(".//k:Point/k:coordinates", KML_NS)
    if coord_el is not None and coord_el.text:
        pts = coords_from_text(coord_el.text)
        if pts:
            return Point(pts[0])
    # LineString
    coord_el = pm.find(".//k:LineString/k:coordinates", KML_NS)
    if coord_el is not None and coord_el.text:
        pts = coords_from_text(coord_el.text)
        if len(pts) >= 2:
            return LineString(pts)
    # Polygon (or first ring of a MultiGeometry of Polygons)
    poly_els = pm.findall(".//k:Polygon", KML_NS)
    polys = []
    for p in poly_els:
        outer = p.find(".//k:outerBoundaryIs/k:LinearRing/k:coordinates", KML_NS)
        if outer is not None and outer.text:
            ring = coords_from_text(outer.text)
            if len(ring) >= 4:
                polys.append(Polygon(ring))
    if len(polys) == 1:
        return polys[0]
    if len(polys) > 1:
        return MultiPolygon(polys)
    return None


def build_placemark_folder_map(root) -> dict:
    """Pre-compute placemark -> nearest enclosing Folder name.

    A single tree walk is O(N) and avoids the O(N**2) blowup of looking up
    each placemark's folder ancestor on demand. Required for large survey
    KMZs (Vijaypura has 8628 placemarks; per-placemark lookup took minutes).
    """
    mapping: dict = {}
    for folder in root.findall(".//k:Folder", KML_NS):
        name_el = folder.find("k:name", KML_NS)
        fname = name_el.text if (name_el is not None and name_el.text) else ""
        if not fname:
            continue
        for pm in folder.findall(".//k:Placemark", KML_NS):
            # Only set if not already set — keeps the FIRST (innermost) folder
            # encountered. Outer-folder iteration sees inner placemarks too,
            # so without this guard outer would overwrite inner.
            mapping.setdefault(id(pm), fname)
    return mapping


def folder_lineage(pm, root) -> str:
    """Slow fallback retained for backward compatibility — prefer the map.

    Used by the dry-run script. Real ingest uses the precomputed map below.
    """
    for folder in root.findall(".//k:Folder", KML_NS):
        if pm in list(folder.iter()):
            name_el = folder.find("k:name", KML_NS)
            if name_el is not None and name_el.text:
                return name_el.text
    return ""


def iter_placemarks(root: ET.Element) -> Iterable[ET.Element]:
    return root.findall(".//k:Placemark", KML_NS)


def extract_kml_text(kmz_path: Path) -> str:
    with zipfile.ZipFile(kmz_path) as z:
        kml_name = next((n for n in z.namelist() if n.endswith(".kml")), None)
        if not kml_name:
            raise ValueError(f"No .kml inside {kmz_path}")
        return z.open(kml_name).read().decode("utf-8", errors="replace")


def parse_kml_tolerant(kml_text: str):
    """Parse KML with lxml's recovering parser.

    The original survey KMZs reference `xsi:schemaLocation` without declaring
    the `xsi` namespace prefix — strict XML parsers reject this. lxml's
    recover=True accepts it and discards the unbound attribute.
    """
    parser = LET.XMLParser(recover=True, huge_tree=True)
    return LET.fromstring(kml_text.encode("utf-8"), parser=parser)


def derive_slum_name(root, fallback: str) -> str:
    """Best-effort slum name. Prefers a top-level Folder name (which the
    Karnataka Slum Board files use as the slum identifier). Falls back to
    the file stem when no Folder is present — e.g. the synthetic-only KMZs
    that go straight to Documents. The CLI's --slum-name overrides anyway.
    """
    # Look for a Folder whose name doesn't start with "(Synthetic)" — that's
    # the slum-level wrapper in real surveys, but synthetic files have
    # Folder names like "Hospitals (Synthetic)".
    for folder in root.findall(".//k:Folder", KML_NS):
        name_el = folder.find("k:name", KML_NS)
        if name_el is not None and name_el.text:
            name = name_el.text.strip()
            if name and "(Synthetic)" not in name and name.lower() not in (
                "boundary", "centroid", "line", "location", "point", "polygon",
            ):
                return name
    return fallback


def derive_slum_metadata(root: ET.Element) -> dict:
    """Pull the first Placemark whose description holds slum-level fields
    (Slum_Name, Ward_Number, etc.) and return its parsed key/value map.

    For the synthetic-only KMZs this returns {}; for the original Dayananda
    KMZ this returns the rich metadata table.
    """
    for pm in iter_placemarks(root):
        desc_el = pm.find("k:description", KML_NS)
        if desc_el is None or not desc_el.text:
            continue
        rows = parse_description_table(desc_el.text)
        # Heuristic: the slum-level placemark has Slum_Name or many of these keys.
        if "Slum_Name" in rows or "Ward_Number" in rows or "Notification_Number" in rows:
            return rows
    return {}


def boundary_polygon(root: ET.Element):
    """Find the first Polygon inside a Folder named like "BOUNDARY" (case-insensitive)."""
    for folder in root.findall(".//k:Folder", KML_NS):
        name_el = folder.find("k:name", KML_NS)
        fname = (name_el.text or "").lower() if name_el is not None else ""
        if "boundary" not in fname:
            continue
        for pm in folder.findall(".//k:Placemark", KML_NS):
            geom = geometry_from_placemark(pm)
            if isinstance(geom, (Polygon, MultiPolygon)):
                # If MultiPolygon, take the largest by area
                if isinstance(geom, MultiPolygon):
                    return max(geom.geoms, key=lambda p: p.area)
                return geom
    return None


# ---------- Ingestion ----------

def ingest(kmz_path: Path, slum_name_override: str | None = None) -> tuple[int, int, int]:
    """Returns (slum_id, num_features_inserted, num_features_skipped)."""
    if not kmz_path.exists():
        raise FileNotFoundError(kmz_path)

    print(f"Reading {kmz_path.name} ...")
    kml_text = extract_kml_text(kmz_path)
    root = parse_kml_tolerant(kml_text)
    folder_map = build_placemark_folder_map(root)

    slum_name = slum_name_override or derive_slum_name(root, kmz_path.stem)
    metadata = derive_slum_metadata(root)
    boundary = boundary_polygon(root)
    centroid = boundary.centroid if boundary is not None else None

    print(f"  Slum: {slum_name}")
    print(f"  Boundary: {'yes' if boundary else 'no (synthetic-only file)'}")
    print(f"  Metadata fields: {len(metadata)}")

    inserted = 0
    skipped = 0
    with connect() as conn:
        with conn.cursor() as cur:
            # Upsert slum row
            # ST_GeomFromText returns NULL when its WKT argument is NULL, so
            # the CASE wrappers are unnecessary — and they confuse psycopg3's
            # parameter-type inference when the same param appears twice.
            cur.execute(
                """
                INSERT INTO slums (name, source_file, metadata, boundary, centroid)
                VALUES (%s, %s, %s::jsonb,
                        ST_GeomFromText(%s::text, 4326),
                        ST_GeomFromText(%s::text, 4326))
                ON CONFLICT (name) DO UPDATE SET
                    source_file = EXCLUDED.source_file,
                    metadata    = EXCLUDED.metadata,
                    boundary    = EXCLUDED.boundary,
                    centroid    = EXCLUDED.centroid
                RETURNING id
                """,
                (
                    slum_name,
                    kmz_path.name,
                    _json_dumps(metadata),
                    boundary.wkt if boundary else None,
                    centroid.wkt if centroid else None,
                ),
            )
            slum_id = cur.fetchone()[0]

            # Wipe prior features for this slum (idempotent re-ingest)
            cur.execute("DELETE FROM features WHERE slum_id = %s", (slum_id,))

            # Build all rows in memory, then bulk-insert with executemany.
            # 8628 individual round-trips to Neon takes minutes; one
            # executemany with a moderate batch size finishes in seconds.
            rows: list[tuple] = []
            for pm in iter_placemarks(root):
                desc_el = pm.find("k:description", KML_NS)
                desc_html = desc_el.text if desc_el is not None else ""
                props = parse_description_table(desc_html or "")

                geom = geometry_from_placemark(pm)
                if geom is None or geom.is_empty:
                    skipped += 1
                    continue

                if "Slum_Name" in props and "Ward_Number" in props:
                    skipped += 1
                    continue

                layer = props.get("LAYER")
                folder = folder_map.get(id(pm), "")
                ftype = normalize_type(layer, folder, props)

                name_el = pm.find("k:name", KML_NS)
                fname = name_el.text.strip() if (name_el is not None and name_el.text) else props.get("Name")

                rows.append((
                    slum_id, ftype, fname,
                    _safe_int(props.get("Pole_Number")),
                    props.get("Property_Tax_Status") or props.get("Tax_Status"),
                    parse_amount(props.get("Property_Tax_Amount_INR") or props.get("Tax_Amount_INR")),
                    parse_date(props.get("Install_Date")),
                    parse_date(props.get("Construction_Date")),
                    parse_date(props.get("Expiry_Date")),
                    _json_dumps(props),
                    geom.wkt,
                ))

            INSERT_SQL = """
                INSERT INTO features (
                    slum_id, feature_type, name,
                    pole_number, tax_status, tax_amount_inr,
                    install_date, construction_date, expiry_date,
                    properties, geom
                ) VALUES (
                    %s, %s, %s,
                    %s, %s, %s,
                    %s, %s, %s,
                    %s::jsonb, ST_GeomFromText(%s, 4326)
                )
            """
            BATCH = 500
            for start in range(0, len(rows), BATCH):
                batch = rows[start:start + BATCH]
                cur.executemany(INSERT_SQL, batch)
                inserted += len(batch)
                if len(rows) > BATCH:
                    print(f"  inserted {inserted}/{len(rows)} ...", flush=True)
        conn.commit()

    print(f"  Inserted: {inserted}, Skipped: {skipped}")
    return slum_id, inserted, skipped


def _safe_int(value) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(str(value).strip())
    except (ValueError, TypeError):
        return None


def _json_dumps(d: dict) -> str:
    import json
    return json.dumps(d, ensure_ascii=False, default=str)


def main() -> None:
    ap = argparse.ArgumentParser(description="Ingest KMZ(s) into Neon")
    ap.add_argument("kmz", nargs="+", help="Path(s) to .kmz file(s)")
    ap.add_argument("--slum-name", help="Override the slum name (else inferred from top folder)")
    args = ap.parse_args()

    if len(args.kmz) > 1 and args.slum_name:
        ap.error("--slum-name is only valid with a single KMZ argument")

    totals = []
    for path_str in args.kmz:
        slum_id, ins, skip = ingest(Path(path_str), args.slum_name)
        totals.append((slum_id, path_str, ins, skip))

    print("\nSummary:")
    for slum_id, p, ins, sk in totals:
        print(f"  slum_id={slum_id}  inserted={ins}  skipped={sk}  ({Path(p).name})")


if __name__ == "__main__":
    main()
