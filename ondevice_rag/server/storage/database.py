"""Compatibility imports for server code; SQLite primitives live in ragcore."""
from ondevice_rag.ragcore.database import connect_database, database_connection

__all__ = ["connect_database", "database_connection"]
