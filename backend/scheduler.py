"""Generador automático de turnos con OR-Tools CP-SAT.

Arma los días "libres de datos" de un mes (o rehace desde una fecha) tomando como historial
fijo los días ya armados, para que la rotación, los bloques de 4 y las horas de 4 sigan sin cortes.
"""
from collections import defaultdict
from datetime import timedelta

from ortools.sat.python import cp_model

from db import iso, parse_date, date_range, month_bounds, license_days
from rules import NEXT_SHIFT, POS_NAME, SHIFT_NAME, fmt_day, libres_target, special_hours, closed_days, staffing_for, \
    mostrar_auxiliares, solo_auxiliar, libres_a_mano, dia_libre_fijo

SH = ["T3", "T1", "T2"]          # orden cronológico dentro del día
HISTORY_DAYS = 31          # se mira el mes anterior completo (rueda de noches, ciclos, horas de 4)

# Pesos del objetivo (más alto = más importante evitar)
W_UNFILLED = 10000
W_H4_EXCESS = 20000       # el máximo de horas de 4 de la configuración se respeta sí o sí
W_CAJERO_RULE = 400       # sólo si no se pudo cumplir estricto
W_LIBRES_FALTAN = 50000   # pasar el máximo de días libres trabajados: prácticamente nunca
W_LIBRE_TRABAJADO = 4000  # trabajar un día libre (dentro del máximo de la configuración): antes que dejar un hueco
W_JORNAL_FALTA = 100000   # cada jornal de menos del jornalero (sus jornales se respetan)
W_TRABAJA_SIEMPRE = 100000   # los de libres a mano (Silvia, Valeria) trabajan todos los días que pueden
W_MANANA_NOCHE = 200000   # la mañana antes de entrar a la noche se trabaja siempre (aunque pase el máximo de horas de 4)
W_SEGUIDOS = 6000         # máximo de días seguidos (si alguien tiene libres de más, antes cubre el hueco)
W_SEMANA_SIN_LIBRE = 80
W_H4 = 60
W_WRONG_ORDER = 40
W_SUP_NOCHE = 30
W_EARLY = 25
W_LIBRES_SOBRAN = 30
W_EXT = 35
W_SUP = 8
W_SWITCH_FIJO = 3
W_KEEP = 25               # premio por dejar a alguien donde ya estaba (al rehacer cambia lo mínimo)
W_LIBRES_EXCESO = 8000    # nadie puede tener más libres de los que le corresponden
OTROS_SERVICIOS = "Otros servicios"
W_JORNAL = 40             # jornalero sin días fijos: cada día trabajado cuesta (sólo si hace falta)
W_JORNAL_DESVIO = 250     # jornalero con días por mes (ej. Soledad 15): cada día de más o de menos
W_NOCHE_RUEDA = 6000
W_NOCHE_BLOQUE = 15000    # la noche va en bloque de 4 con la misma persona (más que dejar 1 noche sin cubrir)
      # pisteros: no volver a la noche hasta que hayan pasado los demás
W_NOCHE_LIBRE = 3000      # nadie tiene libre en medio de sus noches (sólo a mano, si alguien lo pide)
W_FASE_HIST = 500         # el ciclo de cada cajero sale de lo que ya trabajó (historial)
CICLO = 12                # cajeros: 4 noches + 4 días de tarde + 4 días de mañana (días de calendario)
W_OTROS = 30              # encargado en "Otros servicios" cuando sobra gente (así nadie pasa de 6 libres)
# Sin refuerzos automáticos: cada turno lleva exactamente su dotación. Los pisteros extra
# sólo existen en los días especiales que carga el encargado.



def filtro(settings, key):
    """Filtros del generador (Configuración): si falta, cuenta como marcado."""
    return bool((settings.get("filtros") or {}).get(key, True))


def finde_tarde_bloqueada(settings, e, d, s):
    """Filtro: el encargado no hace la tarde los sábados ni domingos."""
    return (s == "T2" and "otro" in e["positions"] and parse_date(d).weekday() >= 5
            and filtro(settings, "encargado_sin_tarde_finde"))


ORDEN_NOCHE_DEFECTO = ["Jairo", "Fabricio", "Guillermo"]


def cajeros_titulares(emps):
    return [e for e in emps if e["active"] and e["positions"].get("cajero") == "principal"]


def orden_noche(settings, emps):
    """Orden en que los cajeros titulares pasan por la noche (ids). El que está de mañana es el próximo en entrar.
    Ej. Jairo -> Fabricio -> Guillermo: Fabricio de noche => Guillermo de mañana y Jairo de tarde."""
    tit = cajeros_titulares(emps)
    ids = {e["id"] for e in tit}
    guardado = [int(i) for i in (settings.get("orden_noche") or []) if int(i) in ids]
    if not guardado:
        by_name = {e["name"]: e["id"] for e in tit}
        guardado = [by_name[n] for n in ORDEN_NOCHE_DEFECTO if n in by_name]
    return guardado + sorted(i for i in ids if i not in guardado)


def pistero_de_noche(e):
    """Pisteros que hacen la noche (en bloques de 4)."""
    return (e["positions"].get("pistero") in ("principal", "suplente") and "T3" in (e.get("shifts") or SH)
            and not e.get("jornalero") and not e.get("fuera") and e["positions"].get("cajero") != "principal")


def falta_arranque(assignments, start, closures, dias=7):
    """¿Faltan datos de la noche en los `dias` anteriores a `start` para seguir los bloques?
    (algún día sin cajero o sin pistero en la noche; los cierres no cuentan)."""
    start = parse_date(start)
    ini, fin = start - timedelta(days=dias), start - timedelta(days=1)
    special = special_hours(ini, fin, closures)
    noche = defaultdict(set)
    for a in assignments:
        if a["shift"] == "T3":
            noche[a["date"]].add(a["position"])
    for d in date_range(ini, fin):
        ds = iso(d)
        if special.get(ds, {}).get("T3", "") is None:
            continue
        if not {"cajero", "pistero"} <= noche.get(ds, set()):
            return True
    return False


def primer_dia_libre(year, month, assignments, desde, mode, closures):
    """Primer día que va a armar el generador (en "completar" se saltean los días ya armados y los cerrados)."""
    first, last = month_bounds(year, month)
    desde = max(parse_date(desde), first) if desde else first
    if mode != "completar":
        return iso(desde)
    staffed = {a["date"] for a in assignments if a["position"] != "otro"}
    cerrados = closed_days(special_hours(first, last, closures))
    return next((iso(d) for d in date_range(desde, last) if iso(d) not in staffed and iso(d) not in cerrados), None)


def next_allowed(shift, allowed):
    """Turno que sigue en la rotación salteando los que la persona no hace (ej. Maycol: Mañana -> Tarde)."""
    nxt = NEXT_SHIFT[shift]
    for _ in range(3):
        if nxt in allowed:
            return nxt
        nxt = NEXT_SHIFT[nxt]
    return shift


def generate(year, month, employees, assignments, licenses, settings, desde=None, mode="completar", time_limit=None,
             closures=(), extras=None, jornales=None, arranque=None):
    """mode='completar': sólo llena días vacíos >= desde (los armados quedan fijos).
    mode='rehacer'  : rehace todos los días >= desde, manteniendo las asignaciones con candado.
    arranque = {cajero, pistero, faltan}: cuando el mes anterior está vacío o incompleto, quién está en la noche
    al primer día a armar y cuántas noches le faltan para completar sus 4 (4 = empiezan ese día)."""
    first, last = month_bounds(year, month)
    desde = max(parse_date(desde), first) if desde else first
    # auxiliares ocultos: no se arman (los hace otra persona a mano); los que ya están cargados quedan como están
    aux_ocultos = not mostrar_auxiliares(settings)
    aux_prev = []
    if aux_ocultos:
        settings = {**settings, "staffing": {s: {p: n for p, n in need.items() if p != "auxiliar"}
                                             for s, need in settings["staffing"].items()}}
        solo_aux = {e["id"] for e in employees if solo_auxiliar(e)}
        employees = [e for e in employees if e["id"] not in solo_aux]
        aux_prev = [dict(a) for a in assignments if a["position"] == "auxiliar"]
        assignments = [a for a in assignments if a["position"] != "auxiliar"]
    by_day = defaultdict(list)
    for a in assignments:
        by_day[a["date"]].append(a)
    month_days = [iso(d) for d in date_range(first, last)]
    # un día está "armado" si tiene alguien en un puesto; las "otras tareas" solas no cuentan
    staffed = {d for d, lst in by_day.items() if any(a["position"] != "otro" for a in lst)}
    if mode == "completar":
        # los días con la estación cerrada no son "días vacíos"
        cerrados = closed_days(special_hours(first, last, closures))
        free = [d for d in month_days if d >= iso(desde) and d not in staffed and d not in cerrados]
    else:
        free = [d for d in month_days if d >= iso(desde)]
    fix_days = {d for d in month_days if d >= iso(desde)}   # días donde se pueden cubrir puestos vacíos
    if not free:
        if mode == "completar":
            # no hay días vacíos: sólo cubrir los puestos que quedaron sin gente en días ya armados
            res = {"ok": True, "assignments": [dict(a) for a in assignments if a["date"] in month_days],
                   "faltantes": [], "generated_days": [], "estricto": True}
            hist = [a for a in assignments if a["date"] < iso(first)]
            emps_c = [e for e in employees if e["active"]]
            res["holes"] = _find_holes(res["assignments"], fix_days, settings, extras or {}, closures, year, month)
            if res["holes"]:
                _repair_holes(res, year, month, hist, emps_c, licenses, settings, closures, extras or {}, fix_days)
            else:
                res["reparados"] = 0
            res["equilibrados"] = _balance_libres(res, year, month, hist, emps_c, licenses, settings, closures,
                                                  extras or {}, fix_days)
            if not res.get("reparados") and not res["equilibrados"]:
                return {"ok": False, "msg": "No hay días vacíos, puestos sin cubrir ni libres para emparejar desde esa fecha."}
            res["assignments"] += [a for a in aux_prev if a["date"] in month_days]
            return res
        return {"ok": False, "msg": "No hay días vacíos para generar desde esa fecha."}
    free_set = set(free)
    arr = None
    if arranque:
        # las noches que ya venían haciendo antes del primer día a armar: sólo para calcular (no se guardan)
        Bq = int(settings.get("bloque", 4))
        cid, pid = int(arranque["cajero"]), int(arranque["pistero"])
        faltan = max(1, min(Bq, int(arranque.get("faltan") or Bq)))
        ini = parse_date(free[0]) - timedelta(days=Bq - faltan)
        virtual = []
        for d in date_range(ini, parse_date(free[0]) - timedelta(days=1)):
            ds = iso(d)
            for eid, pos in ((cid, "cajero"), (pid, "pistero")):
                if not any(a["shift"] == "T3" and a["position"] == pos for a in by_day.get(ds, [])):
                    v = {"date": ds, "shift": "T3", "position": pos, "employee_id": eid, "ord": 0, "locked": False,
                         "note": "", "virtual": True}
                    by_day[ds].append(v)
                    virtual.append(v)
        assignments = assignments + virtual
        arr = {"cajero": cid, "pistero": pid, "inicio": iso(ini), "orden": orden_noche(settings, employees)}
    # se mantienen las "otras tareas" que puso el encargado a mano (las "Otros servicios" automáticas se rehacen)
    manual_task = lambda a: a["position"] == "otro" and (a.get("locked") or (a.get("note") or "") != OTROS_SERVICIOS)
    locked = [a for a in assignments if a["date"] in free_set and (manual_task(a) or (mode == "rehacer" and a.get("locked")))]
    prefer = {(a["employee_id"], a["date"], a["shift"], a["position"]) for a in assignments if a["date"] in free_set}

    # el modelo ve siempre el mes completo (para contar bien los libres) + historial previo
    start = min(parse_date(free[0]) - timedelta(days=HISTORY_DAYS), first)
    days = [iso(d) for d in date_range(start, last)]
    emps = [e for e in employees if e["active"]]
    if jornales:
        # jornales sólo para este mes (ej. lo que sugiere el aviso para Soledad); 0 = sólo lo necesario
        jornales = {int(k): int(v) for k, v in jornales.items()}
        emps = [{**e, "jornal_dias": jornales[e["id"]] if jornales[e["id"]] > 0 else 0} if e["id"] in jornales else e
                for e in emps]
    if settings.get("encargado_fuera"):
        # el encargado queda fuera de la planilla: sus días de trabajo van a "Otros servicios"
        emps = [{**e, "fuera": True} if "otro" in e["positions"] else e for e in emps]
    lic = license_days(licenses)
    staffing = settings["staffing"]
    B = int(settings.get("bloque", 4))
    max_h4 = int(settings.get("max_horas4", 2))
    target_libres = int(settings.get("libres_objetivo", 6))
    max_seg = int(settings.get("max_dias_seguidos", 6))
    max_lib_trab = int(settings.get("max_libres_trabajados", 1))
    time_limit = float(time_limit or settings.get("tiempo_generador", 25))

    # cierres de la estación: turnos cerrados no llevan gente; días cerrados no cuentan como libres
    special = special_hours(days[0], last, closures)
    closed_shift = {(d, s) for d, v in special.items() for s, h in v.items() if h is None}
    closed_d = closed_days(special)
    common = (days, free_set, by_day, lic, B, max_h4, target_libres, max_seg, month_days, closed_shift, closed_d)
    extras = extras or {}
    F = {k: filtro(settings, k) for k in ("noche_bloque", "noche_rueda", "libre_post_noche", "manana_antes_noche", "sin_libre_en_noche",
                                         "libre_semanal", "jornales_tope", "encargado_sin_tarde_finde")}
    # Paso 1: la noche de los pisteros, sola y con reglas fijas (bloques de 4 en rueda + libre al día siguiente).
    # Sin el filtro de la rueda, los bloques los reparte el generador; sin el de bloques, noches sueltas.
    # ¿el 1 del mes que viene hay noche y se puede trabajar? (para la mañana del último día del mes)
    prox = iso(last + timedelta(days=1))
    noche_prox = prox if special_hours(prox, prox, closures).get(prox, {}).get("T3", "") is not None else None
    entra_prox = set()
    if F["noche_bloque"] and F["noche_rueda"]:
        night_plan, force_off, entra_prox = _plan_pistero_nights(emps, days, free_set, by_day, locked, lic, closed_shift, B, arranque=arr)
        if not F["libre_post_noche"]:
            force_off = set()
        locked = locked + night_plan
    else:
        force_off = set()
    phases = [True, False] if settings.get("cajeros_estrictos", True) else [False]
    result = None
    for strict in phases:
        # Paso 2: los cajeros titulares (noches en su ciclo de 12 días, mañana y tarde). Sus turnos quedan fijos.
        # Paso 3: el resto (spot con sus suplentes, pisteros, auxiliares) alrededor de lo ya armado.
        forced = list(locked)
        cajeros = [e for e in emps if e["positions"].get("cajero") == "principal"]
        if cajeros:
            only_caj = {s: {"cajero": need["cajero"]} for s, need in staffing.items() if need.get("cajero")}
            locked_caj = [a for a in locked if a["employee_id"] in {e["id"] for e in cajeros}]
            r1 = _solve(strict, cajeros, only_caj, locked_caj, *common, time_limit * 0.3, night_bonus=True, prefer=prefer, max_lib_trab=max_lib_trab,
                        extras={}, F=F, arranque=arr, noche_prox=noche_prox)
            if r1["ok"]:
                forced += [a for a in r1["assignments"] if not a.get("locked")]
        result = _solve(strict, emps, staffing, forced, *common, time_limit * 0.7, prefer=prefer, extras=extras, max_lib_trab=max_lib_trab,
                        force_off=force_off, F=F, arranque=arr, entra_prox=entra_prox, noche_prox=noche_prox)
        if result["ok"] and cajeros and (result["faltantes"] or result.get("libres_cortos")):
            # quedó un hueco (o alguien sin sus libres) por haber fijado antes a los cajeros:
            # probar todo junto, arrancando desde la solución que ya hay, y quedarse con lo mejor
            hints = {(a["employee_id"], a["date"], a["shift"], a["position"]) for a in result["assignments"]}
            alt = _solve(strict, emps, staffing, list(locked), *common, time_limit, prefer=prefer, extras=extras, max_lib_trab=max_lib_trab,
                         hints=hints, force_off=force_off, F=F, arranque=arr, entra_prox=entra_prox, noche_prox=noche_prox)
            # antes que dejar a alguien sin sus libres, preferimos dejar el hueco a la vista (el encargado decide)
            key = lambda r: (r["sin_manana"], bool(r.get("libres_cortos")), len(r["faltantes"]), r["costo"])
            if alt["ok"] and key(alt) < key(result):
                result = alt
        if result["ok"]:
            result["estricto"] = strict
            break
    if not result["ok"]:
        return result

    # días del mes que quedan como estaban + los generados
    kept = [a for a in assignments if a["date"] in month_days and a["date"] not in free_set and not a.get("virtual")]
    result["assignments"] = kept + result["assignments"]
    result["generated_days"] = free
    # repaso final: puestos vacíos en todo lo que va desde "desde" (días nuevos y ya armados)
    result["holes"] = _find_holes(result["assignments"], fix_days, settings, extras or {}, closures, year, month)
    hist = [a for a in assignments if a["date"] < iso(first) and not a.get("virtual")]
    if result["holes"]:
        _repair_holes(result, year, month, hist, emps, licenses, settings, closures, extras or {}, fix_days)
    # repaso de equilibrio: quien trabajó un libre suyo y quien tiene libres de más se intercambian turnos
    result["equilibrados"] = _balance_libres(result, year, month, hist, emps, licenses, settings, closures,
                                             extras or {}, fix_days)
    if aux_prev:
        # los auxiliares cargados a mano vuelven tal cual (quien ya trabaja ese turno en otro puesto, se queda en ése)
        ocupado = {(a["employee_id"], a["date"]) for a in result["assignments"]}
        result["assignments"] += [a for a in aux_prev if a["date"] in month_days
                                  and (a["employee_id"], a["date"]) not in ocupado]
    return result


def _balance_libres(result, year, month, hist, emps, licenses, settings, closures, extras, fix_days):
    """Mientras haya alguien con MENOS libres de los que le tocan (A) y alguien con MÁS (B), busca un día en que
    A trabaja y B está libre para pasarle el turno a B (directo, o con un enroque por medio de un tercero C).
    Sólo si se cumplen todas las reglas. No toca noches ni lo fijado con candado. Devuelve cuántos cambios hizo."""
    from rules import analyze, rest_events, employee_timeline
    A = result["assignments"]
    by_id = {e["id"]: e for e in emps}
    lic = license_days(licenses)
    first, last = month_bounds(year, month)
    special = special_hours(first, last, closures)
    max_h4 = int(settings.get("max_horas4", 2))
    max_seg = int(settings.get("max_dias_seguidos", 6))

    libre_post = filtro(settings, "libre_post_noche")

    def can(e, d, s, p):
        return (e and e["active"] and e["positions"].get(p) in ("principal", "suplente") and s in (e.get("shifts") or SH)
                and d not in lic.get(e["id"], ()) and special.get(d, {}).get(s, "") is not None
                and not e.get("jornalero") and not e.get("fuera") and not finde_tarde_bloqueada(settings, e, d, s)
                and not libres_a_mano(e))

    def faults(eid, items):
        """Cuántas reglas rompe eid con estas asignaciones (turnos pegados, horas de 4 de más,
        días seguidos de más, trabajar el día después de terminar las noches)."""
        tl = employee_timeline(items, closures).get(eid, [])
        ev = rest_events(tl)
        n = 100 * sum(1 for k, *_ in ev if k == "pegado")
        n += 10 * max(0, sum(1 for k, d, *_ in ev if k == "hora4" and iso(first) <= d <= iso(last)) - max_h4)
        worked = {t[2] for t in tl}
        run = 0
        for d in date_range(first - timedelta(days=max_seg + 1), last):
            run = run + 1 if iso(d) in worked else 0
            if run > max_seg and iso(d) >= iso(first):
                n += 1
        nights = {t[2] for t in tl if t[3] == "T3"} if libre_post else set()
        for d in nights:
            nxt = iso(parse_date(d) + timedelta(days=1))
            if nxt not in nights and nxt in worked and special.get(nxt, {}).get("T3", "") is not None:
                n += 10
        return n

    def mine(eid, base):
        return [a for a in hist + base if a["employee_id"] == eid]

    def rules_ok(eid, items):
        """El cambio vale si a esa persona no la deja peor de lo que estaba."""
        return faults(eid, items) <= faults(eid, mine(eid, A))

    changes = 0
    for _ in range(200):
        rep = analyze(year, month, hist + A, emps, licenses, settings, closures, extras)["report"]
        short = [r["employee_id"] for r in rep if not r["jornalero"] and r["libres"] < r["libres_objetivo"]
                 and not libres_a_mano(by_id.get(r["employee_id"], {}))]
        spare = [r["employee_id"] for r in sorted(rep, key=lambda r: r["libres_objetivo"] - r["libres"])
                 if not r["jornalero"] and r["libres"] > r["libres_objetivo"]]
        if not short or not spare:
            break
        done = False
        for a_id in short:
            for a in [x for x in A if x["employee_id"] == a_id and x["date"] in fix_days and x["shift"] != "T3"
                      and x["position"] != "otro" and not x.get("locked") and not _manana_fija(settings, A, x, last)]:
                d, s, p = a["date"], a["shift"], a["position"]
                busy = {x["employee_id"] for x in A if x["date"] == d}
                rest = [x for x in A if x is not a]
                if not rules_ok(a_id, mine(a_id, rest)):
                    continue
                for b_id in spare:
                    if b_id in busy:
                        continue
                    b = by_id.get(b_id)
                    # 1) directo: B hace el turno de A
                    nb = {**a, "employee_id": b_id, "locked": False}
                    if can(b, d, s, p) and rules_ok(b_id, mine(b_id, rest) + [nb]):
                        A.remove(a)
                        A.append(nb)
                        done = True
                        break
                    # 2) enroque: C (ese día, mismo u otro turno, no noche) pasa al lugar de A y B ocupa el de C
                    for cx in [x for x in rest if x["date"] == d and x["shift"] != "T3" and x["position"] != "otro"
                               and not x.get("locked")]:
                        c = by_id.get(cx["employee_id"])
                        if s != cx["shift"] and _manana_fija(settings, A, cx, last):
                            continue
                        if not can(c, d, s, p) or not can(b, d, cx["shift"], cx["position"]):
                            continue
                        nc = {**cx, "shift": s, "position": p}
                        nb = {**cx, "employee_id": b_id, "locked": False}
                        base = [x for x in rest if x is not cx]
                        if rules_ok(c["id"], mine(c["id"], base) + [nc]) and rules_ok(b_id, mine(b_id, base) + [nb]):
                            A.remove(a)
                            A.remove(cx)
                            A.extend([nc, nb])
                            done = True
                            break
                    if done:
                        break
                if done:
                    break
            if done:
                break
        if not done:
            break
        changes += 1
    return changes


def _plan_pistero_nights(emps, days, free_set, by_day, locked, lic, closed_shift, B, arranque=None):
    """Paso 1: arma las noches de pistero antes que todo lo demás.
    - Bloques fijos de B noches seguidas, continuando los del mes anterior, cada uno lo hace UNA persona.
    - Rueda: el bloque se lo lleva el que hace más tiempo que no hace noche (salteando a quien tenga licencia);
      los suplentes de cajero (Christian, Nicolás) sólo si no queda nadie de la rueda.
    - El día siguiente a terminar sus noches, libre.
    Devuelve (asignaciones de noche, {(empleado, fecha) que tienen que estar libres},
    {quién arranca su bloque de noches el 1 del mes siguiente})."""
    def eligible(e):
        return (e["positions"].get("pistero") in ("principal", "suplente") and "T3" in (e.get("shifts") or SH)
                and not e.get("jornalero") and not e.get("fuera") and e["positions"].get("cajero") != "principal")
    pool = [e for e in emps if eligible(e)]
    if not pool:
        return [], set(), set()
    main = [e for e in pool if "cajero" not in e["positions"]]
    reserve = [e for e in pool if "cajero" in e["positions"]]
    n = len(days)
    # quién hizo (o tiene fijo) la noche de pistero cada día
    fixed_who = {}
    for t, d in enumerate(days):
        if d not in free_set:
            for a in by_day.get(d, []):
                if a["shift"] == "T3" and a["position"] == "pistero":
                    fixed_who[t] = a["employee_id"]
    idx = {d: t for t, d in enumerate(days)}
    for a in locked:
        if a["shift"] == "T3" and a["position"] == "pistero" and a["date"] in idx:
            fixed_who[idx[a["date"]]] = a["employee_id"]
    # alineación: último comienzo de bloque antes del primer día a armar (los días cerrados cuentan)
    first_free = next((t for t, d in enumerate(days) if d in free_set), 0)
    t0 = _alinear_bloques(days, fixed_who, closed_shift, first_free, B)
    if arranque and arranque["inicio"] in idx:
        t0 = idx[arranque["inicio"]]   # el encargado dijo cuándo empezó el bloque de noche en curso
    last_night = {}
    for t, eid in fixed_who.items():
        if t < first_free:
            last_night[eid] = max(last_night.get(eid, -1), t)
    plan, force_off = [], set()
    blocks = sorted({(t - t0) // B for t, d in enumerate(days) if d in free_set})
    def proximo(ok):
        """A quién le toca el próximo bloque: el que hace más tiempo que no hace noche."""
        queue = sorted(main, key=lambda e: last_night.get(e["id"], -10 ** 6)) + \
            sorted(reserve, key=lambda e: last_night.get(e["id"], -10 ** 6))
        return next((e for e in queue if ok(e)), None)

    for b in blocks:
        tdays = [t for t in range(n) if (t - t0) // B == b]
        free_t = [t for t in tdays if days[t] in free_set]
        if not free_t:
            continue
        who = [fixed_who[t] for t in tdays if t in fixed_who]
        chosen = None
        if arranque and first_free in tdays:
            who = [arranque["pistero"]]   # el pistero que eligió el encargado para el bloque en curso
        if who:
            chosen = next((e for e in pool if e["id"] == who[-1]), None)   # el bloque ya empezado lo sigue la misma persona
        if chosen is None:
            def ok(e):
                return all(days[t] not in lic.get(e["id"], ()) for t in free_t)
            chosen = proximo(ok)
        if chosen is None:
            continue
        for t in free_t:
            if (days[t], "T3") in closed_shift or days[t] in lic.get(chosen["id"], ()) or t in fixed_who:
                continue
            plan.append({"date": days[t], "shift": "T3", "position": "pistero", "employee_id": chosen["id"],
                         "ord": 0, "locked": False, "note": ""})
        last_night[chosen["id"]] = tdays[-1]
        after = tdays[-1] + 1
        if after < n and days[after] in free_set:
            force_off.add((chosen["id"], days[after]))
    entra_prox = set()
    if (n - t0) % B == 0:
        # el mes que viene arranca con un bloque nuevo: esa persona trabaja la mañana del último día de este mes
        sig = [iso(parse_date(days[-1]) + timedelta(days=k)) for k in range(1, B + 1)]
        e = proximo(lambda e: all(d not in lic.get(e["id"], ()) for d in sig))
        if e:
            entra_prox.add(e["id"])
    return plan, force_off, entra_prox


def _manana_fija(settings, A, a, last):
    """¿Es la mañana antes de entrar a la noche? No se le saca en los retoques del final.
    La mañana del último día del mes tampoco se toca: la noche puede arrancar el 1 del mes siguiente."""
    if a["shift"] != "T1" or not filtro(settings, "manana_antes_noche"):
        return False
    sig = iso(parse_date(a["date"]) + timedelta(days=1))
    return a["date"] == iso(last) or any(x["employee_id"] == a["employee_id"] and x["date"] == sig and x["shift"] == "T3" for x in A)


def _alinear_bloques(days, fixed_who, closed_shift, first_free, B):
    """Día en que empezó el último bloque de noches antes de first_free.
    Una noche cerrada (25/12, 01/01) no corta el bloque: es un día más del bloque de quien le tocaba.
    Se la queda quien venía haciendo la noche hasta completar sus B días; si ya los tenía, es el
    primer día del bloque siguiente. Así nadie se corre un día por un cierre."""
    closed = lambda t: (days[t], "T3") in closed_shift

    def run_start(t):
        """Primer día (de noche hecha) de la tanda de la persona que tiene la noche t, saltando cierres."""
        who, k = fixed_who[t], t
        j = t - 1
        while j >= 0:
            if fixed_who.get(j) == who:
                k = j
            elif not closed(j):
                break
            j -= 1
        return k

    last = next((t for t in range(first_free - 1, -1, -1) if t in fixed_who), None)
    if last is None:
        return first_free
    s = run_start(last)
    # días cerrados justo antes de la tanda
    g, q = 0, s - 1
    while q >= 0 and q not in fixed_who and closed(q):
        g += 1
        q -= 1
    if not g:
        return s
    if q < 0 or q not in fixed_who:
        return s
    # la tanda anterior (con sus cierres internos) se queda con los cierres que le falten para completar B
    prev_len = q - run_start(q) + 1
    absorbe = min(g, (B - prev_len % B) % B)
    return s - (g - absorbe)


def _fases_cajeros(emps, days, free_set, by_day, closed_shift, B, arranque=None):
    """Fase del ciclo de 12 días (4 noches, 4 tardes, 4 mañanas) de cada cajero titular, sacada de su
    ÚLTIMO bloque de noches de los últimos 12 días armados (no de todo el mes: si el mes anterior se corrió
    un día por un cierre o una licencia, manda cómo vienen ahora).
    Los tres titulares van siempre desfasados 4 días: si uno no tiene noche reciente (ej. volvió de licencia),
    toma la fase que dejan libre los otros. Devuelve {índice de empleado: k} con ((k + t) % CICLO) // B == 0 en la noche."""
    caj = [ei for ei, e in enumerate(emps) if e["positions"].get("cajero") == "principal" and not e.get("fuera")]
    first_free = next((t for t, d in enumerate(days) if d in free_set), None)
    if first_free is None or not caj:
        return {}
    closed = lambda t: (days[t], "T3") in closed_shift
    if arranque and arranque["inicio"] in days:
        # el encargado dijo quién está en la noche y desde cuándo: los demás según el orden de la noche
        orden = [i for i in arranque["orden"] if i in {emps[ei]["id"] for ei in caj}]
        pos = {eid: i for i, eid in enumerate(orden)}
        cid = arranque["cajero"]
        if cid in pos:
            k0 = (-days.index(arranque["inicio"])) % CICLO
            out = {}
            for ei in caj:
                eid = emps[ei]["id"]
                if eid in pos:
                    out[ei] = (k0 - B * ((pos[eid] - pos[cid]) % len(orden))) % CICLO
            return out
    desde = max(0, first_free - CICLO)
    fases = {}
    for ei in caj:
        eid = emps[ei]["id"]
        noche = lambda t: any(a["shift"] == "T3" and a["employee_id"] == eid for a in by_day.get(days[t], ()))
        fin = next((t for t in range(first_free - 1, desde - 1, -1) if noche(t)), None)
        if fin is None:
            continue
        ini = fin
        while ini - 1 >= 0 and (noche(ini - 1) or (closed(ini - 1) and ini - 2 >= 0 and noche(ini - 2))):
            ini -= 1
        # ¿la tanda sigue hasta el primer día a armar (cerrados o días sin armar en el medio no la cortan)?
        t = fin + 1
        while t < first_free and (closed(t) or not by_day.get(days[t])):
            t += 1
        if t >= first_free:
            inicio = ini   # bloque en curso: empezó en ini
        else:
            # bloque terminado: termina en fin (más las noches cerradas que le falten para completar B)
            f = fin
            while f + 1 < len(days) and closed(f + 1) and f - ini + 1 < B:
                f += 1
            inicio = f - B + 1
        fases[ei] = (-inicio) % CICLO
    # los titulares sin noche reciente toman la fase que dejan libre los demás (van desfasados B días)
    if fases and len(caj) * B == CICLO:
        base = next(iter(fases.values()))
        libres = [(base + i * B) % CICLO for i in range(CICLO // B)]
        libres = [k for k in libres if k not in fases.values()]
        faltan = [ei for ei in caj if ei not in fases]
        if len(faltan) == 1 and len(libres) == 1:
            fases[faltan[0]] = libres[0]
    return fases


def _pistero_night_blocks(m, pen, x, emps, days, free_set, by_day, lic, closed_shift, B, night_pistero, in_rueda,
                          ws=None, rueda=True, libre_post=True):
    """Las noches de pistero van en bloques fijos de B días seguidos (continuando los del mes anterior):
    cada bloque lo hace UNA persona entera. Rueda: nadie repite bloque hasta que pasaron los demás."""
    pool = [ei for ei, e in enumerate(emps) if night_pistero(e)]
    if not pool:
        return
    n = len(days)
    # quién hizo de pistero de noche cada día ya armado
    fixed_who = {}
    for t, d in enumerate(days):
        if d not in free_set:
            for a in by_day.get(d, []):
                if a["shift"] == "T3" and a["position"] == "pistero":
                    fixed_who[t] = a["employee_id"]
    # alineación de los bloques: el último comienzo de bloque antes del primer día a armar
    first_free = next((t for t, d in enumerate(days) if d in free_set), 0)
    t0 = _alinear_bloques(days, fixed_who, closed_shift, first_free, B)
    block_of = lambda t: (t - t0) // B
    blocks = sorted({block_of(t) for t, d in enumerate(days) if d in free_set})
    by_eid = {emps[ei]["id"]: ei for ei in pool}
    y = {}
    for b in blocks:
        tdays = [t for t in range(n) if block_of(t) == b]
        ys = []
        for ei in pool:
            if any((ei, t, "T3", "pistero") in x for t in tdays if days[t] in free_set):
                y[ei, b] = m.NewBoolVar("")
                ys.append(y[ei, b])
        if not ys:
            continue
        m.Add(sum(ys) <= 1)
        # si el bloque empezó en días ya armados, lo sigue la misma persona
        who = {fixed_who[t] for t in tdays if t in fixed_who}
        if len(who) == 1 and by_eid.get(next(iter(who))) is not None and (by_eid[next(iter(who))], b) in y:
            m.Add(y[by_eid[next(iter(who))], b] == 1)
        for ei in pool:
            eid = emps[ei]["id"]
            for t in tdays:
                if days[t] not in free_set:
                    continue
                key = (ei, t, "T3", "pistero")
                if key not in x:
                    continue
                if (ei, b) in y:
                    m.Add(x[key] == y[ei, b])   # toda la noche del bloque, la misma persona
                else:
                    m.Add(x[key] == 0)
            after = tdays[-1] + 1
            if libre_post and ws is not None and (ei, b) in y and after < n and days[after] in free_set:
                m.Add(sum(ws[ei, after, s] for s in SH) == 0).OnlyEnforceIf(y[ei, b])   # libre al terminar
    if not rueda:
        return
    # rueda: en cualquier tramo de (cantidad de pisteros de la rueda) bloques, cada uno hace a lo sumo uno
    rueda_pool = [ei for ei in pool if in_rueda(emps[ei])]
    R = max(1, len(rueda_pool))
    past = {}
    for t, eid in fixed_who.items():
        past.setdefault(by_eid.get(eid), set()).add(block_of(t))
    for ei in pool:
        weight = W_NOCHE_RUEDA if ei in rueda_pool else W_NOCHE_RUEDA // 5
        for b in blocks:
            win = range(b - R + 1, b + 1)
            terms = [y[ei, k] for k in win if (ei, k) in y]
            const = sum(1 for k in win if k in past.get(ei, set()) and (ei, k) not in y)
            if not terms:
                continue
            extra = m.NewIntVar(0, R + 1, "")
            m.Add(extra >= sum(terms) + const - 1)
            pen.append((weight, extra))


def _find_holes(A, days_set, settings, extras, closures, year, month):
    """Puestos sin cubrir: [(fecha, turno, puesto, cuántos faltan)]."""
    from rules import staffing_for as need_for
    special = special_hours(*month_bounds(year, month), closures)
    count = defaultdict(int)
    for a in A:
        count[(a["date"], a["shift"], a["position"])] += 1
    holes = []
    for d in sorted(days_set):
        for s in SH:
            if special.get(d, {}).get(s, "") is None:
                continue
            for p, n in need_for(settings["staffing"], extras, d, s).items():
                if count[(d, s, p)] < n:
                    holes.append((d, s, p, n - count[(d, s, p)]))
    return holes


def _repair_holes(result, year, month, hist, emps, licenses, settings, closures, extras, free_set):
    """Repaso final: si quedó un puesto sin cubrir y hay alguien con libres de más que puede hacerlo,
    se lo pone (directo, o con un enroque: un suplente pasa al puesto vacío y el de libres de más ocupa su lugar).
    Nunca pasa el máximo de horas de 4 ni deja turnos pegados."""
    from rules import analyze, rest_events, employee_timeline, staffing_for as need_for
    max_h4 = int(settings.get("max_horas4", 2))
    lic = license_days(licenses)
    special = special_hours(*month_bounds(year, month), closures)
    by_id = {e["id"]: e for e in emps}
    A = result["assignments"]

    def can(e, d, s, p):
        return (e["positions"].get(p) in ("principal", "suplente") and s in (e.get("shifts") or SH)
                and d not in lic.get(e["id"], ()) and special.get(d, {}).get(s, "") is not None
                and not e.get("jornalero") and not e.get("fuera") and not finde_tarde_bloqueada(settings, e, d, s)
                and not libres_a_mano(e))

    def rest_ok(eid, extra, remove=None):
        base = [a for a in A if a is not remove]
        tl = employee_timeline(hist + base + [extra], closures).get(eid, [])
        ev = rest_events(tl)
        if any(k == "pegado" for k, *_ in ev):
            return False
        first, last = month_bounds(year, month)
        h4 = lambda evs: sum(1 for k, d, *_ in evs if k == "hora4" and iso(first) <= d <= iso(last))
        # quien ya pasó el máximo por entrar 3 veces a la noche puede cubrir igual, sin sumar más
        antes = h4(rest_events(employee_timeline(hist + A, closures).get(eid, [])))
        return h4(ev) <= max(max_h4, antes)

    still, fixed = [], 0
    for d, s, p, n in result["holes"]:
        for _ in range(n):
            if d not in free_set or s == "T3":   # las noches van en bloque de 4: no se parchean de a una
                still.append((d, s, p))
                continue
            rep = analyze(year, month, hist + A, emps, licenses, settings, closures, extras)["report"]
            spare = [r["employee_id"] for r in sorted(rep, key=lambda r: r["libres_objetivo"] - r["libres"])
                     if not r["jornalero"] and r["libres"] > r["libres_objetivo"]]
            busy = {a["employee_id"] for a in A if a["date"] == d}
            done = False
            # 1) directo: alguien con libres de más que sabe hacer ese puesto
            for eid in spare:
                e = by_id.get(eid)
                new = {"date": d, "shift": s, "position": p, "employee_id": eid, "ord": 9, "locked": False, "note": ""}
                if e and eid not in busy and can(e, d, s, p) and rest_ok(eid, new):
                    A.append(new)
                    done = True
                    break
            # 2) enroque: X (que está en ese turno y sabe hacer p) pasa a p; Y (libres de más) ocupa el lugar de X
            if not done:
                for a in [a for a in A if a["date"] == d and a["shift"] == s and a["position"] not in (p, "otro")]:
                    x = by_id.get(a["employee_id"])
                    if not x or not can(x, d, s, p) or a.get("locked"):
                        continue
                    q = a["position"]
                    for eid in spare:
                        y = by_id.get(eid)
                        new = {"date": d, "shift": s, "position": q, "employee_id": eid, "ord": 9, "locked": False, "note": ""}
                        if y and eid not in busy and can(y, d, s, q) and rest_ok(eid, new):
                            a["position"] = p
                            A.append(new)
                            done = True
                            break
                    if done:
                        break
            # 3) cambio de turno: X (ese día en otro turno, sabe hacer p en s) pasa al hueco; Y (libres de más) ocupa el lugar de X
            #    ej. falta pistero de noche y Maycol (no hace noches) tiene libres de más: un pistero de la tarde pasa a la noche
            if not done:
                for a in [a for a in A if a["date"] == d and a["shift"] not in (s, "T3") and a["position"] != "otro" and not a.get("locked")]:
                    x = by_id.get(a["employee_id"])
                    if not x or not can(x, d, s, p) or _manana_fija(settings, A, a, month_bounds(year, month)[1]):
                        continue
                    moved = {**a, "shift": s, "position": p}
                    if not rest_ok(x["id"], moved, remove=a):
                        continue
                    for eid in spare:
                        y = by_id.get(eid)
                        new = {"date": d, "shift": a["shift"], "position": a["position"], "employee_id": eid,
                               "ord": 9, "locked": False, "note": ""}
                        if y and eid not in busy and can(y, d, a["shift"], a["position"]) and rest_ok(eid, new):
                            a["shift"], a["position"] = s, p
                            A.append(new)
                            done = True
                            break
                    if done:
                        break
            if done:
                fixed += 1
            else:
                still.append((d, s, p))
    result["reparados"] = fixed
    need_ok = lambda d, s, p: need_for(settings["staffing"], extras, d, s).get(p, 0)
    result["faltantes"] = [f"{fmt_day(d)} {SHIFT_NAME[s]}: falta {POS_NAME[p]} x1" for d, s, p in still
                           if sum(1 for a in A if a["date"] == d and a["shift"] == s and a["position"] == p) < need_ok(d, s, p)]
    result["holes"] = still


def _solve(strict, emps, staffing, locked, days, free_set, by_day, lic, B, max_h4,
           target_libres, max_seg, month_days, closed_shift, closed_d, time_limit, night_bonus=False,
           prefer=frozenset(), extras=None, hints=None, force_off=None, max_lib_trab=1, F=None, arranque=None,
           entra_prox=frozenset(), noche_prox=None):
    F = F or {}
    on = lambda k: F.get(k, True)
    m = cp_model.CpModel()
    pen = []
    shortfalls = []
    sin_manana = []
    x = {}
    ws = {}
    off = {}
    month_set = set(month_days)
    locked_keys = {}
    for a in locked:
        locked_keys[(a["employee_id"], a["date"], a["shift"], a["position"])] = a

    # Rueda de noches de los pisteros: cada uno hace su bloque y no vuelve hasta que pasen todos.
    # En cualquier ventana de (bloque x cantidad de pisteros) días, nadie hace más de un bloque de noches.
    def night_pistero(e):
        """Pisteros que hacen noches: van en bloques de 4 seguidas."""
        return (e["positions"].get("pistero") in ("principal", "suplente") and "T3" in (e.get("shifts") or SH)
                and not e.get("jornalero") and not e.get("fuera") and e["positions"].get("cajero") != "principal")

    def in_rueda(e):
        """La rueda la hacen los pisteros que no son suplentes de cajero (esos quedan para cubrir cajeros)."""
        return night_pistero(e) and "cajero" not in e["positions"]
    night_pool = [e for e in emps if in_rueda(e)] if not night_bonus else []
    rueda = B * len(night_pool)
    # días en que algún cajero titular está de licencia: ahí el suplente puede cubrir sólo esas noches
    fases = _fases_cajeros(emps, days, free_set, by_day, closed_shift, B, arranque=arranque)
    titular_lic = set()
    for e in emps:
        if e["positions"].get("cajero") == "principal":
            titular_lic |= lic.get(e["id"], set())

    for ei, e in enumerate(emps):
        eid = e["id"]
        fuera = bool(e.get("fuera"))
        encargado = "otro" in e["positions"]
        jornal_dias = int(e.get("jornal_dias") or 0)
        rot = ("cajero" in e["positions"] or "pistero" in e["positions"]) and not fuera
        caj_principal = e["positions"].get("cajero") == "principal"
        # Cajeros titulares: ciclo fijo de calendario de 12 días. 4 noches seguidas (sin libres),
        # 4 días de tarde y 4 de mañana (los libres caen ahí); el día 4 de la mañana a las 22:00 entra la noche.
        phase_mode = caj_principal and strict and not fuera
        rot = rot and not phase_mode
        jornalero = bool(e.get("jornalero"))
        a_mano = libres_a_mano(e) and not fuera   # trabaja todos los días; los libres los pone el encargado
        allowed = set(e.get("shifts") or SH)   # turnos que puede hacer (ej. Belén sólo la mañana)
        fuera_shift = "T1" if "T1" in allowed else next(s for s in SH if s in allowed)
        lic_e = lic.get(eid, set())

        L0 = [m.NewBoolVar("") for _ in SH]
        m.AddExactlyOne(L0)
        c0 = m.NewIntVar(0, B, "")
        full0 = m.NewBoolVar("")
        m.Add(c0 == B).OnlyEnforceIf(full0)
        m.Add(c0 <= B - 1).OnlyEnforceIf(full0.Not())
        prevL, prevc, prevfull = L0, c0, full0

        for t, d in enumerate(days):
            is_free = d in free_set
            wv = {}
            for s in SH:
                v = m.NewBoolVar("")
                wv[s] = v
                ws[ei, t, s] = v
            if is_free:
                onlic = d in lic_e
                for s in SH:
                    xs = []
                    for p in ["cajero", "shop", "pistero", "auxiliar", "otro"]:
                        lvl = e["positions"].get(p)
                        is_locked = (eid, d, s, p) in locked_keys
                        if (onlic or (d, s) in closed_shift) and not is_locked:
                            continue
                        if a_mano and dia_libre_fijo(e, d) and not is_locked:
                            continue   # su día libre fijo (ej. Silvia los domingos)
                        if fuera and not is_locked:
                            if p != "otro" or s != fuera_shift:
                                continue
                            xv = m.NewBoolVar("")
                            x[ei, t, s, p] = xv
                            xs.append(xv)
                            continue
                        if p == "otro" and not is_locked:
                            continue   # "otras tareas" sólo las pone el encargado a mano (o con "fuera de planilla")
                        # "ocasional" (ej. Soledad en limpieza) sólo si el encargado lo aplicó/fijó
                        if not is_locked and (lvl in (None, "ocasional") or s not in allowed
                                              or staffing_for(staffing, extras, d, s).get(p, 0) == 0):
                            continue
                        if (not is_locked and encargado and s == "T2" and on("encargado_sin_tarde_finde")
                                and parse_date(d).weekday() >= 5):
                            continue   # filtro: el encargado no hace la tarde sábado ni domingo
                        xv = m.NewBoolVar("")
                        x[ei, t, s, p] = xv
                        xs.append(xv)
                        if is_locked:
                            m.Add(xv == 1)
                        if (eid, d, s, p) in prefer:
                            pen.append((-W_KEEP, xv))
                        if hints and (eid, d, s, p) in hints:
                            m.AddHint(xv, 1)
                        if lvl == "suplente":
                            pen.append((W_SUP_NOCHE if (s == "T3" and p == "cajero") else W_SUP, xv))
                    m.Add(wv[s] == sum(xs)) if xs else m.Add(wv[s] == 0)
            else:
                shifts = {a["shift"] for a in by_day.get(d, []) if a["employee_id"] == eid}
                latest = max(shifts, key=SH.index) if shifts else None
                for s in SH:
                    m.Add(wv[s] == (1 if s == latest else 0))
            work = sum(wv.values())
            m.Add(work <= 1)
            if is_free and (eid, d) in (force_off or ()) and not any(k[0] == eid and k[1] == d for k in locked_keys):
                m.Add(work == 0)   # libre obligatorio (ej. el día siguiente a terminar las noches)
            if jornalero and not jornal_dias and is_free and d in month_set:
                pen.append((W_JORNAL, work))
            if a_mano and is_free and any((ei, t, s, p) in x for s in SH for p in POS_NAME):
                pen.append((W_TRABAJA_SIEMPRE, 1 - work))
            o = m.NewBoolVar("")
            m.Add(o + work == 1)
            off[ei, t] = o

            # --- estado de rotación ---
            L = [m.NewBoolVar("") for _ in SH]
            m.AddExactlyOne(L)
            sw = []
            for i, s in enumerate(SH):
                m.Add(L[i] >= wv[s])
                m.Add(L[i] == prevL[i]).OnlyEnforceIf(o)
                b = m.NewBoolVar("")
                m.AddBoolAnd([wv[s], prevL[i]]).OnlyEnforceIf(b)
                m.AddBoolOr([wv[s].Not(), prevL[i].Not()]).OnlyEnforceIf(b.Not())
                sw.append(b)
            same = m.NewBoolVar("")
            m.Add(same == sum(sw))
            switch = m.NewBoolVar("")
            m.Add(switch + same == work)

            prevfull_before = prevfull
            if rot:
                c = m.NewIntVar(0, B, "")
                if d in closed_d:
                    # estación cerrada: si venía de noche sin completar el bloque, el cierre cuenta como una noche más
                    sigue = m.NewBoolVar("")
                    m.AddBoolAnd([prevL[SH.index("T3")], prevfull.Not()]).OnlyEnforceIf(sigue)
                    m.AddBoolOr([prevL[SH.index("T3")].Not(), prevfull]).OnlyEnforceIf(sigue.Not())
                    m.Add(c == prevc + 1).OnlyEnforceIf(sigue)
                    m.Add(c == prevc).OnlyEnforceIf([o, sigue.Not()])
                else:
                    m.Add(c == prevc).OnlyEnforceIf(o)
                if t > 0 and days[t - 1] in closed_d:
                    # entra a la noche justo después de un cierre: el cierre puede haber sido el 1.er día de su bloque
                    m.Add(c >= 1).OnlyEnforceIf(switch)
                    m.Add(c <= 2).OnlyEnforceIf([switch, wv["T3"]])
                    m.Add(c == 1).OnlyEnforceIf([switch, wv["T3"].Not()])
                else:
                    m.Add(c == 1).OnlyEnforceIf(switch)
                ext = m.NewBoolVar("")
                m.AddImplication(ext, same)
                m.AddImplication(ext, prevfull)
                m.Add(c == prevc + 1 - ext).OnlyEnforceIf(same)
                full = m.NewBoolVar("")
                m.Add(c == B).OnlyEnforceIf(full)
                m.Add(c <= B - 1).OnlyEnforceIf(full.Not())
                early = m.NewBoolVar("")
                m.Add(early >= switch - prevfull)
                wrong = m.NewBoolVar("")
                for i, s in enumerate(SH):
                    for s2 in SH:
                        if s2 not in (s, next_allowed(s, allowed)):
                            m.Add(wrong >= wv[s2] + prevL[i] - 1)
                if is_free:
                    if caj_principal and strict:
                        m.Add(early == 0)
                        m.Add(wrong == 0)
                        m.Add(ext == 0)
                    elif caj_principal:
                        pen += [(W_CAJERO_RULE, early), (W_CAJERO_RULE, wrong), (W_CAJERO_RULE, ext)]
                    else:
                        pen += [(W_EARLY, early), (W_WRONG_ORDER, wrong), (W_EXT, ext)]
                prevc, prevfull = c, full
            elif is_free and not phase_mode:
                pen.append((W_SWITCH_FIJO, switch))
            if rot and is_free and on("sin_libre_en_noche") and d not in closed_d:
                # en la noche nadie tiene libre: libre después de una noche sin haber completado el bloque
                gap = m.NewBoolVar("")
                m.Add(gap >= o + prevL[SH.index("T3")] + (1 - prevfull_before) - 2)
                pen.append((W_NOCHE_LIBRE, gap))
            prevL = L

        # --- ciclo de calendario de los cajeros titulares ---
        if phase_mode:
            z = [m.NewBoolVar("") for _ in range(CICLO)]
            m.AddExactlyOne(z)
            mismatches, observed = {}, 0
            for k in range(CICLO):
                mismatch = 0
                for t, d in enumerate(days):
                    blk = ((k + t) % CICLO) // B      # 0 = noche, 1 = tarde, 2 = mañana
                    if d in free_set:
                        if blk == 0:
                            if d in lic_e or (d, "T3") in closed_shift:
                                m.Add(ws[ei, t, "T1"] + ws[ei, t, "T2"] == 0).OnlyEnforceIf(z[k])
                            else:
                                m.Add(ws[ei, t, "T3"] == 1).OnlyEnforceIf(z[k])
                        elif blk == 1:
                            m.Add(ws[ei, t, "T1"] + ws[ei, t, "T3"] == 0).OnlyEnforceIf(z[k])
                            if (k + t) % CICLO == B and on("libre_post_noche"):
                                # el día siguiente a terminar las noches: libre
                                m.Add(ws[ei, t, "T2"] == 0).OnlyEnforceIf(z[k])
                        else:
                            m.Add(ws[ei, t, "T2"] + ws[ei, t, "T3"] == 0).OnlyEnforceIf(z[k])
                    elif by_day.get(d):
                        # día ya armado: ¿coincide con esta fase?
                        sh = {a["shift"] for a in by_day[d] if a["employee_id"] == eid}
                        if blk == 0:
                            bad = "T3" not in sh and d not in lic_e and (d, "T3") not in closed_shift
                        elif blk == 1:
                            bad = bool(sh & {"T1", "T3"})
                        else:
                            bad = bool(sh & {"T2", "T3"})
                        mismatch += 1 if bad else 0
                        if k == 0 and sh:
                            observed += 1
                mismatches[k] = mismatch
                if mismatch:
                    pen.append((W_FASE_HIST * mismatch, z[k]))
            if ei in fases:
                # cómo viene ahora (su último bloque de noches) define el ciclo: se sigue sí o sí desde ahí
                m.Add(z[fases[ei]] == 1)
            elif observed >= B:
                # lo ya armado define el ciclo: se sigue sí o sí desde ahí (no se corre por un cierre o un libre)
                best = min(mismatches.values())
                for k, mm in mismatches.items():
                    if mm > best:
                        m.Add(z[k] == 0)

        # --- la mañana antes de entrar a la noche se trabaja sí o sí (así gana las 4 horas) ---
        # sólo se exceptúan la licencia y la estación cerrada ese día
        if on("manana_antes_noche") and "T1" in allowed and not fuera:
            def manana(t):
                d = days[t]
                return (d in free_set and d not in lic_e and (d, "T1") not in closed_shift and (eid, d) not in (force_off or ()))
            for t in range(1, len(days)):
                if manana(t - 1):
                    v = m.NewBoolVar("")
                    m.Add(v >= ws[ei, t, "T3"] - ws[ei, t - 1, "T3"] - ws[ei, t - 1, "T1"])
                    sin_manana.append(v)
            u = len(days) - 1   # último día del mes: la noche arranca el 1 del mes siguiente
            if manana(u) and noche_prox and noche_prox not in lic_e:
                entra = 1 if eid in entra_prox else 0
                if phase_mode:
                    entra = z[(-(u + 1)) % CICLO]
                if phase_mode or entra:
                    v = m.NewBoolVar("")
                    m.Add(v >= entra - ws[ei, u, "T1"])
                    sin_manana.append(v)

        # --- rueda de noches (pisteros) ---
        if "T3" in allowed and not night_bonus and not phase_mode and not night_pistero(e) and on("noche_bloque"):
            # La noche la hace siempre la misma persona 4 noches seguidas (cajero y pistero).
            # Una noche de cierre (25/12, 01/01) cuenta dentro del bloque. Sólo se corta si no queda otra.
            def night(t):
                if t < 0:
                    return 0
                return 1 if (days[t], "T3") in closed_shift else ws[ei, t, "T3"]
            for t in range(len(days)):
                if not any(days[k] in free_set for k in range(t, min(t + B + 1, len(days)))):
                    continue
                if (days[t], "T3") in closed_shift or days[t] in titular_lic:
                    continue   # noches de un cajero titular de licencia: el suplente cubre sólo esas
                start = m.NewBoolVar("")
                m.Add(start >= ws[ei, t, "T3"] - night(t - 1))
                for k in range(1, B):
                    if t + k >= len(days):
                        break
                    dk = days[t + k]
                    if dk not in free_set or (dk, "T3") in closed_shift or dk in lic_e or dk in titular_lic:
                        continue
                    short = m.NewBoolVar("")
                    m.Add(short >= start - ws[ei, t + k, "T3"])
                    pen.append((W_NOCHE_BLOQUE, short))
                if t + B < len(days) and days[t + B] in free_set:
                    five = m.NewBoolVar("")
                    m.Add(five >= sum(night(t + k) for k in range(B + 1)) - B)
                    pen.append((W_NOCHE_BLOQUE, five))

        # --- descansos y horas de 4 ---
        h4_terms = []
        h4_const = 0
        for t in range(1, len(days)):
            d = days[t]
            touches_free = d in free_set or days[t - 1] in free_set
            if touches_free:
                m.Add(ws[ei, t - 1, "T2"] + ws[ei, t, "T3"] <= 1)
            if d in month_set:
                for sp, sn in (("T2", "T1"), ("T1", "T3")):
                    hv = m.NewBoolVar("")
                    m.Add(hv >= ws[ei, t - 1, sp] + ws[ei, t, sn] - 1)
                    m.Add(hv <= ws[ei, t - 1, sp])
                    m.Add(hv <= ws[ei, t, sn])
                    h4_terms.append(hv)
                    if touches_free:
                        pen.append((W_H4, hv))
                if d not in free_set:
                    shifts = {a["shift"] for a in by_day.get(d, []) if a["employee_id"] == eid}
                    if {"T3", "T2"} <= shifts:
                        h4_const += 1
        excess = m.NewIntVar(0, 62, "")
        m.Add(excess >= sum(h4_terms) + h4_const - max_h4)
        pen.append((W_H4_EXCESS, excess))

        # --- libres del mes ---
        # Tope de libres = libres_objetivo prorrateado por los días que no está de licencia.
        # Los días del mes que no están armados (antes de "desde") no se cuentan.
        month_idx = [t for t, d in enumerate(days) if d in month_set]
        counted = [t for t in month_idx if days[t] in free_set or by_day.get(days[t])]
        avail = [t for t in counted if days[t] not in lic_e and days[t] not in closed_d]
        target = libres_target(target_libres, len(avail), len([t for t in month_idx if days[t] not in closed_d]))
        off_sum = sum(off[ei, t] for t in avail)
        if jornalero and jornal_dias:
            # jornalero con días por mes: lo más cerca posible de esos días (prorrateado si no está todo el mes)
            open_days = len([t for t in month_idx if days[t] not in closed_d])
            goal = int(jornal_dias * len(avail) / open_days + 0.5) if open_days else jornal_dias
            worked = sum(1 - off[ei, t] for t in avail)
            # lo configurado es un TOPE: nunca más jornales de los puestos (si falta gente, queda "Falta" a la vista)
            fixed_worked = sum(1 for t in avail if days[t] not in free_set
                               and any(a["employee_id"] == eid for a in by_day.get(days[t], [])))
            if on("jornales_tope"):
                m.Add(worked <= max(goal, fixed_worked))
                # y trabaja los jornales que tiene puestos (es la titular del spot de la tarde): no se le recortan
                dev = m.NewIntVar(0, 62, "")
                m.Add(dev >= goal - worked)
                pen.append((W_JORNAL_FALTA, dev))
            else:
                # sin el filtro: los jornales son una guía (lo más cerca posible, de más o de menos)
                dev = m.NewIntVar(0, 62, "")
                m.Add(dev >= goal - worked)
                m.Add(dev >= worked - goal)
                pen.append((W_JORNAL_DESVIO, dev))
        if jornalero:
            avail = []   # el jornalero no tiene mínimo ni tope de libres
        if not jornalero and not a_mano:
            # Días libres trabajados: si hace falta, alguien puede trabajar un libre suyo,
            # hasta el máximo de la configuración (y repartido: primero uno a cada uno).
            falta = m.NewIntVar(0, 62, "")
            m.Add(falta >= target - off_sum)
            permitido = m.NewIntVar(0, max(0, max_lib_trab), "")
            exceso = m.NewIntVar(0, 62, "")
            m.Add(permitido + exceso >= falta)
            pen.append((W_LIBRE_TRABAJADO, permitido))
            pen.append((W_LIBRES_FALTAN, exceso))
            shortfalls.append(exceso)
            # libres de más (sólo si sobra gente): parejos, el segundo de más cuesta más que el primero
            for step in range(0, 4):
                over = m.NewIntVar(0, 62, "")
                m.Add(over >= off_sum - target - step)
                pen.append((W_LIBRES_EXCESO, over))

        # --- días seguidos ---
        K = max_seg + 1
        for t in range(K - 1, len(days)):
            if days[t] in free_set and not a_mano:
                v = m.NewIntVar(0, K, "")
                m.Add(v >= sum(1 - off[ei, k] for k in range(t - K + 1, t + 1)) - max_seg)
                pen.append((W_SEGUIDOS, v))

        # --- al menos un libre por semana (lun-dom) ---
        week = []
        for t, d in enumerate(days):
            week.append(t)
            if parse_date(d).weekday() == 6 or t == len(days) - 1:
                tt = [k for k in week if days[k] in month_set and days[k] not in lic_e and days[k] not in closed_d]
                if len(tt) >= 5 and any(days[k] in free_set for k in tt) and on("libre_semanal") and not a_mano:
                    z = m.NewBoolVar("")
                    m.Add(sum(off[ei, k] for k in tt) + z >= 1)
                    pen.append((W_SEMANA_SIN_LIBRE, z))
                week = []

    # --- noches de pistero: calendario fijo de bloques de 4 días; el generador elige QUIÉN hace cada bloque ---
    if not night_bonus and on("noche_bloque") and not on("noche_rueda"):
        # sin la rueda: los bloques de 4 los reparte el generador (las noches no vienen armadas de antes)
        _pistero_night_blocks(m, pen, x, emps, days, free_set, by_day, lic, closed_shift, B, night_pistero, in_rueda,
                              ws=ws, rueda=False, libre_post=on("libre_post_noche"))
    # con la rueda, las noches de pistero ya vienen armadas (ver _plan_pistero_nights): acá sólo se respetan

    # --- dotación ---
    unfilled = []
    for t, d in enumerate(days):
        if d not in free_set:
            continue
        for s in SH:
            if (d, s) in closed_shift:
                continue
            for p, need in staffing_for(staffing, extras, d, s).items():
                vars_ = [x[ei, t, s, p] for ei in range(len(emps)) if (ei, t, s, p) in x]
                n_locked = sum(1 for k in locked_keys if k[1] == d and k[2] == s and k[3] == p)
                need = max(int(need), n_locked)   # dotación exacta (más sólo si el encargado lo fijó)
                if need == 0:
                    continue
                u = m.NewIntVar(0, need, "")
                m.Add(sum(vars_) + u == need)
                pen.append(((130 if s == "T3" else 100) if night_bonus else W_UNFILLED, u))
                unfilled.append((d, s, p, u))

    pen += [(W_MANANA_NOCHE, v) for v in sin_manana]
    m.Minimize(sum(w * v for w, v in pen))
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = time_limit
    solver.parameters.num_search_workers = 8
    solver.parameters.random_seed = 7
    status = solver.Solve(m)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return {"ok": False, "msg": "No se encontró una combinación válida. Revisá los candados o los puestos."}

    out = []
    order = defaultdict(int)
    for (ei, t, s, p), v in x.items():
        if solver.Value(v):
            d = days[t]
            eid = emps[ei]["id"]
            out.append({"date": d, "shift": s, "position": p, "employee_id": eid,
                        "ord": order[(d, s, p)], "locked": bool(locked_keys.get((eid, d, s, p), {}).get("locked")),
                        "note": locked_keys.get((eid, d, s, p), {}).get("note", "") or (OTROS_SERVICIOS if p == "otro" else "")})
            order[(d, s, p)] += 1
    out.sort(key=lambda a: (a["date"], SH.index(a["shift"]), a["position"], a["ord"]))
    faltantes = [
        f"{fmt_day(d)} {SHIFT_NAME[s]}: falta {POS_NAME[p]} x{solver.Value(u)}"
        for d, s, p, u in unfilled if solver.Value(u)
    ]
    return {
        "ok": True,
        "assignments": out,
        "faltantes": faltantes,
        "holes": [(d, s, p, solver.Value(u)) for d, s, p, u in unfilled if solver.Value(u)],
        "optimo": status == cp_model.OPTIMAL,
        "sin_manana": sum(solver.Value(v) for v in sin_manana),
        "libres_cortos": any(solver.Value(u) > 0 for u in shortfalls),
        "costo": solver.ObjectiveValue(),
    }
