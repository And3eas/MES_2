#!/usr/bin/env python3
"""
Speed Chart Combiner v9.0
- EasyOCR Tick-Read
- Tick-Plausibilisierung
- Zeit<->X Mapping via Anchors
- Workday-Zuordnung über Überlappung (05:00-05:00)
- Durchgehendes 24h Chart (05:00 bis 05:00)
- Lücken-Füller: vor Platzhalter wird nach anderem Chart gesucht
- Chart-Area-Erkennung: Plotbereich per Y-Achsen-Labels ermittelt
- Höhen-Normalisierung: alle Pieces auf gleiche Plotfläche resizet
- TEST_MODE

ESC:
- ESC drücken um sauber abzubrechen (Windows Konsole)
"""

# =============================================================================
# KONFIG
# =============================================================================

# Pfad zum Ordner mit den Speed Chart Bildern
INPUT_FOLDER = r"C:\Users\AndreasMa\OneDrive - Ontex\Documents\Desktop\Automate\MES\Daten"

# Optional: Eigener Ausgabeordner (None = automatischer Unterordner)
OUTPUT_FOLDER = r"C:\Users\AndreasMa\OneDrive - Ontex\Documents\Desktop\Automate\MES\Daten\cobined"

# TEST
TEST_MODE = True
TEST_MACHINE = "GPW004"
TEST_WORKDAY = "2026-02-02"   # YYYY-MM-DD

# EasyOCR
EASYOCR_LANGS = ["en"]
USE_GPU = False

# Tick-Plausibilität
MAX_STEP_HOURS = 2.5
MIN_TICKS_AFTER_FILTER = 8

# Extrapolation zu Rändern (damit frühe Zeiten nicht verloren gehen)
MAX_EDGE_EXTRAP_HOURS = 8.0       # maximal erlaubte Extrapolation (links / rechts)
MIN_PX_PER_HOUR = 30.0            # falls OCR Mist -> nicht unter diesen Wert fallen
MAX_PX_PER_HOUR = 400.0           # falls OCR Mist -> nicht drüber

# Fallback wenn OCR-Ticks nicht zuverlässig sind.
# Wichtig: MES-SpeedCharts zeigen i.d.R. deutlich mehr als 1 Stunde Historie.
# Der alte 1h-Fallback führte dazu, dass der Chart "erst ab ~06:xx" anfing,
# obwohl links im Bild noch frühere Zeiten sichtbar sind.
# WICHTIG: Ein fixer Wert kann die linke Seite "verschieben", wenn das echte
# Chart-Fenster eher ~24-26h beträgt. Daher: Default moderat + dynamische
# Schätzung aus den erkannten Tick-Abständen (falls möglich).
FALLBACK_CHART_HOURS = 26.0        # Default (falls keine Tick-Schätzung möglich)

# Output-Fenster auf verfügbare Daten begrenzen (reduziert graue Platzhalter am Ende).
TRIM_WORKDAY_END_TO_DATA = True

# =============================================================================

import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from collections import defaultdict

import numpy as np
from PIL import Image, ImageDraw, ImageOps

import easyocr

# ESC handling (Windows)
try:
    import msvcrt
    MSVCRT_OK = True
except Exception:
    MSVCRT_OK = False

_ABORT = False


def check_abort():
    global _ABORT
    if _ABORT:
        return True
    if not MSVCRT_OK:
        return False
    while msvcrt.kbhit():
        ch = msvcrt.getch()
        if ch == b"\x1b":  # ESC
            _ABORT = True
            print("\n⛔ ESC erkannt -> Abbruch angefordert. Stoppe nach aktuellem Schritt...\n")
            return True
    return False


def raise_if_abort():
    if check_abort():
        raise KeyboardInterrupt("ESC-Abbruch")


class Tee:
    def __init__(self, *files):
        self.files = files
    def write(self, data):
        for f in self.files:
            f.write(data); f.flush()
    def flush(self):
        for f in self.files:
            f.flush()


def parse_filename(filename: str):
    pattern = r'(.+)_SpeedChart_(\d{8})_(\d{6})\.png$'
    m = re.match(pattern, filename)
    if not m:
        return None
    machine = m.group(1)
    dt = datetime.strptime(f"{m.group(2)}{m.group(3)}", "%Y%m%d%H%M%S")
    return {"machine": machine, "datetime": dt, "filename": filename}


def analyze_time_axis(img: Image.Image):
    width, height = img.size
    chart_start_x = 60
    chart_end_x = width - 20
    chart_width = chart_end_x - chart_start_x
    return {
        "width": width, "height": height,
        "chart_start_x": chart_start_x,
        "chart_end_x": chart_end_x,
        "chart_width": chart_width
    }


def detect_chart_area(img: Image.Image):
    """
    Erkennt den Plotbereich (top_y, bottom_y) anhand der Y-Achsen-Zahlenlabels.
    Gibt auch die erkannte Skala (max Speed) zurück.
    
    Methode:
      - Scanne x=35..85 auf dunkle Textpixel -> Cluster = Kandidat-Labels
      - Finde die LÄNGSTE Kette von Candidates mit gleichmäßigem Spacing
        (filtert automatisch Toolbar-Elemente heraus)
      - 4 Labels -> Skala 0-800, 5 Labels -> Skala 0-1000
      - top_y / bottom_y aus Spacing ableiten
    """
    arr = np.array(img)
    h, w = arr.shape[:2]

    # Scan x=35..85 auf dunkle Pixel (Text)
    scan = arr[:, 35:85, :]
    dark = (scan.mean(axis=2) < 120)
    dark_per_row = dark.sum(axis=1)

    # Cluster finden
    clusters = []
    in_c = False
    start = 0
    for i in range(h):
        if dark_per_row[i] >= 3:
            if not in_c:
                start = i
                in_c = True
        else:
            if in_c:
                clusters.append((start, i - 1))
                in_c = False
    if in_c:
        clusters.append((start, h - 1))

    # Merge: Cluster die <= 4px Abstand haben zusammenfassen
    merged = []
    for c in clusters:
        if merged and c[0] - merged[-1][1] <= 4:
            merged[-1] = (merged[-1][0], c[1])
        else:
            merged.append([c[0], c[1]])

    # Filtere: Mindest-Höhe 5px und Mindest-Dunkelheit 20 dark-Pixel
    candidates = []
    for m in merged:
        height_px = m[1] - m[0] + 1
        n_dark = (arr[m[0]:m[1]+1, 35:85, :].mean(axis=2) < 120).sum()
        if height_px >= 5 and n_dark >= 20:
            candidates.append((m[0] + m[1]) // 2)

    # Finde die GROSSE Gruppe gleichmäßig verteilter Labels via Kettensuche.
    # Teste alle möglichen Spacings aus den Paarweisen-Differenzen.
    # Für jedes Spacing: finde die längste Kette mit konsistentem Abstand.
    best_chain = []
    if len(candidates) >= 4:
        all_diffs = set()
        for i in range(len(candidates)):
            for j in range(i + 1, len(candidates)):
                d = candidates[j] - candidates[i]
                if 50 < d < 300:  # plausibles Spacing für Y-Achsen-Labels
                    all_diffs.add(d)

        for spacing_candidate in all_diffs:
            tol = int(spacing_candidate * 0.15)
            for start_idx in range(len(candidates)):
                chain = [candidates[start_idx]]
                for next_idx in range(start_idx + 1, len(candidates)):
                    expected = chain[-1] + spacing_candidate
                    if abs(candidates[next_idx] - expected) <= tol:
                        chain.append(candidates[next_idx])
                if len(chain) > len(best_chain):
                    best_chain = chain

    label_centers = best_chain

    if len(label_centers) >= 4:
        spacing = int(np.median([label_centers[i+1] - label_centers[i]
                                  for i in range(len(label_centers)-1)]))
        n_labels = len(label_centers)
        top_label_y = label_centers[0]
        bottom_label_y = label_centers[-1]

        # 0-Baseline ist ein Spacing unterhalb des untersten Labels
        baseline_y = bottom_label_y + spacing

        # Skala: n_labels Labels -> max = n_labels * 200
        scale_max = n_labels * 200

        # Plotbereich: ein Spacing über das höchste Label bis Baseline + Margin
        margin = 8
        top_y = top_label_y - spacing - margin
        bottom_y = baseline_y + margin

        top_y = max(top_y, 0)
        bottom_y = min(bottom_y, h - 1)

        return {
            "top_y": top_y,
            "bottom_y": bottom_y,
            "plot_height": bottom_y - top_y,
            "scale_max": scale_max,
            "baseline_y": baseline_y,
            "label_centers": label_centers,
            "spacing": spacing,
        }

    # Fallback: verwende pauschale Schätzung
    return {
        "top_y": 180,
        "bottom_y": h - 100,
        "plot_height": h - 280,
        "scale_max": 1000,
        "baseline_y": h - 100,
        "label_centers": [],
        "spacing": 0,
    }


def make_placeholder(width, height, bg=(230, 230, 230), line=(160, 160, 160), step=12, thickness=2):
    width = max(int(width), 5)
    height = max(int(height), 5)
    im = Image.new("RGB", (width, height), bg)
    d = ImageDraw.Draw(im)
    for x in range(-height, width, step):
        d.line([(x, height), (x + height, 0)], fill=line, width=thickness)
    return im


# -----------------------------------------------------------------------------
# OCR
# -----------------------------------------------------------------------------

_RE_TIME = re.compile(r"(\d{1,2})\s*[:\.]\s*(\d{2})")
_reader = None

def get_reader():
    global _reader
    if _reader is None:
        _reader = easyocr.Reader(EASYOCR_LANGS, gpu=USE_GPU)
    return _reader


def _ocr_times_from_bottom_axis(img: Image.Image, info: dict):
    raise_if_abort()

    w, h = img.size
    y_top = int(h * 0.84)
    y_bot = int(h * 0.985)
    x1 = info["chart_start_x"]
    x2 = info["chart_end_x"]

    crop = img.crop((x1, y_top, x2, y_bot))
    g = ImageOps.grayscale(crop)
    g = ImageOps.autocontrast(g)
    inv = ImageOps.invert(g)

    arr = np.array(inv)
    thr = np.percentile(arr, 75)
    bw = (arr > thr).astype(np.uint8) * 255
    bw_img = Image.fromarray(bw)

    results = get_reader().readtext(np.array(bw_img), detail=1, paragraph=False)

    ticks = []
    for bbox, text, conf in results:
        m = _RE_TIME.search(text)
        if not m:
            continue
        hh = int(m.group(1)); mm = int(m.group(2))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            continue
        xs = [p[0] for p in bbox]
        x_center = int(sum(xs) / len(xs))
        ticks.append((x1 + x_center, f"{hh:02d}:{mm:02d}", float(conf)))

    # gleiche Zeit zusammenfassen: median x, max conf
    by_time = {}
    for x, t, c in ticks:
        by_time.setdefault(t, []).append((x, c))

    out = []
    for t, xs in by_time.items():
        out.append((int(np.median([p[0] for p in xs])), t, max(p[1] for p in xs)))
    out.sort(key=lambda p: p[0])
    return out


def _label_to_dt_near(end_dt: datetime, label: str):
    hh, mm = map(int, label.split(":"))
    cand = end_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if cand > end_dt + timedelta(minutes=5):
        cand -= timedelta(days=1)
    return cand


def _unwrap_ticks_to_datetimes(end_dt: datetime, ticks_x_label_conf):
    """
    ticks_x_label_conf: [(x, "HH:MM", conf)] sortiert nach x (links->rechts)
    Ergebnis: [(dt, x, conf)] mit dt monoton steigend (links->rechts)
    """
    ticks = sorted(ticks_x_label_conf, key=lambda p: p[0])

    # Referenz: von rechts nach links den Tick wählen, der <= end_dt liegt
    ref = None
    for x, lab, conf in reversed(ticks):
        cand = _label_to_dt_near(end_dt, lab)
        if cand <= end_dt + timedelta(minutes=1):
            ref = (cand, x, conf)
            break
    if ref is None:
        x, lab, conf = ticks[-1]
        ref = (_label_to_dt_near(end_dt, lab), x, conf)

    ref_dt, ref_x, _ = ref

    # links inkl ref: rückwärts monoton
    left_part = []
    prev_dt = ref_dt
    for x, lab, conf in reversed(ticks):
        if x > ref_x:
            continue
        cand = prev_dt.replace(hour=int(lab[:2]), minute=int(lab[3:]), second=0, microsecond=0)
        if cand > prev_dt + timedelta(minutes=1):
            cand -= timedelta(days=1)
        if cand > prev_dt:
            cand -= timedelta(days=1)
        left_part.append((cand, x, conf))
        prev_dt = cand
    left_part.sort(key=lambda p: p[1])  # nach x

    # rechts vom ref_x: vorwärts monoton
    right_part = []
    prev_dt = ref_dt
    for x, lab, conf in ticks:
        if x <= ref_x:
            continue
        hh, mm = map(int, lab.split(":"))
        cand = prev_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if cand < prev_dt - timedelta(minutes=1):
            cand += timedelta(days=1)
        right_part.append((cand, x, conf))
        prev_dt = cand

    combined = left_part + right_part
    combined.sort(key=lambda p: p[1])
    return combined


def _filter_tick_outliers(dt_x_conf):
    """
    Entfernt OCR-Ausreißer: große Zeitsprünge zwischen benachbarten Ticks.
    """
    ticks = dt_x_conf[:]
    if len(ticks) < 3:
        return ticks

    def step_hours(a, b):
        return abs((b[0] - a[0]).total_seconds()) / 3600.0

    changed = True
    while changed and len(ticks) >= 3:
        changed = False
        worst_i = None
        worst = 0.0
        for i in range(len(ticks) - 1):
            s = step_hours(ticks[i], ticks[i + 1])
            if s > worst:
                worst = s
                worst_i = i
        if worst_i is None or worst <= MAX_STEP_HOURS:
            break

        a = ticks[worst_i]
        b = ticks[worst_i + 1]
        remove_idx = worst_i if a[2] <= b[2] else (worst_i + 1)
        del ticks[remove_idx]
        changed = True

    return ticks


def _estimate_px_per_hour(dt_x_conf):
    """
    Robust: Median aus benachbarten Tick-Abständen.
    """
    if len(dt_x_conf) < 2:
        return None

    vals = []
    for (t1, x1, _), (t2, x2, _) in zip(dt_x_conf, dt_x_conf[1:]):
        dh = (t2 - t1).total_seconds() / 3600.0
        dx = (x2 - x1)
        if dh > 0.2 and dx > 5:
            vals.append(dx / dh)

    if not vals:
        return None

    pxph = float(np.median(vals))
    pxph = max(MIN_PX_PER_HOUR, min(MAX_PX_PER_HOUR, pxph))
    return pxph


def _fallback_edge_anchors(info: dict, end_dt: datetime, dt_x_conf_candidate=None):
    """
    Robust-Fallback für Zeit<->X Mapping.

    Problem vorher:
      - harter 1h-Fallback -> Chart startete "viel zu spät".
      - zu großer fixer Wert -> linke Seite "geht verloren" (05:00 wird zu weit rechts gemappt).

    Lösung:
      - wenn wir mind. 2 Ticks haben: px/h aus Tick-Abständen schätzen -> daraus Chart-Dauer ableiten
      - sonst: moderater Default FALLBACK_CHART_HOURS

    Ergebnis:
      - rechter Rand bleibt end_dt
      - linker Rand wird plausibel gesetzt, sodass 05:00 & Frühschicht korrekt im Bild landen.
    """
    chart_width = float(info["chart_width"])

    pxph = None
    if dt_x_conf_candidate is not None and len(dt_x_conf_candidate) >= 2:
        try:
            pxph = _estimate_px_per_hour(dt_x_conf_candidate)
        except Exception:
            pxph = None

    if pxph is None or pxph <= 0:
        duration_h = float(FALLBACK_CHART_HOURS)
    else:
        duration_h = chart_width / float(pxph)
        # harte Plausibilitätsgrenzen (MES-SpeedCharts typischerweise ~24-30h)
        duration_h = max(18.0, min(40.0, duration_h))

    return [
        (end_dt - timedelta(hours=duration_h), info["chart_start_x"]),
        (end_dt, info["chart_end_x"]),
    ]


_chart_meta_cache = {}

def _build_meta_for_chart(img_data: dict):
    raise_if_abort()

    path = str(img_data["path"])
    if path in _chart_meta_cache:
        return _chart_meta_cache[path]

    img = Image.open(img_data["path"])
    info = analyze_time_axis(img)
    end_dt = img_data["datetime"]

    raw_ticks = _ocr_times_from_bottom_axis(img, info)

    # fallback: wenn OCR (fast) nix taugt
    # -> versuche trotzdem die Skalierung aus wenigen Ticks zu schätzen, damit die linke Seite nicht verloren geht.
    if len(raw_ticks) < MIN_TICKS_AFTER_FILTER:
        cand = None
        if len(raw_ticks) >= 2:
            try:
                cand = _unwrap_ticks_to_datetimes(end_dt, raw_ticks)
            except Exception:
                cand = None

        meta = {
            "mode": "lowticks_fallback",
            "ticks_raw": raw_ticks,
            "ticks_used": [],
            "anchors": _fallback_edge_anchors(info, end_dt, cand),
        }
        _chart_meta_cache[path] = meta
        return meta

    dt_x_conf = _unwrap_ticks_to_datetimes(end_dt, raw_ticks)
    dt_x_conf_f = _filter_tick_outliers(dt_x_conf)

    if len(dt_x_conf_f) < MIN_TICKS_AFTER_FILTER:
        # Wir haben Ticks, aber nach Filter zu wenig. Trotzdem: px/h aus den verbleibenden (oder notfalls
        # unfiltrierten) Ticks schätzen, um die Chart-Dauer plausibel zu bekommen.
        if len(dt_x_conf_f) >= 2:
            cand = dt_x_conf_f
        elif len(dt_x_conf) >= 2:
            cand = dt_x_conf
        else:
            cand = None

        meta = {
            "mode": "filteredtooMuch_fallback",
            "ticks_raw": raw_ticks,
            "ticks_used": dt_x_conf_f,
            "anchors": _fallback_edge_anchors(info, end_dt, cand),
        }
        _chart_meta_cache[path] = meta
        return meta

    # Basis-Anker: alle validen Ticks
    anchors = [(dt, x) for dt, x, _ in dt_x_conf_f]
    anchors.sort(key=lambda p: p[0])

    # ---- NEU: Extrapolation zu chart_start_x / chart_end_x ----
    pxph = _estimate_px_per_hour(dt_x_conf_f)

    # links extrapolieren
    first_dt, first_x, _ = dt_x_conf_f[0]
    if pxph is not None and first_x > info["chart_start_x"] + 10:
        dx = first_x - info["chart_start_x"]
        dh = dx / pxph
        dh = min(dh, MAX_EDGE_EXTRAP_HOURS)
        left_dt = first_dt - timedelta(hours=dh)
        anchors.append((left_dt, info["chart_start_x"]))

    # rechts extrapolieren
    last_dt, last_x, _ = dt_x_conf_f[-1]
    if pxph is not None and last_x < info["chart_end_x"] - 10:
        dx = info["chart_end_x"] - last_x
        dh = dx / pxph
        dh = min(dh, MAX_EDGE_EXTRAP_HOURS)
        right_dt = last_dt + timedelta(hours=dh)
        anchors.append((right_dt, info["chart_end_x"]))

    anchors.sort(key=lambda p: p[0])

    meta = {
        "mode": "easyocr_ticks_extrap_edges",
        "ticks_raw": raw_ticks,
        "ticks_used": dt_x_conf_f,
        "anchors": anchors,
    }
    _chart_meta_cache[path] = meta
    return meta


def chart_time_window(img_data: dict):
    meta = _build_meta_for_chart(img_data)
    anchors = meta["anchors"]
    return anchors[0][0], anchors[-1][0]


def datetime_to_x(img_data: dict, target_dt: datetime):
    meta = _build_meta_for_chart(img_data)
    anchors = meta["anchors"]
    anchors = sorted(anchors, key=lambda p: p[0])

    # clamp
    if target_dt <= anchors[0][0]:
        return int(anchors[0][1])
    if target_dt >= anchors[-1][0]:
        return int(anchors[-1][1])

    for (t1, x1), (t2, x2) in zip(anchors, anchors[1:]):
        if t1 <= target_dt <= t2:
            span = (t2 - t1).total_seconds()
            if span <= 0:
                return int(x1)
            frac = (target_dt - t1).total_seconds() / span
            return int(x1 + frac * (x2 - x1))

    return int(anchors[0][1])


def find_data_start_x(img: Image.Image, info: dict, min_cluster_width: int = 40) -> int | None:
    """
    Finde den Anfang des ersten wesentlichen Daten-Clusters (blaue Balken).
    Ignoriert einzelne Artefakt-Pixel / winzige Cluster.
    min_cluster_width: Mindestbreite eines Clusters um ihn als "echte Daten" zu werten.
    Gibt None zurück wenn keine Daten gefunden.
    """
    arr = np.array(img)
    h_img = arr.shape[0]

    y_top = int(h_img * 0.25)
    y_bot = int(h_img * 0.83)
    region = arr[y_top:y_bot, info["chart_start_x"]:info["chart_end_x"], :]

    # Blaue Balken: R < 160, B > 140, B > R
    is_blue = (region[:, :, 0] < 160) & (region[:, :, 2] > 140) & (region[:, :, 2] > region[:, :, 0])
    blue_per_col = np.sum(is_blue, axis=0)
    data_mask = blue_per_col >= 5

    # Finde ersten Cluster mit mind. min_cluster_width zusammenhängende Spalten
    in_cluster = False
    cluster_start = 0
    for i in range(len(data_mask)):
        if data_mask[i] and not in_cluster:
            cluster_start = i
            in_cluster = True
        elif not data_mask[i] and in_cluster:
            if i - cluster_start >= min_cluster_width:
                return int(info["chart_start_x"] + cluster_start)
            in_cluster = False
    if in_cluster and len(data_mask) - cluster_start >= min_cluster_width:
        return int(info["chart_start_x"] + cluster_start)
    return None


def extract_datetime_segment(img: Image.Image, img_data: dict, start_dt: datetime, end_dt: datetime):
    info = analyze_time_axis(img)
    chart_area = detect_chart_area(img)
    x1 = datetime_to_x(img_data, start_dt)
    x2 = datetime_to_x(img_data, end_dt)
    if x2 <= x1:
        raise ValueError(f"Ungültiger Bereich: {start_dt} - {end_dt} (x2<=x1)")
    # Nur den Plotbereich croppen (kein UI-Chrome, keine Achsen-Labels)
    top_y = chart_area["top_y"]
    bottom_y = chart_area["bottom_y"]
    return img.crop((x1, top_y, x2, bottom_y))


def find_best_chart_for_piece(images_data, a: datetime, b: datetime):
    best = None
    best_overlap = 0.0
    for img_data in images_data:
        raise_if_abort()
        cs, ce = chart_time_window(img_data)
        overlap_start = max(a, cs)
        overlap_end = min(b, ce)
        if overlap_start < overlap_end:
            overlap = (overlap_end - overlap_start).total_seconds()
            if overlap > best_overlap:
                best = img_data
                best_overlap = overlap
    return best


def build_shift_segment(images_data, shift_start: datetime, shift_end: datetime):
    a = shift_start
    pieces = []

    # Referenz: neuestes Chart für Breiten-Schätzung
    ref = max(images_data, key=lambda x: x["datetime"])
    ref_img = Image.open(ref["path"])
    ref_info = analyze_time_axis(ref_img)
    ref_chart_area = detect_chart_area(ref_img)
    TARGET_HEIGHT = ref_chart_area["plot_height"]  # Ziel-Höhe für alle Pieces

    # Skaliere Platzhalter grob nach Stundenanteil
    shift_hours = max((shift_end - shift_start).total_seconds() / 3600.0, 0.1)
    px_per_hour_guess = ref_info["chart_width"] / max(shift_hours, 1.0)

    def hours_to_width(h):
        return max(int(h * px_per_hour_guess), 5)

    max_iters = 3000
    iters = 0

    while a < shift_end and iters < max_iters:
        raise_if_abort()
        iters += 1

        best = find_best_chart_for_piece(images_data, a, shift_end)
        if not best:
            pieces.append(make_placeholder(hours_to_width((shift_end - a).total_seconds() / 3600.0), TARGET_HEIGHT))
            print(f"        ⬛ Fehlender Bereich: {a} -> {shift_end}")
            break

        cs, ce = chart_time_window(best)
        cut_start = max(a, cs)
        cut_end = min(shift_end, ce)

        if cut_start > a:
            # Vor dem Platzhalter: prüfen ob ein ANDERER Chart [a, cut_start] abdeckt
            gap_filler = find_best_chart_for_piece(images_data, a, cut_start)
            if gap_filler and gap_filler is not best:
                gcs, gce = chart_time_window(gap_filler)
                if gcs <= a:
                    fill_end = min(cut_start, gce)
                    gap_hours = (fill_end - a).total_seconds() / 3600.0
                    print(f"        🔧 Lücke {a} -> {cut_start}: Filler={gap_filler['filename']} (bis {fill_end})")
                    try:
                        img_fill = Image.open(gap_filler["path"])
                        info_fill = analyze_time_axis(img_fill)

                        # OCR-Anker können um mehrere Stunden driften bei Charts
                        # mit großen leeren Bereichen. Korrektur: Finde den echten
                        # Anfang der Daten und baue den Crop direkt aus Pixeln.
                        x_ocr_a = datetime_to_x(gap_filler, a)
                        x_data_start = find_data_start_x(img_fill, info_fill)

                        if x_data_start is not None and abs(x_data_start - x_ocr_a) > 30:
                            # Großer Drift -> korrigiere über px/h aus Filler-Daten
                            filler_end_dt = gap_filler["datetime"]
                            filler_data_hours = (filler_end_dt - a).total_seconds() / 3600.0

                            if filler_data_hours > 0.5:
                                arr_fill = np.array(img_fill)
                                h_f = arr_fill.shape[0]
                                y_top_f, y_bot_f = int(h_f * 0.25), int(h_f * 0.83)
                                region_f = arr_fill[y_top_f:y_bot_f, x_data_start:info_fill["chart_end_x"], :]
                                is_blue_f = ((region_f[:, :, 0] < 160) &
                                             (region_f[:, :, 2] > 140) &
                                             (region_f[:, :, 2] > region_f[:, :, 0]))
                                blue_cols_f = np.where(np.sum(is_blue_f, axis=0) >= 5)[0]

                                if len(blue_cols_f) > 0:
                                    x_data_end = int(x_data_start + blue_cols_f[-1])
                                    data_px_span = x_data_end - x_data_start
                                    pxph_filler = data_px_span / filler_data_hours
                                    pxph_filler = max(30.0, min(400.0, pxph_filler))

                                    x_crop_end = x_data_start + int(gap_hours * pxph_filler)
                                    x_crop_end = min(x_crop_end, x_data_end, info_fill["chart_end_x"])
                                    print(f"            Drift-Korrektur: OCR_x={x_ocr_a} vs Daten_x={x_data_start}, "
                                          f"pxph={pxph_filler:.1f}, crop={x_data_start}..{x_crop_end}")
                                    if x_crop_end > x_data_start + 5:
                                        piece = img_fill.crop((x_data_start, 0, x_crop_end, info_fill["height"]))
                                        pieces.append(piece)
                                        a = fill_end
                                        continue

                        # Kein Drift oder Korrektur nicht möglich -> normaler OCR-Crop
                        piece = extract_datetime_segment(img_fill, gap_filler, a, fill_end)
                        pieces.append(piece)
                        a = fill_end
                        continue
                    except Exception as e:
                        print(f"        ⚠ Lücken-Füller fehlgeschlagen: {e}")

            pieces.append(make_placeholder(hours_to_width((cut_start - a).total_seconds() / 3600.0), TARGET_HEIGHT))
            print(f"        ⬛ Fehlender Bereich: {a} -> {cut_start}")
            a = cut_start
            continue

        try:
            img = Image.open(best["path"])
            piece = extract_datetime_segment(img, best, cut_start, cut_end)
            pieces.append(piece)
        except Exception as e:
            pieces.append(make_placeholder(hours_to_width((cut_end - cut_start).total_seconds() / 3600.0), TARGET_HEIGHT))
            print(f"        ⚠ Schneiden fehlgeschlagen ({cut_start}->{cut_end}) aus {best['filename']}: {e}")
            print(f"        ⬛ Fehlender Bereich: {cut_start} -> {cut_end}")

        if cut_end <= a:
            pieces.append(make_placeholder(hours_to_width((shift_end - a).total_seconds() / 3600.0), TARGET_HEIGHT))
            print(f"        ⬛ Fehlender Bereich: {a} -> {shift_end} (Stuck)")
            break

        a = cut_end

    if not pieces:
        return make_placeholder(ref_info["chart_width"] // 3, TARGET_HEIGHT)

    # --- Höhen-Normalisierung: alle Pieces auf TARGET_HEIGHT resizen ---
    normalized = []
    for p in pieces:
        if p.height != TARGET_HEIGHT:
            # Breite bleiben, Höhe auf Ziel resizen
            p = p.resize((p.width, TARGET_HEIGHT), Image.LANCZOS)
        normalized.append(p)
    pieces = normalized

    total_w = sum(p.width for p in pieces)
    out = Image.new("RGB", (total_w, TARGET_HEIGHT), "white")

    x = 0
    for p in pieces:
        out.paste(p, (x, 0))
        x += p.width

    return out


def combine_workday_charts(images_data, workday_date):
    raise_if_abort()

    # Erstelle ein durchgehendes Segment von 05:00 bis 05:00 am nächsten Tag
    shift_start = datetime.combine(workday_date, datetime.min.time()) + timedelta(hours=5)
    shift_end = datetime.combine(workday_date + timedelta(days=1), datetime.min.time()) + timedelta(hours=5)

    # Optional: Ende auf vorhandene Daten begrenzen (verhindert riesige graue Fläche am Ende).
    if TRIM_WORKDAY_END_TO_DATA and images_data:
        try:
            latest_end = max(chart_time_window(imd)[1] for imd in images_data)
            # nur trimmen, wenn das Ende plausibel innerhalb des Workday-Fensters liegt
            if shift_start + timedelta(minutes=10) < latest_end < shift_end:
                shift_end = latest_end
        except Exception:
            pass
    
    print(f"    Erstelle Workday-Chart: {shift_start.strftime('%d.%m %H:%M')} - {shift_end.strftime('%d.%m %H:%M')}")
    combined = build_shift_segment(images_data, shift_start, shift_end)

    return combined


def _workday_window(d):
    start = datetime.combine(d, datetime.min.time()) + timedelta(hours=5)
    end = datetime.combine(d + timedelta(days=1), datetime.min.time()) + timedelta(hours=5)
    return start, end


def process_folder(input_folder, output_folder=None):
    input_path = Path(input_folder)
    if not input_path.exists():
        print(f"❌ Fehler: Ordner nicht gefunden: {input_folder}")
        return

    output_path = (input_path / "combined_workdays") if output_folder is None else Path(output_folder)
    output_path.mkdir(exist_ok=True)

    log_file_path = output_path / "log.txt"
    log_f = open(log_file_path, "a", encoding="utf-8")
    original_stdout = sys.stdout
    original_stderr = sys.stderr
    sys.stdout = Tee(original_stdout, log_f)
    sys.stderr = Tee(original_stderr, log_f)

    try:
        print("\n" + "=" * 80)
        print(f"LOG START: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        print(f"Input:  {input_path}")
        print(f"Output: {output_path}")
        print(f"EasyOCR: OK | GPU={USE_GPU}")
        if MSVCRT_OK:
            print("ESC:    aktiv (ESC drücken zum Abbrechen)")
        else:
            print("ESC:    nicht verfügbar (msvcrt fehlt)")
        print(f"TEST:   {TEST_MODE} | {TEST_MACHINE=} | {TEST_WORKDAY=}")
        print("=" * 80 + "\n")

        png_files = list(input_path.glob("*_SpeedChart_*.png"))
        if not png_files:
            print("❌ Keine Speed Chart Dateien gefunden")
            return

        # lade alle img_data
        all_images = []
        for png_file in png_files:
            parsed = parse_filename(png_file.name)
            if not parsed:
                continue
            all_images.append({
                "path": png_file,
                "filename": png_file.name,
                "datetime": parsed["datetime"],
                "machine": parsed["machine"],
            })

        if TEST_MODE:
            target_day = datetime.strptime(TEST_WORKDAY, "%Y-%m-%d").date()
            wd_start, wd_end = _workday_window(target_day)

            # wir filtern NACH Überlappung des Chart-Timewindows mit dem Workday-Fenster
            filtered = []
            for imd in all_images:
                if imd["machine"] != TEST_MACHINE:
                    continue
                cs, ce = chart_time_window(imd)
                if max(cs, wd_start) < min(ce, wd_end):
                    filtered.append(imd)

            groups = {(TEST_MACHINE, target_day): filtered}
        else:
            # Normalmodus: gruppiere nach (machine, workday_date) via Überlappung
            # -> Wir bauen mögliche Workdays aus allen Tagen im Datenbestand
            by_machine = defaultdict(list)
            for imd in all_images:
                by_machine[imd["machine"]].append(imd)

            groups = {}
            for machine, items in by_machine.items():
                # Kandidaten-Tage: aus den Dateidaten ±1 Tag (robust genug)
                dates = set()
                for it in items:
                    dates.add(it["datetime"].date())
                    dates.add((it["datetime"] - timedelta(days=1)).date())

                for d in sorted(dates):
                    wd_start, wd_end = _workday_window(d)
                    rel = []
                    for it in items:
                        cs, ce = chart_time_window(it)
                        if max(cs, wd_start) < min(ce, wd_end):
                            rel.append(it)
                    if rel:
                        groups[(machine, d)] = rel

        # Ausgabe
        if TEST_MODE:
            print(f"✓ TEST: {len(groups[(TEST_MACHINE, datetime.strptime(TEST_WORKDAY, '%Y-%m-%d').date())])} Charts überlappen Workday\n")
        else:
            print(f"✓ {len(groups)} Arbeitstage (via Überlappung) gefunden\n")

        success_count = 0
        for (machine, work_day), images in sorted(groups.items(), key=lambda x: (x[0][0], x[0][1])):
            raise_if_abort()

            wd_start, wd_end = _workday_window(work_day)
            print(f"\n{machine} - Arbeitstag {work_day.strftime('%Y-%m-%d')} ({wd_start.strftime('%H:%M')} - {wd_end.strftime('%H:%M')})")
            print(f"  Verfügbare Charts: {len(images)}")

            images = sorted(images, key=lambda x: x["datetime"])
            for imd in images:
                meta = _build_meta_for_chart(imd)
                cs, ce = chart_time_window(imd)
                print(f"    Chart: {imd['filename']} | {meta['mode']} | raw={len(meta['ticks_raw'])} used={len(meta.get('ticks_used', []))} "
                      f"| window={cs.strftime('%d.%m %H:%M')} -> {ce.strftime('%d.%m %H:%M')}")

            out = combine_workday_charts(images, work_day)
            if out:
                out_name = f"{machine}_Workday_{work_day.strftime('%Y%m%d')}_05-05.png"
                out.save(output_path / out_name, "PNG")
                print(f"  ✅ Gespeichert: {out_name}")
                success_count += 1
            else:
                print("  ❌ Fehler")

        print("\n" + "=" * 80)
        print(f"✅ {success_count} Workdays gespeichert")
        print(f"📁 Ausgabe: {output_path}")
        print(f"📝 Log: {log_file_path}")
        print("=" * 80 + "\n")

    finally:
        sys.stdout = original_stdout
        sys.stderr = original_stderr
        log_f.close()


if __name__ == "__main__":
    print(r"""
╔══════════════════════════════════════════════════════════════════════════════╗
║ Speed Chart Combiner v9.0 - Durchgehendes 24h Chart (05:00 - 05:00)         ║
║           Workday: 05:00 bis 05:00 (nächster Tag)                           ║
╚══════════════════════════════════════════════════════════════════════════════╝
""")

    if len(sys.argv) >= 2:
        input_folder = sys.argv[1]
        output_folder = sys.argv[2] if len(sys.argv) > 2 else None
    else:
        input_folder = INPUT_FOLDER
        output_folder = OUTPUT_FOLDER
        if input_folder == r"C:\Pfad\zu\Ihren\SpeedCharts":
            print("⚠️  WARNUNG: Bitte INPUT_FOLDER anpassen!")
            input("\nEnter zum Beenden...")
            sys.exit(1)

    try:
        process_folder(input_folder, output_folder)
        input("✅ Fertig! Enter zum Beenden...")
    except KeyboardInterrupt:
        print("\n⛔ Abgebrochen (ESC/KeyboardInterrupt).")
        input("Enter zum Beenden...")
    except Exception as e:
        print(f"\n❌ FEHLER: {e}")
        import traceback
        traceback.print_exc()
        input("\nEnter zum Beenden...")
        sys.exit(1)
