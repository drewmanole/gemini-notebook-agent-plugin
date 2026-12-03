# Gemini Notebook Automation for Codex

The desktop plugin includes the Gemini Notebook MCP server and three skills for sources, research, and Studio. It uses the notebooks available to one Google Automation account.

## Set up the Automation account

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and [Firefox](https://www.firefox.com/). Make sure the Codex desktop app can find `uv` on its executable path. From a clean checkout of this fork, run the command below in a local terminal. Replace `YOUR_AUTOMATION_EMAIL` with the Google email address for the Automation account.

```sh
uv --no-config run --isolated --frozen --no-dev python -I -m notebooklm_tools.plugin login --account YOUR_AUTOMATION_EMAIL
```

Sign in through the separate Firefox window. Keep that Firefox open while the
setup checks the account against Google's Notebook page. After Google confirms
the Automation account, the setup closes that Firefox and removes its
temporary profile. Wait for the terminal to confirm that it saved the session.
The setup waits up to 10 minutes for sign-in.

If Firefox is outside its default installation directory, add `--firefox`
and the absolute path to its executable to the login command.

Protected Mode is required. On macOS, Keychain stores the encryption key. The plugin stores the encrypted session in `~/.notebooklm-codex` and checks the saved account before the MCP server starts.

If the session expires, repeat the terminal login. If the MCP server is running, call `refresh_auth` to load the new session. If the server did not start, restart Codex after login. The account check requires a direct connection to Google. If Google is not available, correct the connection and start the server again.

## Set the source options

Put files for import in `~/Documents/NotebookLM-Uploads`. Create this directory if it does not exist. To permit other local directories, set their absolute paths in `~/.notebooklm-codex/plugin.toml`. Use paths without symbolic links.

```toml
[sources]
allowed_file_dirs = ["/absolute/path/to/selected/files"]
url_rpc = "v1"
```

The default URL method is `v1`. Set `url_rpc` to `v2` only after you confirm that this method works for the Automation account. Restart Codex after you change the settings. Keep the original operation ID if an earlier write is unconfirmed.

## Install the plugin

From the checkout, add this repository as a local marketplace and install the plugin.

```sh
codex plugin marketplace add .
codex plugin add gemini-notebook-automation@gemini-notebook-automation-local
```

Restart Codex and select **Gemini Notebook Automation**. Use a notebook URL or title in your request. Try listing the sources in an Automation notebook to check that the connection works.

## Check imports

Supply an operation ID for each source. Keep the IDs after an interruption. Use `operations_get` to read the saved receipt. Use `operations_reconcile` to read the current state of an exact source ID. An `ok` receipt confirms the write. Check `processing_status` before you use the source. If the receipt shows `not_sent`, correct the local input before you request a new operation. If it shows `unknown`, keep the original ID and check the notebook before you request another write.

For `batch(action="add_source")` and a `pipeline` run that adds sources, supply one UUID in `operation_id`. Keep the notebook selection and the source or pipeline inputs the same if you repeat the call. Read each source receipt with its own `operation_id`. An unconfirmed source stops the remaining writes.

Confirm Studio and notebook deletion steps before a pipeline run. Confirm Studio creation for a batch. In a pipeline that adds sources, put notebook and Studio writes after the first source. If a repeat finds the first source receipt, it stops before these other writes. Check their status before you request them again.

Before you update the plugin, stop running copies of its MCP server. The new server transfers the existing receipts when it first opens the journal. Use the updated server to access the journal after this transfer.
