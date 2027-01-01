"""HTTP: Twilio webhooks, the dashboard, and the simulator."""

import hashlib
import hmac
import logging
import re
import threading
import time as systime
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, time, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlparse
from xml.sax.saxutils import escape, quoteattr
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import booking, calls, clock, outbox, owner, provider as sms, registration, reviews, slots
from .config import Settings
from .db import Database, many, one, set_slugs
from .phones import normalize, pretty

log = logging.getLogger("autopilot")
HERE = Path(__file__).parent
ZONES = ["America/New_York", "America/Detroit", "America/Chicago", "America/Denver", "America/Phoenix",
         "America/Los_Angeles", "America/Anchorage", "Pacific/Honolulu"]
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
SESSION_SECONDS = 14 * 86400
DEMO_CUSTOMERS = {"+13055550123": "Cell phone", "+13055550177": "Another cell phone", "+13055550199": "Landline"}
DEMO_NAME = "Joe's Plumbing"


class Form(dict):
    """Posted fields, plus the raw pairs needed to check Twilio's signature."""

    pairs: list


async def read_form(request: Request) -> Form:
    body = await request.body()
    if len(body) > 100_000:
        raise HTTPException(413)
    pairs = parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True)
    form = Form(pairs)
    form.pairs = pairs
    return form


def xml(inner: str) -> Response:
    return Response(f'<?xml version="1.0" encoding="UTF-8"?><Response>{inner}</Response>', media_type="text/xml")


def tick(db: Database, sender) -> None:
    """One round of background work."""
    with db.tx() as c:
        outbox.recover_stuck(c)
        calls.close_forgotten(c)
        reviews.ask_owner_about_finished_jobs(c)
    outbox.send_due(db, sender)


def create_app(settings: Settings, sender=None, run_worker: bool = True) -> FastAPI:
    db = Database(settings.database_path)
    if sender is None:
        sender = sms.Simulator() if settings.simulator else sms.Twilio(
            settings.twilio_account_sid, settings.twilio_auth_token, settings.public_url)
    wake, stop = threading.Event(), threading.Event()
    health = {"last_tick": systime.monotonic()}

    def work():
        while not stop.is_set():
            try:
                tick(db, sender)
                health["last_tick"] = systime.monotonic()
            except Exception:
                log.exception("Background work failed, trying again")
            wake.wait(1)
            wake.clear()

    @asynccontextmanager
    async def lifespan(_):
        if settings.simulator:
            _seed_demo(db)
        worker = threading.Thread(target=work, daemon=True, name="worker") if run_worker else None
        if worker:
            worker.start()
        yield
        stop.set()
        wake.set()
        if worker:
            worker.join(timeout=20)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.db, app.state.sender = db, sender
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.filters["phone"] = lambda p: pretty(p) if p else "Hidden number"
    templates.env.globals.update(simulator=settings.simulator, locked=bool(settings.admin_password), DAYS=DAYS)

    def local(value: str, tz: str) -> str:
        dt = clock.parse(value).astimezone(ZoneInfo(tz))
        return f"{dt:%a %b} {dt.day}, {dt.hour % 12 or 12}:{dt:%M %p}"

    templates.env.filters["local"] = local

    # ---- protection -------------------------------------------------------

    def sign(stamp: str) -> str:
        return hmac.new(settings.secret_key.encode(), f"session:{stamp}".encode(), hashlib.sha256).hexdigest()

    def signed_in(request: Request) -> bool:
        if not settings.admin_password:
            return True  # only possible in simulator mode on this computer
        stamp, _, mark = request.cookies.get("session", "").partition(".")
        return (stamp.isdigit() and hmac.compare_digest(mark.encode(), sign(stamp).encode())
                and systime.time() - int(stamp) < SESSION_SECONDS)

    def staff(request: Request):
        if not signed_in(request):
            if request.method == "GET" and "json" not in request.headers.get("accept", ""):
                raise HTTPException(303, headers={"Location": "/login"})
            raise HTTPException(401)
        origin = request.headers.get("origin")
        if request.method != "GET" and origin and urlparse(origin).netloc not in (
                request.headers.get("host"), urlparse(settings.public_url).netloc):
            raise HTTPException(403, "Cross-site request refused")

    def simulator_only(_=Depends(staff)):
        if not settings.simulator:
            raise HTTPException(404)

    async def twilio_form(request: Request) -> Form:
        form = await read_form(request)
        if settings.simulator:
            raise HTTPException(404)
        url = settings.public_url + request.url.path + (f"?{request.url.query}" if request.url.query else "")
        if not sms.signature_ok(settings.twilio_auth_token, url, form.pairs, request.headers.get("x-twilio-signature", "")):
            raise HTTPException(403, "Bad signature")
        return form

    # ---- Twilio webhooks --------------------------------------------------

    def business_for(c, number):
        return one(c, "SELECT * FROM businesses WHERE business_number = ? AND active = 1", normalize(number) or "")

    SORRY = f"<Say>{calls.TEXTING_NOW}</Say>"
    SORRY_NO_TEXT = "<Say>Sorry we missed your call. We'll get back to you as soon as we can. Goodbye.</Say>"
    SORRY_HIDDEN = "<Say>Sorry we missed your call. Please call again with your number showing. Goodbye.</Say>"

    def goodbye(c, sid):
        """Only promise a text when one is on its way."""
        call = one(c, "SELECT phone FROM calls WHERE call_sid = ?", sid)
        if call is None or call["phone"] is None:
            return SORRY_HIDDEN
        return SORRY if calls.was_texted(c, sid) else SORRY_NO_TEXT

    def after_missed(c, biz, sid):
        """Ask for consent if this business requires it, otherwise text straight away."""
        if calls.must_ask(c, biz, sid):
            action = quoteattr(f"{settings.public_url}/twilio/consent?call={sid}")
            return (f'<Gather numDigits="1" timeout="6" action={action}><Say>{escape(calls.consent_script(biz["name"]))}</Say>'
                    f"</Gather>{SORRY_NO_TEXT}")
        calls.mark_missed(c, sid)
        return goodbye(c, sid)

    @app.post("/twilio/voice")
    def voice(form: Form = Depends(twilio_form)):
        sid = form.get("CallSid", "")
        with db.tx() as c:
            biz = business_for(c, form.get("To"))
            if biz is None or not sid:
                return xml("<Reject/>")
            calls.record(c, biz, sid, form.get("From"))
            farewell = after_missed(c, biz, sid) if biz["call_mode"] == "forwarded" else ""
        wake.set()
        if biz["call_mode"] == "forwarded":
            return xml(farewell)
        base = settings.public_url
        return xml(f'<Dial answerOnBridge="true" timeout="{biz["ring_seconds"]}" action={quoteattr(base + "/twilio/after-dial")}>'
                   f'<Number url={quoteattr(f"{base}/twilio/whisper?parent={sid}")}>{biz["owner_phone"]}</Number></Dial>')

    @app.post("/twilio/whisper")
    def whisper(parent: str, form: Form = Depends(twilio_form)):
        """Played to the owner only. Voicemail can't press 1, so it never counts as an answer."""
        with db.tx() as c:
            row = one(c, "SELECT b.name FROM calls k JOIN businesses b ON b.id = k.business_id WHERE k.call_sid = ?", parent)
        if row is None:
            return xml("<Hangup/>")
        action = quoteattr(f"{settings.public_url}/twilio/accept?parent={parent}")
        return xml(f'<Gather numDigits="1" timeout="8" action={action}><Say>Call for {escape(row["name"])}. '
                   "Press 1 to answer.</Say></Gather><Hangup/>")

    @app.post("/twilio/accept")
    def accept(parent: str, form: Form = Depends(twilio_form)):
        if form.get("Digits") != "1":
            return xml("<Hangup/>")
        with db.tx() as c:
            calls.mark_answered(c, parent)
        return xml("")

    @app.post("/twilio/after-dial")
    def after_dial(form: Form = Depends(twilio_form)):
        sid = form.get("CallSid", "")
        with db.tx() as c:
            biz = one(c, "SELECT b.* FROM calls k JOIN businesses b ON b.id = k.business_id WHERE k.call_sid = ?", sid)
            farewell = "" if biz is None or calls.was_answered(c, sid) else after_missed(c, biz, sid)
        wake.set()
        return xml(farewell)

    @app.post("/twilio/consent")
    def consent(call: str, form: Form = Depends(twilio_form)):
        with db.tx() as c:
            calls.mark_missed(c, call, agreed=form.get("Digits") == "1")
            farewell = goodbye(c, call)
        wake.set()
        return xml(farewell)

    @app.post("/twilio/call-status")
    def call_status(form: Form = Depends(twilio_form)):
        """Safety net: also catches callers who hang up while it is still ringing."""
        if form.get("CallStatus") in ("completed", "busy", "no-answer", "failed", "canceled"):
            with db.tx() as c:
                calls.mark_missed(c, form.get("CallSid", ""))
            wake.set()
        return Response(status_code=204)

    def incoming_text(c, biz, phone, body, sid):
        if phone == biz["owner_phone"]:
            if outbox.record_inbound(c, biz, None, phone, body, sid):
                owner.handle_text(c, biz, body)
            return
        contact = booking.get_contact(c, biz, phone)
        if outbox.record_inbound(c, biz, contact, phone, body, sid):
            booking.handle_text(c, biz, contact, body)

    @app.post("/twilio/sms")
    def sms_in(form: Form = Depends(twilio_form)):
        phone, sid = normalize(form.get("From")), form.get("MessageSid")
        body = form.get("Body", "").strip()
        if form.get("NumMedia", "0") not in ("", "0"):
            body = (body + " [sent a photo: see it in Twilio]").strip()
        with db.tx() as c:
            biz = business_for(c, form.get("To"))
            if biz is not None and phone and sid and body:
                incoming_text(c, biz, phone, body, sid)
        wake.set()
        return xml("")

    @app.post("/twilio/sms-status")
    def sms_status(m: int, form: Form = Depends(twilio_form)):
        with db.tx() as c:
            outbox.delivery_report(c, m, form.get("MessageSid", ""), form.get("MessageStatus", ""), form.get("ErrorCode", ""))
        wake.set()
        return Response(status_code=204)

    @app.get("/health")
    def healthcheck():
        with db.tx() as c:
            one(c, "SELECT 1")
        late = run_worker and systime.monotonic() - health["last_tick"] > 120
        return JSONResponse({"ok": not late}, status_code=503 if late else 200)

    # ---- public policy pages (no sign-in: carriers and customers must be able to read them) ---

    @app.get("/p/{slug}/{page}", response_class=HTMLResponse)
    def policy(request: Request, slug: str, page: str):
        with db.tx() as c:
            biz = one(c, "SELECT * FROM businesses WHERE slug = ?", slug)
        if biz is None or page not in ("privacy", "terms", "texting") or registration.missing_details(biz):
            raise HTTPException(404)
        return templates.TemplateResponse(request, f"public_{page}.html", {
            "biz": biz, "date": registration.POLICY_DATE, "links": registration.links(biz, settings.public_url),
            "call_script": calls.consent_script(biz["name"]), "automatic_script": calls.TEXTING_NOW,
            "verbal_script": registration.VERBAL_SCRIPT.format(name=biz["name"])})

    # ---- sign in ----------------------------------------------------------

    failures: list[float] = []

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request):
        return templates.TemplateResponse(request, "login.html", {"error": ""})

    @app.post("/login")
    def login(request: Request, form: Form = Depends(read_form)):
        recent = [t for t in failures if systime.monotonic() - t < 300]
        failures[:] = recent
        if len(recent) >= 10:
            return templates.TemplateResponse(request, "login.html",
                                              {"error": "Too many tries. Wait 5 minutes."}, status_code=429)
        given = form.get("password", "").encode()
        if not settings.admin_password or not hmac.compare_digest(given, settings.admin_password.encode()):
            failures.append(systime.monotonic())
            return templates.TemplateResponse(request, "login.html", {"error": "Wrong password."}, status_code=401)
        stamp = str(int(systime.time()))
        response = RedirectResponse("/simulator" if settings.simulator else "/", 303)
        response.set_cookie("session", f"{stamp}.{sign(stamp)}", max_age=SESSION_SECONDS, httponly=True,
                            samesite="lax", secure=settings.public_url.startswith("https://"))
        return response

    @app.post("/logout", dependencies=[Depends(staff)])
    def logout():
        response = RedirectResponse("/login", 303)
        response.delete_cookie("session")
        return response

    # ---- dashboard --------------------------------------------------------

    def need_business(c, biz_id: int):
        biz = one(c, "SELECT * FROM businesses WHERE id = ?", biz_id)
        if biz is None:
            raise HTTPException(404)
        return biz

    @app.get("/", response_class=HTMLResponse, dependencies=[Depends(staff)])
    def home(request: Request):
        with db.tx() as c:
            rows = many(c, "SELECT * FROM businesses ORDER BY name")
        if len(rows) == 1:
            return RedirectResponse(f"/b/{rows[0]['id']}", 303)
        return templates.TemplateResponse(request, "home.html", {"businesses": rows, "biz": None})

    @app.get("/b/{biz_id}", response_class=HTMLResponse, dependencies=[Depends(staff)])
    def overview(request: Request, biz_id: int, note: str = ""):
        now = clock.now()
        since, week = clock.iso(now - timedelta(days=30)), clock.iso(now - timedelta(days=7))
        with db.tx() as c:
            biz = need_business(c, biz_id)

            def count(sql):
                return one(c, sql, biz_id, since)[0]

            data = {
                "missed": count("SELECT COUNT(*) FROM calls WHERE business_id = ? AND outcome = 'missed' AND created_at > ?"),
                "texted": count("SELECT COUNT(*) FROM messages WHERE business_id = ? AND kind = 'missed_call' "
                                "AND status IN ('sent', 'delivered') AND created_at > ?"),
                "booked": count("SELECT COUNT(*) FROM appointments WHERE business_id = ? AND source = 'sms' "
                                "AND status != 'cancelled' AND created_at > ?"),
                "asked": count("SELECT COUNT(*) FROM messages WHERE business_id = ? AND kind = 'review' "
                               "AND status IN ('sent', 'delivered') AND created_at > ?"),
                "visits": [dict(r, label=slots.appointment_label(r, biz), over=r["starts_at"] <= clock.iso(now))
                           for r in many(c, """SELECT a.*, k.phone, k.name FROM appointments a
                                               JOIN contacts k ON k.id = a.contact_id
                                               WHERE a.business_id = ? AND a.status = 'booked' ORDER BY a.starts_at""", biz_id)],
                "recent_calls": many(c, """SELECT k.*, p.id AS contact_id, p.name FROM calls k LEFT JOIN contacts p
                                           ON p.business_id = k.business_id AND p.phone = k.phone
                                           WHERE k.business_id = ? ORDER BY k.id DESC LIMIT 15""", biz_id),
                "blocks": many(c, "SELECT * FROM blocks WHERE business_id = ? AND ends_at > ? ORDER BY starts_at",
                               biz_id, clock.iso(now)),
                "trouble": many(c, """SELECT * FROM messages WHERE business_id = ? AND status IN ('failed', 'unknown')
                                      AND created_at > ? ORDER BY id DESC LIMIT 10""", biz_id, week),
            }
        return templates.TemplateResponse(request, "overview.html", {"biz": biz, "note": note[:200], **data})

    @app.get("/b/{biz_id}/contacts/{contact_id}", response_class=HTMLResponse, dependencies=[Depends(staff)])
    def conversation(request: Request, biz_id: int, contact_id: int):
        with db.tx() as c:
            biz = need_business(c, biz_id)
            contact = one(c, "SELECT * FROM contacts WHERE id = ? AND business_id = ?", contact_id, biz_id)
            if contact is None:
                raise HTTPException(404)
            thread = many(c, "SELECT * FROM messages WHERE contact_id = ? ORDER BY id", contact_id)
            visits = [dict(r, label=slots.appointment_label(r, biz)) for r in many(
                c, "SELECT * FROM appointments WHERE contact_id = ? ORDER BY starts_at DESC", contact_id)]
        return templates.TemplateResponse(request, "contact.html",
                                          {"biz": biz, "contact": contact, "thread": thread, "visits": visits})

    @app.post("/b/{biz_id}/contacts/{contact_id}/erase", dependencies=[Depends(staff)])
    def erase(biz_id: int, contact_id: int):
        with db.tx() as c:
            biz = need_business(c, biz_id)
            contact = one(c, "SELECT * FROM contacts WHERE id = ? AND business_id = ?", contact_id, biz_id)
            if contact is None:
                raise HTTPException(404)
            booking.erase(c, biz, contact)
        return back(biz_id, "Customer data erased.")

    @app.get("/b/{biz_id}/registration", response_class=HTMLResponse, dependencies=[Depends(staff)])
    def registration_page(request: Request, biz_id: int):
        with db.tx() as c:
            biz = need_business(c, biz_id)
        return templates.TemplateResponse(request, "registration.html", {
            "biz": biz, "missing": registration.missing_details(biz), "a": registration.answers(biz, settings.public_url),
            "not_public": not settings.public_url.startswith("https://")})

    @app.post("/b/{biz_id}/registration/press-1", dependencies=[Depends(staff)])
    def require_press_1(biz_id: int):
        with db.tx() as c:
            c.execute("UPDATE businesses SET text_consent = 'press_1' WHERE id = ?", (need_business(c, biz_id)["id"],))
        return RedirectResponse(f"/b/{biz_id}/registration", 303)

    def back(biz_id: int, note: str = ""):
        from urllib.parse import quote
        return RedirectResponse(f"/b/{biz_id}" + (f"?note={quote(note)}" if note else ""), 303)

    @app.post("/b/{biz_id}/contacts/{contact_id}/name", dependencies=[Depends(staff)])
    def rename(biz_id: int, contact_id: int, form: Form = Depends(read_form)):
        with db.tx() as c:
            c.execute("UPDATE contacts SET name = ? WHERE id = ? AND business_id = ?",
                      (form.get("name", "").strip()[:60], contact_id, biz_id))
        return RedirectResponse(f"/b/{biz_id}/contacts/{contact_id}", 303)

    @app.post("/b/{biz_id}/visits/{appt_id}/{action}", dependencies=[Depends(staff)])
    def close_visit(biz_id: int, appt_id: int, action: str):
        with db.tx() as c:
            biz = need_business(c, biz_id)
            appt = one(c, "SELECT * FROM appointments WHERE id = ? AND business_id = ?", appt_id, biz_id)
            if appt is None or action not in ("done", "not-done", "cancel"):
                raise HTTPException(404)
            if action == "done":
                note = reviews.complete_job(c, biz, appt)
            elif action == "cancel":
                contact = one(c, "SELECT * FROM contacts WHERE id = ?", appt["contact_id"])
                booking.cancel(c, biz, contact, appt, by_owner=True)
                note = "Visit cancelled."
            else:
                c.execute("UPDATE appointments SET status = 'not_done' WHERE id = ? AND status = 'booked'", (appt_id,))
                note = "Closed without a review request."
        wake.set()
        return back(biz_id, note)

    @app.post("/b/{biz_id}/walk-in", dependencies=[Depends(staff)])
    def walk_in(biz_id: int, form: Form = Depends(read_form)):
        phone = normalize(form.get("phone"))
        with db.tx() as c:
            biz = need_business(c, biz_id)
            note = (reviews.walk_in(c, biz, phone, form.get("name", "").strip()) if phone
                    else "That isn't a valid US phone number.")
        wake.set()
        return back(biz_id, note)

    @app.post("/b/{biz_id}/blocks", dependencies=[Depends(staff)])
    def block(biz_id: int, form: Form = Depends(read_form)):
        with db.tx() as c:
            biz = need_business(c, biz_id)
            tz = ZoneInfo(biz["timezone"])
            try:
                day = datetime.strptime(form.get("day", ""), "%Y-%m-%d").date()
                first = time.fromisoformat(form["from"]) if form.get("from") else time(0)
                start = datetime.combine(day, first, tz)
                end = (datetime.combine(day, time.fromisoformat(form["to"]), tz) if form.get("to")
                       else datetime.combine(day + timedelta(days=1), time(0), tz))
            except ValueError:
                return back(biz_id, "Please pick a date.")
            if end <= start:
                return back(biz_id, "The end time must be after the start time.")
            note = owner.add_block(c, biz, start, end, f"{day:%a %b} {day.day}")
        return back(biz_id, note)

    @app.post("/b/{biz_id}/blocks/{block_id}/delete", dependencies=[Depends(staff)])
    def unblock(biz_id: int, block_id: int):
        with db.tx() as c:
            c.execute("DELETE FROM blocks WHERE id = ? AND business_id = ?", (block_id, biz_id))
        return back(biz_id, "Time opened again.")

    @app.get("/b/{biz_id}/settings", response_class=HTMLResponse, dependencies=[Depends(staff)])
    def settings_page(request: Request, biz_id: int):
        with db.tx() as c:
            biz = need_business(c, biz_id)
        return templates.TemplateResponse(request, "settings.html",
                                          {"biz": biz, "values": dict(biz), "zones": ZONES, "errors": []})

    @app.get("/new", response_class=HTMLResponse, dependencies=[Depends(staff)])
    def new_page(request: Request):
        values = {"name": "", "timezone": ZONES[0], "business_number": "", "owner_phone": "", "call_mode": "forwarded",
                  "ring_seconds": 15, "work_days": "0,1,2,3,4", "day_start": 8, "day_end": 18, "slot_minutes": 120,
                  "notice_minutes": 120, "review_url": "", "review_delay_minutes": 30, "active": 1, "text_consent": "automatic",
                  **{k: "" for k in (*registration.DETAILS, "privacy_url", "terms_url")}}
        return templates.TemplateResponse(request, "settings.html",
                                          {"biz": None, "values": values, "zones": ZONES, "errors": []})

    def save(request: Request, biz_id: int | None, form: Form):
        values, errors = _check_business(form)
        with db.tx() as c:
            biz = need_business(c, biz_id) if biz_id else None
            if not errors and one(c, "SELECT 1 FROM businesses WHERE business_number = ? AND id IS NOT ?",
                                  values["business_number"], biz_id):
                errors.append("Another business already uses that text number.")
            if not errors:
                if biz_id:
                    c.execute(f"UPDATE businesses SET {', '.join(f'{k} = ?' for k in values)} WHERE id = ?",
                              (*values.values(), biz_id))
                    if values["owner_phone"] != biz["owner_phone"]:
                        c.execute("UPDATE businesses SET owner_opted_out = 0 WHERE id = ?", (biz_id,))
                    if not values["active"]:  # don't let old texts go out if it's switched on again later
                        c.execute("UPDATE messages SET status = 'dropped', error = 'Paused' "
                                  "WHERE business_id = ? AND status = 'queued'", (biz_id,))
                else:
                    biz_id = c.execute(f"INSERT INTO businesses ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                                       tuple(values.values())).lastrowid
                    set_slugs(c)
        if errors:
            return templates.TemplateResponse(request, "settings.html", {
                "biz": biz, "values": {**values, **{k: form.get(k, "") for k in ("business_number", "owner_phone", "public_phone")}},
                "zones": ZONES, "errors": errors}, status_code=400)
        return back(biz_id, "Saved.")

    @app.post("/b/{biz_id}/settings", dependencies=[Depends(staff)])
    def save_settings(request: Request, biz_id: int, form: Form = Depends(read_form)):
        return save(request, biz_id, form)

    @app.post("/new", dependencies=[Depends(staff)])
    def create_business(request: Request, form: Form = Depends(read_form)):
        return save(request, None, form)

    # ---- simulator --------------------------------------------------------
    # Uses the same call, booking and review code as live mode. Only the phone network is pretend.

    @app.get("/simulator", response_class=HTMLResponse, dependencies=[Depends(simulator_only)])
    def simulator_page(request: Request):
        with db.tx() as c:
            biz = one(c, "SELECT * FROM businesses ORDER BY id LIMIT 1")
        return templates.TemplateResponse(request, "simulator.html", {
            "biz": biz, "customers": DEMO_CUSTOMERS, "greeting": calls.TEXTING_NOW})

    def sim_customer(value):
        if value not in DEMO_CUSTOMERS:
            raise HTTPException(400, "Unknown demo customer")
        return value

    def demo_progress(c, biz, customer):
        """How far the demo story has got, read from what really happened, so typing freely never breaks it."""
        contact = one(c, "SELECT * FROM contacts WHERE business_id = ? AND phone = ?", biz["id"], customer)
        story = {"step": 0, "job": None, "opted_out": bool(contact and contact["opted_out"])}
        if contact is None:
            return story
        visit = one(c, """SELECT * FROM appointments WHERE contact_id = ? AND status IN ('booked', 'done')
                          ORDER BY id DESC LIMIT 1""", contact["id"])
        if visit is None:
            texted = one(c, "SELECT 1 FROM messages WHERE contact_id = ? AND kind IN ('missed_call', 'offer') "
                            "AND status IN ('sent', 'delivered')", contact["id"])
            return {**story, "step": 1 if texted else 0}
        story["job"] = visit["id"]
        if visit["status"] == "done":
            sent = one(c, "SELECT 1 FROM messages WHERE contact_id = ? AND kind = 'review' "
                          "AND status IN ('sent', 'delivered')", contact["id"])
            return {**story, "step": 6 if sent else 5}
        if one(c, "SELECT 1 FROM messages WHERE dedupe_key = ? AND status IN ('sent', 'delivered')",
               f"jobcheck:{visit['id']}"):
            return {**story, "step": 4}
        return {**story, "step": 3 if visit["details"] else 2}

    @app.post("/simulator/business", dependencies=[Depends(simulator_only)])
    def simulator_business(form: Form = Depends(read_form)):
        """Show the demo under a prospect's name."""
        name = " ".join(form.get("name", "").split())[:60] or DEMO_NAME
        with db.tx() as c:
            c.execute("UPDATE businesses SET name = ? WHERE id = (SELECT MIN(id) FROM businesses)", (name,))
        return {"business": name}

    @app.get("/simulator/state", dependencies=[Depends(simulator_only)])
    def simulator_state(customer: str):
        sim_customer(customer)
        with db.tx() as c:
            biz = one(c, "SELECT * FROM businesses ORDER BY id LIMIT 1")
            rows = many(c, """SELECT * FROM messages WHERE business_id = ? AND phone IN (?, ?)
                              AND status NOT IN ('queued', 'sending', 'dropped')
                              ORDER BY COALESCE(claimed_at, created_at), id""",
                        biz["id"], customer, biz["owner_phone"])
            story = demo_progress(c, biz, customer)
        return {"now": local(clock.iso(clock.now()), biz["timezone"]), "business": biz["name"], **story,
                "messages": [{"id": r["id"], "side": "owner" if r["phone"] == biz["owner_phone"] else "customer",
                              "mine": r["direction"] == "in", "body": r["body"], "failed": r["status"] == "failed",
                              "error": r["error"], "at": local(r["claimed_at"] or r["created_at"], biz["timezone"])} for r in rows]}

    @app.post("/simulator/call", dependencies=[Depends(simulator_only)])
    def simulator_call(form: Form = Depends(read_form)):
        phone, sid = sim_customer(form.get("customer")), f"SIMCALL{uuid.uuid4().hex}"
        with db.tx() as c:
            biz = one(c, "SELECT * FROM businesses ORDER BY id LIMIT 1")
            calls.record(c, biz, sid, phone)
            if form.get("answered") == "1":
                calls.mark_answered(c, sid)
            if calls.must_ask(c, biz, sid):
                return {"outcome": "asking", "call": sid, "script": calls.consent_script(biz["name"])}
            calls.mark_missed(c, sid)
            result = one(c, "SELECT outcome, follow_up FROM calls WHERE call_sid = ?", sid)
        wake.set()
        return dict(result)

    @app.post("/simulator/press", dependencies=[Depends(simulator_only)])
    def simulator_press(form: Form = Depends(read_form)):
        with db.tx() as c:
            calls.mark_missed(c, form.get("call", ""), agreed=form.get("digit") == "1")
            result = one(c, "SELECT outcome, follow_up FROM calls WHERE call_sid = ?", form.get("call", ""))
        if result is None:
            raise HTTPException(404)
        wake.set()
        return dict(result)

    @app.post("/simulator/text", dependencies=[Depends(simulator_only)])
    def simulator_text(form: Form = Depends(read_form)):
        body = form.get("body", "").strip()[:1000]
        if not body:
            raise HTTPException(400)
        with db.tx() as c:
            biz = one(c, "SELECT * FROM businesses ORDER BY id LIMIT 1")
            phone = biz["owner_phone"] if form.get("from") == "owner" else sim_customer(form.get("customer"))
            incoming_text(c, biz, phone, body, f"SIMIN{uuid.uuid4().hex}")
        wake.set()
        return {"ok": True}

    @app.post("/simulator/skip", dependencies=[Depends(simulator_only)])
    def simulator_skip():
        """Jump to the next thing that is due: a waiting text, or the end of a visit."""
        with db.tx() as c:
            now = clock.now()
            waiting = one(c, "SELECT MIN(send_after) FROM messages WHERE status = 'queued' AND send_after > ?", clock.iso(now))[0]
            times = [clock.parse(waiting)] if waiting else []
            for appt in many(c, """SELECT * FROM appointments a WHERE status = 'booked' AND NOT EXISTS
                                   (SELECT 1 FROM messages WHERE dedupe_key = 'jobcheck:' || a.id)"""):
                times.append(reviews.job_check_time(need_business(c, appt["business_id"]), appt))
        if not times:
            return {"skipped": False}
        clock.skip_to(min(times) + timedelta(seconds=1))
        wake.set()
        return {"skipped": True}

    @app.post("/simulator/reset", dependencies=[Depends(simulator_only)])
    def simulator_reset():
        with db.tx() as c:
            for table in ("messages", "calls", "appointments", "blocks", "contacts"):
                c.execute(f"DELETE FROM {table}")
        clock.reset()
        return {"ok": True}

    return app


def _check_business(form: Form):
    errors = []

    def number(key, low, high, name):
        try:
            value = int(form.get(key, ""))
        except ValueError:
            value = low - 1
        if not low <= value <= high:
            errors.append(f"{name} must be between {low} and {high}.")
        return value

    values = {
        "name": form.get("name", "").strip()[:60],
        "timezone": form.get("timezone", ""),
        "business_number": normalize(form.get("business_number")) or "",
        "owner_phone": normalize(form.get("owner_phone")) or "",
        "call_mode": form.get("call_mode", "forwarded"),
        "ring_seconds": number("ring_seconds", 5, 60, "Ring time"),
        "work_days": ",".join(str(d) for d in range(7) if form.get(f"day{d}")),
        "day_start": number("day_start", 0, 23, "Start hour"),
        "day_end": number("day_end", 1, 24, "End hour"),
        "slot_minutes": number("slot_minutes", 30, 480, "Visit length"),
        "notice_minutes": number("notice_minutes", 0, 4320, "Notice"),
        "review_url": form.get("review_url", "").strip(),
        "review_delay_minutes": number("review_delay_minutes", 0, 4320, "Review delay"),
        "active": 1 if form.get("active") else 0,
        "text_consent": form.get("text_consent", "automatic"),
        "legal_name": form.get("legal_name", "").strip()[:120],
        "address": form.get("address", "").strip()[:200],
        "public_phone": normalize(form.get("public_phone")) or "",
        "contact_email": form.get("contact_email", "").strip()[:120],
        "website": form.get("website", "").strip()[:200],
        "privacy_url": form.get("privacy_url", "").strip()[:300],
        "terms_url": form.get("terms_url", "").strip()[:300],
    }
    if values["text_consent"] not in ("automatic", "press_1"):
        errors.append("Pick when callers are texted.")
    if form.get("public_phone", "").strip() and not values["public_phone"]:
        errors.append("The public phone must be a valid US number.")
    if values["contact_email"] and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", values["contact_email"]):
        errors.append("The contact email doesn't look right.")
    for key, text in (("website", "website"), ("privacy_url", "privacy page"), ("terms_url", "terms page")):
        if values[key] and not (urlparse(values[key]).scheme == "https" and urlparse(values[key]).hostname):
            errors.append(f"The {text} must be a full https:// address.")
    if not values["name"]:
        errors.append("Enter the business name.")
    if values["timezone"] not in ZONES:
        errors.append("Pick a time zone.")
    if not values["business_number"]:
        errors.append("The text number must be a valid US number.")
    if not values["owner_phone"]:
        errors.append("The owner's cell must be a valid US number.")
    if values["owner_phone"] and values["owner_phone"] == values["business_number"]:
        errors.append("The owner's cell and the text number must be different.")
    if values["call_mode"] not in ("forwarded", "ring_first"):
        errors.append("Pick how calls arrive.")
    if not values["work_days"]:
        errors.append("Pick at least one working day.")
    if (values["day_end"] - values["day_start"]) * 60 < values["slot_minutes"]:
        errors.append("The working day must fit at least one visit.")
    if not reviews.valid_review_url(values["review_url"]):
        errors.append("The review link must be an https:// Google link, such as https://g.page/r/.../review")
    return values, errors


def _seed_demo(db: Database) -> None:
    with db.tx() as c:
        if one(c, "SELECT 1 FROM businesses"):
            return
        c.execute("""INSERT INTO businesses (name, timezone, business_number, owner_phone, review_url)
                     VALUES ('Joe''s Plumbing', 'America/New_York', '+13055550100', '+13055550111',
                             'https://g.page/r/your-business/review')""")
        set_slugs(c)
