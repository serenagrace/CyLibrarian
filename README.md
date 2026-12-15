# CyLibrarian

CyLibrarian is a Cynthia plugin for a local archive named Canalave.

## Current functionality

Owner-only Discord commands queue text and file submissions:

- `/canalave_text` stores the submitted text.
- `/canalave_file` downloads the Discord attachment into local staging and queues it.
- `/canalave_url` imports media from supported post links. Other URLs are
  recorded for later capture and are not archived.
  Original page HTML is not stored.
- `/canalave_status` shows archive, disk, job, and ingest statistics.
- `/canalave_search` searches names, submitted text, recorded URLs, and tags.
- `/library review` shows one pending item with a text excerpt or image preview.
  Use the suggested-tag buttons to keep tags, or **Add tag** to enter a new one.
  **Next** rejects remaining displayed suggestions; **Skip** leaves them pending.
  NSFW decisions remain pending until explicitly classified. Review is restricted
  to owner DMs; previews are spoiler attachments because unclassified images
  may contain explicit content.
- `/library resolve` accepts or rejects a suggested tag.
- `/library classify` records an item's NSFW decision.
- `/library tags` shows an item's tags, their sources, and analysis status.
- `/library ingest_status` shows queue counts, recent jobs, timings, and tags.
  `/library ingest_pause` and `/library ingest_stop` retain work;
  `/library ingest_resume` continues it. `/library ingest_retry` retries a
  failed inbox or supported URL job by its ID. Retried inbox files require
  approval again.
- `/library ingest_gpu_enable` manually re-enables GPU analysis after a
  fallback. `/library ingest_recover` acknowledges an interrupted ingest
  after verifying its previous model server has stopped.
- `/library faces` reviews detected faces in owner DMs. **Name or correct**
  saves a name; **Skip** leaves the face pending. Set `include_assigned: true`
  to review and correct automatic or confirmed assignments. Face previews are
  spoiler attachments. `include_nsfw: true` includes marked NSFW items.
- `/library similar` lists possible visually similar photos by item ID.
  These are suggestions, not confirmed groups, and originals are never merged.

Files and text are stored as SHA-256-addressed blobs. Queue records, source
information, tags, and metadata have separate PostgreSQL tables. A separate
background queue analyzes text, photos, and sampled video frames locally.
HEIC/HEIF photos are decoded through `pillow-heif`.
Tesseract OCR text and imported Google Photos metadata are searchable. Possible
conversation speakers are unverified model suggestions corroborated by OCR,
not verified identities. Video analysis samples up to three frames, so it can
miss content, text, faces, and explicit material. Face review currently covers
photos, not videos. Search results identify items but do not yet provide a
retrieval command. The portal supports shared collections and separate SFW and
NSFW browse views. Unclassified items appear in SFW browsing and may still
contain explicit content. The Tags page ranks tags by visible item count.

The portal and `/canalave_status` show archived file counts, including Trash,
and allocated disk space for the whole Canalave directory, including PostgreSQL,
retained sources, caches, and models. Hard links are counted once; symlinks are
not followed. Disk usage is refreshed approximately once per minute and can be
temporarily unavailable while it is calculated.

Queued and processed file counts refer to analysis; processed includes skipped
files and excludes Trash. Active ingest time counts time spent processing inbox,
submission, or analysis work since the daemon started, excluding idle time.
Concurrent work is counted once. Average analysis time uses completed analysis
samples. The analysis queue ETA is an estimate based on that average and the
current file and text analysis queue. It excludes future imports and becomes
unavailable when paused, awaiting coordination, retrying delayed work, or
without a completed sample. Streaming archives do not expose their remaining
file counts.

URL imports store each supported attachment separately with source metadata and
site tags. Some sources are marked NSFW automatically; others honor available
content labels and the submission's `nsfw` override. The uploader
is not assumed to be the artist. Original media is retained; source HTML is
not. Repeated imports of an unchanged attachment reuse the archived item.
After a successful import, link-item annotations are copied to every imported
attachment and the redundant link item is removed. Existing successful links
are migrated on startup; their original records are retained in the
`web_ingest_backups` database table. Conflicting annotations leave the link
item intact and produce a warning instead of discarding data.
Source access errors appear in `/canalave_status`; failed URL jobs can be
retried. Imports are limited to 50 attachments, 100 MiB per attachment, and
500 MiB per post. Redirects and private network destinations are refused.
Animated artworks and posts hosted on unapproved media servers are not supported.

Restricted artwork may require an authenticated session. Optionally
place `canalave-web-credentials.json` in Cynthia's application working
directory, owned by the Cynthia user and readable only by that user (`0600`).
The JSON object accepts the field named by decoding `cGl4aXZfc2Vzc2lvbg==`
from Base64, containing the `PHPSESSID` value. Ensure this file is ignored and
untracked in the application working directory. Never provide the session
through Discord or commit it to Git.
Obtain any permissions required to reproduce posted artwork.

Models assign high, medium, or low confidence to each tag. The strongest model
confidence is used; high and medium tags are searchable immediately, and only
medium tags are queued for review. OpenCV tags remain searchable but do not
enter tag review. Low-confidence model suggestions can be accepted in the
portal. These assessments are not calibrated probabilities.
Rejected tags are removed from search for that model source;
other sources are retained. For new text or photos, Canalave uses the initial
tags to find up to three related items with owner-reviewed tags. It sends their
accepted, rejected, and manually added tags and reviewed NSFW decisions to the
local model for a second analysis. These examples guide tagging preferences;
they are not rules, and do not train the model. Skipped and pending suggestions
are not feedback. Relatedness is based on exact tag matches, so examples may
not be available or relevant. The extra analysis can increase processing time.
If it fails, Canalave keeps the first result. It never lowers the initial
safety classification based on the feedback pass.

When initial model tags resemble tags already used on other visible items,
the feedback pass offers those existing tags as optional alternatives. The
model can keep its original tags or suggest new ones. Similarity is lexical,
not proof that tags have the same meaning; existing tags are not renamed.

Tags are case-insensitive, leading `#` characters are removed, and spaces
become underscores, including for manual tags. Existing tags and review
records are normalized at startup; accepted decisions win if names merge.
The `nsfw` tag is represented by the item's classification instead of a
normal tag. Existing applied `nsfw` tags are converted to classification.

Each submission accepts an `nsfw` flag. Default searches exclude items marked
NSFW by you or the model; `include_nsfw: true` includes them. Borderline
classifications enter the review queue. Until reviewed, borderline and other
unclassified items **are included** in default searches. The model can miss
explicit material, so this filter cannot guarantee that it is hidden. Owner
decisions override subsequent AI classifications. Review notifications are
best-effort; pending decisions remain in `/library review`.

Image classification combines two independently generated model results and
OpenCV MobileNet predictions. Tags supported by one model remain searchable;
model confidence and agreement are not proof of correctness. OCR and image
classifiers can miss screenshots, speakers, or other content. Face detection
and SFace embeddings are local. Automatic face assignments compare against
owner-confirmed examples; the thresholds are heuristic, not calibrated.
Review and correct automatic assignments. Image similarity uses a perceptual
hash and, when available, Google Photos capture times. It may miss bursts or
suggest unrelated images; candidate search is limited to 1,000 hashes.

Discord receives command arguments, review excerpts, and spoiler previews,
including face crops.
Do not submit tokens, passwords, or other secrets
through Discord. Canalave does not encrypt the database, originals, or backups.
Restrict filesystem access and use encrypted storage and backups where
appropriate.

## Local setup

Install PostgreSQL binaries (`initdb`, `pg_ctl`, `pg_isready`, and `postgres`) on the
host and make them available on Cynthia's `PATH`. A non-root Cynthia user must
have write access to the archive path. If Cynthia runs as root, configure
`canalave.postgres_user` as an existing non-root account with access to the
archive path. PostgreSQL runs as that account, while the Librarian worker stays
root. PostgreSQL and its socket use that account; the worker can create
root-owned archive files. The account must be trusted with the archive.
On first startup, the
daemon initializes a dedicated PostgreSQL cluster in that directory. It uses a
private Unix socket and disables TCP connections. The daemon starts the
cluster and stops it on shutdown. An existing nonempty, uninitialized data
directory is never overwritten. Existing PostgreSQL clusters without a
Canalave ownership marker are not started or stopped.

The default path is `/raidarchive/canalave`. Override it in Cynthia's
`config.yaml`:

```yaml
canalave:
  path: /raidarchive/canalave
  # Required only when Cynthia runs as root:
  # postgres_user: your-local-user
```

The path must be absolute. Set it before starting the plugin; changing it does
not move an existing archive and requires a restart. The directory contains
`postgres/`, `socket/`, `staging/`, `blobs/`, `ingest-inbox/`,
`ingest-sources/`, `vision-models/`, `ollama-models/`, and `postgres.log`. Failed or
interrupted uploads may leave staging files; do not delete them without
checking the associated jobs. PostgreSQL major-version upgrades require a
separate database migration.

Stop the cluster before changing Cynthia's runtime user. Changing runtime
identity may require adjusting archive and lock-file ownership; do not
recursively change permissions without checking existing data. The PostgreSQL
account for an existing cluster must match the account that initialized it.

Back up both the blobs and PostgreSQL using PostgreSQL-aware backup tools.
Do not copy a running PostgreSQL data directory as a database backup.
The database contains OCR, names, facial embeddings, and source metadata.

## Private web portal

The portal is a CyAPI router, not a separate web server. It is disabled by
default and requires Cynthia 2.1 or later and CyAPI 2.0 or later. CyAPI
listens on localhost; Nginx must provide LAN HTTPS and restrict access. Do not
enable this portal on a publicly reachable listener. Its LAN-only checks and
password login are not a public-service security review.

The portal browses and searches items, shows available metadata and originals,
and lets tag reviewers remove tags, confirm all pending tags, or move an item
to Trash. Trashed items and their files remain stored but hidden from browsing,
search, and review. Restore keeps their annotations and collection memberships.
Emptying Trash requires confirmation and permanently removes its visible items,
their records, and any stored blobs not shared by other items. Items are hidden
as soon as deletion is queued; the daemon continues processing after navigation
and resumes the queue after restart. Failures are retried and shown in Trash.
Items trashed after confirmation are not part of that deletion. Original Takeout
archives remain untouched, and deleted members keep import checkpoints so an
interrupted import does not immediately recreate them. Reimporting an original
archive as a new job can restore a permanently deleted image.

The portal also supports tag, safety, and face review and ingest controls.
Tag review shows an `nsfw` control for adding or removing that classification.
Marking an item NSFW hides it from review when NSFW browsing is off.
Video cards show thumbnails with a play indicator. Video playback uses cached
browser-compatible copies; original downloads remain unchanged. Playback copies
and thumbnails use extra disk space and are removed with the last referencing
item when Trash is emptied.

Image previews display automatically; originals remain available to download.
Browse has a collapsible contributor filter. Serena is selected by default;
choose several contributors or show everyone. Existing archive items are
assigned to Serena on upgrade. Identical files received from different people
retain all their contributor labels.
Marked NSFW
items are excluded unless selected; the model can
miss explicit material, including in analyzed items. Original downloads,
OCR, metadata, and face crops are sensitive. Long text and metadata are shown
as labeled excerpts; the stored originals and metadata are not truncated.
Browse orders items by date, using Google Photos capture time, then EXIF
original capture date, then the source file's modification time. File dates
may not be capture dates. Filenames, dates, and extended metadata appear only
inside each item's collapsed Metadata section, not as Browse headings.
Numbered navigation keeps the first and last pages, nearby pages, and
Previous/Next controls available for the current search and filters.
On Browse, select images on the current page to add tags, add them to an
existing collection, or move them to Trash. Selection clears when the page or
filters change. Bulk actions report items whose changes could not be confirmed;
check those items before retrying.
Google Photos and file timestamps
use UTC dates; EXIF dates use the camera's recorded date. Items without a
usable date use their ingest date and appear last.
Archived images receive EXIF dates
gradually while ingest is running. Browse, Trash, and Discord search match partial
words and common single-character typos across names, text, tags, OCR, Google
Photos and web metadata, and named people. Short search terms under four
characters match partial words but do not allow typos; typo matching is limited
to words of at most 255 characters. Approximate matches can include unrelated
items. Multiple search terms must all match. Selected tag filters remain exact.
OCR storage removes
consecutive blank lines, including from existing records on startup. The
portal also normalizes whitespace in its display.
Item details allow adding and removing tags, accepting pending or low-confidence
suggestions, and browsing exact tags with counts filtered by the current NSFW
setting. On startup, `_-_` in existing tags is normalized to `-`; matching
tags and review decisions are merged. Back up the archive before upgrading.
New tags receive the same normalization. Removing a tag rejects all of its
sources and prevents analysis from
re-adding it until it is manually added again. Draw a box on an image to add a
missed face and optionally name it. Manual face boxes do not produce embeddings,
so they cannot train automatic face matching.

The Pending images page shows archived images still waiting for analysis.
Select images on each page to move them to recoverable Trash. Images already
analyzed or busy when submitted are skipped. The NSFW toggle shows only
known NSFW items when enabled; unclassified images may still be explicit.

While Cynthia is stopped, run the following from **Cynthia's application
working directory** with its Python environment. Enter a new password at the
prompts; do not put it in a command argument or Discord:

```bash
printf '\n/canalave-portal-auth.json\n/canalave-portal-proxy.conf\n' >> .git/info/exclude
python -m cylibrarian.portal_auth
```

This creates `canalave-portal-auth.json` and `canalave-portal-proxy.conf` with
mode 0600. Both contain secrets, must remain in that working directory, and
must never be committed or copied to shared storage. Existing files are never
overwritten. In a Git working tree, setup refuses to create either file unless
both names are ignored and untracked; the first command adds local Git
exclusions without changing tracked files. The Nginx configuration reader needs access to the proxy include;
do not make either file world-readable. Back up these files securely if needed.
Changing credentials requires updating both files and restarting Cynthia and
reloading Nginx during an explicitly scheduled maintenance window.

Configure an HTTPS origin and explicit private networks in `config.yaml`. Use
the actual trusted LAN subnets, not the examples below:

```yaml
canalave:
  portal_enabled: true
  portal_origin: https://canalave.home.arpa
  portal_networks: ["192.168.10.0/24"]
```

Only IPv4 RFC 1918, IPv6 ULA, or loopback subnets are accepted. The configured
origin must match the browser URL, including any non-default port. Use a
certificate trusted by your devices for that hostname. Failed or missing
credentials and invalid network settings prevent portal route registration.
Sessions are lost when CyAPI restarts.

For temporary testing only, `canalave.portal_password_bypass: true` disables
the password prompt. Anyone on an allowed LAN can then access and control the
archive. HTTPS, the proxy credential, private network checks, sessions, and
origin checks remain required. The bypass defaults to false; remove it and
restart Cynthia after testing.

For an existing Nginx host, adapt this example **without applying it until its
addresses, TLS files, firewall rules, and other virtual hosts are checked**:

```nginx
server {
    listen LAN_PRIVATE_IP:443 ssl;
    server_name canalave.home.arpa;
    ssl_certificate /path/to/lan-certificate.pem;
    ssl_certificate_key /path/to/lan-private-key.pem;

    # Only needed when remote workers are enabled.
    location ^~ /canalave/worker/ {
        allow 192.168.10.0/24;
        deny all;
        access_log off;
        client_max_body_size 3m;
        include /path/to/cynthia-working-directory/canalave-portal-proxy.conf;
        proxy_set_header Host $http_host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header Authorization $http_authorization;
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 180s;
        proxy_pass http://127.0.0.1:8000;
    }

    location ^~ /canalave/ {
        allow 192.168.10.0/24;
        deny all;
        access_log off;
        client_max_body_size 16k;
        include /path/to/cynthia-working-directory/canalave-portal-proxy.conf;
        proxy_set_header Host $http_host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_buffering off;
        proxy_cache off;
        proxy_pass http://127.0.0.1:8000;
    }
}
```

Use the configured CyAPI port. The proxy must replace, not append or trust,
client-provided forwarding headers; review any Nginx real-IP configuration.
Only the private location may include the portal proxy credential. Explicitly
deny `/canalave` and `/canalave/` on every public virtual host, including
catch-all proxy routes. Restrict the private listener with host/network
firewalls; verify IPv6, VPNs, UPnP, and router rules as well as IPv4 forwarding.
For example, public Nginx can listen on internal port 1443 with external 443
forwarded to it, while the separate private LAN listener uses port 443. Do not
forward the private port. No example configuration is installed automatically.

## Desktop analysis worker

The optional worker sends archive image previews, full-resolution images for
OCR, and video contact sheets to the desktop over the private HTTPS portal.
The desktop runs both configured image models, OpenCV face/classification
analysis, and Tesseract OCR. Videos remain on Canalave. Local analysis continues
in parallel. Canalave prepares video contact sheets; OpenCV and Tesseract run
on the desktop CPU. The worker is disabled by default; it requires the portal's
private-network and HTTPS configuration above.

While Cynthia is stopped, add `/canalave-worker-token` to the application
working directory's local Git exclusions, then run:

```bash
python -m cylibrarian.remote_auth
```

The command creates a new 0600 credential file without displaying the token.
Keep it in the application working directory and transfer a copy securely to
the desktop worker's working directory. Never commit it, put it in shared
storage or command arguments, or copy it to documentation or logs. Restrict
the desktop copy to the worker's Windows account using NTFS permissions.
Delete and regenerate the credential during maintenance to revoke all workers.
Restart Cynthia afterward to load the new credential.

Set `canalave.remote_worker_enabled: true` in Cynthia's config. The private
Nginx host also needs a more specific worker location with the same allow/deny,
proxy credential, forwarding, and no-cache settings as `/canalave/`, as shown
above. Keep the portal's 16k limit.
Do not expose either location publicly. Check the proxy configuration and
reload it and restart Cynthia only during an authorized maintenance window.

### Install on Windows

1. Install the [Python install manager](https://www.python.org/downloads/),
   [Git for Windows](https://git-scm.com/download/win),
   [Ollama](https://ollama.com/download/windows), and
   [Tesseract for Windows](https://github.com/UB-Mannheim/tesseract/wiki).
   Install an NVIDIA GPU driver for GPU analysis. Open PowerShell and install
   and verify Python 3.11:

   ```powershell
   py install 3.11
   py -3.11 --version
   ```

   If `py install` invokes the older Python launcher instead, use
   `pymanager install 3.11` and `pymanager exec -V:3.11` in place of
   `py -3.11` below. For a VRAM target, ensure `nvidia-smi` is on `PATH`.
   Tesseract must also be on `PATH` in the same PowerShell session that starts
   the worker. For the default installation directory:

   ```powershell
   $env:Path = "C:\Program Files\Tesseract-OCR;$env:Path"
   tesseract --version
   ```

   If installed elsewhere, substitute its directory. This changes only the
   current session; add the directory to the Windows user `PATH` for future
   sessions, or repeat the assignment in each new session.
2. Clone this repository onto a local NTFS drive. Check out the exact
   CyLibrarian commit or release installed on Cynthia before continuing:

   ```powershell
   git clone https://github.com/serenagrace/CyLibrarian.git
   cd CyLibrarian
   git checkout --detach "COMMIT_OR_RELEASE_TAG"
   ```

   Replace `COMMIT_OR_RELEASE_TAG` with the installed version's commit or tag.
3. Start Ollama and install the two vision models configured on Canalave. For
   the default model names:

   ```powershell
   ollama pull qwen2.5vl:7b
   ollama pull gemma3:4b
   ```

   Use the configured model names and matching model versions if they differ.
4. Create the Python environment and download checksum-verified vision assets:

   ```powershell
   py -3.11 -m venv env
   .\env\Scripts\python -m pip install aiohttp pillow pillow-heif opencv-python-headless numpy
   .\env\Scripts\python bin\setup_vision_models.py .\vision-models
   ```

5. Copy the credential and, for a private CA or self-signed certificate, the
   public CA certificate or self-signed server certificate from Cynthia. Never
   copy the TLS private key. Use authenticated SSH on the private network and
   replace `USER`, `CYNTHIA_HOST`, and both remote paths below with the actual
   SSH account, host, and paths. `CYNTHIA_HOST` is the SSH host and need not be
   the portal hostname. The examples assume the credential file does not yet
   exist; do not overwrite an existing credential unintentionally.

   First create the local file and restrict its NTFS permissions to the current
   Windows account. Inspect the reported ACL before transferring the token:

   ```powershell
   if (Test-Path .\canalave-worker-token) { throw "Token file already exists." }
   New-Item -ItemType File -Path .\canalave-worker-token -ErrorAction Stop | Out-Null
   icacls .\canalave-worker-token /inheritance:r /grant:r "$($env:USERDOMAIN)\$($env:USERNAME):(F)"
   if ($LASTEXITCODE -ne 0) { throw "Could not restrict token file permissions." }
   icacls .\canalave-worker-token
   ```

   On Cynthia the token may be root-owned and unreadable by the SSH account.
   The following streams its bytes over SSH using pre-authorized passwordless
   `sudo`; it does not print the token. If that access is unavailable, arrange
   another authorized private transfer rather than weakening file permissions.
   `cmd.exe` performs the redirection so Windows PowerShell does not rewrite
   the token as UTF-16:

   ```powershell
   cmd.exe /c "ssh USER@CYNTHIA_HOST sudo -n cat /path/to/cynthia-working-directory/canalave-worker-token > canalave-worker-token"
   if ($LASTEXITCODE -ne 0) { throw "Token transfer failed; do not use the incomplete file." }
   $token = [IO.File]::ReadAllText((Resolve-Path .\canalave-worker-token).Path, [Text.Encoding]::ASCII).Trim()
   if ($token -cnotmatch '^[0-9a-f]{64}$') { Remove-Variable token; throw "Invalid token file." }
   Remove-Variable token
   ```

   Copy the **public** certificate without replacing an existing file:

   ```powershell
   if (Test-Path .\canalave-tls-cert.pem) { throw "Certificate file already exists." }
   scp USER@CYNTHIA_HOST:/path/to/public-certificate.pem .\canalave-tls-cert.pem
   if ($LASTEXITCODE -ne 0) { throw "Certificate transfer failed." }
   Get-FileHash .\canalave-tls-cert.pem -Algorithm SHA256
   ```

   Compare the hash with `sha256sum /path/to/public-certificate.pem` on
   Cynthia using an independently trusted connection. Keep both files out of
   shared storage; the token file is gitignored. Do not share token contents.
6. Use the actual private portal HTTPS origin. Its hostname **or IP address**
   must match a subject alternative name in the certificate; the SSH hostname
   and example hostnames are not necessarily valid portal addresses. On Cynthia,
   `openssl x509 -in /path/to/server-certificate.pem -noout -ext subjectAltName`
   displays the server certificate names. This may differ from the CA certificate
   passed to `--ca-file`. Replace `PORTAL_HOST_OR_IP` below with a matching address:

   ```powershell
   .\env\Scripts\python -m cylibrarian.remote_client --url https://PORTAL_HOST_OR_IP --ca-file .\canalave-tls-cert.pem --token-file .\canalave-worker-token --vision-models .\vision-models --threads 4 --gpu-memory-gib 8
   ```

   Leave PowerShell open while the worker is running. Stop it with Ctrl+C.
   The portal's ingest status shows connected workers. If Tesseract was added
   to `PATH` after starting the worker, stop and restart it in that session.
   OpenCV's `Targets are not supported by the new graph engine for now` is a
   backend warning about target selection, not an analysis failure by itself.
   The OpenCV classifiers and OCR are CPU-only; the warning does not describe
   Ollama's GPU use. In an interactive terminal, the worker displays a live
   status screen instead of logging each completed item. It shows batch size,
   progress, and whether both models are loaded and fully on the GPU. Model
   residency comes from Ollama and can change over time. Outside an interactive
   terminal, it prints startup and distinct warnings without a live screen.
   The interactive screen suppresses OpenCV warning-level console messages
   when the installed OpenCV exposes its logging API; analysis failures still
   appear in the status.

The HTTPS certificate must validate for the configured portal hostname. For a
private CA, provide its certificate with `--ca-file PATH`; verification cannot be
disabled. Omit `--ca-file` only when the certificate is already trusted by the
Windows Python runtime. The worker connects only to a local Ollama server, uses
the model names configured on Canalave, and requests GPU inference. Install the
same model versions on both machines. `--threads` sets the CPU thread count for
Ollama, OpenCV, and Tesseract (1-256; default 4). This is not a CPU affinity or
hard core limit.

Optionally add `--gpu-memory-gib 8` to target 8 GiB of VRAM for this worker.
This requires exactly one NVIDIA GPU and `nvidia-smi` on `PATH`. The worker
starts its own local Ollama process using the usual model directory, or the
directory specified by `OLLAMA_MODELS`. It stops that process on exit and does
not restart the existing Ollama server. The target uses Ollama's VRAM reserve;
it is **not a hard cap** and actual usage may temporarily exceed it. Other
GPU applications, including an existing Ollama server, use VRAM independently.
Without this option, the worker uses the existing local Ollama server and does
not set a VRAM budget. Change the budget by restarting the worker with a new
value. The private server permits both configured models to remain loaded.
Ollama decides whether they fit based on available VRAM and unloads idle models
when necessary; residency is not guaranteed. An existing Ollama server manages
its own model limits and memory.

Add `--batch-size 32` to group model passes and fetch the next batch during
analysis. The default is 1; valid values are 1-1024. Batches require a Canalave
server that supports remote batching. The server reserves work fairly between
connected workers and local analysis, so batches can be smaller than requested.
The worker holds at most two batches and releases unfinished leases on exit
when possible; interrupted or disconnected leases eventually expire.

`--prefetch-memory-gib 8` sets the default 8 GiB limit for cached original image
bytes and encoded previews across both batches (minimum 0.25 GiB). This is not
a process RAM limit: decoding, inference, networking, and runtime overhead use
additional memory. No prefetched archive content is written to disk. Start with
32 files and measure throughput and memory before increasing the batch size.
The default `qwen2.5vl:7b` and `gemma3:4b` model files total about 9.4 GB;
roughly 12-14 GiB of available VRAM is a starting estimate for both with
inference overhead, not a guarantee. A 10 GiB budget may force model eviction
or CPU offload. Quantization, context size, Ollama version, and other GPU
applications affect actual use.

Status shows workers seen within the last 45 seconds. Work is leased for five
minutes and renewed while processing; a disconnected worker's unfinished job
becomes available again after its lease expires. Original images larger than
128 MiB remain on Canalave for local processing. Active ingest time includes
remote work, including a disconnected worker's lease until expiry.
Discord and portal status show the remote total and each connected worker's
completed file count and average elapsed time, from lease assignment through
completion. Failed or released jobs are excluded. The worker prints its session
ID at startup; status uses its first eight characters. These statistics reset
when Cynthia restarts or the worker starts a new session. Recently disconnected
sessions retain their counts for reconnection, up to 128 sessions; remote totals
cover the whole Cynthia uptime.
Pausing ingest stops new remote jobs and cancels existing leases at the next
worker heartbeat. The database lease columns are additive; rolling back to an
older plugin leaves them unused. After restarting the new plugin, unfinished
leases expire before those files can be reassigned.

## Inbox and retention

Place image files, videos, or Google Takeout `.tgz` / `.tar.gz` archives in
`ingest-inbox/`. After one minute without size, inode, or modification-time
changes, files appear in the portal's Ingest section awaiting approval. Choose
the contributor, defaulting to Serena, and approve each file. Discord
submissions accept an optional contributor argument and default to Serena.
Already-processing jobs resume after restart; previously queued inbox files
require approval. Changing a file invalidates its approval and requires a new
approval. The scanner checks for open handles when `fuser` is available.
These checks cannot reliably detect every stalled or inaccessible writer;
copy into a different directory first, then move the finished file into the
inbox. Archives stream into stored blobs without extracting member paths.
Non-regular members fail the import.

Older plugin versions do not enforce inbox approval. Before rolling back, pause
ingest and move unapproved inbox files to a separate staging directory; otherwise
the older version may import them automatically. Older versions do not preserve
contributor labels during duplicate merges. Back up the database before rollback
and do not process imports with the older version if those labels must be retained.

Successfully imported sources move to `ingest-sources/`. They are deleted
automatically after 30 days from successful import or last modification,
whichever is later, if identity and checksum still match. Failed or changed
sources are retained. The deletion check is best effort, not a substitute for
backups. Inbox JSON files are retained internally but are not shown as archive
items in Browse, search, or review. They have internal ingestion records rather
than archive items. Existing inbox JSON items migrate automatically on startup.
Metadata sidecars are retained as blobs; unambiguous exact same-directory
sidecar-filename or title matches are attached to photos,
including across archives.
Ambiguous or renamed sidecars may remain unmatched.

Exact-byte duplicate files share one archive item, including across Takeout
archives, uploads, and supported URL imports. Sources, metadata, tags, and
collection membership are retained. Startup also merges existing duplicates;
NSFW classifications and explicit tag rejections take precedence when they
conflict. Cleanup snapshots are stored in `item_cleanup_backups`; restoring them
requires manual database recovery. Original blobs are not deleted.

Pause and stop take effect between archive members or model calls, not
immediately. Both states persist across restart and require explicit resume.
Completed archive members remain checkpointed; resuming a gzip archive must
decompress earlier members again. Failed unchanged jobs need an explicit retry.

## Local AI setup

Install Ollama, Tesseract, and FFmpeg (`ffmpeg` and `ffprobe`) on the host.
Install checksum-pinned OpenCV models and licenses from the repository:

```bash
env/bin/python bin/setup_vision_models.py /raidarchive/canalave/vision-models
```

The daemon starts its own low-priority Ollama server using the private
`ollama-models/` directory, with cloud and GPU use disabled by default. It
requests CPU-only inference, two threads by default, and one loaded model at a
time. Image and video analysis uses configurable batches of up to 64 items by
default: each model processes the batch before the next model loads. Partial
model results are checkpointed so interrupted batches can resume; models unload
after each batch.
Feedback passes are grouped similarly. Actual throughput depends on the models
and hardware. The status shows active ingest time per completed analysis since
startup, including current work; this measures throughput rather than individual
model latency and excludes idle time. Set `canalave.analysis_gpu: true` and restart
to allow Ollama to use NVIDIA GPU acceleration. Canalave reserves 4096 MiB by
default unless managed OBS is closed and CV is paused. Analysis uses the idle CPU
thread limit only when those states are confirmed; otherwise it uses the normal
limit. Changes apply to the
next model request and image-analysis or OCR operation. If free VRAM falls below
the configured reserve while OBS or CV is active, analysis switches to CPU and
warns. Owners can switch modes with `/library ingest_mode`; an interrupted
analysis will retry. GPU out-of-memory
errors or unavailable VRAM readings produce a warning and retry without an
automatic CPU switch. If workload state is unknown, the reserve remains in
place. The reserve and monitoring reduce contention but cannot guarantee
uninterrupted CV or streaming. OpenCV and Tesseract remain CPU-only.

Set `canalave.coordinate_llm_ingest: true` only with a compatible CyLLM
installation. Canalave waits for CyLLM to disable and unload its model before
ingest and analysis. If coordination fails, Canalave waits and sends a
warning. CyLLM resumes after queued work finishes and Canalave unloads its
model. After an interrupted ingest, check that the previous Canalave Ollama
server has stopped before confirming `/library ingest_recover`; until then,
ingest and CyLLM remain disabled.
Provision the models in that same directory before use. For example, with an
unused loopback port, start a temporary provisioning server:

```bash
OLLAMA_MODELS=/raidarchive/canalave/ollama-models OLLAMA_HOST=127.0.0.1:11435 \
  OLLAMA_NO_CLOUD=1 CUDA_VISIBLE_DEVICES=-1 ROCR_VISIBLE_DEVICES=-1 \
  HIP_VISIBLE_DEVICES=-1 OLLAMA_VULKAN=0 ollama serve
```

In another terminal, pull the defaults, then stop the temporary server:

```bash
OLLAMA_HOST=127.0.0.1:11435 ollama pull llama3.2:3b
OLLAMA_HOST=127.0.0.1:11435 ollama pull qwen2.5vl:7b
OLLAMA_HOST=127.0.0.1:11435 ollama pull gemma3:4b
```

Pulling models and installing vision assets requires network access. Analysis
uses only local assets. Choose different local models in `config.yaml`:

```yaml
canalave:
  path: /raidarchive/canalave
  text_model: llama3.2:3b
  image_model: qwen2.5vl:7b
  second_image_model: gemma3:4b
  analysis_threads: 2
  analysis_idle_threads: 4
  analysis_batch_size: 64
  gpu_reserve_mib: 4096
```

Thread limits must be 1-8, batch size 1-256, and the GPU reserve a non-negative
number of MiB. A zero reserve removes the VRAM protection. Both photo models
must support images. Restart Cynthia after changing these settings.
Missing or unavailable models leave analysis queued and retry every five
minutes; ingest continues independently. Previously archived text and files
are queued for analysis on startup. A new search or review may take time while
analysis runs. Model output may be incomplete, incorrect, or refused.

## Development

```bash
python3.11 -m venv env
source env/bin/activate
python -m pip install "cynthia @ git+https://github.com/serenagrace/cynthia.git@v2.1.0"
python -m pip install "cyapi @ git+https://github.com/serenagrace/cyapi.git@v2.0.0"
python -m pip install -e ".[dev]"
pre-commit install --install-hooks
bin/black.sh
python -m cynthia.plugin_conformance .
python -m pytest -m "not discord_live" -q
```

The database integration test starts a temporary local PostgreSQL cluster and
skips when server binaries are unavailable. It never uses the configured
archive. CI tests against a published Cynthia release selected by the
`CYNTHIA_RELEASE_TAG` repository variable.
