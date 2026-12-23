# Local mode (llm-local.ps1)

Runs the model on your own Windows PC and connects Claude Code to it. No AWS account, Terraform or tunnel is involved. After the download, the model itself works offline; the web tools need internet access.

## Set up once

1. Install PowerShell 7, Python 3.11 or later, Claude Code and a current NVIDIA driver.
2. Copy [local.config.example.json](local.config.example.json) to `$HOME\.sec-ai-eval\local.config.json` and set `homeDir`. Everything is kept in that folder: `profiles`, `models`, the llama.cpp build and the server output.
3. Create a manifest with `"local_only": true` and no `image` (see [model management](model-management.md)), then export it into `homeDir\profiles` with your PC's own memory sizes:

~~~powershell
python model_manager.py export --manifest $HOME\.sec-ai-eval\local\profiles\MODEL.manifest.json --profile performance-128k --ram-mib 48000 --vram-mib 8188 --disk-gib 150 --allow-hybrid --allow-lazy --out $HOME\.sec-ai-eval\local\profiles\MODEL-128k.tfvars.json
~~~

4. Set `defaultModel` to the profile name without `.tfvars.json`.

## Daily use

~~~powershell
.\llm-local.ps1 check     # memory, GPU and files
.\llm-local.ps1 fetch     # first time only: llama.cpp build and model, asks first
.\llm-local.ps1 start
.\llm-local.ps1 wait
.\llm-local.ps1 claude    # from the folder you want to work in
.\llm-local.ps1 stop      # frees the memory; model files stay
~~~

Extra Claude Code arguments follow `--`, for example `llm-local.ps1 claude -- --continue`. This works in a PowerShell session, but not with `pwsh -File`. `logs` shows the end of the server output, and `verify` runs the full API compatibility suite.

## Internet access

A model cannot open connections; its tools do. `claude` starts [web_tools.py](../web_tools.py), which gives the model two tools:

- `search` uses a [SearXNG](https://docs.searxng.org/) instance at `searchUrl`. It must allow the `json` format. Leave `searchUrl` empty to go without search.
- `fetch` reads any public web page or text file as plain text.

Both are allowed without a prompt. Claude Code's own WebSearch runs on Anthropic's servers, so it does not work with a local model. Shell commands keep their normal permission prompts and network access.

Web pages can contain text that tries to steer the model. Review what it proposes to run after it has read unfamiliar pages.

## Speed and memory

The GPU takes as much of the model as fits, and the rest runs on the CPU. If free RAM is short, Windows reads model data from disk again and again, which is much slower; `check` warns about that. Close other programs or choose a smaller quantization. `extraServerArgs` passes further llama-server options.

**Do not use `--moe-cache-fit` with build b13645:** with a small GPU cache it gave wrong answers and missed tool calls (live, 2026-12-23). Use the `--cpu-moe` options from the example config instead; with them, 192K context passed the API suite three times and a 154,000-token recall test at about 630 tokens/s. Earlier measurements, kept for comparison: Measured once on 2026-12-23 with Qwen4-35B-A3B UD-Q4_K_M at 131072 tokens, build b13645, on a PC with an 8 GB laptop GPU and 48 GB of RAM:

| Setting | Reading a 4K prompt | Writing |
|---|---|---|
| Default | 112 tokens/s | 10-18 tokens/s |
| `--moe-cache-fit`, first request | 377 tokens/s | 15-16 tokens/s |
| `--moe-cache-fit`, warmed up | 767 tokens/s | 18-22 tokens/s |

It locks part of the model in RAM (15.6 GB in that test, which left 0.4 GB free), so close other large programs, or remove the option if the PC becomes slow to respond.

## Thinking is off by default

With thinking on, build b13645 sends stream blocks in an order that Claude Code cannot use, the same defect recorded for b12855. Set `"reasoning": "auto"` in the profile only with a build that passes `llm-local.ps1 verify`. While thinking is off, the launcher also stops Claude Code from asking for an effort level, because the Qwen4 template rejects that combination.

## Validation

Live on 2026-12-23: all seven API checks passed, and Claude Code 2.1.333 answered a question that needed one `search` and one `fetch` call correctly in about 40 seconds. Long sessions, compaction and `-Isolated` have not been tested.

## How it differs from AWS mode

- The server alias starts with `workstation-` instead of `local-`. Each mode refuses the other's server, so a local session cannot end up on an open AWS tunnel.
- Before every session, the launcher checks that the port belongs to the server process it started.
- The outbound firewall rule and routing evidence are not required, because the prompts stay on this PC unless a tool sends something out. `claude -Isolated` turns those requirements on and the web tools off; see [Claude compatibility](claude-compatibility.md).
