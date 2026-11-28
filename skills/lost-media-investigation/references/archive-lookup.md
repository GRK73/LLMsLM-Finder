# Archive lookup

- For a known URL, query `archive.wayback_index` and `archive.commoncrawl_index`. Historical Common Crawl searches can specify up to three crawl IDs from the relevant period. Preserve actual query coverage.
- Use `archive.wayback_fetch` or `archive.commoncrawl_fetch` with the capture ID returned by the corresponding index. Record changes in the Wayback capture time, metadata-only HTML, WARC revisit records with missing payloads, and partial responses.
- For a public video ID, call `specialist.youtube_lookup`. Treat its reported links and content flags as leads. Check the exact capture and actual payload before describing the availability of the requested media.
- For an Internet Archive item, use `archive.ia_search` and `archive.ia_metadata` to find the identifier and exact filename. Use `archive.ia_download` within a case enabled for public downloads. Keep supplier checksums and the local SHA-256 in the evidence.
- Report `media_candidate` as bytes that resemble a media container. A validated container and full playback are further checks. The current native analysis tools accept explicitly imported local files. Collected archive media requires an isolated worker for native inspection.
