# Blissful Roadmap

## Implemented Workarounds

### Lidarr ManualImport NullReferenceException (v3.1.6.5079)

**Status:** Workaround deployed (commit `heal_import`)

**Problem:** Lidarr's `ManualImport` API returns HTTP 200 but fails internally with
`System.NullReferenceException` at `ManualImportService.Execute`. Blissful's
download flow triggers `ManualImport` after moving a completed download to the
watch directory, but the import silently fails — files land on disk but never
appear in Lidarr's library.

**Automated workaround (`heal_import` in `extend/job_manager.py`):**

After `ManualImport` returns, Blissful verifies that all album tracks have
`hasFile=True` via the Lidarr track API. If any track is missing, `heal_import`
writes missing `TrackFiles` rows directly to Lidarr's SQLite database at
`/config/lidarr/lidarr.db` (mounted read-only into the Blissful container), then
triggers `RefreshArtist` and re-verifies. If the DB write succeeds and all tracks
show `hasFile=True`, the import is considered healed.

**Required deployment:** The Lidarr config directory must be mounted into the
Blissful container:

```yaml
- /home/fkurevija/DockerData/torrenting/lidarr:/config/lidarr:ro
```

**Roadmap item:** Replace `heal_import` with Lidarr's `ManualImport` API once the
internal NRE is fixed upstream. Remove the workaround and the Lidarr config mount
at that time.

**Tracking:** GitHub issue `fkurevija/Blissful#30` — "Replace heal_import SQLite
workaround with Lidarr ManualImport API when NRE is fixed"

---

## Other Roadmap Items

None currently scheduled.
