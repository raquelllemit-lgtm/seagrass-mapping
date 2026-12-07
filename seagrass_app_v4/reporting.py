"""
reporting.py - run storage, map export and report generation for SeaMap PH.

Everything here works from the *classified grid* the app already produces
(pred_grid + valid_grid), so exported maps, shapefiles and report numbers are
always identical to what the user saw on screen.

Public API (used by app.py):
    save_run(run_id, pred, valid, meta)
    load_run(run_id, user_email=None)            -> dict or None
    map_png(run)                                 -> bytes
    shapefile_zip(run)                           -> bytes  (.shp/.shx/.dbf/.prj/.cpg in a zip)
    aoi_geojson(run)                             -> str
    stats_csv(run)                               -> str
    map_package_zip(run)                         -> bytes
    single_report_docx(run)                      -> bytes
    comparison_report_docx(run_a, run_b)         -> bytes
"""
import io
import json
import math
import os
import struct
import zipfile
from datetime import datetime

import numpy as np
from scipy import ndimage

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt                      # noqa: E402
from matplotlib.patches import Patch, Rectangle      # noqa: E402
from matplotlib.ticker import FuncFormatter, MaxNLocator  # noqa: E402

from docx import Document                            # noqa: E402
from docx.enum.table import WD_TABLE_ALIGNMENT       # noqa: E402
from docx.enum.text import WD_ALIGN_PARAGRAPH        # noqa: E402
from docx.oxml import OxmlElement                    # noqa: E402
from docx.oxml.ns import qn                          # noqa: E402
from docx.shared import Inches, Pt, RGBColor         # noqa: E402

# ---------------------------------------------------------------------------
# Configuration (keep in sync with CLASS_NAMES / CLASS_COLORS in app.py)
# ---------------------------------------------------------------------------
RUNS_DIR = os.path.join(os.environ.get("SEAGRASS_DATA_DIR", os.path.dirname(os.path.abspath(__file__))), "runs")
CLASS_NAMES = {0: "Land", 1: "Sand", 2: "Seagrass", 3: "Water"}
CLASS_RGB = {0: (222, 224, 228), 1: (250, 225, 150), 2: (40, 160, 80), 3: (20, 90, 170)}
SEAGRASS = 2
REPORT_FONT = "Times New Roman"
INSTITUTION = "SeaMap PH"

CHANGE_RGB = {  # change-map categories
    0: (255, 255, 255),   # no data / outside AOI
    1: (229, 231, 235),   # not seagrass in either run
    2: (46, 139, 87),     # stable seagrass
    3: (245, 158, 11),    # gain
    4: (220, 38, 38),     # loss
}


# ---------------------------------------------------------------------------
# Run storage
# ---------------------------------------------------------------------------
def _paths(run_id):
    base = os.path.join(RUNS_DIR, f"run_{int(run_id)}")
    return base + ".npz", base + ".json"


def save_run(run_id, pred, valid, meta):
    """Persist the classified grid + metadata so exports/reports can be rebuilt later."""
    os.makedirs(RUNS_DIR, exist_ok=True)
    npz, js = _paths(run_id)
    np.savez_compressed(npz, pred=pred.astype(np.uint8), valid=valid.astype(bool))
    with open(js, "w", encoding="utf-8") as fh:
        json.dump(meta, fh)
    return npz


def load_run(run_id, user_email=None):
    """Returns {'id','pred','valid','meta'} or None (missing, or owned by someone else)."""
    npz, js = _paths(run_id)
    if not (os.path.exists(npz) and os.path.exists(js)):
        return None
    with open(js, "r", encoding="utf-8") as fh:
        meta = json.load(fh)
    if user_email is not None and meta.get("user_email") != user_email:
        return None
    data = np.load(npz)
    return {"id": int(run_id), "pred": data["pred"], "valid": data["valid"], "meta": meta}


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------
def _px_m(run):
    return float(run["meta"].get("pixel_size_m", 10.0))


def _ha_per_px(run):
    return _px_m(run) ** 2 / 10000.0


def class_table(run):
    pred, valid = run["pred"], run["valid"]
    hpp = _ha_per_px(run)
    total = int(valid.sum())
    rows = {}
    for cid, name in CLASS_NAMES.items():
        px = int(((pred == cid) & valid).sum())
        rows[name] = {"pixels": px, "ha": px * hpp, "pct": (px / total * 100) if total else 0.0}
    return rows, total


def patch_stats(run):
    pred, valid = run["pred"], run["valid"]
    sg = (pred == SEAGRASS) & valid
    hpp = _ha_per_px(run)
    labels, n = ndimage.label(sg, structure=np.ones((3, 3), dtype=int))
    if n == 0:
        return {"n_patches": 0, "largest_ha": 0.0, "mean_ha": 0.0, "isolated_px": 0,
                "isolated_pct": 0.0, "seagrass_px": 0}
    sizes = np.bincount(labels.ravel())[1:]
    sg_px = int(sg.sum())
    iso = int((sizes == 1).sum())
    return {"n_patches": int(n), "largest_ha": float(sizes.max() * hpp),
            "mean_ha": float(sizes.mean() * hpp), "isolated_px": iso,
            "isolated_pct": iso / sg_px * 100 if sg_px else 0.0, "seagrass_px": sg_px}


def scene_summary(meta):
    scenes = meta.get("scenes") or []
    dates, clouds, months = [], [], set()
    for s in scenes:
        try:
            d = datetime.strptime(s["date"][:10], "%d/%m/%Y")
            dates.append(d)
            months.add(d.month)
        except Exception:
            pass
        if s.get("cloud") is not None:
            clouds.append(float(s["cloud"]))
    return {
        "n": int(meta.get("n_scenes") or len(scenes)),
        "first": min(dates) if dates else None,
        "last": max(dates) if dates else None,
        "cloud_min": min(clouds) if clouds else None,
        "cloud_max": max(clouds) if clouds else None,
        "months": months,
    }


# ---------------------------------------------------------------------------
# Map rendering
# ---------------------------------------------------------------------------
def _rgb_from_classes(pred, valid):
    rgb = np.full(pred.shape + (3,), 255, dtype=np.uint8)
    for cid, col in CLASS_RGB.items():
        rgb[(pred == cid) & valid] = col
    return rgb


def _nice_length(target):
    base = 10 ** math.floor(math.log10(max(target, 1)))
    for m in (5, 2, 1):
        if m * base <= target:
            return m * base
    return base


def _draw_map(ax, rgb, meta):
    minlon, minlat, maxlon, maxlat = meta["bounds"]
    lat0 = (minlat + maxlat) / 2
    ax.imshow(rgb, extent=(minlon, maxlon, minlat, maxlat), interpolation="nearest", origin="upper")
    ax.set_aspect(1 / math.cos(math.radians(lat0)))
    coords = meta.get("coordinates") or []
    if coords:
        xs = [c[0] for c in coords] + [coords[0][0]]
        ys = [c[1] for c in coords] + [coords[0][1]]
        ax.plot(xs, ys, color="black", lw=0.8, ls="--")
    ax.xaxis.set_major_locator(MaxNLocator(4))
    ax.yaxis.set_major_locator(MaxNLocator(5))
    ax.xaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{abs(v):.3f}\u00b0{'E' if v >= 0 else 'W'}"))
    ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{abs(v):.3f}\u00b0{'N' if v >= 0 else 'S'}"))
    ax.tick_params(labelsize=7)
    ax.grid(color="white", alpha=0.35, lw=0.4)

    # scale bar
    m_per_deg = 111320 * math.cos(math.radians(lat0))
    width_m = (maxlon - minlon) * m_per_deg
    L = _nice_length(width_m * 0.22)
    dx, dy = maxlon - minlon, maxlat - minlat
    x0, y0 = minlon + 0.04 * dx, minlat + 0.05 * dy
    seg = L / m_per_deg
    ax.add_patch(Rectangle((x0, y0), seg / 2, 0.012 * dy, fc="black", ec="black", lw=0.5, zorder=5))
    ax.add_patch(Rectangle((x0 + seg / 2, y0), seg / 2, 0.012 * dy, fc="white", ec="black", lw=0.5, zorder=5))
    label = f"{L / 1000:g} km" if L >= 1000 else f"{L:g} m"
    ax.text(x0 + seg / 2, y0 + 0.022 * dy, label, ha="center", va="bottom", fontsize=7, zorder=6,
            bbox=dict(fc="white", ec="none", alpha=0.75, pad=1.2))
    # north arrow
    ax.annotate("N", xy=(0.95, 0.95), xytext=(0.95, 0.80), xycoords="axes fraction",
                ha="center", va="bottom", fontsize=10, fontweight="bold",
                arrowprops=dict(arrowstyle="-|>", color="black", lw=1.4),
                bbox=dict(fc="white", ec="none", alpha=0.6, pad=1.5), zorder=6)


def _fig_height(meta, width_in, extra):
    minlon, minlat, maxlon, maxlat = meta["bounds"]
    lat0 = (minlat + maxlat) / 2
    ratio = (maxlat - minlat) / max((maxlon - minlon) * math.cos(math.radians(lat0)), 1e-9)
    return min(max(width_in * ratio, 3.0), 11.0) + extra


def _png(fig, dpi):
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=dpi, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return buf.getvalue()


def _subtitle(meta):
    s = scene_summary(meta)
    if meta.get("scenes_selected"):
        src = f"{s['n']} user-selected scene(s)"
    else:
        src = f"{s['n']} scene(s), cloud < {meta.get('max_cloud', 20):g}%"
    return f"{meta['date_from']} to {meta['date_to']}  |  {src}  |  {meta['model_label']}"


def map_png(run, dpi=200):
    """Cartographic export of the classified AOI: graticule, scale bar, north arrow, legend."""
    meta = run["meta"]
    rows, _ = class_table(run)
    rgb = _rgb_from_classes(run["pred"], run["valid"])
    fig, ax = plt.subplots(figsize=(9, _fig_height(meta, 9, 0.9)))
    _draw_map(ax, rgb, meta)
    ax.set_title(f"Seagrass classification - {meta.get('location_name', 'User-drawn AOI')}",
                 fontsize=12, fontweight="bold", loc="left", pad=16)
    ax.text(0, 1.012, _subtitle(meta), transform=ax.transAxes, fontsize=7.5, color="#444", va="bottom")
    handles = [Patch(fc=np.array(CLASS_RGB[c]) / 255, ec="#888", lw=0.4,
                     label=f"{'Land (masked)' if c == 0 else CLASS_NAMES[c]} - "
                           f"{rows[CLASS_NAMES[c]]['ha']:,.2f} ha ({rows[CLASS_NAMES[c]]['pct']:.1f}%)")
               for c in (2, 1, 3, 0)]
    ax.legend(handles=handles, loc="upper center", ncol=2, fontsize=8, frameon=False,
              bbox_to_anchor=(0.5, -0.09))
    ax.text(0.5, -0.2, f"{INSTITUTION} | Sentinel-2 SR | EPSG:4326 | {meta['pixel_size_m']:g} m pixels | "
            f"Generated {datetime.now():%Y-%m-%d %H:%M}", transform=ax.transAxes, ha="center", va="top",
            fontsize=6.5, color="#777")
    return _png(fig, dpi)


def _compute_change(a, b):
    """Pixel-by-pixel overlay of two runs over the same AOI (crops to the common size)."""
    h = min(a["pred"].shape[0], b["pred"].shape[0])
    w = min(a["pred"].shape[1], b["pred"].shape[1])
    pa, va = a["pred"][:h, :w], a["valid"][:h, :w]
    pb, vb = b["pred"][:h, :w], b["valid"][:h, :w]
    sa, sb = (pa == SEAGRASS) & va, (pb == SEAGRASS) & vb
    return {"pa": pa, "va": va, "pb": pb, "vb": vb, "sa": sa, "sb": sb,
            "stable": sa & sb, "gain": sb & ~sa & va, "loss": sa & ~sb & vb, "shape": (h, w)}


def change_png(a, b, dpi=200):
    c = _compute_change(a, b)
    cat = np.zeros(c["shape"], dtype=np.uint8)
    cat[c["va"] & c["vb"]] = 1
    cat[c["stable"]], cat[c["gain"]], cat[c["loss"]] = 2, 3, 4
    rgb = np.full(c["shape"] + (3,), 255, dtype=np.uint8)
    for k, col in CHANGE_RGB.items():
        rgb[cat == k] = col
    meta = b["meta"]
    fig, ax = plt.subplots(figsize=(9, _fig_height(meta, 9, 0.8)))
    _draw_map(ax, rgb, meta)
    ax.set_title("Seagrass change between the two outputs", fontsize=12, fontweight="bold", loc="left")
    names = {2: "Seagrass in both", 3: "Gain (second output only)", 4: "Loss (first output only)",
             1: "Not seagrass in either"}
    ax.legend(handles=[Patch(fc=np.array(CHANGE_RGB[k]) / 255, ec="#888", lw=0.4, label=names[k])
                       for k in (2, 3, 4, 1)], loc="upper center", ncol=4, fontsize=8, frameon=False,
              bbox_to_anchor=(0.5, -0.09))
    return _png(fig, dpi)


def side_by_side_png(a, b, dpi=200):
    fig, axes = plt.subplots(1, 2, figsize=(11, _fig_height(a["meta"], 5.2, 0.9)))
    for ax, run, tag in zip(axes, (a, b), ("(a)", "(b)")):
        _draw_map(ax, _rgb_from_classes(run["pred"], run["valid"]), run["meta"])
        m = run["meta"]
        ax.set_title(f"{tag} {m['date_from']} to {m['date_to']}", fontsize=9, fontweight="bold", loc="left")
    fig.legend(handles=[Patch(fc=np.array(CLASS_RGB[c]) / 255, ec="#888", lw=0.4,
                              label="Land (masked)" if c == 0 else CLASS_NAMES[c]) for c in (2, 1, 3, 0)],
               loc="upper center", ncol=4, fontsize=8, frameon=False, bbox_to_anchor=(0.5, 0.0))
    fig.tight_layout()
    return _png(fig, dpi)


def zone_chart_png(zones, a_label, b_label, dpi=200):
    fig, ax = plt.subplots(figsize=(6.5, 3.4))
    names = [z["name"] for z in zones]
    x = np.arange(len(names))
    ax.bar(x - 0.2, [z["a_ha"] for z in zones], 0.4, label=a_label, color="#94a3b8")
    ax.bar(x + 0.2, [z["b_ha"] for z in zones], 0.4, label=b_label, color="#2e8b57")
    ax.set_xticks(x)
    ax.set_xticklabels(names)
    ax.set_ylabel("Seagrass area (ha)")
    ax.legend(fontsize=8, frameon=False)
    ax.spines[["top", "right"]].set_visible(False)
    return _png(fig, dpi)


# ---------------------------------------------------------------------------
# Shapefile export (pure Python + numpy: no GDAL / pyshp / geopandas needed)
# ---------------------------------------------------------------------------
_WGS84_PRJ = ('GEOGCS["GCS_WGS_1984",DATUM["D_WGS_1984",SPHEROID["WGS_1984",6378137.0,298.257223563]],'
              'PRIMEM["Greenwich",0.0],UNIT["Degree",0.0174532925199433]]')


def _component_rings(comp):
    """Exact pixel-edge boundary of one 4-connected component (bool array).
    Returns (outer_rings, hole_rings) as lists of closed [(x, y), ...] rings in pixel-corner
    coordinates (y pointing down). Outer rings are clockwise on screen, holes counter-clockwise."""
    P = np.pad(comp, 1)
    ys, xs = np.nonzero(P)
    edges = {}                      # start vertex -> list of end vertices

    def add(a, b):
        edges.setdefault(a, []).append(b)

    for y, x in zip(ys.tolist(), xs.tolist()):
        if not P[y - 1, x]:
            add((x, y), (x + 1, y))              # top edge, heading east
        if not P[y, x + 1]:
            add((x + 1, y), (x + 1, y + 1))      # right edge, heading south
        if not P[y + 1, x]:
            add((x + 1, y + 1), (x, y + 1))      # bottom edge, heading west
        if not P[y, x - 1]:
            add((x, y + 1), (x, y))              # left edge, heading north

    def turn_rank(d_in, d_out):
        # at a pinch vertex take the turn that splits the boundary into separate simple rings
        cross = d_in[0] * d_out[1] - d_in[1] * d_out[0]
        return 0 if cross < 0 else (1 if cross == 0 else 2)

    rings = []
    while edges:
        start = next(iter(edges))
        ring, cur, prev_dir = [start], start, None
        while True:
            outs = edges[cur]
            if len(outs) > 1 and prev_dir is not None:
                outs.sort(key=lambda e: turn_rank(prev_dir, (e[0] - cur[0], e[1] - cur[1])))
            nxt = outs.pop(0)
            if not outs:
                del edges[cur]
            prev_dir = (nxt[0] - cur[0], nxt[1] - cur[1])
            cur = nxt
            ring.append(cur)
            if cur == start:
                break
        rings.append([(x - 1, y - 1) for x, y in ring])      # undo the padding offset

    def signed(r):      # > 0 means clockwise on screen (y down)
        return sum(r[i][0] * r[i + 1][1] - r[i + 1][0] * r[i][1] for i in range(len(r) - 1)) / 2.0

    return [r for r in rings if signed(r) > 0], [r for r in rings if signed(r) < 0]


def _polygonize(pred, valid, bounds):
    """One feature per 4-connected patch of each class: {'class_id','pixels','rings'} in lon/lat."""
    h, w = pred.shape
    minlon, minlat, maxlon, maxlat = bounds
    sx, sy = (maxlon - minlon) / w, (maxlat - minlat) / h
    feats = []
    for cid in CLASS_NAMES:
        mask = (pred == cid) & valid
        if not mask.any():
            continue
        labels, _ = ndimage.label(mask)                       # 4-connectivity
        for i, sl in enumerate(ndimage.find_objects(labels), start=1):
            comp = labels[sl] == i
            outers, holes = _component_rings(comp)
            x0, y0 = sl[1].start, sl[0].start
            rings = [[(minlon + (x + x0) * sx, maxlat - (y + y0) * sy) for x, y in r] for r in outers + holes]
            feats.append({"class_id": cid, "pixels": int(comp.sum()), "rings": rings})
    return feats


def _dbf_bytes(records, fields):
    """fields: [(name, 'N'|'C', length, decimals)]; records: list of tuples."""
    now = datetime.now()
    rec_len = 1 + sum(f[2] for f in fields)
    hdr_len = 32 + 32 * len(fields) + 1
    out = bytearray(struct.pack("<BBBBIHH20x", 3, now.year - 1900, now.month, now.day,
                                len(records), hdr_len, rec_len))
    for name, typ, ln, dec in fields:
        out += struct.pack("<11sc4xBB14x", name.encode("ascii"), typ.encode("ascii"), ln, dec)
    out += b"\r"
    for rec in records:
        out += b" "
        for (name, typ, ln, dec), val in zip(fields, rec):
            if typ == "N":
                s = f"{val:.{dec}f}" if dec else str(int(val))
                out += s.rjust(ln)[:ln].encode("ascii")
            else:
                out += str(val).encode("utf-8")[:ln].ljust(ln)
    out += b"\x1a"
    return bytes(out)


def _qgis_qml():
    """QGIS layer style: categorized by CLASS (Seagrass green, Sand yellow, Water blue, Land grey),
    no outlines so adjacent pixel polygons look seamless. QGIS applies a .qml that has the same
    base name as the .shp automatically when the layer is added."""
    cats = [("Seagrass", CLASS_RGB[2]), ("Sand", CLASS_RGB[1]), ("Water", CLASS_RGB[3]), ("Land", CLASS_RGB[0])]
    cat_xml, sym_xml = "", ""
    for i, (name, rgb) in enumerate(cats):
        label = "Land (masked)" if name == "Land" else name
        cat_xml += f'      <category value="{name}" label="{label}" symbol="{i}" render="true"/>\n'
        sym_xml += (
            f'      <symbol name="{i}" type="fill" alpha="1" clip_to_extent="1" force_rhr="0">\n'
            f'        <layer class="SimpleFill" enabled="1" locked="0" pass="0">\n'
            f'          <Option type="Map">\n'
            f'            <Option name="color" value="{rgb[0]},{rgb[1]},{rgb[2]},255" type="QString"/>\n'
            f'            <Option name="style" value="solid" type="QString"/>\n'
            f'            <Option name="outline_style" value="no" type="QString"/>\n'
            f'            <Option name="outline_width" value="0" type="QString"/>\n'
            f'          </Option>\n'
            f'        </layer>\n'
            f'      </symbol>\n')
    return ("<!DOCTYPE qgis PUBLIC 'http://mrcc.com/qgis.dtd' 'SYSTEM'>\n"
            '<qgis version="3.28.0" styleCategories="Symbology">\n'
            '  <renderer-v2 type="categorizedSymbol" attr="CLASS" symbollevels="0" enableorderby="0" forceraster="0">\n'
            "    <categories>\n" + cat_xml + "    </categories>\n"
            "    <symbols>\n" + sym_xml + "    </symbols>\n"
            "  </renderer-v2>\n</qgis>\n")


def shapefile_zip(run):
    """Polygon shapefile (EPSG:4326 / WGS84) of the classified AOI, zipped.
    One feature per connected patch of each class (Land, Sand, Seagrass, Water) with the fields
    POLY_ID, CLASS_ID, CLASS, IS_SEAGRASS, PIXELS and AREA_HA. Polygons follow the pixel edges exactly, so
    summing AREA_HA per class reproduces the areas in the report."""
    meta = run["meta"]
    hpp = _ha_per_px(run)
    feats = _polygonize(run["pred"], run["valid"], meta["bounds"])

    all_x = [p[0] for f in feats for r in f["rings"] for p in r] or [meta["bounds"][0]]
    all_y = [p[1] for f in feats for r in f["rings"] for p in r] or [meta["bounds"][1]]
    bbox = (min(all_x), min(all_y), max(all_x), max(all_y))

    shp_recs, shx_recs = [], []
    offset = 50                                              # in 16-bit words (100-byte header)
    for i, f in enumerate(feats, start=1):
        parts, pts = [], []
        for ring in f["rings"]:
            parts.append(len(pts))
            pts.extend(ring)
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        content = struct.pack("<i4d2i", 5, min(xs), min(ys), max(xs), max(ys), len(parts), len(pts))
        content += struct.pack(f"<{len(parts)}i", *parts)
        content += b"".join(struct.pack("<2d", x, y) for x, y in pts)
        words = len(content) // 2
        shp_recs.append(struct.pack(">2i", i, words) + content)
        shx_recs.append(struct.pack(">2i", offset, words))
        offset += 4 + words

    def header(length_words):
        return (struct.pack(">7i", 9994, 0, 0, 0, 0, 0, length_words)
                + struct.pack("<2i", 1000, 5) + struct.pack("<4d", *bbox) + struct.pack("<4d", 0, 0, 0, 0))

    shp = header(offset) + b"".join(shp_recs)
    shx = header(50 + 4 * len(feats)) + b"".join(shx_recs)
    fields = [("POLY_ID", "N", 10, 0), ("CLASS_ID", "N", 3, 0), ("CLASS", "C", 12, 0),
              ("IS_SEAGRASS", "C", 14, 0), ("PIXELS", "N", 10, 0), ("AREA_HA", "N", 16, 4)]
    dbf = _dbf_bytes([(i, f["class_id"], CLASS_NAMES[f["class_id"]],
                       "Seagrass" if f["class_id"] == SEAGRASS else "Non-seagrass",
                       f["pixels"], f["pixels"] * hpp)
                      for i, f in enumerate(feats, start=1)], fields)

    stem = _stem(run) + "_classification"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(stem + ".shp", shp)
        z.writestr(stem + ".shx", shx)
        z.writestr(stem + ".dbf", dbf)
        z.writestr(stem + ".prj", _WGS84_PRJ)
        z.writestr(stem + ".cpg", "UTF-8")
        z.writestr(stem + ".qml", _qgis_qml())          # QGIS colours the layer by class automatically
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Other map exports
# ---------------------------------------------------------------------------
def aoi_geojson(run):
    meta = run["meta"]
    coords = list(meta.get("coordinates") or [])
    if coords and coords[0] != coords[-1]:
        coords.append(coords[0])
    return json.dumps({"type": "FeatureCollection", "features": [{
        "type": "Feature",
        "properties": {"run_id": run["id"], "name": meta.get("location_name"),
                       "date_from": meta["date_from"], "date_to": meta["date_to"],
                       "model": meta["model_label"], "seagrass_ha": round(class_table(run)[0]["Seagrass"]["ha"], 4)},
        "geometry": {"type": "Polygon", "coordinates": [coords]}}]}, indent=2)


def stats_csv(run):
    rows, total = class_table(run)
    lines = ["class,pixels,area_ha,coverage_pct"]
    for name, r in rows.items():
        lines.append(f"{name},{r['pixels']},{r['ha']:.4f},{r['pct']:.2f}")
    lines.append(f"Total classified,{total},{total * _ha_per_px(run):.4f},100.00")
    return "\n".join(lines) + "\n"


def _stem(run):
    created = str(run["meta"].get("created", ""))[:10].replace("-", "")
    return f"SeaMap_run{run['id']}_{created}"


def map_package_zip(run):
    stem = _stem(run)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"{stem}_map.png", map_png(run))
        z.writestr(f"{stem}_classification_shapefile.zip", shapefile_zip(run))
        z.writestr(f"{stem}_aoi.geojson", aoi_geojson(run))
        z.writestr(f"{stem}_class_stats.csv", stats_csv(run))
        z.writestr(f"{stem}_README.txt",
                   "SeaMap PH map package\n"
                   "- *_map.png                       cartographic map (legend, scale bar, north arrow)\n"
                   "- *_classification_shapefile.zip  polygon shapefile, EPSG:4326 (WGS84). One polygon per\n"
                   "                                  connected patch; fields CLASS_ID, CLASS, PIXELS, AREA_HA.\n"
                   "                                  Unzip it, then open the .shp in QGIS / ArcGIS.\n"
                   "- *_aoi.geojson                   the area of interest that was drawn\n"
                   "- *_class_stats.csv               pixels, hectares and % per class\n")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# DOCX helpers
# ---------------------------------------------------------------------------
class _Doc:
    def __init__(self):
        self.d = Document()
        st = self.d.styles["Normal"]
        st.font.name = REPORT_FONT
        st.font.size = Pt(11.5)
        st.element.rPr.rFonts.set(qn("w:eastAsia"), REPORT_FONT)
        st.paragraph_format.space_after = Pt(6)
        st.paragraph_format.line_spacing = 1.25
        for name, size in (("Heading 1", 15), ("Heading 2", 12.5)):
            h = self.d.styles[name]
            h.font.name = REPORT_FONT
            h.font.size = Pt(size)
            h.font.bold = True
            h.font.color.rgb = RGBColor(0x1A, 0x27, 0x44)
            rf = h.element.rPr.rFonts
            for att in ("w:asciiTheme", "w:hAnsiTheme", "w:eastAsiaTheme", "w:cstheme"):
                if rf.get(qn(att)) is not None:
                    del rf.attrib[qn(att)]
            for att in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
                rf.set(qn(att), REPORT_FONT)
        self.n_fig = 0
        self.n_tab = 0
        self._footer()

    def _footer(self):
        p = self.d.sections[0].footer.paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        r = p.add_run(f"{INSTITUTION} | generated {datetime.now():%Y-%m-%d %H:%M} | page ")
        r.font.size = Pt(8)
        r2 = p.add_run()
        r2.font.size = Pt(8)
        for tag, text in (("begin", None), (None, "PAGE"), ("end", None)):
            if tag:
                el = OxmlElement("w:fldChar")
                el.set(qn("w:fldCharType"), tag)
            else:
                el = OxmlElement("w:instrText")
                el.set(qn("xml:space"), "preserve")
                el.text = text
            r2._r.append(el)

    def title(self, text, sub=None):
        p = self.d.add_paragraph()
        r = p.add_run(text)
        r.bold = True
        r.font.size = Pt(20)
        r.font.color.rgb = RGBColor(0x1A, 0x27, 0x44)
        p.paragraph_format.space_after = Pt(2)
        if sub:
            q = self.d.add_paragraph()
            rr = q.add_run(sub)
            rr.font.size = Pt(9.5)
            rr.font.color.rgb = RGBColor(0x6B, 0x72, 0x80)

    def h1(self, t):
        self.d.add_heading(t, level=1)

    def h2(self, t):
        self.d.add_heading(t, level=2)

    def para(self, text, italic=False, size=None):
        p = self.d.add_paragraph()
        p.paragraph_format.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
        r = p.add_run(text)
        r.italic = italic
        if size:
            r.font.size = Pt(size)
        return p

    def bullet(self, text):
        p = self.d.add_paragraph(style="List Bullet")
        p.add_run(text)

    def figure(self, png, caption, width=6.3):
        self.n_fig += 1
        self.d.add_picture(io.BytesIO(png), width=Inches(width))
        self.d.paragraphs[-1].alignment = WD_ALIGN_PARAGRAPH.CENTER
        p = self.d.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        r = p.add_run(f"Figure {self.n_fig} ")
        r.bold = True
        r.font.size = Pt(10)
        r2 = p.add_run(caption)
        r2.font.size = Pt(10)
        return self.n_fig

    def table(self, caption, header, rows, note=None, bold_last=False, widths=None):
        self.n_tab += 1
        p = self.d.add_paragraph()
        p.paragraph_format.keep_with_next = True
        r = p.add_run(f"Table {self.n_tab} ")
        r.bold = True
        r.font.size = Pt(10)
        r2 = p.add_run(caption)
        r2.font.size = Pt(10)
        t = self.d.add_table(rows=1, cols=len(header))
        t.style = "Table Grid"
        t.alignment = WD_TABLE_ALIGNMENT.CENTER
        for i, htxt in enumerate(header):
            c = t.rows[0].cells[i]
            c.text = ""
            run = c.paragraphs[0].add_run(htxt)
            run.bold = True
            run.font.size = Pt(9.5)
            tcPr = c._tc.get_or_add_tcPr()
            shd = OxmlElement("w:shd")
            shd.set(qn("w:val"), "clear")
            shd.set(qn("w:color"), "auto")
            shd.set(qn("w:fill"), "E5E9F0")
            tcPr.append(shd)
            c.paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.LEFT if i == 0 else WD_ALIGN_PARAGRAPH.RIGHT
        for ri, row in enumerate(rows):
            cells = t.add_row().cells
            for i, val in enumerate(row):
                cells[i].text = ""
                run = cells[i].paragraphs[0].add_run(str(val))
                run.font.size = Pt(9.5)
                run.bold = bold_last and ri == len(rows) - 1
                cells[i].paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.LEFT if i == 0 else WD_ALIGN_PARAGRAPH.RIGHT
        for row in t.rows:
            for c in row.cells:
                for para in c.paragraphs:
                    para.paragraph_format.space_after = Pt(1)
                    para.paragraph_format.line_spacing = 1.0
        for row in t.rows[:-1]:                     # keep the table on one page where it fits
            for c in row.cells:
                for para in c.paragraphs:
                    para.paragraph_format.keep_with_next = True
        if widths:
            for row in t.rows:
                for i, wd in enumerate(widths):
                    row.cells[i].width = Inches(wd)
        if note:
            n = self.d.add_paragraph()
            rr = n.add_run(note)
            rr.italic = True
            rr.font.size = Pt(8.5)
        else:
            self.d.add_paragraph().paragraph_format.space_after = Pt(2)
        return self.n_tab

    def bytes(self):
        buf = io.BytesIO()
        self.d.save(buf)
        return buf.getvalue()


def _f(x, d=2):
    return f"{x:,.{d}f}"


def _sg(x, d=2):
    return f"{x:+,.{d}f}"


def _date(d):
    return d.strftime("%B %Y") if d else "n/a"


def _method_bullets(doc, meta):
    doc.h2("Processing summary")
    style = "smoothed (upscaled, Gaussian majority filter)" if meta.get("output_style") == "smooth" \
        else "raw 10 m pixels with no smoothing"
    for t in (
        "Imagery: Sentinel-2 Level-2A surface reflectance (COPERNICUS/S2_SR_HARMONIZED) via Google Earth Engine.",
        "Cloud masking: Scene Classification Layer (SCL) classes 4, 5, 6, 7 and 11 were kept; all other pixels were masked.",
        "Composite: per-pixel median of the scenes listed above, clipped to the drawn area.",
        "Features (13): bands B2, B3, B4, B5, B6, B7, B8, B11, B12, NDVI, NDWI and two Lyzenga depth-invariant "
        "indices (DII_23, DII_24), standardised with the scaler fitted during training.",
        f"Classifier: {meta['model_label']}, applied to every pixel; output classes are Land, Sand, Seagrass and Water.",
        f"Output style: {style}. Area = pixel count x {meta['pixel_size_m']:g} m x {meta['pixel_size_m']:g} m.",
    ):
        doc.bullet(t)


def _scene_rows(meta, limit=40):
    scenes = sorted(meta.get("scenes") or [], key=lambda s: s.get("date", ""))
    rows = [[s["id"], s["date"][:10], "-" if s.get("cloud") is None else f"{s['cloud']:.1f}"] for s in scenes[:limit]]
    note = None
    if len(scenes) > limit:
        note = f"Showing the first {limit} of {len(scenes)} scenes."
    return rows, note


# ---------------------------------------------------------------------------
# Single-run report
# ---------------------------------------------------------------------------
def single_report_docx(run):
    meta = run["meta"]
    rows, total = class_table(run)
    sg, sand, water, land = rows["Seagrass"], rows["Sand"], rows["Water"], rows["Land"]
    marine = total - land["pixels"]
    patches = patch_stats(run)
    sc = scene_summary(meta)
    lat, lon = meta["centroid"][1], meta["centroid"][0]

    doc = _Doc()
    doc.title("Seagrass Detection Report",
              f"{meta.get('location_name', 'User-drawn AOI')} | run #{run['id']} | "
              f"{INSTITUTION}, generated {datetime.now():%d %B %Y}")

    doc.h1("1. Seagrass detection for the area of interest")
    if meta.get("scenes_selected"):
        src = (f"The classification used the {sc['n']} Sentinel-2 scene(s) selected by the user "
               f"(the date range and cloud filter were not applied); the output is the classification of their "
               f"median composite.")
    else:
        src = (f"The cloud cover filter was below {meta.get('max_cloud', 20):g}%, and the output is the "
               f"classification of the median composite of all {sc['n']} Sentinel-2 scenes in the range.")
    doc.para(f"The {meta['model_label']} model was applied to a user-drawn area of interest of "
             f"{_f(meta['total_area_ha'])} ha centred at {lat:.4f}\u00b0N, {lon:.4f}\u00b0E, for the period "
             f"{meta['date_from']} to {meta['date_to']}. {src} Figure 1 shows the classified map, with land masked, "
             f"and Table 1 summarises the area of each class.")
    doc.figure(map_png(run), f"Classified map of the area of interest ({meta['date_from']} to {meta['date_to']}) "
                             f"using the {meta['model_label']} model.")
    doc.table("Class areas in the area of interest",
              ["Class", "Pixels", "Area (ha)", "Coverage (%)"],
              [[n, f"{r['pixels']:,}", _f(r["ha"]), _f(r["pct"])] for n, r in
               (("Seagrass", sg), ("Sand", sand), ("Water", water), ("Land (masked)", land))] +
              [["Total classified", f"{total:,}", _f(total * _ha_per_px(run)), "100.00"]],
              note=f"Pixel size {meta['pixel_size_m']:g} m. Coverage is the share of all classified pixels.",
              bold_last=True)
    marine_pct = sg["pixels"] / marine * 100 if marine else 0
    doc.para(f"The system detected {_f(sg['ha'])} ha of seagrass, {_f(sg['pct'])}% of the {total:,} pixels classified "
             f"({_f(marine_pct)}% of the {marine:,} non-land pixels). The remaining area was classified as sand "
             f"({_f(sand['ha'])} ha), water ({_f(water['ha'])} ha) and land ({_f(land['ha'])} ha).")

    if patches["n_patches"]:
        doc.para(f"The detected seagrass formed {patches['n_patches']:,} patches (8-neighbour connectivity). The largest "
                 f"covered {_f(patches['largest_ha'])} ha and the mean patch size was {_f(patches['mean_ha'])} ha. "
                 f"{patches['isolated_px']:,} seagrass pixels ({_f(patches['isolated_pct'], 1)}% of seagrass pixels) were "
                 f"isolated single pixels; isolated pixels in open water are more likely to be classification errors "
                 f"than real patches.")

    doc.h1("2. Images used")
    msg = (f"The composite used {sc['n']} scene(s)"
           + (f" acquired between {_date(sc['first'])} and {_date(sc['last'])}" if sc["first"] else "")
           + (f", with cloud cover of {sc['cloud_min']:.1f}-{sc['cloud_max']:.1f}%" if sc["cloud_min"] is not None else "")
           + (f", from {len(sc['months'])} distinct calendar month(s)." if sc["months"] else "."))
    if sc["n"] < 20:
        msg += (" A median of few scenes is more affected by tide level, turbidity, sun glint and residual cloud, "
                "which can fragment patches.")
    doc.para(msg)
    srows, snote = _scene_rows(meta)
    if srows:
        doc.table("Sentinel-2 scenes in the composite", ["Scene ID", "Date", "Cloud (%)"], srows, note=snote)

    doc.h1("3. Interpretation and limitations")
    doc.para("No reference data (field survey points or aerial photographs) were available for this area and date range, "
             "so the accuracy of this output could not be assessed. The extent reported above is a model estimate, "
             "not a validated measurement.")
    doc.para("The model was trained on survey data from Cogtong Bay, Candijay, Bohol. Predictions for other areas are "
             "extrapolations: water clarity, substrate and depth may differ, so accuracy elsewhere is not guaranteed "
             "to match the accuracy reported for the training area.")
    doc.para(f"Areas are pixel counts at {meta['pixel_size_m']:g} m resolution. Mixed pixels along patch margins and the "
             f"seagrass-water boundary carry most of the classification uncertainty, so small differences in area "
             f"should not be over-interpreted.")
    _method_bullets(doc, meta)
    return doc.bytes()


# ---------------------------------------------------------------------------
# Comparison report (two outputs over the same AOI)
# ---------------------------------------------------------------------------
def same_grid(a, b, tol=2):
    ha, wa = a["pred"].shape
    hb, wb = b["pred"].shape
    return abs(ha - hb) <= tol and abs(wa - wb) <= tol and abs(_px_m(a) - _px_m(b)) < 1e-6


def _zones(c, px_m):
    hpp = px_m ** 2 / 10000.0
    h, w = c["shape"]
    edges = np.linspace(0, w, 4).astype(int)
    out = []
    for name, lo, hi in zip(("West", "Central", "East"), edges[:-1], edges[1:]):
        sl = (slice(None), slice(lo, hi))
        a_px, b_px = int(c["sa"][sl].sum()), int(c["sb"][sl].sum())
        st, ga, lo_ = int(c["stable"][sl].sum()), int(c["gain"][sl].sum()), int(c["loss"][sl].sum())
        out.append({"name": name, "a_ha": a_px * hpp, "b_ha": b_px * hpp, "stable": st * hpp,
                    "gain": ga * hpp, "loss": lo_ * hpp, "net": (b_px - a_px) * hpp})
    return out


def _transition_counts(prev_pred, prev_valid, mask):
    """How the pixels in `mask` were classified in the other run (class names + 'No data')."""
    res = {}
    for cid, name in CLASS_NAMES.items():
        res[name] = int((mask & (prev_pred == cid) & prev_valid).sum())
    res["No data"] = int((mask & ~prev_valid).sum())
    return res


def _trans_sentence(counts, hpp):
    parts = [f"{_f(v * hpp)} ha {k.lower()}" for k, v in sorted(counts.items(), key=lambda kv: -kv[1]) if v > 0]
    if not parts:
        return "none"
    return ", ".join(parts[:-1]) + (" and " if len(parts) > 1 else "") + parts[-1]


def comparison_report_docx(run_a, run_b):
    """run_a = earlier/baseline output, run_b = later output (same AOI)."""
    ma, mb = run_a["meta"], run_b["meta"]
    px = _px_m(run_a)
    hpp = px ** 2 / 10000.0
    ra, ta = class_table(run_a)
    rb, tb = class_table(run_b)
    sa_, sb_ = ra["Seagrass"], rb["Seagrass"]
    c = _compute_change(run_a, run_b)
    ca, cb = scene_summary(ma), scene_summary(mb)
    la = f"{ma['date_from'][:4]}-{ma['date_to'][:4]}" if ma["date_from"][:4] != ma["date_to"][:4] else ma["date_from"]
    lb = f"{mb['date_from'][:4]}-{mb['date_to'][:4]}" if mb["date_from"][:4] != mb["date_to"][:4] else mb["date_from"]
    la_full = f"{ma['date_from']} to {ma['date_to']}"
    lb_full = f"{mb['date_from']} to {mb['date_to']}"

    n_stable, n_gain, n_loss = int(c["stable"].sum()), int(c["gain"].sum()), int(c["loss"].sum())
    stable_ha, gain_ha, loss_ha = n_stable * hpp, n_gain * hpp, n_loss * hpp
    net_ha = sb_["ha"] - sa_["ha"]
    rel = (net_ha / sa_["ha"] * 100) if sa_["ha"] else float("nan")
    pp = sb_["pct"] - sa_["pct"]

    doc = _Doc()
    doc.title("Seagrass Detection by Date Range",
              f"{mb.get('location_name', 'User-drawn AOI')} | runs #{run_a['id']} and #{run_b['id']} | "
              f"{INSTITUTION}, generated {datetime.now():%d %B %Y}")

    doc.h1("1. Seagrass detection by date range")
    doc.para(f"The {mb['model_label']} model was applied to the same user-drawn area of interest "
             f"({_f(mb['total_area_ha'])} ha) for two date ranges. Each output is the classification of the median "
             f"composite of the Sentinel-2 scenes used for that range ("
             + (f"cloud cover filter below {mb.get('max_cloud', 20):g}%" if ma.get('max_cloud', 20) == mb.get('max_cloud', 20)
                else f"cloud cover filter below {ma.get('max_cloud', 20):g}% and {mb.get('max_cloud', 20):g}% respectively")
             + f"). The {la_full} range used {ca['n']} scene(s) and the {lb_full} range "
             f"used {cb['n']}. Figure 1 shows the two classified maps, with land masked, and Table 1 summarises "
             f"the seagrass extent.")
    doc.figure(side_by_side_png(run_a, run_b),
               f"Seagrass distribution in the area of interest for {la_full} (a) and {lb_full} (b).", width=6.6)
    doc.table("Seagrass detection by date range for the same area of interest",
              ["Metric", la, lb, "Difference"],
              [["Sentinel-2 scenes used", f"{ca['n']:,}", f"{cb['n']:,}", f"{cb['n'] - ca['n']:+,}"],
               ["Total pixels classified", f"{ta:,}", f"{tb:,}", f"{tb - ta:+,}"],
               ["Seagrass pixels", f"{sa_['pixels']:,}", f"{sb_['pixels']:,}", f"{sb_['pixels'] - sa_['pixels']:+,}"],
               ["Seagrass area (ha)", _f(sa_["ha"]), _f(sb_["ha"]), _sg(net_ha)],
               ["Seagrass coverage (%)", _f(sa_["pct"]), _f(sb_["pct"]), f"{pp:+.2f} pp"]])
    same_total = ta == tb
    doc.para((f"Both outputs classified the same {ta:,} pixels. " if same_total else
              f"The outputs classified {ta:,} and {tb:,} pixels respectively. ")
             + f"The system detected {_f(sa_['ha'])} ha in the {la} composite and {_f(sb_['ha'])} ha in the {lb} "
               f"composite, a difference of {_f(abs(net_ha))} ha ({abs(pp):.2f} percentage points, a relative "
               f"{'increase' if net_ha >= 0 else 'decrease'} of about {abs(rel):.0f}%).")

    # ---- change by location ----
    zones = _zones(c, px)
    doc.h1("2. Where the outputs differ")
    doc.para("To locate the differences, the two maps were overlaid pixel by pixel and the area was divided into "
             "western, central and eastern thirds. Unlike a visual estimate from exported images, these values are "
             "computed directly from the classified pixel grids, so the zone totals add up to Table 1.")
    doc.figure(change_png(run_a, run_b), f"Seagrass change between the {la} and {lb} outputs.")
    doc.figure(zone_chart_png(zones, la, lb),
               "Seagrass area in the western, central and eastern parts of the area of interest for each date range.",
               width=5.2)
    zrows = [[z["name"], _f(z["a_ha"]), _f(z["b_ha"]), _f(z["stable"]), _f(z["gain"]), _f(z["loss"]), _sg(z["net"])]
             for z in zones]
    zrows.append(["Entire area", _f(sa_["ha"]), _f(sb_["ha"]), _f(stable_ha), _f(gain_ha), _f(loss_ha),
                  _sg(gain_ha - loss_ha)])
    doc.table(f"Seagrass area, stability, gain and loss by zone between the {la} and {lb} outputs",
              ["Zone", f"{la} (ha)", f"{lb} (ha)", "Stable (ha)", "Gain (ha)", "Loss (ha)", "Net (ha)"],
              zrows, bold_last=True,
              note="Computed from the pixel grids; zones are equal-width thirds of the area's west-east extent.")
    stable_share = stable_ha / sa_["ha"] * 100 if sa_["ha"] else 0
    zsent = ", ".join(f"{_sg(z['net'])} ha in the {z['name'].lower()}"
                      + (f" ({z['net'] / z['a_ha'] * 100:+.0f}%)" if z["a_ha"] else "") for z in zones)
    doc.para(f"About {_f(stable_ha)} ha ({stable_share:.0f}% of the {la} seagrass area) was detected in both outputs, "
             f"{_f(gain_ha)} ha only in the {lb} output, and {_f(loss_ha)} ha only in the {la} output. "
             f"Net change by zone: {zsent}.")

    # ---- transitions / margins ----
    gain_from = _transition_counts(c["pa"], c["va"], c["gain"])
    loss_to = _transition_counts(c["pb"], c["vb"], c["loss"])
    dist = ndimage.distance_transform_edt(~c["sa"]) * px
    near = float((dist[c["gain"]] <= 30).mean() * 100) if n_gain else 0.0
    labels, nlab = ndimage.label(c["sa"], structure=np.ones((3, 3), dtype=int))
    sizes = np.bincount(labels.ravel())
    iso_loss = float((sizes[labels[c["loss"]]] == 1).mean() * 100) if n_loss and nlab else 0.0
    doc.para(f"Gain pixels were classified in the {la} output as {_trans_sentence(gain_from, hpp)}. "
             f"About {near:.0f}% of them lay within roughly 30 m of {la} seagrass, "
             f"{'so the differences appeared mainly along the margins of existing patches (Figure 2) rather than as new patches' if near >= 60 else 'so a substantial part appeared as separate patches (Figure 2)'}. "
             f"Loss pixels were classified in the {lb} output as {_trans_sentence(loss_to, hpp)}; "
             f"{iso_loss:.0f}% of loss pixels were isolated single seagrass pixels in the {la} output"
             f"{', consistent with the scattered pixels in open water in Figure 1a' if iso_loss >= 40 else ''}.")
    nodata_extra = int((c["sb"] & ~c["va"]).sum() + (c["sa"] & ~c["vb"]).sum())
    if nodata_extra:
        doc.para(f"Note: {nodata_extra:,} seagrass pixels had no valid data in the other output (fully cloud-masked) "
                 f"and are excluded from gain/loss, so gain minus loss may differ slightly from the net difference in Table 1.")

    # ---- comparability ----
    doc.h1("3. Interpretation and limitations")
    flags = []
    hi, lo = max(ca["n"], cb["n"]), max(min(ca["n"], cb["n"]), 1)
    if hi / lo >= 2:
        flags.append(f"The composites are built from very different numbers of scenes ({ca['n']} versus {cb['n']}). "
                     f"A median of fewer scenes is more affected by tide level, turbidity, sun glint and residual cloud, "
                     f"which can fragment patches.")
    if ca["months"] and cb["months"] and ca["months"] != cb["months"]:
        only_a, only_b = sorted(ca["months"] - cb["months"]), sorted(cb["months"] - ca["months"])
        flags.append(f"The outputs cover different seasons: {len(ca['months'])} calendar month(s) in the {la} output "
                     f"versus {len(cb['months'])} in the {lb} output"
                     + (f" ({len(only_a)} month(s) appear only in the first, {len(only_b)} only in the second)." if only_a or only_b else "."))
    if ca["last"] and cb["last"]:
        flags.append(f"The most recent scene is from {_date(ca['last'])} in the {la} output"
                     + (f" (cloud cover {ca['cloud_min']:.1f}-{ca['cloud_max']:.1f}%)" if ca["cloud_min"] is not None else "")
                     + f" and from {_date(cb['last'])} in the {lb} output"
                     + (f" (cloud cover {cb['cloud_min']:.1f}-{cb['cloud_max']:.1f}%)." if cb["cloud_min"] is not None else "."))
    comp = " ".join(flags) if flags else "The two composites are built from a similar number of scenes and months."
    doc.para("These differences should not be interpreted as a real change in seagrass extent unless they are confirmed "
             "with reference data. They occur mostly at patch margins and along the seagrass-water boundary, where "
             "classification errors are most likely. " + comp)
    doc.para("No reference data (field survey points or aerial photographs) were available for either date, so the accuracy "
             f"of each output could not be assessed and the {abs(pp):.2f} percentage point difference should not be "
             "reported as seagrass "
             f"{'gain' if net_ha >= 0 else 'loss'}. The outputs show that the system can classify the same area for "
             "different date ranges and report extent as pixels, hectares, and percent coverage. A reliable change "
             "assessment would need composites with a similar number of scenes from the same season, plus reference "
             "data for each date.")
    doc.para("The model was trained on survey data from Cogtong Bay, Candijay, Bohol; results elsewhere are extrapolations.")
    doc.h1("4. Images used")
    for tag, m in ((la_full, ma), (lb_full, mb)):
        srows, snote = _scene_rows(m, limit=30)
        if srows:
            doc.table(f"Sentinel-2 scenes used for {tag}", ["Scene ID", "Date", "Cloud (%)"], srows, note=snote)
    _method_bullets(doc, mb)
    return doc.bytes()
