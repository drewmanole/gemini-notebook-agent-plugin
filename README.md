# Gemini Notebook Agent Plugin

<img src="assets/gemini-notebook-logo.svg" alt="Gemini Notebook" width="72">

Work with Gemini Notebook from an agent. The package includes a local MCP server
and three skills for sources, research, and Studio. Codex is the tested client
for this Agent Plugins package.

This is an independent integration. It uses the [MCP and CLI project by Jacob Ben David](https://github.com/jacob-bd/gemini-notebook-mcp-cli).

## Installation

On macOS, install [uv](https://docs.astral.sh/uv/getting-started/installation/),
[Firefox](https://www.firefox.com/), and [Codex](https://developers.openai.com/codex).
Make sure the Codex desktop app can find `uv` on its executable path.

1. Clone the repository and open the checkout.

   ```sh
   git clone https://github.com/drewmanole/gemini-notebook-agent-plugin.git
   cd gemini-notebook-agent-plugin
   ```

2. Replace `YOUR_GOOGLE_EMAIL` with the address of your selected Google account.
   The account must have access to Gemini Notebook. Run the sign-in command
   from the checkout.

   ```sh
   uv --no-config run --isolated --frozen --no-dev python -I -m notebooklm_tools.plugin login --account YOUR_GOOGLE_EMAIL
   ```

   Sign in through the separate Firefox window. Keep the window open until the
   plugin confirms the account and closes it. The plugin keeps one encrypted
   session. On macOS, Keychain stores its encryption key. The server checks the
   account before it starts.

3. Add the checkout as a local marketplace and install the plugin.

   ```sh
   codex plugin marketplace add .
   codex plugin add gemini-notebook-automation@gemini-notebook-automation-local
   ```

4. Restart Codex and select **Gemini Notebook Agent Plugin**. Ask it to list the
   sources in a notebook by URL or title.

## Example requests

### Import a PDF

Put a file in `~/Documents/NotebookLM-Uploads`. Give Codex the file path and the
notebook URL.

> Add `~/Documents/NotebookLM-Uploads/notes.pdf` to the notebook at this URL.
> Give me the operation ID and check whether the source is ready.

The plugin saves a receipt for each import. If the response is lost, use the
same operation ID to check the saved result. Check the source status before you
use the content.

### Find sources

> Use Fast Research to find sources on this topic for the notebook at this URL.
> Summarize the results with links. Leave the sources for me to review before import.

### Download a Studio result

> Download the completed audio overview from the notebook at this URL.
> Give me the saved file path.

## More information

- [Setup, updates, and receipt checks](docs/CODEX_PLUGIN.md)
- [GitHub releases](https://github.com/drewmanole/gemini-notebook-agent-plugin/releases)
- [CLI and standalone MCP setup](docs/GETTING_STARTED.md)
- [MCP tools and command reference](docs/MCP_GUIDE.md)
- [Logo sources and checksums](assets/SOURCES.tsv)
- [MIT license](LICENSE)
