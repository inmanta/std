# Developing the std module

Developer notes for this module. Not published in the product documentation.

## Tests

Install the module with its development dependencies in a virtual environment, then run the tests:

```bash
make install
pytest tests
```

The tests compile models with the `project` fixture of pytest-inmanta and need no orchestrator. `make format` runs
isort, black and flake8.

## Changes and releases

Every pull request adds a line to the unreleased section of `CHANGELOG.md` and keeps the version a development
version. `inmanta module release --dev [--major|--minor|--patch] --changelog-message "<message>"` does both. To
release, run `inmanta module release` on master and push the commits and the tag, as the pull request template
describes.
