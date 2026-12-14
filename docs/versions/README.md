# Version docs

One file per release: `vMAJOR.MINOR.PATCH.md`. Newest first below.

| Version | Date | Summary |
|---|---|---|
| [v0.2.0](v0.2.0.md) | unreleased | Multi-file hard/soft sync, path error logging |
| [v0.1.0](v0.1.0.md) | 2026-11-01 | Initial release |

## Adding a release

1. Copy the previous version file to `vX.Y.Z.md`; update the scope, release notes and out-of-scope list.
2. Add a row to the table above (newest first).
3. Bump `version` in `pyproject.toml`.
4. Merge the PR to `main`, then tag the merge commit on `main` and push the tag:
   `git checkout main && git pull && git tag -a vX.Y.Z -m "vX.Y.Z" && git push origin vX.Y.Z`
5. Replace `unreleased` with the release date in the version file and the table.
