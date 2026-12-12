import os
import json
import base64
import sqlite3
import re
from datetime import datetime
from zoneinfo import ZoneInfo
from flask import Flask, request, session, redirect, url_for, render_template_string, flash, abort
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse
from urllib.request import Request, urlopen
from werkzeug.security import generate_password_hash, check_password_hash

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", "change-this-secret")
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
DB = os.getenv("DATABASE_PATH", "bulls.db")

class PostgresConnection:
    """Small compatibility layer so existing parameterized queries work on Neon."""
    def __init__(self, url):
        import psycopg2
        from psycopg2.extras import DictCursor
        self.connection = psycopg2.connect(url, sslmode="require", cursor_factory=DictCursor)

    def _sql(self, sql):
        sql = sql.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "SERIAL PRIMARY KEY")
        sql = re.sub(r"INSERT OR IGNORE INTO", "INSERT INTO", sql, flags=re.IGNORECASE)
        if re.search(r"^\s*INSERT INTO", sql, flags=re.IGNORECASE) and "ON CONFLICT" not in sql.upper():
            sql = sql.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
        return sql.replace("?", "%s")

    def execute(self, sql, params=()):
        cur = self.connection.cursor()
        cur.execute(self._sql(sql), params)
        return cur

    def executemany(self, sql, params):
        cur = self.connection.cursor()
        cur.executemany(self._sql(sql), params)
        return cur

    def executescript(self, script):
        cur = self.connection.cursor()
        for statement in script.split(";"):
            if statement.strip():
                cur.execute(self._sql(statement))
        return cur

    def commit(self):
        self.connection.commit()

    def close(self):
        self.connection.close()

def uploaded_image_data(field_name="logo"):
    image = request.files.get(field_name)
    if not image or not image.filename:
        return None
    allowed = {"image/png", "image/jpeg", "image/webp", "image/gif", "image/svg+xml"}
    if image.mimetype not in allowed:
        flash("Please upload a PNG, JPG, WEBP, GIF or SVG image.")
        return None
    raw = image.read(2 * 1024 * 1024 + 1)
    if len(raw) > 2 * 1024 * 1024:
        flash("Partner image must be 2 MB or smaller.")
        return None
    if not raw:
        return None
    return "data:" + image.mimetype + ";base64," + base64.b64encode(raw).decode("ascii")

def db():
    if DATABASE_URL:
        return PostgresConnection(DATABASE_URL)
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    return con

def init_db():
    con = db()
    con.executescript("""
    CREATE TABLE IF NOT EXISTS admins(username TEXT PRIMARY KEY, password TEXT);
    CREATE TABLE IF NOT EXISTS players(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, position TEXT, number TEXT, note TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS club_fixtures(id INTEGER PRIMARY KEY AUTOINCREMENT, opponent TEXT, date TEXT, venue TEXT);
    CREATE TABLE IF NOT EXISTS club_news(id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, body TEXT, date TEXT DEFAULT '', source TEXT DEFAULT '', source_url TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS sponsors(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, tier TEXT DEFAULT 'Partner', website TEXT DEFAULT '', logo TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS standings(id INTEGER PRIMARY KEY AUTOINCREMENT, team TEXT UNIQUE, played INTEGER DEFAULT 0, won INTEGER DEFAULT 0, drawn INTEGER DEFAULT 0, lost INTEGER DEFAULT 0, gf INTEGER DEFAULT 0, ga INTEGER DEFAULT 0, points INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS auction_settings(id INTEGER PRIMARY KEY CHECK(id=1), title TEXT DEFAULT 'PLAYER AUCTION', deadline TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS marquee_settings(id INTEGER PRIMARY KEY CHECK(id=1), ticker_text TEXT DEFAULT '', headline TEXT DEFAULT '', player_name TEXT DEFAULT '', player_position TEXT DEFAULT '', description TEXT DEFAULT '', image_url TEXT DEFAULT '', enabled INTEGER DEFAULT 1);
    CREATE TABLE IF NOT EXISTS admin_modules(id INTEGER PRIMARY KEY AUTOINCREMENT, module TEXT NOT NULL, title TEXT NOT NULL, details TEXT DEFAULT '', status TEXT DEFAULT 'Active', created_at TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS contact_messages(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, email TEXT NOT NULL, subject TEXT DEFAULT '', message TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
    """)
    # Safe schema upgrades for databases created by the earlier single-page version.
    migrations = {
        "players": {"name": "TEXT DEFAULT ''", "position": "TEXT DEFAULT ''", "number": "TEXT DEFAULT ''", "note": "TEXT DEFAULT ''"},
        "club_fixtures": {"opponent": "TEXT DEFAULT ''", "date": "TEXT DEFAULT ''", "venue": "TEXT DEFAULT ''"},
        "club_news": {"title": "TEXT DEFAULT ''", "body": "TEXT DEFAULT ''", "date": "TEXT DEFAULT ''", "source": "TEXT DEFAULT ''", "source_url": "TEXT DEFAULT ''"},
        "sponsors": {"name": "TEXT DEFAULT ''", "tier": "TEXT DEFAULT 'Partner'", "website": "TEXT DEFAULT ''", "logo": "TEXT DEFAULT ''"},
        "standings": {"team": "TEXT DEFAULT ''", "played": "INTEGER DEFAULT 0", "won": "INTEGER DEFAULT 0", "drawn": "INTEGER DEFAULT 0", "lost": "INTEGER DEFAULT 0", "gf": "INTEGER DEFAULT 0", "ga": "INTEGER DEFAULT 0", "points": "INTEGER DEFAULT 0"},
        "auction_settings": {"title": "TEXT DEFAULT 'PLAYER AUCTION'", "deadline": "TEXT DEFAULT ''"},
        "marquee_settings": {"ticker_text": "TEXT DEFAULT ''", "headline": "TEXT DEFAULT ''", "player_name": "TEXT DEFAULT ''", "player_position": "TEXT DEFAULT ''", "description": "TEXT DEFAULT ''", "image_url": "TEXT DEFAULT ''", "enabled": "INTEGER DEFAULT 1"},
        "contact_messages": {"name": "TEXT DEFAULT ''", "email": "TEXT DEFAULT ''", "subject": "TEXT DEFAULT ''", "message": "TEXT DEFAULT ''", "created_at": "TEXT DEFAULT CURRENT_TIMESTAMP"}
    }
    for table, columns in migrations.items():
        existing = {row["column_name"] for row in con.execute("SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name=?", (table,)).fetchall()} if DATABASE_URL else {row["name"] for row in con.execute("PRAGMA table_info(" + table + ")").fetchall()}
        for column, definition in columns.items():
            if column not in existing:
                con.execute("ALTER TABLE " + table + " ADD COLUMN " + column + " " + definition)
    con.execute("INSERT OR IGNORE INTO auction_settings(id,title,deadline) VALUES(1,'PLAYER AUCTION','2026-12-26T00:00')")
    con.execute("INSERT OR IGNORE INTO marquee_settings(id,ticker_text,headline,player_name,player_position,description,image_url,enabled) VALUES(1,?,?,?,?,?,?,1)", ("OFFICIAL ANNOUNCEMENT ★ KIRAN CHEMJONG — DHARAN BULLS FC MARQUEE PLAYER ★ THE HERD IS HERE ★ FEAR THE HERD ★ NEPAL FOOTBALL LEAGUE SEASON ONE · 2027 ★", "OUR MARQUEE. OUR PRIDE.", "KIRAN CHEMJONG", "GOALKEEPER · NEPAL", "National team goalkeeper Kiran Chemjong joins Dharan Bulls FC as the club's confirmed marquee player for the inaugural Nepal Football League season.", "https://nfl.com.np/img/clubs/DBFC/DBFC-instagram-2.webp"))
    # Fixture listing supplied for Dharan Bulls vs Kathmandu Rayzers; schedule remains pending confirmation.
    con.execute("INSERT INTO club_fixtures(opponent,date,venue) SELECT ?,?,? WHERE NOT EXISTS (SELECT 1 FROM club_fixtures WHERE opponent=? AND date=?)",
                ("Kathmandu Rayzers", "2027-02-02T17:45:00+05:45", "ANFA Complex Dharan", "Kathmandu Rayzers", "2027-02-02T17:45:00+05:45"))
    # Auction date supplied by the club website owner; no time has been publicly confirmed.
    con.execute("UPDATE auction_settings SET deadline='2026-12-26T00:00' WHERE id=1 AND (deadline IS NULL OR deadline='')")
    con.executemany("INSERT OR IGNORE INTO standings(team,played,won,drawn,lost,gf,ga,points) VALUES(?,0,0,0,0,0,0,0)", [
        ("Kathmandu Rayzrs FC",), ("Lalitpur City FC",), ("FC Chitwan",),
        ("Pokhara Thunders FC",), ("Butwal Lumbini FC",), ("Dhangadhi FC",),
        ("Jhapa FC",), ("Birgunj Allstars FC",), ("Karnali Surkhet FC",),
        ("Dharan Bulls FC",)
    ])
    # UUCC is the club website's technology partner.
    con.execute("INSERT INTO sponsors(name,tier,website,logo) SELECT ?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM sponsors WHERE name=?)",
                ("UUCC — United Utility & Computing Company", "OFFICIAL TECHNOLOGY PARTNER", "https://uucc.org.np", "", "UUCC — United Utility & Computing Company"))
    # Keep the configured bootstrap admin usable after upgrades or an old database.
    configured_user = os.getenv("ADMIN_USER", "admin@dharanbulls")
    configured_password = os.getenv("ADMIN_PASSWORD", "bullsadmin@123")
    existing_admin = con.execute("SELECT * FROM admins WHERE username=?", (configured_user,)).fetchone()
    if existing_admin:
        if not check_password_hash(existing_admin["password"], configured_password):
            con.execute("UPDATE admins SET password=? WHERE username=?",
                        (generate_password_hash(configured_password), configured_user))
    else:
        first_admin = con.execute("SELECT username FROM admins ORDER BY username LIMIT 1").fetchone()
        if first_admin:
            con.execute("UPDATE admins SET username=?, password=? WHERE username=?",
                        (configured_user, generate_password_hash(configured_password), first_admin["username"]))
        else:
            con.execute("INSERT INTO admins(username,password) VALUES(?,?)",
                        (configured_user, generate_password_hash(configured_password)))
    # Confirmed marquee signing. Do not seed an unconfirmed full squad.
    if not con.execute("SELECT 1 FROM players WHERE name = ?", ("Kiran Chemjong",)).fetchone():
        con.execute("INSERT INTO players(name, position, number, note) VALUES(?,?,?,?)",
                    ("Kiran Chemjong", "Goalkeeper", "—", "Confirmed marquee player for NFL Season One."))
    # Publicly reported club milestones, inserted only once.
    confirmed_news = [
        ("Dharan Bulls name Kiran Chemjong as marquee player",
         "Nepal national team captain and veteran goalkeeper Kiran Chemjong has been announced as Dharan Bulls FC's marquee player for the inaugural Nepal Football League season.",
         "7 December 2026", "The Kathmandu Post",
         "https://kathmandupost.com/sports/2026/12/07/kiran-chemjong-returns-home-as-dharan-bulls-marquee-signing"),
        ("Dharan selected for the inaugural Nepal Football League",
         "Dharan was selected as one of three new franchises to complete the 10-club lineup for the inaugural Nepal Football League. Himalaya Television Network put forward the Dharan proposal, with Dayahang Rai and former footballer Kendra Limbu also associated with the franchise.",
         "27 November 2026", "OnlineKhabar",
         "https://english.onlinekhabar.com/dharan-birgunj-surkhet-nepal-football-league.html")
    ]
    for item in confirmed_news:
        if not con.execute("SELECT 1 FROM club_news WHERE title = ?", (item[0],)).fetchone():
            con.execute("INSERT INTO club_news(title,body,date,source,source_url) VALUES(?,?,?,?,?)", item)
    con.commit()
    con.close()

init_db()

CSS = """
@import url('https://fonts.googleapis.com/css2?family=Barlow+Condensed:wght@500;600;700;800;900&family=Inter:wght@400;500;600;700;800;900&display=swap');
:root{--navy:#07172d;--navy2:#0d2544;--red:#e52b38;--paper:#f3f2ee;--ink:#101820;--muted:#68717c;--line:#d9dce0}
*{box-sizing:border-box}html{scroll-behavior:smooth}body{margin:0;background:var(--paper);color:var(--ink);font-family:Inter,Arial,sans-serif}a{color:inherit;text-decoration:none}img{max-width:100%}
.topline{display:none!important;background:var(--red);color:white;padding:9px 5.5%;font-size:10px;font-weight:800;letter-spacing:2px;display:flex;justify-content:space-between;gap:12px}
header{background:var(--navy);color:white;position:sticky;top:0;z-index:50;box-shadow:0 5px 20px #0002}
.nav{min-height:82px;padding:0 5.5%;display:flex;align-items:center;justify-content:space-between;gap:24px}
.brand{display:flex;align-items:center;gap:12px;font:900 25px 'Barlow Condensed';letter-spacing:.5px;white-space:nowrap}
.club-logo{width:58px;height:62px;object-fit:contain;display:block;filter:drop-shadow(0 2px 5px #0005)}
.navlinks{display:flex;align-items:center;gap:clamp(12px,2vw,28px);font-size:10px;font-weight:900;letter-spacing:1px}
.navlinks a{opacity:.8;padding:34px 0;border-bottom:3px solid transparent}.navlinks a:hover,.navlinks a.active{opacity:1;border-color:var(--red)}
.menu-toggle{display:none;background:none;color:white;border:1px solid #ffffff55;padding:9px 12px}
.hero{min-height:660px;background:linear-gradient(90deg,#061326f2 0%,#061326a8 48%,#06132620 100%),url('https://www.goalnepal.com/uploads/photoGalleries/images/184111582292715.JPG') center/cover;display:flex;align-items:end;color:white;padding:7% 8%}
.hero-content{max-width:850px}.eyebrow{color:var(--red);font-size:11px;font-weight:900;letter-spacing:4px;text-transform:uppercase}
.hero h1{font:900 clamp(78px,14vw,180px)/.77 'Barlow Condensed';letter-spacing:-3px;margin:24px 0;text-transform:uppercase}.hero p{max-width:520px;color:#d7dce3;line-height:1.8;font-size:14px}
.btn{display:inline-flex;align-items:center;gap:15px;background:var(--red);color:white;padding:16px 23px;font-size:10px;font-weight:900;letter-spacing:1.5px;margin-top:15px;border:0;cursor:pointer}.btn.dark{background:var(--navy)}.btn.outline{background:transparent;border:1px solid #ffffff88}
.ticker{background:var(--red);color:white;padding:16px 5.5%;display:flex;justify-content:space-between;gap:20px;flex-wrap:wrap;font:800 18px 'Barlow Condensed';letter-spacing:2px}
.section{padding:82px 7%}.section.dark{background:var(--navy);color:white}.section.light{background:#e8e7e2}
.section-head{display:flex;align-items:end;justify-content:space-between;gap:25px;margin-bottom:34px}.section h2,.page-title{font:900 clamp(48px,8vw,90px)/.88 'Barlow Condensed';text-transform:uppercase;margin:12px 0 0;letter-spacing:-1px}.section-intro{color:var(--muted);max-width:560px;line-height:1.8;font-size:13px}.dark .section-intro{color:#b8c2d0}
.grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:17px}.grid.two{grid-template-columns:repeat(2,minmax(0,1fr))}
.card{background:white;padding:27px;min-width:0}.dark .card{background:#102b4c}.card .number{font:800 13px 'Barlow Condensed';color:var(--red);letter-spacing:2px}.card h3{font:800 34px/1 'Barlow Condensed';text-transform:uppercase;margin:35px 0 12px}.card p{color:var(--muted);font-size:13px;line-height:1.8}.dark .card p{color:#b8c2d0}
.split{display:grid;grid-template-columns:1fr 1fr;gap:7%;align-items:center}.split-photo{min-height:410px;background:linear-gradient(0deg,#06132622,#06132600),url('https://nfl.com.np/img/clubs/DBFC/DBFC-instagram-2.webp') center 22%/cover no-repeat}
.statbar{display:grid;grid-template-columns:repeat(3,1fr);background:var(--navy);color:white}.stat{padding:30px 20px;border-right:1px solid #ffffff22}.stat strong{display:block;font:900 46px 'Barlow Condensed';color:white}.stat span{font-size:10px;letter-spacing:2px;color:#aeb9c8;font-weight:800}
.player-card{background:var(--navy);color:white;min-height:350px;display:flex;flex-direction:column;justify-content:end;padding:28px;position:relative;overflow:hidden}.player-card.kiran{background:linear-gradient(0deg,#07172df2 0%,#07172d22 80%),url('https://nfl.com.np/img/clubs/DBFC/DBFC-instagram-2.webp') center 24%/cover no-repeat;min-height:480px}.player-photo{width:100%;height:270px;object-fit:cover;object-position:center 22%;display:block;margin-bottom:20px}.player-card:before{content:'DB';position:absolute;right:-10px;top:5px;font:900 180px 'Barlow Condensed';color:#ffffff0b}.player-card h3{font:900 48px/0.9 'Barlow Condensed';margin:18px 0 8px;text-transform:uppercase;position:relative}.player-card p{color:#c4cedb;font-size:12px;position:relative}.tag{display:inline-block;background:var(--red);color:white;padding:7px 10px;font-size:9px;font-weight:900;letter-spacing:1.5px;width:max-content;position:relative}
.page-hero{background:var(--navy);color:white;padding:75px 7% 65px}.page-hero .page-title{font-size:clamp(62px,10vw,112px);margin-top:18px}.crumb{font-size:10px;letter-spacing:2px;color:#aab7c8;font-weight:800;margin-bottom:20px}
.news-card{background:white;display:flex;flex-direction:column;min-height:290px}.news-card .news-meta{font-size:10px;color:var(--red);font-weight:900;letter-spacing:1px}.news-card h3{font:800 35px/1 'Barlow Condensed';margin:20px 0 12px;text-transform:uppercase}.news-card p{font-size:13px;line-height:1.8;color:var(--muted);flex:1}.text-link{font-size:10px;font-weight:900;letter-spacing:1px;color:var(--red);margin-top:18px}
.contact-form{max-width:760px;background:#fff;border:1px solid var(--line);padding:30px}.contact-form label{display:block;margin:16px 0 7px;font-size:10px;font-weight:900;letter-spacing:1px}.contact-form input,.contact-form textarea{width:100%;padding:14px;border:1px solid var(--line);font:13px Inter;background:#fafafa}.contact-fields{display:grid;grid-template-columns:1fr 1fr;gap:16px}.contact-form button{margin-top:20px;border:0;cursor:pointer}.fixture-countdown{margin-top:12px;color:#fff}.fixture-countdown-label{display:block!important;text-align:left!important;font-size:8px!important;letter-spacing:1.5px;color:#e94a54!important;font-weight:900}.fixture-countdown-values{font-size:11px;color:#b7c2d0}.fixture-countdown-values b{font:900 20px 'Barlow Condensed';color:#fff;margin-left:5px}@media(max-width:650px){.contact-fields{grid-template-columns:1fr}.contact-form{padding:20px}}.fixture{background:var(--navy);color:white;padding:24px;display:flex;justify-content:space-between;align-items:center;gap:15px;margin:12px 0}.fixture strong{font:800 27px 'Barlow Condensed';text-transform:uppercase}.fixture span{font-size:11px;color:#b7c2d0;text-align:right}
.countdown{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin:28px 0 45px}.countdown>div{background:var(--navy);color:white;padding:25px 12px;text-align:center}.countdown strong{display:block;font:900 clamp(36px,6vw,68px)/1 'Barlow Condensed';color:white}.countdown span{display:block;font-size:9px;letter-spacing:2px;color:#b7c2d0;font-weight:900;margin-top:8px}.auction-panel{background:#e8e7e2;padding:35px;margin:50px 0}.auction-date-note{border-left:5px solid var(--red);padding:20px 25px;background:white;margin:24px 0}.auction-date-note h3{font:900 42px 'Barlow Condensed';margin:8px 0;color:var(--navy)}.auction-panel .countdown>div{background:var(--red)}.table-wrap{overflow-x:auto;margin-top:22px}.league-table{width:100%;border-collapse:collapse;background:white;min-width:650px}.league-table th{background:var(--navy);color:white;text-align:center;padding:16px 12px;font-size:10px;letter-spacing:1px}.league-table td{padding:16px 12px;text-align:center;border-bottom:1px solid var(--line);font-size:12px}.league-table .team-name{text-align:left;font-weight:800}.league-table tr:first-child td{background:#f9e8e8}.empty-table{background:white;padding:25px;margin-top:20px;font-size:11px;letter-spacing:1px;font-weight:800;color:var(--muted);line-height:1.8}.countdown-ended{grid-column:1/-1;font:900 32px 'Barlow Condensed';letter-spacing:1px}

/* Clean public league table, matching the admin standings layout */
.standings-board{margin-top:22px;background:#fff;border:1px solid #e7e9ed;overflow-x:auto}.standings-simple{width:100%;min-width:700px;border-collapse:collapse;color:#172033;font-size:13px}.standings-simple th{height:50px;padding:0 14px;text-align:center;color:#7b8490;font-size:10px;font-weight:900;letter-spacing:1.2px;border-bottom:1px solid #e8eaee;background:#fff}.standings-simple th.standings-team-heading{text-align:left}.standings-simple td{height:58px;padding:0 14px;text-align:center;border-bottom:1px solid #eceef1;font-size:13px;font-variant-numeric:tabular-nums}.standings-simple tbody tr:last-child td{border-bottom:0}.standings-simple tbody tr:hover{background:#f8f9fb}.standings-simple tbody tr.bulls-row{background:#fff0f1}.standings-simple tbody tr.bulls-row td:first-child{box-shadow:inset 4px 0 #e51d35}.standings-simple td.standings-rank{width:54px;color:#657184;text-align:left;font-weight:700}.standings-simple td.standings-team{text-align:left;font-weight:700;white-space:nowrap}.standings-simple td.standings-points{font-weight:900;color:#101827}.our-team-label{display:inline-block;margin-left:9px;padding:4px 6px;background:#e51d35;color:#fff;font-size:8px;font-weight:900;letter-spacing:.8px;vertical-align:middle}.standings-footnote{padding:13px 15px;border-top:1px solid #e8eaee;color:#89919d;font-size:9px;letter-spacing:.7px;font-weight:800;white-space:nowrap}
.partner-box{background:white;border:1px solid var(--line);padding:35px;min-height:180px;display:flex;flex-direction:column;justify-content:center}.partner-box h3{font:800 34px 'Barlow Condensed';margin:12px 0;text-transform:uppercase}.status{font-size:9px;letter-spacing:1.5px;color:var(--red);font-weight:900}
.prose{max-width:850px;font-size:14px;line-height:1.9;color:#4d5864}.source{font-size:11px;color:var(--muted);margin-top:22px}
footer{background:#050f1e;color:white;padding:55px 7% 25px}.footer-top{display:grid;grid-template-columns:2fr 1fr 1fr;gap:35px;padding-bottom:38px;border-bottom:1px solid #ffffff22}.footer-brand{font:900 38px 'Barlow Condensed'}.footer-copy{font-size:12px;line-height:1.8;color:#aab7c8;max-width:380px}.footer-col b{font-size:10px;letter-spacing:2px;color:#e94a54}.footer-col a,.footer-col span{display:block;font-size:12px;color:#c1cad5;margin-top:13px}.footer-bottom{display:flex;justify-content:space-between;gap:20px;flex-wrap:wrap;padding-top:22px;font-size:10px;color:#91a0b2}.footer-bottom a{color:white;font-weight:800}
.admin-wrap{max-width:1050px;margin:45px auto;padding:0 20px}.admin-box{background:white;padding:26px;margin:16px 0}.admin-box h3{font:800 30px 'Barlow Condensed';margin:0 0 15px}.admin-box input,.admin-box textarea,.admin-box select{width:100%;padding:13px;margin:6px 0;border:1px solid var(--line);font:13px Inter}.admin-box textarea{min-height:100px}.admin-list{padding:12px 0;border-bottom:1px solid var(--line);font-size:13px;display:flex;justify-content:space-between;gap:15px}.flash{background:#fff0f0;color:#a3131d;padding:12px;margin:12px 0;font-size:12px}
.settings-app{max-width:920px;margin:34px auto 80px;padding:0 22px;color:#172033}.settings-top{display:flex;justify-content:space-between;align-items:center;gap:20px;padding:28px 0 24px}.settings-kicker{font-size:10px;letter-spacing:2px;font-weight:900;color:var(--red)}.settings-top h1{font:800 42px/1 'Inter';margin:9px 0}.settings-top p{color:#77808d;font-size:13px;margin:8px 0}.settings-logout{background:#fff;border:1px solid #e3e6eb;border-radius:12px;padding:12px 16px;font-size:12px;font-weight:800}.settings-summary{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:8px 0 32px}.settings-summary div{background:#fff;border:1px solid #e8ebef;border-radius:15px;padding:17px}.settings-summary strong{display:block;font-size:25px}.settings-summary span{font-size:9px;letter-spacing:1px;color:#7d8794;font-weight:900}.settings-heading{font-size:10px;font-weight:900;letter-spacing:2px;color:#7b8491;margin:0 0 12px 5px}.settings-group{display:grid;gap:10px}.setting-card{background:#fff;border:1px solid #e7eaf0;border-radius:16px;overflow:hidden;box-shadow:0 3px 12px #07172d08}.setting-card summary{list-style:none;cursor:pointer;display:flex;align-items:center;gap:14px;padding:18px}.setting-card summary::-webkit-details-marker{display:none}.setting-icon{width:42px;height:42px;border-radius:13px;background:#f1f3f6;display:grid;place-items:center;font-size:19px;flex:none}.setting-label{display:grid;gap:4px;flex:1;min-width:0}.setting-label b{font-size:14px}.setting-label small{font-size:11px;color:#7c8693;line-height:1.4}.setting-arrow{font-size:20px;color:#8c95a1;transition:transform .2s}.setting-card[open] .setting-arrow{transform:rotate(180deg)}.setting-content{padding:5px 20px 22px 76px;border-top:1px solid #eff1f4}.setting-content form{padding-top:17px}.setting-content label{display:block;font-size:11px;font-weight:800;color:#566171;margin:9px 0 3px}.setting-content input,.setting-content textarea{width:100%;padding:13px 14px;border:1px solid #e0e4e9;border-radius:10px;background:#fbfcfd;font:13px Inter;outline:none;margin:4px 0 8px}.setting-content input:focus,.setting-content textarea:focus{border-color:#e52b38;box-shadow:0 0 0 3px #e52b3812}.setting-content textarea{min-height:110px;resize:vertical}.settings-fields{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}.settings-four{grid-template-columns:repeat(4,minmax(0,1fr))}.settings-save{border:0;border-radius:10px;background:var(--navy);color:white;padding:13px 18px;font-size:12px;font-weight:900;cursor:pointer;margin-top:7px}.settings-save:hover{background:var(--red)}.settings-items{margin-top:15px;border-top:1px solid #edf0f3}.settings-item{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:13px 0;border-bottom:1px solid #edf0f3}.settings-item span{display:grid;gap:4px;min-width:0}.settings-item b{font-size:12px;overflow-wrap:anywhere}.settings-item small,.settings-hint{font-size:10px;color:#7e8895}.settings-delete{border:1px solid #f0d6d8;background:#fff7f7;color:#c52a35;border-radius:8px;padding:8px 11px;font-size:10px;font-weight:800;cursor:pointer}.settings-empty{font-size:12px;color:#89919c}.settings-footer{text-align:center;font-size:9px;line-height:2;letter-spacing:1.5px;color:#89919c;padding:30px 0}.settings-footer span{color:#e52b38;font-weight:900}.settings-app .flash{border-radius:10px}.settings-app form{margin:0}
@media(max-width:600px){.settings-app{margin:12px auto 50px;padding:0 13px}.settings-top{align-items:flex-start;padding:20px 2px}.settings-top h1{font-size:32px}.settings-top p{font-size:11px;max-width:220px}.settings-logout{padding:10px 12px;font-size:10px}.settings-summary{grid-template-columns:repeat(2,1fr);gap:8px;margin-bottom:25px}.settings-summary div{padding:13px;border-radius:12px}.settings-summary strong{font-size:22px}.setting-card{border-radius:13px}.setting-card summary{padding:14px 12px;gap:10px}.setting-icon{width:38px;height:38px;border-radius:11px}.setting-label b{font-size:12px}.setting-label small{font-size:10px}.setting-content{padding:4px 13px 18px}.settings-fields{grid-template-columns:1fr 1fr;gap:7px}.settings-four{grid-template-columns:repeat(2,minmax(0,1fr))}.setting-content input,.setting-content textarea{font-size:16px;padding:12px}.settings-save{width:100%;padding:14px}.settings-item{align-items:flex-start}.settings-delete{padding:8px}.settings-heading{margin-left:2px}}
.bulls-admin-bar{display:flex;align-items:center;justify-content:space-between;padding:12px 20px;background:rgba(3,7,18,.96);border-bottom:1px solid rgba(229,29,53,.18);position:sticky;top:0;z-index:100;backdrop-filter:blur(16px);min-height:62px;color:#fff}.bulls-admin-brand{font:700 20px 'Barlow Condensed',sans-serif;color:#e51d35;letter-spacing:1px}.bulls-admin-actions{display:flex;gap:18px;align-items:center}.bulls-admin-actions a{color:#94a3b8;font-size:13px}.bulls-admin-actions a:hover{color:#e51d35}.bulls-admin-layout{display:flex;min-height:calc(100vh - 62px);background:#030712;gap:0}.bulls-admin-sidebar{width:240px;flex:0 0 240px;position:sticky;top:62px;height:calc(100vh - 62px);overflow-y:auto;background:rgba(3,7,18,.96);border-right:1px solid rgba(229,29,53,.12);padding:20px 0;display:flex;flex-direction:column;gap:2px;border-radius:0}.bulls-admin-sidebar .side-label{padding:0 20px 18px;color:#e51d35;font-size:13px;font-weight:800;letter-spacing:.5px}.bulls-admin-sidebar a{display:block;padding:11px 20px;color:#94a3b8;font-size:13px;font-weight:600;border-left:3px solid transparent;transition:.2s}.bulls-admin-sidebar a:hover,.bulls-admin-sidebar a.active{background:rgba(229,29,53,.08);color:#e51d35;border-left-color:#e51d35}.bulls-admin-main{flex:1;min-width:0;padding:28px 26px 60px;overflow-x:auto;background:#030712;color:#e2e8f0}.bulls-admin-main .settings-app{max-width:1200px;margin:0 auto;padding:0;background:transparent}.bulls-admin-main .settings-top{padding:0 0 24px}.bulls-admin-main .settings-kicker{color:#e51d35;font-size:11px;font-weight:800;letter-spacing:2px}.bulls-admin-main .settings-top h1{color:#fff;font-size:30px;margin:5px 0}.bulls-admin-main .settings-top p{color:#94a3b8}.bulls-admin-main .settings-logout{display:none}.bulls-admin-main .settings-summary{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:16px;margin:0 0 30px}.bulls-admin-main .settings-summary>div{background:rgba(15,23,42,.72);border:1px solid rgba(229,29,53,.14);border-radius:14px;padding:20px;text-align:center;box-shadow:none}.bulls-admin-main .settings-summary strong{display:block;color:#e51d35;font:800 28px 'Barlow Condensed',sans-serif}.bulls-admin-main .settings-summary span{display:block;color:#94a3b8;font-size:10px;letter-spacing:1.3px;font-weight:800;margin-top:4px}.bulls-admin-main .settings-heading{color:#94a3b8;font-size:11px;letter-spacing:2px;font-weight:800;margin:0 0 14px}.bulls-admin-main .settings-group{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:18px;align-items:start}.bulls-admin-main .setting-card{display:block;overflow:hidden;background:rgba(15,23,42,.72);border:1px solid rgba(229,29,53,.14);border-radius:14px;box-shadow:none}.bulls-admin-main .setting-card>summary{list-style:none;cursor:default;display:flex;align-items:center;gap:12px;padding:17px 18px;background:rgba(229,29,53,.045);border-bottom:1px solid rgba(229,29,53,.12)}.bulls-admin-main .setting-card>summary::-webkit-details-marker{display:none}.bulls-admin-main .setting-icon{width:38px;height:38px;display:grid;place-items:center;border-radius:10px;background:rgba(229,29,53,.12);font-size:18px}.bulls-admin-main .setting-label b{display:block;color:#fff;font-size:15px}.bulls-admin-main .setting-label small{display:block;color:#94a3b8;font-size:11px;margin-top:3px}.bulls-admin-main .setting-arrow{display:none}.bulls-admin-main .setting-content{display:block!important;padding:18px}.bulls-admin-main label{display:block;color:#cbd5e1;font-size:11px;font-weight:700;margin:12px 0 6px}.bulls-admin-main input,.bulls-admin-main textarea{width:100%;background:#080f1e;color:#f8fafc;border:1px solid #263449;border-radius:8px;padding:11px 12px;font:inherit;font-size:13px;outline:none}.bulls-admin-main input:focus,.bulls-admin-main textarea:focus{border-color:#e51d35;box-shadow:0 0 0 3px rgba(229,29,53,.1)}.bulls-admin-main textarea{min-height:100px;resize:vertical}.bulls-admin-main .settings-fields{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}.bulls-admin-main .settings-save{margin-top:14px;border:0;border-radius:8px;padding:11px 16px;background:#e51d35;color:white;font-weight:800;font-size:12px;cursor:pointer}.bulls-admin-main .settings-save:hover{background:#c91830}.bulls-admin-main .settings-items{margin-top:15px;border-top:1px solid rgba(148,163,184,.14)}.bulls-admin-main .settings-item{display:flex;align-items:center;gap:8px;padding:12px 0;border-bottom:1px solid rgba(148,163,184,.12);min-width:0}.bulls-admin-main .settings-item>span{flex:1;min-width:0}.bulls-admin-main .settings-item b{display:block;color:#f8fafc;font-size:12px;overflow-wrap:anywhere}.bulls-admin-main .settings-item small{display:block;color:#94a3b8;font-size:10px;margin-top:3px}.bulls-admin-main .settings-edit-link,.bulls-admin-main .settings-delete{font-size:10px;font-weight:800;padding:7px 9px;border-radius:6px;white-space:nowrap}.bulls-admin-main .settings-edit-link{color:#fff;background:#1d4ed8}.bulls-admin-main .settings-delete{border:1px solid rgba(239,68,68,.3);background:rgba(239,68,68,.08);color:#f87171;cursor:pointer}.bulls-admin-main .settings-empty,.bulls-admin-main .settings-hint{color:#94a3b8;font-size:11px}.bulls-admin-main .settings-footer{color:#64748b;border-top:1px solid rgba(148,163,184,.12);margin-top:30px;padding-top:18px;font-size:10px;letter-spacing:1px}.bulls-admin-main .settings-footer span{color:#e51d35}.bulls-admin-main .flash{background:rgba(16,185,129,.1);border:1px solid rgba(16,185,129,.25);color:#6ee7b7;padding:12px 14px;border-radius:8px;margin-bottom:15px}
.league-admin-panel{background:#0f172a;border:1px solid rgba(229,29,53,.18);border-radius:13px;overflow:hidden;margin:20px 0}.league-admin-panel-head{display:flex;justify-content:space-between;align-items:center;padding:20px 22px;border-bottom:1px solid #263449}.league-admin-panel-head h3{margin:0;color:#fff;font:800 22px 'Barlow Condensed';letter-spacing:1px}.league-admin-panel-head span{font-size:10px;color:#94a3b8;font-weight:900;letter-spacing:1px}.league-admin-scroll{overflow-x:auto}.league-admin-table{width:100%;min-width:850px;border-collapse:collapse;color:#e2e8f0;font-size:12px}.league-admin-table th{height:48px;padding:0 13px;text-align:center;color:#94a3b8;background:#111e33;border-bottom:1px solid #263449;font-size:10px;letter-spacing:1px}.league-admin-table th:nth-child(2),.league-admin-table td:nth-child(2){text-align:left}.league-admin-table td{height:58px;padding:0 13px;text-align:center;border-bottom:1px solid #263449;font-variant-numeric:tabular-nums}.league-admin-table tbody tr:last-child td{border-bottom:0}.league-admin-table tbody tr:hover{background:#17243a}.league-admin-table tbody tr.league-admin-bulls{background:rgba(229,29,53,.13)}.league-admin-table tbody tr.league-admin-bulls td:first-child{box-shadow:inset 3px 0 #e51d35}.league-admin-table td.league-admin-team{font-weight:800;white-space:nowrap}.league-admin-team small{display:inline-block;margin-left:8px;padding:3px 5px;background:#e51d35;color:#fff;font-size:8px;letter-spacing:.7px}.league-admin-table td b{color:#fff;font-size:13px}.league-admin-actions{display:flex;align-items:center;justify-content:center;gap:7px}.league-admin-actions form{margin:0}.league-admin-actions .settings-edit-link,.league-admin-actions .settings-delete{display:inline-block;padding:8px 11px;border-radius:8px;font-size:10px;font-weight:900;white-space:nowrap}.league-admin-empty{text-align:center!important;color:#94a3b8;height:90px!important}
.admin-module-card,.admin-module-list{background:rgba(15,23,42,.72);border:1px solid rgba(229,29,53,.14);border-radius:14px;padding:22px;margin:0 0 18px}.admin-module-card label{display:block;color:#cbd5e1;font-size:11px;font-weight:700;margin:12px 0 6px}.admin-module-card input,.admin-module-card textarea,.admin-module-card select{width:100%;background:#080f1e;color:#f8fafc;border:1px solid #263449;border-radius:8px;padding:11px 12px;font:inherit;font-size:13px}.admin-module-card textarea{min-height:100px}.admin-module-list h3{color:#fff;font:800 22px "Barlow Condensed";display:flex;justify-content:space-between}.admin-module-list article{display:flex;justify-content:space-between;align-items:center;gap:14px;padding:15px 0;border-top:1px solid #263449}.admin-module-list article b{color:#fff}.admin-module-list article p{color:#cbd5e1;font-size:12px;white-space:pre-wrap}.admin-module-list article small,.admin-module-empty{color:#94a3b8;font-size:11px}.admin-module-empty{padding:25px 0}@media(max-width:900px){.bulls-admin-main .settings-summary{grid-template-columns:repeat(2,minmax(0,1fr))}.bulls-admin-main .settings-group{grid-template-columns:1fr}}@media(max-width:600px){.bulls-admin-bar{padding:11px 13px}.bulls-admin-brand{font-size:17px}.bulls-admin-actions{gap:10px}.bulls-admin-actions a{font-size:11px}.bulls-admin-layout{display:block}.bulls-admin-sidebar{position:sticky;top:62px;width:100%;height:auto;display:flex;flex-direction:row;gap:3px;overflow-x:auto;overflow-y:hidden;padding:8px 10px;border-right:0;border-bottom:1px solid rgba(229,29,53,.15);scrollbar-width:thin}.bulls-admin-sidebar .side-label{display:none}.bulls-admin-sidebar a{flex:0 0 auto;white-space:nowrap;padding:10px 12px;border-left:0;border-radius:7px;font-size:11px}.bulls-admin-sidebar a.active,.bulls-admin-sidebar a:hover{border-left:0;background:rgba(229,29,53,.1)}.bulls-admin-main{padding:19px 12px 45px}.bulls-admin-main .settings-top h1{font-size:25px}.bulls-admin-main .settings-summary{gap:9px}.bulls-admin-main .settings-summary>div{padding:14px 8px}.bulls-admin-main .settings-summary strong{font-size:24px}.bulls-admin-main .settings-item{flex-wrap:wrap}.bulls-admin-main .settings-item>span{flex-basis:100%}.bulls-admin-main .settings-fields{grid-template-columns:1fr 1fr}.bulls-admin-main .setting-content{padding:13px}}.marquee-notice{position:fixed;inset:0;z-index:999;display:none;place-items:center;padding:18px;background:#020914c9;backdrop-filter:blur(7px)}.marquee-notice.show{display:grid;animation:noticeFade .35s ease}.notice-panel{width:min(820px,100%);min-height:410px;position:relative;display:grid;grid-template-columns:1fr 1fr;background:#07172d;color:white;box-shadow:0 25px 90px #0009;overflow:hidden;border:1px solid #ffffff28}.notice-photo{min-height:410px;background:linear-gradient(0deg,#07172d55,#07172d00),url('https://nfl.com.np/img/clubs/DBFC/DBFC-instagram-2.webp') center 22%/cover}.notice-copy{padding:48px 38px;display:flex;flex-direction:column;justify-content:center}.notice-kicker{font-size:10px;font-weight:900;letter-spacing:3px;color:#ff5964}.notice-copy h2{font:900 clamp(48px,7vw,76px)/.82 'Barlow Condensed';margin:18px 0;text-transform:uppercase}.notice-copy p{font-size:12px;line-height:1.8;color:#c3cedb}.notice-marquee{overflow:hidden;white-space:nowrap;background:#e52b38;color:white;padding:11px 0;font:900 12px 'Barlow Condensed';letter-spacing:2px;margin-top:15px}.notice-marquee span{display:inline-block;padding-left:100%;animation:noticeScroll 15s linear infinite}.notice-close{position:absolute;right:14px;top:12px;border:1px solid #ffffff66;background:#07172d;color:white;width:36px;height:36px;font-size:22px;cursor:pointer}.notice-actions{display:flex;gap:10px;flex-wrap:wrap;margin-top:12px}.notice-actions .btn{margin-top:0}.notice-dismiss{background:transparent;color:#d3dbe5;border:1px solid #ffffff55;padding:14px 17px;font-size:9px;font-weight:900;letter-spacing:1px;cursor:pointer}@keyframes noticeScroll{to{transform:translateX(-100%)}}@keyframes noticeFade{from{opacity:0}to{opacity:1}}@media(max-width:650px){.notice-panel{grid-template-columns:1fr;max-width:430px}.notice-photo{min-height:210px}.notice-copy{padding:28px 25px}.notice-copy h2{font-size:58px}}
@media(max-width:800px){.nav{min-height:70px}.menu-toggle{display:block}.navlinks{display:none;position:absolute;top:70px;left:0;right:0;background:var(--navy);padding:18px 6%;flex-direction:column;align-items:flex-start}.navlinks.open{display:flex}.navlinks a{padding:10px 0}.hero{min-height:570px;padding:10% 7%}.grid,.grid.two,.split,.footer-top{grid-template-columns:1fr}.section{padding:60px 6%}.section-head{display:block}.statbar{grid-template-columns:1fr}.stat{border-right:0;border-bottom:1px solid #ffffff22}.fixture{align-items:flex-start;flex-direction:column}.fixture span{text-align:left}.topline{font-size:8px}.brand{font-size:21px}}
"""
BASE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#07172d"><meta name="description" content="Dharan Bulls FC — the pride of Dharan, Koshi Province. Official club information, squad, news and Nepal Football League updates."><title>{{ title }} | Dharan Bulls FC</title><link rel="icon" type="image/jpeg" href="https://nfl.com.np/img/clubs/DBFC.webp"><style>""" + CSS + """</style></head><body>
<div class="topline"><span>OFFICIAL CLUB WEBSITE · DHARAN, KOSHI, NEPAL</span><span>NAVY · RED · WHITE</span></div>
<header><nav class="nav"><a class="brand" href="/"><img class="club-logo" src="https://nfl.com.np/img/clubs/DBFC.webp" alt="Dharan Bulls FC official crest"><span>DHARAN BULLS FC</span></a><button class="menu-toggle" onclick="document.querySelector('.navlinks').classList.toggle('open')">MENU ☰</button><div class="navlinks"><a class="{{ 'active' if active=='home' else '' }}" href="/">HOME</a><a class="{{ 'active' if active=='club' else '' }}" href="/club">CLUB</a><a class="{{ 'active' if active=='team' else '' }}" href="/team">TEAM</a><a class="{{ 'active' if active=='matches' else '' }}" href="/matches">MATCHES</a><a class="{{ 'active' if active=='news' else '' }}" href="/news">NEWS</a><a class="{{ 'active' if active=='gallery' else '' }}" href="/gallery">GALLERY</a><a class="{{ 'active' if active=='partners' else '' }}" href="/partners">PARTNERS</a><a class="{{ 'active' if active=='contact' else '' }}" href="/contact">CONTACT</a></div></nav></header>
{{ body|safe }}
<footer><div class="footer-top"><div><div class="footer-brand">DHARAN BULLS FC</div><p class="footer-copy">One city. One club. One ambition. Representing Dharan and the spirit of Koshi Province on the national football stage.</p><span class="status">NAVY · RED · WHITE</span></div><div class="footer-col"><b>EXPLORE</b><a href="/club">About the Club</a><a href="/team">First Team</a><a href="/matches">Fixtures</a><a href="/news">Club News</a><a href="/gallery">Photo Gallery</a></div><div class="footer-col"><b>OFFICIAL INFORMATION</b><a href="/partners">Partners & Sponsors</a><a href="https://nfl.com.np/clubs/dharan-bulls-fc/" target="_blank" rel="noopener">Nepal Football League ↗</a><span>Digital platform by <strong>UUCC</strong></span></div></div><div class="footer-bottom"><span>© 2026 DHARAN BULLS FC. ALL RIGHTS RESERVED.</span><span>WEBSITE & DIGITAL PLATFORM BY <a href="https://uucc.org.np" target="_blank" rel="noopener">UUCC — UNITED UTILITY & COMPUTING COMPANY</a></span></div></footer><script>
(function(){
  document.addEventListener('contextmenu',function(e){e.preventDefault();});
  document.addEventListener('keydown',function(e){
    var k=(e.key||'').toLowerCase();
    if(e.key==='F12'||(e.ctrlKey&&e.shiftKey&&['i','j','c'].includes(k))||(e.ctrlKey&&k==='u')){
      e.preventDefault();e.stopPropagation();return false;
    }
  },true);
})();
</script>
</body></html>"""

def page(title, active, body):
    return render_template_string(BASE, title=title, active=active, body=body)

def rows(query, args=()):
    con = db()
    result = con.execute(query, args).fetchall()
    con.close()
    return result

@app.route("/contact", methods=["GET","POST"])
def contact():
    if request.method == "POST":
        name=request.form.get("name","").strip()
        email=request.form.get("email","").strip()
        subject=request.form.get("subject","").strip()
        message=request.form.get("message","").strip()
        if not name or not email or not message or len(message)>5000:
            flash("Please complete all required fields. Message must be under 5,000 characters.")
        else:
            con=db()
            con.execute("INSERT INTO contact_messages(name,email,subject,message) VALUES(?,?,?,?)",(name,email,subject,message))
            con.commit()
            con.close()
            flash("Thank you. Your message has been received by Dharan Bulls FC.")
            return redirect("/contact")
    body=render_template_string("""<section class="page-hero"><div class="crumb">HOME / CONTACT</div><div class="eyebrow">GET IN TOUCH WITH THE HERD</div><h1 class="page-title">LET'S<br>TALK.</h1></section><section class="section"><div class="section-head"><div><div class="eyebrow">CONTACT DHARAN BULLS FC</div><h2>SEND US A MESSAGE.</h2></div><p class="section-intro">For club enquiries, partnerships, media, supporters and general information, use the form below.</p></div>{% for msg in get_flashed_messages() %}<div class="flash">{{msg}}</div>{% endfor %}<form method="post" class="contact-form"><div class="contact-fields"><div><label>Your name *</label><input name="name" autocomplete="name" required maxlength="120"></div><div><label>Email address *</label><input name="email" type="email" autocomplete="email" required maxlength="200"></div></div><label>Subject</label><input name="subject" maxlength="180" placeholder="What is your enquiry about?"><label>Message *</label><textarea name="message" required maxlength="5000" rows="7" placeholder="Write your message..."></textarea><button class="btn dark" type="submit">SEND MESSAGE ↗</button></form></section>""")
    return page("Contact", "contact", body)

@app.get("/")
def home():
    players = rows("SELECT * FROM players ORDER BY id")
    news = rows("SELECT * FROM club_news ORDER BY id DESC LIMIT 3")
    marquee_rows = rows("SELECT * FROM marquee_settings WHERE id=1")
    marquee = marquee_rows[0] if marquee_rows else {}
    body = render_template_string("""
    <section class="hero"><div class="hero-content"><div class="eyebrow">THE PRIDE OF DHARAN · KOSHI, NEPAL</div><h1>FEAR<br>THE HERD.</h1><p>A new force from eastern Nepal. Rooted in our city, united by our people, and ready for the national stage.</p><a class="btn" href="/club">DISCOVER THE CLUB ↗</a> <a class="btn outline" href="/team">MEET THE TEAM ↗</a></div></section>
    <div style="background:#e52b38;color:#fff;padding:11px 0;font:900 13px Barlow Condensed;letter-spacing:2px"><marquee behavior="scroll" direction="left" scrollamount="6">{{marquee.ticker_text}}</marquee></div>
    <div class="ticker"><span>DHARAN BULLS FC</span><span>ONE CITY · ONE CLUB</span><span>THE HERD IS HERE</span></div>
    <section class="section nfl-countdown-feature" style="position:relative;overflow:hidden;background:#07172d;color:#fff;padding:clamp(38px,7vw,82px) clamp(20px,5vw,64px);margin:0">
      <div style="position:absolute;inset:0;pointer-events:none;background:radial-gradient(circle at 85% 15%,#e52b383d,transparent 35%),linear-gradient(115deg,transparent 50%,#ffffff08 50%)"></div>
      <div style="position:relative;max-width:1100px;margin:auto;text-align:center">
        <div style="font:900 clamp(22px,4vw,38px)/1.05 'Barlow Condensed',sans-serif;letter-spacing:2px;color:#ff5360">EXTREME NEPAL FOOTBALL LEAGUE · SEASON ONE</div>
        <h2 style="font:900 clamp(28px,4.5vw,48px)/1 'Barlow Condensed',sans-serif;letter-spacing:0;margin:12px 0 24px;color:#fff">THE COUNTDOWN TO KICK-OFF.</h2>
        <p style="font:600 12px Inter,sans-serif;letter-spacing:2px;color:#c4ceda;margin:0 0 28px">EXTREME NEPAL FOOTBALL LEAGUE · 13 FEBRUARY 2027</p>
        <div class="countdown" data-countdown="2027-02-13T00:00:00+05:45" style="max-width:850px;margin:0 auto 25px;gap:clamp(7px,2vw,16px)">
          <div style="border:1px solid #ffffff24;background:#ffffff0d;padding:clamp(15px,3vw,28px) 8px"><strong data-days style="color:#fff">---</strong><span style="color:#ff5360">DAYS</span></div>
          <div style="border:1px solid #ffffff24;background:#ffffff0d;padding:clamp(15px,3vw,28px) 8px"><strong data-hours style="color:#fff">--</strong><span style="color:#ff5360">HOURS</span></div>
          <div style="border:1px solid #ffffff24;background:#ffffff0d;padding:clamp(15px,3vw,28px) 8px"><strong data-minutes style="color:#fff">--</strong><span style="color:#ff5360">MINUTES</span></div>
          <div style="border:1px solid #ffffff24;background:#ffffff0d;padding:clamp(15px,3vw,28px) 8px"><strong data-seconds style="color:#fff">--</strong><span style="color:#ff5360">SECONDS</span></div>
        </div>
        <a class="btn" href="/matches">EXPLORE MATCH CENTRE ↗</a>
      </div>
    </section>
    <section class="section"><div class="section-head"><div><div class="eyebrow">A NEW CHAPTER BEGINS</div><h2>OUR CLUB.<br>OUR CITY.</h2></div><p class="section-intro">Dharan Bulls FC represents Dharan, Koshi Province, in the inaugural Nepal Football League. A club identity built around pride, courage and togetherness.</p></div><div class="statbar"><div class="stat"><strong>13 FEB</strong><span>NFL SEASON ONE KICK-OFF · 2027</span></div><div class="stat"><strong>KOSHI</strong><span>OUR PROVINCE</span></div><div class="stat"><strong>DBFC</strong><span>OUR BADGE · OUR PRIDE</span></div></div></section>
    <section class="section dark"><div class="section-head"><div><div class="eyebrow">THE MARQUEE SIGNING</div><h2>ONE OF OUR OWN.</h2></div><a class="btn" href="/team">FULL SQUAD ↗</a></div><div class="grid two"><article class="player-card kiran"><span class="tag">CONFIRMED MARQUEE PLAYER</span><h3>{{marquee.player_name}}</h3><p>{{marquee.player_position}}</p></article><div class="card"><div class="number">01 / THE FIRST TEAM</div><h3>THE SQUAD STORY STARTS HERE.</h3><p>{{marquee.description}}</p><a class="text-link" href="/team">VIEW CONFIRMED PLAYER ↗</a></div></div></section>
    <section class="section"><div class="section-head"><div><div class="eyebrow">LATEST FROM THE CLUB</div><h2>THE BULLS<br>REPORT.</h2></div><a class="btn dark" href="/news">ALL NEWS ↗</a></div><div class="grid">{% for n in news %}<article class="news-card card"><div class="news-meta">{{n.date}} · OFFICIAL UPDATE</div><h3>{{n.title}}</h3><p>{{n.body}}</p><a class="text-link" href="/news/{{n.id}}">READ STORY ↗</a></article>{% endfor %}</div></section>
    <section class="section light"><div class="split"><div><div class="eyebrow">THE ROAD TO SEASON ONE</div><h2>THE NEXT<br>CHAPTER.</h2><p class="section-intro">The inaugural Nepal Football League season is scheduled to kick off on 13 February 2027. Fixture details will be published after official confirmation.</p><a class="btn dark" href="/matches">MATCH CENTRE ↗</a></div><div class="split-photo"></div></div></section>
    <section class="section"><div class="eyebrow">FRANCHISE OWNERSHIP · REPORTED PARTNERS</div><h2>THE PEOPLE<br>BEHIND THE BID.</h2><p class="prose">Dharan Bulls FC is owned by Himalaya Television Network through Himalaya Sports. Actor Dayahang Rai and former footballer Kendra Limbu are reported as co-owners.</p><div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,245px),1fr));gap:18px;margin-top:30px"><article style="background:#07172d;color:#fff;overflow:hidden"><img src="https://www.himalayatv.com/wp-content/uploads/2026/11/dharan-himalaya-sports.png" alt="Himalaya Sports feature image from its Dharan Bulls ownership announcement" style="width:100%;height:260px;object-fit:cover;object-position:center"><div style="padding:22px"><div class="eyebrow" style="color:#ef4651">FRANCHISE OWNER</div><h3 style="font:900 30px 'Barlow Condensed';margin:8px 0">HIMALAYA SPORTS</h3><p style="color:#c3cedb;font-size:13px;line-height:1.7">Himalaya Television Network · Dharan franchise</p></div></article><article style="background:#07172d;color:#fff;overflow:hidden"><img src="https://commons.wikimedia.org/wiki/Special:FilePath/Dayahang_Rai_at_ITF_%28cropped%29.jpg" alt="Dayahang Rai" style="width:100%;height:260px;object-fit:cover;object-position:center 25%"><div style="padding:22px"><div class="eyebrow" style="color:#ef4651">CO-OWNER</div><h3 style="font:900 30px 'Barlow Condensed';margin:8px 0">DAYAHANG RAI</h3><p style="color:#c3cedb;font-size:13px;line-height:1.7">Actor · Reported co-owner of the Dharan franchise</p><p style="font-size:10px;color:#aab7c8">PHOTO: NIRMAL DULAL · CC BY-SA 4.0</p></div></article><article style="background:#07172d;color:#fff;overflow:hidden"><img src="https://encrypted-tbn0.gstatic.com/images?q=tbn:ANd9GcTTLAiI-u7RGKrNg7Do3xtyw6EMjPR0Q32V1CQ8Xho3L8No6ev4ncG_xpU&amp;s=10" alt="Kendra Limbu, reported Dharan Bulls FC franchise partner" loading="lazy" style="width:100%;height:260px;object-fit:cover;object-position:center 25%"><div style="padding:22px"><div class="eyebrow" style="color:#ef4651">CO-OWNER</div><h3 style="font:900 30px 'Barlow Condensed';margin:8px 0">KENDRA LIMBU</h3><p style="color:#c3cedb;font-size:13px;line-height:1.7">Former footballer · Reported co-owner of the Dharan franchise</p><p style="font-size:10px;color:#aab7c8">Verified portrait not located in available source material.</p></div></article></div><p class="source" style="margin-top:22px">Source: <a href="https://www.himalayatv.com/2026/11/28/104496/" target="_blank" rel="noopener">Himalaya Television · 28 November 2026 ↗</a> · <a href="https://english.onlinekhabar.com/dharan-birgunj-surkhet-nepal-football-league.html" target="_blank" rel="noopener">OnlineKhabar · 27 November 2026 ↗</a></p></section>
    <div class="marquee-notice" id="marqueeNotice" role="dialog" aria-modal="true" aria-label="Marquee player announcement"><div class="notice-panel"><button class="notice-close" type="button" aria-label="Close announcement" onclick="closeMarqueeNotice()">×</button><div class="notice-photo" role="img" aria-label="Dharan Bulls marquee player announcement" style="background-image:linear-gradient(0deg,#07172d55,#07172d00),url('{{marquee.image_url}}')"></div><div class="notice-copy"><div class="notice-kicker">DHARAN BULLS FC · PLAYER REGISTRATION OPEN</div><h2>YOUR JOURNEY STARTS HERE.</h2><div class="tag">PLAYER REGISTRATION NOW OPEN</div><p>Want to represent Dharan Bulls FC? Player registration is now open. Submit your details through the official club registration form.</p><div class="notice-actions"><a class="btn" href="https://forms.gle/9dFZkgiCrvEzcNHC7" target="_blank" rel="noopener noreferrer">REGISTER NOW ↗</a><a class="notice-dismiss" href="/team" style="text-decoration:none;display:inline-flex;align-items:center">MEET THE SQUAD</a><button class="notice-dismiss" type="button" onclick="closeMarqueeNotice()">CLOSE NOTICE</button></div></div><div class="notice-marquee"><span>DHARAN BULLS FC · {{marquee.player_name}} · CONFIRMED MARQUEE PLAYER · THE HERD IS HERE · </span></div></div></div><script>(function(){var notice=document.getElementById("marqueeNotice");if(!notice)return;var key="dbfc-registration-popup-dismissed";window.closeMarqueeNotice=function(){notice.classList.remove("show");try{sessionStorage.setItem(key,"1")}catch(e){}};try{if(!sessionStorage.getItem(key))window.setTimeout(function(){notice.classList.add("show")},900)}catch(e){window.setTimeout(function(){notice.classList.add("show")},900)}notice.addEventListener("click",function(e){if(e.target===notice)window.closeMarqueeNotice()});document.addEventListener("keydown",function(e){if(e.key==="Escape")window.closeMarqueeNotice()})})();</script><script>(function(){var box=document.querySelector('.nfl-countdown-feature [data-countdown]');if(!box)return;var end=new Date(box.getAttribute('data-countdown')).getTime();function tick(){var left=end-Date.now();if(left<=0){box.innerHTML='<div class="countdown-ended">EXTREME NEPAL FOOTBALL LEAGUE SEASON ONE HAS KICKED OFF</div>';return}var v={days:Math.floor(left/86400000),hours:Math.floor(left%86400000/3600000),minutes:Math.floor(left%3600000/60000),seconds:Math.floor(left%60000/1000)};Object.keys(v).forEach(function(k){var n=box.querySelector('[data-'+k+']');if(n)n.textContent=k==='days'?v[k]:String(v[k]).padStart(2,'0')})}tick();window.setInterval(tick,1000)})();</script>
    """, news=news, marquee=marquee)
    return page("Home", "home", body)

@app.get("/club")
def club():
    body = """<section class="page-hero"><div class="crumb">HOME / THE CLUB</div><div class="eyebrow">ROOTED IN DHARAN · REPRESENTING KOSHI</div><h1 class="page-title">MORE THAN<br>A FOOTBALL CLUB.</h1></section>
    <section class="section"><div class="split"><div><div class="eyebrow">OUR IDENTITY</div><h2>BORN FROM<br>OUR CITY.</h2><p class="prose">Dharan Bulls FC is a new franchise from Dharan, Koshi Province, competing in Season One of the Nepal Football League. The club brings the city's football identity to a national stage.</p><p class="prose">Our official club colours are Navy, Red and White — a visual identity that stands for strength, energy and unity.</p></div><div class="split-photo"></div></div></section>
    <section class="venue-feature" style="margin:55px 0 65px;background:#07172d;color:white;display:grid;grid-template-columns:1.15fr 1fr;min-height:330px;overflow:hidden"><img src="https://www.goalnepal.com/uploads/photoGalleries/images/184111582292715.JPG" alt="Football match at ANFA Technical Centre, Dharan" style="width:100%;height:100%;min-height:330px;object-fit:cover"><div style="padding:35px;align-self:center"><div class="eyebrow">OUR HOME GROUND</div><h2 style="font:900 clamp(38px,5vw,62px)/.9 'Barlow Condensed';margin:15px 0;text-transform:uppercase">ANFA TECHNICAL CENTRE, DHARAN.</h2><p style="color:#c3cedb;font-size:13px;line-height:1.8">Dharan-17, Sunsari, Koshi Province. The venue image shows football action at the ANFA Technical Centre in Dharan.</p><p style="font-size:10px;color:#aab7c8">PHOTO: GOALNEPAL · ANFA ACADEMY DHARAN MATCH COVERAGE</p></div></section>
    <section class="section dark"><div class="eyebrow">OUR COLOURS</div><h2>THE BULLS IDENTITY.</h2><div class="grid"><div class="card"><div style="height:85px;background:#07172d"></div><h3>NAVY</h3><p>Our foundation colour.</p></div><div class="card"><div style="height:85px;background:#e52b38"></div><h3>RED</h3><p>Our energy and determination.</p></div><div class="card"><div style="height:85px;background:#fff"></div><h3>WHITE</h3><p>Our clarity and unity.</p></div></div></section>
    <section class="section"><div class="eyebrow">FRANCHISE OWNERSHIP · REPORTED PARTNERS</div><h2>THE PEOPLE<br>BEHIND THE BID.</h2><p class="prose">Dharan Bulls FC was awarded to Himalaya Television Network's sports arm, Himalaya Sports. Actor Dayahang Rai and former footballer Kendra Limbu are also reported as partners in the Dharan franchise.</p><div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,245px),1fr));gap:18px;margin-top:30px"><article style="background:#07172d;color:#fff;overflow:hidden"><img src="https://www.himalayatv.com/wp-content/uploads/2026/11/dharan-himalaya-sports.png" alt="Himalaya Sports and Dharan franchise feature image" style="width:100%;height:260px;object-fit:cover"><div style="padding:22px"><div class="eyebrow" style="color:#ef4651">FRANCHISE OWNER</div><h3 style="font:900 30px 'Barlow Condensed';margin:8px 0">HIMALAYA SPORTS</h3><p style="color:#c3cedb;font-size:13px;line-height:1.7">Sports arm of Himalaya Television Network · Dharan franchise</p></div></article><article style="background:#07172d;color:#fff;overflow:hidden"><img src="https://commons.wikimedia.org/wiki/Special:FilePath/Dayahang_Rai_at_ITF_(cropped).jpg" alt="Dayahang Rai" style="width:100%;height:260px;object-fit:cover;object-position:center 25%"><div style="padding:22px"><div class="eyebrow" style="color:#ef4651">FRANCHISE PARTNER</div><h3 style="font:900 30px 'Barlow Condensed';margin:8px 0">DAYAHANG RAI</h3><p style="color:#c3cedb;font-size:13px;line-height:1.7">Actor · Reported partner in the Dharan franchise</p><p style="font-size:10px;color:#aab7c8">PHOTO: NIRMAL DULAL · CC BY-SA 4.0</p></div></article><article style="background:#07172d;color:#fff;overflow:hidden"><img src="https://encrypted-tbn0.gstatic.com/images?q=tbn:ANd9GcTTLAiI-u7RGKrNg7Do3xtyw6EMjPR0Q32V1CQ8Xho3L8No6ev4ncG_xpU&amp;s=10" alt="Kendra Limbu, reported Dharan Bulls FC franchise partner" loading="lazy" style="width:100%;height:260px;object-fit:cover;object-position:center 25%"><div style="padding:22px"><div class="eyebrow" style="color:#ef4651">FRANCHISE PARTNER</div><h3 style="font:900 30px 'Barlow Condensed';margin:8px 0">KENDRA LIMBU</h3><p style="color:#c3cedb;font-size:13px;line-height:1.7">Former footballer · Reported partner in the Dharan franchise</p><p style="font-size:10px;color:#aab7c8">Portrait supplied for the club website.</p></div></article></div><p class="source" style="margin-top:22px">Sources: <a href="https://www.himalayatv.com/2026/11/28/104496/" target="_blank" rel="noopener">Himalaya Television · 28 November 2026 ↗</a> · <a href="https://english.onlinekhabar.com/dharan-birgunj-surkhet-nepal-football-league.html" target="_blank" rel="noopener">OnlineKhabar · 27 November 2026 ↗</a></p></section>"""
    return page("The Club", "club", body)

@app.get("/team")
def team():
    players = rows("SELECT * FROM players ORDER BY id")
    body = render_template_string("""<section class="page-hero"><div class="crumb">HOME / TEAM</div><div class="eyebrow">THE MEN WHO REPRESENT OUR CITY</div><h1 class="page-title">MEET<br>THE HERD.</h1></section><section class="section"><div class="section-head"><div><div class="eyebrow">CONFIRMED PLAYER ANNOUNCEMENTS</div><h2>FIRST TEAM.</h2></div><p class="section-intro">Only officially confirmed player information is shown. More players will be added as the club announces its squad.</p></div><div class="grid">{% for p in players %}<article class="player-card">{% if p.name == "Kiran Chemjong" %}<img class="player-photo" src="https://nfl.com.np/img/clubs/DBFC/DBFC-instagram-2.webp" alt="Kiran Chemjong, Dharan Bulls FC marquee player">{% endif %}<span class="tag">{% if p.note %}MARQUEE PLAYER{% else %}FIRST TEAM{% endif %}</span><h3>{{p.name}}</h3><p>{{p.position or 'Position to be confirmed'}} · {{p.number if p.number and p.number != '—' else 'NUMBER TBA'}}</p><p>{{p.note}}</p></article>{% else %}<div class="card"><h3>PLAYER ANNOUNCEMENTS SOON</h3></div>{% endfor %}</div></section>""", players=players)
    return page("First Team", "team", body)

@app.get("/matches")
def matches():
    fixtures = rows("SELECT * FROM club_fixtures ORDER BY id")
    table = rows("SELECT * FROM standings ORDER BY points DESC, (gf-ga) DESC, gf DESC, team COLLATE NOCASE ASC")
    auction_rows = rows("SELECT * FROM auction_settings WHERE id=1")
    auction = auction_rows[0] if auction_rows else None
    auction_live = False
    if auction and auction["deadline"]:
        try:
            auction_live = datetime.strptime(auction["deadline"], "%Y-%m-%dT%H:%M").replace(tzinfo=ZoneInfo("Asia/Kathmandu")) > datetime.now(ZoneInfo("Asia/Kathmandu"))
        except ValueError:
            auction_live = False
    body = render_template_string("""<section class="page-hero"><div class="crumb">HOME / MATCH CENTRE</div><div class="eyebrow">THE ROAD TO GLORY</div><h1 class="page-title">MATCH<br>CENTRE.</h1></section>
    <section class="section"><div class="eyebrow">NEPAL FOOTBALL LEAGUE · SEASON ONE</div><h2>SEASON COUNTDOWN.</h2><p class="section-intro">The inaugural season is scheduled to kick off on 13 February 2027.</p><div class="countdown" data-countdown="2027-02-13T00:00:00+05:45"><div><strong data-days>---</strong><span>DAYS</span></div><div><strong data-hours>--</strong><span>HOURS</span></div><div><strong data-minutes>--</strong><span>MINUTES</span></div><div><strong data-seconds>--</strong><span>SECONDS</span></div></div>
    {% if auction_live %}<div class="auction-panel" id="auction-countdown"><div class="eyebrow">THE PLAYER AUCTION</div><h2>{{auction.title}}</h2><p class="section-intro">Countdown to the scheduled auction closing time.</p><div class="countdown" data-countdown="{{auction.deadline}}+05:45"><div><strong data-days>---</strong><span>DAYS</span></div><div><strong data-hours>--</strong><span>HOURS</span></div><div><strong data-minutes>--</strong><span>MINUTES</span></div><div><strong data-seconds>--</strong><span>SECONDS</span></div></div></div>{% endif %}
    <div class="auction-date-note"><div class="eyebrow">CONFIRMED AUCTION DATE</div><h3>26 DECEMBER 2026</h3><p class="section-intro">Nepal time (NPT). The exact start time has not been confirmed here.</p></div>
    <div class="auction-panel" id="player-registration"><div class="eyebrow">PLAYER REGISTRATION · OFFICIAL SCHEDULE</div><h2>REGISTRATION OPENS.</h2><p class="section-intro">Player registration starts on 11 December 2026 at 5:00 PM Nepal Time (NPT).</p><div class="countdown" data-registration-countdown="2026-12-11T17:00:00+05:45"><div><strong data-days>---</strong><span>DAYS</span></div><div><strong data-hours>--</strong><span>HOURS</span></div><div><strong data-minutes>--</strong><span>MINUTES</span></div><div><strong data-seconds>--</strong><span>SECONDS</span></div></div><p class="source">Dharan Bulls FC player registration is now open. Submit your details through the official club registration form.</p><a class="btn dark" href="https://forms.gle/9dFZkgiCrvEzcNHC7" target="_blank" rel="noopener noreferrer">REGISTER AS A PLAYER ↗</a><p class="source">Please complete all required fields in the registration form.</p></div>
    
    <div style="margin:-25px 0 65px">
      <div class="eyebrow">DHARAN STADIUM · PHOTO ARCHIVE</div>
      <h2 style="font:900 clamp(34px,5vw,58px)/.95 'Barlow Condensed';margin:12px 0 22px">A CLOSER LOOK AT OUR HOME.</h2>
      <div style="display:grid;grid-template-columns:1.2fr 1fr 1fr;gap:12px">
        <img src="https://www.goalnepal.com/uploads/photoGalleries/images/184111582292715.JPG" alt="Dharan Stadium grandstand and football pitch, GoalNepal photo archive" style="width:100%;height:245px;object-fit:cover">
        <img src="https://goalnepal.com/uploads/photoGalleries/images/528421582292714.JPG" alt="Dharan Stadium football ground, GoalNepal photo archive" style="width:100%;height:245px;object-fit:cover">
        <img src="https://goalnepal.com/uploads/photoGalleries/images/840711582292719.JPG" alt="Dharan Stadium stands and pitch, GoalNepal photo archive" style="width:100%;height:245px;object-fit:cover">
      </div>
      <p style="font-size:10px;color:#7c8795;margin-top:10px">PHOTOS: GOALNEPAL · <a href="https://goalnepal.com/photo-galleries/1603" target="_blank" rel="noopener">ORIGINAL DHARAN STADIUM GALLERY ↗</a> · 22 FEBRUARY 2020</p>
    </div>
    <div class="section-head" style="margin-top:60px"><div><div class="eyebrow">NEPAL FOOTBALL LEAGUE · SEASON 01</div><h2>LEAGUE TABLE.</h2><p class="section-intro">All 10 confirmed clubs · Pre-season standings · Points will update as official results are recorded.</p></div></div>{% if table %}<div class="standings-board"><table class="standings-simple"><thead><tr><th>#</th><th class="standings-team-heading">TEAM</th><th>P</th><th>W</th><th>D</th><th>L</th><th>GF</th><th>GA</th><th>GD</th><th>PTS</th></tr></thead><tbody>{% for t in table %}<tr class="{% if t.team == 'Dharan Bulls FC' %}bulls-row{% endif %}"><td class="standings-rank">{{loop.index}}</td><td class="standings-team">{{t.team}}{% if t.team == 'Dharan Bulls FC' %}<span class="our-team-label">OUR CLUB</span>{% endif %}</td><td>{{t.played}}</td><td>{{t.won}}</td><td>{{t.drawn}}</td><td>{{t.lost}}</td><td>{{t.gf}}</td><td>{{t.ga}}</td><td>{{t.gf-t.ga}}</td><td class="standings-points">{{t.points}}</td></tr>{% endfor %}</tbody></table><div class="standings-footnote">P PLAYED · W WON · D DRAWN · L LOST · GF GOALS FOR · GA GOALS AGAINST · GD GOAL DIFFERENCE · PTS POINTS</div></div>{% else %}<div class="empty-table">OFFICIAL LEAGUE STANDINGS NOT PUBLISHED YET. TABLE WILL UPDATE WHEN VERIFIED RESULTS ARE ENTERED.</div>{% endif %}
    <div class="section-head" style="margin-top:65px"><div><div class="eyebrow">MATCH SCHEDULE</div><h2>FIXTURES & RESULTS.</h2></div></div><p class="section-intro">Fixture details are provisional and will be updated when the Nepal Football League officially confirms the schedule.</p>{% for m in fixtures %}<div class="fixture"><div><strong>DHARAN BULLS VS {{m.opponent}}</strong><div class="fixture-countdown" data-countdown="{{m.date}}"><span class="fixture-countdown-label">SCHEDULE TO BE CONFIRMED</span><div class="fixture-countdown-values"><b data-days>--</b>d <b data-hours>--</b>h <b data-minutes>--</b>m <b data-seconds>--</b>s</div></div></div><span>{{m.date[:10]}} · {{m.date[11:16]}} NST · {{m.venue}}</span></div>{% else %}<div class="empty-table">FIXTURES WILL BE ANNOUNCED OFFICIALLY.</div>{% endfor %}</section>
    <script>
(function () {
  function updateCountdown(box, deadline, kind) {
    if (!box || !deadline) return;
    var end = new Date(deadline).getTime();
    if (!Number.isFinite(end)) {
      box.innerHTML = '<div class="countdown-ended">SCHEDULE TO BE CONFIRMED</div>';
      return;
    }
    var left = end - Date.now();
    if (left <= 0) {
      if (kind === 'auction') {
        var panel = box.closest('#auction-countdown');
        if (panel) panel.remove();
      } else if (kind === 'registration') {
        box.innerHTML = '<div class="countdown-ended">PLAYER REGISTRATION IS OPEN</div>';
      } else if (kind === 'fixture') {
        box.innerHTML = '<div class="countdown-ended">MATCH KICK-OFF TIME REACHED</div>';
      } else {
        box.innerHTML = '<div class="countdown-ended">SEASON ONE HAS KICKED OFF</div>';
      }
      return;
    }
    var values = {
      days: Math.floor(left / 86400000),
      hours: Math.floor((left % 86400000) / 3600000),
      minutes: Math.floor((left % 3600000) / 60000),
      seconds: Math.floor((left % 60000) / 1000)
    };
    Object.keys(values).forEach(function (unit) {
      var node = box.querySelector('[data-' + unit + ']');
      if (node) node.textContent = unit === 'days' ? values[unit] : String(values[unit]).padStart(2, '0');
    });
  }
  function tick() {
    document.querySelectorAll('[data-countdown]').forEach(function (box) {
      updateCountdown(box, box.getAttribute('data-countdown'), box.closest('#auction-countdown') ? 'auction' : (box.classList.contains('fixture-countdown') ? 'fixture' : 'season'));
    });
    document.querySelectorAll('[data-registration-countdown]').forEach(function (box) {
      updateCountdown(box, box.getAttribute('data-registration-countdown'), 'registration');
    });
  }
  tick();
  window.setInterval(tick, 1000);
})();
</script>""", fixtures=fixtures, table=table, auction=auction, auction_live=auction_live)
    return page("Match Centre", "matches", body)

@app.get("/news")
def news():
    items = rows("SELECT * FROM club_news ORDER BY id DESC")
    body = render_template_string("""<section class="page-hero"><div class="crumb">HOME / NEWS</div><div class="eyebrow">THE LATEST FROM THE HERD</div><h1 class="page-title">CLUB<br>NEWS.</h1></section><section class="section"><div class="grid">{% for n in items %}<article class="news-card card"><div class="news-meta">{{n.date}} · {{n.source or 'CLUB UPDATE'}}</div><h3>{{n.title}}</h3><p>{{n.body}}</p><a class="text-link" href="/news/{{n.id}}">READ STORY ↗</a></article>{% else %}<div class="card"><h3>NEWS COMING SOON</h3></div>{% endfor %}</div></section>""", items=items)
    return page("News", "news", body)

@app.get("/news/<int:item_id>")
def news_detail(item_id):
    item = rows("SELECT * FROM club_news WHERE id=?", (item_id,))
    if not item:
        abort(404)
    n = item[0]
    body = render_template_string("""<section class="page-hero"><div class="crumb"><a href="/news">NEWS</a> / STORY</div><div class="eyebrow">{{n.date}} · {{n.source}}</div><h1 class="page-title">{{n.title}}</h1></section><section class="section"><p class="prose">{{n.body}}</p>{% if n.source_url %}<p class="source">Original report: <a href="{{n.source_url}}" target="_blank" rel="noopener">{{n.source}} ↗</a></p>{% endif %}<a class="btn dark" href="/news">BACK TO NEWS ↗</a></section>""", n=n)
    return page(n["title"], "news", body)

@app.get("/gallery")
def gallery():
    items = rows("SELECT * FROM admin_modules WHERE module='gallery' AND status IN ('Published','Active') ORDER BY id DESC")
    photos = []
    for item in items:
        try:
            values = json.loads(item["details"] or "[]")
        except Exception:
            values = []
        image_url = values[0] if len(values) > 0 else ""
        caption = values[1] if len(values) > 1 else item["title"]
        category = values[2] if len(values) > 2 else "CLUB MOMENTS"
        if image_url:
            photos.append({"image": image_url, "caption": caption or item["title"], "category": category or "CLUB MOMENTS"})
    # Curated Dharan Stadium photographs from GoalNepal's 22nd Budasubba Gold Cup album.
    stadium_photos = [
        ("https://www.goalnepal.com/uploads/photoGalleries/images/565921582292712.JPG", "Dharan Stadium · Main Stand"),
        ("https://www.goalnepal.com/uploads/photoGalleries/images/63111582292714.JPG", "Dharan Stadium · The Pitch"),
        ("https://www.goalnepal.com/uploads/photoGalleries/images/184111582292715.JPG", "Dharan Stadium · Grandstand"),
        ("https://www.goalnepal.com/uploads/photoGalleries/images/839441582292715.JPG", "Dharan Stadium · Goal Area"),
        ("https://www.goalnepal.com/uploads/photoGalleries/images/857581582292715.JPG", "Dharan Stadium · Ground View"),
        ("https://www.goalnepal.com/uploads/photoGalleries/images/565131582292715.JPG", "Dharan Stadium · Touchline"),
        ("https://www.goalnepal.com/uploads/photoGalleries/images/147981582292716.JPG", "Dharan Stadium · Ground Preparation"),
        ("https://www.goalnepal.com/uploads/photoGalleries/images/874441582292716.JPG", "Budasubba Gold Cup · Matchday Setup"),
        ("https://www.goalnepal.com/uploads/photoGalleries/images/987441582292716.JPG", "Dharan Stadium · Pitch Maintenance"),
        ("https://www.goalnepal.com/uploads/photoGalleries/images/513751582292716.JPG", "Dharan Stadium · Full Ground View"),
        ("https://www.goalnepal.com/uploads/photoGalleries/images/325761582292717.JPG", "Dharan Stadium · Playing Surface"),
        ("https://www.goalnepal.com/uploads/photoGalleries/images/387171582292719.JPG", "Budasubba Gold Cup · Stadium Preparation")
    ]
    photos = [{"image": url, "caption": caption, "category": "DHARAN STADIUM · GOALNEPAL"} for url, caption in stadium_photos] + photos
    body = render_template_string("""<section class="page-hero"><div class="crumb">HOME / GALLERY</div><div class="eyebrow">THE HERD · MOMENTS THAT MATTER</div><h1 class="page-title">MATCHDAY.<br>MEMORIES.</h1></section><section class="section"><div class="section-head"><div><div class="eyebrow">DHARAN BULLS FC IN PICTURES</div><h2>INSIDE THE HERD.</h2></div><p class="section-intro">The home of football in Dharan, its grounds, tournaments and the passion of the city.</p></div><p style="font-size:10px;color:#64748b;margin:-12px 0 22px">STADIUM PHOTOGRAPHS COURTESY OF <a href="https://www.goalnepal.com/photo-galleries/1603" target="_blank" rel="noopener" style="color:#e51d35">GOALNEPAL · VIEW ORIGINAL ALBUM ↗</a></p><div class="gallery-grid">{% for photo in photos %}<a class="gallery-photo" href="{{photo.image}}" target="_blank" rel="noopener"><img src="{{photo.image}}" alt="{{photo.caption}}" loading="lazy"><span class="gallery-caption"><small>{{photo.category}}</small><b>{{photo.caption}}</b></span></a>{% else %}<div class="gallery-empty"><span class="eyebrow">NO PHOTOS PUBLISHED YET</span><h2>THE STORY IS WAITING.</h2><p>Club photographs will appear here as they are added by the team.</p></div>{% endfor %}</div></section><style>.gallery-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px}.gallery-photo{position:relative;display:block;min-height:260px;aspect-ratio:4/3;overflow:hidden;background:#07172d}.gallery-photo img{width:100%;height:100%;position:absolute;inset:0;object-fit:cover;transition:transform .55s}.gallery-photo:hover img{transform:scale(1.06)}.gallery-caption{position:absolute;inset:auto 0 0;padding:35px 18px 17px;color:white;background:linear-gradient(transparent,#061326e8);display:flex;flex-direction:column;gap:5px}.gallery-caption small{color:#ff5964;font-size:9px;font-weight:900;letter-spacing:2px;text-transform:uppercase}.gallery-caption b{font:800 23px 'Barlow Condensed';text-transform:uppercase}.gallery-empty{grid-column:1/-1;padding:70px 25px;background:#e9e8e3;text-align:center}.gallery-empty h2{font:900 48px 'Barlow Condensed';margin:12px}.gallery-empty p{color:#68717c;font-size:13px}@media(max-width:800px){.gallery-grid{grid-template-columns:repeat(2,minmax(0,1fr))}.gallery-photo{min-height:190px}}@media(max-width:520px){.gallery-grid{grid-template-columns:1fr}.gallery-photo{aspect-ratio:16/10}}</style>""", photos=photos)
    return page("Gallery", "gallery", body)


@app.get("/partners")
def partners():
    sponsors = rows("SELECT * FROM sponsors ORDER BY id")
    body = render_template_string("""<section class="page-hero"><div class="crumb">HOME / PARTNERS</div><div class="eyebrow">BUILDING THE FUTURE TOGETHER</div><h1 class="page-title">OUR<br>PARTNERS.</h1></section><section class="section"><div class="eyebrow">CLUB COMMERCIAL PARTNERS</div><h2>BACK THE BULLS.</h2><p class="section-intro">Official Dharan Bulls FC club sponsors will be listed here after confirmation. We do not display unconfirmed sponsor names or logos.</p><div class="grid">{% for s in sponsors %}<div class="partner-box">{% if s.logo %}<img src="{{s.logo}}" alt="{{s.name}} logo" style="max-width:190px;max-height:70px;object-fit:contain;object-position:left;margin-bottom:18px">{% endif %}<span class="status">{{s.tier}}</span><h3>{{s.name}}</h3>{% if s.website %}<a class="text-link" href="{{s.website}}" target="_blank" rel="noopener">VISIT PARTNER ↗</a>{% endif %}</div>{% else %}<div class="partner-box"><span class="status">SPONSOR ANNOUNCEMENTS PENDING</span><h3>YOUR BRAND<br>COULD BE HERE.</h3><p class="prose">Club sponsor details will be published after official confirmation.</p></div>{% endfor %}</div></section><section class="section dark"><div class="eyebrow">LEAGUE-LEVEL PARTNERSHIP · NOT A CLUB SPONSOR LISTING</div><h2>NEPAL FOOTBALL LEAGUE.</h2><p class="section-intro">Xtreme Energy Drink has been reported as the Nepal Football League title sponsor. This is a league-level partnership and is not presented as a Dharan Bulls FC club sponsorship.</p><p class="source"><a href="https://kathmandupost.com/sports/2026/12/07/nepal-s-new-football-league-scores-a-billion-rupee-deal" target="_blank" rel="noopener">The Kathmandu Post · 7 December 2026 ↗</a></p></section>""", sponsors=sponsors)
    return page("Partners", "partners", body)

def is_admin():
    return bool(session.get("admin"))

@app.route("/admin", methods=["GET", "POST"])
def admin():
    if request.method == "POST":
        user = request.form.get("username", "")
        con = db()
        record = con.execute("SELECT * FROM admins WHERE username=?", (user,)).fetchone()
        con.close()
        if record and check_password_hash(record["password"], request.form.get("password", "")):
            session["admin"] = record["username"]
            return redirect("/admin/dashboard")
        flash("Incorrect username or password.")
    body = render_template_string("""<section class="page-hero"><div class="eyebrow">RESTRICTED ACCESS</div><h1 class="page-title">CLUB<br>ADMIN.</h1></section><div class="admin-wrap"><form class="admin-box" method="post"><h3>Sign in</h3>{% for msg in get_flashed_messages() %}<div class="flash">{{msg}}</div>{% endfor %}<input name="username" placeholder="Admin username" required><input name="password" type="password" placeholder="Password" required><button class="btn">LOGIN ↗</button></form></div>""")
    return page("Admin Login", "", body)

@app.get("/admin/dashboard")
def dashboard():
    if not is_admin():
        return redirect("/admin")
    players = rows("SELECT * FROM players ORDER BY id DESC")
    news_items = rows("SELECT * FROM club_news ORDER BY id DESC")
    sponsors = rows("SELECT * FROM sponsors ORDER BY id DESC")
    standings = rows("SELECT * FROM standings ORDER BY points DESC, (gf-ga) DESC, gf DESC, team ASC")
    matches = rows("SELECT * FROM club_fixtures ORDER BY id DESC")
    auction_rows = rows("SELECT * FROM auction_settings WHERE id=1")
    auction = auction_rows[0] if auction_rows else None
    body = render_template_string("""<div class="bulls-admin-bar"><div class="bulls-admin-brand">DHARAN BULLS FC <span style="color:#e52b38">/</span> ADMIN</div><div class="bulls-admin-actions"><a href="/" target="_blank">VIEW SITE ↗</a><a href="/admin/logout">LOG OUT</a></div></div><div class="bulls-admin-layout"><aside class="bulls-admin-sidebar" id="bullsAdminSidebar"><a class="active" href="/admin/dashboard">Dashboard</a><a href="/admin/manage/players">Players</a><a href="/admin/manage/news">News</a><a href="/admin/manage/matches">Matches</a><a href="/admin/manage/league">League Table</a><a href="/admin/manage/auction">Auction</a><a href="/admin/manage/sponsors">Sponsors</a><a href="/admin/marquee">Marquee</a><a href="/admin/section/settings">Settings</a><a href="/admin/logout">Logout</a></aside><main class="bulls-admin-main"><div class="settings-app" id="dashboard"><div class="settings-top"><div><div class="settings-kicker">DHARAN BULLS FC</div><h1>Control Centre</h1><p>Manage your club website from one simple place.</p></div></div><div class="settings-summary"><div><strong>{{players|length}}</strong><span>PLAYERS</span></div><div><strong>{{news|length}}</strong><span>NEWS POSTS</span></div><div><strong>{{sponsors|length}}</strong><span>PARTNERS</span></div><div><strong>{{standings|length}}</strong><span>LEAGUE CLUBS</span></div></div></div></main></div>""", players=players, news=news_items, sponsors=sponsors, standings=standings)
    return page("Admin Dashboard", "", body)


@app.route("/admin/marquee", methods=["GET", "POST"])
def admin_marquee():
    if not is_admin():
        return redirect("/admin")
    con = db()
    if request.method == "POST":
        con.execute("UPDATE marquee_settings SET ticker_text=?,headline=?,player_name=?,player_position=?,description=?,image_url=?,enabled=? WHERE id=1", (
            request.form.get("ticker_text", "").strip(), request.form.get("headline", "").strip(),
            request.form.get("player_name", "").strip(), request.form.get("player_position", "").strip(),
            request.form.get("description", "").strip(), request.form.get("image_url", "").strip(),
            1 if request.form.get("enabled") == "on" else 0))
        con.commit()
        con.close()
        flash("Marquee announcement updated.")
        return redirect("/admin/marquee")
    item = con.execute("SELECT * FROM marquee_settings WHERE id=1").fetchone()
    con.close()
    body = render_template_string("""<div class="settings-top"><div class="settings-kicker">HOMEPAGE CONTENT</div><h1>Marquee Announcement</h1><p>Edit the scrolling banner, featured marquee player and homepage announcement popup.</p></div>{% for msg in get_flashed_messages() %}<div class="flash">{{msg}}</div>{% endfor %}<section class="admin-module-card"><form method="post"><label>Scrolling ticker text</label><textarea name="ticker_text" required>{{item.ticker_text}}</textarea><label>Announcement headline</label><input name="headline" value="{{item.headline}}" required><label>Marquee player name</label><input name="player_name" value="{{item.player_name}}" required><label>Position / nationality</label><input name="player_position" value="{{item.player_position}}"><label>Announcement description</label><textarea name="description" required>{{item.description}}</textarea><label>Player image URL</label><input type="url" name="image_url" value="{{item.image_url}}"><label style="display:flex;align-items:center;gap:9px"><input type="checkbox" name="enabled" style="width:auto" {% if item.enabled %}checked{% endif %}> Show announcement popup on homepage</label><button class="settings-save">Save marquee changes</button></form></section>""", item=item)
    return admin_section_page("Marquee", body)

@app.route("/admin/manage/<kind>", methods=["GET"])
def admin_manage(kind):
    if not is_admin():
        return redirect("/admin")
    if kind == "messages":
        messages = rows("SELECT * FROM contact_messages ORDER BY id DESC")
        body = render_template_string("""<div class="admin-manage-head"><h1>Contact Inbox</h1><p>Messages submitted through the public website contact form.</p></div><div class="admin-module-list"><h3>INCOMING ENQUIRIES <span>{{messages|length}} messages</span></h3>{% for item in messages %}<article style="display:block;padding:20px;margin-bottom:12px"><div style="display:flex;justify-content:space-between;gap:16px;flex-wrap:wrap"><b>{{item.name}}</b><small>{{item.created_at}}</small></div><p><strong>Email:</strong> <a href="mailto:{{item.email}}">{{item.email}}</a></p><p><strong>Subject:</strong> {{item.subject or 'No subject'}}</p><p style="white-space:pre-wrap;overflow-wrap:anywhere">{{item.message}}</p><form method="post" action="/admin/contact-message/delete/{{item.id}}" onsubmit="return confirm('Delete this message?')"><button class="settings-delete">Delete message</button></form></article>{% else %}<p>No website enquiries received yet.</p>{% endfor %}</div>""", messages=messages)
        return admin_section_page("Contact Inbox", body)
    configs = {
        "players": ("Players", "Manage the confirmed Dharan Bulls squad.", "players", ["name","position","number","note"], "/admin/player"),
        "news": ("News", "Publish and manage official club updates.", "club_news", ["title","body","date","source","source_url"], "/admin/news"),
        "matches": ("Matches", "Manage upcoming fixtures and match venues.", "club_fixtures", ["opponent","date","venue"], "/admin/match"),
        "league": ("League Table", "Update NFL club standings.", "standings", ["team","played","won","drawn","lost","gf","ga","points"], "/admin/standing"),
        "sponsors": ("Sponsors", "Manage confirmed club partners.", "sponsors", ["name","tier","website","logo"], "/admin/sponsor")
    }
    if kind == "auction":
        rows_data = rows("SELECT * FROM auction_settings WHERE id=1")
        auction = rows_data[0] if rows_data else None
        body = render_template_string("""<h1>Auction</h1><p>Set the public player auction countdown.</p><form method="post" action="/admin/auction" class="admin-module-card"><label>Countdown title</label><input name="title" value="{{a.title if a else 'PLAYER AUCTION'}}"><label>Auction date and time (Nepal time)</label><input type="datetime-local" name="deadline" value="{{a.deadline if a else ''}}" required><button class="settings-save">Save auction countdown</button></form>""",a=auction)
        return admin_section_page("Auction",body)
    if kind not in configs:
        abort(404)
    title,desc,table,cols,post_url=configs[kind]
    items=rows("SELECT * FROM "+table+" ORDER BY id DESC")
    fields = [{"name":c,"label":c.replace("_"," ").title(),"value_type":"number" if c in ["played","won","drawn","lost","gf","ga","points"] else ("url" if c in ["website","logo","source_url"] else "text")} for c in cols]
    body=render_template_string("""<div class="admin-manage-head"><h1>{{title}}</h1><p>{{desc}}</p></div>{% if kind!='league' %}<section class="admin-module-card"><h3>Add {{title}}</h3><form method="post" enctype="multipart/form-data" action="{{post_url}}">{% for f in fields %}<label>{{f.label}}</label>{% if f.name=='body' %}<textarea name="{{f.name}}" required></textarea>{% elif kind=='sponsors' and f.name=='logo' %}<input name="logo" type="url" placeholder="Optional image URL"><label>Or upload partner logo / image</label><input name="logo_file" type="file" accept="image/png,image/jpeg,image/webp,image/gif,image/svg+xml"><small style="display:block;color:#94a3b8;font-size:10px;margin:4px 0 12px">PNG, JPG, WEBP, GIF or SVG · Max 2 MB</small>{% else %}<input name="{{f.name}}" type="{{f.value_type}}" {% if f.name in ['name','title','team','opponent'] %}required{% endif %}>{% endif %}{% endfor %}<button class="settings-save">＋ Add {{title}}</button></form></section>{% endif %}{% if kind=='league' %}<section class="league-admin-panel"><div class="league-admin-panel-head"><h3>LEAGUE STANDINGS</h3><span>{{items|length}} CLUBS</span></div><div class="league-admin-scroll"><table class="league-admin-table"><thead><tr><th>#</th><th>TEAM</th><th>P</th><th>W</th><th>D</th><th>L</th><th>GF</th><th>GA</th><th>PTS</th><th>ACTIONS</th></tr></thead><tbody>{% for item in items %}<tr class="{% if item.team=='Dharan Bulls FC' %}league-admin-bulls{% endif %}"><td>{{loop.index}}</td><td class="league-admin-team">{{item.team}}{% if item.team=='Dharan Bulls FC' %}<small>OUR CLUB</small>{% endif %}</td><td>{{item.played}}</td><td>{{item.won}}</td><td>{{item.drawn}}</td><td>{{item.lost}}</td><td>{{item.gf}}</td><td>{{item.ga}}</td><td><b>{{item.points}}</b></td><td><div class="league-admin-actions"><a class="settings-edit-link" href="/admin/edit/standing/{{item.id}}">Edit</a><form method="post" action="/admin/delete/standing/{{item.id}}" onsubmit="return confirm('Delete this club from the league table?')"><button class="settings-delete">Delete</button></form></div></td></tr>{% else %}<tr><td colspan="10" class="league-admin-empty">No clubs added yet.</td></tr>{% endfor %}</tbody></table></div></section>{% else %}<div class="admin-module-list"><h3>{{title}} <span>{{items|length}} records</span></h3>{% for item in items %}<article><div><b>{% if kind=='matches' %}vs {% endif %}{{item[cols[0]]}}</b><p>{% for c in cols[1:] %}{% if item[c] %}{{c.replace('_',' ').title()}}: {{item[c]}}{% if not loop.last %} · {% endif %}{% endif %}{% endfor %}</p></div><a class="settings-edit-link" href="/admin/edit/{{edit_kind}}/{{item.id}}">Edit</a><form method="post" action="/admin/delete/{{edit_kind}}/{{item.id}}" onsubmit="return confirm('Remove this item?')"><button class="settings-delete">Remove</button></form></article>{% else %}<p>No {{title|lower}} added yet.</p>{% endfor %}</div>{% endif %}""",title=title,desc=desc,fields=fields,items=items,cols=cols,post_url=post_url,kind=kind,edit_kind={"players":"player","news":"news","matches":"match","league":"standing","sponsors":"sponsor"}[kind])
    return admin_section_page(title,body)

@app.route("/admin/section/<module>", methods=["GET", "POST"])
def admin_section(module):
    if not is_admin():
        return redirect("/admin")
    configs = {
        "orders": ("Orders", "Track and update club orders.", ["Order number", "Customer name", "Phone", "Total amount", "Payment status", "Order status"]),
        "products": ("Products", "Manage club merchandise.", ["Price (NPR)", "Stock quantity", "Description", "Image URL", "Category"]),
        "top-performers": ("Top Performers", "Manage player statistics and featured performers.", ["Category", "Stat value", "Team", "Photo URL", "Season"]),
        "leadership": ("Leadership", "Manage club officials and leadership profiles.", ["Position / role", "Biography", "Photo URL", "Display order"]),
        "members": ("Members", "Manage club membership records.", ["Phone", "Email", "Membership type", "Payment status", "Member status"]),
        "gallery": ("Gallery", "Manage club gallery photos and captions.", ["Image URL", "Caption", "Category", "Publication status"]),
        "museum": ("Digital Museum", "Manage historic club photos, kits, trophies and documents.", ["Category", "Year", "Image URL", "Description"]),
        "legends": ("Hall of Fame", "Manage club legends and notable people.", ["Role", "Era", "Achievement", "Biography", "Photo URL"]),
        "all-time-xi": ("All-Time XI", "Manage the club all-time eleven positions.", ["Position", "Shirt number", "Player note", "Photo URL"]),
        "messages": ("Messages", "Manage club enquiries and contact messages.", ["Email", "Phone", "Subject", "Message", "Reply / notes"])
    }
    if module == "settings":
        if request.method == "POST":
            current = request.form.get("current_password", "")
            new_password = request.form.get("new_password", "")
            con = db()
            row = con.execute("SELECT * FROM admins WHERE username=?", (session.get("admin"),)).fetchone()
            if not row or not check_password_hash(row["password"], current):
                con.close()
                flash("Current password is incorrect.")
            elif len(new_password) < 8:
                con.close()
                flash("New password must be at least 8 characters.")
            else:
                con.execute("UPDATE admins SET password=? WHERE username=?", (generate_password_hash(new_password), session.get("admin")))
                con.commit()
                con.close()
                flash("Admin password updated successfully.")
        body = render_template_string("""<h1>Settings</h1><p>Change your admin password.</p>{% for msg in get_flashed_messages() %}<div class="flash">{{msg}}</div>{% endfor %}<section class="admin-module-card"><form method="post"><label>Current password</label><input type="password" name="current_password" required><label>New password</label><input type="password" name="new_password" minlength="8" required><button class="settings-save">Update password</button></form></section>""")
        return admin_section_page("Settings", body)
    if module not in configs:
        abort(404)
    title, description, fields = configs[module]
    con = db()
    if request.method == "POST":
        if module == "gallery" and request.form.get("gallery_source_url", "").strip():
            source_url = request.form.get("gallery_source_url", "").strip()
            parsed = urlparse(source_url)
            if parsed.scheme not in ("http", "https") or parsed.hostname not in ("goalnepal.com", "www.goalnepal.com"):
                con.close()
                flash("Please enter a valid GoalNepal photo gallery URL.")
                return redirect("/admin/section/gallery")
            try:
                req = Request(source_url, headers={"User-Agent": "Mozilla/5.0 (compatible; DharanBullsGallery/1.0)"})
                with urlopen(req, timeout=12) as response:
                    html = response.read(4 * 1024 * 1024).decode("utf-8", "ignore")
                class GalleryImageParser(HTMLParser):
                    def __init__(self):
                        super().__init__()
                        self.images = []
                    def handle_starttag(self, tag, attrs):
                        attrs = dict(attrs)
                        candidates = [attrs.get("src"), attrs.get("data-src"), attrs.get("data-original"), attrs.get("data-lazy-src")]
                        if tag == "meta" and attrs.get("property") == "og:image":
                            candidates.append(attrs.get("content"))
                        for candidate in candidates:
                            if not candidate:
                                continue
                            absolute = urljoin(source_url, candidate)
                            host = (urlparse(absolute).hostname or "").lower()
                            path = urlparse(absolute).path.lower()
                            if host.endswith("goalnepal.com") and ("photogalleries" in path or path.endswith((".jpg", ".jpeg", ".png", ".webp"))):
                                if absolute not in self.images:
                                    self.images.append(absolute)
                parser = GalleryImageParser()
                parser.feed(html)
                image_urls = parser.images
                if not image_urls:
                    con.close()
                    flash("No gallery photos could be detected from that link. Try adding direct image URLs manually.")
                    return redirect("/admin/section/gallery")
                album_title = request.form.get("title", "").strip() or "GoalNepal Photo Gallery"
                caption = request.form.get("field1", "").strip() or album_title
                category = request.form.get("field2", "").strip() or "MATCH PHOTOS"
                status = request.form.get("status", "Published")
                for index, image_url in enumerate(image_urls, 1):
                    values = [image_url, caption + " · " + str(index), category, "Published"]
                    con.execute("INSERT INTO admin_modules(module,title,details,status) VALUES(?,?,?,?)",
                                ("gallery", album_title + " · " + str(index), json.dumps(values, ensure_ascii=False), status))
                con.commit()
                con.close()
                flash(str(len(image_urls)) + " photos imported from the gallery link.")
                return redirect("/admin/section/gallery")
            except Exception:
                con.close()
                flash("Could not read that gallery link right now. You can add direct image URLs below.")
                return redirect("/admin/section/gallery")
        vals = [request.form.get("field" + str(i), "").strip() for i in range(len(fields))]
        payload = json.dumps(vals, ensure_ascii=False)
        con.execute("INSERT INTO admin_modules(module,title,details,status) VALUES(?,?,?,?)",
                    (module, request.form.get("title", "").strip(), payload, request.form.get("status", "Active")))
        con.commit()
        con.close()
        return redirect("/admin/section/" + module)
    items = con.execute("SELECT * FROM admin_modules WHERE module=? ORDER BY id DESC", (module,)).fetchall()
    con.close()
    records = []
    for item in items:
        try:
            values = json.loads(item["details"] or "[]")
        except Exception:
            values = [item["details"] or ""]
        records.append({"id": item["id"], "title": item["title"], "values": values, "status": item["status"]})
    body = render_template_string("""<div class="settings-top"><div class="settings-kicker">CLUB MANAGEMENT</div><h1>{{title}}</h1><p>{{description}}</p></div><section class="admin-module-card"><form method="post"><label>{{title}} name / title</label><input name="title" {% if module!='gallery' %}required{% endif %} placeholder="Enter {{title|lower}} name">{% if module=='gallery' %}<div style="margin:16px 0;padding:16px;border:1px solid #334155;border-radius:10px;background:#0b1628"><label>Import from GoalNepal gallery page</label><input type="url" name="gallery_source_url" placeholder="https://goalnepal.com/photo-galleries/1603"><small style="display:block;color:#94a3b8;margin-top:8px">Paste the gallery page link. Available photos will be imported automatically.</small></div>{% endif %}{% for field in fields %}<label>{{field}}</label>{% if 'Description' in field or 'Biography' in field or 'Message' in field or 'Notes' in field %}<textarea name="field{{loop.index0}}"></textarea>{% else %}<input name="field{{loop.index0}}" {% if 'amount' in field|lower or 'price' in field|lower or 'quantity' in field|lower or 'value' in field|lower %}type="number" step="any"{% endif %}>{% endif %}{% endfor %}<label>Status</label><select name="status"><option>Active</option><option>Pending</option><option>Processing</option><option>Completed</option><option>Published</option><option>Draft</option><option>Archived</option></select><button class="settings-save">＋ Add {{title}}</button></form></section><div class="admin-module-list"><h3>{{title}} <span>{{records|length}} records</span></h3>{% for item in records %}<article><div><b>{{item.title}}</b>{% for field in fields %}{% if item.values|length > loop.index0 %}<p><strong>{{field}}:</strong> {{item.values[loop.index0]}}</p>{% endif %}{% endfor %}<small>{{item.status}}</small></div><a class="settings-edit-link" href="/admin/section/{{module}}/edit/{{item.id}}">Edit</a><form method="post" action="/admin/section/{{module}}/delete/{{item.id}}" onsubmit="return confirm('Delete this record?')"><button class="settings-delete">Remove</button></form></article>{% else %}<div class="admin-module-empty">No {{title|lower}} records yet.</div>{% endfor %}</div>""", title=title, description=description, fields=fields, records=records, module=module)
    return admin_section_page(title, body)

@app.route("/admin/section/<module>/edit/<int:item_id>", methods=["GET", "POST"])
def edit_admin_module(module, item_id):
    if not is_admin():
        return redirect("/admin")
    configs = {
        "orders": ("Orders", ["Order number", "Customer name", "Phone", "Total amount", "Payment status", "Order status"]),
        "products": ("Products", ["Price (NPR)", "Stock quantity", "Description", "Image URL", "Category"]),
        "top-performers": ("Top Performers", ["Category", "Stat value", "Team", "Photo URL", "Season"]),
        "leadership": ("Leadership", ["Position / role", "Biography", "Photo URL", "Display order"]),
        "members": ("Members", ["Phone", "Email", "Membership type", "Payment status", "Member status"]),
        "gallery": ("Gallery", ["Image URL", "Caption", "Category", "Publication status"]),
        "museum": ("Digital Museum", ["Category", "Year", "Image URL", "Description"]),
        "legends": ("Hall of Fame", ["Role", "Era", "Achievement", "Biography", "Photo URL"]),
        "all-time-xi": ("All-Time XI", ["Position", "Shirt number", "Player note", "Photo URL"]),
        "messages": ("Messages", ["Email", "Phone", "Subject", "Message", "Reply / notes"])
    }
    if module not in configs:
        abort(404)
    title, fields = configs[module]
    con = db()
    item = con.execute("SELECT * FROM admin_modules WHERE id=? AND module=?", (item_id, module)).fetchone()
    if not item:
        con.close()
        abort(404)
    try:
        values = json.loads(item["details"] or "[]")
    except Exception:
        values = []
    if request.method == "POST":
        values = [request.form.get("field" + str(i), "").strip() for i in range(len(fields))]
        con.execute("UPDATE admin_modules SET title=?,details=?,status=? WHERE id=? AND module=?",
                    (request.form.get("title", "").strip(), json.dumps(values, ensure_ascii=False), request.form.get("status", "Active"), item_id, module))
        con.commit()
        con.close()
        return redirect("/admin/section/" + module)
    con.close()
    body = render_template_string("""<div class="settings-top"><div class="settings-kicker">EDIT RECORD</div><h1>{{title}}</h1></div><section class="admin-module-card"><form method="post"><label>Name / title</label><input name="title" value="{{item.title}}" required>{% for field in fields %}<label>{{field}}</label><input name="field{{loop.index0}}" value="{{values[loop.index0] if values|length > loop.index0 else ''}}">{% endfor %}<label>Status</label><select name="status"><option {% if item.status=='Active' %}selected{% endif %}>Active</option><option {% if item.status=='Pending' %}selected{% endif %}>Pending</option><option {% if item.status=='Processing' %}selected{% endif %}>Processing</option><option {% if item.status=='Completed' %}selected{% endif %}>Completed</option><option {% if item.status=='Published' %}selected{% endif %}>Published</option><option {% if item.status=='Draft' %}selected{% endif %}>Draft</option><option {% if item.status=='Archived' %}selected{% endif %}>Archived</option></select><button class="settings-save">Save changes</button></form></section>""", title=title, fields=fields, values=values, item=item)
    return admin_section_page("Edit " + title, body)

def admin_section_page(title, body):
    shell = render_template_string("""<div class="bulls-admin-bar"><div class="bulls-admin-brand">DHARAN BULLS FC / ADMIN</div><div class="bulls-admin-actions"><a href="/admin">DASHBOARD</a><a href="/" target="_blank">VIEW SITE ↗</a><a href="/admin/logout">LOG OUT</a></div></div><div class="bulls-admin-layout"><aside class="bulls-admin-sidebar" ><a href="/admin/dashboard">Dashboard</a><a href="/admin/manage/players">Players</a><a href="/admin/manage/news">News</a><a href="/admin/manage/matches">Matches</a><a href="/admin/manage/league">League Table</a><a href="/admin/manage/auction">Auction</a><a href="/admin/manage/sponsors">Sponsors</a><a href="/admin/section/gallery">Gallery</a><a href="/admin/manage/messages">Messages / Inbox</a><a href="/admin/section/settings">Settings</a><a href="/admin/logout">Logout</a></aside><main class="bulls-admin-main"><div class="settings-app">{{body|safe}}</div></main></div>""", body=body)
    return page(title + " · Admin", "", shell)

@app.post("/admin/section/<module>/delete/<int:item_id>")
def delete_admin_module(module, item_id):
    if not is_admin():
        return redirect("/admin")
    con = db()
    con.execute("DELETE FROM admin_modules WHERE module=? AND id=?", (module, item_id))
    con.commit()
    con.close()
    return redirect("/admin/section/" + module)

@app.post("/admin/<kind>")
def add_content(kind):
    if not is_admin():
        return redirect("/admin")
    con = db()
    if kind == "player":
        con.execute("INSERT INTO players(name,position,number,note) VALUES(?,?,?,?)",
                    (request.form["name"], request.form.get("position",""), request.form.get("number",""), request.form.get("note","")))
    elif kind == "news":
        con.execute("INSERT INTO club_news(title,body,date,source,source_url) VALUES(?,?,?,?,?)",
                    (request.form["title"], request.form["body"], request.form.get("date",""), request.form.get("source","Club update"), request.form.get("source_url","")))
    elif kind == "sponsor":
        logo = uploaded_image_data("logo_file") or request.form.get("logo", "").strip()
        con.execute("INSERT INTO sponsors(name,tier,website,logo) VALUES(?,?,?,?)",
                    (request.form["name"], request.form.get("tier","Partner"), request.form.get("website",""), logo))
    elif kind == "match":
        con.execute("INSERT INTO club_fixtures(opponent,date,venue) VALUES(?,?,?)",
                    (request.form["opponent"], request.form.get("date",""), request.form.get("venue","")))
    elif kind == "auction":
        deadline = request.form.get("deadline", "").strip()
        try:
            datetime.strptime(deadline, "%Y-%m-%dT%H:%M")
        except ValueError:
            con.close()
            flash("Please enter a valid auction date and time.")
            return redirect("/admin")
        con.execute("UPDATE auction_settings SET title=?, deadline=? WHERE id=1",
                    (request.form.get("title", "PLAYER AUCTION").strip() or "PLAYER AUCTION", deadline))
    elif kind == "standing":
        values = (request.form["team"].strip(), int(request.form.get("played",0)), int(request.form.get("won",0)), int(request.form.get("drawn",0)), int(request.form.get("lost",0)), int(request.form.get("gf",0)), int(request.form.get("ga",0)), int(request.form.get("points",0)))
        con.execute("INSERT INTO standings(team,played,won,drawn,lost,gf,ga,points) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(team) DO UPDATE SET played=excluded.played,won=excluded.won,drawn=excluded.drawn,lost=excluded.lost,gf=excluded.gf,ga=excluded.ga,points=excluded.points", values)
    else:
        con.close()
        abort(404)
    con.commit()
    con.close()
    return redirect("/admin/manage/" + {"player":"players","news":"news","sponsor":"sponsors","match":"matches","standing":"league","auction":"auction"}.get(kind,"dashboard"))

@app.route("/admin/edit/<kind>/<int:item_id>", methods=["GET", "POST"])
def edit_content(kind, item_id):
    if not is_admin():
        return redirect("/admin")
    config = {
        "player": ("players", ["name", "position", "number", "note"]),
        "news": ("club_news", ["title", "body", "date", "source", "source_url"]),
        "sponsor": ("sponsors", ["name", "tier", "website", "logo"]),
        "match": ("club_fixtures", ["opponent", "date", "venue"]),
        "standing": ("standings", ["team", "played", "won", "drawn", "lost", "gf", "ga", "points"])
    }
    if kind not in config:
        abort(404)
    table, columns = config[kind]
    con = db()
    if request.method == "POST":
        values = [request.form.get(col, "").strip() for col in columns]
        if kind == "sponsor":
            uploaded_logo = uploaded_image_data("logo_file")
            if uploaded_logo:
                values[columns.index("logo")] = uploaded_logo
        if kind == "standing":
            values = [values[0]] + [int(v or 0) for v in values[1:]]
        assignments = ",".join(col + "=?" for col in columns)
        con.execute("UPDATE " + table + " SET " + assignments + " WHERE id=?", values + [item_id])
        con.commit()
        con.close()
        return redirect("/admin/manage/" + {"player":"players","news":"news","sponsor":"sponsors","match":"matches","standing":"league"}.get(kind,"dashboard"))
    item = con.execute("SELECT * FROM " + table + " WHERE id=?", (item_id,)).fetchone()
    con.close()
    if not item:
        abort(404)
    fields = [{"name": col, "value": item[col] or "", "textarea": col == "body", "label": col.replace("_", " ").title()} for col in columns]
    body = render_template_string("""<section class="page-hero"><div class="eyebrow">CONTENT MANAGEMENT</div><h1 class="page-title">EDIT<br>ENTRY.</h1></section><div class="settings-app"><div class="settings-card"><form method="post" enctype="multipart/form-data" class="settings-content">{% for f in fields %}<label>{{f.label}}</label>{% if f.textarea %}<textarea name="{{f.name}}" required>{{f.value}}</textarea>{% elif kind=='sponsor' and f.name=='logo' %}<input name="logo" value="{{f.value}}" placeholder="Image URL or existing uploaded image"><label>Upload a replacement partner image</label><input name="logo_file" type="file" accept="image/png,image/jpeg,image/webp,image/gif,image/svg+xml"><small style="display:block;color:#94a3b8;font-size:10px;margin:4px 0 12px">PNG, JPG, WEBP, GIF or SVG · Max 2 MB. Leave empty to keep the current image.</small>{% else %}<input name="{{f.name}}" value="{{f.value}}" {% if f.name in ['name','title','team'] %}required{% endif %}>{% endif %}{% endfor %}<button class="settings-save">Save changes</button><a class="settings-edit-link" href="/admin">Cancel</a></form></div></div>""", fields=fields, kind=kind)
    return page("Edit Content", "", body)


@app.post("/admin/delete/<kind>/<int:item_id>")
def delete_content(kind, item_id):
    if not is_admin():
        return redirect("/admin")
    table = {"player":"players", "news":"news", "sponsor":"sponsors", "standing":"standings", "match":"club_fixtures"}.get(kind)
    if not table:
        abort(404)
    con = db()
    con.execute("DELETE FROM " + table + " WHERE id=?", (item_id,))
    con.commit()
    con.close()
    return redirect("/admin/manage/" + {"player":"players", "news":"news", "sponsor":"sponsors", "standing":"league", "match":"matches"}.get(kind,"dashboard"))

@app.post("/admin/contact-message/delete/<int:message_id>")
def delete_contact_message(message_id):
    if not is_admin():
        return redirect("/admin")
    con = db()
    con.execute("DELETE FROM contact_messages WHERE id=?", (message_id,))
    con.commit()
    con.close()
    return redirect("/admin/manage/messages")

@app.get("/admin/logout")
def logout():
    session.clear()
    return redirect("/admin")

@app.get("/api/health")
def health():
    return {"status":"ok", "club":"Dharan Bulls FC"}

@app.errorhandler(404)
def not_found(error):
    return page("Page Not Found", "", '<section class="page-hero"><div class="eyebrow">404 · NOT FOUND</div><h1 class="page-title">WRONG<br>TURN.</h1><a class="btn" href="/">BACK HOME ↗</a></section>'), 404

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 5000)))
