"""Identity of the interrupted-ingest owner notice."""

NOTICE_KIND = "cylibrarian.ingest_recovery"
NOTICE_TITLE = "Canalave ingest"
NOTICE_DESCRIPTION = (
    "Canalave found an interrupted ingest. Check that its previous "
    "model server has stopped, then use `/ingest recover` with "
    "`server_cleared` set to true."
)
NOTICE_FOOTER = "Canalave recovery "
