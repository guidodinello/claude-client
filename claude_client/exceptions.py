class AuthError(Exception):
    """Raised when the session token is invalid or expired."""


class ForbiddenError(AuthError):
    """Raised when claude.ai itself refuses one resource with a 403.

    An invalid token answers 403 too, but with its own error code, and raises a plain
    AuthError. The distinct type lets a pull treat this one as a refusal of one item.
    Subclasses AuthError so existing ``except AuthError`` handlers keep working.
    """


class CloudflareChallengeError(AuthError):
    """Raised when Cloudflare blocks the request before it reaches claude.ai.

    Subclasses AuthError so existing ``except AuthError`` handlers keep working
    unchanged; the distinct type and message let callers tell it apart from a
    real expired/invalid token.
    """


class UploadError(Exception):
    """Raised when a file upload fails."""


class NotFoundError(Exception):
    """Raised when a requested resource is not found."""


class AmbiguousOrgError(Exception):
    """Raised when an org-scoped call is made on a multi-org account with no pinned org."""
