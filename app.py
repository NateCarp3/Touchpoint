"""TouchPoint: automatic birthday, holiday and check-in messages for Medicare clients."""
import datetime as dt
import hashlib
import hmac
import json
import os
import secrets
import smtplib
from email.message import EmailMessage
from zoneinfo import ZoneInfo

from flask import Flask, abort, flash, redirect, render_template, request, send_from_directory, session, url_for
from sqlalchemy import (Boolean, Column, DateTime, MetaData, String, Table, Text, create_engine,
                        delete, insert, select, update)

import touch

TZ = ZoneInfo(os.environ.get("APP_TIMEZONE", "America/New_York"))
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
RUN_TOKEN = os.environ.get("RUN_TOKEN", "")
# Preview mode is on until DRY_RUN is set to "false": nothing goes out to clients.
DRY_RUN = os.environ.get("DRY_RUN", "true").strip().lower() != "false"

TWILIO_SID = os.environ.get("TWILIO_ACCOUNT_SID", "")
TWILIO_TOKEN = os.environ.get("TWILIO_AUTH_TOKEN", "")
TWILIO_FROM = os.environ.get("TWILIO_FROM_NUMBER", "")
TWILIO_MSG_SERVICE = os.environ.get("TWILIO_MESSAGING_SERVICE_SID", "")
SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
FROM_NAME = os.environ.get("FROM_NAME", "")
SUMMARY_TO = os.environ.get("SUMMARY_EMAIL", SMTP_USER)

SMS_READY = bool(TWILIO_SID and TWILIO_TOKEN and (TWILIO_FROM or TWILIO_MSG_SERVICE))
EMAIL_READY = bool(SMTP_USER and SMTP_PASSWORD)

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or hashlib.sha256(("touchpoint|" + APP_PASSWORD).encode()).hexdigest()
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=os.environ.get("RENDER") is not None,
                  PERMANENT_SESSION_LIFETIME=dt.timedelta(days=14), MAX_CONTENT_LENGTH=5 * 1024 * 1024)

# ---------- database ----------
db_url = os.environ.get("DATABASE_URL", "")
USING_SQLITE = not db_url
if USING_SQLITE:
    db_url = "sqlite:///touchpoint.db"
elif db_url.startswith("postgres://"):
    db_url = "postgresql+psycopg://" + db_url[len("postgres://"):]
elif db_url.startswith("postgresql://"):
    db_url = "postgresql+psycopg://" + db_url[len("postgresql://"):]
engine = create_engine(db_url, pool_pre_ping=True, pool_recycle=300)
md = MetaData()
contacts_t = Table("contacts", md,
                   Column("id", String(120), primary_key=True), Column("first", String(80)), Column("last", String(80)),
                   Column("dob", String(12)), Column("phone", String(10)), Column("email", String(200)),
                   Column("paused", Boolean, default=False))
kv_t = Table("kv", md, Column("k", String(80), primary_key=True), Column("v", Text))
sent_t = Table("sent", md,
               Column("k", String(400), primary_key=True), Column("at", DateTime), Column("occ", String(20)),
               Column("who", String(300)), Column("channel", String(10)), Column("dest", String(200)),
               Column("status", String(300)))
md.create_all(engine)


def kv_get(k, default):
    with engine.connect() as c:
        row = c.execute(select(kv_t.c.v).where(kv_t.c.k == k)).first()
    return json.loads(row[0]) if row else default


def kv_set(k, v):
    with engine.begin() as c:
        c.execute(delete(kv_t).where(kv_t.c.k == k))
        c.execute(insert(kv_t).values(k=k, v=json.dumps(v)))


def get_settings():
    s = {"agent": "", "phone": "", "stop_line": False, "enabled": {}}
    s.update(kv_get("settings", {}))
    return s


def get_templates():
    saved = kv_get("templates", {})
    return {occ: {**touch.DEFAULT_TEMPLATES[occ], **saved.get(occ, {})} for occ, _ in touch.OCCASIONS}


def all_contacts(active_only=False):
    with engine.connect() as c:
        rows = [dict(r._mapping) for r in c.execute(select(contacts_t).order_by(contacts_t.c.last, contacts_t.c.first))]
    return [r for r in rows if not r["paused"]] if active_only else rows


def opted_out():
    return set(kv_get("sms_optout", []))


def sent_keys():
    with engine.connect() as c:
        rows = c.execute(select(sent_t.c.k)).all()
    return {r[0] for r in rows}


def channel_keys(e):
    return [f"{e['key']}|sms|{p}" for p in e["phones"]] + [f"{e['key']}|email|{a}" for a in e["emails"]]


def today():
    return dt.datetime.now(TZ).date()


# ---------- sending ----------
def send_sms(to, body):
    from twilio.rest import Client
    kwargs = {"to": "+1" + to, "body": body}
    if TWILIO_MSG_SERVICE:
        kwargs["messaging_service_sid"] = TWILIO_MSG_SERVICE
    else:
        kwargs["from_"] = TWILIO_FROM
    Client(TWILIO_SID, TWILIO_TOKEN).messages.create(**kwargs)


def send_email(to, subject, body):
    msg = EmailMessage()
    msg["From"] = f"{FROM_NAME} <{SMTP_USER}>" if FROM_NAME else SMTP_USER
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as s:
        s.starttls()
        s.login(SMTP_USER, SMTP_PASSWORD)
        s.send_message(msg)


def run_sends(dry_run):
    """Send everything dated yesterday or today that hasn't gone out yet. Safe to call more than once a day."""
    t = today()
    settings, templates = get_settings(), get_templates()
    events = touch.events_between(all_contacts(active_only=True), t - dt.timedelta(days=1), t, settings["enabled"])
    done, stops = sent_keys(), opted_out()
    results = []
    for e in events:
        m = touch.render_messages(e, templates, settings)
        jobs = [("sms", p) for p in e["phones"]] + [("email", a) for a in e["emails"]]
        for channel, dest in jobs:
            k = f"{e['key']}|{channel}|{dest}"  # same format as channel_keys()
            if k in done:
                continue
            if channel == "sms" and dest in stops:
                status = "skipped: opted out of texts"
            elif channel == "sms" and not SMS_READY:
                status = "skipped: texting not set up"
            elif channel == "email" and not EMAIL_READY:
                status = "skipped: email not set up"
            elif dry_run:
                status = "preview only"
            else:
                try:
                    if channel == "sms":
                        send_sms(dest, m["text"])
                    else:
                        send_email(dest, m["subj"], m["email"])
                    status = "sent"
                except Exception as ex:  # record and keep going
                    status = "failed: " + str(ex)[:250]
            row = {"k": k, "at": dt.datetime.now(TZ).replace(tzinfo=None), "occ": e["occ"], "who": e["who"],
                   "channel": channel, "dest": dest, "status": status}
            results.append(row)
            # Only real sends are recorded, so a failure or a preview is retried on the next run.
            if status == "sent":
                with engine.begin() as c:
                    c.execute(insert(sent_t).values(**row))
    kv_set("last_run", {"at": dt.datetime.now(TZ).strftime("%b %d, %Y %I:%M %p"), "dry_run": dry_run,
                        "counts": {s: sum(1 for r in results if r["status"].split(":")[0] == s)
                                   for s in {r["status"].split(":")[0] for r in results}}})
    if results and not dry_run and EMAIL_READY and SUMMARY_TO:
        lines = [f"{r['status']:<28} {touch.OCC_LABEL[r['occ']]:<20} {r['who']} ({r['channel']} {r['dest']})" for r in results]
        try:
            send_email(SUMMARY_TO, f"TouchPoint: {sum(r['status'] == 'sent' for r in results)} messages sent today",
                       "Today's TouchPoint run:\n\n" + "\n".join(lines))
        except Exception:
            pass
    return results


# ---------- security ----------
@app.before_request
def guard():
    if request.endpoint in ("login", "health", "run", "twilio_inbound", "static", "service_worker", "offline"):
        return
    if not session.get("ok"):
        return redirect(url_for("login"))
    if request.method == "POST" and not hmac.compare_digest(request.form.get("csrf", ""), session.get("csrf", "")):
        abort(400)


@app.template_filter("md")
def fmt_md(d):
    return f"{d:%a}, {d:%b} {d.day}"


@app.template_filter("when")
def fmt_when(d):
    return f"{d:%b} {d.day}, {d.hour % 12 or 12}:{d:%M} {'AM' if d.hour < 12 else 'PM'}"


@app.context_processor
def inject():
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    return {"csrf": session["csrf"], "fmt_phone": touch.fmt_phone, "OCC_LABEL": touch.OCC_LABEL}


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        if not APP_PASSWORD:
            flash("Set APP_PASSWORD in Render's Environment settings first.")
        elif hmac.compare_digest(request.form.get("password", ""), APP_PASSWORD):
            session.clear()
            session.permanent = True
            session["ok"] = True
            return redirect(url_for("dashboard"))
        else:
            flash("That password isn't right.")
    return render_template("login.html")


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.get("/health")
def health():
    return "ok"


@app.get("/sw.js")
def service_worker():
    resp = send_from_directory(app.static_folder, "sw.js", mimetype="application/javascript", max_age=0)
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.get("/offline")
def offline():
    return render_template("offline.html")


@app.after_request
def no_store_pages(resp):
    # Pages hold client names and numbers: tell the phone not to keep copies of them.
    if resp.mimetype == "text/html" and request.endpoint not in ("offline", "login"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/run", methods=["POST"])
def run():
    token = request.headers.get("X-Run-Token", "")
    if not RUN_TOKEN or not hmac.compare_digest(token, RUN_TOKEN):
        abort(403)
    results = run_sends(DRY_RUN)
    return {"dry_run": DRY_RUN, "results": len(results), "sent": sum(r["status"] == "sent" for r in results)}


@app.post("/twilio/sms")
def twilio_inbound():
    """Twilio calls this when a client replies. STOP removes them from texts; START adds them back."""
    from twilio.request_validator import RequestValidator
    url = request.url.replace("http://", "https://", 1) if os.environ.get("RENDER") else request.url
    if not TWILIO_TOKEN or not RequestValidator(TWILIO_TOKEN).validate(url, request.form, request.headers.get("X-Twilio-Signature", "")):
        abort(403)
    phone = touch.digits(request.form.get("From", ""))
    word = request.form.get("Body", "").strip().upper()
    stops = opted_out()
    if word in {"STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT", "REVOKE", "OPTOUT"}:
        stops.add(phone)
    elif word in {"START", "UNSTOP", "YES"}:
        stops.discard(phone)
    kv_set("sms_optout", sorted(stops))
    return '<?xml version="1.0" encoding="UTF-8"?><Response></Response>', 200, {"Content-Type": "text/xml"}


# ---------- pages ----------
@app.get("/")
def dashboard():
    t = today()
    settings = get_settings()
    contacts = all_contacts()
    active = [c for c in contacts if not c["paused"]]
    upcoming = touch.events_between(active, t, t + dt.timedelta(days=30), settings["enabled"])
    groups = []
    for e in upcoming:
        label = touch.OCC_LABEL[e["occ"]]
        g = next((g for g in groups if g["date"] == e["date"] and g["occ"] == e["occ"]), None)
        if not g:
            g = {"date": e["date"], "occ": e["occ"], "label": label, "events": []}
            groups.append(g)
        g["events"].append(e)
    with engine.connect() as c:
        log = [dict(r._mapping) for r in c.execute(select(sent_t).order_by(sent_t.c.at.desc()).limit(60))]
    done, templates = sent_keys(), get_templates()
    due = []
    for e in touch.events_between(active, t - dt.timedelta(days=1), t + dt.timedelta(days=2), settings["enabled"]):
        keys = channel_keys(e)
        if keys and all(k in done for k in keys):
            continue
        g = next((g for g in due if g["date"] == e["date"] and g["occ"] == e["occ"]), None)
        if not g:
            g = {"date": e["date"], "occ": e["occ"], "label": touch.OCC_LABEL[e["occ"]], "events": []}
            due.append(g)
        g["events"].append({**e, "msg": touch.render_messages(e, templates, settings)})
    return render_template("dashboard.html", today=t, groups=groups, contacts=contacts, log=log, due=due,
                           stops=opted_out(), last_run=kv_get("last_run", None), settings=settings,
                           dry_run=DRY_RUN, sms_ready=SMS_READY, email_ready=EMAIL_READY,
                           using_sqlite=USING_SQLITE, preview=session.pop("preview", None))


@app.post("/upload")
def upload():
    f = request.files.get("file")
    if not f:
        flash("Choose the HealthSherpa CSV file first.")
        return redirect(url_for("dashboard"))
    try:
        new = touch.parse_csv(f.read().decode("utf-8-sig", errors="replace"))
    except ValueError as ex:
        flash(str(ex))
        return redirect(url_for("dashboard"))
    paused = {c["id"] for c in all_contacts() if c["paused"]}
    with engine.begin() as c:
        c.execute(delete(contacts_t))
        for row in {r["id"]: r for r in new}.values():
            c.execute(insert(contacts_t).values(**row, paused=row["id"] in paused))
    no_email = sum(1 for r in new if not r["email"])
    no_phone = sum(1 for r in new if not r["phone"])
    flash(f"Loaded {len(new)} clients. {no_email} have no email, {no_phone} have no valid phone. "
          "Medicare numbers, medications and notes were not saved.")
    return redirect(url_for("dashboard"))


@app.post("/contacts/<cid>/pause")
def toggle_pause(cid):
    with engine.begin() as c:
        row = c.execute(select(contacts_t.c.paused).where(contacts_t.c.id == cid)).first()
        if row:
            c.execute(update(contacts_t).where(contacts_t.c.id == cid).values(paused=not row[0]))
    return redirect(url_for("dashboard") + "#clients")


@app.post("/run-now")
def run_now():
    preview = request.form.get("mode") != "send"
    results = run_sends(True if preview else DRY_RUN)
    session["preview"] = {"preview": preview or DRY_RUN, "rows": [
        {k: (v.isoformat() if isinstance(v, dt.datetime) else v) for k, v in r.items()} for r in results]}
    if not results:
        flash("Nothing is due today or yesterday that hasn't already gone out.")
    return redirect(url_for("dashboard"))


@app.post("/test-email")
def test_email():
    """Send one email to the agent's own address to prove the Gmail settings work."""
    to = SUMMARY_TO or SMTP_USER
    if not EMAIL_READY or not to:
        flash("Email isn't set up yet: add SMTP_USER and SMTP_PASSWORD on Render.")
    else:
        try:
            send_email(to, "TouchPoint test email",
                       "This is a test from TouchPoint. If you're reading it, email sending works.")
            flash(f"Test email sent to {to}. Check that inbox (and the spam folder).")
        except smtplib.SMTPAuthenticationError:
            flash("Gmail rejected the login. Check that SMTP_USER is the full Gmail address and SMTP_PASSWORD "
                  "is the 16-character app password with no spaces.")
        except Exception as ex:
            flash("The test email failed: " + str(ex)[:200])
    return redirect(url_for("dashboard"))


@app.post("/mark-sent")
def mark_sent():
    """Record a message your dad sent by hand from his phone, so the daily run doesn't send it again."""
    key, t = request.form.get("key", ""), today()
    settings = get_settings()
    match = [e for e in touch.events_between(all_contacts(active_only=True), t - dt.timedelta(days=7),
                                             t + dt.timedelta(days=7), settings["enabled"]) if e["key"] == key]
    if match:
        e, done = match[0], sent_keys()
        with engine.begin() as c:
            for k in channel_keys(e):
                if k not in done:
                    channel, dest = k.rsplit("|", 2)[-2:]
                    c.execute(insert(sent_t).values(k=k, at=dt.datetime.now(TZ).replace(tzinfo=None), occ=e["occ"],
                                                    who=e["who"], channel=channel, dest=dest, status="sent by hand"))
    return redirect(url_for("dashboard") + "#due")


@app.route("/messages", methods=["GET", "POST"])
def messages():
    if request.method == "POST":
        if request.form.get("reset"):
            saved = kv_get("templates", {})
            saved.pop(request.form["reset"], None)
            kv_set("templates", saved)
            flash(f"{touch.OCC_LABEL[request.form['reset']]} reset to the original wording.")
        else:
            kv_set("settings", {"agent": request.form.get("agent", "").strip(),
                                "phone": request.form.get("phone", "").strip(),
                                "stop_line": bool(request.form.get("stop_line")),
                                "enabled": {occ: bool(request.form.get("on_" + occ)) for occ, _ in touch.OCCASIONS}})
            kv_set("templates", {occ: {f: request.form.get(f"{occ}_{f}", "") for f in ("text", "subj", "email")}
                                 for occ, _ in touch.OCCASIONS})
            flash("Saved.")
        return redirect(url_for("messages"))
    return render_template("messages.html", settings=get_settings(), templates=get_templates(), occasions=touch.OCCASIONS)


if __name__ == "__main__":
    app.run(debug=True)
