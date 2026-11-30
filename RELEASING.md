# Releasing MĒDU Server

A release is made by pushing a version tag. GitHub Actions (`.github/workflows/release.yml`) then
runs the tests and publishes:

- the GitHub release, with its notes, the Python wheel and source package, and `SHA256SUMS`
- the Docker image `ghcr.io/craftpip/medu-server:<version>` and `:latest`

## Versions

- Semantic versions: `MAJOR.MINOR.PATCH`. PATCH for fixes, MINOR for new features, MAJOR for
  changes that break the apps or existing setups (API, settings, database).
- The version is written in four places. Change all of them together:
  - `pyproject.toml`: `version`
  - `medu_server/app.py`: `VERSION`
  - `medu_server/catalogue.py`: the indexer's `Version=` header
  - `medu_server/static/app.js`: the dashboard's `Version=` header
- The tag is the version with a `v` in front: `v0.3.0`. The workflow refuses a tag that doesn't
  match `pyproject.toml`, or a version that's missing from any of the other three files.
- Desktop, Android and server are versioned separately, each in its own repository.

## Steps

1. Bump the version in the four places above.
2. Write the release notes in `docs/releases/v<version>.md`: what's new, what's fixed and anything
   people need to change when upgrading (settings, database). They become the release's
   description. The workflow refuses a tag without this file.
3. Run the tests: `pytest -q`.
4. Commit and push, then tag and push the tag:
   ```sh
   git commit -am "Release 0.3.0"
   git push
   git tag v0.3.0
   git push origin v0.3.0
   ```
5. Watch the build: `gh run watch`. The release appears at
   https://github.com/craftpip/medu-server/releases.

## Fixing a release

- **Notes:** edit `docs/releases/v<version>.md`, push, then re-run the workflow:
  `gh workflow run release.yml -f tag=v0.3.0`.
- **A broken build:** don't move a published tag. Fix it and release the next PATCH version.
