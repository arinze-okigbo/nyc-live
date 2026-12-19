# nyc-live design brief: a live instrument for New York

Written 2026-12-19 before the UI upgrade. The research behind it, with sources and the options
we rejected, is in `docs/upgrade-log.md` under "UI upgrade, Phase 0".

## The test

A stranger opens live.arinzeokigbo.com. Within five seconds they know three things:

1. **What is happening in NYC now.** Trains, buses, bikes, alerts, weather and air in one sentence.
2. **Whether it is unusual.** Either against a real baseline, or an honest "not enough history
   yet", never a guess.
3. **Whether to trust each number.** Every number has a source, an observed time and a state
   they can read as text.

The page has to look good enough to screenshot, and be rigorous enough that an agency could put
its name on it.

## What world-class means here (and what it does not)

It is an **instrument, not a dashboard of cards**. The best live-data products agree on a few
things, whatever their genre:

* **Data is the only saturated thing on screen.** Flightradar24, Windy, the MTA live map and
  Apple's "muted" map style all desaturate the base map, so colour only ever means data.
* **Time and trust are part of the data.** USGS publishes `generated` and `updated` with every
  event and says whether a human reviewed it. NYC Open Data keeps "data updated" apart from
  "metadata updated" and publishes each dataset's declared cadence. Transit separates live times
  from scheduled ones in text as well as glyph. We do all three: observed age, fetched time and
  declared TTL on every feed.
* **Density with hierarchy** (Bloomberg): fixed places that always show the same thing, so the
  eye learns where to look. Tabular figures, so changing numbers never jiggle.
* **Detail appears with zoom** (MTA live map): lines at city scale, stations when zoomed, labels
  only when they fit.

## Decisions

| Area | Decision | Why |
|---|---|---|
| Accent | One accent: MTA-adjacent amber `#f4d35e`, used only for "live" and the current selection. | Bloomberg's amber reads as "instrument". Data colours (official MTA line colours, status colours) do the rest. |
| Focus | A separate focus ring: 2 px white ring with a dark halo, never amber. | GOV.UK reserves its focus colour for focus alone. On our dark canvas an amber focus would read as selection. |
| Status | Three states, always as text plus a glyph shape: **Live** (filled dot), **Stale** (hollow ring, with "last good hh:mm"), **Down** (cross), and a fourth, **Awaiting key** (dash), for feeds that are not configured yet. | WCAG 1.4.1: colour is never the only cue. 511NY is not "down"; it is waiting for NYSDOT approval, and saying "down" would be a lie. |
| Freshness | A feed is fresh until TTL plus a grace of one TTL (60 s to 5 min), then stale, whether or not anyone refreshed it. The dashboard keeps feeds warm itself. | Prod had six feeds hours old while labelled fresh (fixed 2026-12-19). |
| Hero | A strip under the wordmark: the NYC clock (America/New_York, minute precision with live seconds as a separate muted figure), then one sentence built only from feeds that are live or stale, then a freshness line ("20 of 21 configured feeds live · 511NY awaiting key"). | Puts the five-second answer in the first line people read. Weather and air sit in the sentence, not in a separate widget. |
| Unusual | Shown only against a real baseline. Until then, the answer panel says exactly what is missing ("needs 6 same-hour samples; has 0") and shows what changed since the dashboard started, labelled with that start time. | Never invent "normal". Changes over the window we can see are real. |
| Ledger | A Feeds tab with all 22 feeds: state, records, age, TTL, last error, source, and a sparkline of record counts and failures since the process started. It is a real `<table>`, so it is also the accessible, printable version of the page. | USWDS data-viz guidance: every chart needs a text or table twin. |
| Updates | One global **Pause updates** control. Resuming fetches now, not the paused state. The polite live region speaks at most once a minute, and only when a summary changes. | WCAG 2.2.2 (no 5-second exemption for parallel content) and 4.1.3 (do not be chatty). |
| Map | Dark, desaturated basemap. Opens framed on the five boroughs, not New Jersey. Lines and train dots at city zoom; buses, docks and cameras appear as zoom permits; clusters and grid aggregation for 311. Clicking any entity opens its detail with source, fetched time and stale-after. | Map-first, honest framing, no jank at tens of thousands of points (deck.gl binary updates). |
| URL | Shareable state: map view in the hash, tab, enabled layers and selected entity in the query. | Share and print a view, not just the home page. |
| Mobile | Thumb-first bottom sheet with three snap points, hero compressed to clock plus sentence, a 2×2 now-grid (never a sideways scroller), and 44 px targets. No horizontal overflow at 390 px. | Most first visits from a link are on a phone. |
| Type | System UI stack (no web font download), a 16 px floor for anything people read, tabular numerals for all figures, a five-step scale. | Speed on slow connections, and numbers that do not jiggle. |
| Motion | No ambient animation. Value changes show a brief tint, removed under `prefers-reduced-motion`. | Calm by default. |
| Print | A print stylesheet: hero sentence, feed ledger and alerts with timestamps and source URLs, no map chrome. | "Sane print/share": a printed page is a dated record. |
| Performance | First paint under 1 s warm, the map script deferred, layers fetched lazily, skeletons that match the final layout, SSE with polling fallback (already in place). | Old phones and slow connections. |

## Rejected

* **A web font for the brand.** About 30 to 100 KB of blocking or swapping bytes buys nothing a
  system stack lacks for an instrument. Rejected.
* **Playback or timelines** (Flightradar24, Windy). We only archive what collectors store, and
  prod's store is read-only. A timeline over data we do not hold would mean interpolating, which
  is fabrication. Deferred until the archive exists.
* **Auto-playing anything**, pulsing "live" dots or tickers. WCAG 2.2.2, and Citymapper reports
  that its animated live glyph gets misread as a wifi icon. "Live" is a word, plus a static dot.
* **A light theme by default.** Dark keeps the data dominant for a map-first instrument. Print is
  light.
* **A Bloomberg-style command language as the only way in.** It is an accelerator: `/` focuses
  search and `?` lists every shortcut. Everything also works by mouse and touch.
* **Generic KPI cards with gradients, emoji or AI filler copy.** Numbers sit in a fixed grid, with
  labels in sentence case and units always shown.
* **Red as an accent.** Red means "down" and nothing else.
