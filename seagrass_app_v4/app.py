from flask import Flask, render_template, request, jsonify, redirect, url_for, session, flash, send_file
import pandas as pd
import numpy as np
import joblib, os, json, hashlib, secrets, math, base64, io, re
from datetime import datetime
from functools import wraps
import sqlite3
import ee
import geemap
from PIL import Image
from scipy.ndimage import uniform_filter, gaussian_filter
import threading
import reporting            # run storage, map/shapefile export, DOCX reports

_render_lock = threading.Lock()   # matplotlib is not thread-safe

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 50 * 1024 * 1024
app.secret_key = os.environ.get('SEAGRASS_SECRET_KEY', 'CHANGE_THIS_TO_A_FIXED_SECRET_IN_PRODUCTION')

# ---------- Database ----------
# Where the user database and saved runs live. Defaults to the app folder; on a host with a
# persistent disk set SEAGRASS_DATA_DIR to the disk's mount path.
DATA_DIR = os.environ.get('SEAGRASS_DATA_DIR', os.path.dirname(os.path.abspath(__file__)))
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, 'seagrass.db')

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with get_db() as conn:
        conn.execute('''
            CREATE TABLE IF NOT EXISTS user_type (
                user_type_id INTEGER PRIMARY KEY AUTOINCREMENT,
                access_level TEXT    NOT NULL,
                type_name    TEXT    NOT NULL,
                description  TEXT,
                created_at   TEXT    NOT NULL,
                updated_at   TEXT
            )
        ''')
        conn.execute('''
            CREATE TABLE IF NOT EXISTS users (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                username     TEXT    NOT NULL UNIQUE,
                email        TEXT    NOT NULL UNIQUE,
                password     TEXT    NOT NULL,
                user_type_id INTEGER REFERENCES user_type(user_type_id),
                created_at   TEXT    NOT NULL,
                updated_at   TEXT
            )
        ''')
        conn.execute('''
            CREATE TABLE IF NOT EXISTS coordinates (
                coordinates_id INTEGER PRIMARY KEY AUTOINCREMENT,
                latitude       REAL,
                longitude      REAL,
                area_sqm       REAL,
                geom           TEXT,     -- polygon vertices stored as GeoJSON
                epsg_code      INTEGER DEFAULT 4326,
                created_at     TEXT    NOT NULL,
                updated_at     TEXT
            )
        ''')
        conn.execute('''
            CREATE TABLE IF NOT EXISTS area_of_interest (
                aoi_id         INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id        INTEGER REFERENCES users(id),
                coordinates_id INTEGER REFERENCES coordinates(coordinates_id),
                date_from      TEXT,
                date_to        TEXT,
                location_name  TEXT,
                created_at     TEXT    NOT NULL,
                updated_at     TEXT
            )
        ''')
        conn.execute('''
            CREATE TABLE IF NOT EXISTS classification_result (
                result_id      INTEGER PRIMARY KEY AUTOINCREMENT,
                aoi_id         INTEGER REFERENCES area_of_interest(aoi_id),
                coverage_ha    REAL,
                model_used     TEXT,
                accuracy_score REAL,
                created_at     TEXT    NOT NULL,
                updated_at     TEXT
            )
        ''')
        conn.execute('''
            CREATE TABLE IF NOT EXISTS report (
                report_id    INTEGER PRIMARY KEY AUTOINCREMENT,
                result_id    INTEGER REFERENCES classification_result(result_id),
                generated_at TEXT,
                map_output   TEXT,   -- base64 overlay PNG or file reference
                file_path    TEXT,
                created_at   TEXT    NOT NULL,
                updated_at   TEXT
            )
        ''')
        conn.execute('''
            INSERT OR IGNORE INTO user_type (user_type_id, access_level, type_name, description, created_at)
            VALUES (1, 'admin', 'Admin', 'Full system access', ?)
        ''', (datetime.now().isoformat(),))
        conn.execute('''
            INSERT OR IGNORE INTO user_type (user_type_id, access_level, type_name, description, created_at)
            VALUES (2, 'standard', 'User', 'Default account for map classification', ?)
        ''', (datetime.now().isoformat(),))
        conn.commit()
    print("Database ready.")

def hash_password(password):
    # NOTE: SHA256 with no salt is used here to match the existing user table.
    # For real deployment beyond thesis scope, migrate to a salted hash
    # (e.g. werkzeug.security.generate_password_hash).
    return hashlib.sha256(password.encode()).hexdigest()

# ---------- Google Earth Engine ----------
GEE_SERVICE_ACCOUNT = 'seagrass-gee@seagrass-mapping-486201.iam.gserviceaccount.com'
GEE_KEY_FILE = os.environ.get('GEE_KEY_FILE') or os.path.join(os.path.dirname(__file__), 'seagrass-mapping-486201-06450d28f30b.json')
GEE_PROJECT_ID = os.environ.get('GEE_PROJECT_ID', 'seagrass-mapping-486201')

def init_gee():
    """Credentials, in order of preference:
       1. GEE_KEY_JSON  - the full service-account JSON pasted into an environment variable (use this on a host)
       2. a key file    - GEE_KEY_FILE, or the file next to app.py (local use only; never commit it)
       3. local `earthengine authenticate` credentials"""
    global GEE_PROJECT_ID
    try:
        key_json = os.environ.get('GEE_KEY_JSON', '').strip()
        if key_json:
            info = json.loads(key_json)
            GEE_PROJECT_ID = info.get('project_id', GEE_PROJECT_ID)
            credentials = ee.ServiceAccountCredentials(info['client_email'], key_data=key_json)
            ee.Initialize(credentials, project=GEE_PROJECT_ID)
        elif os.path.exists(GEE_KEY_FILE):
            credentials = ee.ServiceAccountCredentials(GEE_SERVICE_ACCOUNT, GEE_KEY_FILE)
            ee.Initialize(credentials, project=GEE_PROJECT_ID)
        else:
            ee.Initialize(project=GEE_PROJECT_ID)
        print("Google Earth Engine initialized.")
    except Exception as e:
        print(f"GEE initialization failed (live satellite queries will not work until this is fixed): {e}")

init_gee()

# ---------- Polygon area (Shoelace -> hectares) ----------
def polygon_area_ha(lons_list, lats_list):
    n = len(lons_list)
    area_deg2 = 0.0
    for i in range(n):
        j = (i + 1) % n
        area_deg2 += lons_list[i] * lats_list[j]
        area_deg2 -= lons_list[j] * lats_list[i]
    area_deg2 = abs(area_deg2) / 2.0
    center_lat_rad = math.radians(sum(lats_list) / len(lats_list))
    m2 = area_deg2 * (111320 ** 2) * math.cos(center_lat_rad)
    return round(m2 / 10000, 4)

# ---------- Auth decorator ----------
def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user' not in session:
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated

# ---------- Load Model ----------
# Multi-class model: predicts one of 4 classes per pixel (land, sand,
# seagrass, water), matching the LabelEncoder's alphabetical ordering.
BASE = os.path.join(os.path.dirname(__file__), 'models')
try:
    ml_model = joblib.load(os.path.join(BASE, 'multiclass_model.pkl'))
    scaler   = joblib.load(os.path.join(BASE, 'scaler.pkl'))
    print("Multi-class model loaded!")
except Exception as e:
    print(f"Model loading skipped: {e}")
    ml_model = scaler = None

# Class order MUST match LabelEncoder's alphabetical encoding from training:
# 0=land, 1=sand, 2=seagrass, 3=water
CLASS_NAMES = {0: 'Land', 1: 'Sand', 2: 'Seagrass', 3: 'Water'}
# Habitat-map style (like benthic habitat maps): land is MASKED (fully
# transparent) so the satellite basemap shows through, and the marine
# classes use slightly translucent, softer colors. Set LAND_MASKED = False
# to draw land in brown again.
LAND_MASKED = True
CLASS_COLORS = {
    0: [0, 0, 0, 0] if LAND_MASKED else [120, 72, 20, 235],  # Land - masked (transparent)
    1: [250, 225, 150, 225],  # Sand - pale sand yellow
    2: [40, 160, 80, 225],    # Seagrass - green
    3: [20, 90, 170, 215],    # Water - deep blue
}

# Model label / sample count are read from models/model_metrics.json (written by the
# training notebook next to the model files). Accuracy and AUC are intentionally
# NOT stored or shown anywhere in the app. If the file is missing, the app still works.
def load_model_info():
    info = {'label': 'Multi-class model', 'n_samples': None}
    path = os.path.join(BASE, 'model_metrics.json')
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
        for key in info:
            if key in data:
                info[key] = data[key]
    except FileNotFoundError:
        print(f"{path} not found - using default model label.")
    except Exception as e:
        print(f"Could not read model info: {e}")
    return info

MODEL_INFO = load_model_info()

# 9 Sentinel-2 bands + NDVI + NDWI + 2 Lyzenga depth-invariant index bands
# (coefficients calibrated on the "sand" class; see model_training.ipynb).
FEATURES = ['B2', 'B3', 'B4', 'B5', 'B6', 'B7', 'B8', 'B11', 'B12', 'NDVI', 'NDWI', 'DII_23', 'DII_24']
DII_23_KIKJ = 1.1507803075548448   # Blue-Green attenuation coefficient ratio (k2/k3)
DII_24_KIKJ = 0.8641172570545244   # Blue-Red attenuation coefficient ratio (k2/k4)

# ---------- Spatial smoothing (post-processing) ----------
# Sigma (std-dev, in pixels) for the Gaussian used in majority-vote smoothing.
# Larger = smoother, more rounded/organic edges but more loss of fine
# detail (small patches can disappear). A Gaussian is used instead of a
# plain box filter because it produces rounded, natural-looking boundaries
# rather than blocky/staircase edges.
SMOOTHING_SIGMA = 1.6

# Factor by which the classification grid is upsampled before smoothing
# and rendering. Native Sentinel-2 pixels are 10m, which looks "blocky"
# (Minecraft-like) when zoomed in. Upsampling + smoothing in this higher-
# resolution space, then rendering with anti-aliased resizing, produces
# the curved, organic-looking boundaries typical of published seagrass maps.
UPSCALE_FACTOR = 4

# Output style of the classification map:
#   'pixel'  (default) -> every 10 m Sentinel-2 pixel is drawn as-is, no upscaling and no
#                         smoothing. This looks like the classified image in Google Earth Engine.
#   'smooth'           -> the upscaled + Gaussian-smoothed look (rounded, organic edges).
# Change it with the environment variable SEAGRASS_OUTPUT_STYLE=smooth
OUTPUT_STYLE = os.environ.get('SEAGRASS_OUTPUT_STYLE', 'pixel').strip().lower()
if OUTPUT_STYLE not in ('pixel', 'smooth'):
    OUTPUT_STYLE = 'pixel'
if OUTPUT_STYLE == 'pixel':
    UPSCALE_FACTOR = 1
    SMOOTHING_SIGMA = 0.0

def majority_filter(pred_grid, valid_grid, sigma=SMOOTHING_SIGMA, n_classes=4):
    """Spatial smoothing filter: for each class, builds a binary "vote"
    layer (1 where that class was predicted, 0 elsewhere), Gaussian-blurs
    each vote layer, then assigns each pixel to whichever class has the
    highest smoothed vote (soft majority vote). A Gaussian kernel gives
    rounded, natural-looking class boundaries instead of the hard
    staircase edges of a box/uniform filter, and removes salt-and-pepper
    noise from independent per-pixel classification.
    """
    if sigma <= 0:
        return pred_grid

    h, w = pred_grid.shape
    votes = np.zeros((n_classes, h, w), dtype=np.float32)
    for c in range(n_classes):
        votes[c] = ((pred_grid == c) & valid_grid).astype(np.float32)

    smoothed_votes = np.zeros_like(votes)
    for c in range(n_classes):
        smoothed_votes[c] = gaussian_filter(votes[c], sigma=sigma, mode='nearest')

    smoothed_pred = np.argmax(smoothed_votes, axis=0).astype(np.uint8)
    return smoothed_pred


def upscale_grid(pred_grid, valid_grid, factor=UPSCALE_FACTOR):
    """Upsamples the classification + validity grids by `factor` using
    nearest-neighbor (safe for categorical/label data), so subsequent
    Gaussian smoothing has more resolution to work with and boundaries
    come out as smooth curves instead of coarse 10m staircases."""
    if factor <= 1:
        return pred_grid, valid_grid
    pred_img = Image.fromarray(pred_grid.astype(np.uint8))
    valid_img = Image.fromarray((valid_grid.astype(np.uint8) * 255))
    new_size = (pred_grid.shape[1] * factor, pred_grid.shape[0] * factor)
    pred_up = np.array(pred_img.resize(new_size, resample=Image.NEAREST))
    valid_up = np.array(valid_img.resize(new_size, resample=Image.NEAREST)) > 127
    return pred_up, valid_up

# ---------- Study area boundary (whole Bohol Province) ----------
# NOTE: the model was trained/validated ONLY on data from Cogtong Bay,
# Candijay (4,785 survey points across 6 sites in Candijay/Mabini). This
# bounding box now covers the whole Bohol mainland + Panglao so users can
# DRAW anywhere on Bohol's coast, but predictions outside the original
# Cogtong Bay training area are extrapolations — water clarity, substrate
# type, and coastal conditions elsewhere in Bohol may differ, so accuracy
# there is not guaranteed to match the reported 95.8%.
STUDY_AREA_BOUNDS = {
    'min_lon': 123.72, 'max_lon': 124.68,
    'min_lat': 9.47,   'max_lat': 10.22,
}

def is_within_study_area(coords):
    """Checks whether the drawn polygon's centroid falls within the
    trained study area's bounding box. This is a simple, practical check
    (not exact polygon-in-polygon) — good enough to catch AOIs drawn far
    outside the training region, like inland ponds or other bays."""
    lons = [c[0] for c in coords]
    lats = [c[1] for c in coords]
    centroid_lon = sum(lons) / len(lons)
    centroid_lat = sum(lats) / len(lats)
    b = STUDY_AREA_BOUNDS
    return (b['min_lon'] <= centroid_lon <= b['max_lon'] and
            b['min_lat'] <= centroid_lat <= b['max_lat'])


# ---------- Sentinel-2 preprocessing (matches training pipeline / Methodology) ----------
S2_COLLECTION = 'COPERNICUS/S2_SR_HARMONIZED'
MAX_SCENES_LISTED = 12      # how many scene cards /api/list_scenes returns (newest first)
MAX_SCENES_SELECTED = 30

def get_s2_collection(aoi, date_from, date_to, cloud_threshold=20, scene_ids=None):
    """The exact Sentinel-2 scenes a run uses: the user's ticked scenes if any,
    otherwise every scene in the date range under the cloud threshold."""
    col = ee.ImageCollection(S2_COLLECTION).filterBounds(aoi)
    if scene_ids:
        return col.filter(ee.Filter.inList('system:index', scene_ids))
    return (col.filterDate(date_from, date_to)
               .filter(ee.Filter.lt('CLOUDY_PIXEL_PERCENTAGE', cloud_threshold)))


def scene_cards(collection, aoi, limit=MAX_SCENES_LISTED):
    """Newest-first scene info (id, date, cloud %, tile, satellite, thumbnail)
    for up to `limit` scenes of a collection."""
    newest = collection.sort('system:time_start', False).limit(limit)
    infos = newest.map(lambda im: ee.Feature(None, {
        'id':    im.get('system:index'),
        'time':  im.get('system:time_start'),
        'cloud': im.get('CLOUDY_PIXEL_PERCENTAGE'),
        'tile':  im.get('MGRS_TILE'),
        'sc':    im.get('SPACECRAFT_NAME'),
    })).getInfo()['features']

    region = aoi.bounds()
    scenes = []
    for f in infos:
        p = f['properties']
        thumb = None
        try:
            thumb = (
                ee.Image(f"{S2_COLLECTION}/{p['id']}")
                .select(['B4', 'B3', 'B2'])
                .visualize(min=0, max=3000)
                .getThumbURL({'region': region, 'dimensions': 200, 'format': 'png'})
            )
        except Exception as e:      # a missing thumbnail must not break the list
            print('Thumbnail failed for', p.get('id'), e)
        scenes.append({
            'id':        p['id'],
            'date':      datetime.utcfromtimestamp(p['time'] / 1000).strftime('%d/%m/%Y %H:%M:%S'),
            'cloud':     round(float(p['cloud']), 1) if p.get('cloud') is not None else None,
            'tile':      p.get('tile'),
            'satellite': p.get('sc'),
            'thumb':     thumb,
        })
    return scenes


def scene_table(collection, limit=500):
    """id / date / cloud % of every scene in the collection (oldest first), no thumbnails.
    Stored with each run so reports can list exactly which images were used."""
    feats = collection.sort('system:time_start').limit(limit).map(lambda im: ee.Feature(None, {
        'id': im.get('system:index'), 'time': im.get('system:time_start'),
        'cloud': im.get('CLOUDY_PIXEL_PERCENTAGE')})).getInfo()['features']
    return [{'id': f['properties']['id'],
             'date': datetime.utcfromtimestamp(f['properties']['time'] / 1000).strftime('%d/%m/%Y %H:%M:%S'),
             'cloud': round(float(f['properties']['cloud']), 1) if f['properties'].get('cloud') is not None else None}
            for f in feats]


def build_preprocessed_image(aoi, date_from, date_to, cloud_threshold=20, scene_ids=None):
    s2 = get_s2_collection(aoi, date_from, date_to, cloud_threshold, scene_ids)

    n_images = s2.size().getInfo()
    if n_images == 0:
        raise ValueError(
            'No Sentinel-2 scenes matched the selected images.' if scene_ids else
            'No Sentinel-2 scenes matched this date range, area, and cloud '
            'threshold. Try widening the date range or increasing max cloud cover.'
        )

    def mask_clouds(image):
        scl = image.select('SCL')
        mask = (
            scl.eq(4).Or(scl.eq(5)).Or(scl.eq(6)).Or(scl.eq(7)).Or(scl.eq(11))
        )
        return image.updateMask(mask)

    composite = s2.map(mask_clouds).median().clip(aoi)

    bands = composite.select(
        ['B2', 'B3', 'B4', 'B5', 'B6', 'B7', 'B8', 'B11', 'B12']
    ).multiply(0.0001)  # rescale digital numbers -> surface reflectance (0-1)

    ndvi = bands.normalizedDifference(['B8', 'B4']).rename('NDVI')
    ndwi = bands.normalizedDifference(['B3', 'B8']).rename('NDWI')

    # Lyzenga depth-invariant index bands: DII_ij = ln(Bi) - (ki/kj)*ln(Bj)
    dii_23 = (
        bands.select('B2').log()
        .subtract(bands.select('B3').log().multiply(DII_23_KIKJ))
        .rename('DII_23')
    )
    dii_24 = (
        bands.select('B2').log()
        .subtract(bands.select('B4').log().multiply(DII_24_KIKJ))
        .rename('DII_24')
    )

    final_image = (
        bands.addBands(ndvi).addBands(ndwi).addBands(dii_23).addBands(dii_24)
        .toFloat().unmask(0)
    )
    return final_image, n_images


def classify_polygon_pixels(aoi, date_from, date_to, scene_ids=None, coords=None, max_cloud=20):
    image, n_images = build_preprocessed_image(aoi, date_from, date_to, cloud_threshold=max_cloud, scene_ids=scene_ids)
    arr = geemap.ee_to_numpy(image, bands=FEATURES, region=aoi, scale=10)
    if arr is None:
        raise ValueError(
            f'{n_images} scene(s) matched but no pixel '
            'data came back for this area. Try a slightly larger area.'
        )

    h, w, n_bands = arr.shape
    flat = arr.reshape(-1, n_bands).astype(np.float64)

    bad_values = ~np.isfinite(flat).all(axis=1)
    flat_clean = np.nan_to_num(flat, nan=0.0, posinf=0.0, neginf=0.0)
    valid_mask = (~np.all(flat_clean == 0, axis=1)) & (~bad_values)

    if valid_mask.sum() == 0:
        raise ValueError(
            f'{n_images} scene(s) matched, but every pixel in '
            'the drawn area came back empty (likely fully cloud-masked). '
            'Try a different date range or a higher cloud % threshold.'
        )

    predictions = np.zeros(flat_clean.shape[0], dtype=np.uint8)
    flat_scaled = scaler.transform(pd.DataFrame(flat_clean[valid_mask], columns=FEATURES))
    predictions[valid_mask] = ml_model.predict(flat_scaled)

    pred_grid = predictions.reshape(h, w)
    valid_grid_native = valid_mask.reshape(h, w)

    # Native-resolution (pre-upscale) reflectance grid + validity mask.
    # Kept separately because the raw-band/index layer overlays (true
    # color, NDVI, NDWI, individual bands) shown in the map's layer
    # control should reflect the real 10m Sentinel-2 pixels, not the
    # upscaled/smoothed grid used for the classification overlay below.
    bands_native = flat_clean.reshape(h, w, n_bands)

    # Upsample first (more resolution for the Gaussian to work with),
    # then smooth. This turns the native 10m staircase edges into
    # smooth, rounded, organic-looking class boundaries. Stats
    # (class_stats, coverage_pct, coverage_ha) downstream are computed
    # from this SAME smoothed+upscaled grid, so the map and the numbers
    # always stay in sync (area math still works since we just have more,
    # smaller pixels representing the same 10m x 10m ground area — see
    # the pixel-area division fix in predict_polygon).
    if OUTPUT_STYLE == 'smooth':
        pred_grid, valid_grid = upscale_grid(pred_grid, valid_grid_native, factor=UPSCALE_FACTOR)
        pred_grid = majority_filter(pred_grid, valid_grid, sigma=SMOOTHING_SIGMA)
    else:
        valid_grid = valid_grid_native          # raw 10 m pixels, exactly like GEE

    return pred_grid, valid_grid, n_images, bands_native, valid_grid_native


def build_overlay_png_base64(pred_grid, valid_grid):
    h, w = pred_grid.shape
    rgba = np.zeros((h, w, 4), dtype=np.uint8)
    for class_id, color in CLASS_COLORS.items():
        mask = (pred_grid == class_id) & valid_grid
        rgba[mask] = color

    img = Image.fromarray(rgba, mode='RGBA')
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return base64.b64encode(buf.getvalue()).decode('utf-8')


# ---------- Individual band / index layer overlays ----------
# Display stretch ranges (0-1 surface reflectance -> 0-255) per raw band.
# These are rough, fixed visual stretches (not statistical per-scene
# stretches) chosen for typical shallow coastal water + sand scenes —
# good enough for a "preview this band" layer, not a calibrated product.
BAND_DISPLAY_RANGES = {
    'B2':  (0.0, 0.20),   # Blue
    'B3':  (0.0, 0.20),   # Green
    'B4':  (0.0, 0.20),   # Red
    'B5':  (0.0, 0.30),   # Red Edge 1
    'B6':  (0.0, 0.35),   # Red Edge 2
    'B7':  (0.0, 0.35),   # Red Edge 3
    'B8':  (0.0, 0.35),   # NIR
    'B11': (0.0, 0.30),   # SWIR 1
    'B12': (0.0, 0.25),   # SWIR 2
}

BAND_LABELS = {
    'rgb':  'True Color (RGB)',
    'ndvi': 'NDVI (vegetation index)',
    'ndwi': 'NDWI (water index)',
    'b2':   'Band 2 — Blue (490nm)',
    'b3':   'Band 3 — Green (560nm)',
    'b4':   'Band 4 — Red (665nm)',
    'b5':   'Band 5 — Red Edge 1 (705nm)',
    'b6':   'Band 6 — Red Edge 2 (740nm)',
    'b7':   'Band 7 — Red Edge 3 (783nm)',
    'b8':   'Band 8 — NIR (842nm)',
    'b11':  'Band 11 — SWIR 1 (1610nm)',
    'b12':  'Band 12 — SWIR 2 (2190nm)',
}


def _to_png_base64(rgba):
    img = Image.fromarray(rgba.astype(np.uint8), mode='RGBA')
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return base64.b64encode(buf.getvalue()).decode('utf-8')


def _stretch_band_grayscale(band, valid, vmin, vmax):
    """Single-band reflectance -> grayscale RGBA, linearly stretched."""
    norm = np.clip((band - vmin) / (vmax - vmin), 0, 1)
    gray = (norm * 255).astype(np.uint8)
    alpha = np.where(valid, 255, 0).astype(np.uint8)
    return np.dstack([gray, gray, gray, alpha])


def _colormap_diverging(value, valid, vmin, vmax, neg_color, mid_color, pos_color):
    """Diverging colormap for index bands (NDVI/NDWI): vmin -> neg_color,
    0 -> mid_color, vmax -> pos_color, linearly interpolated either side
    of zero (so the color break always sits at the meaningful 0 value,
    not just the midpoint of the data range)."""
    v = np.clip(value, vmin, vmax)
    h, w = v.shape
    rgba = np.zeros((h, w, 4), dtype=np.uint8)
    neg_color = np.array(neg_color, dtype=np.float64)
    mid_color = np.array(mid_color, dtype=np.float64)
    pos_color = np.array(pos_color, dtype=np.float64)

    below = v < 0
    above = ~below
    t_below = np.where(below, v / vmin, 0.0)   # 0..1, 1 at vmin
    t_above = np.where(above, v / vmax, 0.0)   # 0..1, 1 at vmax

    for c in range(3):
        chan = np.where(below, mid_color[c] + (neg_color[c] - mid_color[c]) * t_below,
                                mid_color[c] + (pos_color[c] - mid_color[c]) * t_above)
        rgba[..., c] = np.clip(chan, 0, 255).astype(np.uint8)
    rgba[..., 3] = np.where(valid, 255, 0).astype(np.uint8)
    return rgba


def build_band_layer_pngs(bands_native, valid_native):
    """Builds PNG overlays (as base64) for the raw bands / spectral
    indices, at native 10m resolution — for the optional map layers the
    user can toggle in the layer control, separate from the classification
    result overlay. `bands_native` is an (h, w, n_bands) array in the
    same band order as FEATURES."""
    idx = {name: i for i, name in enumerate(FEATURES)}
    layers = {}

    # True color composite (R=B4, G=B3, B=B2), simple 0-0.3 stretch.
    r = np.clip(bands_native[..., idx['B4']] / 0.3, 0, 1)
    g = np.clip(bands_native[..., idx['B3']] / 0.3, 0, 1)
    b = np.clip(bands_native[..., idx['B2']] / 0.3, 0, 1)
    rgb = (np.dstack([r, g, b]) * 255).astype(np.uint8)
    alpha = np.where(valid_native, 255, 0).astype(np.uint8)
    layers['rgb'] = _to_png_base64(np.dstack([rgb, alpha]))

    # NDVI: blue (water/no vegetation) -> white -> green (dense vegetation)
    layers['ndvi'] = _to_png_base64(_colormap_diverging(
        bands_native[..., idx['NDVI']], valid_native, -1, 1,
        neg_color=(37, 99, 235), mid_color=(245, 245, 240), pos_color=(34, 139, 34)
    ))

    # NDWI: brown (land) -> white -> blue (water)
    layers['ndwi'] = _to_png_base64(_colormap_diverging(
        bands_native[..., idx['NDWI']], valid_native, -1, 1,
        neg_color=(120, 72, 20), mid_color=(245, 245, 240), pos_color=(37, 99, 235)
    ))

    # Individual raw bands, grayscale.
    for band_name, (vmin, vmax) in BAND_DISPLAY_RANGES.items():
        layers[band_name.lower()] = _to_png_base64(_stretch_band_grayscale(
            bands_native[..., idx[band_name]], valid_native, vmin, vmax
        ))

    return layers


# ===================== AUTH ROUTES =====================

@app.route('/signup', methods=['GET', 'POST'])
def signup():
    if 'user' in session:
        return redirect(url_for('index'))
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        email    = request.form.get('email', '').strip().lower()
        password = request.form.get('password', '')
        confirm  = request.form.get('confirm_password', '')
        if not username or not email or not password:
            flash('All fields are required.', 'error')
            return render_template('signup.html')
        if len(username) < 3:
            flash('Username must be at least 3 characters.', 'error')
            return render_template('signup.html')
        if len(password) < 6:
            flash('Password must be at least 6 characters.', 'error')
            return render_template('signup.html')
        if password != confirm:
            flash('Passwords do not match.', 'error')
            return render_template('signup.html')
        try:
            with get_db() as conn:
                conn.execute(
                    'INSERT INTO users (username, email, password, user_type_id, created_at) VALUES (?, ?, ?, ?, ?)',
                    (username, email, hash_password(password), 2, datetime.now().isoformat())
                )
                conn.commit()
        except sqlite3.IntegrityError as e:
            if 'email' in str(e):
                flash('An account with that email already exists.', 'error')
            else:
                flash('That username is already taken.', 'error')
            return render_template('signup.html')
        flash(f'Account created! Please sign in, {username}.', 'success')
        return redirect(url_for('login'))
    return render_template('signup.html')


@app.route('/login', methods=['GET', 'POST'])
def login():
    if 'user' in session:
        return redirect(url_for('index'))
    if request.method == 'POST':
        email    = request.form.get('email', '').strip().lower()
        password = request.form.get('password', '')
        with get_db() as conn:
            user = conn.execute(
                'SELECT * FROM users WHERE email = ?', (email,)
            ).fetchone()
        if not user or user['password'] != hash_password(password):
            flash('Invalid email or password.', 'error')
            return render_template('login.html')
        session['user'] = {'username': user['username'], 'email': email}
        flash(f'Welcome back, {user["username"]}!', 'success')
        return redirect(url_for('index'))
    return render_template('login.html')


@app.route('/logout')
def logout():
    session.pop('user', None)
    flash('You have been logged out.', 'info')
    return redirect(url_for('login'))


# ===================== MAIN APP ROUTES =====================

@app.route('/')
@login_required
def index():
    return render_template('index.html', user=session.get('user'))

@app.route('/api/stats')
@login_required
def portal_stats():
    """Counters for the portal home page, read from the database."""
    with get_db() as conn:
        users = conn.execute('SELECT COUNT(*) FROM users').fetchone()[0]
        areas = conn.execute('SELECT COUNT(*) FROM classification_result').fetchone()[0]
        ha    = conn.execute('SELECT COALESCE(SUM(coverage_ha), 0) FROM classification_result').fetchone()[0]
    return jsonify({
        'users': users,
        'areas_classified': areas,
        'seagrass_ha': round(ha or 0, 2),
        # optional: set SEAMAP_CONTACT_EMAIL to show a contact address on the Home and Support pages
        'contact_email': os.environ.get('SEAMAP_CONTACT_EMAIL') or None,
    })


@app.route('/api/model_info')
@login_required
def model_info():
    return jsonify({'model': MODEL_INFO})


def clean_scene_ids(raw):
    """Validates scene IDs coming from the browser (Sentinel-2 system:index
    values look like 20250105T022059_20250105T022053_T51PZK)."""
    if not raw or not isinstance(raw, list):
        return None
    ids = [s for s in raw if isinstance(s, str) and re.fullmatch(r'[A-Za-z0-9_\-]{10,80}', s)]
    return ids[:MAX_SCENES_SELECTED] or None


@app.route('/api/list_scenes', methods=['POST'])
@login_required
def list_scenes():
    """Lists Sentinel-2 scenes over the drawn area (newest first) with cloud
    %, date and a small true-color thumbnail, so the user can choose which
    image(s) the classification uses."""
    try:
        data      = request.get_json()
        coords    = data.get('coordinates', [])
        date_from = data.get('date_from', '2025-01-01')
        date_to   = data.get('date_to',   '2026-01-01')
        try:
            max_cloud = min(100.0, max(0.0, float(data.get('max_cloud', 20))))
        except (TypeError, ValueError):
            max_cloud = 20.0

        if not coords or len(coords) < 3:
            return jsonify({'error': 'Invalid polygon — needs at least 3 points'}), 400
        if not is_within_study_area(coords):
            return jsonify({'error': 'This area falls outside Bohol\'s coastal boundary.'}), 400

        aoi = ee.Geometry.Polygon([coords])
        matched = get_s2_collection(aoi, date_from, date_to, cloud_threshold=max_cloud)
        total = matched.size().getInfo()
        scenes = scene_cards(matched, aoi, MAX_SCENES_LISTED)
        return jsonify({'scenes': scenes, 'total': total, 'shown': len(scenes)})
    except ee.EEException as e:
        return jsonify({'error': f'Earth Engine error: {e}'}), 502
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/predict_polygon', methods=['POST'])
@login_required
def predict_polygon():
    try:
        data      = request.get_json()
        coords    = data.get('coordinates', [])
        date_from = data.get('date_from', '2025-01-01')
        date_to   = data.get('date_to',   '2026-01-01')
        scene_ids = clean_scene_ids(data.get('scene_ids'))   # None = use all matching scenes

        if not coords or len(coords) < 3:
            return jsonify({'error': 'Invalid polygon — needs at least 3 points'}), 400
        if ml_model is None:
            return jsonify({'error': 'Model not loaded'}), 500
        if not is_within_study_area(coords):
            return jsonify({
                'error': 'This area falls outside Bohol\'s coastal boundary. '
                         'Please draw an area along the Bohol coastline.'
            }), 400

        lons = [c[0] for c in coords]
        lats = [c[1] for c in coords]
        location_name = (str(data.get('location_name') or '').strip()[:80]) or 'User-drawn AOI'

        try:
            try:
                max_cloud = min(100.0, max(0.0, float(data.get('max_cloud', 20))))
            except (TypeError, ValueError):
                max_cloud = 20.0
            ee_polygon = ee.Geometry.Polygon([coords])
            pred_grid, valid_grid, n_images, bands_native, valid_native = classify_polygon_pixels(
                ee_polygon, date_from, date_to, scene_ids=scene_ids, coords=coords, max_cloud=max_cloud
            )
        except ee.EEException as e:
            return jsonify({'error': f'Earth Engine error: {e}'}), 502
        except ValueError as e:
            return jsonify({'error': str(e)}), 404

        # The images actually used, shown as cards in the Results tab
        try:
            scenes_used = scene_cards(
                get_s2_collection(ee_polygon, date_from, date_to, cloud_threshold=max_cloud, scene_ids=scene_ids),
                ee_polygon, MAX_SCENES_LISTED)
        except Exception as e:
            print('Could not list scenes used:', e)
            scenes_used = []

        overlay_b64 = build_overlay_png_base64(pred_grid, valid_grid)
        band_layers = build_band_layer_pngs(bands_native, valid_native)

        total_valid = int(valid_grid.sum())

        # After upscaling, each "pixel" in pred_grid/valid_grid represents
        # (10 / UPSCALE_FACTOR) meters per side on the ground, not the
        # native 10m Sentinel-2 pixel. Adjust the per-pixel ground area
        # (in m^2) accordingly so hectare totals stay accurate.
        pixel_side_m = 10.0 / UPSCALE_FACTOR
        pixel_area_m2 = pixel_side_m * pixel_side_m

        class_stats = {}
        for class_id, name in CLASS_NAMES.items():
            px = int(((pred_grid == class_id) & valid_grid).sum())
            pct = round(px / total_valid * 100, 2) if total_valid else 0
            ha = round(px * pixel_area_m2 / 10000, 4)
            class_stats[name.lower()] = {'pixels': px, 'pct': pct, 'area_ha': ha}

        # Seagrass is the headline metric for this system
        seagrass_px  = class_stats['seagrass']['pixels']
        cov_pct      = class_stats['seagrass']['pct']
        seagrass_ha  = class_stats['seagrass']['area_ha']
        total_area_ha = polygon_area_ha(lons, lats)

        # ---------- Persist AOI / coordinates / classification result / report ----------
        now = datetime.now().isoformat()
        polygon_geojson = json.dumps({'type': 'Polygon', 'coordinates': [coords]})
        centroid_lat = sum(lats) / len(lats)
        centroid_lon = sum(lons) / len(lons)

        with get_db() as conn:
            cur = conn.execute(
                'INSERT INTO coordinates (latitude, longitude, area_sqm, geom, epsg_code, created_at) '
                'VALUES (?, ?, ?, ?, ?, ?)',
                (centroid_lat, centroid_lon, total_area_ha * 10000, polygon_geojson, 4326, now)
            )
            coordinates_id = cur.lastrowid

            user_row = conn.execute(
                'SELECT id FROM users WHERE email = ?', (session['user']['email'],)
            ).fetchone()

            cur = conn.execute(
                'INSERT INTO area_of_interest (user_id, coordinates_id, date_from, date_to, location_name, created_at) '
                'VALUES (?, ?, ?, ?, ?, ?)',
                (user_row['id'], coordinates_id, date_from, date_to, location_name, now)
            )
            aoi_id = cur.lastrowid

            cur = conn.execute(
                'INSERT INTO classification_result (aoi_id, coverage_ha, model_used, created_at) '
                'VALUES (?, ?, ?, ?)',
                (aoi_id, seagrass_ha, MODEL_INFO['label'], now)
            )
            result_id = cur.lastrowid

            conn.execute(
                'INSERT INTO report (result_id, generated_at, map_output, file_path, created_at) '
                'VALUES (?, ?, ?, ?, ?)',
                (result_id, now, 'inline_base64', None, now)
            )
            conn.commit()
        # ---------- End persistence block ----------

        # Keep the classified grid + metadata so the map can be exported and reports
        # (single or two-date comparison) can be generated later, for exactly this result.
        try:
            try:
                scenes_all = scene_table(get_s2_collection(ee_polygon, date_from, date_to,
                                                           cloud_threshold=max_cloud, scene_ids=scene_ids))
            except Exception as e:
                print('Could not list all scenes for the report:', e)
                scenes_all = scenes_used
            run_meta = {
                'user_email': session['user']['email'], 'aoi_id': aoi_id, 'location_name': location_name,
                'coordinates': coords, 'bounds': [min(lons), min(lats), max(lons), max(lats)],
                'centroid': [centroid_lon, centroid_lat], 'total_area_ha': total_area_ha,
                'date_from': date_from, 'date_to': date_to, 'max_cloud': max_cloud,
                'scenes_selected': bool(scene_ids), 'model_label': MODEL_INFO['label'],
                'n_scenes': n_images, 'scenes': scenes_all, 'pixel_size_m': pixel_side_m,
                'output_style': OUTPUT_STYLE, 'created': now,
            }
            npz_path = reporting.save_run(result_id, pred_grid, valid_grid, run_meta)
            with get_db() as conn:
                conn.execute('UPDATE report SET map_output = ?, file_path = ? WHERE result_id = ?',
                             ('run_files', os.path.relpath(npz_path, DATA_DIR), result_id))
                conn.commit()
        except Exception as e:
            print('Could not store run files (export/report will be unavailable for this run):', e)

        coords_js = json.dumps(coords)

        gee_script = f"""// ============================================
// SEAGRASS MAPPING SYSTEM — GEE Export Script
// Generated: {datetime.now().strftime('%B %d, %Y %I:%M %p')}
// Matches the preprocessing used to train the deployed model.
// ============================================
var studyArea = ee.Geometry.Polygon({coords_js});
Map.centerObject(studyArea, 13);

var s2 = ee.ImageCollection('COPERNICUS/S2_SR_HARMONIZED')
  .filterBounds(studyArea)
  .filterDate('{date_from}', '{date_to}')
  .filter(ee.Filter.lt('CLOUDY_PIXEL_PERCENTAGE', {max_cloud:g}));

function maskS2clouds(image) {{
  var scl = image.select('SCL');
  var mask = scl.eq(4).or(scl.eq(5)).or(scl.eq(6)).or(scl.eq(7)).or(scl.eq(11));
  return image.updateMask(mask);
}}

var composite = s2.map(maskS2clouds).median().clip(studyArea);

var bands = composite.select(['B2','B3','B4','B5','B6','B7','B8','B11','B12']).multiply(0.0001);
var ndvi = bands.normalizedDifference(['B8','B4']).rename('NDVI');
var ndwi = bands.normalizedDifference(['B3','B8']).rename('NDWI');

// Lyzenga depth-invariant index bands (coefficients calibrated on "sand" points)
var dii23 = bands.select('B2').log().subtract(bands.select('B3').log().multiply({DII_23_KIKJ})).rename('DII_23');
var dii24 = bands.select('B2').log().subtract(bands.select('B4').log().multiply({DII_24_KIKJ})).rename('DII_24');

var stacked = bands.addBands(ndvi).addBands(ndwi).addBands(dii23).addBands(dii24).toFloat();

Map.addLayer(bands, {{bands:['B4','B3','B2'], min:0, max:0.3}}, 'RGB');
Map.addLayer(ndvi, {{min:-1, max:1, palette:['blue','white','green']}}, 'NDVI');

Export.image.toDrive({{
  image: stacked,
  description: 'seagrass_studyarea_export',
  folder: 'SeagrassMapping',
  region: studyArea,
  scale: 10,
  maxPixels: 1e13,
  fileFormat: 'GeoTIFF'
}});"""

        return jsonify({
            'run_id': result_id,
            'model': {'label': MODEL_INFO['label']},
            'output_style': OUTPUT_STYLE,
            'summary': {
                'total_points':    total_valid,
                'seagrass_points': seagrass_px,
                'coverage_pct':    cov_pct,
                'total_area_ha':   total_area_ha,
                'coverage_ha':     seagrass_ha,
                'classes':         class_stats,   # {'land':{...}, 'sand':{...}, 'seagrass':{...}, 'water':{...}}
                'image_count':     n_images,
                'date_from':       date_from,
                'date_to':         date_to,
                'timestamp':       datetime.now().strftime('%B %d, %Y  %I:%M %p'),
                'gee_script':      gee_script,
            },
            'scenes_used': scenes_used,
            'overlay': overlay_b64,
            'band_layers': band_layers,
            'band_layer_labels': BAND_LABELS,
            'bounds':  [[min(lats), min(lons)], [max(lats), max(lons)]]
        })

    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ===================== EXPORT & REPORT ROUTES =====================

def _owned_run(run_id):
    return reporting.load_run(run_id, session['user']['email'])


@app.route('/api/runs')
@login_required
def list_runs():
    """The signed-in user's saved runs. With ?same_aoi_as=<run_id> only runs over the identical
    drawn area are returned (the candidates for a two-date comparison)."""
    same_as = request.args.get('same_aoi_as', type=int)
    with get_db() as conn:
        rows = conn.execute(
            'SELECT r.result_id, r.coverage_ha, r.model_used, r.created_at, a.date_from, a.date_to, '
            'a.location_name, c.geom FROM classification_result r '
            'JOIN area_of_interest a ON a.aoi_id = r.aoi_id '
            'JOIN coordinates c ON c.coordinates_id = a.coordinates_id '
            'JOIN users u ON u.id = a.user_id WHERE u.email = ? ORDER BY r.result_id DESC LIMIT 200',
            (session['user']['email'],)).fetchall()
    geom_ref = next((r['geom'] for r in rows if r['result_id'] == same_as), None) if same_as else None
    out = []
    for r in rows:
        if not os.path.exists(reporting._paths(r['result_id'])[1]):
            continue                                   # older run saved before exports existed
        if same_as and (r['result_id'] == same_as or r['geom'] != geom_ref):
            continue
        out.append({'run_id': r['result_id'], 'date_from': r['date_from'], 'date_to': r['date_to'],
                    'seagrass_ha': round(r['coverage_ha'] or 0, 2), 'created': r['created_at'][:16].replace('T', ' ')})
    return jsonify({'runs': out})


@app.route('/api/export_map/<int:run_id>')
@login_required
def export_map(run_id):
    """Download the classified map of the drawn AOI.
    ?format=png (cartographic map) | shp (shapefile .zip) | geojson (AOI polygon) | csv (class stats) | zip (all of them)"""
    run = _owned_run(run_id)
    if not run:
        return jsonify({'error': 'Run not found. Re-run the classification to enable exports.'}), 404
    fmt = request.args.get('format', 'zip').lower()
    stem = reporting._stem(run)
    with _render_lock:
        if fmt == 'png':
            data, mime, name = reporting.map_png(run), 'image/png', f'{stem}_map.png'
        elif fmt in ('shp', 'shapefile'):
            data, mime, name = reporting.shapefile_zip(run), 'application/zip', f'{stem}_classification_shapefile.zip'
        elif fmt == 'geojson':
            data, mime, name = reporting.aoi_geojson(run).encode('utf-8'), 'application/geo+json', f'{stem}_aoi.geojson'
        elif fmt == 'csv':
            data, mime, name = reporting.stats_csv(run).encode('utf-8'), 'text/csv', f'{stem}_class_stats.csv'
        elif fmt == 'zip':
            data, mime, name = reporting.map_package_zip(run), 'application/zip', f'{stem}_map_package.zip'
        else:
            return jsonify({'error': 'Unknown format'}), 400
    return send_file(io.BytesIO(data), mimetype=mime, as_attachment=True, download_name=name)


DOCX_MIME = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'


@app.route('/api/report/<int:run_id>')
@login_required
def report_single(run_id):
    run = _owned_run(run_id)
    if not run:
        return jsonify({'error': 'Run not found. Re-run the classification to enable reports.'}), 404
    with _render_lock:
        data = reporting.single_report_docx(run)
    return send_file(io.BytesIO(data), mimetype=DOCX_MIME, as_attachment=True,
                     download_name=f'{reporting._stem(run)}_report.docx')


@app.route('/api/report_compare')
@login_required
def report_compare():
    """Two-date comparison report for two runs over the same drawn area: ?a=<run_id>&b=<run_id>"""
    a, b = _owned_run(request.args.get('a', type=int) or -1), _owned_run(request.args.get('b', type=int) or -1)
    if not a or not b:
        return jsonify({'error': 'One of the runs was not found.'}), 404
    if not reporting.same_grid(a, b):
        return jsonify({'error': 'The two runs cover different areas. Re-run both for the same drawn area.'}), 400
    if a['meta']['date_from'] > b['meta']['date_from']:      # put the earlier date range first
        a, b = b, a
    with _render_lock:
        data = reporting.comparison_report_docx(a, b)
    return send_file(io.BytesIO(data), mimetype=DOCX_MIME, as_attachment=True,
                     download_name=f"SeaMap_compare_run{a['id']}_vs_run{b['id']}.docx")


def seed_demo_user():
    """Optional shared login for demos: set DEMO_EMAIL and DEMO_PASSWORD (and DEMO_USERNAME).
    Needed on hosts with an ephemeral filesystem, where the database resets on every restart."""
    email, pw = os.environ.get('DEMO_EMAIL', '').strip().lower(), os.environ.get('DEMO_PASSWORD', '')
    if not email or not pw:
        return
    with get_db() as conn:
        if not conn.execute('SELECT 1 FROM users WHERE email = ?', (email,)).fetchone():
            conn.execute('INSERT INTO users (username, email, password, user_type_id, created_at) VALUES (?, ?, ?, ?, ?)',
                         (os.environ.get('DEMO_USERNAME', 'demo'), email, hash_password(pw), 2, datetime.now().isoformat()))
            conn.commit()
            print('Demo user created:', email)


init_db()            # runs under gunicorn too, not only `python app.py`
seed_demo_user()

if __name__ == '__main__':
    app.run(debug=os.environ.get('FLASK_DEBUG') == '1', port=int(os.environ.get('PORT', 5000)))