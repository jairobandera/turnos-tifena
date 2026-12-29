"""Reglas de negocio: horarios, descansos, horas de 4, validación y reporte mensual.

Convención de turnos del día D:
  T3 Noche  : 22:00 de D-1 -> 06:00 de D   (por eso va primero en la planilla)
  T1 Mañana : 06:00 -> 14:00 de D
  T2 Tarde  : 14:00 -> 22:00 de D
Rotación "para atrás": Mañana -> Noche -> Tarde -> Mañana.
"""
from collections import defaultdict
from datetime import timedelta

from db import iso, parse_date, date_range, month_bounds, license_days

SHIFT_START = {"T3": -2, "T1": 6, "T2": 14}
SHIFT_NAME = {"T1": "Mañana", "T2": "Tarde", "T3": "Noche"}
NEXT_SHIFT = {"T1": "T3", "T3": "T2", "T2": "T1"}
POS_NAME = {"cajero": "Cajero", "shop": "Cajero Shop", "pistero": "Pistero", "auxiliar": "Auxiliar", "otro": "Otras tareas"}
DAY_NAMES = ["LUNES", "MARTES", "MIERCOLES", "JUEVES", "VIERNES", "SABADO", "DOMINGO"]


def libres_target(objetivo, dias_disponibles, dias_mes):
    """Libres que le corresponden: tope prorrateado por días sin licencia / mes incompleto."""
    if not dias_mes:
        return objetivo
    return int(objetivo * dias_disponibles / dias_mes + 0.5)


def license_conflicts(year, month, assignments, employees, licenses, today):
    """Gente con turnos asignados durante su licencia (de hoy en adelante): hay que reacomodar."""
    first, last = month_bounds(year, month)
    start = iso(max(first, parse_date(today)))
    lic = license_days(licenses)
    emp_by_id = {e["id"]: e for e in employees}
    hits = defaultdict(list)
    for a in assignments:
        if start <= a["date"] <= iso(last) and a["date"] in lic.get(a["employee_id"], ()):
            hits[a["employee_id"]].append(a)
    out = []
    for eid, lst in hits.items():
        lst.sort(key=lambda a: (a["date"], ["T3", "T1", "T2"].index(a["shift"])))
        dates = sorted({a["date"] for a in lst})
        name = emp_by_id.get(eid, {}).get("name", f"#{eid}")
        out.append({"kind": "licencia", "date": dates[0], "shift": lst[0]["shift"], "employee_id": eid, "name": name,
                    "from_position": lst[0]["position"], "to_position": None, "score": 5, "covers": [],
                    "dates": dates,
                    "reasons": [f"está de licencia y tiene {len(lst)} turno(s) asignado(s) entre el {fmt_day(dates[0])} y el {fmt_day(dates[-1])}"]})
    return out


def mostrar_auxiliares(settings):
    return bool((settings.get("filtros") or {}).get("mostrar_auxiliares", True))


def solo_auxiliar(e):
    """Empleado que sólo hace auxiliar (Silvia, Valeria, Fabiana)."""
    lv = {p for p, l in e["positions"].items() if l in ("principal", "suplente")}
    return bool(lv) and lv <= {"auxiliar"}


def libres_a_mano(e):
    """Trabaja todos los días que puede (salvo su día fijo): los demás libres los pone el encargado a mano."""
    return bool(e.get("libres_fijos")) and not e.get("jornalero")


def dia_libre_fijo(e, d):
    """¿Ese día lo tiene siempre libre? (ej. Silvia los domingos)"""
    return libres_a_mano(e) and e["libres_fijos"] == "domingo" and parse_date(d).weekday() == 6


def sin_auxiliares(settings, employees, assignments):
    """Con los auxiliares ocultos (los arma otra persona a mano): dotación sin auxiliar,
    sin los que sólo hacen auxiliar y sin los turnos de auxiliar. Con la casilla marcada, todo igual."""
    if mostrar_auxiliares(settings):
        return settings, employees, assignments
    solo = {e["id"] for e in employees if solo_auxiliar(e)}
    staffing = {s: {p: n for p, n in need.items() if p != "auxiliar"} for s, need in settings["staffing"].items()}
    return ({**settings, "staffing": staffing}, [e for e in employees if e["id"] not in solo],
            [a for a in assignments if a["position"] != "auxiliar"])


def suggest(year, month, assignments, employees, settings, today, only_encargado=None, licenses=(),
            extras=None, report=None):
    """Sugiere días (de hoy en adelante) en que conviene pasar a alguien a su puesto "ocasional"
    (ej. Soledad del spot a Auxiliar/limpieza) y quién podría cubrir su lugar.

    Prioridad 3: falta gente en el puesto ocasional en su mismo turno.
    Prioridad 2: hay un refuerzo en su mismo turno que sabe hacer su puesto (cambio sin dejar huecos).
    """
    if not mostrar_auxiliares(settings):
        settings, employees, assignments = sin_auxiliares(settings, employees, assignments)
        report = [r for r in (report or []) if r["employee_id"] in {e["id"] for e in employees}]
        out = suggest(year, month, assignments, employees, {**settings, "filtros": {"mostrar_auxiliares": True}}, today,
                      only_encargado, licenses, extras, report)
        return [x for x in out if x.get("to_position") != "auxiliar"]
    first, last = month_bounds(year, month)
    start = max(first, parse_date(today))
    staffing = settings["staffing"]
    emp_by_id = {e["id"]: e for e in employees}
    occasional = [(e, p) for e in employees if e["active"] for p, lvl in e["positions"].items() if lvl == "ocasional"]
    encargados = [e for e in employees if e["active"] and "otro" in e["positions"]
                  and (only_encargado is None or e["id"] == only_encargado)]
    lic_out = license_conflicts(year, month, assignments, employees, licenses, today) if licenses else []
    if not occasional and not encargados:
        return lic_out
    by_day = defaultdict(list)
    for a in assignments:
        by_day[a["date"]].append(a)
    lic = license_days(licenses or [])
    # quién tiene libres de sobra este mes (o es jornalero): puede venir a cubrir
    spare = {r["employee_id"] for r in (report or []) if r.get("jornalero") or r["libres"] > r["libres_objetivo"]}

    def free_covers(day, ds, s, p):
        """Gente libre ese día que sabe hacer el puesto p en el turno s y le sobran libres (o es jornalero)."""
        busy = {b["employee_id"] for b in day}
        return [o["name"] for o in employees
                if o["active"] and o["id"] in spare and o["id"] not in busy and ds not in lic.get(o["id"], ())
                and s in (o.get("shifts") or ["T3", "T1", "T2"]) and not dia_libre_fijo(o, ds)
                and o["positions"].get(p) in ("principal", "suplente")]

    out = []
    for d in date_range(start, last):
        ds = iso(d)
        day = by_day.get(ds, [])
        if not day:
            continue
        count = defaultdict(int)
        for a in day:
            count[(a["shift"], a["position"])] += 1

        def need_of(s, p):
            return staffing_for(staffing, extras, ds, s).get(p, 0)
        for e, p_to in occasional:
            best = None
            for a in day:
                if a["employee_id"] != e["id"] or a["position"] in (p_to, "otro") or a.get("locked"):
                    continue
                s, p_from = a["shift"], a["position"]
                need_to = need_of(s, p_to)
                if not need_to:
                    continue
                score, reasons = 0, []
                if count[(s, p_to)] < need_to:
                    score += 3
                    reasons.append(f"falta {POS_NAME[p_to]} a la {SHIFT_NAME[s].lower()}")
                covers = []
                for b in day:
                    other = emp_by_id.get(b["employee_id"])
                    if b["shift"] != s or b["employee_id"] == e["id"] or not other or b["position"] == "otro":
                        continue
                    is_extra = count[(s, b["position"])] > need_of(s, b["position"])
                    if is_extra and other["positions"].get(p_from) in ("principal", "suplente"):
                        covers.append(other["name"])
                libres_cover = free_covers(day, ds, s, p_from)
                if libres_cover and not covers:
                    score += 2
                    who = sorted(set(libres_cover))
                    reasons.append(f"{' o '.join(who)} {'está' if len(who) == 1 else 'están'} libre y le sobran libres: puede cubrir {POS_NAME[p_from]}")
                    covers = who
                elif covers:
                    score += 2
                    who = sorted(set(covers))
                    if len(who) == 1:
                        reasons.append(f"{who[0]} está de refuerzo y puede cubrir {POS_NAME[p_from]}")
                    else:
                        reasons.append(f"{', '.join(who[:-1])} o {who[-1]} están de refuerzo y pueden cubrir {POS_NAME[p_from]}")
                if score and covers and (best is None or score > best["score"]):
                    best = {"date": ds, "shift": s, "employee_id": e["id"], "name": e["name"],
                            "from_position": p_from, "to_position": p_to, "score": score,
                            "covers": sorted(set(covers)), "reasons": reasons}
            if best:
                out.append(best)
        # encargado de refuerzo (o con un refuerzo que lo cubre) -> a "otras tareas" (ej. corte de pasto)
        for e in encargados:
            if any(a["employee_id"] == e["id"] and a["position"] == "otro" for a in day):
                continue
            for a in day:
                if a["employee_id"] != e["id"] or a.get("locked"):
                    continue
                s, p = a["shift"], a["position"]
                need = need_of(s, p)
                covers = [emp_by_id[b["employee_id"]]["name"] for b in day
                          if b["shift"] == s and b["employee_id"] != e["id"] and b["employee_id"] in emp_by_id
                          and b["position"] != p and b["position"] != "otro"
                          and count[(s, b["position"])] > need_of(s, b["position"])
                          and emp_by_id[b["employee_id"]]["positions"].get(p) in ("principal", "suplente")]
                libres_cover = free_covers(day, ds, s, p)
                if count[(s, p)] > need:
                    reason = f"es refuerzo de {POS_NAME[p]}: sale de la lista sin dejar hueco"
                elif covers:
                    who = sorted(set(covers))
                    reason = f"{' o '.join(who)} {'está' if len(who) == 1 else 'están'} de refuerzo y {'puede' if len(who) == 1 else 'pueden'} cubrir {POS_NAME[p]}"
                elif libres_cover:
                    who = sorted(set(libres_cover))
                    covers = who
                    reason = f"{' o '.join(who)} {'está' if len(who) == 1 else 'están'} libre y le sobran libres: puede cubrir {POS_NAME[p]}"
                else:
                    continue
                out.append({"date": ds, "shift": s, "employee_id": e["id"], "name": e["name"], "from_position": p,
                            "to_position": "otro", "note": "Corte de pasto", "score": 2, "covers": sorted(set(covers)),
                            "reasons": [reason]})
                break
    for x in out:
        x.setdefault("kind", "puesto")
    out.sort(key=lambda x: (x["date"], x["to_position"] or ""))
    return lic_out + out


def shift_interval(d, shift, cl=()):
    """(inicio, fin) en horas absolutas. Con cierres usa el horario real; si el turno está cerrado, el normal."""
    w = shift_window(d, shift, cl) if cl else None
    if w:
        return w
    base = parse_date(d).toordinal() * 24 + SHIFT_START[shift]
    return base, base + 8


# ---------------- cierres de la estación ----------------
# Un cierre es {start: 'YYYY-MM-DDTHH:MM', end: ..., note, yearly}. Si un turno queda con menos de
# MIN_OPEN horas abiertas se considera cerrado y ese rato lo cubre el turno de al lado
# (ej. reabre 25/12 20:00 -> la noche entra a las 20:00 y hace 10 horas).
MIN_OPEN = 4


def _abs_hour(dt):
    d, t = dt.split("T")
    h, mi = t.split(":")[:2]
    return parse_date(d).toordinal() * 24 + int(h) + int(mi) / 60


def expand_closures(closures, start, end):
    """Cierres (incluidos los que se repiten todos los años) que tocan el rango -> [(inicio, fin, nota)]."""
    start, end = parse_date(start), parse_date(end)
    out = []
    for c in closures:
        s, e = c["start"], c["end"]
        try:
            if c.get("yearly"):
                gap = int(e[:4]) - int(s[:4])
                for y in range(start.year - 1, end.year + 2):
                    out.append((_abs_hour(f"{y}{s[4:]}"), _abs_hour(f"{y + gap}{e[4:]}"), c.get("note", "")))
            else:
                out.append((_abs_hour(s), _abs_hour(e), c.get("note", "")))
        except ValueError:
            continue  # 29/02 en año no bisiesto, etc.
    lo, hi = start.toordinal() * 24 - 48, (end.toordinal() + 2) * 24
    return [x for x in out if x[1] > lo and x[0] < hi and x[1] > x[0]]


def _open_part(s, e, cl):
    parts = [(s, e)]
    for cs, ce, _ in cl:
        nxt = []
        for a, b in parts:
            if ce <= a or cs >= b:
                nxt.append((a, b))
                continue
            if a < cs:
                nxt.append((a, cs))
            if ce < b:
                nxt.append((ce, b))
        parts = nxt
    return max(parts, key=lambda p: p[1] - p[0]) if parts else None


def shift_window(d, shift, cl):
    """Horario real del turno con cierres: (inicio, fin) en horas absolutas, o None si está cerrado."""
    base = parse_date(d).toordinal() * 24 + SHIFT_START[shift]
    s, e = base, base + 8
    if not cl:
        return s, e
    part = _open_part(s, e, cl)
    if not part or part[1] - part[0] < MIN_OPEN:
        return None
    o_s, o_e = part
    prev = _open_part(s - 8, s, cl)
    if prev and prev[1] == s and prev[1] - prev[0] < MIN_OPEN:
        o_s = prev[0]
    nxt = _open_part(e, e + 8, cl)
    if nxt and nxt[0] == e and nxt[1] - nxt[0] < MIN_OPEN:
        o_e = nxt[1]
    return o_s, o_e


def fmt_hour(x):
    h = x % 24
    hh, mm = int(h), int(round((h - int(h)) * 60))
    return f"{hh:02d}:{mm:02d}"


def special_hours(start, end, cl):
    """{fecha: {turno: None (cerrado) | "20:00 a 06:00"}} sólo para los turnos que no son normales."""
    out = {}
    if not cl:
        return out
    for d in date_range(start, end):
        ds = iso(d)
        for sh in ("T3", "T1", "T2"):
            w = shift_window(ds, sh, cl)
            base = d.toordinal() * 24 + SHIFT_START[sh]
            if w is None:
                out.setdefault(ds, {})[sh] = None
            elif w != (base, base + 8):
                out.setdefault(ds, {})[sh] = f"{fmt_hour(w[0])} a {fmt_hour(w[1])}"
    return out


def expand_special_days(rows, start, end):
    """Días especiales (refuerzos) que tocan el rango -> {(fecha, turno): pisteros_extra}."""
    start, end = parse_date(start), parse_date(end)
    out = {}
    for r in rows:
        dates = []
        if r.get("yearly"):
            for y in range(start.year - 1, end.year + 2):
                try:
                    dates.append(parse_date(f"{y}{r['date'][4:]}"))
                except ValueError:
                    continue
        else:
            dates.append(parse_date(r["date"]))
        for d in dates:
            if start <= d <= end and int(r.get("extra_pisteros") or 0) > 0:
                key = (iso(d), r["shift"])
                out[key] = out.get(key, 0) + int(r["extra_pisteros"])
    return out


def staffing_for(staffing, extras, d, shift):
    """Dotación de ese turno ese día: la normal + pisteros extra si es día especial."""
    need = dict(staffing.get(shift, {}))
    n = (extras or {}).get((d, shift), 0)
    if n:
        need["pistero"] = need.get("pistero", 0) + n
    return need


def extras_json(extras):
    """{fecha: {turno: n}} para el frontend."""
    out = {}
    for (d, s), n in (extras or {}).items():
        out.setdefault(d, {})[s] = n
    return out


def staffing_balance(year, month, employees, licenses, settings, closures=(), extras=None):
    """Cuenta del mes: cuántos turnos hay que cubrir y cuántos dan los fijos con sus libres.
    De ahí sale cuántos jornales debería hacer cada jornalero (Soledad en pista/spot, Fabiana en auxiliares)."""
    first, last = month_bounds(year, month)
    special = special_hours(first, last, closures)
    closed = closed_days(special)
    open_days = [iso(d) for d in date_range(first, last) if iso(d) not in closed]
    staffing = settings["staffing"]
    lic = license_days(licenses)
    fuera = settings.get("encargado_fuera")
    groups = {"pista": {"pos": ("cajero", "shop", "pistero"), "label": "pista y spot"},
              "aux": {"pos": ("auxiliar",), "label": "auxiliares"}}
    out = []
    for key, g in groups.items():
        demand = 0
        for d in open_days:
            for s in ("T3", "T1", "T2"):
                if special.get(d, {}).get(s, "") is None:
                    continue
                need = staffing_for(staffing, extras, d, s)
                demand += sum(need.get(p, 0) for p in g["pos"])
        supply, jornaleros = 0, []
        for e in employees:
            if not e["active"]:
                continue
            lvls = [e["positions"].get(p) for p in g["pos"]]
            if not any(l in ("principal", "suplente") for l in lvls):
                continue
            if key == "aux" and any(e["positions"].get(p) in ("principal", "suplente") for p in groups["pista"]["pos"]):
                continue   # cuenta en pista
            if fuera and "otro" in e["positions"]:
                continue   # encargado fuera de planilla
            avail = [d for d in open_days if d not in lic.get(e["id"], ())]
            if e.get("jornalero"):
                jornaleros.append({"employee_id": e["id"], "name": e["name"], "configurados": int(e.get("jornal_dias") or 0),
                                   "del_mes": bool(e.get("jornal_mes")),
                                   "max": len(avail)})
                continue
            if libres_a_mano(e):
                # trabaja todos los días que puede: no se le descuentan libres que el generador no le da
                supply += sum(1 for d in avail if not dia_libre_fijo(e, d) and any(
                    special.get(d, {}).get(s, "") is not None and p in e["positions"]
                    and staffing_for(staffing, extras, d, s).get(p, 0)
                    for s in (e.get("shifts") or SHIFT_START) for p in g["pos"]))
                continue
            target = libres_target(int(settings.get("libres_objetivo", 6)), len(avail), len(open_days))
            supply += max(0, len(avail) - target)
        needed = demand - supply
        out.append({"grupo": key, "label": g["label"], "demanda": demand, "fijos": supply, "faltan": max(0, needed),
                    "sobran": max(0, -needed), "jornaleros": jornaleros})
    return out


def closed_days(special):
    return {d for d, v in special.items() if len(v) == 3 and all(x is None for x in v.values())}


def fmt_day(d):
    d = parse_date(d)
    return f"{d.day:02d}/{d.month:02d}"


def weeks_of_month(year, month):
    """Semanas lunes-domingo que tocan el mes: [(lunes, domingo)]."""
    first, last = month_bounds(year, month)
    start = first - timedelta(days=first.weekday())
    out = []
    while start <= last:
        out.append((start, start + timedelta(days=6)))
        start += timedelta(days=7)
    return out


def employee_timeline(assignments, cl=()):
    """{emp_id: [(inicio, fin, date, shift)] ordenado}"""
    tl = defaultdict(list)
    seen = set()
    for a in assignments:
        key = (a["employee_id"], a["date"], a["shift"])
        if key in seen:
            continue
        seen.add(key)
        s, e = shift_interval(a["date"], a["shift"], cl)
        tl[a["employee_id"]].append((s, e, a["date"], a["shift"]))
    for v in tl.values():
        v.sort()
    return tl


def rest_events(timeline):
    """Recorre turnos consecutivos de un empleado.
    Devuelve [(tipo, date, shift_prev, shift_next, date_prev)] con tipo 'hora4' (8 h de descanso) o 'pegado' (<= 0 h)."""
    out = []
    for prev, nxt in zip(timeline, timeline[1:]):
        rest = nxt[0] - prev[1]
        if rest <= 0:
            out.append(("pegado", nxt[2], prev[3], nxt[3], prev[2]))
        elif rest <= 8:
            out.append(("hora4", nxt[2], prev[3], nxt[3], prev[2]))
    return out


def shift_blocks(seq):
    """seq = [(date, shift)] sólo días trabajados, ordenado. Agrupa en bloques del mismo turno (los libres no cortan)."""
    blocks = []
    for d, s in seq:
        if blocks and blocks[-1]["shift"] == s:
            blocks[-1]["days"].append(d)
        else:
            blocks.append({"shift": s, "days": [d]})
    return blocks


def analyze(year, month, assignments, employees, licenses, settings, closures=(), extras=None):
    """Valida el mes y arma el reporte privado del admin.

    `assignments` puede incluir días anteriores al mes (historial) para evaluar continuidad.
    """
    settings, employees, assignments = sin_auxiliares(settings, employees, assignments)
    first, last = month_bounds(year, month)
    m_start, m_end = iso(first), iso(last)
    month_days = [iso(d) for d in date_range(first, last)]
    n_days = len(month_days)
    emp_by_id = {e["id"]: e for e in employees}
    lic = license_days(licenses)
    staffing = settings["staffing"]
    bloque = int(settings.get("bloque", 4))
    max_h4 = int(settings.get("max_horas4", 2))
    target_libres = int(settings.get("libres_objetivo", 6))
    max_seguidos = int(settings.get("max_dias_seguidos", 6))

    special = special_hours(first, last, closures)
    closed = closed_days(special)
    issues = []

    def issue(level, msg, date=None, shift=None, employee_id=None, position=None):
        issues.append({"level": level, "msg": msg, "date": date, "shift": shift, "employee_id": employee_id, "position": position})

    in_month = [a for a in assignments if m_start <= a["date"] <= m_end]
    by_day = defaultdict(list)
    for a in in_month:
        by_day[a["date"]].append(a)

    # --- dotación, licencias, puestos, duplicados ---
    for d in month_days:
        day = by_day.get(d, [])
        if d in closed:
            if day:
                issue("warn", "La estación está cerrada ese día", date=d)
            continue
        if not day:
            issue("info", "Día sin armar", date=d)
            continue
        for shift in staffing:
            if special.get(d, {}).get(shift, "") is None:
                if any(a["shift"] == shift for a in day):
                    issue("warn", f"Turno {SHIFT_NAME[shift].lower()} cerrado y tiene gente asignada", date=d, shift=shift)
                continue
            need = staffing_for(staffing, extras, d, shift)
            for pos in POS_NAME:
                if pos == "otro":
                    continue
                n = need.get(pos, 0)
                have = sum(1 for a in day if a["shift"] == shift and a["position"] == pos)
                if have < n:
                    issue("warn", f"Falta {POS_NAME[pos]} ({have}/{n})", date=d, shift=shift, position=pos)
                elif have > n:
                    # nunca 2 en el spot; pisteros de más sólo en días especiales
                    level = "error" if pos == "shop" else "warn"
                    issue(level, f"Sobra {POS_NAME[pos]} ({have}/{n})" + ("" if pos == "shop" else ": refuerzo sólo en días especiales"),
                          date=d, shift=shift, position=pos)
        per_emp = defaultdict(list)
        for a in day:
            per_emp[a["employee_id"]].append(a)
            emp = emp_by_id.get(a["employee_id"])
            name = emp["name"] if emp else f"#{a['employee_id']}"
            if d in lic.get(a["employee_id"], ()):
                issue("error", f"{name} está de licencia", date=d, shift=a["shift"], employee_id=a["employee_id"])
            if emp and a["position"] == "otro" and "otro" not in emp["positions"]:
                issue("error", f"{name}: sólo el encargado puede ir a otras tareas", date=d, shift=a["shift"], employee_id=a["employee_id"])
            elif emp and a["position"] != "otro" and a["position"] not in emp["positions"]:
                issue("warn", f"{name} cubre {POS_NAME[a['position']]} (no es su puesto)", date=d, shift=a["shift"], employee_id=a["employee_id"], position=a["position"])
            if emp and not emp["active"]:
                issue("warn", f"{name} está dado de baja", date=d, shift=a["shift"], employee_id=a["employee_id"])
            if emp and dia_libre_fijo(emp, d):
                issue("warn", f"{name} tiene libre fijo los domingos", date=d, shift=a["shift"], employee_id=a["employee_id"])
            if emp and a["shift"] not in (emp.get("shifts") or SHIFT_START):
                issue("warn", f"{name} no hace la {SHIFT_NAME[a['shift']].lower()}", date=d, shift=a["shift"], employee_id=a["employee_id"])
        for eid, lst in per_emp.items():
            shifts = [a["shift"] for a in lst]
            if len(shifts) != len(set(shifts)):
                issue("error", f"{emp_by_id.get(eid, {}).get('name', eid)} está dos veces en el mismo turno", date=d, employee_id=eid)

    # --- por empleado: descansos, horas de 4, bloques, libres ---
    timeline = employee_timeline(assignments, closures)
    armed = {a["date"] for a in assignments if a["position"] != "otro"}
    shut = {(d, s) for d, v in special_hours(first - timedelta(days=1), last, closures).items() for s, h in v.items() if h is None}
    weeks = weeks_of_month(year, month)
    report = []
    involved = {e["id"] for e in employees if e["active"]} | {a["employee_id"] for a in in_month}

    for eid in sorted(involved, key=lambda i: emp_by_id.get(i, {}).get("name", "")):
        emp = emp_by_id.get(eid, {"id": eid, "name": f"#{eid}", "positions": {}, "active": False})
        tl = timeline.get(eid, [])
        events = [ev for ev in rest_events(tl) if m_start <= ev[1] <= m_end]
        h4_dates = []
        for kind, d, sp, sn, dp in events:
            if kind == "pegado":
                issue("error", f"{emp['name']}: {SHIFT_NAME[sp]} del {fmt_day(dp)} pegado a {SHIFT_NAME[sn]} del {fmt_day(d)} sin descanso", date=d, shift=sn, employee_id=eid)
            else:
                h4_dates.append(d)
                if sp == "T3" and sn == "T2":
                    issue("warn", f"{emp['name']}: Noche → Tarde el mismo día (hora de 4 manual)", date=d, shift=sn, employee_id=eid)
        worked_days = {t[2] for t in tl}
        lic_days = lic.get(eid, set())
        counts = {"T1": 0, "T2": 0, "T3": 0}
        for t in tl:
            if m_start <= t[2] <= m_end:
                counts[t[3]] += 1
        # sólo cuentan los días ya armados; los días de licencia no son libres
        # los días con la estación cerrada no son libres ni cuentan para el tope
        filled_days = [d for d in month_days if by_day.get(d) and d not in closed]
        libres = [d for d in filled_days if d not in worked_days and d not in lic_days]
        lic_in_month = [d for d in month_days if d in lic_days]
        avail = sum(1 for d in filled_days if d not in lic_days)
        target = libres_target(target_libres, avail, n_days - len(closed))
        libres_armados = libres

        # días seguidos trabajados
        run, run_start = 0, None
        for d in date_range(parse_date(m_start) - timedelta(days=max_seguidos + 1), last):
            ds = iso(d)
            if ds in worked_days:
                run += 1
                run_start = run_start or ds
                if run == max_seguidos + 1 and ds >= m_start:
                    issue("warn", f"{emp['name']}: más de {max_seguidos} días seguidos sin libre", date=ds, employee_id=eid)
            else:
                run, run_start = 0, None

        # bloques de cajeros principales
        if emp["positions"].get("cajero") == "principal" and settings.get("cajeros_estrictos", True):
            seq = []
            for t in tl:
                if not seq or seq[-1][0] != t[2]:
                    seq.append((t[2], t[3]))
                else:
                    seq[-1] = (t[2], t[3])
            # bloques de 4 días de calendario: los libres caen dentro de tarde y mañana; las noches van seguidas
            blocks = shift_blocks(seq)
            for i, b in enumerate(blocks):
                if b["days"][-1] < m_start:
                    continue
                first_block = i == 0
                last_block = i == len(blocks) - 1
                # los días con la estación cerrada no cuentan dentro del bloque
                span_days = [iso(x) for x in date_range(b["days"][0], b["days"][-1])]
                span = len([x for x in span_days if x not in closed])
                name_s = SHIFT_NAME[b["shift"]].lower()
                around = [iso(parse_date(b["days"][0]) - timedelta(days=1)), iso(parse_date(b["days"][-1]) + timedelta(days=1))]
                cut = any(special.get(x, {}).get("T3", "") is None or x in lic_days for x in around)
                if span > bloque:
                    issue("warn", f"{emp['name']}: {len(b['days'])} {name_s}s en {span} días (el bloque es de {bloque} días)",
                          date=b["days"][-1], employee_id=eid)
                closed_nights = sum(1 for x in span_days if special.get(x, {}).get("T3", "") is None)
                if b["shift"] == "T3" and len(b["days"]) + closed_nights >= bloque:
                    pass   # la noche de cierre (25/12, 01/01) cuenta dentro del bloque
                elif b["shift"] == "T3" and len(b["days"]) < bloque and not first_block and not last_block and not cut:
                    issue("warn", f"{emp['name']}: sólo {len(b['days'])} noche(s) (son {bloque} seguidas)", date=b["days"][-1], employee_id=eid)
                if not first_block:
                    prev = blocks[i - 1]["shift"]
                    if NEXT_SHIFT[prev] != b["shift"] and b["days"][0] >= m_start:
                        issue("warn", f"{emp['name']}: pasa de {SHIFT_NAME[prev]} a {SHIFT_NAME[b['shift']]} (le toca {SHIFT_NAME[NEXT_SHIFT[prev]]})", date=b["days"][0], employee_id=eid)

        # en la noche nadie tiene libre: noche, libre, noche
        filtros = settings.get("filtros") or {}
        nights = {t[2] for t in tl if t[3] == "T3"}
        for d in month_days:
            prev_d, next_d = iso(parse_date(d) - timedelta(days=1)), iso(parse_date(d) + timedelta(days=1))
            if (filtros.get("sin_libre_en_noche", True) and d not in worked_days and d not in lic_days and d not in closed
                    and prev_d in nights and next_d in nights):
                issue("warn", f"{emp['name']}: libre en medio de sus noches", date=d, employee_id=eid)

        # filtro: el encargado no hace la tarde sábado ni domingo
        if "otro" in emp["positions"] and filtros.get("encargado_sin_tarde_finde", True):
            for d in sorted({t[2] for t in tl if t[3] == "T2" and m_start <= t[2] <= m_end}):
                if parse_date(d).weekday() >= 5:
                    dia = "sábado" if parse_date(d).weekday() == 5 else "domingo"
                    issue("warn", f"{emp['name']}: tarde del {dia} {fmt_day(d)} (filtro: encargado sin tardes el fin de semana)",
                          date=d, employee_id=eid)

        # libre (sin licencia ni cierre) el día antes de entrar a la noche: pierde las 4 horas
        if (settings.get("filtros") or {}).get("manana_antes_noche", True) and "T1" in (emp.get("shifts") or SHIFT_START):
            for d in sorted({t[2] for t in tl if t[3] == "T3" and m_start <= t[2] <= m_end}):
                v = iso(parse_date(d) - timedelta(days=1))
                if v in armed and v not in worked_days and v not in lic_days and (v, "T1") not in shut:
                    issue("warn", f"{emp['name']}: libre el {fmt_day(v)}, justo antes de entrar a la noche del {fmt_day(d)}",
                          date=v if v >= m_start else d, employee_id=eid)

        if len(h4_dates) > max_h4:
            issue("warn", f"{emp['name']}: {len(h4_dates)} horas de 4 en el mes (máximo {max_h4})", employee_id=eid)
        jornalero = bool(emp.get("jornalero"))
        if jornalero:
            pass   # jornalero: sin mínimo ni tope de libres
        elif emp["active"] and len(libres) > target:
            # sin refuerzos, si sobra gente alguien termina con libres de más: es aviso, no error
            issue("warn", f"{emp['name']}: {len(libres)} libres, más de los {target} que le corresponden (sobra gente)", employee_id=eid)
        elif len(filled_days) == n_days - len(closed) and emp["active"] and len(libres) < target:
            trabajados = target - len(libres)
            max_lt = int(settings.get("max_libres_trabajados", 1))
            if libres_a_mano(emp):
                issue("warn", f"{emp['name']}: tiene {len(libres)} libres de {target}. Faltan {trabajados}, se ponen a mano",
                      employee_id=eid)
            else:
                issue("warn" if trabajados <= max_lt else "error",
                      f"{emp['name']}: trabajó {trabajados} día(s) libre(s) (le corresponden {target} libres; máximo permitido {max_lt})",
                      employee_id=eid)

        week_rows = []
        for ws, we in weeks:
            wd = [iso(x) for x in date_range(max(ws, first), min(we, last))]
            week_rows.append({
                "label": f"{fmt_day(ws)} al {fmt_day(we)}",
                "libres": sum(1 for x in wd if x in libres),
                "horas4": sum(1 for x in h4_dates if x in wd),
                "trabajados": sum(1 for x in wd if x in worked_days),
                "licencia": sum(1 for x in wd if x in lic_days),
            })
        report.append({
            "employee_id": eid,
            "name": emp["name"],
            "libres": len(libres),
            "libres_armados": len(libres_armados),
            "libres_objetivo": target,
            "licencia": len(lic_in_month),
            "horas4": len(h4_dates),
            "horas4_fechas": h4_dates,
            "max_horas4": max_h4,
            "turnos": counts,
            "semanas": week_rows,
            "jornalero": jornalero,
            "jornal_dias": int(emp.get("jornal_dias") or 0),
            "trabajados": sum(1 for d in month_days if d in worked_days),
        })

    return {"issues": issues, "report": report, "weeks": [{"start": iso(a), "end": iso(b)} for a, b in weeks],
            "special": special, "extra": extras_json(extras),
            "balance": staffing_balance(year, month, employees, licenses, settings, closures, extras)}


def day_layout(d, assignments, employees, licenses_days_map, staffing, cl=(), extras=None):
    """Estructura de un día como en la planilla en papel (usada por Excel y PDF)."""
    emp_by_id = {e["id"]: e for e in employees}
    day = [a for a in assignments if a["date"] == d]

    def names(shift, pos):
        lst = sorted((a for a in day if a["shift"] == shift and a["position"] == pos), key=lambda a: a.get("ord", 0))
        out = []
        for a in lst:
            if a["employee_id"] in emp_by_id:
                n = emp_by_id[a["employee_id"]]["name"].upper()
                if pos == "otro" and a.get("note"):
                    n += f" ({a['note'].upper()})"
                out.append(n)
        return out

    sp = special_hours(d, d, cl).get(d, {})

    def block(shift):
        if shift in sp and sp[shift] is None:
            return [("CERRADO", "")]
        rows = []
        labels = {"cajero": "CAJERO:" if shift == "T3" else "CAJERO PISTA:", "shop": "CAJERO SHOP:", "pistero": "PISTERO:",
                  "auxiliar": "AUXILIAR:", "otro": "OTRAS TAREAS:"}
        for pos in ["cajero", "shop", "pistero", "auxiliar", "otro"]:
            need = staffing_for(staffing, extras, d, shift).get(pos, 0)
            lst = names(shift, pos)
            if need == 0 and not lst:
                continue
            lst = lst + [""] * max(0, need - len(lst))
            for i, n in enumerate(lst or [""]):
                rows.append((labels[pos] if i == 0 else "", n))
        return rows

    worked = {a["employee_id"] for a in day}
    on_lic = [e for e in employees if d in licenses_days_map.get(e["id"], ()) and e["id"] not in worked]
    others = [e for e in employees if e["active"] and e["id"] not in worked and e not in on_lic]
    dd = parse_date(d)
    all_closed = len(sp) == 3 and all(v is None for v in sp.values())
    heads = {}
    for sh, title in (("T3", "TURNO 3 (Noche)"), ("T1", "TURNO 1 (Mañana)"), ("T2", "TURNO 2 (Tarde)")):
        heads[sh] = f"{title} {sp[sh]}" if sp.get(sh) else title
    return {
        "date": d,
        "title": f"{DAY_NAMES[dd.weekday()]} {fmt_day(dd)}" + (" · ESTACIÓN CERRADA" if all_closed else ""),
        "heads": heads,
        "T3": block("T3"),
        "T1": block("T1"),
        "T2": block("T2"),
        "libres": ([e["name"].upper() for e in on_lic] + [e["name"].upper() for e in others]) if day and not all_closed else [],
    }
