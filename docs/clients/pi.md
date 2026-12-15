# Connect Pi to a local model

Run [Pi](https://pi.dev/) on the same host as `llm-recipes`. Pi works in your project directory and sends model requests to the local API. Pi and its extensions are optional; the launcher does not install them.

## Install on Ubuntu

Install [nvm](https://github.com/nvm-sh/nvm#installing-and-updating) and open a new terminal. Use Node.js LTS (22.19 or newer) and install Pi as your regular user:

```bash
nvm install --lts
nvm alias default 'lts/*'
nvm use default
npm install -g --ignore-scripts @earendil-works/pi-coding-agent
node --version
pi --version
```

Repeat the npm command to update Pi or install it for a different Node.js version. See the [Pi quickstart](https://docs.pi.dev/latest/quickstart) for other installation options.

## Configure a running instance

Follow the [launcher operator guide](../operator-guide.md) to prepare a profile and start the service. Wait for the instance to report **Ready**. Starting a service does not change Pi configuration.

The launcher writes to `~/.pi/agent/models.json` under your account home. The `~/.pi/agent` directory must exist, belong to your account, have mode `0700` and not be reached through symlinks. If it does not exist, create it with `mkdir -p -m 700 "$HOME/.pi/agent"` from a shell using your account home. The launcher can create `models.json` if the file is absent. It does not follow `PI_CODING_AGENT_DIR`; for a custom Pi directory, get the endpoint and API model ID from `llm-recipes connect INSTANCE` and follow [Pi's custom endpoint instructions](https://docs.pi.dev/latest/models).

- **TUI:** In **Instances**, select the running instance and open **Connect…** (`c`). Check the live endpoint and API model ID. Choose **Configure Pi…** (`p`), then review and approve the change.
- **CLI:** Run `llm-recipes instances list` and set `INSTANCE` to the exact instance ID. Inspect the connection and preview the binding:

  ```bash
  llm-recipes connect "$INSTANCE"
  llm-recipes clients pi "$INSTANCE"
  ```

  To submit, set `DIGEST` to the digest from that review and `SUBMISSION_ID` to a new unique ID. Check the Job result before opening Pi.

  ```bash
  llm-recipes clients pi "$INSTANCE" --approve "$DIGEST" --submission-id "$SUBMISSION_ID"
  ```

The binding uses provider `llm-recipes-PORT`, URL `http://127.0.0.1:PORT/v1` and the served API model ID. It records the context window and enables image input when the connection supports it. The launcher preserves unrelated providers and refuses to overwrite an unmanaged provider with the same key. Do not edit the managed provider by hand or edit the file while a configuration Job is active. Protect any backup like the original because it can contain credentials.

The binding reserves the port after Stop. Use `llm-recipes endpoints list` to find the reservation and current revision. Review **Release** to remove the binding or **Rebind** to assign it to a different prepared service on the same port. If a change is interrupted, [reconcile it before reusing the port](../commands.md#running-services-and-client-bindings).

## Start a Pi session

From your project directory, run `pi`. Use `/model` to select the served API model ID under `llm-recipes-PORT`, not the profile name. If an open Pi session does not show the updated entry, restart Pi. Use `/thinking` to select a reasoning level when the model supports it.

For a custom session prompt, append an instruction without replacing Pi's system prompt:

```bash
pi --append-system-prompt "If uncertain, run a targeted check or test before speculating further."
```

When comparing runs, record the Node.js and Pi versions and keep the workload and reasoning level consistent.

## Optional shared extensions

These community extensions are not required to use a local model. [Pi packages](https://docs.pi.dev/latest/packages) can execute code as your user. Review each package before installing it and select only what you need.

| Extension | Purpose | Install command |
| --- | --- | --- |
| [pi-mcp-adapter](https://github.com/nicobailon/pi-mcp-adapter) | Connect to MCP servers and discover their tools on demand. | `pi install npm:pi-mcp-adapter` |
| [pi-web-access](https://github.com/nicobailon/pi-web-access) | Search the web and fetch pages. | `pi install npm:pi-web-access` |
| [pi-lens](https://github.com/apmantza/pi-lens) | Navigate code and get diagnostics while editing. | `pi install npm:pi-lens` |
| [pi-hashline-edit-pro](https://github.com/YuGiMob/pi-hashline-edit-pro) | Edit files by line anchor. | `pi install npm:pi-hashline-edit-pro` |
| [context-mode](https://github.com/mksglu/context-mode) | Index large tool outputs and retrieve relevant excerpts. | `pi install npm:context-mode` |
| [rpiv-ask-user-question](https://github.com/juicesharp/rpiv-mono/tree/main/packages/rpiv-ask-user-question) | Ask structured questions with selectable answers. | `pi install npm:@juicesharp/rpiv-ask-user-question` |
| [rpiv-todo](https://github.com/juicesharp/rpiv-mono/tree/main/packages/rpiv-todo) | Track tasks across reload and compaction. | `pi install npm:@juicesharp/rpiv-todo` |
| [pi-subagents](https://github.com/nicobailon/pi-subagents) | Delegate work to subagents. | `pi install npm:pi-subagents` |

Use `pi list` to inspect installed packages. If an extension needs an npm install script, inspect the pending scripts with `npm --prefix "$HOME/.pi/agent/npm" install-scripts ls` and [allow only the packages you reviewed](https://docs.npmjs.com/cli/v11/commands/npm-install-scripts/). Follow each extension's documentation for configuration and restart Pi. Record extension versions and settings when they affect a comparison.
