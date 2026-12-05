# Media Import Addon

A Litloft addon that imports a URL as a `.loft` file (a reference) and provides its metadata, subtitles, and provider-aware embedded players.

## Responsibilities

- One URL → one `.loft` file (provider/url JSON)
- Metadata fetched with yt-dlp (title, channel, description, published_at, thumbnail)
- Subtitle (.vtt) download and dedup
- The official provider implementations (YouTube / Vimeo / SoundCloud)
- Injects `LoftMetadataPanel` into the `loft-metadata` slot
- Injects an **Import from URL** row into the Add menu (`folder-actions-menu`). It imports one video, with the folder the menu was opened from as the default destination. Subscriptions to channels, playlists and feeds are managed from the page's Manage view
- Owns the `loft_metadata` table

Downloading the media itself (saving the video as mp4 with yt-dlp) is the **Downloader addon**'s job.

## Architecture

The abstract API (`playerRegistry` / `LoftPlayer` / `GenericLinkCard` / `provider_registry`) is a contract that Litloft Core guarantees. Media Import is just an addon that registers the official provider implementations against that contract. A third-party addon can use the same mechanism to call `registerLoftPlayer("<provider>", <Component>)`.

## Setup

```bash
git clone https://github.com/mamepenguin/media_import.git addons/media_import
docker compose up -d --build
```

The addon is served at `/drive/{drive}/addons/media_import`.

## API

| Method | Path | Description |
|---------|------|------|
| POST | /api/addons/media_import/link | URL → `.loft` file (takes drive and folder_path) |
| GET | /api/addons/media_import/link/{file_id}/metadata | Get the loft_metadata row |
| POST | /api/addons/media_import/link/{file_id}/refresh | Queue a refetch of metadata and subtitles |
| GET | /api/addons/media_import/watch | One lane, one page at a time (`lane=regular\|feed`; `after` continues from a cursor) |

Every `/link` route requires the `X-Lit-Drive` header (the percent-encoded drive name). Without it the response is 400; a locked drive, or a file on another drive, returns 404.

## Discovery in the Video app

A subscription's `display_mode` decides which of the two shelves in the Video app's Discover face it appears on.

| Mode | Meaning | In the Video app |
|---|---|---|
| `library` (default) | Imported so it can be searched | Not shown on a shelf |
| `feed` | Possibly interesting while new | Listed newest first under "New from subscriptions" |
| `regular` | A source watched habitually | Listed under "Regular sources" |

- Existing and new subscriptions both start as `library`. Importing does not mean the viewer intends to watch.
- The shelves are exposed as page providers (`slotPageProviders` in `frontend/slots.ts`). Each page reads `/watch` 60 rows at a time with a keyset cursor (`after`) and returns, in shelf order, only the rows `restrict` allows. One call reads at most 10 times.
- A card's second line is the channel name and the publish date (`Channel name · Nov 1, 2026`). If one of them is missing only the other is shown; if both are missing the line is omitted.
- A shelf's "See all" opens that shelf's page inside the Video app.
- Changing the mode affects display only. It never re-imports, re-indexes, or moves files.
- No total count is shown, because `/watch` does not return one.

## Policy

Enable or disable per drive in `drives.json`:

```jsonc
{
  "addons": {
    "media_import": {
      "url_import": true
    }
  }
}
```

On a drive with `url_import: false`, the Add menu does not show the **Import from URL** row.

Keys that are not set are enabled (graceful degradation).

## License

[AGPL-3.0](LICENSE)
