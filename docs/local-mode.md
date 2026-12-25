# Local mode (llm_local.py)

Runs the model on your own PC, with Windows or Linux and an NVIDIA GPU, and connects Claude Code to it. No AWS account, Terraform or tunnel is involved. After the download, the model itself works offline; the web tools need internet access.

## Set up once

1. Install Python 3.11 or later, Claude Code and a current NVIDIA driver.
2. Copy [local.config.example.json](local.config.example.json) to `$HOME\.sec-ai-eval\local.config.json` and set `homeDir`. Everything is kept in that folder: `profiles`, `models`, the llama.cpp build and the server output.
3. Create a manifest with `"local_only": true` and no `image` (see [model management](model-management.md)), then export it into `homeDir\profiles` with your PC's own memory sizes:

~~~powershell
python model_manager.py export --manifest $HOME\.sec-ai-eval\local\profiles\MODEL.manifest.json --profile performance-128k --ram-mib 48000 --vram-mib 8188 --disk-gib 150 --allow-hybrid --allow-lazy --out $HOME\.sec-ai-eval\local\profiles\MODEL-128k.tfvars.json
~~~

4. Set `defaultModel` to the profile name without `.tfvars.json`.

## Daily use

~~~powershell
python llm_local.py check     # memory, GPU and files
python llm_local.py fetch     # first time only: llama.cpp build and model, asks first
python llm_local.py start
python llm_local.py wait
python llm_local.py claude    # from the folder you want to work in
python llm_local.py stop      # frees the memory; model files stay
~~~

`claude` starts Claude Code with `--bare`: three built-in tools and the web tools, without plugins, agents or skills. To use the plugins, MCP servers and permissions of the VS Code profile in the terminal too, set `claudeConfigDir` to `homeDir\vscode-claude` (run `vscode` once first). `claude --isolated` always uses `--bare`.

Extra Claude Code arguments follow `--`, for example `llm_local.py claude -- --continue`. `logs` shows the end of the server output, and `verify` runs the full API compatibility suite.

## VS Code (graphical)

~~~powershell
python llm_local.py vscode                  # the current folder
python llm_local.py vscode --folder C:\work\project
~~~

For a one-click desktop shortcut, use `pythonw.exe` with the arguments `<path>\llm_local.py vscode --desktop`. It opens no console, shows a small progress window (and any error), and reopens the last project. Use File > Open Folder in that window to change the project. A second shortcut with `<path>\llm_local.py stop --desktop` stops the model, frees its memory and confirms it; closing VS Code does not stop the model.

The command starts the model if it is not running (about a minute), then opens a separate VS Code window where the Claude Code extension uses the local model, with file edits, commands, permission prompts and the web tools. It needs VS Code with the Claude Code extension installed. The editor profile is in `homeDir\vscode` and Claude's own settings are in `homeDir\vscode-claude`, so your normal VS Code, Claude sign-in, plugins and hooks are not used or changed. Run the command again after changing the model or port. New conversations there start in manual mode, which asks before edits and commands; auto mode does not work with a local model, because its safety check runs on Anthropic's servers. Settings you change in that window are kept. Your own instructions go in `homeDir\vscode-claude\CLAUDE.md`, which starts with a few short notes for the local model; your normal `~/.claude/CLAUDE.md` is not read there.

Plugins, skills and MCP servers are separate too. To add them, set `CLAUDE_CONFIG_DIR` to `homeDir\vscode-claude` and use `claude plugin marketplace add`, `claude plugin install` and `claude mcp add --scope user`, then start a new conversation. Connectors and skills that come from a Claude account are not available with a local model. Every plugin adds text to each new conversation, which the model must read first. Keep tools that run commands, such as a Kali server, on manual approval: a web page or scan result can contain instructions aimed at the model.

The extension refuses a paste of more than about 150 KB. Save larger input as a file in the project and mention it with `@`. A VS Code window opened in the usual way is not connected to the local model.

Anthropic does not support Claude Code with other companies' models.

## Claude Desktop does not work

Its third-party inference mode removes every model whose name does not refer to an Anthropic model (seen in version 19.39161.7), so the local model cannot be selected. Running a second copy of the app with another profile does not change that. Use the terminal or VS Code.

## Effort levels and tool search

`start` gives the server an adjusted copy of the model's chat template ([chat_template.py](../chat_template.py)). The original Qwen4 template stops with an error on the effort level that Claude clients send. The adjusted copy ignores effort while thinking is off, treats `medium` as `high` and `max` as `xhigh`, and accepts tool-search results. Models without these rules keep their own template.

## Internet access

A model cannot open connections; its tools do. `claude` starts [web_tools.py](../web_tools.py), which gives the model two tools:

- `search` uses a [SearXNG](https://docs.searxng.org/) instance at `searchUrl`. It must allow the `json` format. Leave `searchUrl` empty to go without search. With `searchContainer` set to the name of its Docker container, `vscode` starts that container (and Docker Desktop) when search does not answer. `stop` leaves the container running.
- `fetch` reads any public web page or text file as plain text, or lists its links with `links: true`. PDF, images and pages over 3 MiB are refused. It refuses this PC, the local network and other addresses that are not public, also after a redirect, and does not use the system proxy. To read an internal address in an authorized test, let the model use a shell command, which asks first.

Both are allowed without a prompt. Claude Code's own WebSearch runs on Anthropic's servers, so it does not work with a local model. Shell commands keep their normal permission prompts and network access.

Web pages can contain text that tries to steer the model. Review what it proposes to run after it has read unfamiliar pages.

## Speed and memory

The GPU takes as much of the model as fits, and the rest runs on the CPU. If free RAM is short, Windows reads model data from disk again and again, which is much slower; `check` warns about that. Close other programs or choose a smaller quantization. `models` lists the model files with their size and marks those that no profile uses. `runtime_options` in a profile set common server options within checked ranges ([model management](model-management.md#runtime-options)); `extraServerArgs` passes any other llama-server option and wins over them.

The example config uses `--cpu-moe`, which keeps the expert weights in RAM and leaves the GPU for the context. Measured on 2026-12-23 with Qwen4-35B-A3B UD-Q4_K_M at 196608 tokens, build b13645, on a PC with an 8 GB laptop GPU and 48 GB of RAM: about 630 tokens/s reading a 154,000-token prompt, with 376 MiB of GPU memory and 2.9 GB of RAM left free. Close other large programs first.

**Do not use `--moe-cache-fit` with build b13645.** It reads short prompts faster, but with a small GPU cache the model missed tool calls and refused simple requests.

## Prompt cache on disk

After a restart the model has to read the whole conversation again, including about 16,000 tokens of Claude Code setup in the VS Code profile. Set `promptCacheMiB` (for example 8192) to keep prompts in `homeDir\prompt-cache`. The server saves them when it stops and loads them when needed; the oldest files are removed above the limit. It is off by default (`0`).

Measured on 2026-12-24 with Qwen4 Cyber Q4_K_M, build b13645, one run each:

| First message after a restart | Time |
|---|---|
| Without a saved prompt | 35 seconds |
| Same question again | 3 seconds |
| Saved chat continued with a new question | 11 seconds |
| New chat with a different question | 36 seconds, no gain |

- **The files contain your conversations**, unencrypted, for anyone who can read the folder. Leave the option off for work whose data must not stay on this PC, or run `llm_local.py stop` and then `llm_local.py clear-prompts` after the assessment. It asks first and deletes only the saved conversations. Deleted files can sometimes be recovered from a disk without encryption.
- A file took about 460 MiB for 16,000 tokens.
- Only a normal stop saves prompts. `llm_local.py stop` asks the server to exit and forces it after 60 seconds. Ending the process, shutting down or signing out of Windows loses what was only in memory.
- llama.cpp marks the option as experimental.

## Thinking is off by default

With thinking on, build b13681 (like b13645) sends stream blocks in an order that Claude Code cannot use, the same defect recorded for b12855. Set `"reasoning": "auto"` in the profile only with a build that passes `llm_local.py verify`. While thinking is off, the launcher also stops Claude Code from asking for an effort level, because the Qwen4 template rejects that combination.

## Validation

Live on 2026-12-23: all seven API checks passed, and Claude Code 2.1.333 answered a question that needed one `search` and one `fetch` call correctly in about 40 seconds. That run used 131072 tokens. At 196608 tokens with the example options, the API checks passed three times out of three, a Claude Code web task succeeded, and a fact hidden in a 154,000-token prompt was recalled correctly. With the adjusted template, 25 of 25 request variations passed (effort levels, thinking settings, tool search, system messages between turns; 9 failed before), and Claude Code read a file correctly with effort `high`. In a coding task, it ran a failing test, fixed the bug, ran the test again, fetched a page and wrote a file (29 seconds, no errors). The engines of the VS Code extension 2.1.314 and 2.1.357 also worked with files in a separate profile; the extension's panel completed the same kind of coding task on 2026-12-24. Long sessions, compaction and `--isolated` have not been tested.

## Linux

The commands are the same. `fetch` downloads the Linux build of the same llama.cpp release. The start, wait, status and stop cycle passed in a Linux container with a stand-in server; the real Linux build and a GPU have not been tried. `claude --isolated` and `routing-check` need the Windows firewall and do not work there.

Everything that depends on the operating system is in [local_process.py](../local_process.py).

## How it differs from AWS mode

- The server alias starts with `workstation-` instead of `local-`. Each mode refuses the other's server, so a local session cannot end up on an open AWS tunnel.
- The server options in [server-flags.json](../models/server-flags.json) and the template adjustment are the same in both modes.
- Before every session, the launcher checks that the port belongs to the server process it started.
- The outbound firewall rule and routing evidence are not required, because the prompts stay on this PC unless a tool sends something out. `claude --isolated` turns those requirements on and the web tools off (Windows only); see [Claude compatibility](claude-compatibility.md).
