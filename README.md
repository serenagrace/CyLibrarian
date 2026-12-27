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
Inbox files require approval before import.

The Android client can submit photos through the private HTTPS portal. Mobile
uploads use the same portal authentication and network restrictions, preserve
the supplied contributor, and remain in the inbox until approved. A matching
archived or pending photo gains the contributor without another upload or
duplicate count. Configure any reverse proxy to accept request bodies up to
100 MiB and allow upload time.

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

**How do I manage faces?** The portal's Faces page filters existing records by
person and assignment status. You can reassign or remove a face, or rename a
person across the archive. Removing a face does not delete its photo; later
reanalysis may detect it again. The NSFW-only switch is in the header. It starts
off at each login and changes only when toggled, not from links or browser history.
The top-right Menu contains NSFW, Ingest, and Log out controls. Texts show only
Browse and Trash navigation. Media selection supports photos and videos.
Ingest progress updates do not reload the current browse page; search or navigate
to refresh the listing.

**Are duplicate imports tracked?** Ingest shows a cumulative duplicate-files
discarded count. Exact-byte duplicates share one file; their contributors,
sources, and recognized metadata remain attached. The counter survives restarts
and emptying Trash. It starts at zero on upgrade because historical cleanup
records do not reliably distinguish queued imports from other merges.

**What do average ingest times measure?** Completed photos contribute their
actual processing durations, not queue, prefetch, or buffer time. Batch timing
sums each photo's processing passes without waits for other photos. The local
uptime average excludes remote work; remote averages use measured worker
processing plus server finalization. Update desktop workers for timing reports.
Older workers still complete jobs, but untimed jobs and legacy timing records
do not contribute to averages.

**How do series work?** Create a series from an archived item and add other
items in the portal. A series can contain media files and text documents.
Mixed series appear in both library tabs while their members stay hidden.
Completing it locks page editing until it is reopened. Dissolving it
restores individual items and their original tags and collections. After a
series is created, older plugin versions cannot open the archive safely.

**Are classifications reliable?** Tags, face matches, and NSFW labels are
suggestions. Unclassified items remain visible and may contain explicit material.
Owner decisions override AI classifications.

**What should I back up?** Blobs and a PostgreSQL-aware database backup, not a
copy of a running cluster. Storage is unencrypted. Keep credentials private in
the application working directory, never Discord, Git, or shared storage.

Pause/stop retain work; successful import sources are retained for 30 days.
Changing the archive path does not move data. Review migrations and retention
before upgrades or emptying Trash.
