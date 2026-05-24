"""Neon Postgres + PostGIS layer for the Slum Map POC.

Public API:
  connect()          -> psycopg connection (autocommit off)
  is_configured()    -> True if NEON_DATABASE_URL is set in env
  repository         -> typed query helpers
  ingest             -> KMZ -> rows ingestion (CLI: python -m db.ingest <kmz>)
  migrate            -> creates extension + tables (CLI: python -m db.migrate)
"""
from .connection import connect, is_configured, get_database_url

__all__ = ["connect", "is_configured", "get_database_url"]
