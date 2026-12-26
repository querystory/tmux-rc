.PHONY: dev run test lint fmt docs docs-dev docs-check docs-clean install-units install-agent-hooks doctor install-apparmor digest digest-eval install-digest install-pr-steward demo screenshots screenshots-diff mock mock-check mock-live llm-costs llm-replay

# Dev server with auto-reload on source changes. Reload restarts the process (the
# watcher's in-memory cache resets and rebuilds from tmux within a couple ticks — safe,
# since tmux is the source of truth). Requires GEMINI_API_KEY or GOOGLE_CLOUD_PROJECT for the LLM pass.
dev:
	TMUXRC_RELOAD=1 uv run python -m openbus.server

# Plain run, no reload.
run:
	uv run python -m openbus.server

# Peers behind an identity-aware proxy (iap+https:// in TMUXRC_PEERS) are reached as you:
# sign in once per hub (docs/design/peer-reachability.md). NO_BROWSER=1 over ssh.
.PHONY: peer-login peer-doctor doctor
peer-login:
	uv run python -m openbus.peer_auth login $(if $(NO_BROWSER),--no-browser)

# Each configured peer: reachable, login needed, refused or no route. A prerequisite of
# `doctor`, which may have recipes of its own; "-" so a down peer doesn't stop the rest.
peer-doctor:
	-uv run python -m openbus.peers
doctor: peer-doctor

# Install/refresh the systemd --user units (see docs/design/deployment.md). Idempotent:
# safe to re-run after editing a unit. enable-linger is what moves the units' start from
# "first login" to "boot", so an unattended reboot brings the phone back by itself; set
# LINGER=0 to skip it on a host with an encrypted $HOME, where nothing under it exists
# pre-login and lingering units would crash-loop until someone logs in.
LINGER ?= 1
UNITS = $(HOME)/.config/systemd/user
STAMP = sed 's|^WorkingDirectory=.*|WorkingDirectory=$(CURDIR)|'
install-units:
	install -Dm644 -t $(UNITS) deploy/systemd/tmux-rc-tunnel.service \
		deploy/systemd/tmux-rc.target  # -D also creates the dir the sed below writes into
	# The daemon unit is the one file that can't be host-agnostic: it has to name THIS
	# checkout. Stamp the real path in at install time rather than making every user
	# hand-edit it (and rather than guessing a layout that's wrong on most hosts).
	$(STAMP) deploy/systemd/tmux-rc.service > $(UNITS)/tmux-rc.service
	# The one agent-history the hooks and the daemon share, refreshed to this checkout's
	# flags ("-": a host without Go keeps the one it has).
	-cd agent-history && go build -o $(HOME)/.local/bin/agent-history .
	systemctl --user daemon-reload
	systemctl --user enable --now tmux-rc.target tmux-rc.service tmux-rc-tunnel.service
	[ "$(LINGER)" = "1" ] && loginctl enable-linger $(USER) || \
		echo "LINGER=0: skipping enable-linger (units start at first login)"
	systemctl --user --no-pager status tmux-rc.service tmux-rc-tunnel.service | head -20
	@[ "$$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns 2>/dev/null)" != 1 ] || \
		[ -e /etc/apparmor.d/tmux-rc-headless-shell ] || \
		echo "Scratch thumbnails need 'make install-apparmor' on this host (docs/scratch.md)"
	-@uv run python scripts/agent_hooks.py check

# The Claude Code hooks the docs rely on (agent-history's index, the AGENTS.md guard) live
# in ~/.claude/settings.json, outside every checkout: a new machine has none of them and
# nothing fails, so install them per host, and let `doctor` say what a host lacks.
install-agent-hooks:
	uv run python scripts/agent_hooks.py install

doctor:
	uv run python scripts/agent_hooks.py check

# Hosts that restrict unprivileged user namespaces (Ubuntu 23.10+) kill the thumbnail
# browser's sandbox at launch; this profile lets that one binary have it back (needs sudo).
install-apparmor:
	sudo install -m644 deploy/apparmor/tmux-rc-headless-shell /etc/apparmor.d/
	sudo apparmor_parser -r /etc/apparmor.d/tmux-rc-headless-shell

# The digest pages on scratch (docs/design/digest.md): built now, built each morning by a
# user timer, and scored against a hand-written baseline.json of the facts.json in DIR.
DIR ?= research/eval/digest
digest:
	uv run python -m scripts.digest

digest-eval:
	uv run python -m scripts.digest_eval $(DIR)

install-digest:
	install -Dm644 -t $(UNITS) deploy/systemd/tmux-rc-digest.timer
	$(STAMP) deploy/systemd/tmux-rc-digest.service > $(UNITS)/tmux-rc-digest.service
	systemctl --user daemon-reload
	systemctl --user enable --now tmux-rc-digest.timer
	@echo "The digest needs gh signed in where this service runs (docs/getting-started.md, GitHub CLI)"

# The PR steward (scripts/pr_steward.py) on a ten-minute timer, plus `pr-steward` and
# `pr-clean <repo> <N>` on PATH. Its config is ~/.config/tmux-rc/pr-steward.json
# (deploy/pr-steward.example.json).
install-pr-steward:
	install -Dm644 -t $(UNITS) deploy/systemd/tmux-rc-pr-steward.timer
	$(STAMP) deploy/systemd/tmux-rc-pr-steward.service > $(UNITS)/tmux-rc-pr-steward.service
	uv run python -c 'import shlex, sys; print("#!/bin/sh\ncd", shlex.quote(sys.argv[1]), \
		"&& exec uv run python -m scripts.pr_steward \"$$@\"")' \
		"$(CURDIR)" > $(HOME)/.local/bin/pr-steward && chmod +x $(HOME)/.local/bin/pr-steward
	printf '#!/bin/sh\nexec pr-steward clean "$$@"\n' > $(HOME)/.local/bin/pr-clean
	chmod +x $(HOME)/.local/bin/pr-clean
	systemctl --user daemon-reload
	systemctl --user enable --now tmux-rc-pr-steward.timer

# The suite starts demo servers (tests/*.mjs, scripts/demo_browser.mjs), each with a run dir
# in the temp root: fail if it left one behind (scripts/demo_runs.py lists the orphans).
# Most of pytest's time is waiting on tmux and git, so workers pay off; capped, because the
# machine is usually also running a fleet of agents.
PYTEST_PARALLEL ?= -n auto --maxprocesses 6
test:
	@before="$$(uv run python -m scripts.demo_runs)" || exit 1; \
	uv run pytest -q $(PYTEST_PARALLEL) tests/ && node --test tests/*.mjs; status=$$?; \
	after="$$(uv run python -m scripts.demo_runs)" || exit 1; \
	left="$$(echo "$$after" | grep -vxF "$$before")"; \
	if [ -n "$$left" ]; then echo "make test left demo run dirs behind:"; echo "$$left"; exit 1; fi; \
	exit $$status

# Lint the whole tree against the ruleset in pyproject.toml. Read-only — this is the
# gate; `make fmt` is the same rules with the safe fixes applied. Deliberately NOT
# `ruff format`: the repo's hand-aligned tables and guard ladders are intentional, and
# reflowing them would bury real diffs under whitespace churn.
lint:
	uv run ruff check .

# Each LLM feature's monthly cost at this machine's usage; private (AGENTS.md).
llm-costs:
	uv run python -m scripts.llm_costs $(ARGS)

fmt:
	uv run ruff check --fix .

# Rerun captured LLM calls under a candidate prompt or model (README, "Replaying calls").
llm-replay:
	uv run python -m scripts.llm_replay $(ARGS)

# Build the docs site the daemon serves, into docs-site/serve/ (NOT public/).
# Needs the EXTENDED Hugo build AND `go` on PATH (Hugo Modules fetches the Hextra
# theme via the Go toolchain). --baseURL /docs/ so assets emit under the /docs prefix
# the daemon mounts them at (see TMUXRC_DOCS_DIR in .env.example). Dedicated output dir
# so `docs-dev`'s Hugo server — which owns public/ and rewrites it on every edit — can
# never clobber the build the daemon is serving.
DOCS_BASE_URL ?= /docs/
DOCS_DESTINATION ?= serve

docs:
	cd docs-site && hugo --gc --minify --baseURL "$(DOCS_BASE_URL)" --destination "$(DOCS_DESTINATION)"

# Docs authoring server with hot reload on http://localhost:18034. Ports here spell R,C
# (1803X) — "rc" being the half of the name that survives if the project is ever renamed
# off tmux — and the block keeps this project's ports clear of its neighbours'. Uses
# Hugo's default in-memory/public workspace at root baseURL — independent of the daemon's
# serve/ dir.
docs-dev:
	cd docs-site && hugo server --port 18034

# Build, then fail on broken internal links or blank pages.
docs-check: docs
	uv run python docs-site/check-links.py "docs-site/$(DOCS_DESTINATION)"

docs-clean:
	rm -rf docs-site/public docs-site/serve docs-site/resources docs-site/.hugo_build.lock

# Screenshots of /m against the fictional fleet in scripts/demo_fleet.py — never real
# panes or history. `demo` serves it to browse by hand on http://127.0.0.1:18039/m.
# `screenshots` shoots the full set into .screenshots/ and refreshes the few the README
# and the design notes show (README_SHOTS) in docs/img/; `screenshots-diff` shoots BASE and this tree and
# writes per-shot diff images plus a summary table (see AGENTS.md, "UI screenshots").
# Playwright lives in a cache dir rather than package.json: only these targets need a
# browser, and the pinned version is what keeps renders comparable between machines.
PLAYWRIGHT_DIR ?= $(HOME)/.cache/tmux-rc/playwright
README_SHOTS = one-tap-list one-tap-pane mobile-offers hero mobile-list mobile-ask mobile-pane mobile-terminal accounts-add-1-new-window accounts-add-6-done mobile-scratch mobile-scratch-page wide-scratch mobile-new-session mobile-attach mobile-copy-block
BASE ?= origin/main
export PLAYWRIGHT_DIR

# A stamp per version, touched only after both steps succeed: a failed browser download is
# retried, and a version bump reinstalls instead of trusting an older cached copy.
PLAYWRIGHT_VERSION = 1.61.0
PLAYWRIGHT = $(PLAYWRIGHT_DIR)/.installed-$(PLAYWRIGHT_VERSION)

$(PLAYWRIGHT):
	npm install --no-save --no-audit --no-fund --prefix $(PLAYWRIGHT_DIR) playwright@$(PLAYWRIGHT_VERSION)
	node $(PLAYWRIGHT_DIR)/node_modules/playwright/cli.js install chromium-headless-shell
	touch $@

demo:
	uv run python -m scripts.demo_server 18039

screenshots: $(PLAYWRIGHT)
	node scripts/screenshots.mjs .screenshots
	cp $(README_SHOTS:%=.screenshots/%.png) docs/img/
	cp .screenshots/website-*.png docs/img/

screenshots-diff: $(PLAYWRIGHT)
	uv run python -m scripts.screenshots_diff $(BASE) .screenshots/diff

# Mocks: variants of /m over the demo fleet, in one harness (docs/deploy/previews.md,
# "Mocks"). A mock's source (variants.json and its scripts) lives outside every checkout in
# MOCKS_DIR/NAME; only the harness and the decision it leads to are committed. `mock`
# snapshots it into scratch, `mock-check` shoots that at desktop and phone size, and
# `mock-live` runs it over the live demo app on http://127.0.0.1:18039/mock/live/.
MOCKS_DIR ?= $(HOME)/.local/share/tmux-rc/mocks
MOCK_OUT ?= $(or $(TMUXRC_SCRATCH_DIR),.screenshots/mock)/$(NAME)
mock mock-check mock-live: NAME ?= $(error NAME=<mock> is required)

mock: $(PLAYWRIGHT)
	node scripts/mock.mjs build $(MOCKS_DIR)/$(NAME) $(MOCK_OUT)

mock-check: $(PLAYWRIGHT)
	node scripts/mock.mjs check $(MOCK_OUT)

mock-live: $(PLAYWRIGHT) # mock.mjs loads the shared browser module even here
	node scripts/mock.mjs live $(MOCKS_DIR)/$(NAME) $(MOCK_OUT)
	TMUXRC_MOCK_DIR=$(MOCKS_DIR)/$(NAME) uv run python -m scripts.demo_server 18039
