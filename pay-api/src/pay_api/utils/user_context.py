# Copyright © 2024 Province of British Columbia
#
# Licensed under the Apache License, Version 2.0 (the 'License');
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an 'AS IS' BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""User Context to hold request scoped variables."""

import functools
import re

from flask import g, has_request_context, request

from pay_api.utils.enums import Role

_USER_SUB_PATTERN = re.compile(r"[^a-zA-Z0-9\-]")
_USERNAME_PATTERN = re.compile(r"[^a-zA-Z0-9\\@_]")


def _sanitize_input(value: str, pattern: re.Pattern) -> str:
    """Sanitize input using the provided compiled regex pattern."""
    if not value:
        return None
    sanitized = pattern.sub("", value)
    return sanitized if sanitized else None


def _sanitize_user_sub(value: str) -> str:
    """Sanitize user sub to only allow alphanumeric characters and dashes."""
    return _sanitize_input(value, _USER_SUB_PATTERN)


def _sanitize_username(value: str) -> str:
    """Sanitize username to only allow alphanumeric characters, backslashes, underscores, and @ symbols."""
    return _sanitize_input(value, _USERNAME_PATTERN)


def _get_context():
    """Return User context."""
    return UserContext()


class UserContext:  # pylint: disable=too-many-instance-attributes
    """Object to hold request scoped user context."""

    def __init__(self):
        """Return a User Context object."""
        token_info: dict = _get_token_info()
        self._user_name: str = token_info.get("username", None) or token_info.get("preferred_username", None)
        self._first_name: str = token_info.get("firstname", None)
        self._bearer_token: str = _get_token()
        self._roles: list = (
            token_info.get("realm_access", None).get("roles", None) if "realm_access" in token_info else None
        )
        self._sub: str = token_info.get("sub", None)
        self._login_source: str = token_info.get("loginSource", None)
        self._account_id: str = get_auth_account_id()
        self._linking_key: str = get_account_linking_key()
        self._name = token_info.get("name", None)
        self._product_code: str = token_info.get("product_code", None)
        self._client_id: str = _sanitize_user_sub(token_info.get("azp", None) or token_info.get("clientId", None))
        self._tenant_key: str = token_info.get("tenant_key", None)
        self._permission = _get_permission()
        self.original_username = get_original_username(self.is_system())
        self.original_sub = get_original_user_sub(self.is_system())

    @property
    def user_name(self) -> str:
        """Return the user_name."""
        return self._user_name.upper() if self._user_name else None

    @property
    def user_name_with_no_idp(self) -> str:
        """Return the user_name with no idp info."""
        user_name = self.user_name
        if user_name:
            login_source = self._login_source.upper()
            user_name = user_name.replace(f"@{login_source}", "").replace(f"{login_source}\\", "")
        return user_name

    @property
    def first_name(self) -> str:
        """Return the user_name."""
        return self._first_name

    @property
    def bearer_token(self) -> str:
        """Return the bearer_token."""
        return self._bearer_token

    @property
    def roles(self) -> list:
        """Return the roles."""
        return self._roles

    @property
    def sub(self) -> str:
        """Return the subject."""
        return self._sub

    @property
    def account_id(self) -> str:
        """Return the account_id."""
        return self._account_id

    @property
    def linking_key(self) -> str:
        """Return the account linking key."""
        return self._linking_key

    @property
    def permission(self) -> list[str]:
        """Return the permission."""
        return self._permission

    @property
    def product_code(self) -> str:
        """Return the product_code."""
        return self._product_code

    @property
    def client_id(self) -> str:
        """Return the OAuth client id (JWT azp claim); populated for service-account tokens."""
        return self._client_id

    @property
    def tenant_key(self) -> str:
        """Return the partner tenant key (JWT tenant_key claim) set on partner service accounts."""
        return self._tenant_key

    def has_role(self, role_name: str) -> bool:
        """Return True if the user has the role."""
        return role_name in self._roles

    def is_staff(self) -> bool:
        """Return True if the user is staff user."""
        return Role.STAFF.value in self._roles if self._roles else False

    def can_view_bank_info(self) -> bool:
        """Return True if the user is staff user."""
        return any(x in ["admin", "view", "manage_bank_info"] for x in self.permission)

    def can_view_bank_account_number(self) -> bool:
        """Return True if the user is staff user."""
        return any(x in ["admin", "view_bank_account_number"] for x in self.permission) if self.permission else False

    def is_system(self) -> bool:
        """Return True if the user is system user."""
        return Role.SYSTEM.value in self._roles if self._roles else False

    def is_api_user(self) -> bool:
        """Return True if the user is an api_user."""
        # Note it's possible some of our service accounts could fall under API users, so check for system as well.
        return Role.API_USER.value in self._roles if self._roles else False

    @property
    def name(self) -> str:
        """Return the name."""
        return self._name


def is_partner_tenant_request() -> bool:
    """Return True when the caller is a partner service account (token carries a tenant_key)."""
    return has_request_context() and bool(UserContext().tenant_key)


def user_context(function):
    """Add user context object as an argument to function."""

    @functools.wraps(function)
    def wrapper(*func_args, **func_kwargs):
        context = _get_context()
        func_kwargs["user"] = context
        return function(*func_args, **func_kwargs)

    return wrapper


def _get_token_info() -> dict:
    return g.jwt_oidc_token_info if g and "jwt_oidc_token_info" in g else {}


def _get_permission() -> dict:
    return g.user_permission if g and "user_permission" in g else []


def _get_token() -> str:
    token: str = request.headers["Authorization"] if request and "Authorization" in request.headers else None
    return token.replace("Bearer ", "") if token else None


def get_auth_account_id() -> str:
    """Return account id from the header."""
    if account_id := _get_token_info().get("Account-Id", None):
        return account_id
    if g and "account_id" in g:
        return str(g.account_id) if g.account_id is not None else None
    return request.headers["Account-Id"] if request and "Account-Id" in request.headers else None


def get_account_linking_key() -> str:
    """Return the account linking key from the header."""
    return request.headers.get("Account-Linking-Key") if request else None


def get_original_user_sub(is_system: bool) -> str:
    """Return original sub from the header. Note this only applies to service accounts (SYSTEM role)."""
    if not is_system or not request:
        return None
    return _sanitize_user_sub(request.headers.get("Original-Sub"))


def get_original_username(is_system: bool) -> str:
    """Return original username from the header.  Note this only applies to service accounts (SYSTEM role)."""
    if not is_system or not request:
        return None
    return _sanitize_username(request.headers.get("Original-Username"))
