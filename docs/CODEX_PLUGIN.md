# Gemini Notebook Automation for Codex

The desktop plugin includes the Gemini Notebook MCP server and three skills for sources, research, and Studio. It uses the notebooks available to one Google Automation account.

## Set up the Automation account

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and [Firefox](https://www.firefox.com/). Make sure the Codex desktop app can find `uv` on its executable path. From a clean checkout of this fork, run the command below in a local terminal. Replace `YOUR_AUTOMATION_EMAIL` with the Google email address for the Automation account.

```sh
uv --no-config run --isolated --frozen --no-dev python -I -m notebooklm_tools.plugin login --account YOUR_AUTOMATION_EMAIL
```

Sign in through the separate Firefox window. Wait for Gemini Notebook to open. Quit that Firefox. The setup checks the account against Google's Notebook page and removes the temporary browser profile. The session is saved only after the account check succeeds.

Protected Mode is required for this plugin. The plugin keeps the encryption key in the operating system credential store and keeps the encrypted session in `~/.notebooklm-codex`. On macOS the operating system credential store is Keychain. The plugin checks the saved account when the MCP server starts. If the session expires, repeat the terminal login and start a new Codex session.

## Install the plugin

From the checkout, add this repository as a local marketplace and install the plugin.

```sh
codex plugin marketplace add .
codex plugin add gemini-notebook-automation@gemini-notebook-automation-local
```

Restart Codex and select **Gemini Notebook Automation**. Use a notebook URL or title in your request. Try listing the sources in an Automation notebook to check that the connection works.

## Check imports

The source journal uses the notebook ID and an operation ID to find a receipt. Keep the operation IDs when an import stops, and check them before starting another import. A receipt with a source ID can be checked against Google by a read. Without a source ID, an uncertain result stays uncertain. The plugin stops a batch when it cannot confirm one of the writes.
