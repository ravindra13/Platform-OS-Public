class SchemaConflictError(RuntimeError):
    """A schema document was changed by someone else between our read and our write (optimistic-lock failure)."""
