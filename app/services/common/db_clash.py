"""Recognising a database clash that must undo the whole unit of work.

A deadlock, a serialization failure or a lock timeout says nothing about the
business outcome. Whatever was being recorded is undone as a whole and tried
again; it is never turned into a verdict, a flag or a partial record.
"""

from __future__ import annotations

CLASH_SQLSTATES = frozenset({"40P01", "40001", "55P03", "57014"})


def is_db_clash(error: BaseException | None) -> bool:
    """True when the error, or any error in its cause chain, is a clash.

    Looks through ``__cause__``, ``__context__`` and the wrapped driver error
    (``orig``), because intermediate handlers replace the original exception
    with their own.
    """
    seen: set[int] = set()
    pending: list[BaseException | None] = [error]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        for name in ("sqlstate", "pgcode"):
            code = getattr(current, name, None)
            if isinstance(code, str) and code in CLASH_SQLSTATES:
                return True
        pending.extend(
            (
                current.__cause__,
                current.__context__,
                getattr(current, "orig", None),
            )
        )
    return False
