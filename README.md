# validate-store

A GitHub Action that checks an [openmodels](https://github.com/openmodels-dev/openmodels) model store on every
pull request. A model store is a GitHub repository of openmodels files and the catalog that describes them
(`openmodels-store.json`); the
[store template](https://github.com/openmodels-dev/openmodels-store-template) is the quickest way to start one.

On each run the action:

1. builds the catalog with `openmodels store index`, which reads every model file without loading it, and
   refuses unknown classes, refused functions and pickle files;
2. with `verify` on (the default), loads each model and reruns the verification rows stored in its file;
3. fails if the committed catalog is out of date, so it is always generated, never hand-edited;
4. applies the store's limits: a license for each model, file sizes, and verification rows;
5. writes a summary of each model version added or changed since the base branch (inputs, task, size,
   verification and the `openmodels inspect` report) to the job summary and, on a pull request, as one comment
   it updates on later runs.

## Use it

Add `.github/workflows/validate-store.yml` to the store:

```yaml
name: Validate store

on:
  pull_request:
  push:
    branches: [main]

permissions:
  contents: read
  pull-requests: write   # for the summary comment

jobs:
  validate:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v6
      - uses: openmodels-dev/validate-store@v1
        with:
          # Example: only if your models use chemotools; drop it for scikit-learn only models.
          packages: |
            chemotools==0.4.4
```

List in `packages` what your models need besides scikit-learn, pinned to the versions you saved them with.
Packages that declare openmodels estimator plugins are found on their own; for others, name their classes in
`estimators`.

To have the catalog regenerated and committed on `main` instead of failing there, use `mode: commit` on
pushes to a branch and give the job `contents: write`. Pull requests and tags are still only checked. The
commit is pushed with the credentials `actions/checkout` set up: if `main` is protected, pass a token that
may push to it as checkout's `token`.

## Inputs

| Input | Default | What it does |
|---|---|---|
| `directory` | `.` | The store's folder in the repository. |
| `verify` | `true` | Load each model and rerun its verification rows. |
| `packages` | | Extra pip requirements, one per line. |
| `estimators` | | Third-party estimator classes, one `MODULE:ATTR` per line, e.g. `chemotools.utils.discovery:all_estimators`. |
| `mode` | `check` | `check`: fail if the catalog is out of date. `commit`: on a push, regenerate and commit it. |
| `comment` | `true` | Comment the summary on the pull request. |
| `require-license` | `true` | Fail when a model has no `license` in `store.toml`. |
| `warn-size-mb` | `50` | Warn when a file committed to the repository is larger than this. Files over 100 MB fail: GitHub refuses them, so publish them as release assets. |
| `max-verification-rows` | `100` | Fail when a file embeds more verification rows than this. |
| `openmodels-hub-version` | `==0.1.0` | The openmodels-hub version to install, as a pip specifier. |
| `openmodels-version` | | An openmodels version to pin, as a pip specifier. |
| `python-version` | `3.12` | The Python version to run on. |
| `token` | `github.token` | Used for the comment and private release assets. `mode: commit` pushes with `actions/checkout`'s credentials instead. |

Outputs: `problems`, `warnings` and `changed` (model versions added or changed).

## Notes

- **Pull requests from forks** get a read-only token, so the action can't comment on them; the summary is
  still in the job summary, and the check still fails or passes.
- Run it on `pull_request`, not `pull_request_target`: the check reads the files in the pull request, and
  should do so without write access to the repository.
- Verification rows are stored in the model files, so anyone who can read the store can read them. The summary
  notes every file that embeds them.
- Release assets listed in `store.toml` are downloaded to be checked; in a private store, the workflow token
  can read the repository's own releases.

## Versions

`v1` follows the latest `1.x` release. A release changes the default `openmodels-hub-version` only to versions
that read the same catalog format; pin `@v1.0.0` to stay exactly where you are.

## Development

```bash
poetry install
poetry run pytest
poetry run mypy
poetry run black --check validate_store.py tests
poetry run flake8 validate_store.py tests
```

## License

MIT
