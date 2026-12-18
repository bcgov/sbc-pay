"""Fake OIDC Class.

Create a fake OIDC object for testing.
"""


class FakeOidc:
    """Fake OIDC class."""

    user_loggedin = True

    def user_getfield(self, key):  # noqa: ARG002
        """Get user."""
        return "Joe"

    def user_role(self):
        """Get user role."""
        return

    def has_access(self):
        """Check if has access."""
        return True

    def get_access_token(self):
        """Get access token."""
        return "any"

    def _get_token_info(self, token):  # noqa: ARG002
        """Get token info."""
        return {"roles": ["pay_admin_view"]}
