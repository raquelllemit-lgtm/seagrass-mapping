# Seagrass Mapping System (Flask, pixel-based)

This keeps the login/signup flow, map UI, model selector, and GEE-script
export from your original design, but fixes the core prediction pipeline so
it matches the actual trained models and classifies every pixel in the
drawn area (not a random sample of points).

## What changed from the uploaded version

1. **Features**: now uses all 11 features the models were actually trained
   on (`B2,B3,B4,B5,B6,B7,B8,B11,B12,NDVI,NDWI`), not just 9 raw bands.
2. **Scaling**: all three models (RF, SVM, XGBoost) now go through the same
   `StandardScaler` used during training — previously only SVM was scaled.
3. **Reflectance**: bands are rescaled to 0–1 surface reflectance
   (`multiply(0.0001)`) to match `cleaned_seagrass.csv`, instead of being
   left as raw digital numbers.
4. **Cloud masking**: switched from the QA60 bitmask to the SCL
   (Scene Classification Layer) approach used in preprocessing and
   described in the Methodology chapter, so the manuscript and the
   deployed system are consistent.
5. **Prediction unit**: switched from sampling ~4,000 random points to
   classifying **every 10m pixel** in the drawn polygon (via
   `geemap.ee_to_numpy`), returned as a PNG image overlay instead of
   point markers. `index.html` was updated accordingly (`plotOverlay()`
   replaces `plotPoints()`).
6. **Model**: multi-class classifier (`models/multiclass_model.pkl`) that
   predicts one of **4 classes per pixel**: Land, Sand, Seagrass, Water —
   matching the LabelEncoder's alphabetical ordering (0=land, 1=sand,
   2=seagrass, 3=water) from `model_training.ipynb`.
7. **Output colors**: the overlay now uses **4 colors**, one per class —
   green (seagrass), brown (land), tan (sand), blue (water). Every 10m
   pixel in the drawn area gets one of these four colors (no sampling
   gaps).
8. **IMPORTANT**: update `MODEL_INFO` in `app.py` with your actual
   macro-averaged accuracy/AUC from the model comparison cell once you've
   picked your final model — it currently has placeholder values.

## v4 additions: map export + automatic reports

After each **Classify** run the Results tab now offers:

| Button | File | What it is |
|---|---|---|
| Map (PNG) | `*_map.png` | Cartographic map of the drawn AOI: legend with ha/% per class, scale bar, north arrow, lat/lon grid |
| Shapefile (.zip) | `*_classification_shapefile.zip` | Polygon shapefile (WGS84 / EPSG:4326): one polygon per connected patch of Land / Sand / Seagrass / Water. Fields `CLASS_ID`, `CLASS`, `PIXELS`, `AREA_HA`. Polygons follow the pixel edges, so summed `AREA_HA` equals the report. Unzip, then open the `.shp` in QGIS/ArcGIS |
| AOI (GeoJSON) | `*_aoi.geojson` | The polygon the user drew |
| Stats (CSV) | `*_class_stats.csv` | Pixels, hectares and % per class |
| Download everything | `*_map_package.zip` | All of the above |
| Generate report (.docx) | `*_report.docx` | Auto-written report: map, class table, patch statistics, images used, limitations, processing summary |
| Comparison report (.docx) | `SeaMap_compare_*.docx` | Two date ranges over the **same drawn area**: side-by-side maps, change map, stable/gain/loss by west/central/east zone, what gain/loss pixels were before, scene-count/season comparability notes |

To make a comparison: classify the area for one date range, then change the dates **without redrawing the area**,
classify again, and pick the earlier run in "Compare with another date range".

Every run is saved in `runs/` (compressed grid + metadata, tied to the user who made it). Runs made before
this version have no saved grid, so exports/reports are only available for new runs.

Also fixed in v4: the **Max cloud %** box was only used when listing images and was ignored by Classify (it always used 20%);
the AOI name is no longer hard-coded to "Cogtong Bay AOI"; `scipy` was imported but missing from requirements.

## 1. Files needed

```
seagrass_system/
├── app.py
├── requirements.txt
├── seagrass.db                              (your existing user accounts)
├── seagrass-mapping-486201-06450d28f30b.json (your GEE service account key — add this yourself)
├── models/
│   ├── multiclass_model.pkl
│   └── scaler.pkl
└── templates/
    ├── login.html
    ├── signup.html
    └── index.html
```

## 2. Install dependencies

```bash
pip install -r requirements.txt
```

## 3. Add your Google Earth Engine service account key

`app.py` is already pre-configured with your service account and project:
```python
GEE_SERVICE_ACCOUNT = 'seagrass-gee@seagrass-mapping-486201.iam.gserviceaccount.com'
GEE_KEY_FILE = 'seagrass-mapping-486201-06450d28f30b.json'
GEE_PROJECT_ID = 'seagrass-mapping-486201'
```
You just need to place your **`seagrass-mapping-486201-06450d28f30b.json`** key
file directly in this folder, next to `app.py`. Do not commit this file to a
public GitHub repo or share it — it grants access to your GEE project.

## 4. Run the app

```bash
python app.py
```

Visit `http://localhost:5000`, sign in with an existing account (or sign up),
draw an area, pick a model, and click **Classify Seagrass**.

## Notes

- **AOI size**: pixel-by-pixel extraction downloads the full grid for the
  drawn area in one request — keep areas to a few km across for fast,
  reliable results.
- **Password hashing**: `seagrass.db` uses unsalted SHA-256 for passwords,
  matching your existing accounts. This is fine for a thesis-scope local
  demo; note it as a limitation if asked, and consider
  `werkzeug.security.generate_password_hash` for anything beyond that.
- **Model accuracy/AUC shown in the UI** are the fixed test-set values from
  Table 2.1, not recomputed live on each request.