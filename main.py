# main.py
import os
import math
import sqlite3
from datetime import datetime
from flask import Flask, request, redirect, url_for, send_from_directory, flash
from flask import render_template_string

APP_TITLE = "Производство и склад (прототип)"
DB_PATH = "inventory.db"
UPLOAD_DIR = "uploads"

app = Flask(__name__)
app.config["SECRET_KEY"] = "devkey"  # замени при желании
app.config["UPLOAD_FOLDER"] = UPLOAD_DIR
os.makedirs(UPLOAD_DIR, exist_ok=True)

# -------------------- DB helpers --------------------
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db()
    cur = conn.cursor()

    # Материалы (пластик/цвет и остаток в граммах)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS materials (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        color TEXT,
        stock_g REAL NOT NULL DEFAULT 0
    );
    """)

    # Комплектующие (кольца, коробки, наклейки и т.п.)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS components (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        unit TEXT NOT NULL DEFAULT 'шт',
        stock_qty REAL NOT NULL DEFAULT 0,
        kind TEXT NOT NULL DEFAULT 'buy'  -- 'buy' = покупные, 'print' = печатные
    );
    """)

    # Товары
    cur.execute("""
    CREATE TABLE IF NOT EXISTS products (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sku TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        material_id INTEGER,
        material_per_unit_g REAL NOT NULL DEFAULT 0, -- расход пластика на 1 шт
        print_time_h REAL NOT NULL DEFAULT 12,       -- среднее время печати одной штуки (часы)
        image_filename TEXT,
        created_at TEXT NOT NULL,
        FOREIGN KEY(material_id) REFERENCES materials(id)
    );
    """)

    # Состав изделия (BOM)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS product_components (
        product_id INTEGER NOT NULL,
        component_id INTEGER NOT NULL,
        qty_per_unit REAL NOT NULL,
        PRIMARY KEY (product_id, component_id),
        FOREIGN KEY(product_id) REFERENCES products(id),
        FOREIGN KEY(component_id) REFERENCES components(id)
    );
    """)

    # История производств
    cur.execute("""
    CREATE TABLE IF NOT EXISTS productions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        product_id INTEGER NOT NULL,
        qty REAL NOT NULL,
        ts TEXT NOT NULL,
        note TEXT,
        FOREIGN KEY(product_id) REFERENCES products(id)
    );
    """)

    # Настройки
    cur.execute("""
    CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    """)
    cur.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('printers_count','1');")
    cur.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('shift_hours','12');")

    # --- Миграция: добавить колонку kind, если старая БД без неё ---
    try:
        cur.execute("ALTER TABLE components ADD COLUMN kind TEXT NOT NULL DEFAULT 'buy';")
    except Exception:
        pass

    conn.commit()
    conn.close()

def fetchone(query, args=()):
    conn = get_db()
    cur = conn.execute(query, args)
    row = cur.fetchone()
    conn.close()
    return row

def fetchall(query, args=()):
    conn = get_db()
    cur = conn.execute(query, args)
    rows = cur.fetchall()
    conn.close()
    return rows

def execute(query, args=()):
    conn = get_db()
    conn.execute(query, args)
    conn.commit()
    conn.close()

# -------------------- Domain logic --------------------
def calc_buildable_units(product_id):
    """Сколько штук товара можно собрать/напечатать из текущих остатков."""
    p = fetchone("SELECT material_id, material_per_unit_g FROM products WHERE id=?;", (product_id,))
    if not p:
        return 0
    # Ограничение по материалу
    material_cap = math.inf
    if p["material_id"]:
        m = fetchone("SELECT stock_g FROM materials WHERE id=?;", (p["material_id"],))
        if m:
            per = max(0.0, p["material_per_unit_g"])
            if per > 0:
                material_cap = math.floor(m["stock_g"] / per)
    # Ограничение по комплектующим
    rows = fetchall("""
        SELECT pc.qty_per_unit, c.stock_qty
        FROM product_components pc
        JOIN components c ON c.id = pc.component_id
        WHERE pc.product_id=?;
    """, (product_id,))
    comp_cap = math.inf
    for r in rows:
        if r["qty_per_unit"] > 0:
            comp_cap = min(comp_cap, math.floor(r["stock_qty"] / r["qty_per_unit"]))
    cap = min(material_cap, comp_cap)
    return 0 if cap is math.inf else max(0, int(cap))

def produce(product_id, qty, note=None):
    """Списывает материал/комплектующие и фиксирует выпуск qty штук."""
    if qty <= 0:
        return
    # Проверка доступного
    cap = calc_buildable_units(product_id)
    qty = min(qty, cap)
    if qty <= 0:
        return
    # Списание материала
    p = fetchone("SELECT material_id, material_per_unit_g FROM products WHERE id=?;", (product_id,))
    if p and p["material_id"] and p["material_per_unit_g"] > 0:
        execute("UPDATE materials SET stock_g = stock_g - ? WHERE id=?;",
                (p["material_per_unit_g"] * qty, p["material_id"]))
    # Списание комплектующих
    rows = fetchall("""
        SELECT component_id, qty_per_unit
        FROM product_components
        WHERE product_id=?;
    """, (product_id,))
    for r in rows:
        execute("UPDATE components SET stock_qty = stock_qty - ? WHERE id=?;",
                (r["qty_per_unit"] * qty, r["component_id"]))
    # Запись факта производства
    execute("INSERT INTO productions(product_id, qty, ts, note) VALUES(?,?,?,?);",
            (product_id, qty, datetime.now().isoformat(timespec="seconds"), note or ""))

def get_settings():
    rows = fetchall("SELECT key, value FROM settings;")
    data = {r["key"]: r["value"] for r in rows}
    try:
        data["printers_count"] = int(data.get("printers_count", "1"))
    except:
        data["printers_count"] = 1
    try:
        data["shift_hours"] = float(data.get("shift_hours", "12"))
    except:
        data["shift_hours"] = 12.0
    return data

# -------------------- Routes --------------------
@app.route("/")
def dashboard():
    products = fetchall("""
        SELECT p.*, m.name AS material_name, m.color AS material_color
        FROM products p
        LEFT JOIN materials m ON m.id = p.material_id
        ORDER BY p.created_at DESC;
    """)
    product_rows = []
    s = get_settings()
    printers = s["printers_count"]
    shift_h = s["shift_hours"]
    for p in products:
        cap = calc_buildable_units(p["id"])
        per_printer = 0
        if p["print_time_h"] > 0:
            per_printer = math.floor(shift_h / p["print_time_h"])
        per_shift_max = per_printer * printers
        product_rows.append({
            "id": p["id"],
            "sku": p["sku"],
            "name": p["name"],
            "material": (p["material_name"] or "") + (f" ({p['material_color']})" if p["material_color"] else ""),
            "material_per_unit_g": p["material_per_unit_g"],
            "print_time_h": p["print_time_h"],
            "buildable": cap,
            "per_shift_max": per_shift_max,
            "image_filename": p["image_filename"]
        })
    materials = fetchall("SELECT * FROM materials ORDER BY name;")
    components = fetchall("SELECT * FROM components ORDER BY kind, name;")

    return render_template_string(TPL_DASHBOARD,
                                  app_title=APP_TITLE,
                                  products=product_rows,
                                  materials=materials,
                                  components=components,
                                  settings=get_settings())

@app.route("/uploads/<path:filename>")
def uploaded_file(filename):
    return send_from_directory(app.config["UPLOAD_FOLDER"], filename)

# -------- Materials --------
@app.route("/materials", methods=["GET","POST"])
def materials():
    if request.method == "POST":
        name = request.form.get("name","").strip()
        color = request.form.get("color","").strip()
        stock_g = float(request.form.get("stock_g","0") or 0)
        if name:
            execute("INSERT INTO materials(name,color,stock_g) VALUES(?,?,?);", (name, color, stock_g))
        return redirect(url_for("materials"))
    rows = fetchall("SELECT * FROM materials ORDER BY name;")
    return render_template_string(TPL_MATERIALS, app_title=APP_TITLE, rows=rows)

@app.route("/materials/add_stock", methods=["POST"])
def materials_add_stock():
    mid = int(request.form.get("id"))
    delta = float(request.form.get("delta","0") or 0)
    execute("UPDATE materials SET stock_g = stock_g + ? WHERE id=?;", (delta, mid))
    return redirect(url_for("materials"))

@app.route("/materials/delete/<int:mid>")
def materials_delete(mid):
    execute("DELETE FROM materials WHERE id=?;", (mid,))
    return redirect(url_for("materials"))

# -------- Components --------
@app.route("/components/set_stock", methods=["POST"])
def components_set_stock():
    cid = int(request.form.get("id"))
    # допускаем пустую строку → 0
    try:
        new_stock = float(request.form.get("stock") or 0)
    except:
        new_stock = 0.0
    execute("UPDATE components SET stock_qty = ? WHERE id=?;", (new_stock, cid))
    flash("Остаток обновлён", "success")
    return redirect(url_for("components"))


@app.route("/components/add_stock", methods=["POST"])
def components_add_stock():
    cid = int(request.form.get("id"))
    delta = float(request.form.get("delta","0") or 0)
    execute("UPDATE components SET stock_qty = stock_qty + ? WHERE id=?;", (delta, cid))
    return redirect(url_for("components"))

@app.route("/components/delete/<int:cid>")
def components_delete(cid):
    execute("DELETE FROM components WHERE id=?;", (cid,))
    return redirect(url_for("components"))

# -------- Settings --------
@app.route("/settings", methods=["GET","POST"])
def settings():
    if request.method == "POST":
        printers = request.form.get("printers_count","1")
        shift = request.form.get("shift_hours","12")
        execute("INSERT OR REPLACE INTO settings(key,value) VALUES('printers_count',?);", (str(printers),))
        execute("INSERT OR REPLACE INTO settings(key,value) VALUES('shift_hours',?);", (str(shift),))
        return redirect(url_for("dashboard"))
    s = get_settings()
    return render_template_string(TPL_SETTINGS, app_title=APP_TITLE, s=s)

# -------- Products (create, view, produce) --------
@app.route("/product/new", methods=["GET","POST"])
def product_new():
    if request.method == "POST":
        sku = request.form.get("sku","").strip()
        name = request.form.get("name","").strip()
        material_id = request.form.get("material_id")
        material_id = int(material_id) if material_id else None
        material_per_unit_g = float(request.form.get("material_per_unit_g","0") or 0)
        print_time_h = float(request.form.get("print_time_h","12") or 12)

        # upload
        image_filename = None
        file = request.files.get("image")
        if file and file.filename:
            fn = datetime.now().strftime("%Y%m%d_%H%M%S_") + file.filename
            save_path = os.path.join(app.config["UPLOAD_FOLDER"], fn)
            file.save(save_path)
            image_filename = fn

        if sku and name:
            execute("""INSERT INTO products(sku,name,material_id,material_per_unit_g,print_time_h,image_filename,created_at)
                       VALUES(?,?,?,?,?,?,?);""",
                    (sku, name, material_id, material_per_unit_g, print_time_h, image_filename, datetime.now().isoformat(timespec="seconds")))
            # Получаем id
            p = fetchone("SELECT id FROM products WHERE sku=?;", (sku,))
            pid = p["id"]
            # BOM строки
            comp_ids = request.form.getlist("component_id[]")
            qtys = request.form.getlist("qty_per_unit[]")
            for c, q in zip(comp_ids, qtys):
                if c and q:
                    cid = int(c)
                    qty = float(q)
                    if qty > 0:
                        execute("""INSERT OR REPLACE INTO product_components(product_id,component_id,qty_per_unit)
                                   VALUES(?,?,?);""", (pid, cid, qty))
            flash("Товар создан", "success")
            return redirect(url_for("product_view", product_id=pid))
        flash("Укажи SKU и название", "error")
        return redirect(url_for("product_new"))

    # ---- Ветка GET: показать форму ----
    materials = fetchall("SELECT * FROM materials ORDER BY name;")
    comps = fetchall("SELECT * FROM components ORDER BY name;")
    comps_json = [{"id": c["id"], "name": c["name"], "unit": c["unit"], "kind": c["kind"]} for c in comps]

    return render_template_string(
        TPL_PRODUCT_NEW,
        app_title=APP_TITLE,
        materials=materials,        # для Jinja-циклов
        components=comps,           # для Jinja-циклов
        components_json=comps_json  # для JS (tojson)
    )

@app.route("/product/<int:product_id>")
def product_view(product_id):
    p = fetchone("""
        SELECT p.*, m.name AS material_name, m.color AS material_color
        FROM products p
        LEFT JOIN materials m ON m.id = p.material_id
        WHERE p.id=?;
    """, (product_id,))
    if not p:
        return "Товар не найден", 404

    bom_rows = fetchall("""
        SELECT pc.qty_per_unit, c.name, c.unit, c.stock_qty, c.kind, c.id AS cid
        FROM product_components pc
        JOIN components c ON c.id = pc.component_id
        WHERE pc.product_id=?
        ORDER BY c.name;
    """, (product_id,))

    # обогащаем BOM — считаем максимум и дефицит
    bom = []
    for r in bom_rows:
        qty_per = float(r["qty_per_unit"])
        stock = float(r["stock_qty"])
        max_by_this = int(stock // qty_per) if qty_per > 0 else float("inf")
        deficit = (qty_per > 0 and stock < qty_per)
        bom.append({
            "name": r["name"],
            "unit": r["unit"],
            "qty_per_unit": qty_per,
            "stock_qty": stock,
            "max_by_this": max_by_this,
            "cid": r["cid"],
            "deficit": deficit,
            "kind": r["kind"],
        })

    cap = calc_buildable_units(product_id)
    s = get_settings()
    per_printer = math.floor(s["shift_hours"] / p["print_time_h"]) if p["print_time_h"] > 0 else 0
    per_shift_max = per_printer * s["printers_count"]

    hist = fetchall("""
        SELECT * FROM productions
        WHERE product_id=?
        ORDER BY ts DESC LIMIT 50;
    """, (product_id,))

    return render_template_string(
        TPL_PRODUCT_VIEW,
        app_title=APP_TITLE,
        p=p,
        bom=bom,
        cap=cap,
        per_shift_max=per_shift_max,
        settings=s,
        history=hist
    )

@app.route("/product/<int:product_id>/produce", methods=["POST"])
def product_produce(product_id):
    qty = float(request.form.get("qty","0") or 0)
    note = request.form.get("note","")
    cap = calc_buildable_units(product_id)
    if qty <= 0:
        flash("Количество должно быть больше 0", "error")
    elif cap <= 0:
        flash("Недостаточно материалов/комплектующих", "error")
    else:
        qty = min(int(qty), cap)
        produce(product_id, qty, note)
        flash(f"Произведено {qty} шт", "success")
    return redirect(url_for("product_view", product_id=product_id))

@app.route("/product/<int:product_id>/bom", methods=["GET","POST"])
def product_bom_edit(product_id):
    # сверим, что товар есть
    p = fetchone("SELECT id, sku, name FROM products WHERE id=?;", (product_id,))
    if not p:
        return "Товар не найден", 404

    if request.method == "POST":
        comp_ids = request.form.getlist("component_id[]")
        qtys = request.form.getlist("qty_per_unit[]")

        # стираем старый состав и записываем новый
        execute("DELETE FROM product_components WHERE product_id=?;", (product_id,))
        for c, q in zip(comp_ids, qtys):
            if not c:
                continue
            cid = int(c)
            try:
                qty = float(q or 0)
            except:
                qty = 0
            if qty > 0:
                execute("""INSERT OR REPLACE INTO product_components(product_id,component_id,qty_per_unit)
                           VALUES(?,?,?);""", (product_id, cid, qty))

        flash("Состав обновлён", "success")
        return redirect(url_for("product_view", product_id=product_id))

    # GET — форма с текущим составом
    bom = fetchall("""
        SELECT pc.component_id, pc.qty_per_unit, c.name, c.unit
        FROM product_components pc
        JOIN components c ON c.id = pc.component_id
        WHERE pc.product_id=?
        ORDER BY c.name;
    """, (product_id,))
    comps = fetchall("SELECT id, name, unit, kind FROM components ORDER BY name;")
    comps_json = [{"id": c["id"], "name": c["name"], "unit": c["unit"], "kind": c["kind"]} for c in comps]

    return render_template_string(
        TPL_PRODUCT_BOM_EDIT,
        app_title=APP_TITLE,
        p=p,
        bom=bom,
        components=comps,
        components_json=comps_json
    )

@app.route("/plan", methods=["GET","POST"])
def plan():
    products = fetchall("SELECT id, sku, name FROM products ORDER BY name;")
    plan_rows = []
    if request.method == "POST":
        for p in products:
            field = f"target_{p['id']}"
            target = int(request.form.get(field,"0") or 0)
            if target > 0:
                cap = calc_buildable_units(p["id"])
                deficit = max(0, target - cap)
                plan_rows.append({"id": p["id"], "name": p["name"], "sku": p["sku"],
                                  "target": target, "buildable": cap, "deficit": deficit})
    return render_template_string(TPL_PLAN, app_title=APP_TITLE, products=products, plan_rows=plan_rows)

# -------------------- Templates (inline) --------------------
TPL_BASE = """
<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <title>{{ app_title }}</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>
    body{font-family:system-ui,-apple-system,Segoe UI,Roboto; margin:0; background:#fafafa; color:#111}
    header{background:#111; color:#fff; padding:12px 16px; display:flex; gap:16px; align-items:center; flex-wrap:wrap}
    header a{color:#fff; text-decoration:none; opacity:.9}
    header a:hover{opacity:1}
    main{padding:16px; max-width:1100px; margin:0 auto}
    .card{background:#fff; border:1px solid #eee; border-radius:12px; padding:16px; margin:12px 0; box-shadow:0 1px 3px rgba(0,0,0,.04)}
    table{width:100%; border-collapse:collapse}
    th,td{padding:8px 10px; border-bottom:1px solid #eee; text-align:left; vertical-align:top}
    th{background:#f6f6f6}
    input,select,button,textarea{padding:8px 10px; border:1px solid #ddd; border-radius:8px; font-size:14px}
    .row{display:flex; gap:12px; flex-wrap:wrap}
    .ok{color:#0a7}
    .warn{color:#d70}
    .bad{color:#c00}
    .img{max-width:160px; max-height:120px; border:1px solid #eee; border-radius:8px}
    .muted{opacity:.7; font-size:13px}
    .flash{padding:10px 12px; border-radius:8px; margin:8px 0}
    .flash.success{background:#eafff5; border:1px solid #b8f0d0}
    .flash.error{background:#ffeeee; border:1px solid #f3c0c0}
    .btn{background:#111; color:#fff; border:none; cursor:pointer}
    .btn.secondary{background:#444}
    .btn.danger{background:#b40000}
  </style>
</head>
<body>
<header>
  <strong>{{ app_title }}</strong>
  <a href="{{ url_for('dashboard') }}">Дашборд</a>
  <a href="{{ url_for('materials') }}">Материалы</a>
  <a href="{{ url_for('components') }}">Комплектующие</a>
  <a href="{{ url_for('product_new') }}">Создать товар</a>
  <a href="{{ url_for('plan') }}">Планирование</a>
  <a href="{{ url_for('settings') }}">Настройки</a>
</header>
<main>
  {% with messages = get_flashed_messages(with_categories=true) %}
    {% if messages %}
      {% for cat, msg in messages %}
        <div class="flash {{cat}}">{{ msg }}</div>
      {% endfor %}
    {% endif %}
  {% endwith %}
  {{ content|safe }}
</main>
</body>
</html>
"""

TPL_DASHBOARD = """
{% set content %}
<div class="card">
  <h2>Состояние складов</h2>
  <div class="row">
    <div class="card" style="flex:1">
      <h3>Материалы (пластик)</h3>
      <table>
        <tr><th>Название</th><th>Цвет</th><th>Остаток, г</th></tr>
        {% for m in materials %}
        <tr><td>{{ m.name }}</td><td>{{ m.color or '' }}</td><td>{{ "%.0f"|format(m.stock_g) }}</td></tr>
        {% endfor %}
      </table>
    </div>
    <div class="card" style="flex:1">
      <h3>Комплектующие</h3>
      <table>
        <tr><th>Название</th><th>Тип</th><th>Ед.</th><th>Остаток</th></tr>
        {% for c in components %}
        <tr>
          <td>{{ c.name }}</td>
          <td>{{ 'Покупные' if c.kind=='buy' else 'Печатные' }}</td>
          <td>{{ c.unit }}</td>
          <td>{{ "%.2f"|format(c.stock_qty) }}</td>
        </tr>
        {% endfor %}
      </table>
    </div>
  </div>
</div>

<div class="card">
  <h2>Товары</h2>
  <p class="muted">Принтеров: <b>{{ settings.printers_count }}</b>, длительность смены: <b>{{ "%.1f"|format(settings.shift_hours) }}</b> ч</p>
  <table>
    <tr>
      <th>Фото</th>
      <th>SKU</th>
      <th>Название</th>
      <th>Материал / расход г/шт</th>
      <th>Время печати, ч</th>
      <th>Можно собрать сейчас</th>
      <th>Макс. за смену (если все принтеры печатают этот товар)</th>
      <th></th>
    </tr>
    {% for p in products %}
    <tr>
      <td>
        {% if p.image_filename %}
          <img class="img" src="{{ url_for('uploaded_file', filename=p.image_filename) }}">
        {% else %}
          <span class="muted">нет</span>
        {% endif %}
      </td>
      <td>{{ p.sku }}</td>
      <td>{{ p.name }}</td>
      <td>{{ p.material }} / {{ "%.0f"|format(p.material_per_unit_g) }}</td>
      <td>{{ "%.1f"|format(p.print_time_h) }}</td>
      <td><b class="{{ 'ok' if p.buildable>0 else 'bad' }}">{{ p.buildable }}</b></td>
      <td>{{ p.per_shift_max }}</td>
      <td><a href="{{ url_for('product_view', product_id=p.id) }}">Открыть</a></td>
    </tr>
    {% endfor %}
  </table>
</div>
{% endset %}
""" + TPL_BASE

TPL_MATERIALS = """
{% set content %}
<div class="card">
  <h2>Материалы</h2>
  <form method="post" class="row">
    <input name="name" placeholder="Название (например, PLA Bambu Lab)">
    <input name="color" placeholder="Цвет (черный)">
    <input name="stock_g" type="number" step="1" placeholder="Остаток, г">
    <button class="btn">Добавить</button>
  </form>
</div>
<div class="card">
  <table>
    <tr><th>Название</th><th>Цвет</th><th>Остаток, г</th><th>+/-</th><th></th></tr>
    {% for r in rows %}
    <tr>
      <td>{{ r.name }}</td>
      <td>{{ r.color or '' }}</td>
      <td>{{ "%.0f"|format(r.stock_g) }}</td>
      <td>
        <form method="post" action="{{ url_for('materials_add_stock') }}" class="row">
          <input type="hidden" name="id" value="{{ r.id }}">
          <input name="delta" type="number" step="1" placeholder="+/- грамм">
          <button class="btn secondary">OK</button>
        </form>
      </td>
      <td><a class="btn danger" href="{{ url_for('materials_delete', mid=r.id) }}" onclick="return confirm('Удалить материал?')">Удалить</a></td>
    </tr>
    {% endfor %}
  </table>
</div>
{% endset %}
""" + TPL_BASE

TPL_COMPONENTS = """
{% set content %}
<div class="card">
  <table>
    <tr>
      <th>Название</th>
      <th>Тип</th>
      <th>Ед.</th>
      <th>Остаток</th>
      <th>+/-</th>
      <th>Установить</th>
      <th></th>
    </tr>
    {% for r in rows %}
    <tr>
      <td>{{ r.name }}</td>
      <td>{{ 'Покупные' if r.kind=='buy' else 'Печатные' }}</td>
      <td>{{ r.unit }}</td>
      <td>{{ "%.2f"|format(r.stock_qty) }}</td>

      <!-- Изменение на дельту -->
      <td>
        <form method="post" action="{{ url_for('components_add_stock') }}" class="row" style="gap:6px">
          <input type="hidden" name="id" value="{{ r.id }}">
          <input name="delta" type="number" step="0.01" placeholder="+/-" style="width:110px">
          <button class="btn secondary">OK</button>
        </form>
      </td>

      <!-- Прямое задание остатка -->
      <td>
        <form method="post" action="{{ url_for('components_set_stock') }}" class="row" style="gap:6px">
          <input type="hidden" name="id" value="{{ r.id }}">
          <input name="stock" type="number" step="0.01" value="{{ '%.2f'|format(r.stock_qty) }}" style="width:110px">
          <button class="btn secondary" title="Сохранить">Сохранить</button>
        </form>
      </td>

      <td>
        <a class="btn danger" href="{{ url_for('components_delete', cid=r.id) }}" onclick="return confirm('Удалить комплектующую?')">Удалить</a>
      </td>
    </tr>
    {% endfor %}
  </table>
</div>
{% endset %}
""" + TPL_BASE

TPL_SETTINGS = """
{% set content %}
<div class="card">
  <h2>Настройки печати</h2>
  <form method="post" class="row">
    <label>Количество принтеров <input type="number" name="printers_count" value="{{ s.printers_count }}"></label>
    <label>Длительность смены, ч <input type="number" step="0.5" name="shift_hours" value="{{ s.shift_hours }}"></label>
    <button class="btn">Сохранить</button>
  </form>
  <p class="muted">В дашборде показывается «макс. за смену», если все принтеры печатают один и тот же товар.</p>
</div>
{% endset %}
""" + TPL_BASE

TPL_PRODUCT_NEW = """
{% set content %}
<div class="card">
  <h2>Создать товар</h2>
  <form method="post" enctype="multipart/form-data">
    <div class="row">
      <input name="sku" placeholder="SKU/Артикул" required>
      <input name="name" placeholder="Название" required style="flex:1">
    </div>
    <div class="row">
      <label>Материал
        <select name="material_id">
          <option value="">— без материала —</option>
          {% for m in materials %}
            <option value="{{ m.id }}">{{ m.name }} {{ '('+m.color+')' if m.color else '' }}</option>
          {% endfor %}
        </select>
      </label>
      <label>Расход пластика, г/шт
        <input type="number" step="1" name="material_per_unit_g" placeholder="например, 35">
      </label>
      <label>Время печати, ч
        <input type="number" step="0.1" name="print_time_h" value="12">
      </label>
    </div>
    <div class="row">
      <label>Фото <input type="file" name="image" accept="image/*"></label>
    </div>
    <div class="card">
      <h3>BOM — комплектующие на 1 шт</h3>
      <div id="bom"></div>
      <button type="button" class="btn secondary" onclick="addRow()">+ строка</button>
    </div>
    <button class="btn">Создать</button>
  </form>
</div>
<script>
  const components = {{ components_json|tojson }};
  function addRow() {
    const wrap = document.getElementById('bom');
    const row = document.createElement('div');
    row.className = 'row';
    row.style.margin='6px 0';
    row.innerHTML = `
      <select name="component_id[]">
        ${components.map(c => `<option value="${c.id}">${c.name} (${c.unit}) — ${c.kind==='buy'?'Покупные':'Печатные'}</option>`).join('')}
      </select>
      <input name="qty_per_unit[]" type="number" step="0.01" placeholder="кол-во на 1 шт">
      <button type="button" class="btn danger" onclick="this.parentElement.remove()">Удалить</button>
    `;
    wrap.appendChild(row);
  }
  for (let i=0;i<5;i++) addRow();
</script>
{% endset %}
""" + TPL_BASE

TPL_PRODUCT_VIEW = """
{% set content %}
<div class="card">
  <h2>{{ p.sku }} — {{ p.name }}</h2>
  <div class="row">
    <div>
      {% if p.image_filename %}
        <img class="img" src="{{ url_for('uploaded_file', filename=p.image_filename) }}">
      {% else %}
        <div class="muted">Фото не загружено</div>
      {% endif %}
    </div>
    <div style="flex:1">
      <p>Материал: <b>{{ p.material_name or '—' }}</b> {{ '('+p.material_color+')' if p.material_color else '' }}</p>
      <p>Расход пластика: <b>{{ "%.0f"|format(p.material_per_unit_g) }} г/шт</b></p>
      <p>Время печати: <b>{{ "%.1f"|format(p.print_time_h) }} ч/шт</b></p>
      <p>Можно собрать/напечатать сейчас: <b class="{{ 'ok' if cap>0 else 'bad' }}">{{ cap }}</b></p>
      <p>Максимум за смену ({{ settings.printers_count }} принт. × {{ "%.1f"|format(settings.shift_hours) }} ч): <b>{{ per_shift_max }}</b></p>
      <p><a class="btn secondary" href="{{ url_for('product_bom_edit', product_id=p.id) }}">Редактировать состав</a></p>
    </div>
  </div>
</div>

<div class="card">
  <h3>BOM (комплектующие на 1 шт)</h3>
  <table>
    <tr>
      <th>Комплектующая</th>
      <th>Тип</th>
      <th>Ед.</th>
      <th>Норма на 1 шт</th>
      <th>Остаток</th>
      <th>Макс. комплектов по этой позиции</th>
    </tr>
    {% for r in bom %}
      <tr class="{{ 'bad' if r.deficit else '' }}">
        <td>{{ r.name }}</td>
        <td>{{ 'Покупные' if r.kind=='buy' else 'Печатные' }}</td>
        <td>{{ r.unit }}</td>
        <td>{{ "%.2f"|format(r.qty_per_unit) }}</td>
        <td>{{ "%.2f"|format(r.stock_qty) }}</td>
        <td>{{ r.max_by_this if r.max_by_this != float('inf') else '∞' }}</td>
      </tr>
    {% endfor %}
  </table>
  <p class="muted">Строки, где остатка меньше нормы на 1 шт, подсвечены красным — это узкие места.</p>
</div>

<div class="card">
  <h3>Выпуск</h3>
  <form method="post" action="{{ url_for('product_produce', product_id=p.id) }}" class="row">
    <input name="qty" type="number" min="1" step="1" placeholder="Количество">
    <input name="note" placeholder="Комментарий (смена, оператор и т.п.)" style="flex:1">
    <button class="btn">Списать материалы и зафиксировать выпуск</button>
  </form>
  <p class="muted">Списываются: пластик (граммы) и комплектующие по нормам на штуку. Нельзя превысить доступный лимит.</p>
</div>

<div class="card">
  <h3>История выпусков (последние 50)</h3>
  <table>
    <tr><th>Когда</th><th>Количество</th><th>Комментарий</th></tr>
    {% for h in history %}
    <tr>
      <td>{{ h.ts.replace('T',' ') }}</td>
      <td>{{ "%.0f"|format(h.qty) }}</td>
      <td>{{ h.note }}</td>
    </tr>
    {% endfor %}
  </table>
</div>
{% endset %}
""" + TPL_BASE

TPL_PLAN = """
{% set content %}
<div class="card">
  <h2>Планирование выпуска</h2>
  <form method="post">
    <table>
      <tr><th>Товар</th><th>SKU</th><th>Цель, шт</th></tr>
      {% for p in products %}
        <tr>
          <td>{{ p.name }}</td>
          <td>{{ p.sku }}</td>
          <td><input name="target_{{ p.id }}" type="number" min="0" step="1" placeholder="0"></td>
        </tr>
      {% endfor %}
    </table>
    <button class="btn">Рассчитать</button>
  </form>
</div>

{% if plan_rows %}
<div class="card">
  <h3>Результат</h3>
  <table>
    <tr><th>Товар</th><th>SKU</th><th>Цель</th><th>Можно сейчас</th><th>Дефицит</th></tr>
    {% for r in plan_rows %}
    <tr>
      <td>{{ r.name }}</td>
      <td>{{ r.sku }}</td>
      <td>{{ r.target }}</td>
      <td>{{ r.buildable }}</td>
      <td class="{{ 'ok' if r.deficit==0 else 'bad' }}">{{ r.deficit }}</td>
    </tr>
    {% endfor %}
  </table>
  <p class="muted">Чтобы закрыть дефицит — пополни соответствующие материалы/комплектующие.</p>
</div>
{% endif %}
{% endset %}
""" + TPL_BASE

TPL_PRODUCT_BOM_EDIT = """
{% set content %}
<div class="card">
  <h2>Редактировать состав — {{ p.sku }} — {{ p.name }}</h2>
  <form method="post" id="bomForm">
    <div id="rows"></div>
    <button type="button" class="btn secondary" onclick="addRow()">+ строка</button>
    <button class="btn">Сохранить состав</button>
  </form>
</div>

<script>
  const components = {{ components_json|tojson }};
  const existing = {{ bom|tojson }}; // [{component_id, qty_per_unit, name, unit}]

  function makeSelect(selectedId){
    const sel = document.createElement('select');
    sel.name = "component_id[]";
    components.forEach(c => {
      const opt = document.createElement('option');
      opt.value = c.id;
      opt.textContent = `${c.name} (${c.unit}) — ${c.kind==='buy'?'Покупные':'Печатные'}`;
      if (selectedId && Number(selectedId) === Number(c.id)) opt.selected = true;
      sel.appendChild(opt);
    });
    return sel;
  }

  function addRow(initData){
    const wrap = document.getElementById('rows');
    const row = document.createElement('div');
    row.className = 'row';
    row.style.margin = '6px 0';

    const select = makeSelect(initData ? initData.component_id : null);
    const qty = document.createElement('input');
    qty.type = 'number';
    qty.step = '0.01';
    qty.name = 'qty_per_unit[]';
    qty.placeholder = 'кол-во на 1 шт';
    qty.value = initData ? (initData.qty_per_unit || 0) : '';

    const del = document.createElement('button');
    del.type = 'button';
    del.className = 'btn danger';
    del.textContent = 'Удалить';
    del.onclick = () => row.remove();

    row.appendChild(select);
    row.appendChild(qty);
    row.appendChild(del);
    wrap.appendChild(row);
  }

  // заполняем имеющиеся строки
  if (existing && existing.length){
    existing.forEach(e => addRow(e));
  } else {
    for (let i=0;i<5;i++) addRow(); // несколько пустых строк
  }
</script>
{% endset %}
""" + TPL_BASE

# -------------------- Entry --------------------
if __name__ == "__main__":
    init_db()
    app.run(
        debug=True,         # режим отладки
        use_reloader=True,  # авто-перезапуск при изменении файлов
        host="127.0.0.1",
        port=5000
    )
