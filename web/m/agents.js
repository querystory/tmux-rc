// Every terminal coding agent tmux-rc knows, keyed by the name a pane's `tool` carries. The web
// app imports this file and the daemon reads the same bytes when it starts (openbus/agents.py),
// so the object is plain JSON, and an edit needs a daemon restart. To add an agent: an entry
// here, its icon in web/, and samples in research/eval/samples. The order is the + menu's.
//   label, desc  its name, and the + menu's line under it
//   icon         its logo
//   commands     the process names that prove a pane runs it; the first is what + launches
//   resume       the command that opens its own session picker. With it a fresh pane's card is the
//                welcome screen, with Resume where classify._empty_composer knows its input box
//   wheel        its fullscreen mode takes the mouse wheel (app.js, overscroll)
//   multiVendor  runs any vendor's models, so its logo gets the running one's badge
//   mention      a scratch note's "@name" may start it: a prompt is its last argument
//   prompt       the flags before an opening prompt that keeps it interactive: side-by-side
//                can run it
//   models       the arguments that list its models for side-by-side, if it can (it takes --model)
//   install      how New session's Try another agent installs it, if it is missing: {"npm": package},
//                {"uv": package} or {"script": the vendor's install script URL}, each from its
//                official docs (agents.install builds the command)
//   login        it needs an account or an API key before it does anything
//   prompted     the prompt files already describe it. A new agent leaves this out: its own panes'
//                prompts get agents.hint's line, and Live's prompt names it among the agents
export const AGENTS = {
  "claude": {
    "label": "Claude", "desc": "Claude Code", "icon": "/claude.png", "commands": ["claude"],
    "resume": "/resume", "wheel": true, "mention": true, "prompted": true, "prompt": [],
    "install": {"script": "https://claude.ai/install.sh"}, "login": true,
    "models": ["-p", "--safe-mode", "--verbose", "--no-session-persistence", "--strict-mcp-config",
               "--input-format", "stream-json", "--output-format", "stream-json"]
  },
  "codex": {
    "label": "Codex", "desc": "OpenAI Codex CLI", "icon": "/openai.svg", "commands": ["codex"],
    "resume": "/resume", "mention": true, "prompted": true, "prompt": [],
    "install": {"npm": "@openai/codex"}, "login": true, "models": ["debug", "models"]
  },
  "opencode": {
    "label": "OpenCode", "desc": "OpenCode CLI", "icon": "/opencode.svg", "commands": ["opencode"],
    "resume": "/sessions", "wheel": true, "multiVendor": true, "prompted": true,
    "prompt": ["--prompt"], "install": {"npm": "@opencode/cli"}, "models": ["models"]
  },
  "omp": {
    "label": "omp", "desc": "omp agent", "icon": "/omp.svg", "commands": ["omp"],
    "resume": "/resume", "multiVendor": true, "mention": true, "prompted": true, "prompt": [],
    "install": {"script": "https://omp.sh/install"}, "models": ["models", "--json"]
  },
  "freehand": {
    "label": "Freehand", "desc": "Microsoft Freehand CLI", "icon": "/freehand.svg",
    "commands": ["freehand"], "wheel": true, "multiVendor": true, "prompted": true, "prompt": [],
    "install": {"uv": "freehand-ai"}, "login": true, "models": ["models"]
  },
  "gemini": {
    "label": "Gemini", "desc": "Google Gemini CLI", "icon": "/gemini.svg", "commands": ["gemini"],
    "resume": "/resume", "wheel": true, "mention": true, "prompted": true, "prompt": [],
    "install": {"npm": "@google/gemini-cli"}, "login": true,
    "models": ["--list-models", "--output-format", "json"]
  },
  "antigravity": {
    "label": "Antigravity", "desc": "Google Antigravity CLI", "icon": "/antigravity.svg",
    "commands": ["agy", "antigravity"], "resume": "/resume", "wheel": true, "multiVendor": true,
    "prompted": true, "prompt": ["--prompt-interactive"], "models": ["models"],
    "install": {"script": "https://antigravity.google/cli/install.sh"}, "login": true
  },
  "copilot": {
    "label": "Copilot", "desc": "GitHub Copilot CLI", "icon": "/copilot.svg",
    "commands": ["copilot"], "wheel": true, "multiVendor": true,
    "install": {"npm": "@github/copilot"}, "login": true
  },
  "copilot": {
    "label": "Copilot", "desc": "GitHub Copilot CLI", "icon": "/copilot.svg",
    "commands": ["copilot"], "wheel": true, "multiVendor": true,
    "install": {"npm": "@github/copilot"}, "login": true
  },
  "grok": {
    "label": "Grok", "desc": "xAI Grok Build CLI", "icon": "/grok.svg",
    "commands": ["grok", "gork"],
    "install": {"script": "https://x.ai/cli/unified/install.sh"}, "login": true
  },
  "qwen": {
    "label": "Qwen Code", "desc": "Alibaba Qwen Code CLI", "icon": "/qwen.svg",
    "commands": ["qwen"], "wheel": true, "multiVendor": true,
    "install": {"npm": "@qwen-code/qwen-code"}, "login": true
  },
  "devin": {
    "label": "Devin", "desc": "Devin CLI", "icon": "/devin.svg", "commands": ["devin"],
    "install": {"script": "https://cli.devin.ai/install.sh"}, "login": true
  },
  "amp": {
    "label": "Amp", "desc": "Amp CLI", "icon": "/amp.svg", "commands": ["amp"],
    "install": {"script": "https://ampcode.com/install.sh"}, "login": true
  },
  "droid": {
    "label": "Droid", "desc": "Factory Droid CLI", "icon": "/droid.svg", "commands": ["droid"],
    "install": {"script": "https://app.factory.ai/cli"}
  },
  "kiro": {
    "label": "Kiro", "desc": "Kiro CLI", "icon": "/kiro.svg", "commands": ["kiro-cli"],
    "install": {"script": "https://cli.kiro.dev/install"}, "login": true
  },
  "auggie": {
    "label": "Auggie", "desc": "Augment Code CLI", "icon": "/auggie.svg", "commands": ["auggie"],
    "install": {"npm": "@augmentcode/auggie"}, "login": true
  }
};
