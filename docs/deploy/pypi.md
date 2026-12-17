---
title: Releasing to PyPI
---

A PyPI release makes `uvx tmux-rc` work, with no git URL and no clone. Publishing a GitHub
release uploads it: the `Publish to PyPI` workflow builds the package and proves to PyPI
which repository, workflow and environment it runs in (Trusted Publishing), so there is no
token to store, leak or rotate.

## Once, by hand

Until steps 1 and 2 are done, PyPI refuses the upload and the workflow fails harmlessly.

1. Create an account on [pypi.org](https://pypi.org/account/register/), verify its email and
   turn on two-factor authentication, which PyPI requires.
2. Under [Publishing](https://pypi.org/manage/account/publishing/), add a pending GitHub
   publisher: project `tmux-rc`, owner `querystory`, repository `tmux-rc`, workflow
   `release.yml`, environment `pypi`. This does not reserve the name; the first upload does.
3. In the GitHub repository's Settings > Environments, create `pypi`. Add yourself as a
   required reviewer, so nothing uploads without a click, and limit its deployments to
   tags matching `v*`.

## Each release

1. In a PR, set `__version__` in `openbus/__init__.py`, the only place the version is
   written. Versions are `0.MINOR.PATCH`: MINOR for new features or anything that changes
   for a user, PATCH for fixes alone.
2. Once it is merged, publish a GitHub release from `main` with the new tag `v<version>`,
   and approve the waiting `pypi` deployment. A tag that isn't the package's version stops
   the workflow before it uploads.
3. Check it from any directory: `uvx tmux-rc@latest --version`.

PyPI never accepts the same version twice, even after a deletion: yank a bad release there
and publish the next PATCH.

## The `openbus` module

The package is `tmux-rc`, but the Python module inside is `openbus`, and an unrelated
project holds that name on PyPI. `uvx`, `uv tool` and `pipx` give each tool its own
environment, so the two never meet. Installed with `pip` into one shared environment they
would overwrite each other's `openbus/__init__.py`, so don't install tmux-rc that way.
