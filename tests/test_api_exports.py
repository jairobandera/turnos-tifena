from io import BytesIO

import pytest
from openpyxl import load_workbook

from conftest import emp_id


@pytest.fixture
def client(tmp_path, monkeypatch):
    import app as app_module
    import db
    import seed
    path = str(tmp_path / "api.db")
    monkeypatch.setattr(db, "DB_PATH", path)
    seed.seed(db.connect(path))
    app_module.app.config["TESTING"] = True
    c = app_module.app.test_client()
    c.db = db.connect(path)
    return c


def login(client):
    r = client.post("/api/login", json={"username": "maycol", "password": "tifena"})
    assert r.status_code == 200
    return r.get_json()


def test_publico_solo_ve_publicado(client):
    r = client.get("/api/schedule?start=2026-11-16&end=2026-11-22").get_json()
    assert len(r["assignments"]) > 50
    client.post("/api/login", json={"username": "maycol", "password": "tifena"})
    client.post("/api/admin/month/status", json={"year": 2026, "month": 11, "status": "borrador"})
    client.post("/api/logout")
    r = client.get("/api/schedule?start=2026-11-16&end=2026-11-22").get_json()
    assert r["assignments"] == []


def test_admin_requiere_login(client):
    assert client.get("/api/admin/month?year=2026&month=12").status_code == 401


def test_otras_tareas_solo_para_si_mismo(client):
    me = login(client)
    maycol, luis = emp_id(client.db, "Maycol"), emp_id(client.db, "Luis")
    assert me["employee_id"] == maycol
    bad = {"year": 2026, "month": 12, "assignments": [{"date": "2026-12-03", "shift": "T1", "position": "otro", "employee_id": luis, "note": "Pasto"}]}
    assert client.put("/api/admin/month", json=bad).status_code == 403
    ok = {"year": 2026, "month": 12, "assignments": [{"date": "2026-12-03", "shift": "T1", "position": "otro", "employee_id": maycol, "note": "Pasto"}]}
    assert client.put("/api/admin/month", json=ok).status_code == 200


def test_exportar_excel_y_pdf(client):
    login(client)
    r = client.get("/api/admin/export/excel?start=2026-11-16&end=2026-11-22")
    assert r.status_code == 200
    wb = load_workbook(BytesIO(r.data))
    ws = wb.worksheets[0]
    titles = [c.value for c in ws["A"] if isinstance(c.value, str) and c.value.split(" ")[0] in
              ("LUNES", "MARTES", "MIERCOLES", "JUEVES", "VIERNES", "SABADO", "DOMINGO")]
    assert titles[0] == "LUNES 16/11" and len(titles) == 7
    assert ws["A2"].value == "TURNO 3 (Noche)" and ws["C2"].value == "TURNO 1 (Mañana)" and ws["E2"].value == "TURNO 2 (Tarde)" and ws["G2"].value == "LIBRES"
    r = client.get("/api/admin/export/pdf?start=2026-11-01&end=2026-11-30")
    assert r.status_code == 200 and r.data[:4] == b"%PDF"


def test_reflow_pasa_a_limpieza_y_no_toca_dias_anteriores(client):
    login(client)
    client.put("/api/admin/settings", json={"tiempo_generador": 15})
    r = client.post("/api/admin/generate", json={"year": 2026, "month": 12, "mode": "completar"}).get_json()
    month = r["assignments"]
    sol = emp_id(client.db, "Soledad")
    target = next(a for a in month if a["employee_id"] == sol and a["position"] == "shop" and a["date"] >= "2026-12-10")
    r2 = client.post("/api/admin/reflow", json={"year": 2026, "month": 12, "date": target["date"], "shift": target["shift"],
                                                "employee_id": sol, "to_position": "auxiliar", "assignments": month})
    assert r2.status_code == 200
    out = r2.get_json()
    mine = [a for a in out["assignments"] if a["date"] == target["date"] and a["employee_id"] == sol]
    assert mine and mine[0]["position"] == "auxiliar" and mine[0]["locked"]
    key = lambda a: (a["date"], a["shift"], a["position"], a["employee_id"])
    assert sorted(key(a) for a in month if a["date"] < target["date"]) == sorted(key(a) for a in out["assignments"] if a["date"] < target["date"])
    assert out["faltantes"] == []
    assert "suggestions" in out["analysis"]


def test_jornales_por_mes_no_se_pisan(client):
    login(client)
    soledad = emp_id(client.db, "Soledad")
    for m, n in ((12, 14), (1, 12)):
        y = 2026 if m == 12 else 2027
        r = client.put("/api/admin/jornales", json={"year": y, "month": m, "jornales": {str(soledad): n}})
        assert r.status_code == 200
    # en Empleados queda otro número: no importa, cada mes tiene el suyo
    client.db.execute("UPDATE employees SET jornal_dias = 9 WHERE id = ?", (soledad,))
    client.db.commit()
    def configurados(y, m):
        an = client.get(f"/api/admin/month?year={y}&month={m}").get_json()["analysis"]
        j = [j for g in an["balance"] for j in g["jornaleros"] if j["employee_id"] == soledad][0]
        return j["configurados"], j["del_mes"]
    assert configurados(2026, 12) == (14, True)
    assert configurados(2027, 1) == (12, True)
    assert configurados(2027, 2) == (9, False)   # mes sin número propio: el de Empleados


def test_auxiliares_ocultos_en_publico_y_exportes(client):
    login(client)
    client.put("/api/admin/settings", json={"filtros": {"mostrar_auxiliares": False}})
    r = client.get("/api/schedule?start=2026-11-16&end=2026-11-22").get_json()
    assert r["assignments"] and not [a for a in r["assignments"] if a["position"] == "auxiliar"]
    nombres = {e["name"] for e in client.get("/api/employees").get_json()}
    assert "Silvia" not in nombres and "Soledad" in nombres
    r = client.get("/api/admin/export/excel?start=2026-11-16&end=2026-11-22")
    ws = load_workbook(BytesIO(r.data)).worksheets[0]
    celdas = [c.value for row in ws.iter_rows() for c in row if isinstance(c.value, str)]
    assert "AUXILIAR:" in celdas
    assert not [v for v in celdas if v in ("SILVIA", "VALERIA", "FABIANA")]


def test_arranque_solo_si_falta_la_semana_anterior(client):
    login(client)
    # noviembre trae las planillas del 16 al 29: el 30/11 falta -> para diciembre hay que preguntar
    r = client.post("/api/admin/arranque", json={"year": 2026, "month": 12, "mode": "completar"}).get_json()
    assert r["necesita"] is True and r["inicio"] == "2026-12-01"
    assert [c["name"] for c in r["cajeros"]] == ["Jairo", "Fabricio", "Guillermo"]
    assert "Elias" in [p["name"] for p in r["pisteros"]]
    # generando desde el 25/11 (la semana anterior está completa) no hace falta
    r = client.post("/api/admin/arranque", json={"year": 2026, "month": 11, "mode": "rehacer", "desde": "2026-11-25"}).get_json()
    assert r["necesita"] is False
