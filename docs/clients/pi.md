# Pi setup

Run [Pi](https://github.com/badlogic/pi-mono) on the host in the project you want it to work on. Pi handles files, shell commands, and conversation history, and connects to the recipe's API server.

## Install on Ubuntu

Install [nvm using its official instructions](https://github.com/nvm-sh/nvm#installing-and-updating), then open a new terminal. Use Node.js LTS and the latest stable Pi release:

```bash
nvm install --lts
nvm alias default 'lts/*'
nvm use default
npm install -g --ignore-scripts @earendil-works/pi-coding-agent@latest
node --version
pi --version
```

Run npm as your regular user. Repeat the install command to update Pi or after switching Node versions. Record Pi and Node versions with experiment results.

## Shared extensions

The author's shared Pi setup uses these extensions across recipes and projects:

| Extension | Purpose |
|---|---|
| [pi-mcp-adapter](https://github.com/nicobailon/pi-mcp-adapter) | Connect MCP servers and discover their tools on demand. |
| [pi-web-access](https://github.com/nicobailon/pi-web-access) | Search the web and fetch page content. |
| [pi-lens](https://github.com/apmantza/pi-lens) | Gives agents fast, language-aware feedback while they write and edit code. |
| [pi-hashline-edit-pro](https://github.com/YuGiMob/pi-hashline-edit-pro) | Extension that edits files by anchor. |
| [context-mode](https://github.com/mksglu/context-mode) | Process and index large tool outputs, then retrieve relevant portions into the conversation. |
| [rpiv-ask-user-question](https://github.com/juicesharp/rpiv-mono/tree/main/packages/rpiv-ask-user-question) | Ask structured questions with selectable answers. |
| [rpiv-todo](https://github.com/juicesharp/rpiv-mono/tree/main/packages/rpiv-todo) | Track tasks in a live overlay that survives reload and compaction. |
| [pi-subagents](https://github.com/nicobailon/pi-subagents) | Delegate work to subagents and run multi-agent workflows. |

Install the upstream packages into Pi's shared user configuration:

```bash
pi install npm:pi-mcp-adapter
pi install npm:pi-web-access
pi install npm:pi-lens
pi install npm:pi-hashline-edit-pro
pi install npm:context-mode
pi install npm:@juicesharp/rpiv-ask-user-question
pi install npm:@juicesharp/rpiv-todo
pi install npm:pi-subagents
```

Installation of some of the packages might need running:

```bash
npm --prefix ~/.pi/agent/npm install-scripts ls
npm --prefix ~/.pi/agent/npm install-scripts approve --all
```
Restart Pi after installation. Use `pi list` to inspect installed packages. Follow each extension's linked documentation to configure MCP servers, search providers, and other preferences.

When extension versions or settings materially affect an experiment, record them with its results. Context management and tool-output filtering can change prompt sizes, cache reuse, and compaction behavior.

## Configure a recipe

Start the recipe with `llm-recipes start` or the TUI. When the launcher finds the `pi` executable on your PATH and Docker confirms the container is running, it creates or refreshes the recipe’s model entry in `~/.pi/agent/models.json`. Set `PI_CODING_AGENT_DIR` to use another agent directory. With nvm, use a shell where `command -v pi` finds the executable. Installing Pi after launching a model takes effect on the next launch.

The entry uses the published host port, selected context window, and image input when vision is enabled. Named instances share the recipe’s provider and model ID, so the last launch sets the endpoint. Existing credentials and custom thinking settings are preserved. If other models share the provider and its URL would change, the launcher reports a conflict. Give independently served models separate provider keys.

Wait for the API to be ready before sending a request. In an existing session, open `/model` and select the served model ID under its provider after the catalog refreshes. Pi uses the ID as its display name when the optional `name` field is omitted. Restart Pi if your installed version still shows the previous context. Optional session defaults live in `~/.pi/agent/settings.json`.

## Start a session

Once the API server is ready, open another terminal:

```bash
cd /path/to/your/project
pi
```

Use `/model` to select the configured model and `/thinking` to change reasoning effort. The runtime guide describes supported thinking settings. Keep effort and workload consistent when comparing recipes.

An optional instruction for focused reasoning:

```bash
pi --append-system-prompt "Reason carefully and avoid repeating analysis that has already been resolved. Revisit a conclusion when new evidence contradicts it. When uncertainty remains, prefer a targeted check or test over repeated speculation."
```

Its effect has not been measured in the recorded coding workloads.

---

[All recipes](../../README.md) · [Launcher](../launcher.md)
