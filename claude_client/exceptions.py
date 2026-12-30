class AuthError(Exception):
    """Raised when the session token is invalid or expired."""


class ForbiddenError(AuthError):
    """Raised when a 403 is about one resource, not about the token or the whole run.

    `by_claude` is True if the response is recognisably claude.ai's own. It's False for a
    file's 403 that could also come from something in between, like a proxy.

    An invalid token answers 403 too, but with its own error code, and raises a plain
    AuthError. The distinct type lets a pull treat this one as a refusal of one item.
    Subclasses AuthError so existing ``except AuthError`` handlers keep working.
    """

    def __init__(self, message: str = "", *, by_claude: bool = False) -> None:
        super().__init__(message)
        self.by_claude = by_claude


class CloudflareChallengeError(AuthError):
    """Raised when Cloudflare blocks the request before it reaches claude.ai.

    Subclasses AuthError so existing ``except AuthError`` handlers keep working
    unchanged; the distinct type and message let callers tell it apart from a
    real expired/invalid token.

    `status_code` is the HTTP status of the blocked response, so a caller can tell a
    403 from a temporary 429 or 503.
    """

    def __init__(self, message: str = "", *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class UploadError(Exception):
    """Raised when a file upload fails."""


class NotFoundError(Exception):
    """Raised when a requested resource is not found."""


class AmbiguousOrgError(Exception):
    """Raised when an org-scoped call is made on a multi-org account with no pinned org."""


_DELIBERATE_TYPE_ERROR: int = "not an int"
