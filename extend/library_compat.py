"""Compatibility bridge between manager constructors and LibraryClient.

Blissful used to hand managers either the ``LidarrClient`` class (which they
instantiated from ``lidarr_url``/``lidarr_api_key``) or a raw client instance.
Blissful.py now passes a single Lidarr client produced by
``create_lidarr_client()``.

This module normalises whatever is injected into a :class:`LibraryClient` so
the managers never construct a client from configuration themselves:

* a :class:`~extend.library_client.LibraryClient` is used as-is (wrapped in the
  small :class:`LibraryFacade` below so Lidarr queue/command helpers stay
  reachable without leaking the raw client),
* a raw :class:`~extend.lidarr_client.LidarrClient` is wrapped in a
  ``LibraryClient``,
* a legacy *class* argument is instantiated once from configuration,
* anything else is treated as a duck-typed client and called through its own
  methods.
"""

import logging
from typing import Any, Optional

from extend.library_client import LibraryClient
from extend.lidarr_client import LidarrClient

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

    # Arbitrary/duck-typed class: try credential-free constructors first so a
    # stray class argument never causes config credentials to be read.
    attempts = (
        lambda: client(),
        lambda: client(url='', api_key=''),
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
    config).
    """

    def __init__(self, client: Any):
        if isinstance(client, LibraryClient):
            # Preserve the inner client without re-wrapping, but still run
            # LibraryClient.__init__() so self.backend is always set.
            super().__init__(client.client)
        else:
            super().__init__(client)

    def _lidarr(self) -> LidarrClient:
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
    if isinstance(client, LidarrClient):
        return LibraryFacade(client)
    if isinstance(client, type):
        return resolve_library_client(
            _instantiate_legacy_class(client, config_manager), config_manager
        )
    # Duck-typed client (test doubles): use its own methods.
    return client


def call_library(client: Any, name: str, *args, **kwargs):
    """Call ``name`` on a resolved client with a clear error when absent."""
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
