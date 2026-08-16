# qgis-agent

A terminal app for doing GIS work in QGIS by asking for it in plain language.

You type a request in plain language; the model discovers the right Processing
algorithm, reads its real parameter schema, runs it headlessly through
`qgis_process`, verifies the output and reports back with file paths.

```
╭──────────────────────────────────────────────────────────────╮
│ QGIS Agent                                                   │
│ QGIS 4.2.0 · 761 algorithms · opencode-go/gpt-5.6-luna       │
│ workspace: /Users/you/qgis-agent-workspace                   │
╰──────────────────────────────────────────────────────────────╯

qgis ❯ clip the roads layer to the city boundary and save it as roads_city.gpkg

◆ thought for 2s · ~180 tokens
▸ inspect_data  roads.gpkg — 48,211 features, EPSG:27700
▸ list_algorithms  6 matches for 'clip vector'
▸ algorithm_help  native:clip
▸ run_algorithm  native:clip → roads_city.gpkg — roads_city (3,814 features, MultiLineString)
▸ make_project  layer order: roads_city · city_boundary — zoomed to roads_city

Clipped to the boundary: 3,814 of 48,211 roads, EPSG:27700, in roads_city.gpkg.
```

## How it fits together

| piece | what it does |
| --- | --- |
| `qgis_agent.py` | the app: agent wiring, event rendering, slash commands |
| `qgis_ui.py` | the full-screen UI (output pane, status bar, input line) and the `--plain` console |
| `qgis_browser.py` | the curses folder picker behind `/move` |
| `qgis_mcp_server.py` | MCP server exposing QGIS as tools (zero dependencies) |
| `qgis_common.py` | QGIS discovery, headless env, cached algorithm catalogue |
| `qgis_secrets.py` | provider registry and keychain-backed key storage |
| `system_prompt.md` | the agent's briefing, filled in with your real install's details |

Model access comes from whatever provider you connect: the app shells out
to `opencode run --format json` with a generated config (`~/.qgis-agent/generated/`)
that registers the QGIS MCP server and a dedicated `qgis` agent, then renders the
event stream. Your global opencode config is not modified — it is merged with the
generated one via `OPENCODE_CONFIG`, and any other MCP servers you have are
switched off for QGIS sessions to keep the context clean.

QGIS work goes through `qgis_process` (QGIS Processing Executor) run headlessly
with `QT_QPA_PLATFORM=offscreen` and the bundle's `PROJ_DATA`/`GDAL_DATA`, so it
never needs QGIS Desktop to be open — though `open_in_qgis` will open results in
the GUI when you want to look at them.

## Requirements

- QGIS installed (auto-detected under `/Applications`; override with `QGIS_PROCESS`)
- [`opencode`](https://opencode.ai) on PATH — it supplies the agent loop and
  model access
- python3 (the system one is fine — there is nothing to install)
- a model: an API key for any major provider, a local runtime like Ollama, or an
  opencode subscription. See **Connecting a model** below.

Developed and tested on macOS with QGIS 4.2. The QGIS discovery, keychain
storage and "open in QGIS" paths are macOS-first; everything else is portable.

## Install

```bash
git clone https://github.com/m8y2/qgis-agent.git
cd qgis-agent
./install.sh
```

`install.sh` symlinks `qgis` and `qgis-agent` into the first writable directory
it finds on your PATH (`/opt/homebrew/bin`, `/usr/local/bin`, or `~/.local/bin`).
There is nothing to build and no Python packages to install.

Then connect a model provider:

```bash
qgis
qgis ❯ /connect
```

## Run it

From any directory:

```bash
cd ~/gis/my-project
qgis
```

**The directory you launch from is the workspace** — your data is already there,
outputs land next to it, and the agent's writes are confined to it.

The app runs full-screen: output scrolls in the pane above, a status bar shows
the model, workspace and last context size, and your input line stays pinned at
the bottom where nothing can overwrite it. Mouse wheel, PgUp/PgDn or Shift+↑/↓
scroll; ↑/↓ recall previous prompts; ⌥←/→ move by word and Ctrl-A/E/K/U/W edit
the line. **Ctrl-C quits**, or stops the turn first if one is running and quits
on the next press; Ctrl-D and `/quit` also exit. However you leave, the app
prints the command to resume that session. Esc Esc stops a running turn
without quitting, and typing a new instruction mid-turn interrupts and redirects
the agent.

`--plain` gives the old line-by-line mode instead, which keeps native terminal
scrollback and mouse selection.

Flags:

```
-w, --workspace DIR   work somewhere other than the current directory
-m, --model NAME      e.g. opencode-go/kimi-k3 (default picked from your subscription)
    --plain           line-by-line mode with native scrollback
    --allow-bash      also let the model run shell commands (off by default)
    --verbose         raw events, full tool output, model reasoning
    --refresh         rebuild the cached algorithm catalogue
qgis-agent "one-shot prompt"   run a single prompt and exit
```

## Commands

```
/help /new /connect /providers /disconnect /model /models /move /ws /ls /open
/algos /tools /plugin /clean /cost /select /copy /thinking /mode /effort
/resume /env /verbose /clear /quit
```

`/algos <keywords>` searches the 761 installed algorithms locally — no model call,
no tokens. `/open file.gpkg` opens a result in QGIS Desktop. `/new` starts a fresh
session when you switch to an unrelated task.

**`/move`** opens a full-screen folder browser for choosing the workspace:
arrow keys to move, Enter to open a folder, `s` to select the one you are in,
`n` to create a folder, `h` to show hidden files, `q` to cancel. It shows how many
spatial files each folder holds so you can find your data. `/ws <path>` does the
same thing non-interactively.

**`/model`** takes loose names — no provider prefix, no exact spelling:

```
/model deepseek flash     → opencode-go/deepseek-v4-flash
/model dsf                → opencode-go/deepseek-v4-flash
/model dsp                → opencode-go/deepseek-v4-pro
/model kimik3, k3         → opencode-go/kimi-k3
/model luna, gpt5.6, g5l  → opencode-go/gpt-5.6-luna
/model gl53, q38, m3      → glm-5.3, qwen3.8-max, minimax-m3
/model kimi               → ambiguous, lists kimi-k2.6 / kimi-k3 / kimi-k2.7-code
```

`/effort` sets how hard the model thinks — `minimal`, `low` (default), `medium`,
`high`, `max`, or `default` to leave it to the model. Lower effort means
noticeably faster first responses.

Initials work because matching falls back to a subsequence test. Subscription
(`opencode-go`) models win over free ones when both match, but a full id you type
exactly — `opencode/deepseek-v4-flash-free` — is always honoured as-is. A name
that matches nothing is rejected rather than saved. `/models` lists everything
grouped by provider. The same matching applies to `-m/--model` on the command line.

## First run

The first launch walks through two things: connecting a model provider, and
surveying your QGIS plugins. The plugin step shows you the exact prompt it will
send to the model and asks before running it. Either step can be skipped and run
later with `/connect` and `/plugin`. It happens once per installation.

## Approving what the agent does

`/mode` sets how much the agent may do unattended:

```
manual   ask before every action it takes
auto     run the safe ones, ask before deleting or overwriting   (default)
free     run everything without asking
```

Reading is never interrupted: searching algorithms, reading schemas, inspecting
data and listing the workspace always run. Everything that writes, deletes,
styles or opens QGIS goes through the mode. When asked, `y` allows once, `a`
allows that tool for the rest of the session, `n` declines and tells the agent
to ask what you would prefer instead. Deleting files always asks unless you are
in `free`.

The approval question is answered in the app, over a socket private to your
user account, so the model never decides its own permissions.

## Connecting a model

`/connect` walks you through it:

```
qgis ❯ /connect
   1. Anthropic (Claude)     key from console.anthropic.com/settings/keys
   2. OpenAI                 key from platform.openai.com/api-keys
   3. Google (Gemini)        key from aistudio.google.com/apikey
   4. OpenRouter             key from openrouter.ai/keys
   5. xAI (Grok)             key from console.x.ai
   6. Groq                   key from console.groq.com/keys
   7. Mistral                key from console.mistral.ai/api-keys
   8. DeepSeek               key from platform.deepseek.com
   9. Ollama (local)         http://localhost:11434/v1
  10. LM Studio (local)      http://localhost:1234/v1
  11. llama.cpp server (local)  http://localhost:8080/v1
  12. Custom OpenAI-compatible endpoint (any host or local server)
```

Pick a cloud provider and paste the key — it is typed masked and never appears in
the transcript. Pick a local runtime and you are asked only for the base URL and
model name, since no key is needed. The custom option takes any
OpenAI-compatible endpoint: an id, a base URL, model names, and a key if the
endpoint wants one.

**Where keys are kept.** In the macOS keychain (service `qgis-agent`), or a
`0600` file under `~/.qgis-agent/` on other systems. They are never written into
the generated opencode config, the repo, the logs or the transcript — the config
refers to them as `{env:VAR}` and the value is injected into the model process's
environment at launch. `/providers` lists what is connected without showing any
key; `/disconnect` removes a provider and deletes its key.

An opencode subscription works too: log in with `opencode auth login` and its
models appear alongside anything you connect here.

## Resuming a session

On exit the app prints the command to pick the conversation back up:

```
17.3k tokens billed this run · resume with:
qgis session ses_ff56ce5a5ffeTUe8HYgnVYCoqz
```

Paste that line back into any terminal and the agent continues where it left off,
in whatever directory you run it from. `qgis -c` resumes the most recent session
without needing the id, `-s ses_…` does the same explicitly, and `/resume` prints
the command mid-session.

## Reading the transcript

Three kinds of line, kept clearly apart:

- **What the model says to you** — always shown, in full. `**bold**`,
  `*italics*` and `` `code` `` are styled in place with the markers hidden;
  everything else comes through as written.
- **What it did** — one line per tool call: `▸ run_algorithm native:buffer →
  towns_2km.gpkg — 3 features, MultiPolygon`. `/verbose` swaps these for the full
  arguments and raw tool output.
- **What it thought** — collapsed into `◆ thought for 8s · ~1.2k tokens`. The
  header stays in the transcript as a record of where time went; click it (or the
  status bar, or `/thinking`) to expand the reasoning and click again to
  collapse. The clicked line stays under your cursor, and toggling is
  retroactive, so thoughts from earlier in the session can be read at any point.

Scrolling: mouse wheel, PgUp/PgDn, or Shift+↑/↓.

## Copying text

Drag across the transcript to highlight it and the selection is copied to the
clipboard when you release — the app handles selection itself (the same approach
opencode takes), so highlighting, wheel scrolling and click-to-expand all work at
once. A plain click still expands a thought; only a drag selects.

The input line behaves the same way: click to put the cursor where you clicked,
drag to select what you have typed (copied on release), then type to replace the
selection or Backspace to delete it.

`/copy` puts the agent's last reply on the clipboard, Ctrl-V (`/select`) steps
through whole messages with ↑/↓ so `y` copies one,.

## Interrupting and steering

Type a new instruction while a turn is running and press Enter: the current turn
is stopped at once and the model picks up your new instruction with everything it
already did still in context. Esc Esc stops without replacing it. Whatever files
were already written stay put.

## Plugins and basemaps

`/tools` lists what the agent can reach, and `qgis_list_plugins` shows your
plugins split into two groups: those `qgis_process` loads as Processing providers
(usable headlessly, and `qgis_enable_plugin` can load an installed one on demand)
and those that are GUI-only.

`/plugin` walks every plugin you have installed, loads the ones that expose
Processing algorithms, re-indexes the catalogue and rewrites the system prompt so
the model knows what it can reach. Run it once, and again after you install or
update a plugin.

**Basemaps is wired in specially.** The agent reads the plugin's own catalogue —
360 basemaps across 14 providers on this machine, including your custom MapTiler
and Yandex entries — and can add one to the workspace:

```
qgis ❯ add an Esri satellite basemap
▸ list_basemaps 'satellite'
▸ add_basemap Esri Raster / World Imagery
    OK: wrote World_Imagery.xml — XYZ raster tiles, EPSG:3857, zoom ≤ 18
```

The result is a GDAL XYZ tile layer that QGIS Desktop opens and the raster
algorithms can read, so you can clip imagery to an area, hillshade it, or use it
as a backdrop. Caveats the agent will tell you about: tiles stream on demand (it
clips to your area of interest first), providers needing an API key must have it
set in the plugin, and WMTS/vector-tile entries are view-only in QGIS Desktop
because `qgis_process` cannot read them.

## Showing results in QGIS

`qgis_make_project` writes a real `.qgs` project rather than opening loose files,
which is what makes layer order and zoom reliable. Order is specified top-first,
so contours land above their DEM; the canvas opens on the layer that just
changed rather than wherever the map was last sitting. Both are verified by
loading the generated projects back through `qgis_process`.

`qgis_style_layer` writes a `.qml` next to the data and `qgis_make_project`
embeds it in the project, so styling cannot silently fail. It covers:

- **vectors** — fill/line colour, outline, width, plus `label_field` for labels
  that curve along lines with a white halo (contour heights, place names);
- **rasters** — `values` for an exact value→colour map where unlisted values stay
  transparent (masks like "slopes over 30°" sitting over a hillshade), or `ramp`
  for continuous surfaces, with `opacity` and `blend_mode` for relief shading.

Colours come from the palette in the system prompt rather than QGIS's defaults,
and the generated QML is accepted by `native:setlayerstyle`.

## Replacing results

Ask for a change to something the agent already produced and it replaces the file
rather than piling up versions: it writes the new result, deletes the superseded
one (`qgis_delete_files`, workspace-only, never your source data), and re-opens it
in QGIS Desktop if that layer was on screen. QGIS keeps a layer entry pointing at
a file that no longer exists, so it will tell you when to drop the stale layer
from the Layers panel.

## The workspace

The workspace is the directory you ran `qgis` in. Everything the agent writes
lands there; data anywhere else on disk can be read by absolute path but never
overwritten. Resolution order is `--workspace`, then `$QGIS_AGENT_WORKSPACE`,
then the current directory, falling back to `~/qgis-agent-workspace` if the
current directory is not writable.

`/move` and `/ws` switch it mid-session; that is not remembered between runs,
because the next launch takes its cue from your shell again. Launching from a
broad location like your home folder works but is flagged in the banner, since
the write sandbox is then everything below it.

Writes are restricted to the workspace: an algorithm output pointed anywhere else
is rejected before it runs. Intermediates requested as `TEMPORARY_OUTPUT` are
materialised into `_intermediate/` (each `qgis_process` call is its own process,
so in-memory layers cannot survive between steps), and `/clean` clears them.

The agent has no shell and no file-editing tools unless you pass `--allow-bash`.

## What the model is told

`system_prompt.md` is rendered at launch with the facts of *your* install — QGIS
and GDAL/PROJ/GEOS versions, the provider table with algorithm counts, the
workspace path, and a cheat-sheet of common algorithm ids filtered to the ones
actually present. On top of that it carries the workflow (inspect data → search
algorithms → read the parameter schema → run → verify) and the rules that
otherwise cause silent failures: uppercase parameter names, enum values as
integers, CRS-unit traps (a 50 m buffer on an EPSG:4326 layer is 50 degrees),
CRS-match requirements, output format by extension, and how to recover from the
specific errors QGIS emits.

Tools available to it:

| tool | purpose |
| --- | --- |
| `qgis_list_algorithms` | keyword search across all installed algorithms |
| `qgis_algorithm_help` | exact parameter schema, enum options, defaults |
| `qgis_run_algorithm` | run an algorithm, then verify what it produced |
| `qgis_check_job` | wait on a run that outlived the 60s MCP call limit |
| `qgis_inspect_data` | CRS, extent, geometry type, feature count, fields |
| `qgis_list_workspace` | what data is available |
| `qgis_style_layer` | colours, labels and raster ramps (writes a `.qml`) |
| `qgis_make_project` | a `.qgs` with explicit layer order, zoom and styles |
| `qgis_open_in_qgis` | open a single file or project in QGIS Desktop |
| `qgis_delete_files` | remove superseded outputs from the workspace |
| `qgis_read_text_file` / `qgis_write_text_file` | text I/O inside the workspace |
| `qgis_list_plugins` / `qgis_enable_plugin` | see and load Processing plugin providers |
| `qgis_list_basemaps` / `qgis_add_basemap` | the Basemaps plugin catalogue |

## Long-running algorithms

opencode gives an MCP tool call 60 seconds. Anything slower than that used to die
with `MCP error -32001: Request timed out`, and the agent would retry it forever.
Runs now continue in the background and report `STILL RUNNING` with a job id,
which the agent waits on with `qgis_check_job` — so contours over a large DEM, a
GRASS routine or a clip of a big raster all complete normally.

Interrupting kills the whole process group, so opencode, the MCP server and any
`qgis_process` it started all stop together. Tool calls still in flight when you
interrupt are shown as `⚠ … still running when the turn stopped` rather than
silently vanishing from the transcript.

## Running more than one at a time

Each workspace gets its own generated opencode config (keyed by a hash of the
path, written atomically), so two or more sessions in different folders no longer
overwrite each other's settings — which previously sent every agent's output into
whichever workspace started last.

## Token use

After each turn you get a line like:

```
[context 21.4k · replies 1.2k · 9 steps → 190.4k billed · 84.1k cached]
```

- **context** — how big the conversation actually is (the largest single request).
- **billed** — the sum across steps. Every tool call starts a new step that
  re-sends the whole conversation, so a 9-step turn bills roughly 9× the context.
  This is how the API works, not a bug; `cached` is the part the provider served
  from its prompt cache at a discount.

What keeps it down:

- tool output is deliberately terse, because it is re-sent on every later step —
  `qgis_list_algorithms` returns 15 one-line results by default (raise it with
  `limit` when a search is genuinely too narrow), and `qgis_algorithm_help`
  prints one line per parameter
- a fresh `/new` session after finishing a task, rather than letting an unrelated
  transcript ride along
- being specific: "clip roads.gpkg to city.gpkg" is one or two steps, while "sort
  out my roads data" costs a dozen

`/cost` shows the running total at any point.

## Notes

- The algorithm catalogue is cached for 24h in `~/.qgis-agent/cache`; use
  `--refresh` after installing a plugin that adds algorithms.
- Set `QGIS_AGENT_FAST=1` to skip loading plugins on every `qgis_process` call
  (faster startup, plugin algorithms unavailable).
- `~/.qgis-agent/` holds settings, history, cache and the generated opencode
  config — delete it to start over.

## Licence

MIT — see [LICENSE](LICENSE).
