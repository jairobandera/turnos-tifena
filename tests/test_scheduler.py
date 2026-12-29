"""Genera diciembre 2026 a partir de las planillas reales (16-29/11) y verifica las reglas."""
from datetime import timedelta

import pytest

import db
import rules
import scheduler
from conftest import emp_id


@pytest.fixture
def diciembre(conn):
    luis, maycol = emp_id(conn, "Elias"), emp_id(conn, "Maycol")  # "luis" = empleado con vacaciones de prueba
    conn.execute("INSERT INTO licenses(employee_id, start, end, kind) VALUES (?, '2026-12-10', '2026-12-19', 'Vacaciones')", (luis,))
    conn.commit()
    # el encargado se asigna "corte de pasto" el 05/12 a la mañana
    db.replace_assignments(conn, "2026-12-01", "2026-12-31", [
        {"date": "2026-12-05", "shift": "T1", "position": "otro", "employee_id": maycol, "note": "Corte de pasto"}])
    emps, settings, lic = db.get_employees(conn), db.get_settings(conn), db.get_licenses(conn)
    settings["tiempo_generador"] = 30
    f, l = db.month_bounds(2026, 11)
    r = scheduler.generate(2026, 11, emps, db.get_assignments(conn, f, l), lic, settings, desde="2026-11-30")
    db.replace_assignments(conn, f, l, r["assignments"])
    f, l = db.month_bounds(2026, 12)
    r = scheduler.generate(2026, 12, emps, db.get_assignments(conn, f - timedelta(days=20), l), lic, settings)
    assert r["ok"]
    full = db.get_assignments(conn, f - timedelta(days=20), f - timedelta(days=1)) + r["assignments"]
    return {"r": r, "analysis": rules.analyze(2026, 12, full, emps, lic, settings), "luis": luis, "maycol": maycol, "conn": conn,
            "settings": settings}


def test_todo_cubierto_y_cajeros_estrictos(diciembre):
    r = diciembre["r"]
    assert r["faltantes"] == []
    assert r["estricto"] is True
    msgs = [i["msg"] for i in diciembre["analysis"]["issues"] if i["level"] in ("error", "warn")]
    assert not [m for m in msgs if "antes de cambiar" in m or "le toca" in m or "seguidas" in m], msgs


def test_nadie_supera_sus_libres_ni_horas4(diciembre):
    for row in diciembre["analysis"]["report"]:
        if row["jornalero"]:
            continue   # los jornaleros (Soledad, Fabiana) no tienen tope de libres
        # si sobra gente puede haber libres de más, pero repartidos (nadie con más de 2 de más)
        assert row["libres"] <= row["libres_objetivo"] + 2, row["name"]
        # el máximo sólo se puede pasar por las mañanas antes de entrar a la noche
        noche = [a["date"] for a in diciembre["r"]["assignments"] if a["employee_id"] == row["employee_id"] and a["shift"] == "T3"]
        otras = [d for d in row["horas4_fechas"] if d not in noche]
        assert row["horas4"] <= diciembre["settings"]["max_horas4"] or not otras, row["name"]


def test_licencia_respetada(diciembre):
    luis = diciembre["luis"]
    assert not [a for a in diciembre["r"]["assignments"] if a["employee_id"] == luis and "2026-12-10" <= a["date"] <= "2026-12-19"]
    row = next(x for x in diciembre["analysis"]["report"] if x["employee_id"] == luis)
    assert row["libres_objetivo"] == 4  # 6 * 21/31


def test_otras_tareas_se_mantienen_y_no_cubren_puesto(diciembre):
    maycol = diciembre["maycol"]
    dia = [a for a in diciembre["r"]["assignments"] if a["date"] == "2026-12-05"]
    mine = [a for a in dia if a["employee_id"] == maycol]
    assert len(mine) == 1 and mine[0]["position"] == "otro" and mine[0]["note"] == "Corte de pasto"
    pisteros_t1 = [a for a in dia if a["shift"] == "T1" and a["position"] == "pistero"]
    assert len(pisteros_t1) >= 2


def test_sin_turnos_pegados(diciembre):
    assert not [i for i in diciembre["analysis"]["issues"] if "sin descanso" in i["msg"]]


def test_rehacer_final_de_mes_respeta_tope_de_libres(conn):
    """Rehacer sólo los últimos días tiene que seguir viendo los libres de todo el mes."""
    emps, settings, lic = db.get_employees(conn), db.get_settings(conn), db.get_licenses(conn)
    f, l = db.month_bounds(2026, 12)
    r = scheduler.generate(2026, 12, emps, db.get_assignments(conn, f - timedelta(days=20), l), lic, settings)
    db.replace_assignments(conn, f, l, r["assignments"])
    cur = db.get_assignments(conn, f - timedelta(days=20), l)
    r2 = scheduler.generate(2026, 12, emps, cur, lic, settings, desde="2026-12-28", mode="rehacer")
    assert r2["ok"] and r2["generated_days"] == ["2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31"]
    full = db.get_assignments(conn, f - timedelta(days=20), f - timedelta(days=1)) + r2["assignments"]
    rep = rules.analyze(2026, 12, full, emps, lic, settings)["report"]
    assert all(row["libres"] <= row["libres_objetivo"] + 2 for row in rep if not row["jornalero"]), [(x["name"], x["libres"]) for x in rep]


def test_generador_no_pone_ocasionales_solo(diciembre):
    sol = [e["id"] for e in db.get_employees(diciembre["conn"]) if e["name"] == "Soledad"][0]
    assert not [a for a in diciembre["r"]["assignments"] if a["employee_id"] == sol and a["position"] == "auxiliar"]


def test_generador_respeta_cierres(conn):
    emps, settings, lic = db.get_employees(conn), db.get_settings(conn), db.get_licenses(conn)
    f, l = db.month_bounds(2026, 12)
    cl = rules.expand_closures(db.get_closures(conn), f - timedelta(days=20), l + timedelta(days=1))
    r = scheduler.generate(2026, 12, emps, db.get_assignments(conn, f - timedelta(days=20), l), lic, settings, closures=cl)
    assert r["ok"] and r["faltantes"] == []
    assert not [x for x in r["assignments"] if x["date"] == "2026-12-25"]
    assert {x["shift"] for x in r["assignments"] if x["date"] == "2026-12-26"} == {"T1", "T2", "T3"}
    full = db.get_assignments(conn, f - timedelta(days=20), f - timedelta(days=1)) + r["assignments"]
    rep = rules.analyze(2026, 12, full, emps, lic, settings, cl)["report"]
    assert all(x["libres"] <= x["libres_objetivo"] + 2 for x in rep if not x["jornalero"])


def test_reglas_fijas_y_sin_refuerzos(diciembre):
    """Belén sólo mañana, Soledad sólo tarde, Maycol nunca noche; nunca 2 en el spot ni pisteros de más."""
    from collections import Counter
    conn = diciembre["conn"]
    names = {e["id"]: e["name"] for e in db.get_employees(conn)}
    st = db.get_settings(conn)["staffing"]
    gen = [a for a in diciembre["r"]["assignments"] if a["date"] >= "2026-12-01"]
    assert not [a for a in gen if names[a["employee_id"]] == "Belen" and a["shift"] != "T1"]
    assert not [a for a in gen if names[a["employee_id"]] == "Soledad" and a["shift"] != "T2"]
    assert not [a for a in gen if names[a["employee_id"]] == "Maycol" and a["shift"] == "T3"]
    cnt = Counter((a["date"], a["shift"], a["position"]) for a in gen if a["position"] != "otro")
    assert all(n <= st[s].get(p, 0) for (d, s, p), n in cnt.items()), [k for k, n in cnt.items() if n > st[k[1]].get(k[2], 0)]


def test_jornalera_absorbe_lo_que_sobra(diciembre):
    rep = {r["name"]: r for r in diciembre["analysis"]["report"]}
    assert rep["Soledad"]["jornalero"]
    assert not [i for i in diciembre["analysis"]["issues"] if "Soledad" in i["msg"] and "libres" in i["msg"]]


def _generar(conn, extras=None):
    emps, settings, lic = db.get_employees(conn), db.get_settings(conn), db.get_licenses(conn)
    f, l = db.month_bounds(2026, 12)
    cl = rules.expand_closures(db.get_closures(conn), f - timedelta(days=20), l + timedelta(days=1))
    return scheduler.generate(2026, 12, emps, db.get_assignments(conn, f - timedelta(days=20), l), lic, settings,
                              closures=cl, extras=extras or {})


def test_dia_especial_agrega_pistero(conn):
    conn.execute("INSERT INTO special_days(date, shift, extra_pisteros, note, yearly) VALUES ('2026-12-20', 'T2', 1, 'Feriado', 0)")
    conn.commit()
    ex = rules.expand_special_days(db.get_special_days(conn), "2026-12-01", "2026-12-31")
    assert ex == {("2026-12-20", "T2"): 1}
    r = _generar(conn, ex)
    assert r["ok"]
    pist = [a for a in r["assignments"] if a["date"] == "2026-12-20" and a["shift"] == "T2" and a["position"] == "pistero"]
    assert len(pist) == 3
    otros = [a for a in r["assignments"] if a["date"] == "2026-12-21" and a["shift"] == "T2" and a["position"] == "pistero"]
    assert len(otros) == 2


def test_encargado_fuera_de_planilla(conn):
    db.save_settings(conn, {"encargado_fuera": True})
    r = _generar(conn)
    assert r["ok"]
    maycol = [e["id"] for e in db.get_employees(conn) if e["name"] == "Maycol"][0]
    mine = [a for a in r["assignments"] if a["employee_id"] == maycol and a["date"] >= "2026-12-01"]
    assert mine and all(a["position"] == "otro" and a["note"] == "Otros servicios" for a in mine)



def test_silvia_libra_domingos_y_valeria_nunca(conn, diciembre):
    """Silvia trabaja de lunes a sábado (sólo libra los domingos, que cubre Fabiana) y Valeria todos los días
    a la tarde. Los demás libres los pone Maycol a mano: la app avisa, sin error y sólo para ellas."""
    sil, val, fab = (emp_id(conn, n) for n in ("Silvia", "Valeria", "Fabiana"))
    aux = {(a["date"], a["shift"]): a["employee_id"] for a in diciembre["r"]["assignments"] if a["position"] == "auxiliar"}
    for n in range(1, 32):
        d = f"2026-12-{n:02d}"
        assert aux[d, "T1"] == (fab if db.parse_date(d).weekday() == 6 else sil), d
        assert aux[d, "T2"] == val, d
    msgs = [i for i in diciembre["analysis"]["issues"] if "se ponen a mano" in i["msg"]]
    assert {i["employee_id"] for i in msgs} == {sil, val} and all(i["level"] == "warn" for i in msgs)
    assert any(i["employee_id"] == val and "días seguidos" in i["msg"] for i in diciembre["analysis"]["issues"])


def test_migracion_libres_a_mano(conn):
    """Una base de antes (sin la columna) queda con Silvia y Valeria configuradas; lo que se cambie después se respeta."""
    conn.execute("ALTER TABLE employees DROP COLUMN libres_fijos")
    conn.execute("UPDATE employees SET shifts = 'T3,T1,T2' WHERE name = 'Valeria'")
    db.init_schema(conn)
    emps = {e["name"]: e for e in db.get_employees(conn)}
    assert emps["Silvia"]["libres_fijos"] == "domingo"
    assert emps["Valeria"]["libres_fijos"] == "ninguno" and emps["Valeria"]["shifts"] == ["T2"]
    assert emps["Fabiana"]["libres_fijos"] is None and emps["Andres"]["libres_fijos"] is None
    db.save_employee(conn, {"name": "Silvia", "libres_fijos": None}, emps["Silvia"]["id"])
    db.init_schema(conn)
    assert {e["name"]: e for e in db.get_employees(conn)}["Silvia"]["libres_fijos"] is None


def test_ciclo_de_12_dias_de_los_cajeros(conn):
    """Bloques de 4 días de calendario: Jairo mañana 28/11-01/12 y noche desde el 02/12; noches siempre de un titular."""
    emps, settings, lic = db.get_employees(conn), db.get_settings(conn), db.get_licenses(conn)
    for y, m, desde in [(2026, 11, "2026-11-30"), (2026, 12, None)]:
        f, l = db.month_bounds(y, m)
        cl = rules.expand_closures(db.get_closures(conn), f - timedelta(days=20), l + timedelta(days=1))
        r = scheduler.generate(y, m, emps, db.get_assignments(conn, f - timedelta(days=20), l), lic, settings,
                               desde=desde, closures=cl)
        db.replace_assignments(conn, f, l, r["assignments"])
    A = db.get_assignments(conn, "2026-11-28", "2026-12-31")
    ids = {e["name"]: e["id"] for e in emps}
    jairo = {a["date"]: a["shift"] for a in A if a["employee_id"] == ids["Jairo"]}
    assert all(jairo.get(d) in (None, "T1") for d in ["2026-11-28", "2026-11-29", "2026-11-30", "2026-12-01"])
    assert all(jairo.get(d) == "T3" for d in ["2026-12-02", "2026-12-03", "2026-12-04", "2026-12-05"])
    titulares = {ids["Jairo"], ids["Guillermo"], ids["Fabricio"]}
    for d in db.date_range("2026-12-01", "2026-12-31"):
        ds = d.isoformat()
        if ds == "2026-12-25":
            continue   # estación cerrada
        assert any(a["date"] == ds and a["shift"] == "T3" and a["employee_id"] in titulares for a in A), ds
    # nadie con libre en medio de sus noches
    f, l = db.month_bounds(2026, 12)
    cl = rules.expand_closures(db.get_closures(conn), f - timedelta(days=20), l + timedelta(days=1))
    an = rules.analyze(2026, 12, db.get_assignments(conn, f - timedelta(days=14), l), emps, lic, settings, cl)
    assert not [i for i in an["issues"] if "en medio de sus noches" in i["msg"]]


def test_noches_de_pisteros_en_bloques_y_parejas(conn):
    """Pisteros: noches en bloques de 4 seguidas y nadie repite muy seguido."""
    from collections import Counter
    emps, settings, lic = db.get_employees(conn), db.get_settings(conn), db.get_licenses(conn)
    f, l = db.month_bounds(2026, 12)
    cl = rules.expand_closures(db.get_closures(conn), f - timedelta(days=40), l + timedelta(days=1))
    r = scheduler.generate(2026, 12, emps, db.get_assignments(conn, f - timedelta(days=35), l), lic, settings, closures=cl)
    assert r["ok"]
    noches = Counter(a["employee_id"] for a in r["assignments"] if a["shift"] == "T3" and a["position"] == "pistero")
    assert max(noches.values()) <= 8, noches
    names = {e["id"]: e["name"] for e in emps}
    sueltas = 0
    for eid in noches:
        ds = sorted(a["date"] for a in r["assignments"] if a["employee_id"] == eid and a["shift"] == "T3")
        runs, run = [], 1
        for p, q in zip(ds, ds[1:]):
            if (db.parse_date(q) - db.parse_date(p)).days == 1 or q == "2026-12-26" and p == "2026-12-24":
                run += 1
            else:
                runs.append(run)
                run = 1
        runs.append(run)
        sueltas += sum(1 for x in runs if x == 1)
    assert sueltas <= 1, sueltas   # como mucho una noche suelta en todo el mes


def test_encargado_sin_tardes_fin_de_semana(diciembre):
    from datetime import date
    maycol = diciembre["maycol"]
    finde = [a for a in diciembre["r"]["assignments"] if a["employee_id"] == maycol and a["shift"] == "T2"
             and date.fromisoformat(a["date"]).weekday() >= 5]
    assert finde == []


def _sin_manana(assigns, lic, cerrados, desde):
    """Entradas a la noche (desde esa fecha) sin haber trabajado la mañana anterior: [(empleado, noche)]."""
    turnos = {(a["employee_id"], a["date"]): a["shift"] for a in assigns}
    dias_lic, out = db.license_days(lic), []
    for (eid, d), s in sorted(turnos.items()):
        v = db.iso(db.parse_date(d) - timedelta(days=1))
        if s != "T3" or v < desde or v in cerrados or v in dias_lic.get(eid, ()):
            continue
        if turnos.get((eid, v)) not in ("T1", "T3"):
            out.append((eid, d))
    return out


def test_manana_antes_de_la_noche_siempre_se_trabaja(conn):
    """Quien entra a la noche trabaja la mañana anterior, también si la noche arranca el 1 del mes siguiente."""
    emps, settings, lic = db.get_employees(conn), db.get_settings(conn), db.get_licenses(conn)
    settings["tiempo_generador"] = 20
    todo = db.get_assignments(conn, "2026-11-01", "2026-11-29")
    cerrados = set()
    for y, m, desde in ((2026, 11, "2026-11-30"), (2026, 12, None), (2027, 1, None), (2027, 2, None)):
        f, l = db.month_bounds(y, m)
        cl = rules.expand_closures(db.get_closures(conn), f - timedelta(days=40), l + timedelta(days=1))
        cerrados |= rules.closed_days(rules.special_hours(f, l, cl))
        r = scheduler.generate(y, m, emps, todo, lic, settings, closures=cl, desde=desde)
        assert r["ok"]
        todo = [a for a in todo if a["date"] < db.iso(f)] + r["assignments"]
        an = rules.analyze(y, m, todo, emps, lic, settings, closures=cl)
        assert not [i["msg"] for i in an["issues"] if "antes de entrar a la noche" in i["msg"]]
    assert _sin_manana(todo, lic, cerrados, "2026-11-30") == []


def test_aviso_libre_antes_de_la_noche(conn):
    """Si a mano queda un libre antes de entrar a la noche, sale el aviso; con licencia no."""
    emps, settings = db.get_employees(conn), db.get_settings(conn)
    jairo, fab = emp_id(conn, "Jairo"), emp_id(conn, "Fabricio")
    base = {"position": "cajero", "ord": 0}
    asig = [{**base, "date": "2026-12-08", "shift": "T1", "employee_id": fab},
            {**base, "date": "2026-12-09", "shift": "T3", "employee_id": jairo}]
    av = lambda lic, st: [i for i in rules.analyze(2026, 12, asig, emps, lic, st)["issues"] if "antes de entrar" in i["msg"]]
    assert [(i["employee_id"], i["date"], i["level"]) for i in av([], settings)] == [(jairo, "2026-12-08", "warn")]
    assert not av([{"employee_id": jairo, "start": "2026-12-08", "end": "2026-12-08"}], settings)
    assert not av([], {**settings, "filtros": {**settings["filtros"], "manana_antes_noche": False}})


def test_filtros_por_defecto_y_guardado(conn):
    s = db.get_settings(conn)
    assert all(s["filtros"].values()) and len(s["filtros"]) == 9
    db.save_settings(conn, {"filtros": {"encargado_sin_tarde_finde": False}})
    s = db.get_settings(conn)
    assert s["filtros"]["encargado_sin_tarde_finde"] is False and s["filtros"]["noche_bloque"] is True


def test_filtros_desmarcados_generan(conn):
    emps, settings, lic = db.get_employees(conn), db.get_settings(conn), db.get_licenses(conn)
    settings["tiempo_generador"] = 20
    settings["filtros"] = {k: False for k in settings["filtros"]}
    f, l = db.month_bounds(2026, 12)
    r = scheduler.generate(2026, 12, emps, db.get_assignments(conn, f - timedelta(days=20), l), lic, settings)
    assert r["ok"]


def test_alineacion_bloques_con_dia_cerrado():
    """Un día cerrado no corta el bloque de noches: nadie se corre un día."""
    days = [f"d{i}" for i in range(12)]

    def t0(seq, cerrados):
        fixed = {t: w for t, w in enumerate(seq) if w}
        return scheduler._alinear_bloques(days, fixed, {(days[t], "T3") for t in cerrados}, len(seq), 4)
    assert t0(list("AAAA") + [None] + list("BBB"), [4]) == 4   # el cierre es el 1.er día del bloque de B
    assert t0(list("AAA") + [None] + list("BBBB"), [3]) == 4   # el cierre completa el bloque de A
    assert t0(list("AA") + [None] + list("A") + list("BB"), [2]) == 4   # cierre en medio del bloque
    assert t0(list("AAAABB"), []) == 4


def _bloques_de_noche(conn, desde, hasta, pos):
    """Tandas de noche [(quién, largo)] contando las noches cerradas dentro de la tanda."""
    a0, a1 = db.parse_date(desde), db.parse_date(hasta)
    sp = rules.special_hours(a0, a1, rules.expand_closures(db.get_closures(conn), a0, a1))
    who = {a["date"]: a["employee_id"] for a in db.get_assignments(conn, a0, a1) if a["shift"] == "T3" and a["position"] == pos}
    runs = []
    for d in db.date_range(a0, a1):
        k = db.iso(d)
        w = runs[-1][0] if runs and sp.get(k, {}).get("T3", "") is None else who.get(k)
        if runs and runs[-1][0] == w:
            runs[-1][1] += 1
        else:
            runs.append([w, 1])
    return runs


def test_diciembre_y_enero_noches_de_4_con_cierres(conn):
    """Generar diciembre y después enero: con el 25/12 y el 01/01 cerrados, las noches siguen de a 4."""
    emps, settings, lic = db.get_employees(conn), db.get_settings(conn), db.get_licenses(conn)
    settings["tiempo_generador"] = 20
    f, l = db.month_bounds(2026, 11)
    r = scheduler.generate(2026, 11, emps, db.get_assignments(conn, f, l), lic, settings, desde="2026-11-30")
    db.replace_assignments(conn, f, l, r["assignments"])
    for y, m in ((2026, 12), (2027, 1)):
        f, l = db.month_bounds(y, m)
        cl = rules.expand_closures(db.get_closures(conn), f - timedelta(days=40), l + timedelta(days=1))
        r = scheduler.generate(y, m, emps, db.get_assignments(conn, f - timedelta(days=31), l), lic, settings,
                               closures=cl, mode="rehacer")
        assert r["ok"]
        db.replace_assignments(conn, f, l, r["assignments"])
    for pos in ("cajero", "pistero"):
        runs = _bloques_de_noche(conn, "2026-12-01", "2027-01-31", pos)
        medio = runs[1:-1]   # la primera y la última tanda pueden estar cortadas por el rango
        assert all(n == 4 for _, n in medio), (pos, runs)


def test_auxiliares_ocultos_no_se_generan(conn):
    emps, settings, lic = db.get_employees(conn), db.get_settings(conn), db.get_licenses(conn)
    settings["tiempo_generador"] = 15
    settings["filtros"]["mostrar_auxiliares"] = False
    silvia = emp_id(conn, "Silvia")
    a_mano = {"date": "2026-12-03", "shift": "T1", "position": "auxiliar", "employee_id": silvia, "ord": 0, "locked": False, "note": ""}
    db.replace_assignments(conn, "2026-12-01", "2026-12-31", [a_mano])
    f, l = db.month_bounds(2026, 12)
    r = scheduler.generate(2026, 12, emps, db.get_assignments(conn, f - timedelta(days=20), l), lic, settings, mode="rehacer")
    assert r["ok"]
    aux = [a for a in r["assignments"] if a["position"] == "auxiliar"]
    assert [(a["date"], a["employee_id"]) for a in aux] == [("2026-12-03", silvia)]   # sólo el cargado a mano
    an = rules.analyze(2026, 12, r["assignments"], emps, lic, settings)
    assert not [i for i in an["issues"] if "Auxiliar" in i["msg"]]
    assert silvia not in {x["employee_id"] for x in an["report"]}


# Diciembre 2026 real (armado en la VPS): después del 25/12 el ciclo de los cajeros quedó corrido un día.
# día: (T3 cajero, T3 pistero, T1 caj, T1 shop, T1 p1, T1 p2, T1 aux, T2 caj, T2 shop, T2 p1, T2 p2, T2 aux)
DIC_REAL_= """
01 Guillermo Nicolas Jairo Belen Elias Camilo Silvia Fabricio Andres Rafael Christian Valeria
02 Jairo Elias Fabricio Belen Maycol Camilo Silvia Guillermo Andres Rafael Lazaro Valeria
03 Jairo Elias Fabricio Belen Maycol Camilo Silvia Guillermo Nicolas Lazaro Rafael Valeria
04 Jairo Elias Fabricio Belen Maycol Andres Silvia Guillermo Christian Nicolas Lazaro Valeria
05 Jairo Elias Maycol Soledad Rafael Christian Silvia Guillermo Andres Camilo Lazaro Valeria
06 Christian Elias Guillermo Belen Rafael Nicolas Fabiana Jairo Soledad Camilo Lazaro Valeria
07 Fabricio Christian Guillermo Belen Maycol Rafael Silvia Nicolas Soledad Andres Camilo Valeria
08 Fabricio Christian Guillermo Belen Maycol Lazaro Silvia Jairo Andres Camilo Nicolas Valeria
09 Fabricio Christian Nicolas Belen Elias Rafael Silvia Jairo Soledad Maycol Lazaro Valeria
10 Guillermo Rafael Jairo Belen Andres Camilo Silvia Christian Soledad Elias Lazaro Valeria
11 Guillermo Rafael Jairo Nicolas Maycol Camilo Silvia Fabricio Andres Christian Elias Valeria
12 Guillermo Rafael Maycol Belen Andres Camilo Silvia Fabricio Nicolas Elias Lazaro Fabiana
13 Guillermo Rafael Jairo Belen Camilo Maycol Fabiana Fabricio Soledad Lazaro Andres Valeria
14 Jairo Camilo Fabricio Belen Elias Nicolas Silvia Christian Soledad Lazaro Andres Valeria
15 Jairo Camilo Fabricio Belen Elias Maycol Silvia Nicolas Christian Rafael Lazaro Valeria
16 Jairo Camilo Maycol Nicolas Lazaro Rafael Silvia Christian Andres Elias Luis Valeria
17 Jairo Camilo Fabricio Andres Rafael Maycol Silvia Christian Nicolas Luis Elias Valeria
18 Fabricio Andres Christian Nicolas Rafael Maycol Silvia Jairo Belen Lazaro Luis Valeria
19 Fabricio Andres Maycol Belen Rafael Elias Silvia Nicolas Soledad Luis Lazaro Valeria
20 Fabricio Andres Christian Belen Elias Camilo Fabiana Nicolas Soledad Luis Lazaro Valeria
21 Fabricio Andres Christian Belen Maycol Lazaro Silvia Jairo Soledad Elias Rafael Valeria
22 Christian Lazaro Jairo Belen Camilo Luis Silvia Maycol Nicolas Rafael Elias Valeria
23 Christian Lazaro Jairo Belen Luis Andres Silvia Fabricio Nicolas Elias Camilo Fabiana
24 Christian Lazaro Maycol Belen Andres Rafael Silvia Fabricio Nicolas Camilo Luis Soledad
26 Nicolas Lazaro Jairo Andres Maycol Luis Silvia Fabricio Christian Elias Camilo Valeria
27 Jairo Luis Fabricio Andres Maycol Rafael Fabiana Nicolas Soledad Elias Christian Valeria
28 Jairo Luis Fabricio Belen Rafael Lazaro Silvia Nicolas Andres Maycol Camilo Valeria
29 Jairo Luis Christian Belen Elias Lazaro Silvia Maycol Andres Camilo Rafael Valeria
30 Jairo Luis Fabricio Belen Nicolas Elias Silvia Christian Andres Camilo Rafael Soledad
31 Fabricio Elias Nicolas Belen Rafael Lazaro Silvia Christian Soledad Camilo Maycol Fabiana
"""


def test_enero_sigue_el_ciclo_de_como_viene_diciembre(conn):
    """Fabricio en la noche -> Jairo de tarde y Guillermo de mañana; Guillermo en la noche -> Jairo mañana, Fabricio tarde;
    Jairo en la noche -> Fabricio mañana, Guillermo tarde. Enero sigue los bloques como vienen al 31/12."""
    ids = {e["name"]: e["id"] for e in db.get_employees(conn)}
    A = []
    for line in DIC_REAL_.strip().splitlines():
        p = line.split()
        d = f"2026-12-{p[0]}"
        cols = [("T3", "cajero", 0), ("T3", "pistero", 0), ("T1", "cajero", 0), ("T1", "shop", 0), ("T1", "pistero", 0),
                ("T1", "pistero", 1), ("T1", "auxiliar", 0), ("T2", "cajero", 0), ("T2", "shop", 0), ("T2", "pistero", 0),
                ("T2", "pistero", 1), ("T2", "auxiliar", 0)]
        for (s, pos, o), n in zip(cols, p[1:]):
            A.append({"date": d, "shift": s, "position": pos, "employee_id": ids[n], "ord": o, "locked": False, "note": ""})
    db.replace_assignments(conn, "2026-12-01", "2026-12-31", A)
    emps, settings, lic = db.get_employees(conn), db.get_settings(conn), db.get_licenses(conn)
    settings["tiempo_generador"] = 20
    f, l = db.month_bounds(2027, 1)
    cl = rules.expand_closures(db.get_closures(conn), f - timedelta(days=40), l + timedelta(days=1))
    r = scheduler.generate(2027, 1, emps, db.get_assignments(conn, f - timedelta(days=31), l), lic, settings,
                           closures=cl, mode="rehacer")
    assert r["ok"] and r["estricto"]
    quien = {(a["date"], a["shift"], a["position"]): a["employee_id"] for a in r["assignments"]}
    def noche(d):
        return quien.get((d, "T3", "cajero")), quien.get((d, "T3", "pistero"))
    J, F, G, elias = ids["Jairo"], ids["Fabricio"], ids["Guillermo"], ids["Elias"]
    # Fabricio y Elías siguen su bloque 31/12 - 01/01 (cerrado) - 02 - 03
    assert noche("2027-01-02") == noche("2027-01-03") == (F, elias)
    for d in ("2027-01-02", "2027-01-03"):
        assert quien.get((d, "T1", "cajero")) != J   # Jairo está en su bloque de tarde
    for d in ("2027-01-04", "2027-01-05", "2027-01-06", "2027-01-07"):
        assert noche(d)[0] == G
    assert len({noche(d)[1] for d in ("2027-01-04", "2027-01-05", "2027-01-06", "2027-01-07")}) == 1   # mismo pistero
    for d in ("2027-01-08", "2027-01-09", "2027-01-10", "2027-01-11"):
        assert noche(d)[0] == J


def _generar_enero_con_arranque(conn, cajero, pistero, faltan):
    db.replace_assignments(conn, "2026-11-01", "2026-12-31", [])   # mes anterior vacío
    emps, settings, lic = db.get_employees(conn), db.get_settings(conn), db.get_licenses(conn)
    settings["tiempo_generador"] = 20
    ids = {e["name"]: e["id"] for e in emps}
    f, l = db.month_bounds(2027, 1)
    cl = rules.expand_closures(db.get_closures(conn), f - timedelta(days=40), l + timedelta(days=1))
    hist = db.get_assignments(conn, f - timedelta(days=31), l)
    assert scheduler.falta_arranque(hist, "2027-01-01", cl)
    r = scheduler.generate(2027, 1, emps, hist, lic, settings, closures=cl, mode="rehacer",
                           arranque={"cajero": ids[cajero], "pistero": ids[pistero], "faltan": faltan})
    assert r["ok"] and r["estricto"]
    assert all(a["date"] >= "2027-01-01" and not a.get("virtual") for a in r["assignments"])
    q = {(a["date"], a["shift"], a["position"]): a["employee_id"] for a in r["assignments"]}
    return ids, q


def test_arranque_mes_anterior_vacio_venian_de_noche(conn):
    """Fabricio y Elías ya venían de noche y les faltan 3 (31/12 fue la 1.ª, el 01/01 está cerrado)."""
    ids, q = _generar_enero_con_arranque(conn, "Fabricio", "Elias", 3)
    for d in ("2027-01-02", "2027-01-03"):
        assert q[(d, "T3", "cajero")] == ids["Fabricio"] and q[(d, "T3", "pistero")] == ids["Elias"]
        assert q.get((d, "T1", "cajero")) != ids["Jairo"]   # Jairo de tarde, Guillermo de mañana
    for d in ("2027-01-04", "2027-01-05", "2027-01-06", "2027-01-07"):
        assert q[(d, "T3", "cajero")] == ids["Guillermo"]
    for d in ("2027-01-08", "2027-01-09", "2027-01-10", "2027-01-11"):
        assert q[(d, "T3", "cajero")] == ids["Jairo"]


def test_arranque_empiezan_el_1(conn):
    ids, q = _generar_enero_con_arranque(conn, "Jairo", "Camilo", 4)
    # 01/01 cerrado cuenta como la 1.ª: 02, 03 y 04 con Jairo y Camilo; después Fabricio (el que estaba de mañana)
    for d in ("2027-01-02", "2027-01-03", "2027-01-04"):
        assert q[(d, "T3", "cajero")] == ids["Jairo"] and q[(d, "T3", "pistero")] == ids["Camilo"]
    for d in ("2027-01-05", "2027-01-06", "2027-01-07", "2027-01-08"):
        assert q[(d, "T3", "cajero")] == ids["Fabricio"]
