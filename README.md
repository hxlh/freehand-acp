# freehand-acp

Use [Freehand](https://github.com/microsoft/FreeHand) from editors that speak the
[Agent Client Protocol](https://agentclientprotocol.com/) (ACP), such as Zed.

> **Unofficial.** This is an independent adapter, not part of Freehand and not affiliated with Microsoft. It was
> written for [microsoft/FreeHand#67](https://github.com/microsoft/FreeHand/issues/67).

The editor starts `freehand-acp` and talks ACP to it. For each prompt the adapter runs Freehand's own headless mode,
`freehand -p - --json` (with `--resume` after the first prompt), and turns the events Freehand prints into what the
editor shows: the streamed reply, the model's reasoning, each command with its output, the context meter, and the
moments the model edits its own context. Freehand itself is not changed or imported.

## What you get

| In the editor | From Freehand |
|---|---|
| Streamed reply and reasoning | `text` and `reasoning` events |
| Each command as an `execute` tool call showing the command, its output in a terminal view (clients that support the `_meta.terminal_*` extension, such as Zed) or a code block, and its status | `tool_start` / `tool_end` (`[exit N]`, `[killed …]`) |
| Context used, window size and cost | the session's meter (`usage_update`) |
| "The model edited its own context (~48.2K → ~12.0K tokens, 12 → 5 items)" | `context_edit`, as `compaction_update` when the editor supports it, else a short entry in the thread |
| Stop | SIGINT to Freehand, which interrupts the turn as a person would and keeps the session consistent |
| Model and reasoning effort pickers | `--model` / `--effort` for the next runs (`Default` leaves Freehand's own choice) |
| Session history and reload | sessions you started here, and Freehand sessions started in the same folder from the terminal or web UI |
| Mentions (`@file`), pasted files, images | `@path` in the message, files in `<file>` blocks, images saved to a file the message names |

By default the adapter adds nothing to the model input. It never asks for permission (Freehand has no approval
step), and Freehand runs its own commands rather than the editor's terminal.

## Requirements

- Freehand, installed and signed in (`freehand login`, or an API key / gateway in `~/.freehand/config.json`).
  Freehand runs on macOS and Linux; on Windows, use WSL (see below).
- Python 3.10 or later, and [uv](https://docs.astral.sh/uv/) (recommended).

**Freehand has no sandbox:** the model's commands run with your permissions and nothing asks first. That stays true
when an editor drives it. Read [Freehand's security notes](https://github.com/microsoft/FreeHand/blob/main/docs/security.md).

## Install

```bash
uv tool install git+https://github.com/yophon/freehand-acp
freehand-acp --version
```

## Set up your editor

### Zed (macOS, Linux)

Add a custom agent to your Zed settings:

```json
{
  "agent_servers": {
    "Freehand": {
      "type": "custom",
      "command": "freehand-acp",
      "args": []
    }
  }
}
```

Then pick **Freehand** in the agent panel's new-thread menu. If Zed cannot find the command, use the full path from
`which freehand-acp`.

### Zed on Windows, with Freehand in WSL

Install Freehand and freehand-acp inside WSL, then let Zed start the adapter through `wsl.exe`. A login shell
(`bash -lc`) gives it the same `PATH` and environment (for example an API key variable) as your WSL terminal:

```json
{
  "agent_servers": {
    "Freehand": {
      "type": "custom",
      "command": "wsl.exe",
      "args": ["-e", "bash", "-lc", "freehand-acp"]
    }
  }
}
```

The adapter translates the Windows paths the editor sends (`D:\work\app`, `file:///D:/work/app`,
`\\wsl.localhost\Ubuntu\home\me\app`) into WSL paths. Projects inside the WSL file system are much faster for Freehand
than projects on `/mnt/c` or `/mnt/d`.

### Other ACP clients

Any client that can start an ACP agent over standard input and output can run `freehand-acp` the same way.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `FREEHAND_ACP_FREEHAND` | `freehand` on `PATH` | the command that runs Freehand (a command line, split like a shell would) |
| `FREEHAND_ACP_HOME` | `~/.freehand-acp` | where the adapter keeps its session records and attachments |
| `FREEHAND_HOME` | `~/.freehand` | Freehand's own home, read for session history and usage |
| `FREEHAND_ACP_LOG` | `WARNING` | log level of the adapter's messages on standard error |

## Slash commands

Send a command as a single line without attachments or mentions. Adapter commands do not call the model or run the
adapter's turn hooks. Unrecognized commands still go to Freehand as regular prompts.

| Command | Behavior in ACP |
| --- | --- |
| `/help` | Lists available commands and client/terminal equivalents. |
| `/model [NAME\|default]`, `/effort [LEVEL\|default]` | Read or change the current session's config and update the client's selectors. Provider and global Freehand defaults are unchanged. |
| `/thinking [full\|titles\|off]` | Controls future reasoning updates: full summaries, a short marker, or no summary events. Does not change reasoning effort, stored Freehand history, or messages already shown by the client. |
| `/rename TITLE`, `/status`, `/usage` | Rename this session, show its configuration, or show usage recorded locally. |
| `/skills`, `/mcp [SERVER]` | List the skills reported by `freehand skills`, list MCP servers, or list a configured server's tools without calling them. |
| `/copy [N]`, `/copy code [N [BLOCK]]` | Put the selected reply or code block in the chat for the client's Copy button. It does not write to the browser clipboard directly. |
| `/context` | Return the host path of the editable Freehand transcript. Use a host editor while the session is idle; the adapter does not launch `$EDITOR` or send the transcript body to chat. |
| `/fork` (alias `/branch`) | Make a separate copy of the current transcript, not the workspace. The slash command leaves the current conversation in place. Clients such as Codeg can also open a branch with ACP `session/fork` (tail only). |
| `/diff [all] [PATH]` | Compare files against the last checkpoint (first with `all`), optionally restricted to a relative path. Includes changes made outside the model turn; this is a file comparison, not proof of authorship. |
| `/undo` → `/undo confirm TOKEN` | Preview and then restore files from the last successful, owned checkpoint. Refuses later edits to affected files and overlapping checkpoints; does not rewind chat, model context or memories. Run this only when other processes are not modifying the workspace. |
| `/export [html\|md]` | Save the native export to `$FREEHAND_ACP_HOME/exports/` (default `~/.freehand-acp/exports/`) and return the host path. No custom paths. May include hook context and tool output not shown in ACP. |
| `/login` | Points to ACP terminal authentication or `freehand login` on the host. Never paste credentials into chat. |

`/new` (`/clear`), `/resume`, `/quit` (`/exit`), `/theme`, `/vim`, `/mouse`, and `/logout` give client or host-terminal
instructions when typed manually. They are not listed as executable ACP actions: an agent cannot switch the
client's conversation, close its UI, change browser settings, or reproduce its terminal key/mouse features.
Freehand logout affects shared credentials and stays in the host terminal.

Native operations and per-turn snapshots use the existing Freehand Python runtime (tested with Freehand 0.1.2 on
Linux; Git is needed for snapshots). Standard `uv`, `pipx`, and `pip` Freehand entry points with a Python shebang
are discovered automatically. Set `FREEHAND_ACP_NATIVE_PYTHON` to an absolute path to the Python that can import
Freehand if your CLI is wrapped or otherwise cannot be detected. No extra Freehand package is installed in the
ACP environment. Older ACP turns have no adapter checkpoints: send a new ordinary message before using file
history. Snapshots follow Freehand's exclusions (including ignored files and some large files); they are not backups.
Only file changes between checkpoints are tracked, not external side effects. User-defined prompt templates and
Freehand web-only controls are not part of this built-in terminal command mapping.

## Optional turn hooks and OpenViking

Hooks are **off by default**. Configure them in the ACP agent's environment, not in a repository. Set
`FREEHAND_ACP_OPENVIKING_PLUGIN` to the **absolute path of the trusted, installed Codex OpenViking plugin root**
(the directory containing `scripts/`); tested with `openviking-memory` 0.11.20. Set `FREEHAND_ACP_OPENVIKING_NODE`
if the client's process cannot find `node`. No change to Freehand or Codex is needed. The installed scripts use
OpenViking's existing credential/config resolution (including the active `ovcli.conf` or environment variables).
They also honor the OpenViking workspace policy and peer scope. Pin the plugin directory to a known version.

- `UserPromptSubmit`: `auto-recall.mjs` receives the plain user text before Freehand starts. The adapter reads
  `hookSpecificOutput.additionalContext` from stdout, then adds a bounded reference block to the actual Freehand
  prompt, not to the chat replay. It **is** part of Freehand's local task/transcript and provider input, and future
  requests can carry it as history. Recall times out after **30 s** by default, then the turn continues without it. The adapter sets `OPENVIKING_RECALL_COMPRESS=0` for this hook unless you set it yourself: the plugin's default
  compressor launches **Codex**, which is absent or wrong here and can delay recall past the deadline.
- `Stop`: after a **successful** Freehand turn, the adapter adds the plain user text and final assistant reply to
  an append-only, Codex-compatible rollout under `$FREEHAND_ACP_HOME/openviking/rollouts/`. It runs
  `auto-capture.mjs` against that file, not against Freehand's editable transcript. It doesn't copy injected recall,
  attachments, tool arguments/results or reasoning into the rollout. Text, including anything pasted into the prompt
  or repeated by the assistant, may be sent to the configured OpenViking server. Do not enable capture for private
  prompts you don't want to store. `OPENVIKING_AUTO_CAPTURE=0` in the ACP agent environment disables capture **and** the local rollout. A workspace
  policy can also prevent the plugin from uploading, but that policy is evaluated after the local rollout is written. Plugin state is separated under
  `$FREEHAND_ACP_HOME/openviking/state/`, but the OpenViking account and memories can be shared with Codex.
- On an explicit ACP `session/close` of an idle session, `session-end.mjs` asks OpenViking to commit pending memory.
  `Stop` itself uploads messages and commits at the plugin threshold; killing the client does not guarantee a close
  notification or an immediate commit. Configure a lower `OPENVIKING_COMMIT_TOKEN_THRESHOLD` if desired (plugin
  0.11.20 accepts a minimum of 1000). The plugin defaults to writing asynchronously.

For other integrations, `FREEHAND_ACP_PRE_PROMPT_HOOK` and `FREEHAND_ACP_POST_TURN_HOOK` are JSON argv arrays
(e.g. `["/usr/bin/python3","/home/me/hook.py"]`), executed in the session directory without a shell. Both read one
JSON object from stdin containing `hook_event_name`, `session_id`, `acp_session_id`, `freehand_session_id` (possibly
null before the first run), `turn_id`, `cwd`, and `prompt`. `Stop` also receives `status` and `last_assistant_message`;
its stdout is ignored. `UserPromptSubmit` may return the Codex JSON envelope with `additionalContext`; this is not
an approval or blocking interface. Timeouts (`FREEHAND_ACP_PRE_HOOK_TIMEOUT_S`, `FREEHAND_ACP_POST_HOOK_TIMEOUT_S`,
defaults 30 seconds **per hook**) and nonzero exits only log a short diagnostic. Replacing the command with a
local source checkout in Codeg uses `distribution.uvx.package` = its absolute path and
`distribution.uvx.cmd` = `freehand-acp`; put the hook settings in `distribution.uvx.env`.

## Limitations

- **One Freehand process per prompt.** Each prompt starts `freehand -p`; resuming a session takes a moment before
  the first token.
- **Command output arrives when the command ends**, not line by line: the headless events carry the output in
  `tool_end`.
- **MCP servers configured in the editor are not passed to Freehand.** Freehand only uses servers the person adds
  to its own configuration (`freehand mcp add`), and the model reaches them through `freehand mcp` commands; the
  adapter says so once if the editor sends any.
- **The adapter needs Freehand's environment.** Freehand reads API keys from environment variables (for example
  the variable a gateway's `api_key_env` names), so the adapter must start with them: a login shell (`bash -lc`) or
  the editor's `env` setting for the agent. A gateway that gets no key may answer with an unhelpful error page.
- **Folder trust.** Like `freehand -p`, a session in a folder you have not trusted in Freehand runs without that
  folder's `AGENTS.md` and project skills; the adapter tells you once. Run `freehand` in the folder and trust it.
- The first message of a session is replayed from the adapter's own record (Freehand stores it with the environment
  block in front); later messages come from Freehand's journal.

## How it works

```
editor ──ACP (stdio)──▶ freehand-acp ──▶ freehand -p - --json [--resume ID] ──▶ model
       ◀─session/update─              ◀── one JSON event per line (schema 1)
```

- `session/new` records the folder; the Freehand session is created by the first prompt, and its ID is kept in
  `~/.freehand-acp/sessions/<acp-session>.json`.
- `session/prompt` writes the message to Freehand's standard input and translates the events as they arrive. The
  turn's stop reason comes from Freehand's `result` (`done`/`replied` → `end_turn`, `stopped_max_turns` →
  `max_turn_requests`, `context_full` → `max_tokens`, `stopped_refusal` → `refusal`).
- `session/cancel` sends SIGINT (then SIGTERM and SIGKILL if needed); Freehand exits with 130 and the turn ends as
  `cancelled`.
- `session/load` replays the user messages, replies, reasoning, commands and context edits from Freehand's journal.
- The adapter reads Freehand's session files only for display (usage, history); a missing or changed file means less
  detail, never a failed prompt.

## Status

Alpha (0.1.0), written against Freehand 0.1.1 (JSON event schema 1) and ACP protocol v1.

- **Unit and integration tests** run offline against a fake `freehand` (`tests/fake_freehand.py`), including a full
  ACP connection over stdio.
- **[acp-tck](https://github.com/agentclientprotocol/acp-tck) v0.5.0** (protocol v1): conformant, with every
  mandatory and capability requirement that applies passing. The one advisory requirement not met is
  ACP-SESSION-004 (connect to MCP servers sent by the client), by design; see Limitations. CI runs it on every push.
- **End to end with the real Freehand and model**, driven by the ACP Python SDK's client (`scripts/try_client.py`):
  new session, a command, cancelling a running command, resuming, listing, and loading the session in a new
  connection, with the working directory sent as a Windows path to Freehand in WSL.
- **In Zed 1.31 on Windows, with Freehand in WSL** (the `wsl.exe` setup above): a new thread, a task that edits
  files and runs tests, command output in Zed's terminal view, a resumed session, and the thread restored after
  restarting Zed. Cancelling from Zed's stop button is not confirmed yet.

## Development

```bash
uv sync
uv run pyflakes src tests scripts
uv run pytest -q
```

The tests run offline against `tests/fake_freehand.py`, a stand-in that prints scripted events. To try the adapter
against the real Freehand and model (this costs what the runs cost):

```bash
uv run python scripts/try_client.py ~/some/folder "Create hello.py and run it" "cancel:20:Run sleep 120" load
```

## License

MIT
