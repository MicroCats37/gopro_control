"""Persistencia de las muestras de telemetría."""

from .sqlite_store import SampleRecord, SqliteStore

__all__ = ["SampleRecord", "SqliteStore"]
