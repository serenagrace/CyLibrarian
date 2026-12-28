# CyLibrarian

Canalave is Cynthia's local archive: content-addressed storage, search, AI/OCR
analysis, tag/face review, collections, and an optional private web portal.

## Getting started

Use Cynthia 2.3+ and Python 3.11. Install PostgreSQL server binaries
(`initdb`, `pg_ctl`, `pg_isready`, `postgres`) and merge into `plugins.toml`:

```toml
plugins = ["serenagrace/CyLibrarian"]
```

CyAPI is resolved automatically. Install through Cynthia's non-root environment.
Set an absolute, writable `canalave.path` in `config.yaml`; if Cynthia runs as
root, set `canalave.postgres_user` to the trusted non-root cluster owner.
Restart to initialize the private Unix-socket PostgreSQL cluster.

Submit with `/canalave text`, `/canalave file`, or `/canalave url`.
Use `/canalave search`, `/library`, and `/ingest` for search, review, and ingest controls.
Files placed directly in the inbox require approval before import.

The Android client can submit photos through the private HTTPS portal. Mobile
uploads use the same portal authentication and network restrictions, preserve
the supplied contributor, and are queued without inbox approval. A matching
archived or pending photo gains the contributor without another upload or
duplicate count. Permanently deleting a file from Trash records its content
digest so mobile backups cannot reimport the same bytes, including from queued
archives or other devices. Verified re-encodings retain their original digests,
so deleting the shared item also suppresses those known variants. Genuinely edited
copies remain separate files. Older mobile deletions are recovered when their ingest history
still contains the digest; other past deletions cannot be reconstructed.
Manual, non-mobile imports are unaffected. A server downgrade will not enforce
the mobile deletion records. Mobile archives can contain up to 2 GiB of photos
and are accepted even while ingest is paused or stopped; processing resumes
when ingest runs. Configure the reverse proxy's `/canalave/mobile/upload`
location with `client_max_body_size 2g`, `proxy_request_buffering off`, and
`proxy_read_timeout 300s`. The app can also submit a URL using the same
ingest queue as `/canalave url`; unsupported URLs are recorded for later rather
than automatically captured.

To support verified Android CA downloads, set `canalave.portal_ca_certificate`
to the absolute path of the **public PEM CA certificate** used for the private
portal. Never point it at a private key. The private portal exposes the
certificate at `/canalave/bootstrap/ca-certificate`, protected by its existing
proxy and network checks. `/api/canalave-ca-fingerprint` exposes only its SHA-256
fingerprint; publish that route through independently trusted public HTTPS.
Configure both routes before using the app's certificate download. The app
verifies the fingerprint, but Android still requires the user to install the CA.
During rotation, publish the app supporting this flow first; then coordinate the
private certificate, fingerprint, and TLS switch. A mismatch fails closed.

## FAQ

**How are texts handled?** Text documents have a separate library tab, reader,
search, and collections. Pages can be edited in the reader, and supported story
imports retain their title, author, source, and tags.

**What does analysis need?** Ollama, Tesseract, FFmpeg, local models, and pinned
vision assets. Canon CRW decoding uses LibRaw via rawpy; SVG previews require the
native Cairo library and do not load external resources. CPU is the default. See
[setup and ingest](https://serenegrace.io/docs/cynthia/plugins/cylibrarian/).

**Can I browse from another machine?** The portal is disabled by default.
Follow the [private HTTPS portal guide](https://serenegrace.io/docs/cynthia/plugins/cylibrarian-portal/);
never expose it publicly. An optional [desktop worker](https://serenegrace.io/docs/cynthia/plugins/cylibrarian-worker/)
can share analysis work.

**How do I manage faces?** The portal's Faces page groups similar detected faces,
including unnamed people, and filters by person and assignment status. Naming
an unnamed group names its member faces. Merge groups when they represent the
same person; both groups' fingerprints can then match future photos. Historical
pending faces are reconsidered in the background. You can reassign or remove a
face, or rename a person across the archive. Removing a face does not delete its photo; later
reanalysis may detect it again. The NSFW switch is in Settings and at the
bottom of the sidebar. It starts off at each login and changes only when toggled,
not from links or browser history. Ingest and Log out are in the sidebar.
Appearance and accent colors are separate settings; the system accent
depends on what the browser exposes. Texts show only Browse and Trash navigation.
Media selection supports photos and videos.
Ingest progress updates do not reload the current browse page; search or navigate
to refresh the listing.
Media browse orders items by capture date, with items lacking one last under
No Date, even when an ingest or archive-member date exists. Date-range filters
match capture dates rather than these fallback dates.
Normal browse excludes media until analysis completes and safety is classified
or reviewed. Search, collections, and review can still expose unclassified
items. Media search matches tags, OCR, contributors, and named faces; text
search also matches document text. The first term is required. Results rank
exact matches at twice the weight of partial matches. Earlier terms receive a
strong additional weight, not just a tie-breaker.
The date rail is hidden during relevance-ranked searches.
The date handle jumps through the infinite-scrolling library; drag the handle,
not the surrounding rail. Browsers can cache previews privately, but revalidate
each preview with the server, including its access and trash state.

**Are duplicate imports tracked?** Ingest shows a cumulative duplicate-files
discarded count. Exact-byte duplicates and verified still-image re-encodings share
one library item. Perceptual fingerprints select candidates; aspect ratio, color,
and multiscale local structure must also agree. Animated and low-detail images
are not automatically perceptually merged, nor are separate pages of two series.
Checks run before new media is queued for analysis. Existing files are checked in
resumable background transactions while ingest runs. Contributors, sources,
collections, safety decisions, metadata, and original blobs remain available;
merge snapshots preserve the original records. Permanently deleting the shared
item deletes its retained variants too. The counter survives restarts
and emptying Trash. It starts at zero on upgrade because historical cleanup
records do not reliably distinguish queued imports from other merges.

Smaller inbox files can interrupt larger imports between entries. Staged file
submissions are processed by size. Analysis favors items from completed source
jobs with fewer entries; work from an unfinished archive waits behind completed
small jobs. Completed jobs leave the ingest overview after 24 hours.

**What do average ingest times measure?** Completed photos contribute their
actual processing durations, not queue, prefetch, or buffer time. Batch timing
sums each photo's processing passes without waits for other photos. The local
uptime average excludes remote work; remote averages use measured worker
processing plus server finalization. Update desktop workers for timing reports.
Older workers still complete jobs, but untimed jobs and legacy timing records
do not contribute to averages. The analysis queue ETA models the local worker
and each connected desktop worker at its measured speed, including their
reserved files and local-only work. It assumes workers remain connected at
the same speed; an unfinished file counts as a full file because its remaining
processing time is not reported. An unavailable estimate identifies a paused
ingest, unavailable resources, missing worker timing samples, or an untracked
lease awaiting expiry. Retry-delayed items are included using their next retry
time; further failures or changes in concurrency can change the estimate.

**How do series work?** Create a series from an archived item and add other
items in the portal. A series can contain media files and text documents.
Mixed series appear in both library tabs while their members stay hidden.
Completing it locks page editing until it is reopened. Dissolving it
restores individual items and their original tags and collections. After a
series is created, older plugin versions cannot open the archive safely.

**What are Archive and Favorites?** Both are protected media collections.
Archived media is hidden from the normal browse view but remains available in
Archive and other collections. The star in the individual item view adds or removes
an item from Favorites; the web grid has no favorite controls.

**What keeps browse responsive?** Capture and archive-member dates are projected
transactionally when their source records change, instead of being reconstructed
for every page. Collection membership is resolved once per request, including
series overrides, and empty tag filters skip tag lookups.
Browse transactions disable PostgreSQL JIT compilation because
its startup cost dominates these short requests; other database workloads keep
their existing settings. Returning from an unchanged item view reuses the loaded
web grid. Bulk actions retain unaffected cards and anchor the visible position.
Both clients support pulling down at the top to refresh. These changes do not
alter WireGuard, proxy, or global PostgreSQL configuration.

**How do suggested deletions work?** The local image model checks newly analyzed
media and backfills previously analyzed media. Suggestions remain in Browse
until reviewed. Keep prevents another suggestion; Archive hides the item from
ordinary browse, and Delete moves it to Trash. A trashed item's ordinary
collection membership is preserved if it is restored. Series members are exempt;
when removed from or released by dissolving a series, previously analyzed media
becomes eligible for checking again unless it was marked Keep.

**Can I roll back version 2.3?** Take a PostgreSQL-aware database backup and a
matching blob backup before upgrading. Older versions do not enforce the new
Archive and Favorites protections or the deletion-review state, and cannot
safely handle unnamed face groups. Do not point an older version at an upgraded
archive. Restore the matching pre-upgrade backups if rolling back.

**Are classifications reliable?** Tags, face matches, and NSFW labels are
suggestions. Unclassified items remain accessible outside normal browse and may contain explicit material.
Owner decisions override AI classifications.

**What should I back up?** Blobs and a PostgreSQL-aware database backup, not a
copy of a running cluster. Storage is unencrypted. Keep credentials private in
the application working directory, never Discord, Git, or shared storage.

Pause/stop retain work; successful import sources are retained for 30 days.
Changing the archive path does not move data. Review migrations and retention
before upgrades or emptying Trash.
