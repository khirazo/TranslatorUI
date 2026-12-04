# TranslatorUI

[日本語版](README-ja.md)

## Screenshot

![TranslatorUI text translation screen](docs/screenshot-text.png)

TranslatorUI is a local web UI for streaming text translation through OpenAI-compatible LLM
endpoints. It supports LM Studio and other compatible providers. PDF translation is intentionally
out of scope: this repository does not download, bundle, or run PDFMathTranslate.

The project is based on the MIT-licensed LocaLingo baseline; its MIT license is retained in
[`LICENSE`](LICENSE). See [`NOTICE`](NOTICE) for upstream attribution and provenance.

## Run locally

Install [uv](https://docs.astral.sh/uv/), copy `.env.template` to `.env`, and set the model ID and
endpoint exposed by your LLM server. `LLM_ENDPOINT` is the root URL without `/v1`.

```bash
./translator-ui.sh
```

On Windows PowerShell:

```powershell
.\translator-ui.ps1
```

To create a desktop shortcut on Windows, double-click `create-shortcut.cmd` and follow the
prompt. The shortcut starts the server and opens the browser when it is ready. If you move the
project folder, run the shortcut creator again and confirm replacement. This creates a shortcut;
it does not install dependencies or configure a provider. The creator and shortcut use a
process-only execution policy bypass; follow any organization-managed policy that disallows it.
Recreate existing shortcuts to use the current launch settings.

If Windows PowerShell 5 rejects the script under its execution policy, run it once without changing
the persistent policy:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\translator-ui.ps1
```

Follow an organization-managed group policy if it disallows this. For a downloaded checkout under
`RemoteSigned`, `Unblock-File .\translator-ui.ps1` is another option.

The wrappers prefer `uv run --locked` to resolve the locked environment, then run the server in the foreground
with that environment's Python, without an uv relay. If uv is
unavailable, they use an existing `.venv`; without one they only use a local Python 3.12+
installation when all dependencies are already present. They never install dependencies into the
global Python environment.

The service binds to `127.0.0.1:4568`. Add `--open-browser` on macOS/Linux/WSL or `-OpenBrowser`
on PowerShell to open the browser after the health check succeeds.

The server displays logs in the terminal. Press `Ctrl+C` to stop it. If you launched it in a
separate window, you can also close that window. On WSL, `--open-browser` uses `wslview` or
`cmd.exe /c start` to open the Windows default browser.

### Sharing a checkout between Windows and WSL

Windows and Linux virtual environments are not interchangeable. If WSL opens the same checkout
through `/mnt/<drive>/...` and both platforms use the default `.venv`, WSL's uv can replace the
Windows environment with a Linux one. Windows uv then cannot remove the Linux `lib64` link and
stops with `failed to remove file '.venv/lib64'`.

Separate checkouts are safest. If both platforms must share one checkout, use separate environment
directories before starting the wrappers:

```powershell
# Windows PowerShell, from the repository root
$env:UV_PROJECT_ENVIRONMENT = ".venv-win"
.\translator-ui.ps1
```

```bash
# WSL, from the same repository root
export UV_PROJECT_ENVIRONMENT=.venv-linux
./translator-ui.sh
```

Both directories are ignored by Git. You may run `uv sync --locked` once in each environment with
the corresponding variable set.

To repair a default `.venv` already replaced by WSL, first stop all TranslatorUI, Python, and uv
processes. First remove only `.venv` from Windows, then rerun the wrapper. `uv run --locked`
automatically recreates the Windows environment, so a manual `uv sync` is normally unnecessary.
This does not remove source files, `.env`, or `translator-ui.toml`.

```powershell
# Windows PowerShell, from the repository root
if (-not (Test-Path -LiteralPath .\pyproject.toml)) { throw "Run this from the repository root." }
Remove-Item -LiteralPath .\.venv -Recurse -Force
.\translator-ui.ps1
```

Only if Windows cannot delete `.venv` because of `failed to remove file '.venv/lib64'` or an
access-denied error, use WSL. Verify that the current directory is the intended repository root,
then remove only the virtual environment:

```bash
pwd
test -f pyproject.toml && test -d .venv || exit 1
rm -rf -- .venv
```

Return to Windows PowerShell in the repository root and rerun the wrapper:

```powershell
.\translator-ui.ps1
```

## Display language

Choose English or Japanese under **Translation settings → Display language**.
The browser remembers your selection. A URL such as `?locale=ja` overrides it
for that page without changing the saved preference. Without either setting,
TranslatorUI uses a supported browser language or falls back to English.
The display language is independent of the source and target languages.

## Provider configuration

For multiple providers, copy `translator-ui.toml.template` to `translator-ui.toml` and set
`TRANSLATOR_UI_CONFIG=translator-ui.toml` in `.env`. Keep API keys in `.env`; TOML contains only
the environment-variable name, such as `api_key_env = "OPENAI_COMPAT_API_KEY"`.

Enabled `openai_compatible` and ACP providers are available in the UI. ACP is disabled by default.
When enabling it, use an agent-advertised mode only when appropriate and use an array-form `command`
for a trusted local CLI only. Each translation uses a fresh session in a reusable child process and
the dedicated empty `acp-workspace` directory; TranslatorUI
offers no filesystem or terminal capability and rejects every permission request. Models and effort
choices come from the agent's capabilities. An agent that does not expose a model selector appears
as **Agent default** and retains its own default model. Network and authentication environment for
the ACP child process are managed separately by the selected CLI. By default the child receives only
process-runtime variables; list any additional variable *names* in the ACP provider's `environment`
array (never put their values in TOML). TranslatorUI runs one ACP child process at a time to avoid
accidentally overlapping agent sessions.
The process is stopped on application shutdown or interrupted operations. Agent-managed history and
process state may persist between sessions.

`mode = "ask"` is appropriate only when the selected agent advertises that mode (such as IBM Bob).
Codex ACP wrappers can advertise different mode identifiers; leave `mode` unset unless the wrapper
advertises a supported mode.

Before enabling ACP, verify the actual stdio command. Do not assume that a coding CLI exposes
`<cli> acp`: Codex can use the separate wrapper
`npx -y @agentclientprotocol/codex-acp@2.5.0`. The template also includes IBM Bob Shell and
Claude Agent examples; all three completed basic text translations on November 26, 2026. The
pinned wrappers and agent behavior must be revalidated before use. If no working ACP command is
available, leave the provider disabled; TranslatorUI's OpenAI-compatible providers remain available.

Each provider may retain its legacy `model` field and add one or more
`[[providers.model_overrides]]` entries. An override supplies a display name and, where needed, a
model-specific `translation_profile` such as `plamo3`; ordered `[[providers.model_rules]]` entries
provide a validated regular-expression fallback. Exact overrides take precedence over rules, then
the provider default. At startup and after **Reload settings**, the UI refreshes the provider's
`/v1/models` catalog and offers only currently reported IDs, enriched by that TOML metadata. A model
entry can expose an optional allowlist of `efforts`; only models that declare an `effort_request_field`
send that value upstream. The **Reload settings** button rereads
`.env` and the selected TOML without restarting the app. Parent-process environment
variables override `.env`; failed reloads leave the running configuration unchanged.

The `plamo3` profile sends PFML3 directly as a streaming OpenAI-compatible
Completions `prompt`, bypassing the model's chat template. Its default endpoint is
`/v1/completions`; set `completions_endpoint` in a provider entry, or
`LLM_COMPLETIONS_ENDPOINT` in legacy `.env` configuration, only when the server
uses a different route. PLaMo does not automatically retry through Chat
Completions because that may apply an incompatible chat template.

`max_tokens` is an output cap, not a model context-window setting. Its provider default is 4,096;
set `max_tokens` in a `model_overrides` entry when a specific model needs a different cap. The
model-specific value takes precedence. Keep the input plus output within the actual context length
configured by the upstream runtime.

To save named UI selections as profiles, set `allow_profile_writes = true`. TranslatorUI then writes
only the fixed sidecar `translator-ui.profiles.toml` (or the configured `profiles_file`), never the
connection TOML or `.env`. Profile writes use a revision check and atomic replacement, so a manual
edit made after the profile list was loaded is rejected rather than overwritten.

The `generic` translation profile sends a model-neutral translation instruction through Chat
Completions and preserves XML, HTML, placeholders, and code structure while translating
natural-language text. It does not send PLaMo-specific prompt tokens or stop tokens.

The UI remembers the selected provider, model, effort, source and target languages, and Japanese
writing style in the browser's local storage for this origin. It does not store source text,
translations, API keys, endpoints, or configuration values. Saved provider choices are validated
against the current configuration on the next load; unavailable values fall back safely to the
current defaults.

## Translation history

Saving translation history is disabled by default. To enable it, set `save_translations = true`
under `[app]` in `translator-ui.toml`. If you use the legacy `.env` configuration without a TOML
file, set `SAVE_TRANSLATIONS=true` instead.

The first saved translation creates `data/translations.json` in the project root. The file
contains the original and translated text in plain JSON.

## Proxy configuration

TranslatorUI uses the standard HTTPX proxy environment variables for outbound OpenAI-compatible
LLM requests: `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, and `NO_PROXY`. Copy the commented examples
in `.env.template` to the Git-ignored `.env` and set only the variables required by your network.
For a typical HTTP forward proxy, use an `http://` proxy URL even when the LLM endpoint itself uses
HTTPS. Keep local LM Studio traffic out of the proxy with:

```dotenv
NO_PROXY=localhost,127.0.0.1,::1
```

Proxy URLs may contain credentials, so treat them as secrets: place real values only in `.env` or
the process environment, never in `translator-ui.toml`, documentation, logs, or commits. Proxy
behavior and authentication compatibility are provided by HTTPX and the configured proxy. Proxy
configuration applies process-wide; it cannot currently be selected per provider.

## Verify

```bash
curl http://localhost:4568/health
```

The expected response is `{"status":"ok"}`. Translation requests are sent to the same-origin
`/api/translate-text` endpoint and are delivered as Server-Sent Events.

## License and attribution

TranslatorUI is based on the MIT-licensed [LocaLingo](https://github.com/soukouki/LocaLingo)
project. The upstream copyright notice and MIT license text are retained in
[`LICENSE`](LICENSE); [`NOTICE`](NOTICE) records the baseline and provenance of
upstream-derived portions.

### PLaMo 3 Translate model terms

Preferred Networks (PFN) distributes the PLaMo 3 Translate model weights (0.8B, 2B, 8B, and 31B) under the
[PLaMo Community License](https://plamo.preferredai.jp/info/plamo-community-license-en).
PFN's model cards say personal and non-commercial
use is free without prior registration. Commercial use requires registration or a separate
agreement, depending on revenue or sales.

Before using a model, find its model card in the [official PLaMo 3 Translate collection](https://huggingface.co/collections/pfnet/plamo-3-translate).
Review its License section for thresholds and procedures, and consult the full license for the governing terms.
