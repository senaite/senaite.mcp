# -*- coding: utf-8 -*-
"""Thin HTTP client for the SENAITE JSON API (v1).

The client is intentionally dumb: it maps one method to one JSON API
route and returns the parsed envelope. All orchestration (workflow
chains, composing a lab) belongs behind the API, not here.

It is asynchronous because the MCP server runs every tool on one event
loop. A blocking call would hold up every other session on an HTTP
transport for as long as SENAITE takes to answer, and composing a
whole laboratory takes a while.
"""

import re
from urllib.parse import unquote

import httpx

API_MOUNT = "@@API/senaite/v1"

# A content UID, or "0" for the portal itself
UID_RE = re.compile(r"^(0|[0-9a-f]{32})$")

# One segment of a route: the name of a content type, a resource or a
# key. It starts with a letter, a digit or an underscore, so that it is
# never `.` or `..`, and holds nothing that ends the path of a URL.
NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")

# Routes that answer a GET, but log the caller in or out instead of
# reading something
SESSION_ROUTES = ("auth", "login", "logout")

# Path segments that address the current or the parent folder
DOT_SEGMENTS = (".", "..")

# Statuses a site answers with when it sends the caller somewhere else
REDIRECTS = (301, 302, 303, 307, 308)

# What the address of a login form contains
LOGIN_FORMS = ("login", "require_login")


class SenaiteError(RuntimeError):
    """Raised when the JSON API returns an error envelope or bad status."""

    def __init__(self, message, status=None, error_type=None):
        super().__init__(message)
        self.status = status
        self.error_type = error_type


def require_uid(uid):
    """Return `uid` if it addresses one object, else raise.

    An empty uid would send a PATCH or DELETE to the API root, and a
    path fragment would be joined into the URL. Neither is a uid.

    :param uid: the value an agent passed as uid
    :returns: the uid, unchanged
    :raises ValueError: when `uid` is not 32 hex characters or "0"
    """
    if not isinstance(uid, str) or not UID_RE.match(uid):
        raise ValueError(
            "Not a uid: {!r}. A uid is 32 hex characters, as the "
            "`uid` key of a search result has it".format(uid))
    return uid


def require_name(name):
    """Return `name` if it is one segment of a route, else raise.

    A slash, a dot segment or a question mark in it would be joined
    into the URL and send the request to another route, or to a page
    outside the JSON API.

    :param name: the value an agent passed as content type or resource
    :returns: the name, unchanged
    :raises ValueError: when `name` is not a plain name
    """
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise ValueError(
            "Not a name: {!r}. A content type or resource is a plain "
            "name like `Client` or `users`".format(name))
    return name


def require_resource(resource):
    """Return `resource` if it is a route the JSON API reads from.

    A resource is a name, e.g. `Client`, or a name and a key below it,
    e.g. `users/current` or `registry/<key>`.

    :param resource: the value an agent passed as resource
    :returns: the resource, unchanged
    :raises ValueError: when `resource` is no such route
    """
    if not isinstance(resource, str):
        raise ValueError("Not a resource: {!r}".format(resource))
    names = [require_name(name) for name in resource.split("/")]
    if len(names) > 2:
        raise ValueError(
            "Not a resource: {!r}. A resource is a name, or a name "
            "and a key below it".format(resource))
    if any(name.lower() in SESSION_ROUTES for name in names):
        raise ValueError(
            "Not a resource to read: {!r}".format(resource))
    return resource


def is_dot_segment(segment):
    """Check if a path segment addresses the current or parent folder.

    :param segment: one segment of a URL path, as sent
    :returns: True for `.` and `..`, also when percent-encoded
    """
    return unquote(segment) in DOT_SEGMENTS


def is_below(url, mount):
    """Check if `url` addresses a route below `mount` and nothing else.

    :param url: the :class:`httpx.URL` a request is about to be sent to
    :param mount: the :class:`httpx.URL` of the JSON API
    :returns: True if `url` is on the same site, its path is the one of
        the mount or below it, and it brings no query of its own
    """
    if (url.scheme, url.host, url.port) != (
            mount.scheme, mount.host, mount.port):
        return False
    if url.query or url.fragment:
        return False
    segments = url.raw_path.decode("ascii").split("/")
    if any(is_dot_segment(segment) for segment in segments):
        return False
    return url.path == mount.path or url.path.startswith(mount.path + "/")


class SenaiteClient:
    """HTTP client bound to a single SENAITE instance."""

    def __init__(self, settings, transport=None):
        """
        :param settings: the connection :class:`Settings`
        :param transport: an optional httpx transport, for tests
        """
        self.settings = settings
        self.api_url = "{}/{}".format(settings.base_url, API_MOUNT)
        self._client = httpx.AsyncClient(
            auth=(settings.username, settings.password),
            timeout=settings.timeout,
            verify=settings.verify_ssl,
            headers={"Accept": "application/json"},
            transport=transport,
        )

    async def close(self):
        """Close the underlying HTTP connection pool."""
        await self._client.aclose()

    # -- low level --------------------------------------------------------

    async def request(self, method, path, params=None, payload=None,
                      timeout=None):
        """Perform a request against the JSON API and unwrap the result.

        :param method: HTTP verb (GET, POST, PATCH, DELETE)
        :param path: route below the v1 mount, e.g. `search` or a uid
        :param params: optional query-string mapping
        :param payload: optional JSON body mapping
        :param timeout: seconds to wait, defaults to the settings
        :returns: the parsed response envelope
        :raises SenaiteError: on a non-2xx status or `success: false`
        """
        url = self.route_url(path)
        timeout = timeout or self.settings.timeout
        try:
            resp = await self._client.request(
                method, url, params=params, json=payload, timeout=timeout)
        except httpx.TimeoutException:
            raise SenaiteError(
                "No answer from {} within {} seconds".format(
                    self.settings.base_url, timeout))
        except httpx.TransportError as exc:
            raise SenaiteError("Cannot reach {}: {}".format(
                self.settings.base_url, exc))
        return self._unwrap(resp)

    def route_url(self, path):
        """Return the URL of the route `path` below the v1 mount.

        Every request passes here, so that no tool can reach a page
        outside the JSON API, whatever it was given as argument.

        :param path: route below the v1 mount
        :returns: the :class:`httpx.URL` to request
        :raises ValueError: when the URL leaves the JSON API
        """
        mount = httpx.URL(self.api_url)
        url = httpx.URL("{}/{}".format(self.api_url, path.lstrip("/")))
        if not is_below(url, mount):
            raise ValueError(
                "Not a route of the JSON API: {!r}".format(path))
        return url

    def _unwrap(self, resp):
        """Return the JSON envelope of `resp`, or raise what went wrong.

        The message carries the status, because an MCP host passes the
        message on to the agent and nothing else.
        """
        try:
            data = resp.json()
        except ValueError:
            raise SenaiteError(
                self._not_json(resp), status=resp.status_code)
        if not isinstance(data, dict):
            raise SenaiteError(
                "Unexpected answer ({}): not a JSON object".format(
                    resp.status_code), status=resp.status_code)
        if resp.status_code >= 400 or data.get("success") is False:
            raise SenaiteError(
                "{} {}: {}".format(
                    resp.status_code, resp.reason_phrase,
                    data.get("message", "Request failed")),
                status=resp.status_code,
                error_type=data.get("type"))
        return data

    def _not_json(self, resp):
        """Explain a response that is not JSON at all.

        The common causes are a route the site does not have, which
        answers with an error page, and a login the site refused, which
        answers with a redirect to its login form. Saying "Non-JSON
        response (404)" leaves the caller to work out which.

        A redirect to another page says nothing about the login. The
        site may have acted on the request before it answered, so the
        message names where it sent the caller and claims no cause.
        """
        status = resp.status_code
        if status == 404 and "/compose" in resp.url.path:
            return ("No composer on this site: the /compose route is "
                    "not there. Install senaite.composer on {}"
                    .format(self.settings.base_url))
        if status in REDIRECTS:
            return self._redirected(resp)
        return "Non-JSON response ({} {})".format(
            status, resp.reason_phrase)

    def _redirected(self, resp):
        """Explain a redirect, by where the site sent the caller."""
        status = resp.status_code
        location = resp.headers.get("Location", "")
        if not location:
            return ("Redirected ({}) instead of answered, to no "
                    "address".format(status))
        if any(form in location for form in LOGIN_FORMS):
            return ("Redirected ({}) instead of answered, to the login "
                    "form {}: the username or password is wrong, or {} "
                    "is not a SENAITE site".format(
                        status, location, self.settings.base_url))
        return ("Redirected ({}) instead of answered, to {}. The site "
                "may have acted on the request before it redirected"
                .format(status, location))

    # -- high level -------------------------------------------------------

    async def current_user(self):
        """Return the user the site sees behind this client's login.

        A site answers a wrong password as if the caller were anonymous
        rather than refusing it, so this is the one way to tell.
        """
        found = await self.request("GET", "users/current")
        items = found.get("items") or [{}]
        return items[0]

    async def version(self):
        """Return the JSON API version envelope."""
        return await self.request("GET", "version")

    async def search(self, query=None):
        """Search content; `query` is a JSON API query mapping."""
        return await self.request("GET", "search", params=query or {})

    async def get(self, uid=None, resource=None, params=None):
        """Fetch a record by uid, a resource listing, or one of a kind.

        :param uid: 32-char object uid
        :param resource: plural resource / portal_type name
        :param params: optional query-string mapping, e.g. the batch
        """
        if uid and resource:
            path = "{}/{}".format(
                require_name(resource), require_uid(uid))
        elif uid:
            path = require_uid(uid)
        elif resource:
            path = require_resource(resource)
        else:
            raise ValueError("Provide 'uid' and/or 'resource'")
        return await self.request("GET", path, params=params)

    async def create(self, portal_type, parent_path, fields=None):
        """Create an object of `portal_type` inside `parent_path`."""
        payload = dict(fields or {})
        payload["parent_path"] = parent_path
        return await self.request(
            "POST", "{}/create".format(require_name(portal_type)),
            payload=payload)

    async def update(self, uid, fields):
        """Update the object addressed by `uid` with `fields`."""
        return await self.request(
            "PATCH", require_uid(uid), payload=dict(fields or {}))

    async def delete(self, uid):
        """Deactivate the object `uid`; SENAITE never hard-deletes."""
        return await self.request("DELETE", require_uid(uid))

    async def do_transition(self, uid, transition):
        """Fire a workflow `transition` on the object `uid`."""
        return await self.request(
            "PATCH", require_uid(uid), payload={"transition": transition})

    async def compose_reference(self):
        """Return what a spec may say, as the composer reports it.

        Read from the engine's own tables on the server, so it cannot
        drift from what a compose will actually accept.
        """
        return await self.request("GET", "compose/reference")

    async def compose(self, spec):
        """Build a whole laboratory from a declarative `spec`.

        The route is provided by `senaite.composer`, which resolves the
        references between the items and puts each one in the container
        its type belongs in. A site without that add-on answers 404,
        which is the honest answer rather than a partial build.

        :param spec: the composer spec, already parsed
        :returns: the composer report, with what was created, updated
            and skipped
        """
        return await self.request(
            "POST", "compose", payload=spec,
            timeout=self.settings.compose_timeout)
