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

Extra Claude Code arguments follow `--`, for example `llm_local.py claude -- --continue`. `logs` shows the end of the server output, and `verify` runs the full API compatibility suite.

## Claude Desktop

Claude Desktop can use the local server through its third-party inference mode. In that mode the app uses the local model instead of your Claude account, and keeps its chats and settings in a separate folder (`%LOCALAPPDATA%\Claude-3p`).

1. Start the server (`start`, then `wait`). Claude Desktop does not start it for you.
2. Run `python llm_local.py desktop-config`. It writes `claude-desktop.json` to `homeDir`, with the server address, the model name and the web tools.
3. In Claude Desktop, turn on Help > Troubleshooting > Enable Developer Mode, then open Developer > Configure Third-Party Inference.
4. In the configuration picker at the top right, choose Import configuration, select the file and click Test connection.
5. Click Apply Changes, then Relaunch now. This closes every open session in the app.

To go back, choose the normal Anthropic sign-in on the app's sign-in screen. Run `desktop-config` and import again after changing the model, port or this folder's location.

Limits: Anthropic does not support other companies' models in this mode. The app assumes a 200,000-token window for a model it does not know, slightly more than the 196,608 of the 192K profile, and it does not know about smaller profiles at all, so use the 192K profile here. The app's own web search needs a server that provides it; use the `web` tools instead.

`start` also gives the server an adjusted copy of the model's chat template ([chat_template.py](../chat_template.py)). The original Qwen4 template stops with an error on the effort level that Claude clients send. The adjusted copy ignores effort while thinking is off, treats `medium` as `high` and `max` as `xhigh`, and accepts tool-search results. Models without these rules keep their own template.

## Internet access

A model cannot open connections; its tools do. `claude` starts [web_tools.py](../web_tools.py), which gives the model two tools:

- `search` uses a [SearXNG](https://docs.searxng.org/) instance at `searchUrl`. It must allow the `json` format. Leave `searchUrl` empty to go without search.
- `fetch` reads any public web page or text file as plain text.

Both are allowed without a prompt. Claude Code's own WebSearch runs on Anthropic's servers, so it does not work with a local model. Shell commands keep their normal permission prompts and network access.

Web pages can contain text that tries to steer the model. Review what it proposes to run after it has read unfamiliar pages.

## Speed and memory

The GPU takes as much of the model as fits, and the rest runs on the CPU. If free RAM is short, Windows reads model data from disk again and again, which is much slower; `check` warns about that. Close other programs or choose a smaller quantization. `extraServerArgs` passes further llama-server options.

The example config uses `--cpu-moe`, which keeps the expert weights in RAM and leaves the GPU for the context. Measured on 2026-12-23 with Qwen4-35B-A3B UD-Q4_K_M at 196608 tokens, build b13645, on a PC with an 8 GB laptop GPU and 48 GB of RAM: about 630 tokens/s reading a 154,000-token prompt, with 376 MiB of GPU memory and 2.9 GB of RAM left free. Close other large programs first.

**Do not use `--moe-cache-fit` with build b13645.** It reads short prompts faster, but with a small GPU cache the model missed tool calls and refused simple requests.

## Thinking is off by default

With thinking on, build b13645 sends stream blocks in an order that Claude Code cannot use, the same defect recorded for b12855. Set `"reasoning": "auto"` in the profile only with a build that passes `llm_local.py verify`. While thinking is off, the launcher also stops Claude Code from asking for an effort level, because the Qwen4 template rejects that combination.

## Validation

Live on 2026-12-23: all seven API checks passed, and Claude Code 2.1.333 answered a question that needed one `search` and one `fetch` call correctly in about 40 seconds. That run used 131072 tokens. At 196608 tokens with the example options, the API checks passed three times out of three, a Claude Code web task succeeded, and a fact hidden in a 154,000-token prompt was recalled correctly. With the adjusted template, 25 of 25 request variations passed (effort levels, thinking settings, tool search, system messages between turns; 9 failed before), and Claude Code read a file correctly with effort `high`. Importing the configuration into Claude Desktop itself has not been tested. Long sessions, compaction and `--isolated` have not been tested.

## Linux

The commands are the same. `fetch` downloads the Linux build of the same llama.cpp release. The start, wait, status and stop cycle passed in a Linux container with a stand-in server; the real Linux build and a GPU have not been tried. `claude --isolated` and `routing-check` need the Windows firewall and do not work there.

Everything that depends on the operating system is in [local_process.py](../local_process.py).

## How it differs from AWS mode

- The server alias starts with `workstation-` instead of `local-`. Each mode refuses the other's server, so a local session cannot end up on an open AWS tunnel.
- The server options in [server-flags.json](../models/server-flags.json) and the template adjustment are the same in both modes.
- Before every session, the launcher checks that the port belongs to the server process it started.
- The outbound firewall rule and routing evidence are not required, because the prompts stay on this PC unless a tool sends something out. `claude --isolated` turns those requirements on and the web tools off (Windows only); see [Claude compatibility](claude-compatibility.md).
