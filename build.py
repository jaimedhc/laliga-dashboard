"""Genera las páginas del dashboard (una por liga): descarga los datos, ejecuta los modelos y escribe el HTML.

Uso normal (GitHub Actions): python build.py
Pruebas con archivos locales: CSV_<LIGA> (p. ej. CSV_LALIGA), OF_<LIGA> (calendario abierto), FIXTURES_PATH,
TODAY (AAAA-MM-DD), OUT_DIR, ARTIFACT_DIR, SIMS, LEAGUES (lista separada por comas).
"""
import csv
import email.utils
import io
import json
import os
import re
import sys
import time
import traceback
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import model  # noqa: E402
from leagues import LEAGUES, SITE  # noqa: E402

ENV = os.environ.get
FIX_SRC = ENV("FIXTURES_PATH") or "https://www.football-data.co.uk/fixtures.csv"
TODAY = ENV("TODAY") or datetime.now(timezone.utc).date().isoformat()
OUT_DIR = ENV("OUT_DIR") or ROOT
ART_DIR = ENV("ARTIFACT_DIR")
SIMS = int(ENV("SIMS") or 5000)
ONLY = [x.strip() for x in (ENV("LEAGUES") or "").split(",") if x.strip()]

STAT_COLS = [("g1", "HTHG", "HTAG", int), ("xg", "HxG", "AxG", float), ("s", "HS", "AS", int),
             ("st", "HST", "AST", int), ("c", "HC", "AC", int), ("f", "HF", "AF", int),
             ("y", "HY", "AY", int)]  # las rojas no se usan: son tan pocas que ningún modelo mejora a la media
# Configuraciones del modelo de goles entre las que elige solo. La primera es la de partida.
GRID = [("base", "Goles y xG al 50 %", {}),
        ("goles", "Solo goles", {"w": 1.0}),
        ("goles75", "Más peso a los goles (75 %)", {"w": 0.75}),
        ("xg75", "Más peso al xG (75 %)", {"w": 0.25}),
        ("reciente", "Más peso a lo reciente (vida media 90 días)", {"half_life": 90}),
        ("sin_dc", "Sin corrección de empates", {"dc": False})]
# Competiciones sin xG (Champions, con datos de ESPN): las versiones que cambian el peso del xG serían idénticas.
GRID_NOXG = [("base", "Solo goles", {"w": 1.0}),
             ("reciente", "Más peso a lo reciente (vida media 90 días)", {"w": 1.0, "half_life": 90}),
             ("sin_dc", "Sin corrección de empates", {"w": 1.0, "dc": False})]
MONTHS = {m: i for i, m in enumerate("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(), 1)}


def p_in(name):
    return os.path.join(ROOT, name)


def p_out(name):
    return os.path.join(OUT_DIR, name)


# ----------------------------------------------------------------- lectura
def read(src, required=True):
    try:
        if src.startswith("http"):
            req = urllib.request.Request(src, headers={"User-Agent": "Mozilla/5.0 (dashboard futbol)"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read().decode("utf-8-sig", errors="replace")
        with open(src, encoding="utf-8-sig") as f:
            return f.read()
    except Exception as e:  # noqa: BLE001
        if required:
            raise
        print("Aviso: no se pudo leer", src, "->", e)
        return None


def jload(path, default):
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return default


def write(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def pdate(s):
    s = (s or "").strip()
    for f in ("%d/%m/%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(s, f).date().isoformat()
        except ValueError:
            pass
    return None


def fnum(r, k):
    try:
        return float((r.get(k) or "").strip())
    except ValueError:
        return None


def pair(r, a, b, cast):
    x, y = fnum(r, a), fnum(r, b)
    return None if x is None or y is None else [cast(x), cast(y)]


def odds3(r, prefixes):
    for p in prefixes:
        o = [fnum(r, p + s) for s in "HDA"]
        if all(x is not None and x > 1 for x in o):
            return o
    return None


def odds2(r, prefixes):
    for p in prefixes:
        o = [fnum(r, p + ">2.5"), fnum(r, p + "<2.5")]
        if all(x is not None and x > 1 for x in o):
            return o
    return None


def ah3(r):
    """Hándicap asiático del local y cuotas medias (local, visitante)."""
    for line, h, a in (("AHh", "AvgAHH", "AvgAHA"), ("AHh", "B365AHH", "B365AHA")):
        v = [fnum(r, line), fnum(r, h), fnum(r, a)]
        if v[0] is not None and all(x is not None and x > 1 for x in v[1:]):
            return v
    return None


def es_time(t, off=1):
    """football-data da la hora británica; en la España peninsular es siempre una hora más."""
    try:
        h, mi = (t or "").strip().split(":")
        return f"{(int(h) + off) % 24:02d}:{mi}"
    except ValueError:
        return ""


def load_matches(text, jmap):
    out = {}
    for r in csv.DictReader(io.StringIO(text)):
        d, h, a = pdate(r.get("Date")), (r.get("HomeTeam") or "").strip(), (r.get("AwayTeam") or "").strip()
        hg, ag = fnum(r, "FTHG"), fnum(r, "FTAG")
        if not d or not h or not a or hg is None or ag is None:
            continue  # partido sin jugar o fila vacía
        m = {"date": d, "time": es_time(r.get("Time")), "h": h, "a": a, "hg": int(hg), "ag": int(ag),
             "j": jmap.get((h, a)), "odds": odds3(r, ("AvgC", "Avg", "B365C", "B365")),
             "ou": odds2(r, ("AvgC", "Avg", "B365C", "B365")), "ref": (r.get("Referee") or "").strip() or None}
        for k, hc, ac, cast in STAT_COLS:
            m[k] = pair(r, hc, ac, cast)  # None si falta: nunca se cuenta como cero
        out[(h, a)] = m
    return sorted(out.values(), key=lambda m: (m["date"], m["time"], m["h"]))


def load_fixtures(text, div):
    fx = {}
    for r in csv.DictReader(io.StringIO(text or "")):
        if (r.get("Div") or "").strip() != div:
            continue
        d, h, a = pdate(r.get("Date")), (r.get("HomeTeam") or "").strip(), (r.get("AwayTeam") or "").strip()
        if d and h and a:
            fx[(h, a)] = {"date": d, "time": es_time(r.get("Time")), "odds": odds3(r, ("Avg", "B365", "Max")),
                          "ou": odds2(r, ("Avg", "B365", "Max")), "ah": ah3(r),
                          "ref": (r.get("Referee") or "").strip() or None}
    return fx


# ----------------------------------------------------------------- calendario
def parse_openfootball(text, L):
    """Calendario completo de openfootball: [jornada, fecha, local, visitante, hora española]."""
    y0 = int(L["season"][:4])
    names, off = L["of_names"], L.get("of_time_offset", 0)
    out, j, d, tm = [], None, None, ""
    for line in text.splitlines():
        m = re.match(r"\s*▪\s*Matchday\s+(\d+)", line)
        if m:
            j = int(m[1])
            continue
        m = re.match(r"^\s+([A-Z][a-z]{2})\s+([A-Z][a-z]{2})\s+(\d{1,2})(?:\s+(\d{4}))?\s*$", line)
        if m and m[2] in MONTHS:
            mo = MONTHS[m[2]]
            yy = int(m[4]) if m[4] else (y0 if mo >= 7 else y0 + 1)
            d, tm = f"{yy:04d}-{mo:02d}-{int(m[3]):02d}", ""
            continue
        m = re.match(r"^\s+(?:(\d{1,2})[:.](\d\d)\s+)?(\S.*?)\s+v\s+(\S.*?)(?:\s+\d+-\d+(?:\s*\(\d+-\d+\))?)?(?:\s+\[.*\])?\s*$", line)
        if m and j and d:
            h, a = m[3].strip(), m[4].strip()
            if h not in names or a not in names:
                raise ValueError(f"equipo desconocido en el calendario abierto: «{h}» o «{a}»")
            if m[1]:
                tm = f"{(int(m[1]) + off) % 24:02d}:{m[2]}"
            out.append([j, d, names[h], names[a], tm])
    teams = {x[2] for x in out} | {x[3] for x in out}
    n = len(teams)
    pairs = {(x[2], x[3]) for x in out}
    if len(out) != n * (n - 1) or len(pairs) != len(out):
        raise ValueError(f"calendario abierto incompleto: {len(out)} partidos para {n} equipos")
    return out


def get_calendar(key, L, warn):
    """Calendario base [jornada, fecha, local, visitante] y fechas del calendario abierto {(local, visitante): (fecha, hora)}."""
    of, txt = None, read(ENV("OF_" + key.upper()) or L["openfootball"], required=False)
    if txt:
        try:
            of = parse_openfootball(txt, L)
        except Exception as e:  # noqa: BLE001
            warn.append(f"No se pudo usar el calendario abierto ({e}); se usa la última copia buena.")
    cache = p_out(L["calendar_of"])
    if of:
        new = json.dumps(of, ensure_ascii=False, separators=(",", ":"))
        if not os.path.exists(cache) or open(cache, encoding="utf-8").read() != new:
            write(cache, new)
    else:
        of = jload(cache, None) or jload(p_in(L["calendar_of"]), None)
    if L["calendar"] != L["calendar_of"]:
        base = jload(p_in(L["calendar"]), [])
        if of and {(x[2], x[3]) for x in of} != {(x[2], x[3]) for x in base}:
            warn.append("El calendario abierto no coincide con el oficial; se usan solo las fechas oficiales.")
            of = None
    else:
        if not of:
            raise SystemExit("No hay calendario para esta liga.")
        base = [x[:4] for x in of]
    ofmap = {(x[2], x[3]): (x[1], x[4] if len(x) > 4 else "") for x in (of or [])}
    return base, ofmap


def madrid_time(dt):
    """De hora UTC a hora peninsular española (horario de verano europeo: del último domingo de marzo al de octubre)."""
    def last_sunday(month):
        d = date(dt.year, month, 31)
        return d - timedelta(days=(d.weekday() + 1) % 7)
    start = datetime(*last_sunday(3).timetuple()[:3], 1, tzinfo=timezone.utc)
    end = datetime(*last_sunday(10).timetuple()[:3], 1, tzinfo=timezone.utc)
    return dt + timedelta(hours=2 if start <= dt < end else 1)


def _nz(x):
    return "".join(c for c in unicodedata.normalize("NFD", x or "") if unicodedata.category(c) != "Mn").lower().strip()


def tsdb_schedule(L, cal, played_keys, warn):
    """Fechas y horas anunciadas de las próximas jornadas (TheSportsDB): {(local, visitante): (fecha, hora española)}.
    Una jornada cuyo horario aún no se ha anunciado aparece con casi todos los partidos a la misma hora: se ignora."""
    lid = L.get("tsdb_id")
    if not lid:
        return {}
    lim = (date.fromisoformat(TODAY) + timedelta(days=35)).isoformat()
    rounds = sorted({j for j, d, h, a in cal if (h, a) not in played_keys and d <= lim})
    alias = {_nz(k): v for k, v in L.get("tsdb_names", {}).items()}
    alias.update({_nz(v): v for v in L.get("tsdb_names", {}).values()})
    alias.update({_nz(k): v for k, v in L.get("names", {}).items()})
    alias.update({_nz(v): k for k, v in L.get("names", {}).items()})
    out, unknown, fails = {}, set(), 0
    for r in rounds:
        url = f"https://www.thesportsdb.com/api/v1/json/123/eventsround.php?id={lid}&r={r}&s={L['season'][:4]}-20{L['season'][5:]}"
        txt = read(ENV(f"TSDB_{lid}_{r}") or url, required=False)  # la variable sirve para probar en local
        try:
            evs = (json.loads(txt) if txt else {}).get("events") or []
        except ValueError:
            evs = []
        if not evs:
            fails += 1
            continue
        stamps = [e.get("strTimestamp") for e in evs]
        if max(stamps.count(t) for t in set(stamps)) >= 0.8 * len(evs):
            continue  # horario sin anunciar
        for e in evs:
            if (e.get("strPostponed") or "").lower() == "yes" or (e.get("strStatus") or "NS") not in ("NS", "Not Started", "TBD"):
                continue
            h, a = alias.get(_nz(e.get("strHomeTeam"))), alias.get(_nz(e.get("strAwayTeam")))
            if not h or not a:
                unknown |= {x for x, y in ((e.get("strHomeTeam"), h), (e.get("strAwayTeam"), a)) if not y}
                continue
            try:
                ts = datetime.fromisoformat((e.get("strTimestamp") or "").replace("Z", "")[:19]).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            loc = madrid_time(ts)
            out[(h, a)] = (loc.date().isoformat(), loc.strftime("%H:%M"))
        time.sleep(1)  # la clave gratuita admite pocas consultas por minuto
    if unknown:
        warn.append("Equipos de TheSportsDB sin traducir: " + ", ".join(sorted(unknown)))
    if rounds and fails == len(rounds):
        warn.append("No se pudieron leer las fechas y horas de TheSportsDB; se usan las del calendario.")
    return out


# ----------------------------------------------------------------- competiciones de ESPN (Champions League)
ESPN_STATS = {"s": "totalShots", "st": "shotsOnTarget", "c": "wonCorners", "f": "foulsCommitted", "y": "yellowCards"}


def _am(o):
    """Cuota americana (+150, -200) a decimal."""
    try:
        v = float(str(o).replace("+", "").strip())
    except (TypeError, ValueError):
        return None
    if not v:
        return None
    return round(1 + v / 100, 3) if v > 0 else round(1 + 100 / -v, 3)


def espn_odds(o):
    """Cuotas de DraftKings de un partido de ESPN: 1X2 (de cierre si ya las hay), +/-2,5 goles (solo si esa es la línea)
    y hándicap del local [línea, cuota local, cuota visitante]."""
    o = o or {}
    ml, tot, sp = o.get("moneyline") or {}, o.get("total") or {}, o.get("pointSpread") or {}
    pick = lambda d, k: (d.get(k) or {}).get("close") or (d.get(k) or {}).get("open") or {}
    odds = [_am(pick(ml, k).get("odds")) for k in ("home", "draw", "away")]
    if not all(odds):  # en el marcador vienen como moneyLine de cada equipo
        odds = [_am((o.get("homeTeamOdds") or {}).get("moneyLine")), _am((o.get("drawOdds") or {}).get("moneyLine")),
                _am((o.get("awayTeamOdds") or {}).get("moneyLine"))]
    line = str(pick(tot, "over").get("line") or "").lstrip("ou")
    ou = [_am(pick(tot, "over").get("odds")), _am(pick(tot, "under").get("odds"))] if line == "2.5" else None
    try:
        ah = [float(pick(sp, "home").get("line")), _am(pick(sp, "home").get("odds")), _am(pick(sp, "away").get("odds"))]
    except (TypeError, ValueError):
        ah = None
    return {"odds": odds if all(odds) else None, "ou": ou if ou and all(ou) else None,
            "ah": ah if ah and all(ah[1:]) else None}


def espn_match(s, h, a):
    """Lo que se guarda de un partido terminado a partir de su ficha de ESPN."""
    comp = s["header"]["competitions"][0]
    side = {c["homeAway"]: c for c in comp["competitors"]}
    box = {t["team"]["displayName"]: t for t in (s.get("boxscore") or {}).get("teams", [])}

    def stat(team, name):
        for x in (box.get(team) or {}).get("statistics", []):
            if x.get("name") == name:
                try:
                    return round(float(x.get("displayValue")))
                except (TypeError, ValueError):
                    return None
        return None

    ht = [_int(((side[x].get("linescores") or [{}])[0]).get("displayValue"), None) for x in ("home", "away")]
    rec = {"date": comp.get("date") or s["header"].get("date"), "h": h, "a": a,
           "hg": _int(side["home"].get("score")), "ag": _int(side["away"].get("score")),
           "g1": ht if None not in ht else None, **espn_odds((s.get("odds") or [None])[0])}
    hn, an = side["home"]["team"]["displayName"], side["away"]["team"]["displayName"]
    for k, name in ESPN_STATS.items():
        v = [stat(hn, name), stat(an, name)]
        rec[k] = v if None not in v else None
    return rec


def espn_competition(key, L, warn):
    """Partidos de una competición de ESPN (fase liga de la Champions): jugados con estadísticas y cuotas de cierre de
    DraftKings; pendientes con fecha, hora y, si ya las hay, cuotas. Devuelve (jugados, calendario, cuotas, horarios).
    Todo se guarda en partidos_<liga>.json: un partido terminado no se vuelve a pedir, un día ya jugado tampoco, los días
    futuros se repasan cada seis horas y las cuotas de los próximos ocho días, también cada seis horas."""
    cache_p = p_out(f"partidos_{key}.json")
    cache = jload(cache_p, {}) or {}
    P, S, Dd, O = (cache.get(x) or {} for x in ("played", "sched", "dates", "odds"))
    alias = {_nz(k): k for k in L["names"]}
    canon = lambda n: alias.get(_nz(n), n)
    now = datetime.now(timezone.utc)
    stale = lambda ts, hours: not ts or (now - datetime.fromisoformat(ts)).total_seconds() > hours * 3600
    md, base, asked, fails = L["md_dates"], L["espn"], 0, 0
    lim = date.fromisoformat(TODAY) + timedelta(days=8)
    for day in sorted(md):
        dd, c = date.fromisoformat(day), Dd.get(day) or {}
        past = dd < date.fromisoformat(TODAY)
        if (past and c.get("all") and c.get("f", "") > day) or (not past and not stale(c.get("t"), 6)):
            continue
        asked += 1
        try:
            sb = json.loads(read(ENV(f"ESPN_{key.upper()}_{day.replace('-', '')}") or f"{base}/scoreboard?dates={day.replace('-', '')}")
                            or "null")
        except ValueError:
            sb = None
        if not isinstance(sb, dict):
            fails += 1
            continue
        allc = True
        for e in sb.get("events") or []:
            try:
                comp = e["competitions"][0]
                side = {x["homeAway"]: x for x in comp["competitors"]}
                h, a = canon(side["home"]["team"]["displayName"]), canon(side["away"]["team"]["displayName"])
            except (KeyError, IndexError, TypeError):
                continue
            done = bool(((e.get("status") or {}).get("type") or {}).get("completed"))
            allc &= done
            S[e["id"]] = {"date": e.get("date"), "h": h, "a": a, "done": done}
            if not done and (comp.get("odds") or [None])[0]:
                O[e["id"]] = {"t": now.isoformat(timespec="minutes"), **espn_odds(comp["odds"][0])}
        Dd[day] = {"f": TODAY, "t": now.isoformat(timespec="minutes"), "all": allc and bool(sb.get("events"))}
        time.sleep(0.3)
    for eid, e in S.items():
        need = (e["done"] and eid not in P) or (
            not e["done"] and e.get("date") and date.fromisoformat(e["date"][:10]) <= lim and stale((O.get(eid) or {}).get("t"), 6))
        if not need:
            continue
        asked += 1
        try:
            sm = json.loads(read(ENV(f"ESPN_{key.upper()}_EV_{eid}") or f"{base}/summary?event={eid}") or "null")
        except ValueError:
            sm = None
        if not isinstance(sm, dict):
            fails += 1
            continue
        try:
            if e["done"]:
                P[eid] = espn_match(sm, e["h"], e["a"])
            else:
                O[eid] = {"t": now.isoformat(timespec="minutes"), **espn_odds((sm.get("odds") or [None])[0])}
        except (KeyError, IndexError, TypeError) as ex:
            warn.append(f"Partido {e['h']}-{e['a']} de ESPN sin datos completos ({type(ex).__name__}).")
        time.sleep(0.3)
    if asked and fails == asked:
        warn.append("No se pudo leer ESPN; se usan los últimos datos guardados.")
    if asked > fails:
        write(cache_p, json.dumps({"played": P, "sched": S, "dates": Dd, "odds": O}, ensure_ascii=False, separators=(",", ":")))
    if not P and not S:
        raise SystemExit("Sin datos de ESPN para esta competición.")

    def local(ts):
        t = madrid_time(datetime.fromisoformat(ts.replace("Z", "+00:00")))
        return t.date().isoformat(), t.strftime("%H:%M")

    def jornada(d):
        return md.get(d) or max([v for x, v in md.items() if x <= d] or [1])

    played, cal, fx, times = [], [], {}, {}
    for eid, r in P.items():
        d, tm = local(r["date"])
        m = {"date": d, "time": tm, "h": canon(r["h"]), "a": canon(r["a"]), "hg": r["hg"], "ag": r["ag"], "j": jornada(d),
             "odds": r.get("odds"), "ou": r.get("ou"), "ref": None, "xg": None, "g1": r.get("g1")}
        for k in ESPN_STATS:
            m[k] = r.get(k)
        played.append(m)
    played.sort(key=lambda m: (m["date"], m["time"], m["h"]))
    for eid, e in S.items():
        if not e.get("date"):
            continue
        d, tm = local(e["date"])
        cal.append([jornada(d), d, e["h"], e["a"]])
        if not e["done"]:
            times[(e["h"], e["a"])] = (d, tm)
            o = O.get(eid) or {}
            if o.get("odds"):
                fx[(e["h"], e["a"])] = {"date": d, "time": tm, "odds": o["odds"], "ou": o.get("ou"), "ah": o.get("ah"), "ref": None}
    unknown = sorted({t for m in played for t in (m["h"], m["a"])} - set(L["names"]))
    if unknown:
        warn.append("Equipos de ESPN sin traducir: " + ", ".join(unknown))
    return played, sorted(cal), fx, times


# ----------------------------------------------------------------- novedades: bajas, dudas y titulares
AV_ST = {"biwenger": {"injured": "lesionado", "doubt": "duda", "sanctioned": "sancionado", "warned": "apercibido"},
         "fpl": {"i": "lesionado", "d": "duda", "s": "sancionado", "n": "no disponible"}}
POS4 = {1: "POR", 2: "DEF", 3: "MED", 4: "DEL"}
NEWS_WORDS = {"es": "(lesión OR lesiones OR baja OR bajas OR convocatoria OR duda OR sancionado)",
              "en": '(injury OR injuries OR "team news" OR suspended OR doubt)'}
NEWS_LOC = {"es": "hl=es&gl=ES&ceid=ES:es", "en": "hl=en-GB&gl=GB&ceid=GB:en"}
NEWS_NOISE = re.compile(r"femenin|jugadora|women|wsl|sub-?\d|\bu-?\d\d\b|filial|juvenil|federaci|academy|youth|cantera|"
                        r"bilbao athletic|sevilla atl[eé]tico|castilla|mestalla|\bsanse\b|promesas|celta fortuna|"
                        r"atl[eè]tic\b|atl[eé]tico madrile|villarreal b\b|betis deportivo|real sociedad b\b|fabril|ilicitano", re.I)


# Tipos de evento de cada jugador en los partidos de Biwenger (comprobados con los marcadores, los cambios y los 11 titulares
# de cada equipo en las 11 primeras jornadas): 1 gol, 2 gol de penalti, 3 asistencia, 4 sale sustituido, 5 entra desde el
# banquillo, 9 gol en propia puerta (no cuenta como suyo), 14 se lesiona en el partido.
BW_GOAL, BW_ASSIST, BW_OFF, BW_ON, BW_INJ = (1, 2), 3, 4, 5, 14


def _int(x, d=0):
    try:
        return int(float(x))
    except (TypeError, ValueError):
        return d


def bw_line(rep):
    """Lo que hizo un jugador en un partido de Biwenger: [id, titular, minutos, goles, asistencias, se lesionó]."""
    ev = [e for e in rep.get("events") or [] if isinstance(e, dict)]
    ty = [e.get("type") for e in ev]
    on = next((_int(e.get("metadata")) for e in ev if e.get("type") == BW_ON), None)
    off = next((_int(e.get("metadata"), 90) for e in ev if e.get("type") == BW_OFF), None)
    mins = min(90 if off is None else off, 90) - (0 if on is None else min(on, 90))
    return [rep["player"]["id"], int(on is None), max(mins, 1), sum(ty.count(k) for k in BW_GOAL), ty.count(BW_ASSIST),
            int(BW_INJ in ty)]


def bw_games(key, L, rounds, warn):
    """Partidos terminados de Biwenger con lo que hizo cada jugador: {id: {"d": fecha, "t": [[id del equipo, [líneas]], ...]}}.
    Se guardan en jugadores_<liga>.json: una jornada ya no se vuelve a pedir cuando han pasado dos días desde su último partido."""
    cache_p = p_out(f"jugadores_{key}.json")
    cache = jload(cache_p, {}) or {}
    G, R = cache.get("games") or {}, cache.get("rounds") or {}
    asked = fails = 0
    for r in rounds:
        rid = str(r.get("id") or "") if isinstance(r, dict) else ""
        c = R.get(rid) or {}
        if not rid or r.get("status") == "pending" or (c.get("st") == "finished" and c.get("f", "") >= c.get("fz", "9")):
            continue
        asked += 1
        txt = read(ENV("BW_ROUND_" + rid) or L["avail"]["rounds"].format(rid), required=False)
        try:
            rd = (json.loads(txt) or {}).get("data") if txt else None
        except (ValueError, AttributeError):
            rd = None
        if not isinstance(rd, dict):
            fails += 1
            continue
        last = 0
        for g in rd.get("games") or []:
            if not isinstance(g, dict) or g.get("status") != "finished" or not g.get("id"):
                continue
            G[str(g["id"])] = {"d": _int(g.get("date")), "t": [
                [(g.get(s) or {}).get("id"), [bw_line(x) for x in (g.get(s) or {}).get("reports") or []
                                               if isinstance(x, dict) and (x.get("player") or {}).get("id")]]
                for s in ("home", "away")]}
            last = max(last, _int(g.get("date")))
        fz = (datetime.fromtimestamp(last, timezone.utc).date() + timedelta(days=2)).isoformat() if last else "9"
        R[rid] = {"st": rd.get("status"), "f": TODAY, "fz": fz}
        time.sleep(0.5)
    if asked and fails == asked:
        warn.append(f"No se pudieron leer los partidos de {L['avail']['name']}; los datos de los jugadores pueden no estar al día.")
    if asked > fails:
        write(cache_p, json.dumps({"games": G, "rounds": R}, ensure_ascii=False, separators=(",", ":")))
    return G


def bw_season(G, team_of_id):
    """Temporada de cada jugador en su equipo: {(equipo, id): [titularidades, partidos, minutos, goles, asistencias]},
    partidos de cada equipo y, de su último partido, quién jugó (1) y quién se lesionó en él (2)."""
    P, games = {}, {}
    for g in G.values():
        for tid, lines in g.get("t") or []:
            t = team_of_id(tid)
            if not t:
                continue
            games.setdefault(t, []).append((g.get("d") or 0, lines))
            for pid, st, mins, gl, asi, _ in lines:
                r = P.setdefault((t, pid), [0, 0, 0, 0, 0])
                for k, v in enumerate((st, 1, mins, gl, asi)):
                    r[k] += v
    last = {t: {ln[0]: 2 if ln[5] else 1 for ln in max(v, key=lambda x: x[0])[1]} for t, v in games.items()}
    return P, {t: len(v) for t, v in games.items()}, last


def fpl_recent(L, data):
    """Minutos de cada jugador en las dos últimas jornadas del Fantasy, de la más reciente a la anterior."""
    evs = sorted((e for e in data.get("events") or [] if isinstance(e, dict) and (e.get("finished") or e.get("is_current"))),
                 key=lambda e: e.get("id") or 0)
    out = []
    for e in reversed(evs[-2:]):
        txt = read(ENV(f"FPL_LIVE_{e['id']}") or L["avail"]["live"].format(e["id"]), required=False)
        try:
            el = (json.loads(txt) or {}).get("elements") if txt else None
        except (ValueError, AttributeError):
            el = None
        if el:
            out.append({x["id"]: _int((x.get("stats") or {}).get("minutes")) for x in el if isinstance(x, dict) and "id" in x})
    return out


def availability(key, L, teams, played, warn):
    """Bajas, dudas y sancionados de cada equipo, con lo que ha jugado cada uno esta temporada. Devuelve (bajas, equipos):
    bajas = {equipo: [[jugador, puesto, estado, detalle, clave, % de jugar, titularidades, minutos, goles, asistencias, último]]};
      «clave»: entre los 11 más valiosos de su equipo en el juego de fantasy; «último»: 2 si se lesionó en el último partido de
      su equipo, 1 si lo jugó, 0 si no lo jugó, None si no se sabe (sin datos de partidos, la fila acaba en «% de jugar»);
    equipos = {equipo: {"n": partidos, "g": goles de sus jugadores, "mg": más goles de un jugador, "kg": cuántos los tienen,
      "ma": más asistencias, "ka": cuántos las tienen}}."""
    a = L.get("avail")
    if not a:
        return None
    txt = read(ENV("AVAIL_" + key.upper()) or a["url"], required=False)
    try:
        data = json.loads(txt) if txt else None
    except ValueError:
        data = None
    if not data:
        warn.append(f"No se pudieron leer las bajas de {a['name']}; se muestran las últimas guardadas.")
        return None
    inv = {v: k for k, v in L["names"].items()}
    inv.update(L.get("avail_names", {}))
    team_of = lambda n: inv.get(n) or (n if n in teams else None)
    ST, unknown, tm = AV_ST[a["src"]], set(), {}
    # filas: (equipo, jugador, puesto, estado, detalle, precio, % de jugar, [titular., partidos, minutos, goles, asist.] o None, último)
    rows = []
    if a["src"] == "biwenger":
        d = data.get("data") or {}
        tn = {str(k): (v or {}).get("name") for k, v in (d.get("teams") or {}).items()}
        tid_of = lambda tid: team_of(tn.get(str(tid)))
        G = {}
        if a.get("rounds"):
            try:
                G = bw_games(key, L, (d.get("season") or {}).get("rounds") or [], warn)
            except Exception as e:  # noqa: BLE001  (sin los partidos, las bajas se muestran igual)
                warn.append(f"No se pudieron preparar los datos de los jugadores de {a['name']}: {e}")
        SP, NG, LAST = bw_season(G, tid_of)
        for t, n in NG.items():
            tm[t] = {"n": n, "g": sum(v[3] for (tt, _), v in SP.items() if tt == t)}
        for p in (d.get("players") or {}).values():
            t = tid_of(p.get("teamID"))
            if not t:
                if tn.get(str(p.get("teamID"))):
                    unknown.add(tn[str(p.get("teamID"))])
                continue
            have = t in NG
            rows.append((t, p.get("name"), p.get("position"), p.get("status"), p.get("statusInfo"), p.get("fantasyPrice") or 0,
                         None, (SP.get((t, p.get("id"))) or [0, 0, 0, 0, 0]) if have else None,
                         (LAST.get(t) or {}).get(p.get("id"), 0) if have else None))
    else:
        tn = {t["id"]: t["name"] for t in data.get("teams", [])}
        els = [e for e in data.get("elements", []) if e.get("status") != "u"]  # «u»: ya no está en el club
        recent = []
        if a.get("live"):
            try:
                recent = fpl_recent(L, data)
            except Exception as e:  # noqa: BLE001
                warn.append(f"No se pudieron leer los minutos de la última jornada del {a['name']}: {e}")
        ncsv = {}
        for m in played:
            for t in (m["h"], m["a"]):
                ncsv[t] = ncsv.get(t, 0) + 1
        by_t = {}
        for e in els:
            t = team_of(tn.get(e.get("team")))
            if t:
                by_t.setdefault(t, []).append(e)
            elif tn.get(e.get("team")):
                unknown.add(tn[e.get("team")])
        for t, es in by_t.items():
            # último partido del equipo: la jornada más reciente en la que alguno de sus jugadores tuvo minutos
            lastmin = next((mm for mm in recent if any(mm.get(e["id"], 0) > 0 for e in es)), None)
            tm[t] = {"n": max([ncsv.get(t, 0)] + [_int(e.get("starts")) for e in es]),
                     "g": sum(_int(e.get("goals_scored")) for e in es)}
            for e in es:
                rows.append((t, e.get("web_name"), e.get("element_type"), e.get("status"), e.get("news"), e.get("now_cost") or 0,
                             e.get("chance_of_playing_next_round"),
                             [_int(e.get("starts")), None, _int(e.get("minutes")), _int(e.get("goals_scored")), _int(e.get("assists"))],
                             None if lastmin is None else int(lastmin.get(e["id"], 0) > 0)))
    by = {}
    for r in rows:
        by.setdefault(r[0], []).append(r)
    out = {}
    for t, ps in by.items():
        ps.sort(key=lambda r: -r[5])
        withs = [r[7] for r in ps if r[7] is not None]
        if t in tm and withs:
            mg, ma = max(s[3] for s in withs), max(s[4] for s in withs)
            tm[t].update(mg=mg, kg=sum(s[3] == mg for s in withs), ma=ma, ka=sum(s[4] == ma for s in withs))
        for rank, (_, name, pos, st, info, price, ch, sp, last) in enumerate(ps):
            s_ = ST.get(st)
            if s_ and name:
                row = [name, POS4.get(pos, ""), s_, (info or "").strip(), rank < 11, ch]
                if sp is not None and t in tm:
                    row += [sp[0], sp[2], sp[3], sp[4], last]
                out.setdefault(t, []).append(row)
    if unknown:
        warn.append(f"Equipos de {a['name']} sin traducir: " + ", ".join(sorted(unknown)))
    return out, tm


def headlines(key, L, team):
    """Titulares de los últimos tres días sobre bajas y convocatorias del equipo (Google News): [[titular, medio, fecha, enlace]]."""
    q = (L.get("news_q") or {}).get(team)
    if not q:
        return None
    lang = L.get("news_lang", "es")
    url = ("https://news.google.com/rss/search?q=" + urllib.parse.quote(f'"{q}" {NEWS_WORDS[lang]} when:3d') + "&" + NEWS_LOC[lang])
    txt = read(ENV("NEWS_FILE_" + key.upper()) or url, required=False)
    if not txt or "<!ENTITY" in txt or len(txt) > 3_000_000:  # sin entidades: nada de XML que se expanda
        return None
    try:
        root = ET.fromstring(txt)
    except ET.ParseError:
        return None
    out, seen = [], set()
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        src_el = it.find("source")
        src = (src_el.text or "").strip() if src_el is not None and src_el.text else ""
        if src and title.endswith(" - " + src):
            title = title[: -len(src) - 3].strip()
        link = (it.findtext("link") or "").strip()
        if not title or not link.startswith("https://") or NEWS_NOISE.search(title) or title.lower() in seen:
            continue
        try:
            dt = email.utils.parsedate_to_datetime(it.findtext("pubDate") or "")
            when = madrid_time(dt.astimezone(timezone.utc)).strftime("%Y-%m-%dT%H:%M")
        except (TypeError, ValueError):
            when = ""
        seen.add(title.lower())
        out.append([title[:220], src[:60], when, link[:600]])
    out.sort(key=lambda x: x[2], reverse=True)
    return out[:6]


def availability_reuse(L):
    """Bajas de una competición entre ligas (Champions) a partir de las ya descargadas para LaLiga y la Premier, con
    los nombres de equipo de la competición. Las sanciones y los apercibimientos de liga no cuentan en la Champions, así
    que se quitan; «último partido» también: se refiere al último partido de su liga."""
    out, tm, gens = {}, {}, []
    for lk, names in L["avail"]["from"].items():
        c = jload(p_out(f"novedades_{lk}.json"), {}) or {}
        if c.get("avail_gen"):
            gens.append(c["avail_gen"])
        for src, dst in names.items():
            if src in (c.get("avail") or {}):
                out[dst] = [r[:10] + [None] if len(r) > 10 else r for r in c["avail"][src] if r[2] not in ("sancionado", "apercibido")]
            if src in (c.get("tm") or {}):
                tm[dst] = c["tm"][src]
    return (out, tm, min(gens)) if gens else None


def team_news(key, L, teams, played, pend, warn):
    """Bajas (con lo que ha jugado cada uno) y titulares de los equipos con partido en los próximos ocho días.
    Si una fuente falla, se usa lo último guardado."""
    cache_p = p_out(f"novedades_{key}.json")
    cache = jload(cache_p, {}) or {}
    lim = (date.fromisoformat(TODAY) + timedelta(days=8)).isoformat()
    soon = sorted({t for f in pend if TODAY <= f["date"] <= lim for t in (f["h"], f["a"])})
    reuse = (L.get("avail") or {}).get("src") == "reuse"
    av = availability_reuse(L) if reuse else availability(key, L, teams, played, warn)
    out = {"avail": av[0] if av is not None else cache.get("avail", {}), "tm": av[1] if av is not None else cache.get("tm", {}),
           "avail_gen": (av[2] if reuse else TODAY) if av is not None else cache.get("avail_gen"),
           "news": {}, "news_gen": {}, "news_ts": {}}
    # GitHub a veces junta varias ejecuciones seguidas: los titulares de menos de 90 minutos no se vuelven a pedir
    now = datetime.now(timezone.utc)
    fails = asked = 0
    for t in soon:
        ts = (cache.get("news_ts") or {}).get(t)
        try:
            fresh = bool(ts) and t in (cache.get("news") or {}) and (now - datetime.fromisoformat(ts)).total_seconds() < 5400
        except (TypeError, ValueError):
            fresh = False
        if fresh:
            out["news"][t], out["news_gen"][t], out["news_ts"][t] = cache["news"][t], (cache.get("news_gen") or {}).get(t), ts
            continue
        asked += 1
        h = headlines(key, L, t)
        if h is None:
            fails += 1
            h, g, ts = (cache.get("news") or {}).get(t, []), (cache.get("news_gen") or {}).get(t), ts
        else:
            g, ts = TODAY, now.isoformat(timespec="minutes")
        out["news"][t], out["news_gen"][t], out["news_ts"][t] = h, g, ts
        time.sleep(1)
    if asked and fails == asked:
        warn.append("No se pudieron leer los titulares; se muestran los últimos guardados.")
    write(cache_p, json.dumps(out, ensure_ascii=False, indent=1))
    return out


def pending_list(cal, played_keys, fx, over, ofmap, tsmap=None, fx_src=3):
    """Partidos pendientes y de dónde sale su fecha, de más a menos prioridad: 3 = football-data (con cuotas),
    4 = fechas y horas anunciadas (TheSportsDB o ESPN), 2 = corregida a mano, 1 = calendario abierto, 0 = calendario oficial.
    fx_src: fuente que se anota en los partidos con cuotas (4 en las competiciones de ESPN, cuyas cuotas no fijan la fecha)."""
    out = []
    for j, d, h, a in cal:
        if (h, a) in played_keys:
            continue
        f = fx.get((h, a)) or {}
        date_, tm, src = d, "", 0
        if (h, a) in ofmap:
            date_, tm = ofmap[(h, a)]
            src = 1
        o = over.get(model.mkey(h, a))
        if o:  # corrección a mano: "AAAA-MM-DD" o "AAAA-MM-DD HH:MM" (hora española)
            date_, tm = (str(o).split(" ", 1) + [""])[:2]
            src = 2
        t = (tsmap or {}).get((h, a))
        if t:
            date_, tm, src = t[0], t[1], 4
        if f:
            date_, tm, src = f["date"], f["time"], fx_src
        out.append({"j": j, "date": date_, "cal": d, "time": tm, "h": h, "a": a, "src": src,
                    "odds": f.get("odds"), "ou": f.get("ou"), "ah": f.get("ah"), "ref": f.get("ref")})
    return sorted(out, key=lambda f: (f["date"], f["time"], f["j"], f["h"]))


# ----------------------------------------------------------------- exportación
def rnd(x, n=3):
    return None if x is None else round(x, n)


def rdict(d, n=4):
    return {k: (round(v, n) if isinstance(v, float) else v) for k, v in (d or {}).items()} if d else d


def export_glm(p, extra=()):
    out = {k: round(p[k], 5) for k in ["mu", "eta", "vh0", "va0", "phi", "sa", "sd", *extra]}
    for k in ("a", "d", "va", "vd"):
        out[k] = [round(x, 5) for x in p[k]]
    return out


def trends_live(played, pend, pos, sms, reff):
    """Tendencias claras de los partidos que se muestran en la página (los de fecha pasada sin resultado y las dos
    próximas jornadas), con todos los partidos jugados y la clasificación actual."""
    up = [f for f in pend if f["date"] >= TODAY]
    js = []
    for f in up:
        if f["j"] not in js:
            js.append(f["j"])
    js = js[:2]
    first = up[0]["date"] if up else None
    show = [f for f in pend if f["date"] < TODAY] + [f for f in up if f["j"] in js or f["date"] == first]
    out = []
    for f in show:
        out += [(f, c) for c in model.trend_candidates(played, pos, sms, f["h"], f["a"],
                                                        ref=reff.get(model.mkey(f["h"], f["a"])))]
    return out


def render(payload, L):
    def rd(name):
        with open(p_in(name), encoding="utf-8") as f:
            return f.read()
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).replace("</", "<\\/")
    html = rd("template.html")
    for ph, content in (("/*__CSS__*/", rd("style.css")), ("/*__APP__*/", rd("app.js")),
                        ("/*__DATA__*/", "window.DATA=" + data + ";")):
        if ph not in html:
            raise SystemExit("La plantilla no tiene el marcador " + ph)
        html = html.replace(ph, content, 1)
    return html.replace("__TITLE__", L["title"]).replace("__LEAGUE__", L["name"])


def full_document(fragment):
    """GitHub Pages necesita un documento completo; el navegador coloca solo cada parte en su sitio."""
    return ('<!doctype html>\n<html lang="es">\n<meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">\n'
            + fragment + "\n</html>\n")


# ----------------------------------------------------------------- una liga
def build_league(key, L, fixtures_text):
    t0 = time.time()
    warn = []
    espn = L.get("source") == "espn"
    if espn:  # Champions: partidos, estadísticas, calendario y cuotas de ESPN
        played, cal, fx, tsmap = espn_competition(key, L, warn)
        ofmap = {}
        if not played:
            raise SystemExit("La competición aún no tiene partidos jugados; no se toca la página.")
    else:
        cal, ofmap = get_calendar(key, L, warn)
        jmap = {(c[2], c[3]): c[0] for c in cal}
        played = load_matches(read(ENV("CSV_" + key.upper()) or L["csv"]), jmap)
        if not played:
            raise SystemExit("El CSV no tiene partidos jugados; no se toca la página.")
    cal_teams = {c[2] for c in cal} | {c[3] for c in cal}
    teams = sorted({m["h"] for m in played} | {m["a"] for m in played} | cal_teams)
    unknown = sorted(t for t in teams if cal_teams and t not in cal_teams)
    if unknown:
        warn.append("Equipos del CSV que no están en el calendario: " + ", ".join(unknown))
    miss = sum(1 for m in played if (m["xg"] is None and L.get("xg", True)) or m["c"] is None)
    if miss:
        warn.append(f"{miss} partidos sin xG o sin estadísticas completas (se usan solo los datos disponibles)")
    if not espn:
        fx = load_fixtures(fixtures_text, L["div"])
    over = {k: v for k, v in jload(p_in(L["dates"]), {}).items() if not k.startswith("_")}
    pkeys = {(m["h"], m["a"]) for m in played}
    pend = pending_list(cal, pkeys, fx, over, ofmap, tsmap if espn else tsdb_schedule(L, cal, pkeys, warn), fx_src=4 if espn else 3)
    log = jload(p_out(L["log"]), {})
    prev_cfg = (log.get("learning") or [{}])[-1].get("cfg")

    # 1) el modelo elige su configuración con la prueba retrospectiva
    step = max(1, len(played) // 60)
    grid = GRID if L.get("xg", True) else GRID_NOXG
    chosen, res, why = model.select_config(played, teams, grid, prev_cfg if prev_cfg in {g[0] for g in grid} else None, step=step)
    cfg = res[chosen]["cfg"]
    wf = res[chosen]["wf"]
    gm = model.fit_goals(played, teams, cfg, ref=TODAY)
    sms = {k: model.fit_stat(played, teams, k) for k, _ in model.STATS}
    table = model.standings(played, teams, L["tiebreak"])
    pos = {r["t"]: r["pos"] for r in table}
    E = model.expectations(played, gm, sms)
    cross = {k: model.cross_tau_tested(played, E, k, pos) for k in model.CROSS_KEYS}
    # 2) cuánto pesa el modelo frente al mercado
    blend = model.learn_blend(wf)
    # 3) árbitros (solo si el CSV los trae)
    refx = {k: model.referee_effects(played, E, k, sms[k]["phi"]) for k in model.REF_KEYS if sms.get(k)}
    refx = {k: v for k, v in refx.items() if v}
    ref_bt = model.referee_backtest(played, teams) if refx else {}
    # el árbitro solo se aplica si en la prueba retrospectiva no empeora la predicción
    ref_on = {k for k in refx if (ref_bt.get(k) or {}).get("d", 0.0) <= 0}
    reff = {}
    for f in pend:
        if f.get("ref") and refx:
            reff[model.mkey(f["h"], f["a"])] = {k: (v["refs"].get(f["ref"], {"f": 1.0})["f"] if k in ref_on else 1.0)
                                                for k, v in refx.items()}
    t1 = time.time()
    zones = L["zones"]
    sim = model.simulate(gm, teams, played, pend, sims=SIMS, rule=L["tiebreak"], ntop=zones["ucl"], nrel=zones["rel"],
                         neu=zones["ucl"] + zones["uel"])
    t2 = time.time()
    bt = model.backtest_summary(wf)
    variants = []
    for k, name, _ in grid:
        s = model.backtest_summary(res[k]["wf"]) if res[k]["wf"] else {}
        variants.append({"key": k, "name": name, "chosen": k == chosen, "d": rnd(res[k].get("d"), 4), "se": rnd(res[k].get("se"), 4),
                         **{q: rnd(s.get(q), 4) for q in ("n", "ll", "llm", "dll", "dse", "acc", "pd", "fd")}})
    wf_rows = []
    wfs = model.walk_forward_stats(played, teams, rows=wf_rows, market=bool(L.get("mstats")))
    # 4) cuánto fiarse del modelo frente a la media de la liga en cada estadística (prueba retrospectiva por equipo);
    #    desde aquí, todas las predicciones de estadísticas (registro, apuestas, tendencias y página) usan esa mezcla
    sw = model.learn_stat_weights(wf_rows)
    mkf = model.fit_market_stats(played, [k for k, _ in model.STATS]) if L.get("mstats") else {}
    for k, p in sms.items():
        if p:
            p["lam"], p["avg"] = sw[k]["lam"], model.side_means(played, k)
            if k in mkf and sw[k].get("wk") is not None:  # con cuotas: mezcla de modelo, cuotas y media
                p["mk"], p["wm"], p["wk"] = mkf[k], sw[k]["wm"], sw[k]["wk"]
    try:
        news = team_news(key, L, teams, played, pend, warn)
    except Exception as e:  # noqa: BLE001  (las novedades no deben tumbar la página)
        warn.append(f"No se pudieron preparar las novedades: {e}")
        news = None
    # apuestas del usuario (apuestas.json): se comprueban con los datos reales y con lo que daba el modelo
    mine = [b for b in jload(p_in("apuestas.json"), {}).get("apuestas", []) if b.get("liga", "laliga") == key]
    try:
        bets = model.evaluate_bets(mine, played, pend, teams, cfg, gm, sms, blend["a"] if blend.get("fit") else None) if mine else []
    except Exception as e:  # noqa: BLE001  (un error en las apuestas no debe tumbar la página)
        warn.append(f"No se pudieron evaluar las apuestas: {e}")
        bets = []
    for b in bets:
        if b.get("error"):
            warn.append(f"Apuesta {b['i'] + 1} ({b.get('texto', '')}): {b['error']}")
    trends_bt = model.trend_backtest(played, teams)
    trends_flex = model.trend_backtest(played, teams, strict=False)["summ"]
    t3 = time.time()

    log = model.update_log(log, played, pend, gm, sms, wf, wfs, TODAY, blend=blend["a"] if blend.get("fit") else None, reff=reff)
    hist = [h for h in log.get("learning", []) if h.get("date") != TODAY]
    hist.append({"date": TODAY, "n": len(played), "cfg": chosen, "a": blend["a"], "fit": blend.get("fit", False),
                 "ll": rnd(res[chosen]["ll"], 4), "llm": rnd(blend.get("llm"), 4), "llb": rnd(blend.get("ll"), 4),
                 "lam": {k: v["lam"] for k, v in sw.items()}})
    log["learning"] = hist[-400:]
    write(p_out(L["log"]), json.dumps(log, ensure_ascii=False, indent=1, sort_keys=True))
    ev = model.evaluate_log(log, played)

    payload = build_payload(key, L, played, teams, pend, fx, table, gm, sms, E, cross, sim, bt, variants, ev, warn,
                            trends_bt, trends_live(played, pend, pos, sms, reff), trends_flex,
                            {"chosen": chosen, "why": why, "blend": blend, "hist": log["learning"], "refx": refx,
                             "ref_bt": ref_bt, "ref_on": ref_on, "reff": reff, "sw": sw}, bets, news)
    fragment = render(payload, L)
    write(p_out(L["out"]), full_document(fragment))
    if ART_DIR:
        write(os.path.join(ART_DIR, key + ".html"), fragment)
    print(f"OK {key}: {len(played)} partidos hasta {played[-1]['date']}, {len(pend)} pendientes, {len(fx)} con cuotas, "
          f"configuración «{chosen}» ({why}), peso del modelo frente al mercado {blend['a']:.2f}, "
          f"árbitros: {', '.join(k + ('' if k in ref_on else ' (sin aplicar)') for k in refx) or 'sin datos'}, "
          f"registro con {len(log['entries'])} predicciones, {len(bets)} apuestas. "
          f"Tiempos: modelos {t1 - t0:.1f}s, simulación {t2 - t1:.1f}s, pruebas {t3 - t2:.1f}s, total {time.time() - t0:.1f}s")
    for w in warn:
        print(f"Aviso {key}:", w)
    return {"ok": True, "n": len(played), "last": played[-1]["date"], "warn": warn}


def build_payload(key, L, played, teams, pend, fx, table, gm, sms, E, cross, sim, bt, variants, ev, warn,
                  trends_bt, trends_now, trends_flex, learn, bets=(), news=None):
    ti = {t: k for k, t in enumerate(teams)}
    M = []
    for m in played:
        row = [m["date"], m["time"], m["j"], ti[m["h"]], ti[m["a"]], m["hg"], m["ag"]]
        for k, *_ in STAT_COLS:
            v = m.get(k)
            row += [None, None] if v is None else [rnd(x, 2) for x in v]
        row += (m["odds"] or [None] * 3) + (m["ou"] or [None] * 2) + [m.get("ref")]
        M.append(row)
    keys = ["g", "g1", "xg", "s", "st", "c", "f", "y"]
    EX = [[rnd(x) for k in keys for x in (e.get(k) or [None, None])] for e in E]
    reff = learn["reff"]
    FX = []
    for f in pend:
        rf = reff.get(model.mkey(f["h"], f["a"])) or {}
        FX.append([f["j"], f["date"], f["time"], ti[f["h"]], ti[f["a"]], f["src"]] + (f["odds"] or [None] * 3)
                  + (f["ou"] or [None] * 2) + (f.get("ah") or [None] * 3) + [f.get("ref"), rnd(rf.get("y"), 4), rnd(rf.get("f"), 4)])
    CXQ = ("tf", "ta", "s2", "pf", "pa")
    # lam y avg: cuánto se fía el modelo de sí mismo en cada estadística y la media de la liga (local, visitante) hacia la que se acerca
    SM = {k: dict(export_glm(p, ("rr",)), **{q: rnd(cross[k].get(q), 5) for q in CXQ}, lam=p.get("lam"),
                  avg=[rnd(x, 4) for x in p["avg"]] if p.get("avg") else None,
                  **({"mk": {"h": p["mk"]["h"], "a": p["mk"]["a"]}, "wm": p["wm"], "wk": p["wk"]} if p.get("mk") else {}))
          for k, p in sms.items() if p}
    GM = dict(export_glm(gm, ("rho", "w")), cx={k: {q: rnd(cross[k].get(q), 5) for q in CXQ} for k in ("g", "g2")})
    SIM = [[rnd(s["mean"], 2), s["p10"], s["p90"], rnd(s["ch"], 4), rnd(s["t4"], 4), rnd(s["t6"], 4),
            rnd(s["rel"], 4), [rnd(x, 4) for x in s["pos"]]] for s in sim]
    TB = [{**{k: r[k] for k in ("pos", "pj", "w", "d", "l", "gf", "ga", "pts", "xn", "form")},
           "t": ti[r["t"]], "xpts": round(r["xpts"], 2)} for r in table]
    rows = [{**{k: r[k] for k in ("j", "d", "hg", "ag", "o", "bf", "made", "o25", "tot", "st", "fs", "bbp", "rg")},
             "h": ti[r["h"]], "a": ti[r["a"]], "p": r["p"], "pc": r.get("pc"),
             "mk": [round(x, 4) for x in r["mk"]] if r["mk"] else None,
             "bet": r.get("bet"), "betc": r.get("betc"), **({"tsr": 1} if r.get("tsr") else {})} for r in ev["rows"]]
    LOG = {"n": ev["n"], "nreal": ev["nreal"], "all": rdict(ev["all"]), "real": rdict(ev["real"]), "comb": rdict(ev.get("comb")),
           "calib": ev["calib"], "by_j": [rdict(a) for a in ev["by_j"]], "bets": ev.get("bets"), "betsc": ev.get("betsc"),
           "stats": ev["stats"], "rows": rows}
    T2 = lambda c: {"side": c["side"], "k": c["k"], "over": c["over"], "tier": c["tier"], "L": c["L"]}
    TB_TR = None
    if trends_bt:
        TB_TR = {"summ": {k: rdict(s) for k, s in trends_bt["summ"].items()},
                 "cases": [{**T2(c), "d": c["d"], "h": ti[c["h"]], "a": ti[c["a"]], "obs": c["obs"], "hit": c["hit"], "pm": rnd(c["pm"], 4)}
                           for c in sorted(trends_bt["cases"], key=lambda c: c["d"], reverse=True)]}
    TR = [{**T2(c), "j": f["j"], "d": f["date"], "h": ti[f["h"]], "a": ti[f["a"]], "m": rnd(c["m"], 3), "V": rnd(c["V"], 3),
           "pm": rnd(c["pm"], 4), "rf": rnd(c.get("rf"), 4), "ref": f.get("ref") if c.get("rf") else None,
           "series": c["series"], "cross": c["cross"], "same": c["same"]} for f, c in trends_now]
    b = learn["blend"]
    REF = {k: {"tau": rnd(v["tau"], 4), "bt": rdict(learn["ref_bt"].get(k)), "on": k in learn["ref_on"],
               "refs": sorted([[r, rnd(x["f"], 3), x["n"], rnd(x["o"], 1), rnd(x["e"], 1)] for r, x in v["refs"].items()],
                              key=lambda z: -z[1])} for k, v in learn["refx"].items()}
    others = [{"key": k, "name": x["name"], "url": SITE + ("" if x["out"] == "index.html" else x["out"])} for k, x in LEAGUES.items()]
    return {
        "meta": {"gen": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"), "today": TODAY,
                 "last": played[-1]["date"], "n": len(played), "ver": model.VERSION, "fx": len(fx),
                 "pend": len(pend), "sims": len(sim) and SIMS, "warn": warn,
                 "league": key, "name": L["name"], "title": L["title"], "zones": L["zones"],
                 "tiebreak": L["tiebreak_text"], "cards_note": L.get("cards_note"), "leagues": others,
                 "sources": L["sources"], "cal_label": L["cal_label"], "cal_fallback": L["cal_fallback"],
                 "refs": bool(learn["refx"]), "zone_names": L.get("zone_names"), "data_note": L.get("data_note"),
                 "xg": L.get("xg", True), "odds_src": "DraftKings" if L.get("source") == "espn" else "football-data",
                 "mstats": bool(L.get("mstats"))},
        "teams": teams, "names": [L["names"].get(t, t) for t in teams], "short": [L["short"].get(t, t[:3].upper()) for t in teams],
        "M": M, "E": EX, "fx": FX, "table": TB, "gm": GM, "sm": SM, "sim": SIM,
        "bt": {**rdict({k: v for k, v in bt.items() if k not in ("calib", "by_j", "ou")}),
               "calib": bt.get("calib"), "by_j": [rdict(a) for a in bt.get("by_j", [])], "ou": bt.get("ou")},
        "var": variants, "log": LOG, "tb": TB_TR, "tr": TR,
        "tbf": {k: rdict(s) for k, s in (trends_flex or {}).items()},
        "learn": {"chosen": learn["chosen"], "why": learn["why"],
                  "blend": {**rdict({q: v for q, v in b.items() if q != "curve"}), "curve": b.get("curve")},
                  "hist": [rdict(h) for h in learn["hist"][-120:]], "ref": REF,
                  "sw": {k: rdict(v) for k, v in (learn.get("sw") or {}).items()}},
        "pl": jload(p_in(L["players"]), {}).get("teams", {}) if L.get("players") else {},
        "bets": [{**b, "h": ti.get(b.get("h")), "a": ti.get(b.get("a"))} for b in bets],
        "news": {"src": (L.get("avail") or {}).get("name"), "lang": L.get("news_lang", "es"), "avail_gen": news.get("avail_gen"),
                 "reuse": (L.get("avail") or {}).get("src") == "reuse",
                 "cov": sorted(ti[t] for names in ((L.get("avail") or {}).get("from") or {}).values() for t in names.values() if t in ti)
                 if (L.get("avail") or {}).get("src") == "reuse" else None,
                 "out": {ti[t]: v for t, v in (news.get("avail") or {}).items() if t in ti},
                 "tm": {ti[t]: v for t, v in (news.get("tm") or {}).items() if t in ti},
                 "head": {ti[t]: v for t, v in (news.get("news") or {}).items() if t in ti},
                 "head_gen": {ti[t]: v for t, v in (news.get("news_gen") or {}).items() if t in ti}} if news else None,
    }


# ----------------------------------------------------------------- principal
def main():
    fixtures_text = read(FIX_SRC, required=False)
    status = jload(p_out("estado.json"), {})
    ok_any = False
    for key, L in LEAGUES.items():
        if ONLY and key not in ONLY:
            continue
        try:
            st = build_league(key, L, fixtures_text)
            ok_any = True
        except BaseException as e:  # noqa: BLE001  (una liga que falla no debe tumbar a las demás)
            traceback.print_exc()
            st = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            print(f"ERROR {key}: {st['error']}")
        status[key] = {**st, "gen": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")}
    write(p_out("estado.json"), json.dumps(status, ensure_ascii=False, indent=1))
    if not ok_any:
        raise SystemExit("No se pudo generar ninguna liga.")


if __name__ == "__main__":
    main()
