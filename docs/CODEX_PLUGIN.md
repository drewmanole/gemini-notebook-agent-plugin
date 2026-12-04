# Gemini Notebook setup for Codex

Gemini Notebook Agent Plugin includes a local MCP server and three skills for
sources, research, and Studio. It uses the notebooks available to the Google
account you select.

## Sign in to your account

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and
[Firefox](https://www.firefox.com/). Make sure the Codex desktop app can find
`uv` on its executable path. In a local terminal, open the checkout. Replace
`YOUR_GOOGLE_EMAIL` with the address of a Google account that has access to
Gemini Notebook. Run the sign-in command.

```sh
uv --no-config run --isolated --frozen --no-dev python -I -m notebooklm_tools.plugin login --account YOUR_GOOGLE_EMAIL
```

Sign in through the separate Firefox window. Keep the window open while the
plugin checks the account. After Google confirms the selected account, the
plugin closes that window and removes its temporary Firefox profile. Wait for
the terminal to confirm that it saved the session. The plugin waits up to
10 minutes for sign-in.

If Firefox is outside its default installation directory, add `--firefox`
and the absolute path to its executable to the login command.

The plugin uses Protected Mode and keeps one encrypted session in
`~/.notebooklm-codex`. On macOS, Keychain stores the encryption key. The
plugin checks the saved account before the MCP server starts.

If the session expires, repeat the sign-in command with the same email
address. The plugin checks that you sign in to the saved account. If the MCP
server is running, call `refresh_auth` to load the new session. If the
server did not start, restart Codex after sign-in. The account check
requires a direct connection to Google. If the connection fails, restore it
and start the server again.

## Set the source options

Put files for import in `~/Documents/NotebookLM-Uploads`. Create this directory if it does not exist. To permit other local directories, set their absolute paths in `~/.notebooklm-codex/plugin.toml`. Use paths without symbolic links.

```toml
[sources]
allowed_file_dirs = ["/absolute/path/to/selected/files"]
url_rpc = "v1"
```

The default URL method is `v1`. Set `url_rpc` to `v2` only after you confirm
that this method works for the selected account. Restart Codex after you
change the settings. Keep the original operation ID if an earlier write is
unconfirmed.

## Install the plugin

From the checkout, add this repository as a local marketplace and install the plugin.

```sh
codex plugin marketplace add .
codex plugin add gemini-notebook-automation@gemini-notebook-automation-local
```

Restart Codex and select **Gemini Notebook Agent Plugin**. Give Codex a
notebook URL or title. Ask it to list the sources to check the connection.

## Update the plugin

Stop running copies of this MCP server. In the same checkout, get the release
that you want to install. Run the `codex plugin add` command above again and
restart Codex. The update uses your saved session and operation journal.

## Check imports

Supply an operation ID for each source. Keep the IDs after an interruption. Use `operations_get` to read the saved receipt. Use `operations_reconcile` to read the current state of an exact source ID. An `ok` receipt confirms the write. Check `processing_status` before you use the source. If the receipt shows `not_sent`, correct the local input before you request a new operation. If it shows `unknown`, keep the original ID and check the notebook before you request another write.

For `batch(action="add_source")` and a `pipeline` run that adds sources, supply one UUID in `operation_id`. Keep the notebook selection and the source or pipeline inputs the same if you repeat the call. Read each source receipt with its own `operation_id`. An unconfirmed source stops the remaining writes.

Confirm Studio and notebook deletion steps before a pipeline run. Confirm Studio creation for a batch. In a pipeline that adds sources, put notebook and Studio writes after the first source. If a repeat finds the first source receipt, it stops before these other writes. Check their status before you request them again.
