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
from markupsafe import escape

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
# Render sits in front of the app; trust its https header so links and Twilio signatures use https.
from werkzeug.middleware.proxy_fix import ProxyFix
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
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
# Who has agreed to get texts, how, and when (carriers can ask for this record).
consent_t = Table("sms_consent", md,
                  Column("phone", String(10), primary_key=True), Column("name", String(200)),
                  Column("method", String(60)), Column("at", DateTime))
md.create_all(engine)

BUSINESS_NAME = os.environ.get("BUSINESS_NAME", "")
CONTACT_EMAIL = os.environ.get("CONTACT_EMAIL", SMTP_USER)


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


def consents():
    with engine.connect() as c:
        return {r.phone: dict(r._mapping) for r in c.execute(select(consent_t))}


def add_consent(phone, name, method):
    with engine.begin() as c:
        c.execute(delete(consent_t).where(consent_t.c.phone == phone))
        c.execute(insert(consent_t).values(phone=phone, name=name[:200], method=method,
                                           at=dt.datetime.now(TZ).replace(tzinfo=None)))


def remove_consent(phone):
    with engine.begin() as c:
        c.execute(delete(consent_t).where(consent_t.c.phone == phone))


def business():
    s = get_settings()
    return {"name": BUSINESS_NAME or s.get("agent") or "TouchPoint", "agent": s.get("agent", ""),
            "phone": s.get("phone", ""), "email": CONTACT_EMAIL}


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
    done, stops, ok_to_text = sent_keys(), opted_out(), consents()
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
            elif channel == "sms" and dest not in ok_to_text:
                status = "skipped: hasn't agreed to texts"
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
    if request.endpoint in ("login", "health", "run", "twilio_inbound", "static", "service_worker", "offline",
                            "privacy", "sms_terms", "text_signup"):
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
    stops, reply = opted_out(), ""
    b = business()
    if word in {"STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT", "REVOKE", "OPTOUT"}:
        stops.add(phone)
        remove_consent(phone)  # Twilio sends the standard opt-out confirmation itself
    elif word in {"START", "UNSTOP"}:
        stops.discard(phone)
        add_consent(phone, "", "replied START")
    elif word in {"HELP", "INFO"}:
        reply = (f"{b['name']}: birthday, holiday and check-in texts from your Medicare agent. "
                 f"Help: {b['phone'] or b['email']}. Msg & data rates may apply. Reply STOP to opt out.")
    kv_set("sms_optout", sorted(stops))
    body = f"<Message>{escape(reply)}</Message>" if reply else ""
    return f'<?xml version="1.0" encoding="UTF-8"?><Response>{body}</Response>', 200, {"Content-Type": "text/xml"}


# ---------- public pages (Twilio and the carriers review these) ----------
CONSENT_TEXT = ("Yes, I agree to receive recurring text messages from {name} with birthday wishes, holiday "
                "greetings and check-ins about my Medicare coverage, about 8 messages a year. Message and data "
                "rates may apply. Reply HELP for help and STOP to opt out at any time. Consent is not a condition "
                "of any purchase.")


@app.get("/privacy")
def privacy():
    return render_template("privacy.html", b=business(), updated="December 10, 2026")


@app.get("/sms-terms")
def sms_terms():
    return render_template("sms_terms.html", b=business(), updated="December 10, 2026")


@app.route("/text-signup", methods=["GET", "POST"])
def text_signup():
    b = business()
    consent = CONSENT_TEXT.format(name=b["name"])
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    if request.method == "POST":
        if not hmac.compare_digest(request.form.get("csrf", ""), session.get("csrf", "")) or request.form.get("website"):
            abort(400)
        name = request.form.get("name", "").strip()
        phone = touch.digits(request.form.get("phone", ""))
        if not name or not phone:
            return render_template("text_signup.html", b=b, consent=consent, error="Please enter your name and a 10-digit mobile number.",
                                   form=request.form), 400
        if not request.form.get("agree"):
            return render_template("text_signup.html", b=b, consent=consent, error="Please check the box to agree to receive texts.",
                                   form=request.form), 400
        add_consent(phone, name, "web sign-up form")
        stops = opted_out()
        stops.discard(phone)
        kv_set("sms_optout", sorted(stops))
        if SMS_READY and not DRY_RUN:
            try:
                send_sms(phone, f"{b['name']}: You're signed up for birthday, holiday and check-in texts. "
                                "About 8 msgs/yr. Msg & data rates may apply. Reply HELP for help, STOP to opt out.")
            except Exception:
                pass
        return render_template("text_signup.html", b=b, consent=consent, done=True)
    return render_template("text_signup.html", b=b, consent=consent, form={})


@app.post("/contacts/<cid>/consent")
def toggle_consent(cid):
    """The agent records that a client agreed to texts in person or by phone, or removes it."""
    with engine.connect() as c:
        row = c.execute(select(contacts_t).where(contacts_t.c.id == cid)).first()
    if row and row.phone:
        if row.phone in consents():
            remove_consent(row.phone)
        else:
            add_consent(row.phone, f"{row.first} {row.last}", "verbal, recorded by agent")
            stops = opted_out()
            stops.discard(row.phone)
            kv_set("sms_optout", sorted(stops))
    return redirect(url_for("dashboard") + "#clients")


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
                           stops=opted_out(), ok_to_text=consents(), last_run=kv_get("last_run", None), settings=settings,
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
