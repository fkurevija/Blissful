"""
Album Management Module for Blissful
Handles album information, tracks, and bulk album downloads
"""

import logging
import random
import shutil
import time
from pathlib import Path

from extend.library_compat import (
    LibraryOperationError,
    call_library,
    resolve_library_client,
)

logger = logging.getLogger(__name__)


class AlbumManager:
    """Manages album-related operations"""
    
    def __init__(self, config_manager, library_client=None, download_manager=None,
                     audio_converter=None, lidarr_client_class=None):
        """Initialise the album manager.

        ``library_client`` is the injected request client (a
        ``LibraryClient``, a raw Lidarr/Trackseerr client, or a legacy class).
        It is never constructed from ``lidarr_url``/``lidarr_api_key`` here;
        the caller owns client lifetime/configuration.
        """
        if library_client is None:
            library_client = lidarr_client_class
        self.config_manager = config_manager
        self.library_client = resolve_library_client(library_client,
                                                     config_manager)
        # Backwards-compatible alias: the resolved client, not a class to
        # instantiate per request.
        self.LidarrClient = self.library_client
        self.download_manager = download_manager
        self.audio_converter = audio_converter

    def _library_is_lidarr(self):
        """True for Lidarr (and legacy duck-typed clients with no backend)."""
        return getattr(self.library_client, 'backend', None) in (None, 'lidarr')

    @staticmethod
    def _trackseerr_duration_ms(value):
        """Normalise a Trackseerr duration (seconds or milliseconds) to ms.

        Trackseerr's library API reports seconds while Lidarr reports
        milliseconds.  Values below 10000 are unambiguous in practice (10000s
        is ~2.8 hours), so they are treated as seconds; larger values are
        already milliseconds.
        """
        if value is None or value == '':
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        if number <= 0:
            return None
        if number < 10000:
            return int(number * 1000)
        return int(number)

    @staticmethod
    def _is_enabled(config, key, default=True):
        """Feature flags default to on; only an explicit False disables them."""
        return config.get(key, default) is not False

    @staticmethod
    def _duration_seconds(value):
        """Convert a Lidarr track duration (milliseconds) into seconds."""
        if value is None or value == '':
            return None
        try:
            seconds = float(value) / 1000.0
        except (TypeError, ValueError):
            return None
        return seconds if seconds > 0 else None

    @staticmethod
    def _first_value(data, *keys):
        for key in keys:
            value = data.get(key)
            if value not in (None, ''):
                return value
        return None

    def _album_info_result(self, album_data, album_id):
        """Normalise a library album payload into the album-info response.

        Lidarr and Trackseerr share the basic field names.  The artist path is
        the one field Trackseerr may not expose; a missing path there is a
        clear failure rather than an empty/silent target path.
        """
        artist = album_data.get('artist')
        if not isinstance(artist, dict):
            artist = {}

        artist_name = (
            artist.get('artistName')
            or artist.get('name')
            or artist.get('artist_name')
            or album_data.get('artistName')
            or 'Unknown Artist'
        )
        artist_path = (
            artist.get('path')
            or artist.get('folderPath')
            or album_data.get('artistPath')
            or ''
        )
        backend = getattr(self.library_client, 'backend', None)
        if not artist_path and backend == 'trackseerr':
            return {
                'success': False,
                'error': ('Trackseerr album data has no artist path; '
                          'cannot determine the target folder'),
            }

        stats = album_data.get('statistics')
        if not isinstance(stats, dict):
            stats = {}
        track_count = stats.get('trackCount')
        if track_count is None:
            track_count = album_data.get('trackCount')
        if track_count is None:
            track_count = 0
            if backend == 'trackseerr':
                logger.warning(
                    "Trackseerr album %s has no trackCount/statistics", album_id
                )

        return {
            'success': True,
            'title': album_data.get('title', 'Unknown Album'),
            'artist': artist_name,
            'foreignAlbumId': album_data.get('foreignAlbumId'),
            'lidarrAlbumId': album_data.get('id'),
            'path': artist_path,
            'releaseDate': (album_data.get('releaseDate')
                            or album_data.get('release_date')),
            'trackCount': track_count,
        }

    def get_album_info(self, album_id):
        """
        Fetch album information from the configured library backend

        Args:
            album_id: The foreign album ID (GUID) from Lidarr/Trackseerr URL

        Returns:
            dict: Album information including title, artist, path
        """
        try:
            album_data = call_library(
                self.library_client, 'get_album_by_foreign_id', album_id
            )

            if not album_data:
                return {
                    'success': False,
                    'error': f'Album not found: {album_id}'
                }

            result = self._album_info_result(album_data, album_id)
            if not result.get('success'):
                return result

            logger.info(f"Fetched album info: {result['artist']} - {result['title']} (Path: {result['path']})")

            return result

        except LibraryOperationError as exc:
            logger.error("Library backend does not support album lookup: %s", exc)
            return {'success': False, 'error': str(exc)}

        except Exception as e:
            logger.error(f"Error fetching album info for {album_id}: {e}", exc_info=True)
            return {'success': False, 'error': str(e)}


    def get_album_tracks(self, album_id):
        """
        Fetch album tracks with their file status from the library backend
        
        Args:
            album_id: The library album ID (numeric) or foreign album ID
            
        Returns:
            dict: Track list with file status
        """
        try:
            # Fetch tracks. album_id may be the numeric library id or a
            # MusicBrainz UUID (album pages carry the MBID); the endpoint only
            # accepts an integer, so resolve a non-numeric id first.
            try:
                album_id_int = int(album_id)
            except (TypeError, ValueError):
                album_info = self.get_album_info(album_id)
                if not album_info or not album_info.get('success'):
                    return album_info
                album_id_int = album_info.get('lidarrAlbumId')
                if not album_id_int:
                    return {
                        'success': False,
                        'error': f'Album {album_id} has no numeric album id',
                    }
            tracks = call_library(self.library_client, 'get_album_tracks',
                                  album_id_int)
            
            # BLISS-9: an empty list is a valid (successful) result, e.g. an
            # album whose tracks are all unmonitored. Only a non-list response
            # is a genuine failure; exceptions are handled below.
            if tracks is None or not isinstance(tracks, list):
                return {
                    'success': False,
                    'error': f'No tracks found for album {album_id}'
                }
            if not tracks:
                logger.info(f"Album {album_id} has no tracks")
                return {
                    'success': True,
                    'tracks': [],
                    'total': 0
                }
            
            # Format track data
            track_list = []
            for track in tracks:
                track_list.append({
                    'id': track.get('id'),
                    'trackNumber': track.get('trackNumber') or track.get('track_number'),
                    'title': track.get('title'),
                    'duration': track.get('duration', 0),
                    'hasFile': track.get('hasFile', False),
                    'trackFileId': track.get('trackFileId'),
                    'mediumNumber': track.get('mediumNumber'),
                    'discNumber': track.get('discNumber'),
                    'genre': track.get('genre'),
                    'year': track.get('year') or track.get('releaseYear'),
                })
            
            logger.info(f"Fetched {len(track_list)} tracks for album {album_id}")
            
            return {
                'success': True,
                'tracks': track_list,
                'total': len(track_list)
            }
            
        except Exception as e:
            logger.error(f"Error fetching tracks for album {album_id}: {e}", exc_info=True)
            return {
                'success': False,
                'error': str(e)
            }
    
    @staticmethod
    def _duration_ok(measured, expected, primary_tol, fallback_tol, max_single_seconds):
        '''Guarded length check used after conversion.

        Primary guard: compare against Lidarr's expected track length (a tolerance plus a
        generous multiple of it), which correctly accepts long prog/metal tracks because it
        uses the real expected duration. The absolute cap is only an opt-in last-resort for
        the case where no expected duration is available.
        '''
        if measured is None:
            return True  # cannot measure -> do not reject on a failed measurement
        try:
            measured = float(measured)
        except (TypeError, ValueError):
            return True

        # Optional absolute backstop, used only when no expected length exists.
        # 0/None disables it: there is no sane universal maximum track length.
        cap = None
        try:
            cap = float(max_single_seconds) if max_single_seconds is not None else None
        except (TypeError, ValueError):
            cap = None
        if cap is not None and cap <= 0:
            cap = None

        if expected is not None:
            try:
                expected = float(expected)
            except (TypeError, ValueError):
                expected = None
        if expected is not None and expected > 0:
            tolerance = max(float(primary_tol or 0), float(fallback_tol or 0))
            if abs(measured - expected) > tolerance * expected:
                return False
            # Relative guard against the real expected length (not an absolute constant)
            return measured <= expected * 3.0

        # No expected duration: only the optional absolute cap applies.
        if cap is None:
            return True
        return measured <= cap

    def download_album(self, artist, album, tracks, target_path='',
                       should_cancel=None, retry_delay=None, on_progress=None,
                       resume_state=None, total_tracks=None, album_id=None):
        """Download every track, retrying only the failures in later rounds.

        A failed track never blocks the rest of the album: it is left pending
        and returned in ``pending_tracks`` for the next round. Job-managed
        calls run one round per worker pass so other jobs (including retries)
        are not blocked; ``should_cancel`` stops a round immediately.
        """
        try:
            logger.info(f"Downloading album: {artist} - {album} ({len(tracks)} tracks)")
            total = int(total_tracks) if isinstance(total_tracks, (int, float)) and int(total_tracks) > 0 else len(tracks)
            managed = callable(should_cancel)
            resume_state = resume_state if isinstance(resume_state, dict) else {}
            rounds_done = int(resume_state.get('rounds', 0))
            completed_before = int(resume_state.get('completed_tracks', 0))
            results = {
                'success': True,
                'cancelled': False,
                'album': album,
                'artist': artist,
                'total_tracks': total,
                'completed_tracks': completed_before,
                'successful': completed_before,
                'failed': 0,
                'rounds': rounds_done,
                'tracks': [],
                'warnings': [],
            }
            config = self.config_manager.get_config()

            # Fetch album-level release date and per-track durations from the
            # configured library backend (Lidarr or Trackseerr). The userscript
            # does not send an expected duration, so resolve one by track number
            # when the caller omits it — otherwise the length check is skipped
            # and a full-album result can pass as a single track.
            album_release_date = None
            duration_by_track = {}    # str(trackNumber) -> seconds
            duration_by_medium = {}   # (str(mediumNumber), str(trackNumber)) -> seconds
            backend = getattr(self.library_client, 'backend', None)
            if album_id:
                try:
                    # album_id may be a MusicBrainz UUID; resolve to the numeric
                    # library album id first.
                    try:
                        album_id_int = int(album_id)
                    except (TypeError, ValueError):
                        album_info = self.get_album_info(album_id)
                        album_id_int = (
                            album_info.get('lidarrAlbumId')
                            if album_info and album_info.get('success') else None
                        )
                        if not album_id_int and backend == 'trackseerr':
                            return {
                                'success': False,
                                'error': (f'Trackseerr could not resolve album '
                                          f'{album_id} to an album id'),
                                'total_tracks': len(tracks),
                                'completed_tracks': 0,
                                'tracks': [],
                            }
                    if not album_id_int:
                        if backend == 'trackseerr':
                            return {
                                'success': False,
                                'error': (f'Album {album_id} has no numeric '
                                          f'Trackseerr album id'),
                                'total_tracks': len(tracks),
                                'completed_tracks': 0,
                                'tracks': [],
                            }
                        raise ValueError(f"Album {album_id} has no numeric Lidarr id")

                    album_data = call_library(
                        self.library_client, 'get_album', album_id_int) or {}
                    if album_data:
                        album_release_date = (
                            album_data.get('releaseDate')
                            or album_data.get('release_date')
                        )
                    library_tracks = (call_library(
                        self.library_client, 'get_album_tracks',
                        album_id_int) or [])
                    for _lt in library_tracks:
                        if backend == 'trackseerr':
                            _dur_ms = self._trackseerr_duration_ms(
                                _lt.get('duration'))
                        else:
                            try:
                                _dur_ms = float(_lt.get('duration') or 0)
                            except (TypeError, ValueError):
                                _dur_ms = 0.0
                        _dur = _dur_ms / 1000.0
                        if _dur <= 0:
                            continue
                        _number = str(_lt.get('trackNumber'))
                        _medium = str(_lt.get('mediumNumber')
                                      or _lt.get('discNumber') or 1)
                        duration_by_medium[(_medium, _number)] = _dur
                        duration_by_track.setdefault(_number, _dur)
                except Exception as exc:
                    logger.debug(
                        "Could not fetch album metadata from library backend",
                        exc_info=True)
                    if backend == 'trackseerr':
                        return {
                            'success': False,
                            'error': (f'Trackseerr could not provide album '
                                      f'metadata for album {album_id}: {exc}'),
                            'total_tracks': len(tracks),
                            'completed_tracks': 0,
                            'tracks': [],
                        }

            # Trackseerr has no Lidarr statistics/album-metadata fallback: if a
            # track has no usable duration and the library did not supply one,
            # refuse instead of downloading blind.
            if backend == 'trackseerr' and album_id:
                unresolved = []
                for _track in tracks:
                    if self._duration_seconds(_track.get('duration')) is not None:
                        continue
                    _tn = str(_track.get('trackNumber')
                              or _track.get('track_number'))
                    _mn = str(_track.get('mediumNumber')
                              or _track.get('discNumber') or 1)
                    if (duration_by_track.get(_tn)
                            or duration_by_medium.get((_mn, _tn))):
                        continue
                    unresolved.append(_track)
                if unresolved:
                    titles = ', '.join(
                        str(t.get('title') or '?') for t in unresolved[:5])
                    return {
                        'success': False,
                        'error': ('Trackseerr did not provide expected durations '
                                  f'for {len(unresolved)} track(s) ({titles}); '
                                  'refusing to download without length validation'),
                        'total_tracks': len(tracks),
                        'completed_tracks': 0,
                        'tracks': [],
                    }


            pending = list(tracks)
            completed = []
            failures = {}

            def cancelled():
                return bool(managed and should_cancel())

            def progress(round_no, phase='track'):
                details = {
                    'phase': phase,
                    'artist': artist,
                    'album': album,
                    'current_track': results['completed_tracks'],
                    'total_tracks': total,
                    'completed_tracks': results['completed_tracks'],
                    'failed_tracks': len(pending),
                    'round': round_no,
                }
                try:
                    self.download_manager._set_download_progress(
                        download_index=results['completed_tracks'],
                        total_tracks=total,
                        completed_tracks=results['completed_tracks'],
                        failed_tracks=len(pending),
                        round=round_no,
                    )
                except Exception:
                    pass
                if callable(on_progress):
                    try:
                        on_progress(**details)
                    except Exception:
                        logger.debug('Album progress callback failed')

            while pending:
                if cancelled():
                    results['cancelled'] = True
                    break
                results['rounds'] += 1
                round_no = results['rounds']
                next_pending = []
                for track in pending:
                    if cancelled():
                        break
                    progress(round_no)
                    track_result = {
                        'title': track.get('title'),
                        'success': False,
                        'error': None,
                    }
                    try:
                        expected_duration = self._duration_seconds(track.get('duration'))
                        if expected_duration is None and duration_by_track:
                            # Caller (e.g. the userscript) omitted the expected
                            # duration; resolve it from Lidarr by track number so
                            # the length check actually runs.
                            _tn = track.get('trackNumber') or track.get('track_number')
                            _mn = (track.get('mediumNumber') or track.get('discNumber')
                                   or track.get('disc_number'))
                            expected_duration = (duration_by_medium.get((str(_mn), str(_tn)))
                                                or duration_by_track.get(str(_tn)))
                        download_kwargs = {
                            'artist': artist,
                            'title': track.get('title'),
                            'album': album,
                            'output_format': config.get('output_format', 'mp3'),
                            'source_priorities': config.get('source_priorities', []),
                            'expected_duration': expected_duration,
                        }
                        try:
                            download_result = self.download_manager.download_track(**download_kwargs)
                        except TypeError as exc:
                            if 'expected_duration' not in str(exc):
                                raise
                            download_kwargs.pop('expected_duration')
                            download_result = self.download_manager.download_track(**download_kwargs)

                        if download_result['success']:
                            converted_file = self.audio_converter.convert(
                                input_file=download_result['file_path'],
                                output_format=config.get('output_format', 'mp3'),
                                quality=config.get('quality', '320k'),
                            )
                            # Backstop for the length check: the source-level
                            # check can be bypassed when no expected duration is
                            # supplied or the source reports none. Measure the
                            # converted file and reject it if it does not match the
                            # expected length (or exceeds the single-track cap).
                            try:
                                _measured = self.audio_converter.get_duration(converted_file)
                            except Exception:
                                _measured = None
                            if not self._duration_ok(
                                    _measured, expected_duration,
                                    float(config.get('max_duration_deviation', 0.20) or 0.20),
                                    float(config.get('max_duration_fallback_deviation', 0.25) or 0.25),
                                    config.get('max_single_track_seconds'),
                            ):
                                try:
                                    Path(converted_file).unlink(missing_ok=True)
                                except Exception:
                                    pass
                                _shown = _measured if _measured is not None else 'unknown'
                                logger.warning(
                                    f'Rejected {artist} - {track.get("title")}: converted '
                                    f'duration {_shown}s does not match expected '
                                    f'{expected_duration}s'
                                )
                                track_result['success'] = False
                                track_result['error'] = (
                                    f'Downloaded audio for {artist} - {track.get("title")} '
                                    f'has duration {_shown}s, expected ~{expected_duration}s'
                                )
                                failures[id(track)] = track_result
                                # Record as a normal (retriable) failure so it is
                                # counted in results and rescheduled, like a
                                # download failure.
                                next_pending.append(track)
                                continue
                            if self._is_enabled(config, 'embed_metadata'):
                                thumbnail = None
                                if self._is_enabled(config, 'embed_thumbnail'):
                                    thumbnail = download_result.get('thumbnail_path')
                                self.audio_converter.add_metadata(
                                    converted_file,
                                    artist=artist,
                                    album_artist=artist,
                                    title=track.get('title'),
                                    album=album,
                                    year=self._first_value(track, 'year', 'releaseYear', 'release_year') or album_release_date,
                                    track_number=track.get('trackNumber') or track.get('track_number'),
                                    disc=self._first_value(track, 'mediumNumber', 'discNumber', 'disc_number'),
                                    genre=track.get('genre'),
                                    thumbnail_path=thumbnail,
                                )
                            exact_target = track.get('target_path') or target_path
                            if exact_target:
                                try:
                                    final_path = self.download_manager.move_to_target(
                                        source_file=converted_file,
                                        target_path=exact_target,
                                        path_mapping=config.get('lidarr_path_mapping') or None,
                                    )
                                except ValueError as exc:
                                    # A bad client/config target must not move the
                                    # file or crash the worker; record it for retry.
                                    track_result['error'] = f'Invalid target path: {exc}'
                                    failures[id(track)] = track_result
                                    next_pending.append(track)
                                    continue
                                track_result['file_path'] = final_path
                                track_result['success'] = True
                            else:
                                # No explicit target path — move completed download to
                                # the watched download directory so the library can
                                # import it. Files left in downloads/temp are
                                # invisible to the library.
                                config = self.config_manager.get_config()
                                artist_name = track.get('artist', artist)
                                safe_artist = self.download_manager._sanitize_filename(artist_name)
                                safe_album_name = self.download_manager._sanitize_filename(album)
                                track_num = track.get('trackNumber') or track.get('track_number') or 1
                                try:
                                    track_num = int(track_num)
                                except (TypeError, ValueError):
                                    track_num = 1
                                safe_title = self.download_manager._sanitize_filename(track.get('title', 'track'))
                                output_format = config.get('output_format', 'mp3')
                                download_filename = f"{track_num:02d} - {safe_title}.{output_format}"
                                download_path = f"/downloads/{safe_artist}/{safe_album_name}/{download_filename}"
                                final_path = self.download_manager.move_to_target(
                                    source_file=converted_file,
                                    target_path=download_path,
                                    path_mapping=None,
                                )
                                track_result['file_path'] = final_path
                                track_result['success'] = True
                                logger.info(
                                    "Moved completed download to watch directory: %s", final_path
                                )
                                if self._library_is_lidarr():
                                    # WORKAROUND for Lidarr's broken ManualImport: copy the
                                    # completed download to the Music library path so
                                    # rescan_album can detect it (ManualImport is broken in
                                    # Lidarr v3.1.6.5079, so rescan is the reliable import
                                    # path).
                                    # ROADMAP: remove this /media/Music copy (and the matching
                                    # job_manager.heal_import import) and go back to triggering
                                    # ManualImport once Lidarr fixes the ManualImport bug.
                                    library_path = f"/media/Music/{safe_artist}/{safe_album_name}/{download_filename}"
                                    library_target = Path(library_path)
                                    library_target.parent.mkdir(parents=True, exist_ok=True)
                                    try:
                                        shutil.copy2(str(final_path), str(library_target))
                                        logger.info(
                                            "Copied completed download to Music library: %s", library_path
                                        )
                                    except (FileNotFoundError, OSError) as e:
                                        logger.warning(
                                            "Could not copy completed download to Music library %s: %s",
                                            library_path, e
                                        )
                                else:
                                    # Trackseerr has no Lidarr watch folder or
                                    # ManualImport path. Leave the file in the
                                    # download area and report it instead of
                                    # copying it to a Lidarr-only path.
                                    warning = (
                                        "Trackseerr mode: no target path was supplied; "
                                        f"file left in {download_path} for manual import"
                                    )
                                    track_result['warning'] = warning
                                    results.setdefault('warnings', []).append(warning)
                                    logger.warning(warning)

                            results['successful'] += 1
                            results['completed_tracks'] += 1
                            completed.append(track_result)
                        else:
                            track_result['error'] = download_result.get('error')
                            track_result['attempts'] = download_result.get('attempts') or []
                            failures[id(track)] = track_result
                    except Exception as e:
                        logger.error(f"Error downloading track {track.get('title')}: {e}")
                        track_result['error'] = str(e)
                        failures[id(track)] = track_result
                    if not track_result['success']:
                        next_pending.append(track)

                pending = next_pending
                results['failed'] = len(pending)
                progress(results['rounds'],
                         'retry-round' if pending else 'complete')
                if pending and not cancelled():
                    logger.info(
                        'Album %s - %s: %s/%s tracks complete, %s left; next retry round',
                        artist, album, results['completed_tracks'], total,
                        len(pending))
                break  # one round per worker pass; the manager reschedules failures

            results['tracks'] = completed + [
                failures[id(t)] for t in pending if id(t) in failures]
            results['failed'] = len(pending)
            results['success'] = not pending and not results['cancelled']
            results['pending_tracks'] = pending
            results['resume_state'] = {
                'rounds': results['rounds'],
                'completed_tracks': results['completed_tracks'],
            }
            return results
        except Exception as e:
            logger.error(f"Error downloading album: {e}", exc_info=True)
            return {
                'success': False,
                'error': str(e),
                'total_tracks': len(tracks),
                'completed_tracks': 0,
                'tracks': [],
            }
