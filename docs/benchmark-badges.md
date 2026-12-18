# Preserving earned benchmark badges

## Before the next export

Record the Git revision used for each published round and keep it retrievable. It contains
both [the public results](../src/treg/web/media/benchmark/benchmarks.json) and the
[ranking logic](../src/treg/benchmark_pages.py) that determined the displayed places.
The raw rank in the export can differ from the place shown on the site.

Today, a returning vendor's live badge can change from first to second.
The [exporter's `carry()`](../scripts/benchmark_export.py) saves a previous result only when
the vendor disappears from that test and input. A downloaded PNG keeps the original artwork.

## Follow-ups for round-specific badges

- [ ] At publication, save an immutable snapshot of the public results for each round.
  Include the displayed place, ties, field size and award for each vendor, test and input.
  Use a stable round ID and prevent a second export from overwriting a published round.
- [ ] Add `round=<id>` to dated badge URLs and specify the input even when it is the default.
  Keep existing URLs live. An unknown round must never silently show the latest result.
- [ ] In the share dialog, default to the badge's earned month and offer **Live**.
  Keep the preview, website and README embeds, alt text and PNG consistent with the selection.
  Link dated badges to the matching results for verification.
- [ ] Test a vendor losing first place across two rounds. The dated badge should keep its
  original place and month, the live badge should change, and a missing result should retain
  its last published date.

Keep round lookup behind a shared reader. If storage moves from JSON to a database, migrate
the snapshots and verify that existing URLs still resolve to the same round and result.
