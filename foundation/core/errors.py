class SchemaConflictError(RuntimeError):
    """A schema document was changed by someone else between our read and our write (optimistic-lock failure)."""


class PoolExhaustedError(RuntimeError):
    """No database connection (or transaction slot) became free within the wait limit."""
