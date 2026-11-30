# costco-crawler

Public crawler repository for Costco deal data.

## Overview

This repository:
- Crawls the latest product and discount data
- Stores versioned snapshots under `data/versions/`
- Maintains `data/current` as a symlink to the latest version
- Publishes a content-derived `data_revision` for reliable client cache invalidation
- Blocks suspicious total/category shrinkage and Cocodalin count mismatches before commit
- Preserves changed same-week catalogs as immutable revision-suffixed snapshots
- Runs on GitHub Actions
- Dispatches private deployment after crawl completion

## Quick Start

```bash
python3 -m pip install -e ".[dev]"
python3 -m crawler.cli check
python3 -m crawler.cli crawl
python3 scripts/validate_products_schema.py
python3 scripts/verify_source_parity.py
```

## Repository Layout

```text
crawler/                  # crawler package
config/default.yaml       # crawler settings
scripts/                  # utility scripts
tests/                    # tests
data/current              # symlink to latest version
data/versions             # versioned datasets
```

## GitHub Actions

- `test.yml`: schema validation and tests on push/PR
- `crawl.yml`: scheduled crawl and dispatch to private deployment workflow
- `image_transform_smoke.yml`: manual 3-image xAI transform smoke test that only uploads review artifacts

### Monday catalog verification

The scheduled crawler checks every hour from 12:00 to 22:00 KST on Mondays.
A change in Cocodalin's product list can start a crawl while the notice is
unchanged. The saved catalog must match a fresh read of every category's
`productList` by product ID. A mismatch in `saleSummary` counts is logged as a
warning. Detected catalog drops still use the existing thresholds.

Review the next Monday run in the GitHub Actions history. For each scheduled
run with a changed product list, check whether the parity step passed and a
data commit was created. In the parity log, compare `TOTAL` for upstream and
saved product IDs and inspect any `[WARN] Cocodalin summary count drift`
entries. On November 30, the 16:00–18:00 KST runs were blocked by the processed
food count difference of three.

### Manual Force Run

If you run `crawl.yml` manually with `force=true`:
- Crawling is executed regardless of update-check result
- Private dispatch is also executed even when no data commit is created
- The catalog safety gate remains enabled

`allow_unsafe_drop=true` is a separate operator approval. Use it only after
`scripts/verify_source_parity.py` and a direct Cocodalin UI/API count check prove
that a large reduction is intentional.

## Required Secret (Public Repo)

- `PRIVATE_REPO_DISPATCH_TOKEN`
  - Personal access token that can call `repository_dispatch` on:
  - `YoungseokOh/hack-the-costco`
- `XAI_API_KEY`
  - Required only for `image_transform_smoke.yml`
  - Used to edit 3 sampled product images and upload before/after artifacts for review

## Required Setup (Private Repo)

- `.github/workflows/deploy_from_crawler.yml`
- `FIREBASE_TOKEN` secret

## Documentation

- See [docs/README.md](docs/README.md) for:
  - automation flow
  - operations runbook
  - troubleshooting
  - xAI image PoC notes

## License

MIT
