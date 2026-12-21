# validate-store

A GitHub Action that checks an [openmodels](https://github.com/openmodels-dev/openmodels) model store on every
pull request. A model store is a GitHub repository of openmodels files and the catalog that describes them
(`openmodels-store.json`); the
[store template](https://github.com/openmodels-dev/openmodels-store-template) is the quickest way to start one.

The action installs `openmodels-hub` and runs:

```bash
openmodels store index --check --verify --refresh-assets <directory>
```

The step fails when:

- a model file can't be read safely, for example because it names a function openmodels refuses;
- a model's verification rows give different predictions when it is loaded and rerun;
- `openmodels-store.json` is out of date: run `openmodels store index` and commit it.

Each reason is a `problem:` line in the step's log.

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

jobs:
  validate:
    runs-on: ubuntu-latest
    timeout-minutes: 20   # stops a model that hangs while it is verified
    steps:
      - uses: actions/checkout@v6
      - uses: openmodels-dev/validate-store@v1
```

Run it on `pull_request`, not `pull_request_target`: the check reads the files in the pull request, and should
do so without write access to the repository.

On `pull_request`, GitHub runs the workflow as the pull request has it, so a pull request can change what the
check does. A green check means something only if the pull request doesn't change `.github/` or add Python
files: look at those changes before you trust it.

## Models that need other packages

The action installs only `openmodels-hub`, which brings openmodels and scikit-learn. If your models use
estimators from another package, install it yourself, pinned to the version you saved the models with:
verification reruns the stored rows, so a different version can give different predictions.

**If the package declares openmodels estimator plugins**, install it before the action, on the same Python
version as the action's `python-version` so both steps use the same interpreter. Plugins are found on their
own:

```yaml
    steps:
      - uses: actions/checkout@v6
      - uses: actions/setup-python@v6
        with:
          python-version: "3.12"           # the same as the action's python-version
      - run: python -m pip install some-package==1.2.3
      - uses: openmodels-dev/validate-store@v1
```

**If it doesn't**, its classes have to be named with `--estimators MODULE:ATTR`, which the action doesn't
pass. Run the same check without the action instead, for example for chemotools:

```yaml
    steps:
      - uses: actions/checkout@v6
      - uses: actions/setup-python@v6
        with:
          python-version: "3.12"
      - run: python -m pip install openmodels-hub==0.1.0 chemotools==0.5.0
      - run: >-
          openmodels store index --check --verify --refresh-assets
          --estimators chemotools.utils.discovery:all_estimators .
```

## Inputs

| Input | Default | What it does |
|---|---|---|
| `directory` | `.` | The store's folder in the repository. |
| `openmodels-hub-version` | `0.1.0` | The openmodels-hub version to install. |
| `python-version` | `3.12` | The Python version to run on. |

## License

MIT
