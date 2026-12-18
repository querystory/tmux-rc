---
title: Project website on GitHub Pages
---

The public website is [openbus.io](https://openbus.io/).
It uses the same Markdown in `docs/` and the same Hugo/Hextra configuration in `docs-site/`
as the daemon's local documentation. The dashboard is served separately by your daemon.

## Publication

The `Website & docs` GitHub Actions workflow builds relevant pull requests and checks
for broken links and blank pages. Changes to the docs, site configuration, or build
workflow on `main` publish automatically through GitHub Pages. It can also be run manually.
GitHub Pages uses the **GitHub Actions** publishing source in repository settings.
The custom domain lives in those settings too (Pages → Custom domain: `openbus.io`, with
HTTPS enforced), not in a `CNAME` file, which an Actions-published site ignores. The build
reads the address Pages serves at from those settings, so its links follow the domain.
Saving a new domain does not rebuild the site: run `Website & docs` on `main` afterwards.

Hugo and the theme are pinned, and the workflow verifies the Hugo download checksum.
The deployment uses GitHub's temporary workflow credentials; no hosting secret is needed.

## Local builds

```bash
# The daemon's /docs/ build:
make docs-check

# The public site:
make docs-check DOCS_BASE_URL=https://openbus.io/ DOCS_DESTINATION=public

# Author with hot reload:
make docs-dev
```

Install Hugo Extended and Go before building. The public output goes to
`docs-site/public/`; the daemon's build goes to `docs-site/serve/`.

Keep screenshots fictional: use the demo fleet as described in the repository's
working conventions. Documentation edits remain ordinary reviewed source changes.
