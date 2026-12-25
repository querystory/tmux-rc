---
title: Releasing to PyPI
---

A PyPI release makes `uvx openbus` work, with no git URL and no clone. The package is
`openbus` and installs two commands, `openbus` and `tmux-rc`, which do the same thing. `uvx`
runs the command named after the package, so the second needs `uvx --from openbus tmux-rc`,
or `uv tool install openbus` to put both on the PATH.
An install made from git before the rename is a separate `tmux-rc` distribution that owns
the same `tmux-rc` command: remove it first with whatever installed it (`uv tool uninstall
tmux-rc`, or `uv pip uninstall tmux-rc` or `python -m pip uninstall tmux-rc` in that virtual
environment), or use a fresh one.

Publishing a GitHub release uploads it: the `Publish to PyPI` workflow builds the package
and proves to PyPI which repository, workflow and environment it runs in (Trusted
Publishing), so there is no token to store, leak or rotate.

## Once, by hand

Until steps 1 and 2 are done, PyPI refuses the upload and the workflow fails harmlessly.

1. Sign in to [pypi.org](https://pypi.org/) as the `querystory` account and check that its
   email is verified and two-factor authentication is on, which PyPI requires to publish.
2. The `openbus` project already exists on PyPI, a placeholder the `querystory` account
   owns, so the publisher goes in that project's own settings (Manage > Publishing), not
   as a pending publisher: a GitHub publisher with owner `querystory`, the repository's
   name at the time of the upload, workflow `release.yml` and environment `pypi`. If the
   repository is renamed later, change the publisher's repository to match.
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
3. Check it from any directory: `uvx openbus@latest --version`.

PyPI never accepts the same version twice, even after a deletion: yank a bad release there
and publish the next PATCH.
