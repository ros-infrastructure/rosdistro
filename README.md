rosdistro
=========

Tools to work with catkinized rosdistro files.

## Pluggable Source-Tree Resource Scanners

The resources that `rosdistro` scans for inside source repository trees are defined as pluggable extension points registered under the `rosdistro.resource_scanners` Python entry-point group. Built-in scanners ship as five cohesive classes:

- `package_docs` (`PackageDocResourceScanner`): package-level `CHANGELOG.rst` and `README.md` (with `ExactPackageFileScanner` fallback for arbitrary configured package-relative filenames).
- `interfaces` (`InterfaceResourceScanner`): `msg_files`, `srv_files`, `action_files`, `msg_definitions`, `srv_definitions`, and `action_definitions`.
- `launch` (`LaunchResourceScanner`): `launch_files` and statically parsed `launch_summaries`.
- `plugins` (`PluginResourceScanner`): `plugin_definitions` from both `package.xml` `<export>/*[@plugin]` and ROS 2 `ament_cmake` `CMakeLists.txt` exports.
- `repo_docs` (`RepoDocResourceScanner`): repository-root `readme` (`readme_filename`) and `contributing` (`contributing_filename`) metadata.

### Adding a Custom Resource Scanner Extension

Third-party packages can contribute new package-scope or repository-scope resources by subclassing `SourceResourceScanner` (or the reusable `PatternPackageResourceScanner` / `ExactPackageFileScanner` helpers), declaring one or more `ResourceSpec` entries, and registering the class in `entry_points`:

```python
from rosdistro.resource_scanners import (
    PatternGroup,
    PatternPackageResourceScanner,
    ResourceSpec,
)

class UrdfResourceScanner(PatternPackageResourceScanner):
    name = 'urdf'
    resources = (
        ResourceSpec(name='urdf_files', scope='package', value_kind='path_list'),
        ResourceSpec(name='urdf_definitions', scope='package', value_kind='path_map'),
    )
    pattern_groups = (
        PatternGroup(
            matcher=lambda p: p.endswith(('.urdf', '.xacro')),
            list_resource='urdf_files',
            content_resource='urdf_definitions',
            file_label='URDF file',
        ),
    )
```

```python
# In your package's setup.py (or [project.entry-points."rosdistro.resource_scanners"] in pyproject.toml)
entry_points={
    'rosdistro.resource_scanners': [
        'urdf = my_package.urdf_scanner:UrdfResourceScanner',
    ],
}
```

Installed extensions default to `in_extended=True` so their resources are enabled automatically under `--extended` / `CacheConfig.extended()`, and participate automatically in batched GraphQL prefetching, POSIX path normalization, cache completeness checks, `apply_config` invalidation, and Format 3 JSON serialization. Set `in_extended=False` on a `ResourceSpec` to make a resource opt-in via a custom cache config YAML.

## Merging Local and Remote Caches

When building a warm cache (`--preclean` not set), `rosdistro_build_cache` loads both the local cache file (if present) and the remote cache referenced by the index (`extended_distribution_cache`, falling back to `distribution_cache`), and merges them against the target `distribution.yaml` so upstream hosts are only queried for items out of date in **both** caches:

- **Release resources**: Validated and merged per package and per resource (preserving truncation metadata), reusing entries from whichever cache matches the target release version, URL, and tag.
- **Source repositories**: Both local and remote candidates are evaluated together; TTL-fresh entries skip ref checks in favor of the most recent timestamp, and expired entries run a single batched GraphQL / `git ls-remote` check and reuse whichever cache matches the upstream commit hash without re-crawling.
- **Rosdep enrichment**: Apt suite and per-package PyPI metadata are reused from whichever cache holds fresh entries for the configured mirrors (even when CI uses resolved `rosdep-base-url` URLs and local runs use relative `rosdep/*.yaml` paths).
- **Control flags**: Use `--ignore-local` to pull only the remote cache, `--ignore-remote` for local-only/offline builds, `--preclean` to rebuild from scratch, or `--cache-only` (alias `--no-crawl`) to load and merge the most up-to-date local/remote cached content without performing any upstream queries (no `distribution.yaml`, release manifest, source repository, `git ls-remote`/GraphQL, or rosdep fetches — intended for downstream consumers of prebuilt caches such as `rosindex` or MCP servers).

## Parallel Queries & Rate Limiting

`rosdistro_build_cache` runs release package fetches, source repository queries, and warm-cache `git ls-remote` ref validation concurrently across a thread pool (default `4` workers) while coordinating per-host pacing and rate-limit backoff across all worker threads:

- **Worker count**: Set `-j N` / `--jobs N` (or `ROSDISTRO_SOURCE_WORKERS=N`; use `-j 1` for sequential execution).
- **Per-host pacing & concurrency**: Remote hosts are paced independently (`api.github.com`, `raw.githubusercontent.com`, `gitlab.com`, and `git` operations each have their own bucket; local/loopback targets are unthrottled). Override via `ROSDISTRO_HOST_MIN_INTERVAL` (seconds) and `ROSDISTRO_MAX_CONCURRENT_PER_HOST`.
- **Coordinated backoff**: HTTP `429`/`403` rate-limit headers (`Retry-After`, `X-RateLimit-Remaining`/`X-RateLimit-Reset`, `RateLimit-Remaining`/`RateLimit-Reset`) and `git` HTTP 429 responses trigger shared host backoff with adaptive AIMD pacing and bounded retries (`ROSDISTRO_RETRY_MAX`, default `30` seconds). Long rate-limit windows fail fast so fallback providers (e.g. `git`) can run without poisoning `failed_source_repos`.
- **Batched GitHub GraphQL queries**: When `GITHUB_TOKEN` is set, both warm-cache source ref validation and uncached GitHub release tag/resource fetches are batched through GitHub's GraphQL API (default `50` repos / `50` blobs per query, override via `ROSDISTRO_GITHUB_GRAPHQL_BATCH_SIZE` / `ROSDISTRO_GITHUB_BLOB_BATCH_SIZE`; disable with `ROSDISTRO_GITHUB_GRAPHQL=0`), falling back cleanly to parallel `git ls-remote` and `raw.githubusercontent.com` for non-GitHub hosts, ambiguous/missing refs, or errors.
- **Gzip compression & unchanged-file skipping**: Compressed `.gz` cache outputs use `pigz -11` (Zopfli) automatically when `pigz` is available on `PATH` (on by default; pass `--no-pigz` or `ROSDISTRO_USE_PIGZ=0` for stdlib `gzip`, or `--pigz-level 1-11` / `ROSDISTRO_PIGZ_LEVEL`), and skip re-compressing/rewriting any output file whose on-disk content is already byte-identical (crawled runs always refresh Format 3 `generated_at` even when entries are skipped due to recency, while `--cache-only`/`--no-crawl` runs preserve `generated_at` and skip recompression when unchanged).

## Profiling Cache Builds

`rosdistro_build_cache` includes optional OpenTelemetry-backed profiling and tracing to break down where time is spent across phases, distributions, resource types, fetch mechanisms (including cache hits and `local_neighbor` reuse), provider sub-resources, and underlying I/O operations (`http:get`, `http:rate_limit_sleep`, `git:*`, `tar:extract`, `sanitize:*`, `yaml:*`, `gzip:*`).

### Installation

Profiling dependencies are optional so normal `rosdistro` usage stays lightweight. Install the `profile` extra to enable profiling:

```bash
pip install 'rosdistro[profile]'
# or, in an editable checkout:
pip install -e '.[profile]'
```

### Running `rosdistro_build_cache` with Profiling

Print a timing summary table at the end of a cache build:

```bash
rosdistro_build_cache index-v4.yaml rolling --extended --profile
```

Write all profiling artifacts (`profile-summary.txt`, `profile-stacks.folded`, and `profile-trace.json`) into a directory:

```bash
rosdistro_build_cache index-v4.yaml rolling --extended --profile-dir ./profile_out
```

You can also request individual output files or enable profiling via environment variables (useful in CI / GitHub Actions):

| Flag / Environment Variable | Description |
|---|---|
| `--profile` / `ROSDISTRO_PROFILE=1` | Enable profiling and print the timing summary tables to stdout |
| `--profile-dir DIR` / `ROSDISTRO_PROFILE_DIR=DIR` | Write `profile-summary.txt`, `profile-stacks.folded`, and `profile-trace.json` into `DIR` (implies `--profile`) |
| `--profile-folded PATH` | Write Brendan Gregg folded stacks to `PATH` (implies `--profile`) |
| `--profile-json PATH` | Write Chrome Trace Event JSON + structured `rosdistroProfile` summary to `PATH` (implies `--profile`) |

Profiling summaries and artifacts are written in a `finally` block, so partial results are still captured if a build exits with an error.

### Viewing Flame Graphs and Traces

- **Interactive flame graph ([Speedscope](https://www.speedscope.app/))**: Open either `profile-stacks.folded` (aggregated Left Heavy / Sandwich views) or `profile-trace.json` (adds chronological Time Order view).
- **Interactive span timeline ([Perfetto UI](https://ui.perfetto.dev/))**: Open `profile-trace.json` to inspect individual spans chronologically along with their `resource_type`, `fetch_type`, `target`, `distro`, `status`, and `detail` metadata.
- **Static SVG flame graph**: Convert `profile-stacks.folded` with [FlameGraph](https://github.com/brendangregg/FlameGraph) or [inferno](https://github.com/jonhoo/inferno):

  ```bash
  flamegraph.pl ./profile_out/profile-stacks.folded > flamegraph.svg
  # or:
  inferno-flamegraph < ./profile_out/profile-stacks.folded > flamegraph.svg
  ```

### Exporting to OpenTelemetry Backends

Because spans are emitted through `opentelemetry.trace` with `rosdistro.*` attributes (`rosdistro.kind`, `rosdistro.resource_type`, `rosdistro.fetch_type`, `rosdistro.target`, `rosdistro.distro`, `rosdistro.status`, `rosdistro.detail`), you can also send traces to OTLP-compatible backends (Jaeger, Grafana Tempo, etc.):

- Run `rosdistro_build_cache` under `opentelemetry-instrument` (with `OTEL_EXPORTER_OTLP_ENDPOINT` configured), or
- Pass your own `opentelemetry.sdk.trace.TracerProvider` into `CacheProfiler(tracer_provider=...)` (or attach `RosdistroSpanProcessor` directly to an existing provider).

## Reusable Cache Build & Publish Workflows

This repository provides two decoupled reusable GitHub Actions workflows (`on: workflow_call` only — they do not run or deploy in `ros-infrastructure/rosdistro` itself):

- `.github/workflows/build_cache.yaml`: Installs the matching `rosdistro` commit (via `job.workflow_repository` and `job.workflow_sha`), restores and saves `_cache/*-extended-cache.json.gz` in the caller repository's GitHub Actions cache (`if: always()` so partial per-distro progress is retained on failures or timeouts), runs `rosdistro_build_cache` (with `min-update-delta` defaulting to `21600` seconds so partial-cache resumes don't expire distros built earlier in the same 5h job, `use-pigz: true` / `pigz -11` optional and on by default, and skipping recompression for unchanged caches), stages files for distributions listed in the index, and uploads a backend-agnostic workflow artifact (`rosdistro-cache` by default). Requires only `contents: read`.
- `.github/workflows/publish_cache_pages.yaml`: Downloads the staged cache artifact by `artifact-name`, generates a lightweight `index.html` directory listing and sibling DEB822 `Release` file manifest for directories that do not already contain an `index.html` (disable with `generate-index: false`), packages the site with `actions/upload-pages-artifact`, and deploys it in a separate job with `actions/deploy-pages` (requires `contents: read`, `pages: write`, and `id-token: write`). Each `Release` file lists indexed files under `SHA256:` (`<sha256> <size> <path>`) so downstream consumers can check which cache files changed before downloading them. Replace this job (or add a sibling job consuming the same `artifact-name`) when publishing to external flat-file hosting such as `ros.org` (which provides its own directory listings).

### Example Caller Repository Setup

GitHub Actions reusable workflows cannot propagate `push` or `schedule` triggers to calling repositories, so declare those triggers in the caller repo (e.g. `.github/workflows/update_cache.yaml`). For GitHub Pages deployment, configure **Settings → Pages → Build and deployment → Source: GitHub Actions** once on the caller repository.

```yaml
name: Build and publish rosdistro cache

on:
  push:
    branches: ['main']
  schedule:
    - cron: '17 * * * *'  # hourly; offset from :00 to reduce queue delay
  workflow_dispatch:
    inputs:
      preclean:
        description: 'Rebuild cache from scratch'
        type: boolean
        default: false

concurrency:
  group: rosdistro-cache-pipeline-${{ github.ref }}
  cancel-in-progress: false

jobs:
  build:
    permissions:
      contents: read
    uses: ros-infrastructure/rosdistro/.github/workflows/build_cache.yaml@extended_cache_refactor
    with:
      index: index-v4.yaml
      rosdep-base-url: https://raw.githubusercontent.com/ros/rosdistro/master
      preclean: ${{ inputs.preclean || false }}

  publish:
    needs: [build]
    permissions:
      contents: read
      pages: write
      id-token: write
    uses: ros-infrastructure/rosdistro/.github/workflows/publish_cache_pages.yaml@extended_cache_refactor
    with:
      artifact-name: ${{ needs.build.outputs.artifact-name }}
```

### Standalone `index-v4.yaml` Notes

- Use **absolute** URLs for `distribution`, `distribution_cache`, and `extended_distribution_cache` so the index resolves consistently whether fetched from GitHub Pages, `raw.githubusercontent.com`, or a local `file://` checkout (including cold-start remote cache fallback):

  ```yaml
  distributions:
    rolling:
      distribution:
        - https://raw.githubusercontent.com/ros/rosdistro/master/rolling/distribution.yaml
      distribution_cache: https://<owner>.github.io/<repo>/rolling-cache.yaml.gz
      extended_distribution_cache: https://<owner>.github.io/<repo>/rolling-extended-cache.json.gz
      distribution_status: rolling
      distribution_type: ros2
      python_version: 3
  type: index
  version: 4
  ```

- **`rosdep-base-url`**: By default (`''`), relative `rosdep.sources` entries (such as `rosdep/base.yaml`) resolve relative to the index file's base URL. For standalone repositories that hold only `index-v4.yaml` without a `rosdep/` directory, pass `rosdep-base-url: https://raw.githubusercontent.com/ros/rosdistro/master` so relative sources resolve against upstream (already-absolute entries in a custom `config` are left untouched). This input can be removed once rosdep resolution is carried in rosdistro definitions directly.
- **Common optional inputs & secrets**:
  - `distros`: Space-separated subset of distributions to build (defaults to all in `index`).
  - `config`: Custom `CacheConfig` YAML path or preset (`extended` / `minimal`; defaults to `--extended`).
  - `min-update-delta` (default `'21600'`), `jobs`, `use-pigz` (default `true`), `pigz-level`, `limit`, `strict`, `debug`: Forwarded directly to `rosdistro_build_cache`.
  - `profile`: Set `true` to install `rosdistro[profile]` and upload profiling outputs (`<artifact-name>-profile`).
  - `include-legacy-cache` (default `true`), `include-uncompressed` (default `false`), `include-index` (default `true`): Control which files are staged into the uploaded artifact.
  - `rosdistro-repository` / `rosdistro-ref`: Override the installed `rosdistro` source (defaults to the reusable workflow's own repository and commit SHA).
  - `secrets.github-token`: Optional token with a higher GitHub API rate limit than the default `GITHUB_TOKEN`.
- **Scheduled runs**: GitHub only runs `schedule` triggers on the caller repository's default branch (`main`) and automatically pauses scheduled workflows in public repositories with no commits for 60 days.

### Generated DEB822 `Release` Manifest

When `publish_cache_pages.yaml` generates an `index.html` for a directory (and no `Release` file already exists there), it writes a sibling Debian-style DEB822 `Release` manifest indexing all non-hidden files under that directory (excluding `index.html` and `Release`) and links it from `index.html`:

```text
Origin: <owner>/<repo>
Date: Fri, 11 Dec 2026 19:45:55 UTC
Description: Index of /<repo>/
SHA256:
 <64-hex-sha256>           168988 rolling-cache.yaml.gz
 <64-hex-sha256>           857071 rolling-extended-cache.json.gz
```

Consumers can parse `Release` with `debian.deb822.Release`, `apt_pkg`, or Python's stdlib `email.parser`, and compare each file's SHA-256 digest and byte size against previously fetched metadata to download only caches that have changed.
