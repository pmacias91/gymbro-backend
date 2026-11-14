def _unicode_lower(value):
    """Apply Unicode lowercase while preserving SQL NULL values."""
    return None if value is None else str(value).lower()


def configure_sqlite_connection(sender, connection, **kwargs):
    """Keep case-insensitive uniqueness consistent for accented text on every connection."""
    connection.connection.create_function("LOWER", 1, _unicode_lower, deterministic=True)
