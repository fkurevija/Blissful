"""Regression tests for single-track duration validation.

Bug: Blissful selected tracks as "valid" when they were actually corrupt /
concatenated downloads -- e.g. a whole album (48:33) saved as a single
"The Sinister Awakening" track, indistinguishable from a real ~5-min track
because no expected track duration was ever compared.

Fix: the expected duration is resolved from Lidarr by (album_id, track_number)
and the converted file's real length is validated against it before the file
is accepted or moved into the library.
"""
import pytest

from extend.album_manager import AlbumManager


class Config:
    def __init__(self, cfg):
        self._cfg = cfg

    def get_config(self):
        return self._cfg


def make_client_class(album, tracks):
    """LidarrClient stand-in returning canned data, recording calls."""
    class Client:
        last = None

        def __init__(self, url, api_key):
            self.album = album
            self.tracks = tracks
            self.calls = []
            Client.last = self

        def get_album(self, album_id):
            self.calls.append(("album", album_id))
            return self.album

        def get_album_tracks(self, album_id):
            self.calls.append(("tracks", album_id))
            return self.tracks

    return Client


class Downloads:
    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.last_kwargs = None
        self.moved = []

    def download_track(self, **kwargs):
        self.last_kwargs = kwargs
        path = self.data_dir / "downloaded.mp3"
        path.write_bytes(b"fake-audio")
        return {"success": True, "file_path": str(path), "error": None}

    def move_to_target(self, *a, **k):
        self.moved.append((a, k))
        return k.get("target_path") or (a[1] if len(a) > 1 else str(self.data_dir / "moved.mp3"))

    def get_target_path(self, *a, **k):
        return None

    def _sanitize_filename(self, name):
        return name

    def _set_download_progress(self, *a, **k):
        pass


class Converter:
    def __init__(self, duration_on_disk):
        self.duration = duration_on_disk

    def convert(self, *a, **k):
        # match the real AudioConverter.convert(input_file, output_format, ...)
        return a[0] if a else k.get("input_file")

    def get_duration(self, *a, **k):
        return self.duration

    def add_metadata(self, *a, **k):
        return True


def build(tmp_path, *, album_id=None, album_tracks, lidarr_tracks,
          converter_duration=310.0, cfg_extra=None):
    downloads = Downloads(tmp_path)
    converter = Converter(converter_duration)
    Client = make_client_class({"title": "Album"}, lidarr_tracks)
    cfg = {
        "output_format": "mp3",
        "quality": "High",
        "lidarr_path_mapping": {},
        "max_duration_deviation": 0.20,
        "max_duration_fallback_deviation": 0.25,
        "max_single_track_seconds": 0,
        "embed_metadata": False,
        "source_priorities": [],
    }
    if cfg_extra:
        cfg.update(cfg_extra)
    mgr = AlbumManager(Config(cfg), Client, downloads, converter)
    return mgr, downloads, converter, Client


ALBUM_TRACK = {
    "title": "The Sinister Awakening",
    "track_number": "7",
    "disc_number": 1,
}


def test_expected_duration_resolved_from_lidarr_and_album_length_rejected(tmp_path):
    """A 48:33 full-album download must be rejected, and the expected
    duration must have come from Lidarr (track 7 = 310s)."""
    mgr, downloads, converter, Client = build(
        tmp_path,
        album_id=42,
        album_tracks=[dict(ALBUM_TRACK, path=str(tmp_path / "Album" / "07.mp3"))],
        # Lidarr says track 7 is 310s; the downloaded file is actually 2913s
        lidarr_tracks=[{"trackNumber": "7", "mediumNumber": 1, "duration": 310000}],
        converter_duration=2913.0,
    )
    result = mgr.download_album(album_id=42, artist="Dimmu Borgir", album="In Sorte Diaboli", tracks=[dict(ALBUM_TRACK, path=str(tmp_path / "Album" / "07.mp3"))])

    # The expected duration WAS resolved from Lidarr and passed to the download
    assert downloads.last_kwargs["expected_duration"] == pytest.approx(310.0)
    # The oversized file was rejected, not accepted
    assert result["successful"] == 0
    assert result["failed"] >= 1
    # And the bad converted file was deleted, not moved
    assert not (tmp_path / "downloaded.mp3").exists()
    assert downloads.moved == []


def test_valid_track_still_passes_with_resolved_duration(tmp_path):
    mgr, downloads, converter, Client = build(
        tmp_path,
        album_id=42,
        album_tracks=[dict(ALBUM_TRACK, path=str(tmp_path / "Album" / "07.mp3"))],
        lidarr_tracks=[{"trackNumber": "7", "mediumNumber": 1, "duration": 310000}],
        converter_duration=310.0,
    )
    result = mgr.download_album(album_id=42, artist="Dimmu Borgir", album="In Sorte Diaboli", tracks=[dict(ALBUM_TRACK, path=str(tmp_path / "Album" / "07.mp3"))])
    assert downloads.last_kwargs["expected_duration"] == pytest.approx(310.0)
    assert result["successful"] == 1
    assert downloads.moved  # file was moved into the library


def test_own_track_duration_wins_over_lidarr_map(tmp_path):
    """If the track already carries a duration, it is authoritative; the
    Lidarr fallback must not override it."""
    track = dict(ALBUM_TRACK, duration=310000, path=str(tmp_path / "Album" / "07.mp3"))
    mgr, downloads, converter, Client = build(
        tmp_path,
        album_id=42,
        album_tracks=[track],
        # deliberately different duration on the Lidarr side
        lidarr_tracks=[{"trackNumber": "7", "mediumNumber": 1, "duration": 999000}],
        converter_duration=310.0,
    )
    result = mgr.download_album(album_id=42, artist="Dimmu Borgir", album="In Sorte Diaboli", tracks=[track])
    assert downloads.last_kwargs["expected_duration"] == pytest.approx(310.0)
    assert result["successful"] == 1


def test_explicit_cap_rejects_unresolvable_oversized_file(tmp_path):
    """When an EXPLICIT opt-in cap is set and no expected duration can be
    resolved (no Lidarr data), a file longer than the cap is rejected. This
    is opt-in only; it is off by default."""
    mgr, downloads, converter, Client = build(
        tmp_path,
        album_id=None,  # no Lidarr resolution available
        album_tracks=[dict(ALBUM_TRACK, path=str(tmp_path / "Album" / "07.mp3"))],
        lidarr_tracks=[],
        converter_duration=2913.0,
        cfg_extra={"max_single_track_seconds": 1800},
    )
    result = mgr.download_album(album_id=None, artist="Dimmu Borgir", album="In Sorte Diaboli", tracks=[dict(ALBUM_TRACK, path=str(tmp_path / "Album" / "07.mp3"))])
    assert downloads.last_kwargs["expected_duration"] is None
    assert result["successful"] == 0
    assert result["failed"] >= 1
    assert not (tmp_path / "downloaded.mp3").exists()
    assert downloads.moved == []


def test_long_track_not_rejected_when_cap_disabled(tmp_path):
    """A legitimately long track (prog/metal, 10 min) with no Lidarr expected
    length must NOT be rejected by default -- the absolute cap is off (0)."""
    mgr, downloads, converter, Client = build(
        tmp_path,
        album_id=None,  # no Lidarr resolution available
        album_tracks=[dict(ALBUM_TRACK, path=str(tmp_path / "Album" / "07.mp3"))],
        lidarr_tracks=[],
        converter_duration=600.0,  # 10 minutes -- legitimate long track
        # no cfg_extra -> max_single_track_seconds defaults to 0 (off)
    )
    result = mgr.download_album(album_id=None, artist="Dimmu Borgir", album="In Sorte Diaboli",
                               tracks=[dict(ALBUM_TRACK, path=str(tmp_path / "Album" / "07.mp3"))])
    assert downloads.last_kwargs["expected_duration"] is None
    assert result["successful"] == 1
    assert downloads.moved
