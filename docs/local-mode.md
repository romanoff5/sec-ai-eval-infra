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

Extra Claude Code arguments follow `--`, for example `llm-local.ps1 claude -- --continue`. `logs` shows the end of the server output, and `verify` runs the full API compatibility suite.

## Internet access

A model cannot open connections; its tools do. `claude` starts [web_tools.py](../web_tools.py), which gives the model two tools:

- `search` uses a [SearXNG](https://docs.searxng.org/) instance at `searchUrl`. It must allow the `json` format. Leave `searchUrl` empty to go without search.
- `fetch` reads any public web page or text file as plain text.

Both are allowed without a prompt. Claude Code's own WebSearch runs on Anthropic's servers, so it does not work with a local model. Shell commands keep their normal permission prompts and network access.

Web pages can contain text that tries to steer the model. Review what it proposes to run after it has read unfamiliar pages.

## Speed and memory

The GPU takes as much of the model as fits, and the rest runs on the CPU. If free RAM is short, Windows reads model data from disk again and again, which is much slower; `check` warns about that. Close other programs or choose a smaller quantization. `extraServerArgs` passes further llama-server options, for example `["--threads", "8"]`.

## How it differs from AWS mode

- The server alias starts with `workstation-` instead of `local-`. Each mode refuses the other's server, so a local session cannot end up on an open AWS tunnel.
- Before every session, the launcher checks that the port belongs to the server process it started.
- The outbound firewall rule and routing evidence are not required, because the prompts stay on this PC unless a tool sends something out. `claude -Isolated` turns those requirements on and the web tools off; see [Claude compatibility](claude-compatibility.md).
