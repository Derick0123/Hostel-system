"""Ideal Platinum Hostel Management System (offline-first Flask + SQLite).

Run:  python app.py      then open http://127.0.0.1:5000
"""
import csv
import io
import os
import secrets
import shutil
import sqlite3
from datetime import date, datetime
from functools import wraps

from flask import (Flask, Response, abort, flash, g, redirect, render_template,
                   request, send_file, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

import db as dbm

app = Flask(__name__)


def _secret_key():
    """Env var wins; otherwise generate once and keep it in the data folder."""
    if os.environ.get("HOSTEL_SECRET"):
        return os.environ["HOSTEL_SECRET"]
    os.makedirs(dbm.DATA_DIR, exist_ok=True)
    p = os.path.join(dbm.DATA_DIR, "secret.key")
    if not os.path.exists(p):
        with open(p, "w") as fh:
            fh.write(secrets.token_hex(32))
    return open(p).read().strip()


IS_ONLINE = bool(os.environ.get("PORT") or os.environ.get("RAILWAY_ENVIRONMENT"))
app.config["SECRET_KEY"] = _secret_key()
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=bool(os.environ.get("RAILWAY_ENVIRONMENT")))
if IS_ONLINE:  # behind Railway's HTTPS proxy
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024 * 1024

PAY_METHODS = ["Cash", "MTN Mobile Money", "Airtel Money", "Bank Deposit"]
REF_REQUIRED = {"MTN Mobile Money", "Airtel Money", "Bank Deposit"}


# ----------------------------------------------------------------- helpers
def get_db():
    if "db" not in g:
        g.db = dbm.connect()
    return g.db


@app.teardown_appcontext
def close_db(_):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def q(sql, args=(), one=False):
    cur = get_db().execute(sql, args)
    rows = cur.fetchall()
    return (rows[0] if rows else None) if one else rows


def setting(key, default=""):
    row = q("SELECT value FROM settings WHERE key=?", (key,), one=True)
    return row["value"] if row else default


def log(action, table, record_id="", details=""):
    """Audit log + sync queue (FR12, FR13)."""
    conn = get_db()
    user = session.get("username", "system")
    conn.execute("INSERT INTO audit_log (username,action,table_name,record_id,details) VALUES (?,?,?,?,?)",
                 (user, action, table, str(record_id), details))
    conn.execute("INSERT INTO sync_queue (table_name,record_id,action) VALUES (?,?,?)",
                 (table, str(record_id), action))


def money(v):
    return f"{setting('currency', 'UGX')} {float(v or 0):,.0f}"


app.jinja_env.filters["money"] = money


@app.context_processor
def inject():
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    return dict(
        hostel_name=setting("hostel_name", "Hostel"),
        semester=setting("semester"),
        current_user=session.get("username"),
        role=session.get("role"),
        csrf_token=session["csrf"],
        today=date.today().isoformat(),
        PAY_METHODS=PAY_METHODS,
    )


@app.before_request
def csrf_protect():
    if request.method == "POST":
        if request.form.get("_csrf") != session.get("csrf"):
            abort(400, "Invalid or missing form token. Go back, refresh the page and try again.")


def login_required(*roles):
    def deco(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            if "uid" not in session:
                return redirect(url_for("login", next=request.path))
            if roles and session.get("role") not in roles:
                flash("You do not have permission to open that page.", "danger")
                return redirect(url_for("home"))
            return fn(*a, **kw)
        return wrapper
    return deco


STAFF = ("admin", "warden", "cashier")
FRONT = ("admin", "warden")
MONEY = ("admin", "cashier")


def balance_of(resident_id):
    charged = q("SELECT COALESCE(SUM(amount),0) s FROM charges WHERE resident_id=?", (resident_id,), one=True)["s"]
    paid = q("SELECT COALESCE(SUM(amount),0) s FROM payments WHERE resident_id=?", (resident_id,), one=True)["s"]
    return charged, paid, charged - paid


def pay_status(charged, paid):
    if charged <= 0:
        return "No charge"
    if paid >= charged:
        return "Paid"
    if paid > 0:
        return "Partly paid"
    return "Outstanding"


RESIDENT_FINANCE_SQL = """
SELECT r.*, COALESCE(c.s,0) AS charged, COALESCE(p.s,0) AS paid,
       COALESCE(c.s,0)-COALESCE(p.s,0) AS balance,
       rm.room_no, b.bed_no, b.id AS bed_id, a.id AS alloc_id
FROM residents r
LEFT JOIN (SELECT resident_id, SUM(amount) s FROM charges GROUP BY resident_id) c ON c.resident_id=r.id
LEFT JOIN (SELECT resident_id, SUM(amount) s FROM payments GROUP BY resident_id) p ON p.resident_id=r.id
LEFT JOIN allocations a ON a.resident_id=r.id AND a.active=1
LEFT JOIN beds b ON b.id=a.bed_id
LEFT JOIN rooms rm ON rm.id=b.room_id
"""


def next_receipt_no():
    year = date.today().year
    row = q("SELECT receipt_no FROM payments WHERE receipt_no LIKE ? ORDER BY id DESC LIMIT 1",
            (f"RCP-{year}-%",), one=True)
    n = int(row["receipt_no"].rsplit("-", 1)[1]) + 1 if row else 1
    return f"RCP-{year}-{n:05d}"


def next_reg_no():
    year = date.today().year
    n = q("SELECT COUNT(*) c FROM residents", one=True)["c"] + 1
    while q("SELECT 1 FROM residents WHERE reg_no=?", (f"IPH/{year}/{n:04d}",), one=True):
        n += 1
    return f"IPH/{year}/{n:04d}"


def create_resident_account(resident_id, reg_no, full_name):
    """Portal login: username = reg no, random initial password (shown once to staff)."""
    pwd = "".join(secrets.choice("23456789") for _ in range(6))
    uname = reg_no
    cur = get_db().execute(
        "INSERT INTO users (username,password_hash,full_name,role) VALUES (?,?,?,'resident')",
        (uname, generate_password_hash(pwd), full_name))
    get_db().execute("UPDATE residents SET user_id=? WHERE id=?", (cur.lastrowid, resident_id))
    return uname, pwd


def do_allocate(resident_id, bed_id, add_charge=True):
    """Allocate with all rule checks (FR5). Returns (ok, message)."""
    conn = get_db()
    res = q("SELECT * FROM residents WHERE id=?", (resident_id,), one=True)
    bed = q("""SELECT b.*, r.gender_type, r.charge, r.room_no FROM beds b
               JOIN rooms r ON r.id=b.room_id WHERE b.id=?""", (bed_id,), one=True)
    if not res or not bed:
        return False, "Resident or bed not found."
    if res["status"] != "active":
        return False, "This resident has vacated and cannot be allocated a bed."
    if q("SELECT 1 FROM allocations WHERE resident_id=? AND active=1", (resident_id,), one=True):
        return False, "Resident already has a bed. Use Transfer instead."
    if bed["status"] == "maintenance":
        return False, f"Bed {bed['room_no']}-{bed['bed_no']} is under maintenance."
    if q("SELECT 1 FROM allocations WHERE bed_id=? AND active=1", (bed_id,), one=True) or bed["status"] == "occupied":
        return False, f"Bed {bed['room_no']}-{bed['bed_no']} is already occupied."
    if bed["gender_type"] != "Mixed" and bed["gender_type"] != res["gender"]:
        return False, f"Room {bed['room_no']} is for {bed['gender_type']} residents only."
    try:
        conn.execute("INSERT INTO allocations (resident_id,bed_id,start_date) VALUES (?,?,?)",
                     (resident_id, bed_id, date.today().isoformat()))
    except sqlite3.IntegrityError:
        return False, "Allocation blocked: bed or resident already has an active allocation."
    conn.execute("UPDATE beds SET status='occupied' WHERE id=?", (bed_id,))
    if add_charge and bed["charge"] > 0:
        conn.execute("INSERT INTO charges (resident_id,description,semester,amount) VALUES (?,?,?,?)",
                     (resident_id, f"Accommodation {bed['room_no']}", setting("semester"), bed["charge"]))
    log("ALLOCATE", "allocations", resident_id, f"{res['reg_no']} -> {bed['room_no']}-{bed['bed_no']}")
    return True, f"{res['full_name']} allocated to {bed['room_no']}-{bed['bed_no']}."


def end_allocation(resident_id, note=""):
    conn = get_db()
    a = q("SELECT * FROM allocations WHERE resident_id=? AND active=1", (resident_id,), one=True)
    if not a:
        return None
    conn.execute("UPDATE allocations SET active=0,end_date=?,note=? WHERE id=?",
                 (date.today().isoformat(), note, a["id"]))
    conn.execute("UPDATE beds SET status='available' WHERE id=?", (a["bed_id"],))
    return a


# -------------------------------------------------------------------- auth
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        u = q("SELECT * FROM users WHERE username=? AND active=1", (request.form["username"].strip(),), one=True)
        if u and check_password_hash(u["password_hash"], request.form["password"]):
            session.clear()
            session.update(uid=u["id"], username=u["username"], role=u["role"], full_name=u["full_name"],
                           csrf=secrets.token_hex(16))
            log("LOGIN", "users", u["id"], "login ok")
            get_db().commit()
            return redirect(request.args.get("next") or url_for("home"))
        get_db().execute("INSERT INTO audit_log (username,action,table_name,details) VALUES (?,?,?,?)",
                         (request.form["username"][:50], "LOGIN_FAILED", "users", "bad credentials"))
        get_db().commit()
        flash("Wrong username or password.", "danger")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("portal"))


@app.route("/")
def home():
    if "uid" not in session:
        return redirect(url_for("portal"))
    if session["role"] == "resident":
        return redirect(url_for("portal_me"))
    return redirect(url_for("dashboard"))


@app.route("/password", methods=["GET", "POST"])
@login_required()
def change_password():
    if request.method == "POST":
        u = q("SELECT * FROM users WHERE id=?", (session["uid"],), one=True)
        new = request.form["new"]
        if not check_password_hash(u["password_hash"], request.form["old"]):
            flash("Current password is wrong.", "danger")
        elif len(new) < 6 or new != request.form["confirm"]:
            flash("New password must be 6+ characters and match the confirmation.", "danger")
        else:
            get_db().execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(new), u["id"]))
            log("PASSWORD_CHANGE", "users", u["id"])
            get_db().commit()
            flash("Password changed.", "success")
            return redirect(url_for("home"))
    return render_template("password.html")


# --------------------------------------------------------------- dashboard
@app.route("/dashboard")
@login_required(*STAFF)
def dashboard():
    beds_total = q("SELECT COUNT(*) c FROM beds", one=True)["c"]
    occupied = q("SELECT COUNT(*) c FROM beds WHERE status='occupied'", one=True)["c"]
    maint = q("SELECT COUNT(*) c FROM beds WHERE status='maintenance'", one=True)["c"]
    charged = q("SELECT COALESCE(SUM(amount),0) s FROM charges", one=True)["s"]
    paid = q("SELECT COALESCE(SUM(amount),0) s FROM payments", one=True)["s"]
    stats = dict(
        residents=q("SELECT COUNT(*) c FROM residents WHERE status='active'", one=True)["c"],
        beds_total=beds_total, occupied=occupied, available=beds_total - occupied - maint,
        occupancy=round(occupied * 100 / beds_total) if beds_total else 0,
        charged=charged, paid=paid, arrears=charged - paid,
        open_maint=q("SELECT COUNT(*) c FROM maintenance WHERE status!='Resolved'", one=True)["c"],
        pending_bookings=q("SELECT COUNT(*) c FROM booking_requests WHERE status='Pending'", one=True)["c"],
        visitors_in=q("SELECT COUNT(*) c FROM visitors WHERE time_out IS NULL", one=True)["c"],
        unsynced=q("SELECT COUNT(*) c FROM sync_queue WHERE synced_at IS NULL", one=True)["c"],
    )
    recent_pay = q("""SELECT p.*, r.full_name FROM payments p JOIN residents r ON r.id=p.resident_id
                      ORDER BY p.id DESC LIMIT 6""")
    notices = q("SELECT * FROM notices ORDER BY id DESC LIMIT 3")
    by_room = q("""SELECT r.room_no, COUNT(b.id) total, SUM(b.status='occupied') occ
                   FROM rooms r JOIN beds b ON b.room_id=r.id GROUP BY r.id ORDER BY r.room_no""")
    return render_template("dashboard.html", s=stats, recent_pay=recent_pay, notices=notices, by_room=by_room)


# --------------------------------------------------------------- residents
def validate_resident(f, editing_id=None):
    errs = []
    for k, label in [("full_name", "Full name"), ("phone", "Phone"), ("next_of_kin", "Next of kin"),
                     ("nok_phone", "Next of kin phone"), ("check_in_date", "Check-in date")]:
        if not f.get(k, "").strip():
            errs.append(f"{label} is required.")
    if f.get("gender") not in ("Female", "Male"):
        errs.append("Choose a gender.")
    phone = "".join(ch for ch in f.get("phone", "") if ch.isdigit())
    if f.get("phone", "").strip() and not (9 <= len(phone) <= 13):
        errs.append("Phone number looks invalid.")
    # duplicate warning (FR2)
    dup = None
    if f.get("national_id", "").strip():
        dup = q("SELECT * FROM residents WHERE national_id=? AND id IS NOT ?", (f["national_id"].strip(), editing_id), one=True)
    if not dup and f.get("student_no", "").strip():
        dup = q("SELECT * FROM residents WHERE student_no=? AND id IS NOT ?", (f["student_no"].strip(), editing_id), one=True)
    if not dup and f.get("phone", "").strip():
        dup = q("SELECT * FROM residents WHERE phone=? AND full_name=? AND id IS NOT ?",
                (f["phone"].strip(), f["full_name"].strip(), editing_id), one=True)
    return errs, dup


@app.route("/residents")
@login_required(*STAFF)
def residents():
    term = request.args.get("q", "").strip()
    status = request.args.get("status", "active")
    sql = RESIDENT_FINANCE_SQL + " WHERE 1=1"
    args = []
    if status in ("active", "vacated"):
        sql += " AND r.status=?"; args.append(status)
    if term:
        like = f"%{term}%"
        sql += " AND (r.full_name LIKE ? OR r.reg_no LIKE ? OR r.student_no LIKE ? OR r.phone LIKE ? OR rm.room_no LIKE ?)"
        args += [like] * 5
    rows = q(sql + " ORDER BY r.full_name", args)
    return render_template("residents.html", rows=rows, term=term, status=status, pay_status=pay_status)


@app.route("/residents/new", methods=["GET", "POST"])
@login_required(*FRONT)
def resident_new():
    f = request.form if request.method == "POST" else {}
    dup = None
    if request.method == "POST":
        errs, dup = validate_resident(f)
        if dup and not f.get("confirm_dup"):
            errs.append(f"Possible duplicate: {dup['full_name']} ({dup['reg_no']}) matches. Tick the box to save anyway.")
        if errs:
            for e in errs:
                flash(e, "danger")
        else:
            reg = next_reg_no()
            cur = get_db().execute(
                """INSERT INTO residents (reg_no,full_name,gender,national_id,student_no,phone,email,institution,
                   next_of_kin,nok_phone,check_in_date) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (reg, f["full_name"].strip(), f["gender"], f.get("national_id", "").strip(), f.get("student_no", "").strip(),
                 f["phone"].strip(), f.get("email", "").strip(), f.get("institution", "").strip(),
                 f["next_of_kin"].strip(), f["nok_phone"].strip(), f["check_in_date"]))
            rid = cur.lastrowid
            log("INSERT", "residents", rid, f"{reg} {f['full_name']}")
            uname, pwd = create_resident_account(rid, reg, f["full_name"].strip())
            get_db().commit()
            flash(f"Resident registered as {reg}. Portal login: username {uname}, password {pwd} (shown once).", "success")
            return redirect(url_for("resident_view", rid=rid))
    return render_template("resident_form.html", r=f, editing=False, dup=dup)


@app.route("/residents/<int:rid>/edit", methods=["GET", "POST"])
@login_required(*FRONT)
def resident_edit(rid):
    r = q("SELECT * FROM residents WHERE id=?", (rid,), one=True) or abort(404)
    if request.method == "POST":
        f = request.form
        errs, dup = validate_resident(f, rid)
        if dup and not f.get("confirm_dup"):
            errs.append(f"Possible duplicate: {dup['full_name']} ({dup['reg_no']}). Tick the box to save anyway.")
        if errs:
            for e in errs:
                flash(e, "danger")
            r = dict(r) | dict(f)
        else:
            get_db().execute(
                """UPDATE residents SET full_name=?,gender=?,national_id=?,student_no=?,phone=?,email=?,institution=?,
                   next_of_kin=?,nok_phone=?,check_in_date=? WHERE id=?""",
                (f["full_name"].strip(), f["gender"], f.get("national_id", "").strip(), f.get("student_no", "").strip(),
                 f["phone"].strip(), f.get("email", "").strip(), f.get("institution", "").strip(),
                 f["next_of_kin"].strip(), f["nok_phone"].strip(), f["check_in_date"], rid))
            log("UPDATE", "residents", rid, f["full_name"])
            get_db().commit()
            flash("Resident updated.", "success")
            return redirect(url_for("resident_view", rid=rid))
    return render_template("resident_form.html", r=r, editing=True, dup=None)


@app.route("/residents/<int:rid>")
@login_required(*STAFF)
def resident_view(rid):
    r = q(RESIDENT_FINANCE_SQL + " WHERE r.id=?", (rid,), one=True) or abort(404)
    pays = q("SELECT * FROM payments WHERE resident_id=? ORDER BY id DESC", (rid,))
    charges = q("SELECT * FROM charges WHERE resident_id=? ORDER BY id DESC", (rid,))
    history = q("""SELECT a.*, rm.room_no, b.bed_no FROM allocations a JOIN beds b ON b.id=a.bed_id
                   JOIN rooms rm ON rm.id=b.room_id WHERE a.resident_id=? ORDER BY a.id DESC""", (rid,))
    visitors = q("SELECT * FROM visitors WHERE resident_id=? ORDER BY id DESC LIMIT 10", (rid,))
    return render_template("resident_view.html", r=r, pays=pays, charges=charges, history=history,
                           visitors=visitors, status=pay_status(r["charged"], r["paid"]))


@app.route("/residents/<int:rid>/reset-portal", methods=["POST"])
@login_required(*FRONT)
def resident_reset_portal(rid):
    r = q("SELECT * FROM residents WHERE id=?", (rid,), one=True) or abort(404)
    pwd = "".join(secrets.choice("23456789") for _ in range(6))
    if r["user_id"]:
        get_db().execute("UPDATE users SET password_hash=?, active=1 WHERE id=?", (generate_password_hash(pwd), r["user_id"]))
        uname = q("SELECT username FROM users WHERE id=?", (r["user_id"],), one=True)["username"]
    else:
        uname, pwd = create_resident_account(rid, r["reg_no"], r["full_name"])
    log("RESET_PORTAL", "users", rid)
    get_db().commit()
    flash(f"Portal login for {r['full_name']}: username {uname}, new password {pwd} (shown once).", "success")
    return redirect(url_for("resident_view", rid=rid))


@app.route("/residents/<int:rid>/vacate", methods=["POST"])
@login_required(*FRONT)
def resident_vacate(rid):
    r = q("SELECT * FROM residents WHERE id=?", (rid,), one=True) or abort(404)
    end_allocation(rid, "vacated")
    get_db().execute("UPDATE residents SET status='vacated' WHERE id=?", (rid,))
    if r["user_id"]:
        get_db().execute("UPDATE users SET active=0 WHERE id=?", (r["user_id"],))
    log("VACATE", "residents", rid, r["reg_no"])
    get_db().commit()
    flash(f"{r['full_name']} vacated; bed released.", "success")
    return redirect(url_for("resident_view", rid=rid))


# ------------------------------------------------------------ rooms & beds
@app.route("/rooms")
@login_required(*STAFF)
def rooms():
    rooms_ = q("SELECT * FROM rooms ORDER BY room_no")
    beds = q("""SELECT b.*, res.full_name, res.id AS resident_id FROM beds b
                LEFT JOIN allocations a ON a.bed_id=b.id AND a.active=1
                LEFT JOIN residents res ON res.id=a.resident_id ORDER BY b.bed_no""")
    by_room = {}
    for b in beds:
        by_room.setdefault(b["room_id"], []).append(b)
    return render_template("rooms.html", rooms=rooms_, by_room=by_room)


@app.route("/rooms/new", methods=["GET", "POST"])
@app.route("/rooms/<int:room_id>/edit", methods=["GET", "POST"])
@login_required(*FRONT)
def room_form(room_id=None):
    room = q("SELECT * FROM rooms WHERE id=?", (room_id,), one=True) if room_id else None
    if room_id and not room:
        abort(404)
    if request.method == "POST":
        f = request.form
        try:
            charge = float(f["charge"])
            if charge < 0:
                raise ValueError
            nbeds = int(f.get("beds", 0) or 0)
            if not f["room_no"].strip():
                raise ValueError
        except ValueError:
            flash("Room number, a valid charge and number of beds are required.", "danger")
            return render_template("room_form.html", room=f, editing=bool(room_id))
        try:
            if room_id:
                get_db().execute("UPDATE rooms SET room_no=?,gender_type=?,room_type=?,charge=?,notes=? WHERE id=?",
                                 (f["room_no"].strip(), f["gender_type"], f["room_type"], charge, f.get("notes", ""), room_id))
                log("UPDATE", "rooms", room_id, f["room_no"])
            else:
                if nbeds < 1:
                    flash("A room needs at least one bed.", "danger")
                    return render_template("room_form.html", room=f, editing=False)
                cur = get_db().execute("INSERT INTO rooms (room_no,gender_type,room_type,charge,notes) VALUES (?,?,?,?,?)",
                                       (f["room_no"].strip(), f["gender_type"], f["room_type"], charge, f.get("notes", "")))
                for i in range(1, nbeds + 1):
                    get_db().execute("INSERT INTO beds (room_id,bed_no) VALUES (?,?)", (cur.lastrowid, f"B{i}"))
                log("INSERT", "rooms", cur.lastrowid, f"{f['room_no']} with {nbeds} beds")
            get_db().commit()
        except sqlite3.IntegrityError:
            get_db().rollback()
            flash("That room number already exists.", "danger")
            return render_template("room_form.html", room=f, editing=bool(room_id))
        flash("Room saved.", "success")
        return redirect(url_for("rooms"))
    return render_template("room_form.html", room=room or {}, editing=bool(room_id))


@app.route("/rooms/<int:room_id>/addbed", methods=["POST"])
@login_required(*FRONT)
def bed_add(room_id):
    n = q("SELECT COUNT(*) c FROM beds WHERE room_id=?", (room_id,), one=True)["c"] + 1
    while q("SELECT 1 FROM beds WHERE room_id=? AND bed_no=?", (room_id, f"B{n}"), one=True):
        n += 1
    get_db().execute("INSERT INTO beds (room_id,bed_no) VALUES (?,?)", (room_id, f"B{n}"))
    log("INSERT", "beds", room_id, f"B{n}")
    get_db().commit()
    flash(f"Bed B{n} added.", "success")
    return redirect(url_for("rooms"))


@app.route("/beds/<int:bed_id>/toggle", methods=["POST"])
@login_required(*FRONT)
def bed_toggle(bed_id):
    b = q("SELECT * FROM beds WHERE id=?", (bed_id,), one=True) or abort(404)
    if b["status"] == "occupied":
        flash("Occupied beds cannot be changed. Vacate or transfer the resident first.", "danger")
    else:
        new = "maintenance" if b["status"] == "available" else "available"
        get_db().execute("UPDATE beds SET status=? WHERE id=?", (new, bed_id))
        log("UPDATE", "beds", bed_id, f"status {new}")
        get_db().commit()
        flash(f"Bed marked {new}.", "success")
    return redirect(url_for("rooms"))


@app.route("/beds/<int:bed_id>/delete", methods=["POST"])
@login_required(*FRONT)
def bed_delete(bed_id):
    if q("SELECT 1 FROM allocations WHERE bed_id=?", (bed_id,), one=True):
        flash("This bed has allocation history and cannot be deleted. Mark it as under maintenance instead.", "danger")
    else:
        get_db().execute("DELETE FROM beds WHERE id=?", (bed_id,))
        log("DELETE", "beds", bed_id)
        get_db().commit()
        flash("Bed deleted.", "success")
    return redirect(url_for("rooms"))


# -------------------------------------------------------------- allocation
@app.route("/allocation", methods=["GET", "POST"])
@login_required(*FRONT)
def allocation():
    if request.method == "POST":
        ok, msg = do_allocate(int(request.form["resident_id"]), int(request.form["bed_id"]),
                              add_charge=bool(request.form.get("add_charge")))
        get_db().commit() if ok else get_db().rollback()
        flash(msg, "success" if ok else "danger")
        return redirect(url_for("allocation"))
    unallocated = q("""SELECT * FROM residents WHERE status='active' AND id NOT IN
                       (SELECT resident_id FROM allocations WHERE active=1) ORDER BY full_name""")
    free_beds = q("""SELECT b.id, b.bed_no, r.room_no, r.gender_type, r.room_type, r.charge FROM beds b
                     JOIN rooms r ON r.id=b.room_id WHERE b.status='available' ORDER BY r.room_no, b.bed_no""")
    current = q("""SELECT a.*, res.full_name, res.reg_no, res.gender, rm.room_no, b.bed_no
                   FROM allocations a JOIN residents res ON res.id=a.resident_id
                   JOIN beds b ON b.id=a.bed_id JOIN rooms rm ON rm.id=b.room_id
                   WHERE a.active=1 ORDER BY rm.room_no, b.bed_no""")
    return render_template("allocation.html", unallocated=unallocated, free_beds=free_beds, current=current)


@app.route("/allocation/transfer", methods=["POST"])
@login_required(*FRONT)
def transfer():
    rid = int(request.form["resident_id"])
    new_bed = int(request.form["bed_id"])
    r = q("SELECT * FROM residents WHERE id=?", (rid,), one=True) or abort(404)
    old = q("SELECT * FROM allocations WHERE resident_id=? AND active=1", (rid,), one=True)
    if not old:
        flash("Resident has no current bed to transfer from.", "danger")
        return redirect(url_for("allocation"))
    if old["bed_id"] == new_bed:
        flash("Resident is already in that bed.", "danger")
        return redirect(url_for("allocation"))
    end_allocation(rid, "transferred")
    ok, msg = do_allocate(rid, new_bed, add_charge=False)
    if ok:
        log("TRANSFER", "allocations", rid, r["reg_no"])
        get_db().commit()
    else:
        get_db().rollback()  # restores the original allocation
    flash(("Transfer done. " if ok else "Transfer blocked. ") + msg, "success" if ok else "danger")
    return redirect(url_for("allocation"))


@app.route("/allocation/<int:rid>/release", methods=["POST"])
@login_required(*FRONT)
def release_bed(rid):
    if end_allocation(rid, "released"):
        log("RELEASE", "allocations", rid)
        get_db().commit()
        flash("Bed released.", "success")
    return redirect(url_for("allocation"))


# ---------------------------------------------------------------- payments
@app.route("/payments")
@login_required(*MONEY)
def payments():
    term = request.args.get("q", "").strip()
    sql = """SELECT p.*, r.full_name, r.reg_no FROM payments p JOIN residents r ON r.id=p.resident_id WHERE 1=1"""
    args = []
    if term:
        sql += " AND (r.full_name LIKE ? OR r.reg_no LIKE ? OR p.receipt_no LIKE ? OR p.reference LIKE ?)"
        args = [f"%{term}%"] * 4
    return render_template("payments.html", rows=q(sql + " ORDER BY p.id DESC LIMIT 300", args), term=term)


@app.route("/payments/new", methods=["GET", "POST"])
@login_required(*MONEY)
def payment_new():
    pre = request.args.get("resident_id", type=int)
    if request.method == "POST":
        f = request.form
        try:
            rid = int(f["resident_id"]); amount = float(f["amount"])
        except (ValueError, KeyError):
            flash("Choose a resident and enter a valid amount.", "danger")
            return redirect(url_for("payment_new"))
        res = q("SELECT * FROM residents WHERE id=?", (rid,), one=True)
        method = f.get("method")
        ref = f.get("reference", "").strip()
        if not res or amount <= 0 or method not in PAY_METHODS:
            flash("Enter a valid resident, positive amount and payment method.", "danger")
        elif method in REF_REQUIRED and not ref:
            flash(f"A transaction reference is required for {method}.", "danger")
        elif ref and q("SELECT 1 FROM payments WHERE reference=? AND method=?", (ref, method), one=True):
            flash("That transaction reference was already recorded.", "danger")
        else:
            charged, paid, bal = balance_of(rid)
            if charged <= 0:
                flash("This resident has no charges yet. Allocate a bed or add a charge first.", "danger")
            elif amount > bal and not f.get("allow_over"):
                flash(f"Amount exceeds the outstanding balance of {money(bal)}. Tick 'record as advance' to continue.", "danger")
            else:
                rcp = next_receipt_no()
                cur = get_db().execute(
                    """INSERT INTO payments (resident_id,amount,method,reference,paid_on,receipt_no,received_by)
                       VALUES (?,?,?,?,?,?,?)""",
                    (rid, amount, method, ref, f.get("paid_on") or date.today().isoformat(), rcp, session["full_name"]))
                log("INSERT", "payments", cur.lastrowid, f"{rcp} {amount:,.0f} {res['reg_no']}")
                get_db().commit()
                flash(f"Payment recorded. Receipt {rcp}.", "success")
                return redirect(url_for("receipt", pid=cur.lastrowid))
        pre = rid if f.get("resident_id") else None
    people = q(RESIDENT_FINANCE_SQL + " WHERE r.status='active' ORDER BY r.full_name")
    return render_template("payment_form.html", people=people, pre=pre)


@app.route("/receipt/<int:pid>")
@login_required()
def receipt(pid):
    p = q("""SELECT p.*, r.full_name, r.reg_no, r.user_id FROM payments p JOIN residents r ON r.id=p.resident_id
             WHERE p.id=?""", (pid,), one=True) or abort(404)
    if session["role"] == "resident" and p["user_id"] != session["uid"]:
        abort(403)
    if session["role"] in ("warden",):
        flash("Receipts are handled by the cashier and administrator.", "danger")
        return redirect(url_for("home"))
    charged, paid, bal = balance_of(p["resident_id"])
    return render_template("receipt.html", p=p, charged=charged, paid=paid, bal=bal)


@app.route("/charges/new", methods=["POST"])
@login_required(*MONEY)
def charge_new():
    rid = int(request.form["resident_id"])
    try:
        amount = float(request.form["amount"])
        assert amount > 0
    except (ValueError, AssertionError):
        flash("Enter a valid charge amount.", "danger")
        return redirect(url_for("resident_view", rid=rid))
    desc = request.form.get("description", "").strip() or "Other charge"
    cur = get_db().execute("INSERT INTO charges (resident_id,description,semester,amount) VALUES (?,?,?,?)",
                           (rid, desc, setting("semester"), amount))
    log("INSERT", "charges", cur.lastrowid, f"{desc} {amount:,.0f}")
    get_db().commit()
    flash("Charge added.", "success")
    return redirect(url_for("resident_view", rid=rid))


# ----------------------------------------------------------------- reports
def build_report(kind):
    d_from = request.args.get("from") or ""
    d_to = request.args.get("to") or ""
    if kind == "occupancy":
        rows = q("""SELECT r.room_no, r.room_type, r.gender_type, COUNT(b.id) beds,
                    SUM(b.status='occupied') occupied, SUM(b.status='available') available,
                    SUM(b.status='maintenance') maintenance FROM rooms r JOIN beds b ON b.room_id=r.id
                    GROUP BY r.id ORDER BY r.room_no""")
        cols = ["Room", "Type", "Gender", "Beds", "Occupied", "Available", "Maintenance"]
        data = [[x[0], x[1], x[2], x[3], x[4], x[5], x[6]] for x in rows]
        tot = ["TOTAL", "", "", sum(r[3] for r in data), sum(r[4] for r in data), sum(r[5] for r in data), sum(r[6] for r in data)]
        return "Occupancy report", cols, data, tot
    if kind == "allocation":
        rows = q("""SELECT res.reg_no, res.full_name, res.gender, rm.room_no, b.bed_no, a.start_date,
                    CASE a.active WHEN 1 THEN 'Active' ELSE 'Ended '||COALESCE(a.end_date,'') END
                    FROM allocations a JOIN residents res ON res.id=a.resident_id JOIN beds b ON b.id=a.bed_id
                    JOIN rooms rm ON rm.id=b.room_id
                    WHERE (?='' OR a.start_date>=?) AND (?='' OR a.start_date<=?) ORDER BY a.id DESC""",
                 (d_from, d_from, d_to, d_to))
        return "Allocation report", ["Reg no", "Resident", "Gender", "Room", "Bed", "From", "Status"], [list(r) for r in rows], None
    if kind == "payments":
        rows = q("""SELECT p.receipt_no, p.paid_on, r.reg_no, r.full_name, p.method, p.reference, p.amount, p.received_by
                    FROM payments p JOIN residents r ON r.id=p.resident_id
                    WHERE (?='' OR p.paid_on>=?) AND (?='' OR p.paid_on<=?) ORDER BY p.paid_on DESC, p.id DESC""",
                 (d_from, d_from, d_to, d_to))
        data = [list(r) for r in rows]
        tot = ["TOTAL", "", "", "", "", "", sum(r[6] for r in data), ""]
        return "Payments report", ["Receipt", "Date", "Reg no", "Resident", "Method", "Reference", "Amount", "Received by"], data, tot
    if kind == "arrears":
        rows = q(RESIDENT_FINANCE_SQL + " WHERE r.status='active' ORDER BY balance DESC")
        data = [[r["reg_no"], r["full_name"], r["phone"], r["room_no"] or "-", r["charged"], r["paid"], r["balance"],
                 pay_status(r["charged"], r["paid"])] for r in rows if r["balance"] > 0]
        tot = ["TOTAL", "", "", "", sum(r[4] for r in data), sum(r[5] for r in data), sum(r[6] for r in data), ""]
        return "Arrears report", ["Reg no", "Resident", "Phone", "Room", "Charged", "Paid", "Balance", "Status"], data, tot
    abort(404)


@app.route("/reports")
@login_required(*STAFF)
def reports():
    return render_template("reports.html")


@app.route("/reports/<kind>")
@login_required(*STAFF)
def report(kind):
    if kind in ("payments", "arrears") and session["role"] == "warden":
        flash("Financial reports are for the cashier and administrator.", "danger")
        return redirect(url_for("reports"))
    title, cols, rows, total = build_report(kind)
    if request.args.get("format") == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow([setting("hostel_name"), title, datetime.now().strftime("%Y-%m-%d %H:%M")])
        w.writerow(cols)
        w.writerows(rows)
        if total:
            w.writerow(total)
        return Response(buf.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": f"attachment; filename={kind}_report.csv"})
    return render_template("report.html", kind=kind, title=title, cols=cols, rows=rows, total=total,
                           d_from=request.args.get("from", ""), d_to=request.args.get("to", ""))


# ---------------------------------------------------------------- visitors
@app.route("/visitors", methods=["GET", "POST"])
@login_required(*FRONT)
def visitors():
    if request.method == "POST":
        f = request.form
        if not f.get("visitor_name", "").strip() or not f.get("resident_id"):
            flash("Visitor name and the resident being visited are required.", "danger")
        else:
            cur = get_db().execute(
                "INSERT INTO visitors (visitor_name,id_no,phone,resident_id,purpose,time_in) VALUES (?,?,?,?,?,?)",
                (f["visitor_name"].strip(), f.get("id_no", ""), f.get("phone", ""), int(f["resident_id"]),
                 f.get("purpose", ""), datetime.now().strftime("%Y-%m-%d %H:%M")))
            log("INSERT", "visitors", cur.lastrowid, f["visitor_name"])
            get_db().commit()
            flash("Visitor signed in.", "success")
        return redirect(url_for("visitors"))
    rows = q("""SELECT v.*, r.full_name res_name, rm.room_no FROM visitors v JOIN residents r ON r.id=v.resident_id
                LEFT JOIN allocations a ON a.resident_id=r.id AND a.active=1 LEFT JOIN beds b ON b.id=a.bed_id
                LEFT JOIN rooms rm ON rm.id=b.room_id ORDER BY v.id DESC LIMIT 200""")
    people = q("SELECT id, full_name, reg_no FROM residents WHERE status='active' ORDER BY full_name")
    return render_template("visitors.html", rows=rows, people=people)


@app.route("/visitors/<int:vid>/out", methods=["POST"])
@login_required(*FRONT)
def visitor_out(vid):
    get_db().execute("UPDATE visitors SET time_out=? WHERE id=? AND time_out IS NULL",
                     (datetime.now().strftime("%Y-%m-%d %H:%M"), vid))
    log("UPDATE", "visitors", vid, "signed out")
    get_db().commit()
    flash("Visitor signed out.", "success")
    return redirect(url_for("visitors"))


# ------------------------------------------------- maintenance/complaints
@app.route("/maintenance", methods=["GET", "POST"])
@login_required(*FRONT)
def maintenance():
    if request.method == "POST":
        f = request.form
        if not f.get("title", "").strip():
            flash("A title is required.", "danger")
        else:
            cur = get_db().execute(
                "INSERT INTO maintenance (room_id,resident_id,title,description,kind,priority) VALUES (?,?,?,?,?,?)",
                (f.get("room_id") or None, f.get("resident_id") or None, f["title"].strip(), f.get("description", ""),
                 f.get("kind", "Maintenance"), f.get("priority", "Normal")))
            log("INSERT", "maintenance", cur.lastrowid, f["title"])
            get_db().commit()
            flash("Request logged.", "success")
        return redirect(url_for("maintenance"))
    show = request.args.get("show", "open")
    where = "" if show == "all" else "WHERE m.status!='Resolved'"
    rows = q(f"""SELECT m.*, rm.room_no, r.full_name FROM maintenance m LEFT JOIN rooms rm ON rm.id=m.room_id
                 LEFT JOIN residents r ON r.id=m.resident_id {where} ORDER BY m.id DESC""")
    return render_template("maintenance.html", rows=rows, show=show,
                           rooms=q("SELECT id, room_no FROM rooms ORDER BY room_no"),
                           people=q("SELECT id, full_name FROM residents WHERE status='active' ORDER BY full_name"))


@app.route("/maintenance/<int:mid>/status", methods=["POST"])
@login_required(*FRONT)
def maintenance_status(mid):
    st = request.form.get("status")
    if st in ("Open", "In progress", "Resolved"):
        get_db().execute("UPDATE maintenance SET status=?, resolved_at=? WHERE id=?",
                         (st, datetime.now().strftime("%Y-%m-%d %H:%M") if st == "Resolved" else None, mid))
        log("UPDATE", "maintenance", mid, st)
        get_db().commit()
    return redirect(url_for("maintenance", show=request.args.get("show", "open")))


# ----------------------------------------------------------------- notices
@app.route("/notices", methods=["GET", "POST"])
@login_required(*FRONT)
def notices():
    if request.method == "POST":
        t, b = request.form.get("title", "").strip(), request.form.get("body", "").strip()
        if t and b:
            cur = get_db().execute("INSERT INTO notices (title,body,posted_by) VALUES (?,?,?)", (t, b, session["full_name"]))
            log("INSERT", "notices", cur.lastrowid, t)
            get_db().commit()
            flash("Notice posted. Residents see it on the portal.", "success")
        else:
            flash("Title and message are required.", "danger")
        return redirect(url_for("notices"))
    return render_template("notices.html", rows=q("SELECT * FROM notices ORDER BY id DESC"))


@app.route("/notices/<int:nid>/delete", methods=["POST"])
@login_required(*FRONT)
def notice_delete(nid):
    get_db().execute("DELETE FROM notices WHERE id=?", (nid,))
    log("DELETE", "notices", nid)
    get_db().commit()
    return redirect(url_for("notices"))


# ---------------------------------------------------------------- bookings
@app.route("/bookings")
@login_required(*FRONT)
def bookings():
    return render_template("bookings.html", rows=q("SELECT * FROM booking_requests ORDER BY id DESC"))


@app.route("/bookings/<int:bid>/approve", methods=["POST"])
@login_required(*FRONT)
def booking_approve(bid):
    b = q("SELECT * FROM booking_requests WHERE id=? AND status='Pending'", (bid,), one=True) or abort(404)
    reg = next_reg_no()
    cur = get_db().execute(
        """INSERT INTO residents (reg_no,full_name,gender,phone,email,institution,next_of_kin,nok_phone,check_in_date)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (reg, b["full_name"], b["gender"], b["phone"], b["email"], b["institution"], "To be updated", "-", date.today().isoformat()))
    rid = cur.lastrowid
    uname, pwd = create_resident_account(rid, reg, b["full_name"])
    get_db().execute("UPDATE booking_requests SET status='Approved', resident_id=? WHERE id=?", (rid, bid))
    log("APPROVE", "booking_requests", bid, reg)
    get_db().commit()
    flash(f"Approved. Registered as {reg}; portal login {uname} / {pwd} (shown once). Update next of kin, then allocate a bed.", "success")
    return redirect(url_for("resident_edit", rid=rid))


@app.route("/bookings/<int:bid>/reject", methods=["POST"])
@login_required(*FRONT)
def booking_reject(bid):
    get_db().execute("UPDATE booking_requests SET status='Rejected' WHERE id=? AND status='Pending'", (bid,))
    log("REJECT", "booking_requests", bid)
    get_db().commit()
    return redirect(url_for("bookings"))


# --------------------------------------------------------------- admin area
@app.route("/users", methods=["GET", "POST"])
@login_required("admin")
def users():
    if request.method == "POST":
        f = request.form
        if f.get("role") not in ("admin", "warden", "cashier") or not f.get("username", "").strip() \
                or len(f.get("password", "")) < 6 or not f.get("full_name", "").strip():
            flash("Username, full name, role and a 6+ character password are required.", "danger")
        else:
            try:
                cur = get_db().execute("INSERT INTO users (username,password_hash,full_name,role) VALUES (?,?,?,?)",
                                       (f["username"].strip(), generate_password_hash(f["password"]), f["full_name"].strip(), f["role"]))
                log("INSERT", "users", cur.lastrowid, f"{f['username']} ({f['role']})")
                get_db().commit()
                flash("User created.", "success")
            except sqlite3.IntegrityError:
                flash("That username already exists.", "danger")
        return redirect(url_for("users"))
    return render_template("users.html", rows=q("SELECT * FROM users WHERE role!='resident' ORDER BY role, username"))


@app.route("/users/<int:uid>/toggle", methods=["POST"])
@login_required("admin")
def user_toggle(uid):
    if uid == session["uid"]:
        flash("You cannot deactivate your own account.", "danger")
    else:
        get_db().execute("UPDATE users SET active = 1-active WHERE id=?", (uid,))
        log("UPDATE", "users", uid, "toggle active")
        get_db().commit()
    return redirect(url_for("users"))


@app.route("/users/<int:uid>/reset", methods=["POST"])
@login_required("admin")
def user_reset(uid):
    pwd = request.form.get("password", "")
    if len(pwd) < 6:
        flash("Password must be at least 6 characters.", "danger")
    else:
        get_db().execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(pwd), uid))
        log("PASSWORD_RESET", "users", uid)
        get_db().commit()
        flash("Password reset.", "success")
    return redirect(url_for("users"))


@app.route("/audit")
@login_required("admin")
def audit():
    term = request.args.get("q", "").strip()
    sql, args = "SELECT * FROM audit_log", []
    if term:
        sql += " WHERE username LIKE ? OR action LIKE ? OR table_name LIKE ? OR details LIKE ?"
        args = [f"%{term}%"] * 4
    return render_template("audit.html", rows=q(sql + " ORDER BY id DESC LIMIT 500", args), term=term)


@app.route("/settings", methods=["GET", "POST"])
@login_required("admin")
def settings():
    if request.method == "POST":
        for k in ("hostel_name", "semester", "currency"):
            if request.form.get(k, "").strip():
                get_db().execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (k, request.form[k].strip()))
        log("UPDATE", "settings", "", "settings changed")
        get_db().commit()
        flash("Settings saved.", "success")
        return redirect(url_for("settings"))
    return render_template("settings.html")


# --------------------------------------------------- backup / restore / sync
@app.route("/backup")
@login_required("admin")
def backup():
    files = []
    if os.path.isdir(dbm.BACKUP_DIR):
        for n in sorted(os.listdir(dbm.BACKUP_DIR), reverse=True):
            if n.endswith(".db"):
                p = os.path.join(dbm.BACKUP_DIR, n)
                files.append((n, round(os.path.getsize(p) / 1024), datetime.fromtimestamp(os.path.getmtime(p)).strftime("%Y-%m-%d %H:%M")))
    return render_template("backup.html", files=files)


def make_backup():
    name = f"hostel_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db"
    path = os.path.join(dbm.BACKUP_DIR, name)
    src = dbm.connect()
    dst = sqlite3.connect(path)
    src.backup(dst)
    dst.close(); src.close()
    return name, path


@app.route("/backup/create", methods=["POST"])
@login_required("admin")
def backup_create():
    name, _ = make_backup()
    log("BACKUP", "database", name)
    get_db().commit()
    flash(f"Backup created: {name}", "success")
    return redirect(url_for("backup"))


@app.route("/backup/download/<name>")
@login_required("admin")
def backup_download(name):
    path = os.path.join(dbm.BACKUP_DIR, os.path.basename(name))
    if not os.path.isfile(path):
        abort(404)
    return send_file(path, as_attachment=True)


def valid_hostel_db(path):
    try:
        c = sqlite3.connect(path)
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        ok = {"users", "residents", "rooms", "beds", "allocations", "payments"} <= tables
        if ok:
            ok = c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        c.close()
        return ok
    except sqlite3.Error:
        return False


@app.route("/backup/restore", methods=["POST"])
@login_required("admin")
def backup_restore():
    name = request.form.get("name")
    upload = request.files.get("file")
    tmp = os.path.join(dbm.DATA_DIR, "_restore_tmp.db")
    if upload and upload.filename:
        upload.save(tmp)
    elif name:
        shutil.copyfile(os.path.join(dbm.BACKUP_DIR, os.path.basename(name)), tmp)
    else:
        flash("Choose a backup to restore.", "danger")
        return redirect(url_for("backup"))
    if not valid_hostel_db(tmp):
        os.remove(tmp)
        flash("That file is not a valid hostel database. Nothing was changed.", "danger")
        return redirect(url_for("backup"))
    make_backup()  # safety copy of current data first
    get_db().close(); g.pop("db", None)
    shutil.copyfile(tmp, dbm.DB_PATH)
    os.remove(tmp)
    session.clear()
    flash("Database restored. Please log in again.", "success")
    return redirect(url_for("login"))


@app.route("/sync", methods=["GET", "POST"])
@login_required("admin")
def sync():
    if request.method == "POST":
        pending = q("SELECT COUNT(*) c FROM sync_queue WHERE synced_at IS NULL", one=True)["c"]
        if pending == 0:
            flash("Nothing to synchronize.", "info")
        else:
            # Simulated online server: a replica database file. Replace with a real HTTPS endpoint when hosting online.
            get_db().commit()
            src = dbm.connect()
            dst = sqlite3.connect(dbm.REPLICA_PATH)
            src.backup(dst)
            dst.close(); src.close()
            get_db().execute("UPDATE sync_queue SET synced_at=datetime('now','localtime') WHERE synced_at IS NULL")
            log("SYNC", "database", "", f"{pending} changes pushed")
            get_db().commit()
            flash(f"{pending} queued changes synchronized to the online replica.", "success")
        return redirect(url_for("sync"))
    pending = q("SELECT * FROM sync_queue WHERE synced_at IS NULL ORDER BY id DESC LIMIT 100")
    pcount = q("SELECT COUNT(*) c FROM sync_queue WHERE synced_at IS NULL", one=True)["c"]
    last = q("SELECT MAX(synced_at) m FROM sync_queue", one=True)["m"]
    return render_template("sync.html", pending=pending, pcount=pcount, last=last,
                           replica_exists=os.path.exists(dbm.REPLICA_PATH))


# ------------------------------------------------------------------ portal
@app.route("/portal")
def portal():
    rooms_ = q("""SELECT r.room_no, r.room_type, r.gender_type, r.charge,
                  SUM(b.status='available') free, COUNT(b.id) total FROM rooms r JOIN beds b ON b.room_id=r.id
                  GROUP BY r.id ORDER BY r.room_no""")
    return render_template("portal.html", rooms=rooms_, notices=q("SELECT * FROM notices ORDER BY id DESC LIMIT 5"))


@app.route("/portal/book", methods=["GET", "POST"])
def portal_book():
    if request.method == "POST":
        f = request.form
        errs = []
        if not f.get("full_name", "").strip(): errs.append("Full name is required.")
        if f.get("gender") not in ("Female", "Male"): errs.append("Choose a gender.")
        if len("".join(c for c in f.get("phone", "") if c.isdigit())) < 9: errs.append("Enter a valid phone number.")
        if errs:
            for e in errs: flash(e, "danger")
        else:
            get_db().execute(
                "INSERT INTO booking_requests (full_name,gender,phone,email,institution,room_type,message) VALUES (?,?,?,?,?,?,?)",
                (f["full_name"].strip(), f["gender"], f["phone"].strip(), f.get("email", ""), f.get("institution", ""),
                 f.get("room_type", ""), f.get("message", "")))
            log("INSERT", "booking_requests", "", f["full_name"])
            get_db().commit()
            flash("Booking request received. The hostel office will contact you on the phone number you gave.", "success")
            return redirect(url_for("portal"))
    types = q("SELECT DISTINCT room_type FROM rooms ORDER BY room_type")
    return render_template("portal_book.html", types=types)


@app.route("/portal/me")
@login_required("resident")
def portal_me():
    r = q(RESIDENT_FINANCE_SQL + " WHERE r.user_id=?", (session["uid"],), one=True) or abort(404)
    pays = q("SELECT * FROM payments WHERE resident_id=? ORDER BY id DESC", (r["id"],))
    reqs = q("SELECT * FROM maintenance WHERE resident_id=? ORDER BY id DESC", (r["id"],))
    return render_template("portal_me.html", r=r, pays=pays, reqs=reqs, status=pay_status(r["charged"], r["paid"]),
                           notices=q("SELECT * FROM notices ORDER BY id DESC LIMIT 5"))


@app.route("/portal/request", methods=["POST"])
@login_required("resident")
def portal_request():
    r = q("SELECT * FROM residents WHERE user_id=?", (session["uid"],), one=True) or abort(404)
    f = request.form
    if f.get("title", "").strip():
        a = q("""SELECT b.room_id FROM allocations a JOIN beds b ON b.id=a.bed_id
                 WHERE a.resident_id=? AND a.active=1""", (r["id"],), one=True)
        cur = get_db().execute(
            "INSERT INTO maintenance (room_id,resident_id,title,description,kind,priority) VALUES (?,?,?,?,?,?)",
            (a["room_id"] if a else None, r["id"], f["title"].strip(), f.get("description", ""),
             f.get("kind") if f.get("kind") in ("Maintenance", "Complaint") else "Maintenance", "Normal"))
        log("INSERT", "maintenance", cur.lastrowid, f["title"])
        get_db().commit()
        flash("Your request was sent to the hostel office.", "success")
    else:
        flash("Please enter a title.", "danger")
    return redirect(url_for("portal_me"))


# ------------------------------------------------------------------ errors
@app.errorhandler(400)
@app.errorhandler(403)
@app.errorhandler(404)
def err(e):
    return render_template("error.html", e=e), e.code


# Locally: demo data. Online: set HOSTEL_DEMO=1 to load demo data, otherwise a clean start with one admin.
dbm.init_db(seed=(not IS_ONLINE) or os.environ.get("HOSTEL_DEMO") == "1")

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    print(f"\n  Hostel Management System running at http://127.0.0.1:{port}\n  Press CTRL+C to stop.\n")
    app.run(host="0.0.0.0" if IS_ONLINE else "127.0.0.1", port=port, debug=False)
