"""
Render Credits Portal — single‑file Flask app

Features
- Admin + client (makelaar) logins
- Admin can create/edit client accounts and set credit packages
- Track render usage per project (with notes / dates)
- Live remaining credits per client
- Archive history when a package is exhausted (auto + manual)
- Simple, clean UI (Tailwind CDN), mobile‑friendly
- SQLite persistence in render_portal.db
- Single file (easy to drop on a server). No external templates.

Quick start (local)
1) python -m venv .venv && source .venv/bin/activate  (Windows: .venv\\Scripts\\activate)
2) pip install Flask==3.0.3 itsdangerous==2.1.2 Werkzeug==3.0.3
3) python app.py
4) Open http://127.0.0.1:5000

Default admin login:
- user: admin
- pass: admin123
(After first login, go to Admin → Settings to change.)

Embedding in a website builder
- Deploy this app (Render/Vercel/Your VPS/Shared hosting that supports Python + WSGI)
- Embed via <iframe src="https://yourdomain/portal" style="width:100%;min-height:900px;border:0"></iframe>
  (All views are responsive and work within an iframe.)

Security notes
- Passwords stored as salted hashes (Werkzeug). Use HTTPS in production.
- Set a strong SECRET_KEY via environment variable before deploying.
"""
from __future__ import annotations
import os
import sqlite3
from datetime import datetime
from dataclasses import dataclass
from typing import Optional, List, Tuple

from flask import (
    Flask, g, request, redirect, url_for, session, flash, make_response
)
from flask import render_template_string as render
from werkzeug.security import generate_password_hash, check_password_hash

APP_TITLE = "Render Credits Portal"
DB_PATH = os.environ.get("RENDER_PORTAL_DB", "render_portal.db")
SECRET_KEY = os.environ.get("SECRET_KEY", "dev-secret-change-me")
BASE_PATH = "/"  # mount point if you reverse proxy under a subpath

app = Flask(__name__)
app.secret_key = SECRET_KEY

# === Database absolute path fix for PythonAnywhere ===
import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, 'render_portal.db')
# =====================================================

# ---------- DB helpers ----------

def get_db():
    if 'db' not in g:
        g.db = sqlite3.connect(DB_PATH, detect_types=sqlite3.PARSE_DECLTYPES)
        g.db.row_factory = sqlite3.Row
    return g.db

@app.teardown_appcontext
def close_db(exception=None):
    db = g.pop('db', None)
    if db is not None:
        db.close()

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('admin','client')),
    display_name TEXT
);

CREATE TABLE IF NOT EXISTS client_packages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    client_id INTEGER NOT NULL,
    package_name TEXT,
    total_credits INTEGER NOT NULL,
    consumed_credits INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active', -- active | archived
    created_at TEXT NOT NULL,
    archived_at TEXT,
    FOREIGN KEY(client_id) REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    client_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    external_ref TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY(client_id) REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS usage_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    client_id INTEGER NOT NULL,
    project_id INTEGER,
    package_id INTEGER,
    delta INTEGER NOT NULL, -- negative numbers for consumption, positive for refunds/adjustments
    note TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY(client_id) REFERENCES users(id),
    FOREIGN KEY(project_id) REFERENCES projects(id),
    FOREIGN KEY(package_id) REFERENCES client_packages(id)
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""

def init_db():
    db = get_db()
    for stmt in SCHEMA.split(";\n\n"):
        s = stmt.strip()
        if s:
            db.execute(s)
    db.commit()

    # seed admin if not exists
    cur = db.execute("SELECT id FROM users WHERE role='admin' LIMIT 1")
    row = cur.fetchone()
    if not row:
        db.execute(
            "INSERT INTO users (username, password_hash, role, display_name) VALUES (?,?,?,?)",
            ("admin", generate_password_hash("admin123"), "admin", "Administrator")
        )
        db.commit()

# ---------- Auth utils ----------

def current_user():
    uid = session.get('uid')
    if not uid:
        return None
    db = get_db()
    row = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    return row

def login_required(role: Optional[str] = None):
    def decorator(fn):
        from functools import wraps
        @wraps(fn)
        def wrapper(*args, **kwargs):
            user = current_user()
            if not user:
                return redirect(url_for('login', next=request.path))
            if role and user['role'] != role:
                flash("Je hebt geen toegang tot deze pagina.", "error")
                return redirect(url_for('home'))
            return fn(*args, **kwargs)
        return wrapper
    return decorator

# ---------- Helpers ----------

def fmt_dt(dt: Optional[str]) -> str:
    if not dt:
        return ""
    try:
        return datetime.fromisoformat(dt).strftime("%d-%m-%Y")  # alleen dag-maand-jaar
    except Exception:
        return dt

def get_active_package(db, client_id) -> Optional[sqlite3.Row]:
    return db.execute(
        "SELECT * FROM client_packages WHERE client_id=? AND status='active' ORDER BY id DESC LIMIT 1",
        (client_id,)
    ).fetchone()

def get_remaining(db, package_row) -> int:
    return int(package_row['total_credits']) - int(package_row['consumed_credits'])

# Auto-archive if consumed >= total (correcte, generieke variant)
def reconcile_client_packages(db, client_id: int | None = None):
    """Corrigeer pakketstatus op basis van verbruik (auto-archive / reactivate)."""
    now = datetime.utcnow().isoformat()
    if client_id:
        db.execute(
            "UPDATE client_packages "
            "SET status='archived', archived_at=? "
            "WHERE status='active' AND client_id=? AND consumed_credits >= total_credits",
            (now, client_id)
        )
        db.execute(
            "UPDATE client_packages "
            "SET status='active', archived_at=NULL "
            "WHERE status='archived' AND client_id=? AND consumed_credits < total_credits",
            (client_id,)
        )
    else:
        db.execute(
            "UPDATE client_packages "
            "SET status='archived', archived_at=? "
            "WHERE status='active' AND consumed_credits >= total_credits",
            (now,)
        )
        db.execute(
            "UPDATE client_packages "
            "SET status='active', archived_at=NULL "
            "WHERE status='archived' AND consumed_credits < total_credits"
        )
    db.commit()

# ---------- Routes ----------

@app.before_request
def _setup():
    init_db()

@app.get("/")
def home():
    user = current_user()
    return render(BASE_HTML, **ctx_base(
        title=APP_TITLE,
        content=render(HOME_HTML, user=user)
    ))

@app.get("/login")
def login():
    return render(BASE_HTML, **ctx_base(title="Inloggen", content=render(LOGIN_HTML)))

@app.post("/login")
def do_login():
    username = request.form.get('username','').strip()
    password = request.form.get('password','')
    db = get_db()
    row = db.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
    if not row or not check_password_hash(row['password_hash'], password):
        flash("Ongeldige inloggegevens.", "error")
        return redirect(url_for('login'))
    session['uid'] = row['id']
    flash("Welkom terug!", "success")
    next_url = request.args.get('next') or url_for('dashboard')
    return redirect(next_url)

@app.get("/logout")
def logout():
    session.clear()
    flash("Je bent uitgelogd.", "info")
    return redirect(url_for('home'))

@app.get("/dashboard")
@login_required()
def dashboard():
    db = get_db()
    user = current_user()
    if user['role'] == 'admin':
        # Show quick stats
        totals = db.execute("""
            SELECT 
              (SELECT COUNT(*) FROM users WHERE role='client') as clients,
              (SELECT COUNT(*) FROM client_packages WHERE status='active') as active_packages,
              (SELECT COUNT(*) FROM projects) as projects_cnt
        """).fetchone()
        recent = db.execute("""
            SELECT u.display_name as client, p.title as project, l.delta, l.note, l.created_at, c.package_name as package_name
            FROM usage_logs l
            LEFT JOIN users u ON u.id=l.client_id
            LEFT JOIN projects p ON p.id=l.project_id
            LEFT JOIN client_packages c ON c.id=l.package_id
            ORDER BY l.id DESC LIMIT 10
        """).fetchall()
        return render(BASE_HTML, **ctx_base(title="Admin dashboard", content=render(ADMIN_DASH_HTML, totals=totals, recent=recent, fmt=fmt_dt)))
    else:
        # Client view (nieuwe UI datastructuur)
        package = get_active_package(db, user['id'])
        remaining = get_remaining(db, package) if package else 0

        # Verbruik voor huidig pakket
        usage_active = []
        if package:
            usage_active = db.execute("""
                SELECT l.*, p.title AS project_title, COALESCE(p.external_ref, p.id) AS project_ref
                FROM usage_logs l
                LEFT JOIN projects p ON p.id=l.project_id
                WHERE l.client_id=? AND l.package_id=?
                ORDER BY l.id DESC
            """, (user['id'], package['id'])).fetchall()

        # Archief: (A) regels van gearchiveerde pakketten  +  (B) losse projecten (package_id is NULL)
        archives_usage = db.execute("""
            SELECT
              c.package_name            AS package_name,
              c.total_credits           AS total_credits,
              c.archived_at             AS archived_at,
              l.delta                   AS delta,
              l.created_at              AS created_at,
              p.title                   AS project_title,
              COALESCE(p.external_ref, p.id) AS project_ref
            FROM usage_logs l
            JOIN client_packages c ON c.id = l.package_id
            LEFT JOIN projects p ON p.id = l.project_id
            WHERE l.client_id=? AND c.status='archived'

            UNION ALL

            SELECT
              'Geen'                    AS package_name,
              NULL                      AS total_credits,
              l.created_at              AS archived_at,   -- moment van boeken
              l.delta                   AS delta,
              l.created_at              AS created_at,
              p.title                   AS project_title,
            COALESCE(p.external_ref, p.id) AS project_ref
            FROM usage_logs l
            LEFT JOIN projects p ON p.id = l.project_id
            WHERE l.client_id=? AND l.package_id IS NULL

            ORDER BY archived_at DESC, created_at DESC
        """, (user['id'], user['id'])).fetchall()

        return render(BASE_HTML, **ctx_base(title="Mijn overzicht", content=render(CLIENT_DASH_HTML,
            package=package, remaining=remaining, usage_active=usage_active, archives_usage=archives_usage, fmt=fmt_dt
        )))

# -------- Admin: Clients --------
@app.get("/admin/clients")
@login_required('admin')
def admin_clients():
    db = get_db()
    clients = db.execute("SELECT * FROM users WHERE role='client' ORDER BY id DESC").fetchall()
    return render(BASE_HTML, **ctx_base(title="Klanten beheren", content=render(ADMIN_CLIENTS_HTML, clients=clients)))

@app.post("/admin/clients/create")
@login_required('admin')
def admin_clients_create():
    db = get_db()
    username = request.form.get('username','').strip()
    display_name = request.form.get('display_name','').strip() or username
    password = request.form.get('password','').strip()
    if not username or not password:
        flash("Gebruikersnaam en wachtwoord zijn verplicht.", "error")
        return redirect(url_for('admin_clients'))
    try:
        db.execute("INSERT INTO users (username,password_hash,role,display_name) VALUES (?,?,?,?)",
                   (username, generate_password_hash(password), 'client', display_name))
        db.commit()
        flash("Klant aangemaakt.", "success")
    except sqlite3.IntegrityError:
        flash("Gebruikersnaam bestaat al.", "error")
    return redirect(url_for('admin_clients'))

@app.post("/admin/clients/resetpw/<int:client_id>")
@login_required('admin')
def admin_clients_resetpw(client_id):
    db = get_db()
    newpw = request.form.get('new_password','')
    if not newpw:
        flash("Nieuw wachtwoord is vereist.", "error")
    else:
        db.execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(newpw), client_id))
        db.commit()
        flash("Wachtwoord aangepast.", "success")
    return redirect(url_for('admin_clients'))

@app.post("/admin/clients/delete/<int:client_id>")
@login_required('admin')
def admin_clients_delete(client_id):
    db = get_db()
    # soft-delete not implemented; removing client removes associated records
    db.execute("DELETE FROM usage_logs WHERE client_id=?", (client_id,))
    db.execute("DELETE FROM projects WHERE client_id=?", (client_id,))
    db.execute("DELETE FROM client_packages WHERE client_id=?", (client_id,))
    db.execute("DELETE FROM users WHERE id=? AND role='client'", (client_id,))
    db.commit()
    flash("Klant verwijderd (incl. bijbehorende data).", "info")
    return redirect(url_for('admin_clients'))

# -------- Admin: Packages --------

def reconcile_packages(db):
    """Ensure any fully consumed active packages are auto-archived."""
    db.execute(
        "UPDATE client_packages SET status='archived', archived_at=? WHERE status='active' AND consumed_credits >= total_credits",
        (datetime.utcnow().isoformat(),)
    )
    db.commit()

@app.get("/admin/packages")
@login_required('admin')
def admin_packages():
    db = get_db()
    reconcile_client_packages(db)
    rows = db.execute("""
        SELECT p.*, u.display_name AS client_name
        FROM client_packages p
        JOIN users u ON u.id=p.client_id
        ORDER BY p.id DESC
    """).fetchall()
    clients = db.execute("SELECT id, display_name FROM users WHERE role='client' ORDER BY display_name").fetchall()
    return render(
        BASE_HTML,
        **ctx_base(
            title="Pakketten beheren",
            content=render(ADMIN_PACKAGES_HTML, rows=rows, clients=clients)
        )
    )

@app.post("/admin/packages/create")
@login_required('admin')
def admin_packages_create():
    db = get_db()

    # 6A: klant moet expliciet gekozen zijn (niet automatisch/selecteer placeholder vereist)
    client_id_raw = request.form.get('client_id')
    if not client_id_raw:
        flash("Kies eerst een klant voor het pakket.", "error")
        return redirect(url_for('admin_packages'))

    try:
        client_id = int(client_id_raw)
    except ValueError:
        flash("Ongeldige klantselectie.", "error")
        return redirect(url_for('admin_packages'))

    # Total credits verplicht en numeriek
    total_raw = request.form.get('total_credits', '').strip()
    try:
        total = int(total_raw)
        if total < 1:
            raise ValueError
    except ValueError:
        flash("Vul een geldig aantal voor 'Totaal credits' in (minimaal 1).", "error")
        return redirect(url_for('admin_packages'))

    # Pakketnaam (optioneel)
    name = (request.form.get('package_name') or "").strip() or f"Pakket {total}"

    # Aanmaken
    db.execute(
        "INSERT INTO client_packages (client_id, package_name, total_credits, consumed_credits, status, created_at) "
        "VALUES (?,?,?,?,?,?)",
        (client_id, name, total, 0, 'active', datetime.utcnow().isoformat())
    )
    db.commit()
    flash("Pakket aangemaakt.", "success")
    return redirect(url_for('admin_packages'))

@app.route("/admin/packages/delete/<int:pid>", methods=["POST"], endpoint="admin_packages_delete")
@login_required('admin')
def admin_packages_delete(pid):
    db = get_db()
    # check of er verbruik aan hangt
    cnt = db.execute("SELECT COUNT(*) FROM usage_logs WHERE package_id=?", (pid,)).fetchone()[0]
    if int(cnt or 0) > 0:
        flash("Kan pakket niet verwijderen: er zijn verbruikregels gekoppeld.", "error")
        return redirect(url_for('admin_packages'))

    db.execute("DELETE FROM client_packages WHERE id=?", (pid,))
    db.commit()
    flash("Pakket verwijderd.", "info")
    return redirect(url_for('admin_packages'))

# -------- Admin: Projects --------
@app.get("/admin/projects")
@login_required('admin')
def admin_projects():
    db = get_db()
    rows = db.execute("""
        SELECT p.*, u.display_name AS client_name
        FROM projects p
        JOIN users u ON u.id=p.client_id
        ORDER BY p.id DESC
    """
    ).fetchall()
    clients = db.execute("SELECT id, display_name FROM users WHERE role='client' ORDER BY display_name").fetchall()
    return render(BASE_HTML, **ctx_base(title="Projecten beheren", content=render(ADMIN_PROJECTS_HTML, rows=rows, clients=clients, fmt=fmt_dt)))

@app.post("/admin/projects/create")
@login_required('admin')
def admin_projects_create():
    db = get_db()

    # 6B: klant moet expliciet gekozen zijn (niet automatisch)
    client_id_raw = request.form.get('client_id')
    if not client_id_raw:
        flash("Kies eerst een klant voor het project.", "error")
        return redirect(url_for('admin_projects'))

    try:
        client_id = int(client_id_raw)
    except ValueError:
        flash("Ongeldige klantselectie.", "error")
        return redirect(url_for('admin_projects'))

    # Titel verplicht
    title = (request.form.get('title') or "").strip()
    if not title:
        flash("Titel is verplicht.", "error")
        return redirect(url_for('admin_projects'))

    # Externe referentie (optioneel)
    ext = (request.form.get('external_ref') or "").strip() or None

    # Aanmaken
    db.execute(
        "INSERT INTO projects (client_id, title, external_ref, created_at) VALUES (?,?,?,?)",
        (client_id, title, ext, datetime.utcnow().isoformat())
    )
    db.commit()
    flash("Project aangemaakt.", "success")
    return redirect(url_for('admin_projects'))

@app.post("/admin/projects/delete/<int:pid>")
@login_required('admin')
def admin_projects_delete(pid):
    db = get_db()

    # 1 Zoek alle usage logs die bij dit project horen
    logs = db.execute("""
        SELECT package_id, delta
        FROM usage_logs
        WHERE project_id=? AND package_id IS NOT NULL
    """, (pid,)).fetchall()

    # 2 Tel per pakket op hoeveel delta we moeten terugboeken
    adjustments = {}
    for log in logs:
        pkg_id = log['package_id']
        delta = int(log['delta'])
        if pkg_id:
            adjustments[pkg_id] = adjustments.get(pkg_id, 0) + delta

    # 3 Boek per pakket de renders terug
    for pkg_id, total_delta in adjustments.items():
        pkg = db.execute("""
            SELECT id, consumed_credits, total_credits, status
            FROM client_packages WHERE id=?
        """, (pkg_id,)).fetchone()

        if not pkg:
            continue

        # consumed_credits zijn positief (aantal verbruikte renders)
        consumed = int(pkg['consumed_credits'])
        new_consumed = consumed + total_delta  # delta is negatief, dus dit telt terug op
        if new_consumed < 0:
            new_consumed = 0

        db.execute("""
            UPDATE client_packages
            SET consumed_credits=?
            WHERE id=?
        """, (new_consumed, pkg_id))

        # 4 Pakketstatus bijwerken
        total = int(pkg['total_credits'])
        status = pkg['status']

        if new_consumed >= total and status == 'active':
            db.execute("""
                UPDATE client_packages
                SET status='archived', archived_at=?
                WHERE id=?
            """, (datetime.utcnow().isoformat(), pkg_id))
        elif new_consumed < total and status == 'archived':
            db.execute("""
                UPDATE client_packages
                SET status='active', archived_at=NULL
                WHERE id=?
            """, (pkg_id,))

    # 5 Project en logs verwijderen
    db.execute("DELETE FROM usage_logs WHERE project_id=?", (pid,))
    db.execute("DELETE FROM projects WHERE id=?", (pid,))
    db.commit()

    
    # Voeg dit blok toe — controleert en herstelt pakketstatus
    try:
        row_client = db.execute(
            "SELECT client_id FROM client_packages WHERE id IN "
            "(SELECT package_id FROM usage_logs WHERE project_id=?)", (pid,)
        ).fetchone()
        if row_client:
            reconcile_client_packages(db, row_client['client_id'])
        else:
            reconcile_client_packages(db)
    except Exception as e:
        print("⚠️ Fout bij reconcile_client_packages:", e)

    flash("Project verwijderd en bijbehorende credits hersteld.", "success")
    return redirect(url_for('admin_projects'))

# -------- Admin: Usage (consume/refund) --------
@app.get("/admin/usage")
@login_required('admin')
def admin_usage():
    db = get_db()

    clients = db.execute(
        "SELECT id, display_name FROM users WHERE role='client' ORDER BY display_name"
    ).fetchall()

    selected_id = request.args.get('client_id', type=int)

    projects = []
    packages = []
    logs = []
    if selected_id:
        projects = db.execute(
            "SELECT id, title FROM projects WHERE client_id=? ORDER BY id DESC",
            (selected_id,)
        ).fetchall()

        packages = db.execute("""
            SELECT id, package_name, client_id, status, total_credits, consumed_credits
            FROM client_packages
            WHERE status='active'
            ORDER BY id DESC
        """).fetchall()

        logs = db.execute("""
            SELECT l.*, p.title AS project_title, c.package_name AS package_name
            FROM usage_logs l
            LEFT JOIN projects p ON p.id = l.project_id
            LEFT JOIN client_packages c ON c.id = l.package_id
            WHERE l.client_id=?
            ORDER BY l.id DESC
            LIMIT 100
        """, (selected_id,)).fetchall()

    return render(
        BASE_HTML,
        **ctx_base(
            title="Renderverbruik boeken",
            content=render(
                ADMIN_USAGE_HTML,
                clients=clients,
                selected_id=selected_id,
                projects=projects,
                packages=packages,
                logs=logs,
                fmt=fmt_dt
            )
        )
    )

@app.post("/admin/usage/book")
@login_required('admin')
def admin_usage_book():
    db = get_db()

    # --- Lees formvelden in ---
    client_id_raw = request.form.get('client_id')
    if not client_id_raw:
        flash("Kies eerst een klant.", "error")
        return redirect(url_for('admin_usage'))
    client_id = int(client_id_raw)

    project_id = request.form.get('project_id') or None
    package_id_raw = request.form.get('package_id')             # 'auto' | 'none' | '' | id
    count = int(request.form.get('count', '1'))                  # positief aantal renders
    note = request.form.get('note', '').strip()
    custom_dt = request.form.get('created_at', '').strip()

    # --- EXTRA VALIDATIES: project/pakket moeten bij deze klant horen ---
    # 1) Project (optioneel) moet van deze klant zijn
    if project_id:
        try:
            project_id_int = int(project_id)
        except ValueError:
            flash("Ongeldig project-id.", "error")
            return redirect(url_for('admin_usage', client_id=client_id))

        pr = db.execute(
            "SELECT 1 FROM projects WHERE id=? AND client_id=?",
            (project_id_int, client_id)
        ).fetchone()
        if not pr:
            flash("Gekozen project hoort niet bij deze klant.", "error")
            return redirect(url_for('admin_usage', client_id=client_id))

    # 2) Handmatig gekozen pakket (geen 'auto'/'none'/'') moet van deze klant zijn
    if package_id_raw and package_id_raw not in ('auto', 'none', ''):
        try:
            pkg_id_check = int(package_id_raw)
        except ValueError:
            flash("Ongeldig pakket-id.", "error")
            return redirect(url_for('admin_usage', client_id=client_id))

        own = db.execute(
            "SELECT 1 FROM client_packages WHERE id=? AND client_id=?",
            (pkg_id_check, client_id)
        ).fetchone()
        if not own:
            flash("Gekozen pakket hoort niet bij deze klant.", "error")
            return redirect(url_for('admin_usage', client_id=client_id))

    # --- Datum/tijd ---
    stamped = custom_dt if custom_dt else datetime.utcnow().isoformat()

    # --- Bepaal welk pakket wordt geboekt en of we het pakket moeten updaten ---
    package_id_db = None
    update_package = False

    if package_id_raw == 'none':
        # Los project → direct naar archief (geen pakket)
        package_id_db = None
        update_package = False

    elif (not package_id_raw) or package_id_raw == 'auto':
        # Actief pakket automatisch kiezen
        pkg = get_active_package(db, client_id)
        if not pkg:
            flash("Geen actief pakket voor deze klant.", "error")
            return redirect(url_for('admin_usage', client_id=client_id))
        package_id_db = pkg['id']
        update_package = True

    else:
        # Handmatig gekozen pakket-id
        package_id_db = int(package_id_raw)
        update_package = True

    # --- Validatie: alleen op actief pakket en nooit over-boeken ---
    if update_package:
        pkg = db.execute(
            "SELECT id, client_id, status, total_credits, consumed_credits FROM client_packages WHERE id=?",
            (package_id_db,)
        ).fetchone()
        if not pkg:
            flash("Ongeldig pakket.", "error")
            return redirect(url_for('admin_usage'))

        # pakket moet van zelfde klant zijn
        if int(pkg['client_id']) != int(client_id):
            flash("Gekozen pakket hoort niet bij deze klant.", "error")
            return redirect(url_for('admin_usage'))

        # pakket moet actief zijn
        if pkg['status'] != 'active':
            flash("Je kunt geen verbruik boeken op een gearchiveerd pakket.", "error")
            return redirect(url_for('admin_usage'))

        # niet meer boeken dan er over is
        remaining = int(pkg['total_credits']) - int(pkg['consumed_credits'])
        if count < 1:
            flash("Aantal renders moet minimaal 1 zijn.", "error")
            return redirect(url_for('admin_usage'))
        if count > remaining:
            flash(f"Te veel renders geboekt. Er zijn nog {remaining} renders over in dit pakket.", "error")
            return redirect(url_for('admin_usage'))

    # --- Log verbruik (negatieve delta) ---
    delta = -abs(count)
    db.execute(
        "INSERT INTO usage_logs (client_id, project_id, package_id, delta, note, created_at) "
        "VALUES (?,?,?,?,?,?)",
        (client_id, int(project_id) if project_id else None, package_id_db, delta, note, stamped)
    )

    # --- Credits aftrekken van pakket ---
    if update_package and package_id_db:
        db.execute(
            "UPDATE client_packages SET consumed_credits = consumed_credits + ? WHERE id=?",
            (abs(count), package_id_db)
        )

    db.commit()

    # --- Auto-archiveren of heractiveren van pakketten ---
    try:
        reconcile_client_packages(db, client_id)
    except Exception as e:
        print("⚠️ Fout bij auto-archiveren:", e)

    flash("Boeking opgeslagen.", "success")
    return redirect(url_for('admin_usage', client_id=client_id))

# -------- Admin: Settings --------
@app.get("/admin/settings")
@login_required('admin')
def admin_settings():
    db = get_db()
    admin_row = db.execute("SELECT * FROM users WHERE role='admin' LIMIT 1").fetchone()
    return render(BASE_HTML, **ctx_base(title="Instellingen", content=render(ADMIN_SETTINGS_HTML, admin_row=admin_row)))

@app.post("/admin/settings/password")
@login_required('admin')
def admin_settings_password():
    db = get_db()
    newpw = request.form.get('new_password','').strip()
    if not newpw:
        flash("Nieuw wachtwoord is verplicht.", "error")
    else:
        db.execute("UPDATE users SET password_hash=? WHERE role='admin'", (generate_password_hash(newpw),))
        db.commit()
        flash("Admin-wachtwoord aangepast.", "success")
    return redirect(url_for('admin_settings'))

# -------- Client views --------
@app.get("/portal")
@login_required('client')
def portal_home():
    return redirect(url_for('dashboard'))

# ---------- Templates ----------

TAILWIND = "https://cdn.tailwindcss.com"

BASE_HTML = """
<!doctype html>
<html lang="nl">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{{ title }} — {{ app_title }}</title>
  <script src="{{ tw }}"></script>
  <style>
    .container { max-width: 1100px; }
  </style>
</head>
<body class="bg-slate-50 text-slate-800">
<header class="relative bg-white border-b border-slate-200">
  <!-- iets minder hoog dan eerst; h-[84px] ~ 1.3x standaard -->
  <div class="container mx-auto px-4 h-[84px] flex items-center justify-between">
    
    <!-- Linkerzijde: titel (2 maten groter dan voorheen) -->
    <div class="shrink-0">
      <h1 class="text-[22px] md:text-[24px] font-semibold text-slate-900">Online Render Portaal</h1>
    </div>

    <!-- Rechterzijde: gebruikerslinks.
         - Admin/klant: zoals voorheen.
         - Niet ingelogd: GEEN 'Inloggen' tonen op de homepage, wél op andere pagina's. -->
    <div class="shrink-0 flex items-center gap-4">
      {% if user %}
        <span class="hidden sm:inline text-sm text-slate-500">
          Ingelogd als <strong>{{ user.display_name or user.username }}</strong> ({{ user.role }})
        </span>
        <a href="{{ url_for('dashboard') }}" class="text-sm hover:underline">Dashboard</a>

        {% if user.role == 'admin' %}
          <a href="{{ url_for('admin_clients') }}" class="text-sm hover:underline">Klanten</a>
          <a href="{{ url_for('admin_packages') }}" class="text-sm hover:underline">Pakketten</a>
          <a href="{{ url_for('admin_projects') }}" class="text-sm hover:underline">Projecten</a>
          <a href="{{ url_for('admin_usage') }}" class="text-sm hover:underline">Verbruik</a>
          <a href="{{ url_for('admin_settings') }}" class="text-sm hover:underline">Instellingen</a>
        {% endif %}

        <a href="{{ url_for('logout') }}" class="text-sm text-rose-600 hover:underline">Uitloggen</a>
      {% else %}
        {% if request.path != '/' %}
          <a href="{{ url_for('login') }}" class="text-sm hover:underline">Inloggen</a>
        {% endif %}
      {% endif %}
    </div>

    {% if not (user and user.role == 'admin') %}
  <!-- LOGO: absoluut gecentreerd, alleen zichtbaar voor klanten -->
  <div class="pointer-events-none absolute left-1/2 top-1/2 -translate-x-1/2 -translate-y-1/2">
      <img src="{{ url_for('static', filename='logo_studionvl.png') }}"
           alt="Studio NVL"
           class="h-12 md:h-14 object-contain">
  </div>
{% endif %}
</header>

  <main class="container mx-auto px-4 py-6">
    {% with messages = get_flashed_messages(with_categories=true) %}
      {% if messages %}
        <div class="space-y-2 mb-6">
          {% for category, message in messages %}
            <div class="p-3 rounded border text-sm {% if category=='error' %}bg-rose-50 border-rose-200 text-rose-700{% elif category=='success' %}bg-green-50 border-green-200 text-green-700{% elif category=='info' %}bg-blue-50 border-blue-200 text-blue-700{% else %}bg-slate-50 border-slate-200{% endif %}">{{ message }}</div>
          {% endfor %}
        </div>
      {% endif %}
    {% endwith %}

    {{ content|safe }}
  </main>

  <footer class="py-8 text-center text-xs text-slate-400">© {{ year }} — {{ app_title }}</footer>
</body> 
</html>
"""

HOME_HTML = """
<div class="grid md:grid-cols-2 gap-8 items-center">
  <div>
    <h1 class="text-2xl font-semibold mb-2">Transparant overzicht voor makelaars</h1>
    <p class="text-slate-600 mb-4">Een transparant dashboard voor makelaars met 24/7 inzicht in lopende renderpakketten,
  het verbruik per project en de volledige verbruikshistorie in het archief.</p>
    {% if not user %}
      <a href="{{ url_for('login') }}" class="inline-block px-4 py-2 rounded-xl bg-slate-900 text-white">Inloggen</a>
    {% else %}
      <a href="{{ url_for('dashboard') }}" class="inline-block px-4 py-2 rounded-xl bg-slate-900 text-white">Naar dashboard</a>
    {% endif %}
  </div>
  <div class="bg-white border rounded-2xl p-4">
    <div class="grid grid-cols-3 gap-4 text-center">
      <div class="p-4 rounded-xl bg-slate-50">
        <div class="text-3xl font-bold">12</div>
        <div class="text-xs text-slate-500">Voorbeeld pakket</div>
      </div>
      <div class="p-4 rounded-xl bg-slate-50">
        <div class="text-3xl font-bold">7</div>
        <div class="text-xs text-slate-500">Resterend</div>
      </div>
      <div class="p-4 rounded-xl bg-slate-50">
        <div class="text-3xl font-bold">5</div>
        <div class="text-xs text-slate-500">Verbruikt</div>
      </div>
    </div>
  </div>
</div>
"""

LOGIN_HTML = """
<form method="post" class="max-w-sm mx-auto bg-white p-6 rounded-2xl border">
  <h2 class="text-xl font-semibold mb-4">Inloggen</h2>
  <label class="block text-sm mb-1">Gebruikersnaam</label>
  <input class="w-full border rounded-lg px-3 py-2 mb-3" name="username" required>
  <label class="block text-sm mb-1">Wachtwoord</label>
  <input type="password" class="w-full border rounded-lg px-3 py-2 mb-4" name="password" required>
  <button class="w-full bg-slate-900 text-white rounded-lg py-2">Inloggen</button>
</form>
"""

ADMIN_DASH_HTML = """
<div class="grid md:grid-cols-3 gap-4">
  <div class="bg-white p-4 rounded-2xl border">
    <div class="text-sm text-slate-500">Klanten</div>
    <div class="text-3xl font-bold">{{ totals['clients'] }}</div>
  </div>
  <div class="bg-white p-4 rounded-2xl border">
    <div class="text-sm text-slate-500">Actieve pakketten</div>
    <div class="text-3xl font-bold">{{ totals['active_packages'] }}</div>
  </div>
  <div class="bg-white p-4 rounded-2xl border">
    <div class="text-sm text-slate-500">Projecten</div>
    <div class="text-3xl font-bold">{{ totals['projects_cnt'] }}</div>
  </div>
</div>

<div class="mt-8 bg-white p-4 rounded-2xl border">
  <h3 class="font-semibold mb-3">Recente boekingen</h3>
  <div class="overflow-x-auto">
    <table class="min-w-full text-sm">
      <thead class="text-left text-slate-500">
        <tr><th class="py-2">Klant</th><th>Project</th><th>Pakket</th><th>Mutatie</th><th>Notitie</th><th>Datum</th></tr>
      </thead>
      <tbody>
      {% for r in recent %}
        <tr class="border-t">
          <td class="py-2">{{ r['client'] or '-' }}</td>
          <td>{{ r['project'] or '-' }}</td>
          <td>{{ r['package_name'] or '-' }}</td>
          <td class="font-mono">{{ r['delta'] }}</td>
          <td>{{ r['note'] or '' }}</td>
          <td>{{ fmt(r['created_at']) }}</td>
        </tr>
      {% else %}
        <tr><td colspan="6" class="py-4 text-slate-400">Geen boekingen.</td></tr>
      {% endfor %}
      </tbody>
    </table>
  </div>
</div>
"""

CLIENT_DASH_HTML = """
{% set has_pkg = package is not none %}

<!-- Bovenste rij: 2/3 Huidig pakket + 1/3 Resterend -->
<div class="grid md:grid-cols-3 gap-4">
  <!-- Huidig pakket (2 kolommen) -->
  <div class="md:col-span-2 bg-white p-8 rounded-2xl border flex items-center justify-center text-center">
    <div>
      <div class="text-lg font-semibold mb-2">Huidig pakket</div>
      <div class="text-4xl font-bold tracking-tight">
        {{ package['package_name'] if has_pkg else 'Leeg' }}
      </div>
    </div>
  </div>

  <!-- Resterend (1 kolom) -->
  <div class="bg-white p-8 rounded-2xl border flex items-center justify-center text-center">
    <div>
      <div class="text-lg font-semibold mb-2">Resterend</div>
      <div class="text-4xl font-bold tracking-tight">{{ remaining if has_pkg else 0 }}</div>
    </div>
  </div>
</div>

<!-- Verbruik geschiedenis huidig pakket -->
<div class="mt-8 bg-white p-5 rounded-2xl border">
  <h3 class="font-semibold text-xl mb-3">Verbruik geschiedenis huidig pakket</h3>
  <div class="overflow-x-auto">
    <table class="min-w-full text-base">
  <thead class="text-left text-slate-600 font-semibold">
    <tr>
      <th class="py-2">Ref nr</th>
      <th>Project</th>
      <th>Renders</th>
      <th>Notitie</th>
      <th>Datum</th>
    </tr>
  </thead>
  <tbody>
  {% for l in usage_active %}
    <tr class="border-t">
      <td class="py-2">{{ l['project_ref'] or '-' }}</td>
      <td>{{ l['project_title'] or '-' }}</td>
      <td class="font-mono">{{ (l['delta'] * -1) if l['delta'] < 0 else l['delta'] }}</td>
      <td>{{ l['note'] or '' }}</td>
      <td>{{ fmt(l['created_at']) }}</td>
    </tr>
  {% else %}
    <tr><td colspan="5" class="py-4 text-slate-400">Geen verbruik voor het huidige pakket.</td></tr>
  {% endfor %}
  </tbody>
</table>
  </div>
</div>

<!-- Archief -->
<div class="mt-8 bg-white p-5 rounded-2xl border">
  <h3 class="text-base font-semibold mb-3">Archief</h3>
  <div class="overflow-x-auto">
    <table class="min-w-full text-sm">
      <thead class="text-left text-slate-500">
        <tr>
          <th class="py-2">Pakket</th>
          <th>Totaal</th>
          <th>Verbruikt</th>
          <th>Ref nr</th>
          <th>Project</th>
          <th>Datum</th>
          <th>Gearchiveerd</th>
        </tr>
      </thead>
      <tbody>
      {% for r in archives_usage %}
        <tr class="border-t">
          <td class="py-2">{{ r['package_name'] or 'Geen' }}</td>
          <td>{{ r['total_credits'] if r['total_credits'] is not none else '–' }}</td>
          <td class="font-mono">{{ (r['delta'] * -1) if r['delta'] < 0 else r['delta'] }}</td>
          <td>{{ r['project_ref'] or '-' }}</td>
          <td>{{ r['project_title'] or '-' }}</td>
          <td>{{ fmt(r['created_at']) }}</td>
          <td>{{ fmt(r['archived_at']) }}</td>
        </tr>
      {% else %}
        <tr><td colspan="7" class="py-4 text-slate-400">Geen archiefitems.</td></tr>
      {% endfor %}
      </tbody>
    </table>
  </div>
</div>
"""

ADMIN_CLIENTS_HTML = """
<div class="flex items-start gap-6 flex-col md:flex-row">
  <div class="md:w-2/3 w-full bg-white p-4 rounded-2xl border">
    <h3 class="font-semibold mb-3">Klanten</h3>
    <div class="overflow-x-auto">
      <table class="min-w-full text-sm">
        <thead class="text-left text-slate-500">
          <tr><th class="py-2">Naam</th><th>Gebruikersnaam</th><th>Acties</th></tr>
        </thead>
        <tbody>
        {% for c in clients %}
          <tr class="border-t">
            <td class="py-2">{{ c['display_name'] }}</td>
            <td>{{ c['username'] }}</td>
            <td class="space-x-2">
              <form method="post" action="{{ url_for('admin_clients_resetpw', client_id=c['id']) }}" class="inline-flex items-center gap-2">
                <input name="new_password" class="border rounded px-2 py-1 text-sm" placeholder="Nieuw wachtwoord" required>
                <button class="px-2 py-1 bg-slate-900 text-white rounded text-sm">Reset</button>
              </form>
              <form method="post" action="{{ url_for('admin_clients_delete', client_id=c['id']) }}" class="inline" onsubmit="return confirm('Weet je zeker dat je deze klant wilt verwijderen? Dit verwijdert ook gerelateerde data.');">
                <button class="px-2 py-1 bg-rose-600 text-white rounded text-sm">Verwijder</button>
              </form>
            </td>
          </tr>
        {% else %}
          <tr><td colspan="3" class="py-4 text-slate-400">Nog geen klanten.</td></tr>
        {% endfor %}
        </tbody>
      </table>
    </div>
  </div>
  <div class="md:w-1/3 w-full bg-white p-4 rounded-2xl border">
    <h3 class="font-semibold mb-3">Nieuwe klant</h3>
    <form method="post" action="{{ url_for('admin_clients_create') }}" class="space-y-2">
      <div>
        <label class="block text-sm mb-1">Weergavenaam</label>
        <input name="display_name" class="w-full border rounded px-3 py-2" placeholder="Steate Makelaars">
      </div>
      <div>
        <label class="block text-sm mb-1">Gebruikersnaam</label>
        <input name="username" class="w-full border rounded px-3 py-2" required>
      </div>
      <div>
        <label class="block text-sm mb-1">Wachtwoord</label>
        <input name="password" type="password" class="w-full border rounded px-3 py-2" required>
      </div>
      <button class="w-full bg-slate-900 text-white rounded py-2">Aanmaken</button>
    </form>
  </div>
</div>
"""

ADMIN_PACKAGES_HTML = """
<div class="flex items-start gap-6 flex-col md:flex-row">
  <div class="md:w-2/3 w-full bg-white p-4 rounded-2xl border">
    <h3 class="font-semibold mb-3">Pakketten</h3>
    <div class="overflow-x-auto">
      <table class="min-w-full text-sm">
        <thead class="text-left text-slate-500">
          <tr><th class="py-2">Klant</th><th>Pakket</th><th>Totaal</th><th>Verbruikt</th><th>Status</th><th>Acties</th></tr>
        </thead>
        <tbody>
        {% for r in rows %}
          <tr class="border-t">
            <td class="py-2">{{ r['client_name'] }}</td>
            <td>{{ r['package_name'] }}</td>
            <td>{{ r['total_credits'] }}</td>
            <td>{{ r['consumed_credits'] }}</td>
            <td>{{ r['status'] }}</td>
            <td class="space-x-2">
              <form method="post"
                    action="{{ url_for('admin_packages_delete', pid=r['id']) }}"
                    class="inline"
                    onsubmit="return confirm('Pakket verwijderen? Alleen mogelijk als er geen verbruik aan hangt.');">
                <button class="px-2 py-1 bg-rose-600 text-white rounded text-sm">Verwijder</button>
            </form>
            </td>
          </tr>
        {% else %}
          <tr><td colspan="6" class="py-4 text-slate-400">Nog geen pakketten.</td></tr>
        {% endfor %}
        </tbody>
      </table>
    </div>
    <p class="text-xs text-slate-500 mt-3">* Pakketten worden <strong>automatisch gearchiveerd</strong> zodra het totaal is verbruikt.</p>
  </div>
  <div class="md:w-1/3 w-full bg-white p-4 rounded-2xl border">
    <h3 class="font-semibold mb-3">Nieuw pakket</h3>
    <form method="post" action="{{ url_for('admin_packages_create') }}" class="space-y-2">
      <div>
        <label class="block text-sm mb-1">Klant</label>
        <select name="client_id" class="w-full border rounded px-3 py-2" required>
            <option value="" selected disabled>— Kies klant —</option>
            {% for c in clients %}
                <option value="{{ c['id'] }}">{{ c['display_name'] }}</option>
            {% endfor %}
        </select>
      </div>
      <div>
        <label class="block text-sm mb-1">Pakketnaam (optioneel)</label>
        <input name="package_name" class="w-full border rounded px-3 py-2" placeholder="Bijv. 12 basis renders Q4">
      </div>
      <div>
        <label class="block text-sm mb-1">Totaal credits</label>
        <input type="number" name="total_credits" class="w-full border rounded px-3 py-2" min="1" required>
      </div>
      <button class="w-full bg-slate-900 text-white rounded py-2">Aanmaken</button>
    </form>
  </div>
</div>
"""

ADMIN_PROJECTS_HTML = """
<div class="flex items-start gap-6 flex-col md:flex-row">
  <div class="md:w-2/3 w-full bg-white p-4 rounded-2xl border">
    <h3 class="font-semibold mb-3">Projecten</h3>
    <div class="overflow-x-auto">
      <table class="min-w-full text-sm">
        <thead class="text-left text-slate-500">
          <tr><th class="py-2">Klant</th><th>Titel</th><th>Ref</th><th>Aangemaakt</th><th>Acties</th></tr>
        </thead>
        <tbody>
        {% for r in rows %}
          <tr class="border-t">
            <td class="py-2">{{ r['client_name'] }}</td>
            <td>{{ r['title'] }}</td>
            <td>{{ r['external_ref'] or '-' }}</td>
            <td>{{ fmt(r['created_at']) }}</td>
            <td>
              <form method="post" action="{{ url_for('admin_projects_delete', pid=r['id']) }}" onsubmit="return confirm('Project verwijderen?');">
                <button class="px-2 py-1 bg-rose-600 text-white rounded text-sm">Verwijder</button>
              </form>
            </td>
          </tr>
        {% else %}
          <tr><td colspan="5" class="py-4 text-slate-400">Nog geen projecten.</td></tr>
        {% endfor %}
        </tbody>
      </table>
    </div>
  </div>
  <div class="md:w-1/3 w-full bg-white p-4 rounded-2xl border">
    <h3 class="font-semibold mb-3">Nieuw project</h3>
    <form method="post" action="{{ url_for('admin_projects_create') }}" class="space-y-2">
      <div>
        <label class="block text-sm mb-1">Klant</label>
        <select name="client_id" class="w-full border rounded px-3 py-2" required>
            <option value="" selected disabled>— Kies klant —</option>
            {% for c in clients %}
                <option value="{{ c['id'] }}">{{ c['display_name'] }}</option>
            {% endfor %}
        </select>
      </div>
      <div>
        <label class="block text-sm mb-1">Titel</label>
        <input name="title" class="w-full border rounded px-3 py-2" placeholder="Bijv. Zomerstraat 8 in Lith" required>
      </div>
      <div>
        <label class="block text-sm mb-1">Externe referentie (optioneel)</label>
        <input name="external_ref" class="w-full border rounded px-3 py-2" placeholder="Bijv. intern projectnummer">
      </div>
      <button class="w-full bg-slate-900 text-white rounded py-2">Aanmaken</button>
    </form>
  </div>
</div>
"""

ADMIN_USAGE_HTML = """
<div class="flex flex-col gap-6">

  <!-- 1) Klant kiezen (GET) -->
  <form method="get" action="{{ url_for('admin_usage') }}" class="bg-white p-4 rounded-2xl border">
    <h3 class="font-semibold mb-3">Klant selecteren</h3>
    <div class="flex items-center gap-3">
      <label class="text-sm text-slate-500">Klant</label>
      <select name="client_id"
              class="border rounded px-3 py-2"
              onchange="this.form.submit()">
        <option value="">— kies een klant —</option>
        {% for c in clients %}
          <option value="{{ c['id'] }}" {% if selected_id and c['id'] == selected_id %}selected{% endif %}>
            {{ c['display_name'] }}
          </option>
        {% endfor %}
      </select>
    </div>
    <p class="text-xs text-slate-400 mt-2">De project- en pakketlijsten worden gefilterd op de gekozen klant.</p>
  </form>

  <!-- 2) Boeking (POST) -->
  <form method="post" action="{{ url_for('admin_usage_book') }}" class="bg-white p-4 rounded-2xl border">
    <h3 class="font-semibold mb-3">Renderverbruik boeken</h3>

    {% if not selected_id %}
      <p class="text-slate-500 text-sm">Kies hierboven eerst een klant.</p>
    {% else %}
      <!-- Belangrijk: client_id meegeven -->
      <input type="hidden" name="client_id" value="{{ selected_id }}"/>

      <div class="grid md:grid-cols-2 gap-4">
        <!-- Project (optioneel) -->
        <div>
          <label class="block text-sm mb-1">Project (optioneel)</label>
          <select name="project_id" class="w-full border rounded px-3 py-2">
            <option value="">— geen project (alleen notitie) —</option>
            {% for p in projects %}
              <option value="{{ p['id'] }}">{{ p['title'] }}</option>
            {% endfor %}
          </select>
          <p class="text-xs text-slate-400 mt-1">Alleen projecten van deze klant worden getoond.</p>
        </div>

        <!-- Pakket -->
        <div>
          <label class="block text-sm mb-1">Pakket</label>
          <select name="package_id" class="w-full border rounded px-3 py-2" required>
            <option value="auto">Actief pakket automatisch kiezen</option>
            <option value="none">Los project (geen pakket, direct naar archief)</option>
            {% for pk in packages %}
              <option value="{{ pk['id'] }}">
                {{ pk['package_name'] }} {% if pk['status'] %} ({{ pk['status'] }}){% endif %}
              </option>
            {% endfor %}
          </select>
          <p class="text-xs text-slate-400 mt-1">Alle pakketten van deze klant. Kies ‘auto’ om het actieve pakket te laten bepalen.</p>
        </div>

        <!-- Aantal renders -->
        <div>
          <label class="block text-sm mb-1">Aantal renders</label>
          <input type="number" name="count" min="1" value="1" class="w-full border rounded px-3 py-2" required>
        </div>

        <!-- Datum/tijd (optioneel) -->
        <div>
          <label class="block text-sm mb-1">Datum/tijd (optioneel ISO)</label>
          <input type="text" name="created_at" placeholder="2025-10-03T10:30:00"
                 class="w-full border rounded px-3 py-2">
        </div>

        <!-- Notitie -->
        <div class="md:col-span-2">
          <label class="block text-sm mb-1">Notitie</label>
          <textarea name="note" rows="2" class="w-full border rounded px-3 py-2"
                    placeholder="Korte toelichting"></textarea>
        </div>
      </div>

      <div class="mt-4">
        <button class="px-4 py-2 bg-slate-900 text-white rounded">Boeking opslaan</button>
      </div>
    {% endif %}
  </form>

  <!-- 3) Recente boekingen -->
  <div class="bg-white p-4 rounded-2xl border">
    <h3 class="font-semibold mb-3">Laatste boekingen</h3>

    {% if not selected_id %}
      <p class="text-slate-500 text-sm">Kies een klant om de recente boekingen van die klant te zien.</p>
    {% else %}
      <div class="overflow-x-auto">
        <table class="min-w-full text-sm">
          <thead class="text-left text-slate-500">
            <tr>
              <th class="py-2">Project</th>
              <th>Pakket</th>
              <th>Mutatie</th>
              <th>Notitie</th>
              <th>Datum</th>
            </tr>
          </thead>
          <tbody>
          {% for r in logs %}
            <tr class="border-t">
              <td class="py-2">{{ r['project_title'] or '-' }}</td>
              <td>{{ r['package_name'] or '-' }}</td>
              <td class="font-mono">{{ r['delta'] }}</td>
              <td>{{ r['note'] or '' }}</td>
              <td>{{ fmt(r['created_at']) }}</td>
            </tr>
          {% else %}
            <tr><td colspan="5" class="py-3 text-slate-400">Geen boekingen voor deze klant.</td></tr>
          {% endfor %}
          </tbody>
        </table>
      </div>
    {% endif %}
  </div>
</div>
"""

ADMIN_SETTINGS_HTML = """
<div class="max-w-md bg-white p-4 rounded-2xl border">
  <h3 class="font-semibold mb-3">Admin instellingen</h3>
  <form method="post" action="{{ url_for('admin_settings_password') }}" class="space-y-2">
    <div>
      <label class="block text-sm mb-1">Nieuw admin-wachtwoord</label>
      <input name="new_password" type="password" class="w-full border rounded px-3 py-2" required>
    </div>
    <button class="w-full bg-slate-900 text-white rounded py-2">Opslaan</button>
  </form>
</div>
"""

# ---------- Template context ----------

def ctx_base(title: str, content: str):
    return dict(
        title=title,
        content=content,
        app_title=APP_TITLE,
        tw=TAILWIND,
        year=datetime.now().year,
        user=current_user(),
        url_for=url_for,
        fmt=fmt_dt
    )

# ---------- Run ----------
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=True)
    