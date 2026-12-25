# Improvement specification 2: daily use

Status, 2026-12-25: all steps are built and have offline tests. The "Live" column says what a real session has shown. It follows the [first specification](improvement-spec.md), whose step 7 (live acceptance) is still open.

The live sessions of 2026-12-25 showed where time and attention are lost: a launch needed 10 to 11 paid minutes, a session needed three terminals, and the checks with the real client were done by hand.

| Step | What | Live |
|---|---|---|
| 0 | Text after a tool result | Yes: compaction failed before and works now |
| 1 | Faster AWS startup | Yes: 6 minutes from boot to ready, before 10 |
| 2 | One command for a session | Yes; the test found that the SSM session stayed open, which is fixed |
| 3 | Time, cost and end of a session | Yes |
| 4 | Who ended the instance | Yes: the schedule, the alarm and the guest were named correctly |
| 5 | Server log in the remote diagnostics | The new query was run on a live guest |
| 6 | Repeatable check with the real client | Yes: coding, compaction and plugin agent passed on AWS |
| 7 | Notice changed plugins, hooks and MCP servers | Not applicable |
| 8 | Web pages: binary files, size and links | Not applicable |
| 9 | Reconnects over a whole day | No |

## Steps

### 0. Text after a tool result

**Problem.** 4 of 5 automatic compactions failed on AWS, and one session ended with "Prompt is too long". llama-server passes text that follows a tool result on before that result, so the model missed the request for a summary.

**Change.** The adjusted chat template puts the text back behind the result, in both modes. Details are in [Claude compatibility](claude-compatibility.md#text-after-a-tool-result-live-finding-2026-12-25).

**Upstream.** The current llama.cpp code has the same defect. A draft report exists but has not been posted. The template can stay after a fix, because it changes only the wrong order.

### 1. Faster AWS startup

**Problem.** Of the 10 minutes from boot to ready on 2026-12-25, 4 went into verifying the 33 GB model, 47 seconds into the container image and 3.5 into loading the model. The disk delivers about 130 MB/s, and the model was read twice: verified in file order, the first file had left the memory again when the server wanted it.

**Change.** The guest verifies the last file first, so the first file is still in memory when the server loads it. The image is downloaded while the files are verified. Every checksum is still verified at every launch.

**Done when** a live launch is ready clearly faster, and a wrong checksum or a failed image download still stops the launch.

### 2. One command for a session

**Problem.** A session needs `start`, `connect`, `wait` and `claude` in at least two terminals, and `stop` is easy to forget.

**Change.** `llm.ps1 work` runs all of it in the assessment folder. It checks the client settings before anything paid, still asks for `START`, uses a tunnel that is already open, and closes its own tunnel at the end. Then it offers to stop compute. The single commands stay.

**Done when** a session works from one terminal, a failing client still closes the tunnel, and compute never stops without a confirmation.

**Found live.** `work` ended its tunnel process, but the SSM session stayed open at AWS. The guest treated the operator as still connected until AWS closed the session after 20 minutes, so the idle shutdown came that much later. `work` now also closes the session at AWS. Closing the terminal window still costs these 20 minutes.

### 3. Time, cost and end of a session

**Problem.** `status` did not say how long an instance had been running, what it had cost, or when it would end itself.

**Change.** `status` shows the running minutes, an estimate from the current Spot price, and the local time at which the session ends. The estimate covers compute only. A failed query leaves its field empty and does not change the status.

### 4. Who ended the instance

**Problem.** `launch-diagnostics` shows the guest's own reason. If AWS ends a hung guest, there is none, and the operator cannot tell a scheduled end from a fault.

**Change.** `launch-diagnostics` also reads the termination event from CloudTrail and names the cause: the operator, the scheduled deadline, the hung-guest alarm or an unknown caller.

### 5. Server log in the remote diagnostics

**Problem.** `diagnostics -Remote` printed "No entries" on a healthy server. The query asked for entries that match a unit and a tag; it should be either.

### 6. Repeatable check with the real client

**Problem.** The API suite sends single requests. Whether Claude Code can edit files, start a plugin agent and survive a compaction was tested by hand after every change.

**Change.** `client_check.py local|aws` runs these tasks through the normal launcher in a temporary folder and checks the files and facts itself. The model may run only the unit tests. The report holds counts and results, no answers.

**Limits.** The model's code runs on the operator's computer, as in normal use. One pass does not prove that every session works.

### 7. Notice changed plugins, hooks and MCP servers

**Threat.** Routing evidence names the folder in `claudeConfigDir`, not its contents. A plugin update or a changed hook could start programs that the check never saw.

**Change.** The evidence records a hash of the hooks, plugins, MCP servers and other settings. A later difference gives a warning before the client starts. Saved permission rules do not count, because Claude Code adds them during normal work. It is a warning, not a block: the evidence itself never covered MCP servers.

### 8. Web pages: binary files, size and links

**Problem.** `fetch` returned a PDF or image as up to 20,000 unreadable characters, cut a page over 3 MiB without saying so, and dropped every link, so an agent could not follow documentation.

**Change.** It refuses binary files and oversized pages with a clear message, and lists the links of a page on request. The checks against private addresses apply to every page as before.

### 9. Reconnects over a whole day

**Problem.** `connect` allowed three reconnects in total. In a session of eight hours, the fourth short network drop closed the tunnel.

**Change.** A tunnel that worked for five minutes starts the count again. A tunnel that keeps failing still stops after three attempts, and a stopped instance is never started again.

## Next

- **Reason for a guest shutdown.** AWS often has no console copy from after a shutdown: it was 23 minutes too old after the idle shutdown and two hours too old after the Spot interruption of 2026-12-25, although the status lines that filled the console were turned off. The guest now also leaves its reason on the model disk, and the next guest shows it. Verified on two live starts on 2026-12-25: the console copy was again too old after an idle shutdown, and the next guest showed "Idle timeout reached (5 min)" with the time, in `launch-diagnostics` and in `diagnostics -Remote`.
- **Cause of a Spot interruption.** The guest shuts itself down when the notice arrives, so `launch-diagnostics` suggested the deadline, the idle limit or a failed start. It now reads the Spot request first. Tested offline with the status seen in the live test (`instance-terminated-by-experiment`); the codes of a real interruption come from the AWS documentation.

## Not planned

| Idea | Why not |
|---|---|
| Skip the checksums on a known disk | They protect against a changed or damaged model; step 1 saves most of the time without giving that up |
| Faster model disk | More throughput is billed every month, also without sessions |
| A warning in `verify` about the block order after text | llama.cpp has the defect, Claude Code copes with it, and the operator cannot act on it |

## Needs the operator

- The rest of the live acceptance: an interactive session of two hours, then the release gate on one frozen commit.
- A key for the inference server (A04): a decision on where it is stored.
