"""Exception sets shared by the services and tool modules that log a failure and carry on."""

# Failures of I/O, malformed data and unexpected runtime state. Callers that recover from them add their own
# (HTTP, database, ...) on top; programming errors outside this set are not swallowed.
COMMON_ERRORS: tuple[type[Exception], ...] = (
    OSError,
    RuntimeError,
    ValueError,
    LookupError,
    TypeError,
    AttributeError,
)
