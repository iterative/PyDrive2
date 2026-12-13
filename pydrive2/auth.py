import copy
import errno
import json
import os
import threading
import weakref
import webbrowser
from contextlib import suppress
from functools import partial, wraps
from inspect import signature
from pathlib import Path
from typing import ClassVar

import httplib2
import requests
from cryptography.hazmat.primitives.serialization import pkcs12
from google.auth.crypt import RSASigner
from google.auth.exceptions import RefreshError as GoogleRefreshError
from google.auth.transport.requests import AuthorizedSession, TimeoutGuard
from google.auth.transport.requests import Request as SessionRequest
from google.oauth2 import credentials as user_credentials
from google.oauth2 import service_account
from google_auth_httplib2 import AuthorizedHttp, Request
from google_auth_oauthlib.flow import InstalledAppFlow, WSGITimeoutError
from googleapiclient.discovery import build
from oauthlib.oauth2 import AccessDeniedError, OAuth2Error
from requests.adapters import HTTPAdapter

from ._credentials import (
    CredentialStore,
    InvalidCredentialsError,
    StoredUserCredentials,
)
from .apiattr import ApiAttribute, ApiAttributeMixin
from .settings import (
    SETTINGS_FILE,
    InvalidConfigError,
    LoadSettingsFile,
    SettingsError,
    ValidateSettings,
)

_CA_BUNDLE_VARIABLES = (
    "HTTPLIB2_CA_CERTS",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
)


def _ca_bundle():
    """The CA bundle set for either HTTP library, so every request uses it."""
    for name in _CA_BUNDLE_VARIABLES:
        if value := os.environ.get(name):
            return value
    return None


class _DefaultSettingsFile(str):
    """The settings_file default, distinct from a path the caller passes."""


_DEFAULT_SETTINGS_FILE = _DefaultSettingsFile(SETTINGS_FILE)


class AuthError(Exception):
    """Base error for authentication/authorization errors."""


class AuthenticationRejected(AuthError):
    """User rejected authentication."""


class AuthenticationError(AuthError):
    """General authentication error."""


class RefreshError(AuthError):
    """Access token refresh error."""


def _refresh_failure(exc):
    """Describe a google-auth refresh error by its OAuth error alone.

    google-auth's own message can hold the whole token response.
    """
    response = exc.args[1] if len(exc.args) > 1 else None
    fields = response if isinstance(response, dict) else {}
    code = fields.get("error")
    description = fields.get("error_description")
    if not isinstance(code, str):
        return "Access token refresh failed."
    if not isinstance(description, str):
        return f"Access token refresh failed: ({code})"
    return f"Access token refresh failed: ({code}) {description}"


_UNSET = object()


def _build_refresh_session():
    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=3))
    return session


class _DownloadSession(AuthorizedSession):
    """Translate refresh failures and serialize refreshes on the streaming transport."""

    def __init__(
        self,
        credentials,
        timeout,
        bundle,
        *,
        refresh_session=None,
        refresh_lock=None,
    ):
        self._closed = False
        self._refresh_config = (timeout, bundle)
        self._refresh_lock = refresh_lock
        if refresh_session is None:
            self._owned_refresh_session: requests.Session | None = (
                _build_refresh_session()
            )
            refresh_session = self._owned_refresh_session
        else:
            self._owned_refresh_session = None
        self._refresh_session = refresh_session
        options: dict[str, object] = {"timeout": timeout}
        if bundle is not None:
            options["verify"] = bundle
        super().__init__(
            credentials,
            auth_request=partial(SessionRequest(refresh_session), **options),
            refresh_timeout=timeout,
        )
        if bundle is not None:
            self.verify = bundle

    def close(self):
        self._closed = True
        if self._owned_refresh_session is not None:
            self._owned_refresh_session.close()
        super().close()

    def request(self, *args, **kwargs):
        try:
            lock = self._refresh_lock
            if lock is None or self.credentials is None:
                return super().request(*args, **kwargs)
            return self._locked_request(lock, *args, **kwargs)
        except GoogleRefreshError as exc:
            raise RefreshError(_refresh_failure(exc)) from exc

    def _locked_request(
        self,
        lock,
        method,
        url,
        data=None,
        headers=None,
        max_allowed_time=None,
        timeout=_UNSET,
        **kwargs,
    ):
        attempt = kwargs.pop("_credential_refresh_attempt", 0)
        request_headers = headers.copy() if headers is not None else {}
        if timeout is _UNSET:
            auth_request = self._auth_request
            request_timeout = self._refresh_timeout
        else:
            auth_request = (
                self._auth_request
                if timeout is None
                else partial(self._auth_request, timeout=timeout)
            )
            request_timeout = timeout

        remaining_time = max_allowed_time

        with TimeoutGuard(remaining_time) as guard, lock:
            self.credentials.before_request(
                auth_request, method, url, request_headers
            )
            previous_token = self.credentials.token
        remaining_time = guard.remaining_timeout

        response: requests.Response | None = None
        try:
            with TimeoutGuard(remaining_time) as guard:
                response = requests.Session.request(
                    self,
                    method,
                    url,
                    data=data,
                    headers=request_headers,
                    timeout=request_timeout,
                    **kwargs,
                )
        except requests.exceptions.Timeout:
            if response is not None:
                response.close()
            raise
        remaining_time = guard.remaining_timeout

        if (
            response.status_code in self._refresh_status_codes
            and attempt < self._max_refresh_attempts
        ):
            response.close()
            with TimeoutGuard(remaining_time) as guard, lock:
                if (
                    self.credentials.token == previous_token
                    or not self.credentials.valid
                ):
                    self.credentials.refresh(auth_request)
            remaining_time = guard.remaining_timeout
            return self._locked_request(
                lock,
                method,
                url,
                data=data,
                headers=headers,
                max_allowed_time=remaining_time,
                timeout=timeout,
                _credential_refresh_attempt=attempt + 1,
                **kwargs,
            )

        return response


class _AuthorizedHttp(AuthorizedHttp):
    """AuthorizedHttp that serializes refreshes and raises PyDrive2's RefreshError."""

    def __init__(self, credentials, http=None, *, refresh_lock=None, **kwargs):
        super().__init__(credentials, http=http, **kwargs)
        self._refresh_lock = refresh_lock
        self._closed = False

    def close(self):
        self._closed = True
        super().close()

    def request(
        self,
        uri,
        method="GET",
        body=None,
        headers=None,
        redirections=httplib2.DEFAULT_MAX_REDIRECTS,
        connection_type=None,
        **kwargs,
    ):
        # google-auth refreshes the token inside a request when it expires
        # or when Drive answers 401.
        try:
            lock = self._refresh_lock
            if lock is None or self.credentials is None:
                return super().request(
                    uri,
                    method=method,
                    body=body,
                    headers=headers,
                    redirections=redirections,
                    connection_type=connection_type,
                    **kwargs,
                )
            return self._locked_request(
                lock,
                uri,
                method=method,
                body=body,
                headers=headers,
                redirections=redirections,
                connection_type=connection_type,
                **kwargs,
            )
        except GoogleRefreshError as exc:
            raise RefreshError(_refresh_failure(exc)) from exc

    def _locked_request(
        self,
        lock,
        uri,
        method="GET",
        body=None,
        headers=None,
        redirections=httplib2.DEFAULT_MAX_REDIRECTS,
        connection_type=None,
        **kwargs,
    ):
        attempt = kwargs.pop("_credential_refresh_attempt", 0)
        request_headers = headers.copy() if headers is not None else {}

        with lock:
            self.credentials.before_request(
                self._request, method, uri, request_headers
            )
            previous_token = self.credentials.token

        body_stream_position = None
        if all(getattr(body, attr, None) for attr in ("read", "seek", "tell")):
            body_stream_position = body.tell()

        response, content = self.http.request(
            uri,
            method,
            body=body,
            headers=request_headers,
            redirections=redirections,
            connection_type=connection_type,
            **kwargs,
        )

        if (
            response.status in self._refresh_status_codes
            and attempt < self._max_refresh_attempts
        ):
            with lock:
                if (
                    self.credentials.token == previous_token
                    or not self.credentials.valid
                ):
                    self.credentials.refresh(self._request)
            if body_stream_position is not None:
                body.seek(body_stream_position)
            return self._locked_request(
                lock,
                uri,
                method=method,
                body=body,
                headers=headers,
                redirections=redirections,
                connection_type=connection_type,
                _credential_refresh_attempt=attempt + 1,
                **kwargs,
            )

        return response, content


_auth_creation_lock = threading.Lock()


def _sign_in_if_expired(auth):
    if not auth.access_token_expired:
        return
    if auth.credentials is not None and not isinstance(
        auth.credentials, user_credentials.Credentials
    ):
        auth._refresh_if_expired()
    elif auth.credentials is None and auth.auth_method == "service":
        auth.ServiceAuth()
    else:
        auth.LocalWebserverAuth()


def LoadAuth(decoratee):
    """Decorator to check if the auth is valid and loads auth if not."""

    call_signature = signature(decoratee)

    @wraps(decoratee)
    def _decorated(self, *args, **kwargs):
        # A call that does not fit the method fails before any sign-in.
        call = call_signature.bind(self, *args, **kwargs)
        # Initialize auth if needed.
        if self.auth is None:
            # Threads that share this object must end up with one login.
            with _auth_creation_lock:
                if self.auth is None:
                    self.auth = GoogleAuth()
        # Re-create access token if it expired.
        if self.auth.access_token_expired:
            # A second thread waits here until the first has signed in.
            with self.auth._refresh_lock:
                _sign_in_if_expired(self.auth)

        # Initialise service if not built yet.
        if self.auth.service is None:
            with self.auth._refresh_lock:
                if self.auth.service is None:
                    self.auth.Authorize()

        # Ensure that a thread-safe HTTP object is provided.
        transport = None
        if "param" in call_signature.parameters:
            params = call.arguments.get("param")
            if params and "http" in params:
                params = dict(params)
                transport = params.pop("http")
                call.arguments["param"] = params
                args, kwargs = call.args[1:], call.kwargs
        if transport is not None:
            self.http = transport
        else:
            # If HTTP object not specified, create or resuse an HTTP
            # object from the thread local storage.
            http = getattr(self.auth.thread_local, "http", None)
            if http is None or (
                isinstance(http, AuthorizedHttp)
                and (
                    http.credentials is not self.auth.credentials
                    or getattr(http, "_closed", False)
                )
            ):
                old_http = http
                self.auth.thread_local.http = self.auth.Get_Http_Object()
                if isinstance(old_http, AuthorizedHttp):
                    with self.auth._transport_lock:
                        self.auth._http_objects.discard(old_http)
                    old_http.close()
            self.http = self.auth.thread_local.http

        return decoratee(self, *args, **kwargs)

    return _decorated


class GoogleAuth(ApiAttributeMixin):
    """Google Drive authentication using google-auth.

    Reads authentication settings from a dictionary or YAML file. User tokens
    can be cached in a separate file or dictionary.
    """

    DEFAULT_SETTINGS: ClassVar[dict[str, str | bool | list[str]]] = {
        "client_config_backend": "file",
        "client_config_file": "client_secrets.json",
        "save_credentials": False,
        "oauth_scope": ["https://www.googleapis.com/auth/drive"],
    }
    CLIENT_CONFIGS_LIST: ClassVar[list[str]] = [
        "client_id",
        "client_secret",
        "auth_uri",
        "token_uri",
        "redirect_uri",
    ]
    settings = ApiAttribute("settings")
    client_config = ApiAttribute("client_config")
    flow = ApiAttribute("flow")
    _credentials = ApiAttribute("credentials")
    http = ApiAttribute("http")
    service = ApiAttribute("service")
    auth_method = ApiAttribute("auth_method")

    def __init__(
        self,
        settings_file=_DEFAULT_SETTINGS_FILE,
        http_timeout=60,
        settings=None,
    ):
        """Create an instance of GoogleAuth.

        :param settings_file: path of settings file. Without it,
            'settings.yaml' is used when it exists.
        :type settings_file: str.
        :param http_timeout: socket timeout in seconds for Drive requests
            and token refreshes. None waits without a limit.
        :type http_timeout: float | None.
        :param settings: settings dict.
        :type settings: dict.
        """
        self.http_timeout = http_timeout
        ApiAttributeMixin.__init__(self)
        self.thread_local = threading.local()
        self._refresh_lock = threading.RLock()
        self._transport_lock = threading.Lock()
        self._download_sessions: weakref.WeakSet[_DownloadSession] = (
            weakref.WeakSet()
        )
        self._http_objects: weakref.WeakSet[_AuthorizedHttp] = (
            weakref.WeakSet()
        )
        self._refresh_session: requests.Session | None = None
        self._refresh_session_config: (
            tuple[float | None, str | None] | None
        ) = None
        self.client_config = {}

        if settings is None and settings_file:
            try:
                settings = LoadSettingsFile(settings_file)
            except SettingsError as exc:
                # Without a path, a settings.yaml that does not exist is fine.
                optional = settings_file is _DEFAULT_SETTINGS_FILE
                missing = isinstance(
                    exc.__cause__, FileNotFoundError
                ) and not os.path.lexists(settings_file)
                if not (optional and missing):
                    raise

        if not settings:
            # Copy the defaults, but keep a credential dictionary set on them.
            store = self.DEFAULT_SETTINGS.get("save_credentials_dict")
            defaults = copy.deepcopy(self.DEFAULT_SETTINGS, {id(store): store})
            if isinstance(settings, dict):
                settings.update(defaults)
            else:
                settings = defaults
        self.settings = settings
        ValidateSettings(self.settings)

        self._configured_store = self._storage_from_settings()
        self._login_store = self._configured_store
        self._cache_at_creation = self._cache_destination()

    @property
    def credentials(self):
        return self._credentials

    @credentials.setter
    def credentials(self, value):
        with self._refresh_lock:
            if self._credentials is not value:
                self.service = None
                if isinstance(self.http, AuthorizedHttp):
                    self.http = self.http.http
            self._credentials = value

    @property
    def access_token_expired(self):
        """Checks if access token doesn't exist or is expired.

        :returns: bool -- True if access token doesn't exist or is expired.
        """
        return self.credentials is None or not self.credentials.valid

    def _use_flow_credentials(self, credentials):
        if self.settings.get("save_credentials"):
            credentials = StoredUserCredentials.from_flow(
                credentials, self._login_store
            )
            self._login_store.save(credentials)
        self.credentials = credentials

    def LocalWebserverAuth(
        self,
        host_name="localhost",
        port_numbers=None,
        launch_browser=True,
        bind_addr=None,
    ):
        """Authenticate and authorize from user by creating local web server and
        retrieving authentication code.

        This function is not for web server application. It creates local web
        server for user from standalone application.

        If GDRIVE_NON_INTERACTIVE environment variable is set, this function
        raises AuthenticationError.

        :param host_name: host name of the local web server.
        :type host_name: str.
        :param port_numbers: list of port numbers to be tried to used.
        :type port_numbers: list.
        :param launch_browser: should browser be launched automatically
        :type launch_browser: bool
        :param bind_addr: optional IP address for the local web server to listen on.
            If not specified, it will listen on the address specified in the
            host_name parameter.
        :type bind_addr: str.
        :raises: AuthenticationRejected, AuthenticationError
        """
        if self.settings.get("save_credentials"):
            self._require_cache_from_creation(saving=True)
            if self.credentials is None:
                self._load_credentials(self._login_store)
        if not self.access_token_expired:
            return
        if self.credentials is not None and (
            not isinstance(self.credentials, user_credentials.Credentials)
            or self.credentials.refresh_token
            or self.credentials.refresh_handler
        ):
            self._refresh_if_expired()
            return
        if self.flow is None and not self._oauth_client_loaded():
            self._reject_service_settings()
        if os.getenv("GDRIVE_NON_INTERACTIVE"):
            raise AuthenticationError(
                "Non interactive mode (GDRIVE_NON_INTERACTIVE env) is enabled"
            )
        if self.flow is None:
            self.GetFlow()
        if port_numbers is None:
            port_numbers = (8080, 8090)
        if launch_browser:
            try:
                webbrowser.get()
            except webbrowser.Error:
                launch_browser = False
        for port in port_numbers:
            try:
                credentials = self.flow.run_local_server(
                    host=host_name,
                    bind_addr=bind_addr,
                    port=port,
                    open_browser=launch_browser,
                    **self._authorization_params(),
                )
            except OSError as exc:
                if exc.errno not in (errno.EADDRINUSE, errno.EACCES):
                    raise
                continue
            except WSGITimeoutError:
                raise AuthenticationError(
                    f"No sign-in response reached {self.flow.redirect_uri}. "
                    "Check that the browser can open that address."
                ) from None
            except AccessDeniedError as exc:
                raise AuthenticationRejected(
                    "User rejected authentication"
                ) from exc
            except (OAuth2Error, Warning) as exc:
                raise AuthenticationError(
                    "OAuth2 authorization failed"
                ) from exc
            self._use_flow_credentials(credentials)
            self.Authorize()
            return
        raise AuthenticationError(
            "Could not bind to any configured OAuth callback port"
        )

    def CommandLineAuth(self):
        """Print a login URL and receive the authorization on a local port."""
        return self.LocalWebserverAuth(launch_browser=False)

    def ServiceAuth(self):
        """Authenticate with a service account, optionally acting for a user."""
        self.auth_method = "service"
        if not isinstance(self.credentials, service_account.Credentials):
            self.LoadServiceConfigSettings()
            config = self.client_config
            options = {
                "scopes": self.settings["oauth_scope"],
                "subject": config.get("client_user_email"),
            }
            if "client_pkcs12_file_path" in config:
                with open(config["client_pkcs12_file_path"], "rb") as stream:
                    key, _, _ = pkcs12.load_key_and_certificates(
                        stream.read(), b"notasecret"
                    )
                if key is None:
                    raise InvalidCredentialsError(
                        "No private key in PKCS12 file"
                    )
                self.credentials = service_account.Credentials(
                    RSASigner(key),
                    config["client_service_email"],
                    "https://oauth2.googleapis.com/token",
                    **options,
                )
            else:
                try:
                    if "client_json_dict" in config:
                        source = "in client_json_dict"
                        info = config["client_json_dict"]
                    elif "client_json" in config:
                        source = "in client_json"
                        info = json.loads(config["client_json"])
                    else:
                        path = config["client_json_file_path"]
                        source = f"file {path}"
                        with open(path, encoding="utf-8") as stream:
                            info = json.load(stream)
                    info = {
                        "token_uri": "https://oauth2.googleapis.com/token",
                        **info,
                    }
                    self.credentials = (
                        service_account.Credentials.from_service_account_info(
                            info, **options
                        )
                    )
                except (TypeError, ValueError) as exc:
                    raise InvalidConfigError(
                        f"Invalid service account key {source}: {exc}"
                    ) from exc
        self._refresh_if_expired()
        if self.service is None:
            self.Authorize()

    def _cache_destination(self):
        """The cache setting as it is written, and the place it names."""
        backend = self.settings.get("save_credentials_backend")
        if backend == "file":
            filename = self.settings.get("save_credentials_file")
            return (backend, filename), filename and os.path.abspath(filename)
        if backend == "dictionary":
            dictionary = self.settings.get("save_credentials_dict")
            key = self.settings.get("save_credentials_key")
            return (backend, id(dictionary), key), (id(dictionary), key)
        return None, None

    def _require_cache_from_creation(self, saving=False):
        # The token cache was built from the settings at creation.
        written, place = self._cache_destination()
        written_then, place_then = self._cache_at_creation
        # The same place written another way is the same cache.
        changed = written != written_then and place != place_then
        if changed or (saving and self._configured_store is None):
            raise InvalidConfigError(
                "The save_credentials settings changed after this GoogleAuth "
                "was created, and it keeps the token cache it chose then. "
                "Pass these settings in GoogleAuth(settings=...) or in the "
                "settings file."
            )

    def _storage_from_settings(self):
        backend = self.settings.get("save_credentials_backend")
        if backend == "file":
            filename = self.settings.get("save_credentials_file")
            if filename is None:
                raise InvalidConfigError(
                    "Please specify credentials file to read"
                )
            # The file is fixed now: a later chdir() does not move the cache.
            return CredentialStore(Path(os.path.abspath(filename)))
        if backend == "dictionary":
            dictionary = self.settings.get("save_credentials_dict")
            key = self.settings.get("save_credentials_key")
            if dictionary is None:
                raise InvalidConfigError("Please specify credentials dict")
            if key is None:
                raise InvalidConfigError("Please specify credentials key")
            return CredentialStore((dictionary, key))
        if self.settings.get("save_credentials"):
            raise InvalidConfigError(
                f"Unknown save_credentials_backend: {backend}"
            )
        return None

    def _credential_backend(self, backend):
        if backend is None:
            backend = self.settings.get("save_credentials_backend")
        if backend is None:
            raise InvalidConfigError("Please specify credential backend")
        if backend not in ("file", "dictionary"):
            raise InvalidConfigError("Unknown save_credentials_backend")
        return backend

    def _storage_for(self, backend, filename=None):
        if filename is not None:
            return CredentialStore(Path(filename))
        self._require_cache_from_creation()
        store = self._configured_store
        if store is None or store.backend != backend:
            raise InvalidConfigError(
                f"Credential backend {backend!r} is not configured"
            )
        return store

    def LoadCredentials(self, backend=None):
        """Load user credentials, setting credentials to None if the cache is empty.

        :param backend: target backend to save credential to.
        :type backend: str.
        :raises: InvalidConfigError
        """
        if self._credential_backend(backend) == "file":
            self.LoadCredentialsFile()
        else:
            self._load_credentials(self._storage_for("dictionary"))

    def LoadCredentialsFile(self, credentials_file=None):
        """Load user credentials, setting credentials to None if the cache is empty.

        Loads credentials file from path in settings if not specified.

        :param credentials_file: path of credentials file to read.
        :type credentials_file: str.
        :raises: InvalidConfigError, InvalidCredentialsError
        """
        self._load_credentials(self._storage_for("file", credentials_file))

    def _load_credentials(self, store):
        with self._refresh_lock:
            credentials = store.load()
            if credentials and credentials.refresh_token:
                config = self.client_config or self.settings.get(
                    "client_config", {}
                )
                if (
                    not config
                    and self.settings["client_config_backend"] == "file"
                ):
                    # A cached login can refresh without a client secrets file.
                    path = Path(self.settings["client_config_file"])
                    with suppress(OSError):
                        if path.is_file():
                            config = self._read_client_config_file(path)
                credentials.use_client_config(config)
            self.credentials = credentials
            self._login_store = store
            # A missing user cache starts a user login, even after ServiceAuth.
            self.auth_method = None

    def SaveCredentials(self, backend=None):
        """Saves credentials according to specified backend.

        If you have any specific credentials backend in mind, don't use this
        function and use the corresponding function you want.

        :param backend: backend to save credentials.
        :type backend: str.
        :raises: InvalidConfigError
        """
        if self._credential_backend(backend) == "file":
            self.SaveCredentialsFile()
        else:
            self._save_credentials("dictionary")

    def SaveCredentialsFile(self, credentials_file=None):
        """Saves credentials to the file in JSON format.

        :param credentials_file: destination to save file to.
        :type credentials_file: str.
        :raises: InvalidConfigError, InvalidCredentialsError
        """
        self._save_credentials("file", credentials_file)

    def _save_credentials(self, backend, filename=None):
        if not isinstance(self.credentials, user_credentials.Credentials):
            raise InvalidCredentialsError(
                "Only signed-in user credentials can be saved"
            )
        self._storage_for(backend, filename).save(self.credentials)

    def LoadClientConfig(self, backend=None):
        """Loads client configuration according to specified backend.

        If you have any specific backend to load client configuration from in mind,
        don't use this function and use the corresponding function you want.

        :param backend: backend to load client configuration from.
        :type backend: str.
        :raises: InvalidConfigError
        """
        if backend is None:
            backend = self.settings.get("client_config_backend")
            if backend is None:
                raise InvalidConfigError(
                    "Please specify client config backend"
                )
        if backend == "file":
            self.LoadClientConfigFile()
        elif backend == "settings":
            self.LoadClientConfigSettings()
        elif backend == "service":
            self.LoadServiceConfigSettings()
        else:
            raise InvalidConfigError("Unknown client_config_backend")

    def LoadClientConfigFile(self, client_config_file=None):
        """Loads client configuration file downloaded from APIs console.

        Loads client config file from path in settings if not specified.

        :param client_config_file: path of client config file to read.
        :type client_config_file: str.
        :raises: InvalidConfigError
        """
        if client_config_file is None:
            client_config_file = self.settings["client_config_file"]
        self.client_config = self._read_client_config_file(client_config_file)

    @staticmethod
    def _read_client_config_file(client_config_file):
        try:
            with open(client_config_file, encoding="utf-8") as stream:
                config = json.load(stream)
            if not isinstance(config, dict) or set(config) not in (
                {"web"},
                {"installed"},
            ):
                raise ValueError("expected one 'web' or 'installed' client")
            (info,) = config.values()
            if not isinstance(info, dict):
                raise TypeError("expected one 'web' or 'installed' client")
            redirect_uris = info["redirect_uris"]
            if not isinstance(redirect_uris, list) or not redirect_uris:
                raise ValueError("'redirect_uris' must be a non-empty list")
            return {
                "client_id": info["client_id"],
                "client_secret": info["client_secret"],
                "auth_uri": info["auth_uri"],
                "token_uri": info["token_uri"],
                "redirect_uri": redirect_uris[0],
            }
        except (OSError, KeyError, IndexError, TypeError, ValueError) as exc:
            if isinstance(exc, OSError):
                reason = exc.strerror or str(exc)
            elif isinstance(exc, KeyError):
                reason = f"missing {exc}"
            else:
                reason = str(exc)
            raise InvalidConfigError(
                f"Invalid client secrets file {client_config_file}: {reason}"
            ) from exc

    def LoadServiceConfigSettings(self):
        """Loads client configuration from settings.
        :raises: InvalidConfigError
        """
        configs = [
            "client_json_file_path",
            "client_json_dict",
            "client_json",
            "client_pkcs12_file_path",
        ]

        service_config = self.settings.get("service_config")
        if service_config is None:
            service_config = {}
        # The settings check covers this section only for the service backend.
        if not isinstance(service_config, dict):
            raise InvalidConfigError(
                "The 'service_config' setting must be a mapping"
            )
        for config in configs:
            value = service_config.get(config)
            if value:
                self.client_config[config] = value
                break
        else:
            raise InvalidConfigError(
                f"Service authentication needs one of {configs} "
                "in the 'service_config' setting"
            )

        self.client_config["client_user_email"] = service_config.get(
            "client_user_email"
        )
        if config == "client_pkcs12_file_path":
            if not service_config.get("client_service_email"):
                raise InvalidConfigError(
                    "Missing client_service_email for PKCS12 key"
                )
            self.client_config["client_service_email"] = service_config[
                "client_service_email"
            ]

    def LoadClientConfigSettings(self):
        """Loads client configuration from settings file.

        :raises: InvalidConfigError
        """
        for config in self.CLIENT_CONFIGS_LIST:
            try:
                self.client_config[config] = self.settings["client_config"][
                    config
                ]
            except KeyError:
                raise InvalidConfigError(
                    "Insufficient client config in settings"
                ) from None

    def _oauth_client_loaded(self):
        return all(
            config in self.client_config for config in self.CLIENT_CONFIGS_LIST
        )

    def _reject_service_settings(self):
        if self.settings.get("client_config_backend") == "service":
            raise InvalidConfigError(
                "client_config_backend is 'service', so there is no OAuth "
                "client for a browser sign-in. Call ServiceAuth() to sign in "
                "with the service account."
            )

    def GetFlow(self):
        """Gets Flow object from client configuration.

        :raises: InvalidConfigError
        """
        if not self._oauth_client_loaded():
            self._reject_service_settings()
            self.LoadClientConfig()
        redirect_uri = self.client_config["redirect_uri"]
        if redirect_uri == "urn:ietf:wg:oauth:2.0:oob":
            redirect_uri = "http://localhost"
        self.flow = InstalledAppFlow.from_client_config(
            {"installed": self.client_config},
            scopes=self.settings["oauth_scope"],
            redirect_uri=redirect_uri,
            autogenerate_code_verifier=True,
        )

    def _authorization_params(self):
        if self.settings.get("get_refresh_token"):
            return {"access_type": "offline", "prompt": "consent"}
        return {"access_type": "online"}

    def _refresh_if_expired(self):
        with self._refresh_lock:
            if self.access_token_expired:
                self.Refresh()

    def Refresh(self):
        """Refreshes the access_token.

        :raises: RefreshError
        """
        with self._refresh_lock:
            if self.credentials is None:
                raise RefreshError("No credential to refresh.")
            user = isinstance(self.credentials, user_credentials.Credentials)
            saving = self.settings.get("save_credentials")
            # A login that came from a cache writes its new token there.
            from_cache = isinstance(self.credentials, StoredUserCredentials)
            if user and (saving or from_cache):
                self._require_cache_from_creation(saving=saving)
            if user and not (
                self.credentials.refresh_token
                or self.credentials.refresh_handler
            ):
                raise RefreshError(
                    "No refresh_token found. "
                    "Please set access_type of OAuth to offline."
                )
            if self.http is None:
                self.http = self._build_http()
            http = (
                self.http.http
                if isinstance(self.http, AuthorizedHttp)
                else self.http
            )
            try:
                self.credentials.refresh(Request(http))
            except GoogleRefreshError as exc:
                raise RefreshError(_refresh_failure(exc)) from exc
            if (
                user
                and self.settings.get("save_credentials")
                and not isinstance(self.credentials, StoredUserCredentials)
            ):
                self._login_store.save(self.credentials)

    def GetAuthUrl(self):
        """Creates authentication url where user visits to grant access.

        :returns: str -- Authentication url.
        """
        if self.flow is None:
            self.GetFlow()
        url, _ = self.flow.authorization_url(**self._authorization_params())
        return url

    def Auth(self, code):
        """Authenticate, authorize, and build service.

        :param code: Code for authentication.
        :type code: str.
        :raises: AuthenticationError
        """
        self.Authenticate(code)
        self.Authorize()

    def Authenticate(self, code):
        """Authenticates given authentication code back from user.

        :param code: Code for authentication.
        :type code: str.
        :raises: AuthenticationError
        """
        if self.settings.get("save_credentials"):
            self._require_cache_from_creation(saving=True)
        if self.flow is None:
            self.GetFlow()
        try:
            self.flow.fetch_token(code=code)
            self._use_flow_credentials(self.flow.credentials)
        except (OAuth2Error, Warning) as exc:
            raise AuthenticationError(
                f"OAuth2 code exchange failed: {exc}"
            ) from exc

    def _build_http(self):
        bundle = _ca_bundle()
        # httplib2 takes only a file, so a directory is left to requests.
        if bundle is not None and os.path.isdir(bundle):
            bundle = None
        http = httplib2.Http(timeout=self.http_timeout, ca_certs=bundle)
        # Drive answers 308 to continue a resumable upload, not to redirect.
        http.redirect_codes = http.redirect_codes - {308}
        return http

    def Authorize(self):
        """Authorizes and builds service.

        :raises: AuthenticationError
        """
        with self._refresh_lock:
            if self.access_token_expired:
                raise AuthenticationError(
                    "No valid credentials provided to authorize"
                )
            if self.http is None:
                self.http = self._build_http()
            if isinstance(self.http, AuthorizedHttp):
                self.http = self.http.http
            self.http = _AuthorizedHttp(
                self.credentials,
                http=self.http,
                refresh_lock=self._refresh_lock,
            )
            self.service = build(
                "drive", "v3", http=self.http, cache_discovery=False
            )

    def Get_Http_Object(self):
        """Create and authorize an httplib2.Http object. Necessary for
        thread-safety.
        :return: The http object to be used in each call.
        :rtype: httplib2.Http
        """
        http = _AuthorizedHttp(
            self.credentials,
            http=self._build_http(),
            refresh_lock=self._refresh_lock,
        )
        with self._transport_lock:
            self._http_objects.add(http)
        return http

    def _get_refresh_session(self, bundle):
        config = (self.http_timeout, bundle)
        old_session = None
        with self._transport_lock:
            if (
                self._refresh_session is None
                or self._refresh_session_config != config
            ):
                old_session = self._refresh_session
                self._refresh_session = _build_refresh_session()
                self._refresh_session_config = config
            refresh_session = self._refresh_session
        if old_session is not None:
            with self._refresh_lock:
                old_session.close()
        return refresh_session

    def _download_session(self):
        """This thread's requests session, which can stream a download."""
        bundle = _ca_bundle()
        config = (self.http_timeout, bundle)
        session = getattr(self.thread_local, "session", None)
        # As with the thread's HTTP object, a new login gets a new session.
        if (
            session is None
            or (
                isinstance(session, AuthorizedSession)
                and session.credentials is not self.credentials
            )
            or (
                isinstance(session, _DownloadSession)
                and (session._closed or session._refresh_config != config)
            )
        ):
            old_session = session
            refresh_session = self._get_refresh_session(bundle)
            session = _DownloadSession(
                self.credentials,
                self.http_timeout,
                bundle,
                refresh_session=refresh_session,
                refresh_lock=self._refresh_lock,
            )
            with self._transport_lock:
                if isinstance(old_session, _DownloadSession):
                    self._download_sessions.discard(old_session)
                self._download_sessions.add(session)
            self.thread_local.session = session
            if isinstance(old_session, AuthorizedSession):
                old_session.close()
        return session

    def close(self):
        """Close HTTP connections and streaming sessions owned by this auth."""
        with self._transport_lock:
            sessions = list(self._download_sessions)
            self._download_sessions.clear()
            http_objects = list(self._http_objects)
            self._http_objects.clear()
            refresh_session = self._refresh_session
            self._refresh_session = None
            self._refresh_session_config = None

        for session in sessions:
            session.close()
        if refresh_session is not None:
            with self._refresh_lock:
                refresh_session.close()
        for http_obj in http_objects:
            http_obj.close()

        with self._refresh_lock:
            http = self.http
            if http is not None and callable(getattr(http, "close", None)):
                http.close()

        thread_session = getattr(self.thread_local, "session", None)
        if isinstance(thread_session, _DownloadSession):
            del self.thread_local.session
        thread_http = getattr(self.thread_local, "http", None)
        if isinstance(thread_http, _AuthorizedHttp):
            del self.thread_local.http
