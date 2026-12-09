from __future__ import annotations
import csv, io, os, re, threading, time, json, hmac
from collections import defaultdict, deque
from datetime import datetime, timezone, date, timedelta
from zoneinfo import ZoneInfo
import requests
from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request, redirect, url_for, flash, Response
from sqlalchemy import (create_engine, Column, Integer, BigInteger, String, DateTime,
                        ForeignKey, Index, desc, UniqueConstraint)
from sqlalchemy.orm import declarative_base, relationship, sessionmaker
from werkzeug.middleware.proxy_fix import ProxyFix

load_dotenv()
# APP_ENV=production activa las comprobaciones de arranque y los valores seguros por defecto.
IS_PRODUCTION = os.getenv("APP_ENV", "development").strip().lower() == "production"
PLAYER_ID = os.getenv("PLAYER_ID", "889893622800")
CIRCLE_ID = os.getenv("CIRCLE_ID", "425436144")
MONTHLY_GOAL = int(os.getenv("MONTHLY_GOAL", "700000000"))
# Código opcional del club: si está definido, hace falta para cambiar un objetivo.
EDIT_CODE = os.getenv("EDIT_CODE", "").strip()
MAX_GOAL = 2_000_000_000
# Objetivo mensual del club (suma de todos los miembros). Configurable desde Render.
CLUB_GOAL = int(os.getenv("CLUB_GOAL", "17000000000"))
# Guardar una captura solo cuando cambian los valores (evita llenar la base gratuita).
SNAPSHOT_ONLY_ON_CHANGE = os.getenv("SNAPSHOT_ONLY_ON_CHANGE", "true").lower() == "true"
# Sincronización manual: abierta en local, cerrada por defecto en producción.
ALLOW_MANUAL_SYNC = os.getenv("ALLOW_MANUAL_SYNC", "false" if IS_PRODUCTION else "true").lower() == "true"
POLL_SECONDS = max(300, int(os.getenv("POLL_SECONDS", "300")))  # API cadence: minimum 5 min
TIMEZONE = os.getenv("TIMEZONE", "America/Argentina/Buenos_Aires")
AUTO_POLL = os.getenv("AUTO_POLL", "false").lower() == "true"
API_BASE_URL = os.getenv("API_BASE_URL", "https://uma.moe")
CIRCLE_ENDPOINT = os.getenv("CIRCLE_ENDPOINT", "/api/v4/circles")
PROFILE_ENDPOINT = os.getenv("PROFILE_ENDPOINT", "/api/v4/user/profile/{account_id}")
CIRCLES_LIST_ENDPOINT = os.getenv("CIRCLES_LIST_ENDPOINT", "/api/v4/circles/list")
API_TOKEN = os.getenv("UMAMOE_API_KEY", "")
USER_AGENT = os.getenv("UMAMOE_USER_AGENT", "UmaFansTracker/0.2 (personal use)")
REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "30"))
MAX_RETRIES = int(os.getenv("MAX_RETRIES", "3"))

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", "change-me")
# Detrás del proxy del proveedor (Render, etc.) la IP real llega en X-Forwarded-For.
_proxy_hops = int(os.getenv("TRUSTED_PROXIES", "1" if IS_PRODUCTION else "0"))
if _proxy_hops > 0:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=_proxy_hops, x_proto=_proxy_hops, x_host=_proxy_hops)
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///uma_fans.db")
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+psycopg://", 1)
elif DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg://", 1)

if IS_PRODUCTION:
    # Falla al arrancar en lugar de funcionar mal en silencio.
    _problems = []
    if app.secret_key in ("", "change-me") or len(app.secret_key) < 24:
        _problems.append("SECRET_KEY: definí un secreto aleatorio de al menos 24 caracteres.")
    if DATABASE_URL.startswith("sqlite:"):
        _problems.append("DATABASE_URL: en producción hace falta PostgreSQL; el disco del hosting gratuito "
                         "es efímero y SQLite perdería los datos y las metas.")
    if not os.getenv("SYNC_TOKEN", ""):
        _problems.append("SYNC_TOKEN: definí un secreto para autorizar la sincronización programada.")
    if not API_TOKEN:
        _problems.append("UMAMOE_API_KEY: falta la clave de Uma.moe.")
    if _problems:
        raise RuntimeError("Configuración de producción incompleta:\n- " + "\n- ".join(_problems))

engine_options = {"pool_pre_ping": True}
if DATABASE_URL.startswith("sqlite:"):
    engine_options["connect_args"] = {"check_same_thread": False}
else:
    # Bases serverless (p. ej. Neon) cierran conexiones inactivas y tardan en despertar.
    engine_options.update(pool_recycle=280, pool_size=5, max_overflow=2,
                          connect_args={"connect_timeout": 20})
engine = create_engine(DATABASE_URL, **engine_options)
Session = sessionmaker(bind=engine, expire_on_commit=False)
Base = declarative_base()
sync_lock = threading.Lock()

class Member(Base):
    __tablename__ = "members"
    id = Column(String, primary_key=True)
    name = Column(String, nullable=False)
    # BigInteger: los fans acumulados superan con facilidad los 2.147 millones que admite
    # un INTEGER de PostgreSQL (SQLite no tiene ese límite, por eso no se notaba en local).
    lifetime_fans = Column(BigInteger, nullable=False, default=0)
    month_gain = Column(BigInteger, nullable=False, default=0)
    current_month = Column(String, nullable=False, default="")
    active = Column(Integer, nullable=False, default=1)
    target_goal = Column(BigInteger, nullable=False, default=0)
    updated_at = Column(DateTime)
    snapshots = relationship("Snapshot", back_populates="member")

class Snapshot(Base):
    __tablename__ = "snapshots"
    __table_args__ = (Index("ix_snapshots_member_captured", "member_id", "captured_at"),)
    id = Column(Integer, primary_key=True)
    member_id = Column(String, ForeignKey("members.id"), nullable=False)
    captured_at = Column(DateTime, nullable=False)
    lifetime_fans = Column(BigInteger, nullable=False)
    month_gain = Column(BigInteger, nullable=False)
    month_key = Column(String, nullable=False)
    source = Column(String, nullable=False)
    member = relationship("Member", back_populates="snapshots")

class GoalChange(Base):
    """Registro de cambios de objetivo, para poder ver y deshacer ediciones ajenas."""
    __tablename__ = "goal_changes"
    __table_args__ = (Index("ix_goal_changes_member_changed", "member_id", "changed_at"),)
    id = Column(Integer, primary_key=True)
    member_id = Column(String, ForeignKey("members.id"), nullable=False)
    old_goal = Column(BigInteger, nullable=False, default=0)
    new_goal = Column(BigInteger, nullable=False, default=0)
    changed_at = Column(DateTime, nullable=False)

class SyncLog(Base):
    __tablename__ = "sync_logs"
    id = Column(Integer, primary_key=True)
    started_at = Column(DateTime, nullable=False)
    finished_at = Column(DateTime)
    ok = Column(Integer, nullable=False, default=0)
    status = Column(String, nullable=False, default="")
    message = Column(String, nullable=False, default="")

Base.metadata.create_all(engine)
# create_all no agrega índices a tablas que ya existían; se crean aquí si faltan.
for _table in (Snapshot.__table__, GoalChange.__table__):
    for _ix in _table.indexes:
        _ix.create(engine, checkfirst=True)

# Compatibilidad con bases SQLite antiguas. PostgreSQL crea el esquema completo
# desde los modelos; la migración de datos local se realiza con migrate_sqlite_to_postgres.py.
if DATABASE_URL.startswith("sqlite:"):
    from sqlalchemy import inspect
    with engine.begin() as connection:
        member_columns = {c["name"] for c in inspect(connection).get_columns("members")}
        if "target_goal" not in member_columns:
            connection.exec_driver_sql(
                "ALTER TABLE members ADD COLUMN target_goal INTEGER NOT NULL DEFAULT 0"
            )

def now_utc():
    return datetime.now(timezone.utc)

def month_key_from_date(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"

def current_competition_date(now=None):
    """Devuelve el día de competición actual según el calendario JST."""
    now = now or now_utc()

    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    utc = now.astimezone(timezone.utc)
    jst_day = (utc + timedelta(hours=9)).date()

    # Incluye el día actual, aunque todavía no haya ocurrido el reset.
    return jst_day

def target_period(now=None):
    d = current_competition_date(now)
    # daily_fans usa índices desde cero: el día 1 corresponde al slot 0.
    # Se conserva la fecha JST actual para incluir el día aún no reseteado.
    return d.year, d.month, d.day - 1

def safe_int(v, default=0):
    try: return int(v)
    except (TypeError, ValueError): return default

_rate_hits = defaultdict(deque)
_rate_lock = threading.Lock()

def rate_limited(bucket, limit, window_seconds, record=True):
    """Límite simple en memoria por clave (IP). Válido con un solo proceso de Gunicorn.
    Con record=False solo consulta si el cupo está agotado, sin consumirlo."""
    now = time.monotonic()
    with _rate_lock:
        hits = _rate_hits[bucket]
        while hits and now - hits[0] > window_seconds:
            hits.popleft()
        if len(hits) >= limit:
            return True
        if not record:
            return False
        hits.append(now)
        if len(_rate_hits) > 5000:  # evita crecimiento sin límite
            for k in [k for k, v in _rate_hits.items() if not v or now - v[-1] > window_seconds]:
                _rate_hits.pop(k, None)
        return False

def parse_goal(raw):
    """Acepta '700000000', '700.000.000', '700,000,000' o '700 000 000'. Devuelve int o None."""
    cleaned = re.sub(r"[.,\s_']", "", (raw or "").strip())
    if not re.fullmatch(r"[0-9]{1,13}", cleaned):
        return None
    goal = int(cleaned)
    return goal if 0 <= goal <= MAX_GOAL else None

def month_gain_for(member, key):
    """Fans del mes solo si el registro corresponde al periodo actual."""
    return member.month_gain if member.current_month == key else 0

def default_goal_for(member_id):
    """Objetivo por defecto: MONTHLY_GOAL solo para el jugador principal."""
    return MONTHLY_GOAL if str(member_id) == str(PLAYER_ID) else 0

def api_session():
    s = requests.Session()
    s.headers.update({
        "Accept": "application/json",
        "Accept-Encoding": "gzip, deflate",
        "User-Agent": USER_AGENT
    })
    if API_TOKEN:
        s.headers["X-API-Key"] = API_TOKEN
    return s

def get_json(session, url, params=None):
    last = None
    for attempt in range(MAX_RETRIES):
        try:
            r = session.get(url, params=params, timeout=REQUEST_TIMEOUT)
            if r.status_code == 429:
                last = RuntimeError("HTTP 429: rate limit de Uma.moe")
                time.sleep(min(10 * (2 ** attempt), 60))
                continue
            r.raise_for_status()
            return r.json()
        except (requests.RequestException, ValueError) as e:
            last = e
            if attempt < MAX_RETRIES - 1:
                time.sleep(2 ** attempt)
    raise RuntimeError(str(last or "Fallo de API"))

def monthly_series(member, slot):
    raw = member.get("daily_fans") or []

    if not isinstance(raw, list) or not raw:
        return 0, 0

    # Buscar el primer valor positivo: baseline mensual.
    baseline_index = next(
        (i for i, v in enumerate(raw[:slot+1])
         if safe_int(v, 0) > 0),
        None
    )

    if baseline_index is None:
        return 0, 0

    baseline = safe_int(raw[baseline_index], 0)

    # Buscar el último valor positivo disponible hasta el slot solicitado.
    # Un cero significa que todavía no hay datos para ese día.
    current_index = next(
        (i for i in range(min(slot, len(raw)-1), -1, -1)
         if safe_int(raw[i], 0) > 0),
        None
    )

    if current_index is None:
        return 0, 0

    current = safe_int(raw[current_index], 0)

    monthly = max(0, current - baseline)

    return current, monthly

def fetch_circle():
    year, month, slot = target_period()
    url = API_BASE_URL.rstrip("/") + CIRCLE_ENDPOINT
    with api_session() as s:
        payload = get_json(s, url, {"circle_id": CIRCLE_ID, "year": year, "month": month})
        
    if not isinstance(payload, dict) or "members" not in payload:
        raise ValueError("Respuesta inesperada: falta el array 'members'.")
    circle = payload.get("circle") or {}
    # Solo aceptar slot cerrado si la API confirma que no está atrasada.
    updated = circle.get("last_updated")
    if updated:
        try:
            stamp = datetime.fromisoformat(updated.replace("Z", "+00:00"))
            if stamp.tzinfo is None: stamp = stamp.replace(tzinfo=timezone.utc)
            if (now_utc() - stamp.astimezone(timezone.utc)).total_seconds() > 36*3600:
                raise ValueError(f"Datos del club desactualizados: last_updated={updated}")
        except ValueError:
            raise
        except Exception:
            pass
    members = payload.get("members") or []
    parsed = []
    for item in members:
        if not isinstance(item, dict): continue
        mid = item.get("viewer_id")
        name = item.get("trainer_name")
        raw = item.get("daily_fans") or []
        if not mid or not name: continue
        if slot >= len(raw):
            continue
        lifetime, gain = monthly_series(item, slot)
        if lifetime <= 0: continue
        parsed.append({
            "id": str(mid), "name": str(name),
            "lifetime_fans": lifetime, "month_gain": gain
        })
    if not parsed:
        raise ValueError("La API respondió sin miembros utilizables; no se modificó el historial.")
    # Uma.moe's monthly_point is a checksum against parsed member gains.
    expected = circle.get("monthly_point")

    # La suma que se muestra incluye el día actual.
    total = sum(x["month_gain"] for x in parsed)

    # El checksum se compara contra el último día cerrado.
    closed_slot = max(0, slot - 1)

    closed_total = sum(
        monthly_series(item, closed_slot)[1]
        for item in members
        if isinstance(item, dict)
    )

    if expected is not None:
        expected = safe_int(expected, -1)

        if expected > 0:
            drift = abs(closed_total - expected) / expected

            if drift > float(os.getenv("CHECKSUM_TOLERANCE", "0.08")):
                raise ValueError(
                    f"Verificación de integridad fallida: "
                    f"suma miembros días cerrados={closed_total:,}; "
                    f"monthly_point={expected:,}; "
                    f"diferencia={drift:.1%}. "
                    "No se guardaron datos para evitar rankings incorrectos."
                )
    return {
        "year": year, "month": month, "slot": slot,
        "circle": circle, "members": parsed, "monthly_sum": total,
        "as_of": updated
    }

def persist_circle(data, source="uma.moe-api"):
    db = Session()
    try:
        key = f"{data['year']:04d}-{data['month']:02d}"
        stamp = datetime.now(timezone.utc).replace(tzinfo=None)
        seen = set()
        for row in data["members"]:
            mid = row["id"]; seen.add(mid)
            obj = db.get(Member, mid)
            is_new = obj is None
            if is_new:
                obj = Member(id=mid, name=row["name"])
                db.add(obj)
            changed = (is_new or not obj.active
                       or obj.lifetime_fans != row["lifetime_fans"]
                       or obj.month_gain != row["month_gain"]
                       or obj.current_month != key)
            obj.name = row["name"]
            obj.lifetime_fans = row["lifetime_fans"]
            obj.month_gain = row["month_gain"]
            obj.current_month = key
            obj.active = 1
            obj.updated_at = stamp
            if changed or not SNAPSHOT_ONLY_ON_CHANGE:
                db.add(Snapshot(member_id=mid, captured_at=stamp,
                    lifetime_fans=row["lifetime_fans"], month_gain=row["month_gain"],
                    month_key=key, source=source))
        # Keep departed records in DB and rankings for historical records but
        # mark them inactive only after a valid full roster was received.
        for obj in db.query(Member).all():
            if obj.id not in seen:
                obj.active = 0
        db.commit()
    finally:
        db.close()

def synchronize():
    if not sync_lock.acquire(blocking=False):
        return {"ok": False, "message": "Ya hay una sincronización en curso."}
    db = Session()
    started = datetime.now(timezone.utc).replace(tzinfo=None)
    log = SyncLog(started_at=started, ok=0, status="RUNNING", message="Consultando Uma.moe...")
    db.add(log); db.commit()
    try:
        data = fetch_circle()
        persist_circle(data)
        log.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
        log.ok = 1; log.status = "OK"
        log.message = (f"Club actualizado: {len(data['members'])} miembros; "
                       f"{data['monthly_sum']:,} fans según suma de miembros; "
                       f"periodo {data['year']}-{data['month']:02d}, slot cerrado {data['slot']}.")
        db.commit()
        return {"ok": True, "message": log.message, "meta": {
            "members": len(data["members"]), "club": data["circle"],
            "year": data["year"], "month": data["month"], "slot": data["slot"]}}
    except Exception as e:
        log.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
        log.status = "ERROR"; log.message = str(e)
        db.commit()
        return {"ok": False, "message": str(e)}
    finally:
        db.close()
        sync_lock.release()

def dashboard(selected_id=None):
    """Panel del club. `selected_id` elige de qué miembro se muestra el progreso personal
    (por defecto, PLAYER_ID). Su objetivo es el que haya guardado el propio miembro."""
    db = Session()
    try:
        members = db.query(Member).all()
        month_key_now = month_key_from_date(current_competition_date())

        rows = [{
            "id": m.id,
            "name": m.name,
            "fans": m.lifetime_fans,
            "monthly": month_gain_for(m, month_key_now),
            "active": bool(m.active),
            "target_goal": int(m.target_goal or 0),
            "goal": int(m.target_goal or 0) or default_goal_for(m.id),
            "updated": m.updated_at.isoformat() if m.updated_at else None
        } for m in members]
        for r in rows:
            # Fans que le faltan para su objetivo (None si no tiene objetivo definido).
            r["to_goal"] = max(0, r["goal"] - r["monthly"]) if r["goal"] else None

        # Solo se puede ver/seleccionar a integrantes activos del club. Si piden a alguien que
        # ya no está (o un id inexistente), se vuelve al jugador principal.
        active_ids = {r["id"] for r in rows if r["active"]}
        selected_id = str(selected_id or PLAYER_ID)
        if selected_id not in active_ids:
            selected_id = str(PLAYER_ID)
        personal = next(
            (r for r in rows if r["id"] == selected_id),
            None
        )

        pmonth = personal["monthly"] if personal else 0
        goal = (personal["target_goal"] if personal else 0) or default_goal_for(selected_id)
        rem = max(0, goal - pmonth)

        import calendar

        # Fecha y hora actual en el calendario de Uma Musume (JST)
        now_utc = datetime.now(timezone.utc)
        competition_date = current_competition_date(now_utc)

        days = calendar.monthrange(
            competition_date.year,
            competition_date.month
        )[1]

        jst = timezone(timedelta(hours=9))

        # Zona horaria de Argentina
        argentina = ZoneInfo("America/Argentina/Buenos_Aires")

        # Inicio del período mensual: día 1 a las 12:00 de Argentina
        month_start_local = datetime(
            competition_date.year,
            competition_date.month,
            1,
            12,
            0,
            0,
            tzinfo=argentina
        )

        # Inicio del siguiente período: día 1 a las 12:00 de Argentina
        if competition_date.month == 12:
            next_month_start_local = datetime(
                competition_date.year + 1,
                1,
                1,
                12,
                0,
                0,
                tzinfo=argentina
            )
        else:
            next_month_start_local = datetime(
                competition_date.year,
                competition_date.month + 1,
                1,
                12,
                0,
                0,
                tzinfo=argentina
            )

        # Convertir ambos límites a UTC
        month_start_utc = month_start_local.astimezone(timezone.utc)
        next_month_start_utc = next_month_start_local.astimezone(timezone.utc)
          # Tiempo exacto transcurrido y restante
        elapsed_days = max(
            1 / 86400,
            (now_utc - month_start_utc).total_seconds() / 86400
        )

        remaining_days = max(
            1 / 86400,
            (next_month_start_utc - now_utc).total_seconds() / 86400
        )

        # Promedios y proyección
        avg = pmonth / elapsed_days
        required_daily = rem / remaining_days
        projection = avg * days

        # Estimado de cada miembro al ritmo actual (misma fórmula que la proyección personal).
        for r in rows:
            r["projection"] = r["monthly"] / elapsed_days * days

        # Objetivo del club: misma lógica que la personal, sobre la suma de los miembros.
        # El club se calcula solo con los integrantes actuales (los que se fueron no suman).
        active_rows = [r for r in rows if r["active"]]
        club_monthly = sum(r["monthly"] for r in active_rows)
        club_rem = max(0, CLUB_GOAL - club_monthly)
        club_avg = club_monthly / elapsed_days

        return {
            "members": rows,
            "personal": personal,
            "selected_id": selected_id,
            "goal": goal,
            "personal_monthly": pmonth,
            "remaining": rem,
            "percent": min(
                100,
                pmonth / goal * 100
            ) if goal else 0,
            "daily_avg": avg,
            "required_daily": required_daily,
            "projection": projection,
            "club_total": sum(r["fans"] for r in active_rows),
            "club_monthly": club_monthly,
            "club_goal": CLUB_GOAL,
            "club_remaining": club_rem,
            "club_percent": min(100, club_monthly / CLUB_GOAL * 100) if CLUB_GOAL else 0,
            "club_daily_avg": club_avg,
            "club_required_daily": club_rem / remaining_days,
            "club_projection": club_avg * days,
            "member_count": len([r for r in rows if r["active"]]),
            "month": month_key_from_date(competition_date)
        }

    finally:
        db.close()

@app.after_request
def security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; form-action 'self'")
    return resp

@app.route("/healthz")
def healthz():
    # Sin acceso a la base: sirve para mantener despierto el servicio gratuito sin gastar la base.
    return jsonify({"ok": True}), 200

@app.route("/")
def index():
    d = dashboard(request.args.get("m"))
    monthly = sorted([m for m in d["members"] if m["active"]], key=lambda x:x["monthly"], reverse=True)
    lifetime = sorted(d["members"], key=lambda x:x["fans"], reverse=True)
    roster = sorted([m for m in d["members"] if m["active"]], key=lambda x: x["name"].lower())
    db=Session()
    try:
        logs=db.query(SyncLog).order_by(desc(SyncLog.id)).limit(8).all()
        last_ok = (db.query(SyncLog).filter(SyncLog.ok == 1)
                   .order_by(desc(SyncLog.id)).first())
        last_ok_at = last_ok.finished_at if last_ok else None
    finally: db.close()
    return render_template("index.html", d=d, monthly=monthly, lifetime=lifetime, roster=roster,
        logs=logs, last_ok_at=last_ok_at, poll=POLL_SECONDS, auto=AUTO_POLL,
        key_present=bool(API_TOKEN), is_production=IS_PRODUCTION, circle_id=CIRCLE_ID,
        needs_code=bool(EDIT_CODE), max_goal=MAX_GOAL,
        allow_manual_sync=ALLOW_MANUAL_SYNC)

@app.route("/sync", methods=["POST"])
def sync_route():
    # Endpoint manual para desarrollo local; en producción viene cerrado por defecto.
    if not ALLOW_MANUAL_SYNC:
        return "Sincronización manual deshabilitada.", 403
    result = synchronize()
    flash(result["message"], "success" if result["ok"] else "error")
    return redirect(url_for("index"))

@app.route("/internal/sync", methods=["POST"])
def scheduled_sync():
    expected = os.getenv("SYNC_TOKEN", "")
    supplied = request.headers.get("X-Sync-Token", "")
    if not expected or not supplied or not hmac.compare_digest(expected, supplied):
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    if request.args.get("wait") == "1":
        # Modo síncrono (pruebas con curl): espera el resultado.
        result = synchronize()
        return jsonify(result), (200 if result.get("ok") else 503)
    # Modo normal: responde enseguida y sincroniza en segundo plano. Los cron gratuitos
    # cortan a los ~30 s y una sincronización con reintentos puede tardar más.
    if sync_lock.locked():
        return jsonify({"ok": True, "started": False, "message": "Ya hay una sincronización en curso."}), 202
    threading.Thread(target=synchronize, daemon=True).start()
    return jsonify({"ok": True, "started": True}), 202

@app.route("/api/dashboard")
def api_dashboard(): return jsonify(dashboard(request.args.get("m")))

@app.route("/history/<member_id>")
def history(member_id):
    db=Session()
    try:
        m=db.get(Member,member_id)
        snaps=db.query(Snapshot).filter_by(member_id=member_id).order_by(desc(Snapshot.captured_at)).limit(500).all()
        return render_template("history.html", member=m, member_id=member_id, snaps=snaps)
    finally: db.close()

@app.route("/member/<member_id>")
def member_profile(member_id):
    db = Session()
    try:
        member = db.get(Member, member_id)
        if member is None:
            return "Integrante no encontrado", 404
        snaps = (
            db.query(Snapshot)
            .filter_by(member_id=member_id)
            .order_by(desc(Snapshot.captured_at))
            .limit(30)
            .all()
        )
        key = month_key_from_date(current_competition_date())
        monthly = month_gain_for(member, key)
        active_members = db.query(Member).filter_by(active=1).all()
        monthly_rank = 1 + sum(
            1 for other in active_members
            if month_gain_for(other, key) > monthly
        ) if member.active else None
        changes = (
            db.query(GoalChange)
            .filter_by(member_id=member_id)
            .order_by(desc(GoalChange.id))
            .limit(5)
            .all()
        )
        goal = int(member.target_goal or 0) or default_goal_for(member_id)
        return render_template(
            "member.html", member=member, snaps=snaps,
            monthly_rank=monthly_rank, monthly=monthly, goal=goal,
            changes=changes, needs_code=bool(EDIT_CODE), max_goal=MAX_GOAL
        )
    finally:
        db.close()


@app.route("/member/<member_id>/goal", methods=["POST"])
def update_member_goal(member_id):
    # Solo se aceptan dos destinos de retorno (nunca una URL enviada por el cliente).
    back = ("index", {"m": member_id}) if request.form.get("next") == "home" \
        else ("member_profile", {"member_id": member_id})

    def fail(message):
        flash(message, "error")
        return redirect(url_for(back[0], **back[1]))

    client = request.remote_addr or "?"
    if rate_limited(("edit", client), 30, 600):
        return fail("Demasiados cambios seguidos. Esperá unos minutos e intentá de nuevo.")

    if EDIT_CODE:
        # Bloqueo contra fuerza bruta: con el cupo de fallos agotado no se prueba ningún
        # código, ni siquiera el correcto, hasta que pase la ventana.
        if rate_limited(("badcode", client), 8, 600, record=False):
            return fail("Demasiados intentos con código incorrecto. Esperá unos minutos.")
        supplied = request.form.get("club_code") or ""
        if not hmac.compare_digest(EDIT_CODE.encode(), supplied.strip().encode()):
            rate_limited(("badcode", client), 8, 600)  # registra el fallo
            return fail("El código del club no es correcto.")

    goal = parse_goal(request.form.get("target_goal"))
    if goal is None:
        return fail(f"Ingresá una meta válida: un número entre 0 y {MAX_GOAL:,}.")

    db = Session()
    try:
        member = db.get(Member, member_id)
        if member is None:
            return "Integrante no encontrado", 404
        if not member.active:
            return fail("Ese integrante ya no está en el club: no se puede cambiar su objetivo.")
        old_goal = int(member.target_goal or 0)
        if goal != old_goal:
            member.target_goal = goal
            db.add(GoalChange(member_id=member_id, old_goal=old_goal, new_goal=goal,
                              changed_at=datetime.now(timezone.utc).replace(tzinfo=None)))
            db.commit()
        flash("La meta del integrante se actualizó correctamente.", "success")
        return redirect(url_for(back[0], **back[1]))
    finally:
        db.close()


@app.route("/export.csv")
def export_csv():
    db=Session()
    try:
        out=io.StringIO(); w=csv.writer(out)
        w.writerow(["trainer_id","trainer_name","lifetime_fans","monthly_fans","month","active","updated_at"])
        for m in db.query(Member).all():
            w.writerow([m.id,m.name,m.lifetime_fans,m.month_gain,m.current_month,m.active,m.updated_at])
        return Response(out.getvalue(),mimetype="text/csv",
            headers={"Content-Disposition":"attachment; filename=uma_club_members.csv"})
    finally: db.close()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")), debug=False)

