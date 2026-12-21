"""Videos auswerten: Standbilder herausschneiden und das beste auswaehlen (reine Logik, ohne Datenbank)."""
import email
import email.policy
import io
import logging
import math
from email.parser import BytesParser

log = logging.getLogger("relay")

# Zeitpunkte der Standbilder (Sekunden): die ersten 10 s alle 2 s, danach alle 4 s bis 58 s (iGeek: bis 60 s)
SAMPLE_SECONDS = (0, 2, 4, 6, 8, 10, 14, 18, 22, 26, 30, 34, 38, 42, 46, 50, 54, 58)
REFINE_TOP = 2                      # so viele beste Fundstellen werden danach fein nachgesehen
REFINE_OFFSETS = (-1.0, -0.5, 0.5, 1.0)   # Abstaende (s) der Zusatzbilder um jede Fundstelle
CONF_BAND = 0.10    # Bilder bis zu so viel unter der besten Sicherheit bleiben im Rennen, dann entscheidet die Lage im Bild
EDGE = 0.01         # Objekte, die naeher als 1 % am Bildrand liegen, gelten als abgeschnitten
CENTER_TIE = 0.03   # so nah beieinander liegende Mittennaehe gilt als gleich, dann entscheidet die Schaerfe
VIDEO_EXT = {"video/mp4": "mp4", "video/quicktime": "mov", "video/x-msvideo": "avi", "video/x-matroska": "mkv",
             "video/webm": "webm", "video/mpeg": "mpg", "video/3gpp": "3gp"}
VIDEO_TYPE = {"mp4": "video/mp4", "mov": "video/quicktime", "avi": "video/x-msvideo", "mkv": "video/x-matroska",
              "webm": "video/webm", "mpg": "video/mpeg", "3gp": "video/3gpp"}


def video_part(content):
    """Erstes Video einer Mail: (Bytes, Dateiendung) oder None."""
    try:
        msg = BytesParser(policy=email.policy.default).parsebytes(content)
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype.startswith("video/"):
                data = part.get_payload(decode=True) or b""
                if data:
                    return data, VIDEO_EXT.get(ctype, "mp4")
    except Exception as exc:
        log.debug("Video konnte nicht gelesen werden: %r", exc)
    return None


def sample_times(duration):
    """Zeitpunkte (s) fuer ein Video der Laenge duration. Unbekannte Laenge: nur der Anfang."""
    if not duration or duration <= 0:
        return [0]
    out = [t for t in SAMPLE_SECONDS if t < duration - 0.05]
    return out or [0]


def extract_frames(data, times=None):
    """Schneidet aus einem Video die Standbilder aus: [(Sekunde, JPEG-Bytes)]. times: eigene Zeitpunkte statt des
    Rasters (nur solche innerhalb der Videolaenge). Fehler -> leere Liste."""
    try:
        import av
    except ImportError:
        log.warning("Videoauswertung nicht verfuegbar (Bibliothek av fehlt)")
        return []
    frames = []
    try:
        with av.open(io.BytesIO(data)) as container:
            stream = container.streams.video[0]
            duration = float(container.duration) / 1_000_000.0 if container.duration else 0.0
            if not duration and stream.duration and stream.time_base:
                duration = float(stream.duration * stream.time_base)
            if times is None:
                todo = sample_times(duration)
            else:
                todo = [t for t in times if 0 <= t < (duration or 1e9) - 0.05]
            for t in todo:
                try:
                    container.seek(int(t * 1_000_000), any_frame=False, backward=True, stream=None)
                    got = None
                    for frame in container.decode(stream):
                        ft = float(frame.pts * stream.time_base) if frame.pts is not None else 0.0
                        if ft + 0.001 >= t or t == 0:
                            got = frame
                            break
                    if got is None:
                        continue
                    buf = io.BytesIO()
                    got.to_image().save(buf, "JPEG", quality=90)
                    frames.append((t, buf.getvalue()))
                except Exception as exc:
                    log.debug("Standbild bei %s s nicht lesbar: %r", t, exc)
    except Exception as exc:
        log.warning("Video nicht lesbar: %r", exc)
        return []
    return frames


def sharpness(jpeg, box=None):
    """Schaerfe (Varianz des Laplace-Filters) im Bereich box (0..1) oder im ganzen Bild. Nur zum Vergleichen
    von Bildern desselben Videos gedacht, der Absolutwert sagt wenig."""
    try:
        import numpy as np
        from PIL import Image
        img = Image.open(io.BytesIO(jpeg)).convert("L")
        if box:
            w, h = img.size
            x1, y1, x2, y2 = box
            c = img.crop((int(x1 * w), int(y1 * h), max(int(x2 * w), int(x1 * w) + 8), max(int(y2 * h), int(y1 * h) + 8)))
            if c.size[0] >= 8 and c.size[1] >= 8:
                img = c
        img.thumbnail((256, 256))
        a = np.asarray(img, dtype="float32")
        if a.shape[0] < 3 or a.shape[1] < 3:
            return 0.0
        lap = 4 * a[1:-1, 1:-1] - a[:-2, 1:-1] - a[2:, 1:-1] - a[1:-1, :-2] - a[1:-1, 2:]
        return float(lap.var())
    except Exception as exc:
        log.debug("Schaerfe nicht messbar: %r", exc)
        return 0.0


def score(res):
    """(Anzahl Klassen ueber der Schwelle, hoechste Sicherheit; ohne Treffer die hoechste unter der Schwelle)."""
    confs = res.get("confs") or {}
    if confs:
        return len(confs), max(confs.values())
    low = res.get("low") or {}
    return 0, max([v[0] for v in low.values()] or [0.0])


def _box_of(res):
    boxes = res.get("boxes") or []
    if boxes:
        b = max(boxes, key=lambda x: x[1])
        return tuple(b[2:6])
    low = res.get("low") or {}
    if low:
        k = max(low, key=lambda x: low[x][0])
        v = low[k]
        if v[3] - v[1] > 0.002 and v[4] - v[2] > 0.002:
            return tuple(v[1:5])
    return None


def _place_boxes(res):
    """Rechtecke (Sicherheit, x1, y1, x2, y2) der erkannten Objekte; ohne Treffer die besten unter der Schwelle."""
    boxes = res.get("boxes") or []
    if boxes:
        return [tuple(b[1:6]) for b in boxes]
    low = res.get("low") or {}
    return [(v[0], v[1], v[2], v[3], v[4]) for v in low.values() if v[3] - v[1] > 0.002 and v[4] - v[2] > 0.002]


def placement(res):
    """(am Rand abgeschnitten?, Naehe zur Bildmitte 0..1). Mehrere Objekte: nach Sicherheit gewichteter Durchschnitt.
    Ohne Rechtecke neutral (nicht abgeschnitten, 0,5)."""
    boxes = _place_boxes(res)
    if not boxes:
        return False, 0.5
    cut, wsum, csum = False, 0.0, 0.0
    for conf, x1, y1, x2, y2 in boxes:
        cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
        d = min(1.0, math.hypot((cx - 0.5) / 0.5, (cy - 0.5) / 0.5) / math.sqrt(2))
        csum += conf * (1.0 - d)
        wsum += conf
        if x1 <= EDGE or y1 <= EDGE or x2 >= 1 - EDGE or y2 >= 1 - EDGE:
            cut = True
    return cut, (csum / wsum if wsum else 0.5)


PRIORITY = ("mensch", "tier", "fahrzeug")   # nach dieser Klasse wird das Standbild gewaehlt (die erste, die vorkommt)
STATIC_IOU = 0.6       # Rahmen, die sich so stark ueberdecken, gelten als "nicht bewegt"
STATIC_SHARE = 0.6     # Tier-Rahmen, der in so vielen anderen Bildern an derselben Stelle liegt, gilt als unbewegt
STATIC_PENALTY = 0.25  # so viel Sicherheit wird einem unbewegten Tier-Rahmen fuer die Bildauswahl abgezogen
STATIC_MAX_CONF = 0.80  # der Abzug gilt nur fuer unsichere Rahmen: ein Tier mit hoher Sicherheit, das steht oder frisst, ist echt
COUNT_BONUS = 0.10     # Bonus je weiterem Tier (oder Fahrzeug) im Bild: mehr Tiere im Bild ist das bessere Standbild
COUNT_MAX = 4          # ab so vielen Tieren waechst der Bonus nicht weiter
MOTION_PENALTY = 0.30  # Abzug fuer ein bewegtes Tier (verwischt): mal Bewegung, hoechstens MOTION_CAP
MOTION_CAP = 1.0       # Bewegung (Koerperlaengen pro Sekunde, siehe _motion) wird bei diesem Wert gedeckelt
MOTION_MAX_DT = 1.0    # nur Nachbarbilder bis zu so viel Sekunden Abstand zeigen die Bewegung
TIER_SIZE_WEIGHT = 0.3  # Gewicht der Rahmengroesse in der Wertung (vorher 0,5, ein grosses Tier ist oft ein laufendes)


def person_conf(res):
    """Sicherheit fuer Mensch (0, wenn er unter der in der Konfiguration eingestellten Schwelle liegt)."""
    return (res.get("confs") or {}).get("mensch", 0.0)


def class_box(res, cls):
    """Sicherstes Rechteck (Sicherheit, x1, y1, x2, y2) der Klasse oder None."""
    best = None
    for b in res.get("boxes") or []:
        if b[0] == cls and (best is None or b[1] > best[1]):
            best = b
    return tuple(best[1:6]) if best else None


def _person_size(res):
    """Wurzel der Flaeche des sichersten Mensch-Rechtecks (0..1); 0, wenn keins."""
    b = class_box(res, "mensch")
    return math.sqrt(max(0.0, (b[3] - b[1]) * (b[4] - b[2]))) if b else 0.0


def primary_class(cands):
    """Klasse, nach der gewaehlt wird: Mensch vor Tier vor Fahrzeug, sofern ueber der Schwelle erkannt."""
    for cls in PRIORITY:
        if any(cls in (c["res"].get("confs") or {}) for c in cands):
            return cls
    return None


def _iou(a, b):
    ix = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    iy = max(0.0, min(a[4], b[4]) - max(a[2], b[2]))
    inter = ix * iy
    union = (a[3] - a[1]) * (a[4] - a[2]) + (b[3] - b[1]) * (b[4] - b[2]) - inter
    return inter / union if union > 0 else 0.0


def static_flags(cands, cls="tier"):
    """{id(Kandidat): unbewegt?} fuer Bilder mit Rahmen der Klasse. Ein Rahmen gilt als unbewegt, wenn er in mindestens
    STATIC_SHARE der anderen Bilder mit Rahmen (mindestens 2) an fast derselben Stelle liegt: ein Tier, das sich nicht
    bewegt, ist eher eine falsche Erkennung (Fels, Baumstumpf). Das Bild wird nur heruntergestuft, nie abgelehnt."""
    boxes = [(c, class_box(c["res"], cls)) for c in cands]
    boxes = [(c, b) for c, b in boxes if b]
    out = {}
    for c, b in boxes:
        others = [o for oc, o in boxes if oc is not c]
        same = sum(1 for o in others if _iou(b, o) >= STATIC_IOU)
        out[id(c)] = len(others) >= 2 and same >= STATIC_SHARE * len(others)
    return out


def _eff_conf(c, cls, flags):
    b = class_box(c["res"], cls)
    if not b:
        return 0.0
    return b[0] - (STATIC_PENALTY if (flags.get(id(c)) and b[0] < STATIC_MAX_CONF) else 0.0)


def refine_times(cands):
    """Zusaetzliche Zeitpunkte (s) um die sichersten Fundstellen der Hauptklasse, die noch nicht ausgewertet sind."""
    cls = primary_class(cands)
    if not cls:
        return []
    flags = static_flags(cands, cls) if cls == "tier" else {}
    have = {c["t"] for c in cands}
    pers = sorted((c for c in cands if c["t"] >= 0 and cls in (c["res"].get("confs") or {})),
                  key=lambda c: -_eff_conf(c, cls, flags))[:REFINE_TOP]
    out = []
    for c in pers:
        for off in REFINE_OFFSETS:
            t = round(c["t"] + off, 2)
            if t >= 0 and t not in have and t not in out:
                out.append(t)
    return sorted(out)


def _quality(c, tmax):
    """Wertung eines Bildes aus dem Mensch-Band: Sicherheit Mensch, Fahrzeug im selben Bild (nach Sicherheit
    gewichtet), Naehe zur Mitte, Groesse der Person (schwach) und ein kleiner Bonus fuer spaetere Bilder."""
    res = c["res"]
    cut, ctr = placement(res)
    vehicle = (res.get("confs") or {}).get("fahrzeug", 0.0)
    late = (c["t"] / tmax) if (tmax > 0 and c["t"] > 0) else 0.0
    q = person_conf(res) + 0.5 * vehicle + 0.3 * ctr + 0.3 * min(1.0, _person_size(res) / 0.5) + 0.05 * late
    return q - (0.5 if cut else 0.0)


def class_boxes(res, cls):
    """Alle Rechtecke (Sicherheit, x1, y1, x2, y2) der Klasse."""
    return [tuple(b[1:6]) for b in (res.get("boxes") or []) if b[0] == cls]


def _speed(box, others, dt):
    """Bewegung eines Rechtecks zum naechsten gleichartigen im Nachbarbild: Mittelpunkt-Verschiebung plus
    Groessenaenderung, in Koerperlaengen (Wurzel der Flaeche) pro Sekunde. None, wenn das Nachbarbild keins hat."""
    if not others:
        return None
    sz = math.sqrt(max((box[3] - box[1]) * (box[4] - box[2]), 1e-6))
    cx, cy = (box[1] + box[3]) / 2.0, (box[2] + box[4]) / 2.0
    near = min(others, key=lambda o: math.hypot((o[1] + o[3]) / 2.0 - cx, (o[2] + o[4]) / 2.0 - cy))
    d = math.hypot((near[1] + near[3]) / 2.0 - cx, (near[2] + near[4]) / 2.0 - cy)
    osz = math.sqrt(max((near[3] - near[1]) * (near[4] - near[2]), 1e-6))
    return (d / sz + abs(math.log(osz / sz))) / dt


def _motion(ordered, i, cls):
    """Wie stark sich die Tiere dieses Bildes gegenueber den zeitlich benachbarten Bildern (hoechstens MOTION_MAX_DT
    Sekunden entfernt) bewegen: Mittel ueber alle Rechtecke und beide Nachbarn, 0 ohne Nachbarn. Ein Tier, das sich
    bewegt, ist auf dem Standbild verwischt."""
    c = ordered[i]
    if c["t"] < 0:
        return 0.0
    mine = class_boxes(c["res"], cls)
    werte = []
    for j in (i - 1, i + 1):
        if 0 <= j < len(ordered) and ordered[j]["t"] >= 0:
            dt = abs(ordered[j]["t"] - c["t"])
            if 0 < dt <= MOTION_MAX_DT:
                theirs = class_boxes(ordered[j]["res"], cls)
                s = [v for v in (_speed(b, theirs, dt) for b in mine) if v is not None]
                if s:
                    werte.append(sum(s) / len(s))
    return sum(werte) / len(werte) if werte else 0.0


def _box_quality(c, cls, eff, size_w):
    """Wertung fuer Tier und Fahrzeug: Sicherheit (bei Tier abzueglich Abzug fuer unbewegte Rahmen), Groesse des
    Objekts, etwas Mittennaehe, abgeschnitten wird abgewertet (nicht ausgeschlossen: oft das einzige gute Bild)."""
    conf, x1, y1, x2, y2 = class_box(c["res"], cls)
    size = min(1.0, math.sqrt(max(0.0, (x2 - x1) * (y2 - y1))) / 0.5)
    d = min(1.0, math.hypot(((x1 + x2) / 2 - 0.5) / 0.5, ((y1 + y2) / 2 - 0.5) / 0.5) / math.sqrt(2))
    cut = x1 <= EDGE or y1 <= EDGE or x2 >= 1 - EDGE or y2 >= 1 - EDGE
    return eff + size_w * size + 0.1 * (1.0 - d) - (0.3 if cut else 0.0)


def pick_best(cands):
    """Waehlt das beste Standbild: {"t", "data", "res"}. Gibt (Kandidat, Schaerfe) zurueck.
    Die Klasse bestimmt die Rangfolge Mensch, Tier, Fahrzeug: Kommt eine Klasse ueber ihrer Schwelle vor, entscheidet
    nur deren Sicherheit (Band CONF_BAND), unter den Bildern im Band die Gesamtwertung. Bei Tier werden Rahmen, die sich
    ueber das Video nicht bewegen und unsicher sind (unter STATIC_MAX_CONF), in der Sicherheit heruntergestuft. Unter den
    Bildern im Band zaehlen zusaetzlich: mehr Tiere im Bild (COUNT_BONUS) und kein bewegtes, verwischtes Tier
    (MOTION_PENALTY). Ohne Treffer ueber der Schwelle gilt die alte Regel (meiste Klassen)."""
    if not cands:
        return None, 0.0
    cls = primary_class(cands)
    if cls is None:
        return _pick_classes(cands)
    with_c = [c for c in cands if cls in (c["res"].get("confs") or {})]
    if cls == "mensch":
        top = max(person_conf(c["res"]) for c in with_c)
        pool = [c for c in with_c if person_conf(c["res"]) >= top - CONF_BAND]
        tmax = max(c["t"] for c in cands)
        best = max(pool, key=lambda c: (_quality(c, tmax), c["t"]))
    else:
        flags = static_flags(cands, cls) if cls == "tier" else {}
        eff = {id(c): _eff_conf(c, cls, flags) for c in with_c}
        top = max(eff.values())
        pool = [c for c in with_c if eff[id(c)] >= top - CONF_BAND]
        ordered = sorted(cands, key=lambda c: c["t"])
        nummer = {id(c): i for i, c in enumerate(ordered)}

        def wertung(c):
            n = min(len(class_boxes(c["res"], cls)), COUNT_MAX)
            bewegung = min(_motion(ordered, nummer[id(c)], cls), MOTION_CAP)
            return (_box_quality(c, cls, eff[id(c)], TIER_SIZE_WEIGHT) + COUNT_BONUS * max(0, n - 1)
                    - MOTION_PENALTY * bewegung, c["t"])
        best = max(pool, key=wertung)
    b = class_box(best["res"], cls)
    return best, sharpness(best["data"], tuple(b[1:5]) if b else None)


def describe(cands, best):
    """Eine Logzeile: welche Bilder mit welchen Werten im Rennen waren (m=Mensch, f=Fahrzeug, t=Tier, ~ = Tier-Rahmen
    unbewegt, * = gewaehlt)."""
    flags = static_flags(cands, "tier")
    parts = []
    for c in sorted(cands, key=lambda c: c["t"]):
        confs = c["res"].get("confs") or {}
        v = ",".join("%s%.2f%s" % (k[0], confs[k], "~" if (k == "tier" and flags.get(id(c))) else "")
                     for k in ("mensch", "fahrzeug", "tier") if k in confs) or "-"
        parts.append("%s%s:%s" % ("*" if c is best else "", "Foto" if c["t"] < 0 else ("%g" % c["t"]), v))
    return " ".join(parts)


def _pick_classes(cands):
    """Auswahl ohne Mensch im Video: Waehlt den besten Kandidaten: {"t", "data", "res"}. Reihenfolge: meiste Klassen ueber der Schwelle; unter den
    Bildern mit hoechstens CONF_BAND weniger Sicherheit zuerst solche, bei denen kein Objekt den Bildrand beruehrt,
    dann die mit den Objekten am naechsten zur Mitte; bei fast gleicher Lage das schaerfste, zuletzt das mittlere Bild.
    Gibt (Kandidat, Schaerfe) zurueck (Schaerfe 0, wenn sie nicht gebraucht wurde)."""
    if not cands:
        return None, 0.0
    keyed = [(score(c["res"]), c) for c in cands]
    (n, top), _ = max(keyed, key=lambda kc: kc[0])
    pool = [c for (cn, ct), c in keyed if cn == n and ct >= top - CONF_BAND]
    if len(pool) == 1:
        return pool[0], 0.0
    placed = [(placement(c["res"]), c) for c in pool]
    if any(not cut for (cut, _), _ in placed):
        placed = [pc for pc in placed if not pc[0][0]]
    best_center = max(ctr for (_, ctr), _ in placed)
    pool = [c for (_, ctr), c in placed if ctr >= best_center - CENTER_TIE]
    if len(pool) == 1:
        return pool[0], 0.0
    sharp = [(sharpness(c["data"], _box_of(c["res"])), c) for c in pool]
    best_s = max(s for s, _ in sharp)
    top_pool = [c for s, c in sharp if s >= best_s * 0.98 - 1e-9]
    top_pool.sort(key=lambda c: c["t"])
    return top_pool[len(top_pool) // 2], best_s
