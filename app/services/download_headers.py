"""Content-Disposition for file names with any characters.

Header values are Latin-1 only, so a name with a narrow no-break space, a long
dash or the naira sign must not go into ``filename="..."`` as is. The plain
name is ASCII (quotes, backslashes, CR/LF, control and other characters are
replaced); the real name goes percent-encoded in ``filename*``.
"""

from __future__ import annotations

import re
from typing import Literal
from urllib.parse import quote

_UNSAFE_RE = re.compile(r'[\x00-\x1f\x7f"\\]')
_NON_ASCII_RE = re.compile(r"[^\x20-\x7e]")


def content_disposition(
    kind: Literal["inline", "attachment"],
    name: str | None,
    fallback: str = "download",
) -> str:
    """Return ``<kind>; filename="<plain>"; filename*=UTF-8''<encoded>``."""
    real = name or fallback
    plain = _UNSAFE_RE.sub("_", real)
    plain = _NON_ASCII_RE.sub("_", plain).strip() or fallback
    return f"{kind}; filename=\"{plain}\"; filename*=UTF-8''{quote(real, safe='')}"
