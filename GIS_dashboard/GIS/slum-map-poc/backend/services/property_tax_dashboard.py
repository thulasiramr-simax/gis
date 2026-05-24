"""Property-Tax Dashboard data service.

Replicates the "Raichur Municipal Corporation Property Tax Dashboard" demo: real building footprint
polygons (from the survey KMZ) overlaid with *deterministic synthetic* property-
tax records (owner, contact, bill heads, payment status).

The KMZ footprints are real; the tax data is mock — generated with a per-
building seeded RNG so every reload produces the SAME numbers (stable demo).

Exposed:
    load_dashboard(kmz_key="dayanada") -> dict  (cached in-memory)
        {
          "kmz": ..., "center": [lng,lat], "boundary": GeoJSON|None,
          "properties": GeoJSON FeatureCollection,   # extrudable polygons
          "summary": {counts + amounts by status},
        }
"""
from __future__ import annotations

import hashlib
import random
from pathlib import Path
from typing import Any

from shapely.geometry import MultiPolygon, Polygon
from shapely.geometry import mapping as shp_mapping

from db.ingest import (
    boundary_polygon,
    build_placemark_folder_map,
    extract_kml_text,
    geometry_from_placemark,
    iter_placemarks,
    normalize_type,
    parse_description_table,
)

# Where the source KMZs live (one level above slum-map-poc).
GIS_DIR = Path(__file__).resolve().parents[3]

# Available source surveys. Each has thousands of real building footprints.
# Only Dayananda is shipped in the deployment build — the dashboard pre-loads
# it silently and the source-picker dropdown is hidden in the frontend so the
# raw filename never surfaces (Raichur Municipal Corporation branding only).
KMZ_SOURCES = {
    "dayanada": "Dayanada (LalBhag) (1).kmz",
}
DEFAULT_KMZ = "dayanada"

# feature_types that represent a taxable dwelling/property.
BUILDING_TYPES = {
    "building_rcc",
    "building_shed",
    "building_ruin",
    "building_under_cons",
    "building_residential",
    "building_commercial",
    "building_government",
    "building_private",
    "roof_extension",
}

# Payment-status mix mirrors the reference dashboard's pie chart.
#   Paid 64.97% | Unpaid 23.44% | Partially Paid 9.22% | Not Applicable 2.37%
STATUS_BANDS = [
    ("Paid", 0.6497),
    ("Unpaid", 0.6497 + 0.2344),
    ("Partially Paid", 0.6497 + 0.2344 + 0.0922),
    # remainder -> Not Applicable
]

_FIRST_NAMES = [
    "Manjunath", "Lakshmi", "Suresh", "Ananya", "Chandru", "Girish", "Harish",
    "Kiran", "Prakash", "Veena", "Sunitha", "Roopa", "Naveen", "Deepa", "Ravi",
    "Shilpa", "Mahesh", "Bhavana", "Anil", "Pavithra", "Vinay", "Sandhya",
    "Ganesh", "Latha",
]
_LAST_NAMES = [
    "Gowda", "Hegde", "Shetty", "Rao", "Bhat", "Kamath", "Patil", "Naik",
    "Murthy", "Reddy", "Acharya", "Kulkarni", "Shastri", "Nayak", "Gowda",
    "Desai",
]
_SOCIETIES = [
    "Sri Sai Layout", "Vinayaka Nagar", "Brindavan Layout", "Kaveri Nagar",
    "Shanthi Nagar", "Hampi Residency", "Basava Nagar", "Vidyaranyapura Layout",
]
_LANDMARKS = [
    "Nr Raichur Fort", "Opp Bus Stand", "Nr Manik Prabhu Mandir", "B/h Railway Stn",
    "Nr Mantralayam Rd", "Opp Govt Hospital", "Nr LIC Office", "Nr Sath Kacheri",
]
_CATEGORY_BY_TYPE: dict[str, str] = {
    "building_residential": "Residential",
    "building_commercial": "Commercial",
    "building_government": "Non-Residential",
}
_CATEGORY_FALLBACK = ["Residential"] * 7 + ["Commercial"] * 2 + ["Non-Residential"]


def _category_for(ftype: str, rng: random.Random) -> str:
    return _CATEGORY_BY_TYPE.get(ftype) or rng.choice(_CATEGORY_FALLBACK)


def _seed_for(kmz_key: str, idx: int) -> random.Random:
    """Stable per-building RNG so the demo numbers never change between loads."""
    h = hashlib.md5(f"{kmz_key}:{idx}".encode()).hexdigest()
    return random.Random(int(h[:12], 16))


def _pick_status(rng: random.Random) -> str:
    r = rng.random()
    for label, ceiling in STATUS_BANDS:
        if r < ceiling:
            return label
    return "Not Applicable"


def _make_property(kmz_key: str, idx: int, ftype: str, area_m2: float) -> dict[str, Any]:
    """Deterministic synthetic property-tax record for one building."""
    rng = _seed_for(kmz_key, idx)
    first = rng.choice(_FIRST_NAMES)
    last = rng.choice(_LAST_NAMES)
    owner = f"{first} {last}"
    society = rng.choice(_SOCIETIES)
    landmark = rng.choice(_LANDMARKS)
    usage = _category_for(ftype, rng)
    sector = {"Residential": "R", "Commercial": "C", "Non-Residential": "N"}[usage]
    flat = rng.randint(1, 4)
    prop_id = f"RMC-{sector}-{idx:03d}_F{rng.randint(1, 12):02d}-{flat}"

    # Use the real footprint area when it's plausible; otherwise synthesize a
    # realistic carpet area so the demo doesn't show a wall of identical values.
    carpet_area = round(area_m2 if area_m2 and area_m2 >= 25 else rng.uniform(45, 240), 2)

    # Split the area into a stable length × breadth so the bill shows the
    # plot dimensions (most plots are slightly longer than wide).
    ratio = rng.uniform(1.0, 2.4)
    breadth_m = round((carpet_area / ratio) ** 0.5, 2)
    length_m = round(carpet_area / breadth_m, 2) if breadth_m else 0.0
    construction_year = rng.randint(1985, 2018)

    # Bill heads scale with carpet area, like a real municipal slab.
    base = carpet_area * rng.uniform(0.9, 1.4)
    property_tax = round(base, 2)
    water_tax = round(base * 0.30, 2)
    conservancy_tax = round(base * 0.30, 2)
    usage_charge = round(rng.uniform(300, 420), 2) if usage != "Residential" else round(rng.uniform(120, 365), 2)
    education_cess = round(base * 0.10, 2)
    eic_charge = round(rng.choice([0, 0, 0, base * 0.05]), 2)
    interest = 0.0

    status = _pick_status(rng)
    arrears = 0.0
    if status == "Unpaid":
        interest = round(base * rng.uniform(0.05, 0.18), 2)
        arrears = round(rng.choice([0, 0, base * rng.uniform(0.2, 0.8)]), 2)

    heads = {
        "Property Tax": property_tax,
        "Water Tax": water_tax,
        "Conservancy Tax": conservancy_tax,
        "Usage Charge": usage_charge,
        "Education Cess": education_cess,
        "EIC Charge": eic_charge,
        "Interest": interest,
    }
    total_current = round(sum(heads.values()), 2)
    total_payable = round(total_current + arrears, 2)

    # Amounts actually owed depend on status.
    if status == "Paid":
        amount_due = 0.0
        paid_amount = total_payable
    elif status == "Partially Paid":
        paid_amount = round(total_payable * rng.uniform(0.3, 0.7), 2)
        amount_due = round(total_payable - paid_amount, 2)
    elif status == "Not Applicable":
        amount_due = 0.0
        paid_amount = 0.0
        total_payable = 0.0
    else:  # Unpaid
        amount_due = total_payable
        paid_amount = 0.0

    phone = f"+91 9{rng.randint(1000000000, 9999999999) % 1000000000:09d}"
    email = f"{first.lower()}{rng.randint(10, 99)}@gmail.com"
    address = f"No-{flat}, {society}, {landmark}, Raichur-584101"

    return {
        "property_id": prop_id,
        "owner": owner,
        "phone": phone,
        "email": email,
        "address": address,
        "society": society,
        "usage": usage,
        "carpet_area_m2": carpet_area,
        "length_m": length_m,
        "breadth_m": breadth_m,
        "construction_year": construction_year,
        "feature_type": ftype,
        "tax_status": status,
        "bill_heads": heads,
        "arrears": arrears,
        "total_current": total_current,
        "total_payable": total_payable,
        "amount_due": amount_due,
        "paid_amount": paid_amount,
        "billing_year": "2025-26",
        "bill_date": "22-11-2025",
        "due_date": "22-12-2025",
    }


def _approx_area_m2(poly: Polygon, ref_lat: float) -> float:
    """Rough metric area for a tiny WGS84 polygon (good enough for a demo)."""
    import math

    m_per_deg_lat = 111_320.0
    m_per_deg_lng = 111_320.0 * math.cos(math.radians(ref_lat))
    return abs(poly.area) * m_per_deg_lat * m_per_deg_lng


_CACHE: dict[str, dict] = {}


def load_dashboard(kmz_key: str = DEFAULT_KMZ) -> dict[str, Any]:
    """Parse the survey KMZ once, attach synthetic tax data, cache the result."""
    kmz_key = (kmz_key or DEFAULT_KMZ).lower()
    if kmz_key not in KMZ_SOURCES:
        kmz_key = DEFAULT_KMZ
    if kmz_key in _CACHE:
        return _CACHE[kmz_key]

    kmz_path = GIS_DIR / KMZ_SOURCES[kmz_key]
    if not kmz_path.exists():
        raise FileNotFoundError(f"Source KMZ not found: {kmz_path}")

    root = parse_kml_tolerant_text(kmz_path)
    folder_map = build_placemark_folder_map(root)
    boundary = boundary_polygon(root)
    if boundary is not None:
        c = boundary.centroid
        center = [c.x, c.y]
        boundary_geo = shp_mapping(boundary)
    else:
        center = None
        boundary_geo = None

    features: list[dict] = []
    counts: dict[str, int] = {"Paid": 0, "Unpaid": 0, "Partially Paid": 0, "Not Applicable": 0}
    cat_counts: dict[str, int] = {"Residential": 0, "Commercial": 0, "Non-Residential": 0}
    amount_total = 0.0
    amount_due_total = 0.0
    unpaid_props = 0
    evasion_count = 0
    evasion_amount_total = 0.0
    idx = 0

    for pm in iter_placemarks(root):
        geom = geometry_from_placemark(pm)
        if not isinstance(geom, (Polygon, MultiPolygon)):
            continue
        desc_el = pm.find("{http://www.opengis.net/kml/2.2}description")
        props = parse_description_table(desc_el.text if desc_el is not None else "")
        ftype = normalize_type(props.get("LAYER"), folder_map.get(id(pm), ""), props)
        if ftype not in BUILDING_TYPES:
            continue

        # Use the largest ring of a MultiPolygon for extrusion stability.
        poly = max(geom.geoms, key=lambda p: p.area) if isinstance(geom, MultiPolygon) else geom
        if poly.is_empty or len(poly.exterior.coords) < 4:
            continue

        idx += 1
        ref_lat = center[1] if center else poly.centroid.y
        rec = _make_property(kmz_key, idx, ftype, _approx_area_m2(poly, ref_lat))

        counts[rec["tax_status"]] = counts.get(rec["tax_status"], 0) + 1
        cat_counts[rec["usage"]] = cat_counts.get(rec["usage"], 0) + 1
        amount_total += rec["total_payable"]
        amount_due_total += rec["amount_due"]
        if rec["tax_status"] == "Unpaid":
            unpaid_props += 1

        # Per-building extrusion height (m): derived from status + a stable jitter
        # so the 3D scene has visual variety like the reference.
        rng_h = _seed_for(kmz_key, idx)
        height = round(rng_h.uniform(6, 26), 1)
        # Number of storeys at a ~3 m floor-to-floor height (min 1, max 8).
        floors = max(1, min(8, round(height / 3.0)))

        # Floor-tax evasion signal: ~18% of taller buildings declared fewer
        # storeys than they actually built — the demo's flagship "officers
        # can't easily detect this" scenario. Re-charge per-floor property tax
        # plus an 18% interest/penalty on the undeclared storeys.
        declared_floors = floors
        extra_floors = 0
        evasion_amount = 0.0
        if floors >= 3 and rng_h.random() < 0.18:
            extra_floors = rng_h.randint(1, min(2, floors - 1))
            declared_floors = floors - extra_floors
            per_floor_tax = rec["bill_heads"]["Property Tax"] / max(1, declared_floors)
            evasion_amount = round(per_floor_tax * extra_floors * 1.18, 2)
            evasion_count += 1
            evasion_amount_total += evasion_amount

        features.append({
            "type": "Feature",
            "id": idx,
            "geometry": shp_mapping(poly),
            "properties": {
                **rec,
                "height": height,
                "floors": floors,
                "declared_floors": declared_floors,
                "extra_floors": extra_floors,
                "evasion_amount": evasion_amount,
            },
        })

    total = len(features)
    summary = {
        "total_properties": total,
        "unpaid_properties": unpaid_props,
        "total_tax_amount": round(amount_total, 2),
        "unpaid_amount": round(amount_due_total, 2),
        "status_counts": counts,
        "status_pct": {
            k: (round(v * 100.0 / total, 2) if total else 0.0)
            for k, v in counts.items()
        },
        "category_counts": cat_counts,
        "evasion_properties": evasion_count,
        "evasion_amount": round(evasion_amount_total, 2),
    }

    result = {
        "kmz": kmz_key,
        "kmz_label": KMZ_SOURCES[kmz_key],
        "center": center,
        "boundary": boundary_geo,
        "properties": {"type": "FeatureCollection", "features": features},
        "summary": summary,
    }
    _CACHE[kmz_key] = result
    return result


def parse_kml_tolerant_text(kmz_path: Path):
    """Read + tolerantly parse the KML out of a KMZ (wrapper kept local so the
    service has no hard import-order coupling with db.ingest internals)."""
    from db.ingest import parse_kml_tolerant

    return parse_kml_tolerant(extract_kml_text(kmz_path))
