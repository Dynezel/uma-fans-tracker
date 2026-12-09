"""Migra miembros, metas, snapshots y logs desde SQLite a PostgreSQL.
Ejecutar en la PC local, nunca desde el servidor web.
"""
import argparse
import os
import sqlite3
from sqlalchemy import (create_engine, MetaData, Table, Column, String, Integer, BigInteger,
                        DateTime, ForeignKey, inspect, select, func, text)

parser = argparse.ArgumentParser()
parser.add_argument("--sqlite", default="uma_fans.db", help="Ruta de la SQLite local")
parser.add_argument("--postgres-url", default=os.getenv("DATABASE_URL"), help="URL PostgreSQL de destino")
args = parser.parse_args()
if not args.postgres_url:
    raise SystemExit("Falta --postgres-url o DATABASE_URL")
if args.postgres_url.startswith("postgres://"):
    args.postgres_url = args.postgres_url.replace("postgres://", "postgresql+psycopg://", 1)
elif args.postgres_url.startswith("postgresql://"):
    args.postgres_url = args.postgres_url.replace("postgresql://", "postgresql+psycopg://", 1)
if not os.path.exists(args.sqlite):
    raise SystemExit(f"No existe la base SQLite: {args.sqlite}")

src = sqlite3.connect(args.sqlite)
src.row_factory = sqlite3.Row
src.execute("PRAGMA busy_timeout=5000")
meta = MetaData()
members = Table("members", meta,
    Column("id", String, primary_key=True), Column("name", String, nullable=False),
    Column("lifetime_fans", BigInteger, nullable=False), Column("month_gain", BigInteger, nullable=False),
    Column("current_month", String, nullable=False), Column("active", Integer, nullable=False),
    Column("target_goal", BigInteger, nullable=False, server_default="0"), Column("updated_at", DateTime))
snapshots = Table("snapshots", meta,
    Column("id", Integer, primary_key=True), Column("member_id", String, ForeignKey("members.id"), nullable=False),
    Column("captured_at", DateTime, nullable=False), Column("lifetime_fans", BigInteger, nullable=False),
    Column("month_gain", BigInteger, nullable=False), Column("month_key", String, nullable=False),
    Column("source", String, nullable=False))
sync_logs = Table("sync_logs", meta,
    Column("id", Integer, primary_key=True), Column("started_at", DateTime, nullable=False),
    Column("finished_at", DateTime), Column("ok", Integer, nullable=False),
    Column("status", String, nullable=False), Column("message", String, nullable=False))
dst = create_engine(args.postgres_url, pool_pre_ping=True)
meta.create_all(dst)

with dst.begin() as conn:
    existing = {t: conn.execute(select(func.count()).select_from(meta.tables[t])).scalar_one()
                for t in ("members", "snapshots", "sync_logs")}
    if any(existing.values()):
        raise SystemExit(f"La base PostgreSQL no está vacía ({existing}). Se cancela para no duplicar ni sobrescribir.")
    for table in ("members", "snapshots", "sync_logs"):
        source_cols = {r[1] for r in src.execute(f"PRAGMA table_info({table})").fetchall()}
        if not source_cols:
            raise SystemExit(f"Falta la tabla {table} en SQLite")
        rows = [dict(r) for r in src.execute(f"SELECT * FROM {table}").fetchall()]
        if table == "members":
            for row in rows:
                row.setdefault("target_goal", 0)
        allowed = set(meta.tables[table].columns.keys())
        rows = [{k: v for k, v in row.items() if k in allowed} for row in rows]
        if rows:
            conn.execute(meta.tables[table].insert(), rows)
        print(f"{table}: {len(rows)} registros migrados")
    # Reubicar secuencias PostgreSQL después de copiar IDs explícitos.
    for table in ("snapshots", "sync_logs"):
        conn.execute(text(f"SELECT setval(pg_get_serial_sequence('public.{table}', 'id'), "
                          f"COALESCE((SELECT MAX(id) FROM public.{table}), 1), "
                          f"EXISTS(SELECT 1 FROM public.{table}))"))
print("Migración terminada. Verificá los conteos antes de cambiar el DATABASE_URL de producción.")
src.close(); dst.dispose()
