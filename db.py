"""Database layer: schema, connection helper and demo data."""
import os
import secrets
import sqlite3
from datetime import date, timedelta

from werkzeug.security import generate_password_hash

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# On Railway set HOSTEL_DATA_DIR=/data (the mounted Volume) so data survives redeploys.
DATA_DIR = os.environ.get("HOSTEL_DATA_DIR") or os.path.join(BASE_DIR, "data")
DB_PATH = os.environ.get("HOSTEL_DB", os.path.join(DATA_DIR, "hostel.db"))
BACKUP_DIR = os.path.join(DATA_DIR, "backups") if os.environ.get("HOSTEL_DATA_DIR") else os.path.join(BASE_DIR, "backups")
REPLICA_PATH = os.path.join(DATA_DIR, "online_replica.db")

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY, value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    full_name TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin','warden','cashier','resident')),
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS rooms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_no TEXT NOT NULL UNIQUE,
    gender_type TEXT NOT NULL CHECK (gender_type IN ('Female','Male','Mixed')),
    room_type TEXT NOT NULL,
    charge REAL NOT NULL CHECK (charge >= 0),
    notes TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS beds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id INTEGER NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    bed_no TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'available'
        CHECK (status IN ('available','occupied','maintenance')),
    UNIQUE (room_id, bed_no)
);

CREATE TABLE IF NOT EXISTS residents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reg_no TEXT NOT NULL UNIQUE,
    full_name TEXT NOT NULL,
    gender TEXT NOT NULL CHECK (gender IN ('Female','Male')),
    national_id TEXT DEFAULT '',
    student_no TEXT DEFAULT '',
    phone TEXT NOT NULL,
    email TEXT DEFAULT '',
    institution TEXT DEFAULT '',
    next_of_kin TEXT NOT NULL,
    nok_phone TEXT NOT NULL,
    check_in_date TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','vacated')),
    user_id INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS allocations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    resident_id INTEGER NOT NULL REFERENCES residents(id),
    bed_id INTEGER NOT NULL REFERENCES beds(id),
    start_date TEXT NOT NULL,
    end_date TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    note TEXT DEFAULT ''
);
-- A bed can have only one active allocation; a resident only one active bed.
CREATE UNIQUE INDEX IF NOT EXISTS ux_alloc_bed_active
    ON allocations(bed_id) WHERE active = 1;
CREATE UNIQUE INDEX IF NOT EXISTS ux_alloc_res_active
    ON allocations(resident_id) WHERE active = 1;

CREATE TABLE IF NOT EXISTS charges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    resident_id INTEGER NOT NULL REFERENCES residents(id),
    description TEXT NOT NULL,
    semester TEXT NOT NULL,
    amount REAL NOT NULL CHECK (amount > 0),
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    resident_id INTEGER NOT NULL REFERENCES residents(id),
    charge_id INTEGER REFERENCES charges(id),
    amount REAL NOT NULL CHECK (amount > 0),
    method TEXT NOT NULL,
    reference TEXT DEFAULT '',
    paid_on TEXT NOT NULL,
    receipt_no TEXT NOT NULL UNIQUE,
    received_by TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS visitors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    visitor_name TEXT NOT NULL,
    id_no TEXT DEFAULT '',
    phone TEXT DEFAULT '',
    resident_id INTEGER NOT NULL REFERENCES residents(id),
    purpose TEXT DEFAULT '',
    time_in TEXT NOT NULL,
    time_out TEXT
);

CREATE TABLE IF NOT EXISTS maintenance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id INTEGER REFERENCES rooms(id),
    resident_id INTEGER REFERENCES residents(id),
    title TEXT NOT NULL,
    description TEXT DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'Maintenance' CHECK (kind IN ('Maintenance','Complaint')),
    priority TEXT NOT NULL DEFAULT 'Normal',
    status TEXT NOT NULL DEFAULT 'Open' CHECK (status IN ('Open','In progress','Resolved')),
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS notices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    posted_by TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS booking_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    full_name TEXT NOT NULL,
    gender TEXT NOT NULL,
    phone TEXT NOT NULL,
    email TEXT DEFAULT '',
    institution TEXT DEFAULT '',
    room_type TEXT DEFAULT '',
    message TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'Pending' CHECK (status IN ('Pending','Approved','Rejected')),
    resident_id INTEGER REFERENCES residents(id),
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    username TEXT NOT NULL,
    action TEXT NOT NULL,
    table_name TEXT NOT NULL,
    record_id TEXT DEFAULT '',
    details TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS sync_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    table_name TEXT NOT NULL,
    record_id TEXT DEFAULT '',
    action TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    synced_at TEXT
);
"""


def connect(path=None):
    conn = sqlite3.connect(path or DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(seed=True):
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(BACKUP_DIR, exist_ok=True)
    conn = connect()
    conn.executescript(SCHEMA)
    conn.execute("INSERT OR IGNORE INTO settings VALUES ('hostel_name','Ideal Platinum Hostel, Nakawa')")
    conn.execute("INSERT OR IGNORE INTO settings VALUES ('semester','2026 Semester 2')")
    conn.execute("INSERT OR IGNORE INTO settings VALUES ('currency','UGX')")
    conn.commit()
        if seed and conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
        seed_demo(conn)
    # Optional: set HOSTEL_ADMIN_PASSWORD to create/reset the 'admin' account on startup.
    # Remove the variable once you have logged in.
    admin_pw = os.environ.get("HOSTEL_ADMIN_PASSWORD")
    if admin_pw:
        h = generate_password_hash(admin_pw)
        if conn.execute("SELECT 1 FROM users WHERE username='admin'").fetchone():
            conn.execute("UPDATE users SET password_hash=?, role='admin', active=1 WHERE username='admin'", (h,))
        else:
            conn.execute("INSERT INTO users (username,password_hash,full_name,role) VALUES ('admin',?,'System Administrator','admin')", (h,))
        conn.commit()
    conn.close()


def seed_demo(conn):
    """Demo data so every screen has something to show. Delete from Settings when going live."""
    for u, p, n, r in [
        ("admin", "admin123", "System Administrator", "admin"),
        ("warden", "warden123", "Hostel Warden", "warden"),
        ("cashier", "cashier123", "Hostel Cashier", "cashier"),
    ]:
        conn.execute(
            "INSERT INTO users (username,password_hash,full_name,role) VALUES (?,?,?,?)",
            (u, generate_password_hash(p), n, r),
        )

    rooms = [
        ("F101", "Female", "Double", 600000, 2), ("F102", "Female", "Double", 600000, 2),
        ("F103", "Female", "Triple", 450000, 3), ("F201", "Female", "Single", 900000, 1),
        ("M101", "Male", "Double", 600000, 2), ("M102", "Male", "Double", 600000, 2),
        ("M103", "Male", "Triple", 450000, 3), ("M201", "Male", "Single", 900000, 1),
        ("X301", "Mixed", "Quad", 350000, 4),
    ]
    for no, g, t, ch, nbeds in rooms:
        cur = conn.execute(
            "INSERT INTO rooms (room_no,gender_type,room_type,charge) VALUES (?,?,?,?)",
            (no, g, t, ch),
        )
        for b in range(1, nbeds + 1):
            conn.execute("INSERT INTO beds (room_id,bed_no) VALUES (?,?)", (cur.lastrowid, f"B{b}"))

    today = date.today()
    people = [
        ("Nakato Sarah", "Female", "Makerere University", "0772100001"),
        ("Auma Grace", "Female", "Kyambogo University", "0772100002"),
        ("Namutebi Joan", "Female", "Metropolitan International University", "0772100003"),
        ("Atim Ruth", "Female", "Makerere University", "0772100004"),
        ("Okello Brian", "Male", "Kyambogo University", "0782100005"),
        ("Mugisha David", "Male", "Makerere University", "0782100006"),
        ("Ssemakula Peter", "Male", "Metropolitan International University", "0782100007"),
        ("Opio Daniel", "Male", "Kyambogo University", "0782100008"),
    ]
    for i, (name, g, inst, ph) in enumerate(people, start=1):
        reg = f"IPH/{today.year}/{i:04d}"
        conn.execute(
            """INSERT INTO residents (reg_no,full_name,gender,student_no,phone,institution,
               next_of_kin,nok_phone,check_in_date) VALUES (?,?,?,?,?,?,?,?,?)""",
            (reg, name, g, f"S{2600 + i}", ph, inst, f"Guardian of {name.split()[0]}",
             "0700000000", (today - timedelta(days=30)).isoformat()),
        )

    # Portal accounts for demo residents: username = reg no, password = resident123
    for rid, (name, *_rest) in enumerate(people, start=1):
        reg = f"IPH/{today.year}/{rid:04d}"
        cur = conn.execute("INSERT INTO users (username,password_hash,full_name,role) VALUES (?,?,?,'resident')",
                           (reg, generate_password_hash("resident123"), name))
        conn.execute("UPDATE residents SET user_id=? WHERE id=?", (cur.lastrowid, rid))

    def bed_id(room_no, bed_no):
        return conn.execute(
            "SELECT b.id FROM beds b JOIN rooms r ON r.id=b.room_id WHERE r.room_no=? AND b.bed_no=?",
            (room_no, bed_no),
        ).fetchone()[0]

    plan = [(1, "F101", "B1"), (2, "F101", "B2"), (3, "F102", "B1"), (4, "F103", "B1"),
            (5, "M101", "B1"), (6, "M101", "B2"), (7, "M102", "B1"), (8, "M103", "B1")]
    for rid, rno, bno in plan:
        bid = bed_id(rno, bno)
        conn.execute("INSERT INTO allocations (resident_id,bed_id,start_date) VALUES (?,?,?)",
                     (rid, bid, (today - timedelta(days=30)).isoformat()))
        conn.execute("UPDATE beds SET status='occupied' WHERE id=?", (bid,))
        charge = conn.execute("SELECT r.charge FROM rooms r JOIN beds b ON b.room_id=r.id WHERE b.id=?",
                              (bid,)).fetchone()[0]
        conn.execute("INSERT INTO charges (resident_id,description,semester,amount) VALUES (?,?,?,?)",
                     (rid, "Accommodation", "2026 Semester 2", charge))

    pays = [(1, 600000, "Cash", ""), (2, 300000, "MTN Mobile Money", "MP261201.0001"),
            (3, 200000, "Airtel Money", "AM261201.0042"), (5, 600000, "Cash", ""),
            (6, 150000, "Cash", ""), (8, 450000, "Bank Deposit", "BNK-77821")]
    for n, (rid, amt, method, ref) in enumerate(pays, start=1):
        conn.execute(
            """INSERT INTO payments (resident_id,amount,method,reference,paid_on,receipt_no,received_by)
               VALUES (?,?,?,?,?,?,?)""",
            (rid, amt, method, ref, (today - timedelta(days=20)).isoformat(),
             f"RCP-{today.year}-{n:05d}", "Hostel Cashier"),
        )

    conn.execute("INSERT INTO notices (title,body,posted_by) VALUES (?,?,?)",
                 ("Welcome to the new semester",
                  "Please clear your balance by the end of the month. Receipts are issued for every payment.",
                  "System Administrator"))
    conn.execute("INSERT INTO maintenance (room_id,title,description,priority) VALUES (2,?,?,?)",
                 ("Broken ceiling light", "Light in room F102 does not work.", "Normal"))
    conn.commit()
