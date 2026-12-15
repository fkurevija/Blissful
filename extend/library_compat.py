"""Compatibility bridge between manager constructors and LibraryClient.

Blissful used to hand managers either the ``LidarrClient`` class (which they
instantiated from ``lidarr_url``/``lidarr_api_key``) or a raw client instance.
Blissful.py now passes a single request client (LidarrClient or TrackseerrClient)
produced by ``create_request_client()``.

This module normalises whatever is injected into a :class:`LibraryClient` so the
managers never construct a client from configuration themselves:

* a :class:`~extend.library_client.LibraryClient` is used as-is (wrapped in the
  small :class:`LibraryFacade` below so Lidarr-only queue/command helpers stay
  reachable without leaking the raw client),
* a raw :class:`~extend.lidarr_client.LidarrClient` or
  :class:`~extend.trackseerr_client.TrackseerrClient` is wrapped in a
  ``LibraryClient``,
* a legacy *class* argument is instantiated once (real client classes from
  configuration, arbitrary classes without credentials so config is never read),
* anything else is treated as a duck-typed client and called through its own
  methods.
"""

import logging
from typing import Any, Optional

from extend.library_client import LibraryClient
from extend.lidarr_client import LidarrClient
from extend.trackseerr_client import TrackseerrClient

logger = logging.getLogger(__name__)


class LibraryOperationError(RuntimeError):
    """A library operation is not available on the configured backend."""


def _config_dict(config_manager) -> dict:
    if config_manager is None:
        return {}
    try:
        return config_manager.get_config() or {}
    except Exception:
        return {}


def _instantiate_legacy_class(client: type, config_manager) -> Any:
    """Instantiate a legacy class argument without reading secrets for fakes."""
    if issubclass(client, LidarrClient):
        cfg = _config_dict(config_manager)
        return LidarrClient(cfg.get('lidarr_url') or '',
                            cfg.get('lidarr_api_key') or '')
    if issubclass(client, TrackseerrClient):
        cfg = _config_dict(config_manager)
        return TrackseerrClient(cfg.get('trackseerr_url') or '',
                               cfg.get('feed_token') or '')

    # Arbitrary/duck-typed class: try credential-free constructors first so a
    # stray class argument never causes config credentials to be read.
    attempts = (
        lambda: client(),
        lambda: client(url='', api_key=''),
        lambda: client(url='', api_key='', feed_token=''),
    )
    last_error = None
    for attempt in attempts:
        try:
            return attempt()
        except TypeError as exc:
            last_error = exc
    raise LibraryOperationError(
        f"Unsupported library client class {client!r}: {last_error}"
    )


class LibraryFacade(LibraryClient):
    """``LibraryClient`` plus the Lidarr-only queue/command helpers.

    ``LibraryClient`` deliberately exposes library reads/operations only; the
    failed-import and wanted-search managers also need Lidarr queue and command
    endpoints (``ManualImport``, queue deletion, command polling, naming
    config).  Those are Lidarr concepts, so this subclass exposes them and
    raises a clear :class:`LibraryOperationError` on Trackseerr instead of
    silently no-op'ing.
    """

    def __init__(self, client: Any, trackseerr_user_id: Optional[int] = None):
        if isinstance(client, LibraryClient):
            # Preserve the inner client/backend without re-running the
            # backend detection (a LibraryClient is not a TrackseerrClient).
            self.client = client.client
            self.backend = client.backend
            self.trackseerr_user_id = client.trackseerr_user_id
        else:
            super().__init__(client, trackseerr_user_id)

    def _lidarr(self) -> LidarrClient:
        if self.backend != 'lidarr':
            raise LibraryOperationError(
                "This operation requires Lidarr, but the configured library "
                "backend is Trackseerr."
            )
        return self.client

    # Lidarr-only operations used by failed-import recovery and wanted search.
    def get_all_queue_records(self, page_size: int = 200):
        return self._lidarr().get_all_queue_records(page_size)

    def delete_queue_item(self, *args, **kwargs):
        return self._lidarr().delete_queue_item(*args, **kwargs)

    def get_naming_config(self):
        return self._lidarr().get_naming_config()

    def post_command(self, name: str, **body):
        return self._lidarr().post_command(name, **body)

    def get_command(self, command_id):
        return self._lidarr().get_command(command_id)

    def get_wanted_missing(self, *args, **kwargs):
        return self._lidarr().get_wanted_missing(*args, **kwargs)

    def manual_import_album(self, album_id, folder: Optional[str] = None):
        return self._lidarr().manual_import_album(album_id, folder=folder)


def resolve_library_client(client: Any, config_manager=None) -> Any:
    """Return a ``LibraryClient`` (or duck-typed client) for an injection."""
    if isinstance(client, LibraryClient):
        return LibraryFacade(client)
    if isinstance(client, (LidarrClient, TrackseerrClient)):
        return LibraryFacade(client)
    if isinstance(client, type):
        return resolve_library_client(
            _instantiate_legacy_class(client, config_manager), config_manager)
    # Duck-typed client (test doubles, future backends): use its own methods.
    return client


def call_library(client: Any, name: str, *args, **kwargs):
    """Call ``name`` on a resolved client with a clear error when absent.

    ``LibraryClient`` covers the library operations; Lidarr-only queue/command
    helpers are available on :class:`LibraryFacade`.  For duck-typed clients
    the method is looked up directly.  Raises :class:`LibraryOperationError`
    rather than AttributeError so callers can produce a meaningful failure.
    """
    fn = getattr(client, name, None)
    if callable(fn):
        return fn(*args, **kwargs)

    # Be forgiving if a bare LibraryClient was passed somewhere that did not
    # run it through resolve_library_client(): its raw LidarrClient holds the
    # Lidarr-only helpers.
    raw = getattr(client, 'client', None)
    if raw is not None and raw is not client:
        fn = getattr(raw, name, None)
        if callable(fn):
            return fn(*args, **kwargs)

    raise LibraryOperationError(
        f"'{name}' is not available on the configured library backend"
    )