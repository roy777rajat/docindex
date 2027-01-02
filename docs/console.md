# Operations console (temporary, runs on your PC only)

[Back to the handbook index](README.md)

One page to upload files, watch every step, stop or restart work and delete documents. It uses your AWS login and can delete everything,
so it listens on `127.0.0.1` only and is never deployed to Render.

## Start and stop
```powershell
cd E:\dev\docindex
.\scripts\console.ps1          # asks for SERVICE_AUTH_SECRET, then opens http://127.0.0.1:8800
```
Needs: `uv`, a working AWS login, `render-urls.json` and `secrets\neo4j.env`. The secret stays in memory. **Ctrl+C** stops the page; work already started in AWS goes on.

## What is on it
| Part | Use |
|---|---|
| Upload | Choose or drop files. All services are woken and AWS and Neo4j are checked first, so the first upload after a quiet time takes 1-2 minutes |
| Latest 5 ingestions | Click one to open it. Older ones open from **Documents** |
| Large circles | The whole upload: upload, validate, unzip, list files, process files, index, verify |
| Small circles | One row per file, one circle per step. Click a circle for what is happening, the result, the text and the calls. An orange number is the count of automatic retries |
| System check | Runs only when you press it or upload. Every check wakes 16 Render services that share 750 free hours a month |
| Approvals | Files that wait for your decision, the three switches, the email addresses and a test email. See [approvals.md](approvals.md) |
| Documents | Tick several and delete them (you see the list first), or delete everything (type `DELETE ALL`) |

## Status words
| Word | Meaning |
|---|---|
| Waiting, Queued | Not started. Files run one at a time |
| Needs your decision | The file waits for Approve or Decline |
| Waking service | The Render service was asleep |
| Running, Retrying | Working; the last try failed and is repeated automatically |
| Completed, Already done | Finished; or an earlier result was still valid |
| Not needed | The step does not apply, or the run ended before it |
| Failed, Stopped, Terminated | An error; you stopped one file; you ended the whole upload |
| Paused, Restarted | No new file starts; failed files are being run again |
| Waiting for index, Partly done | The file is ready and Bedrock has not indexed it yet; some files failed |

## Controls and their limits
- **Pause pipeline** sets the dispatcher Lambda's concurrency to 0. Step Functions cannot pause a running file, so the current file finishes. It applies to every
  upload and stays on after you close the page. Resume within 4 hours, or waiting uploads time out.
- **Stop** ends one file. **Terminate** ends all unfinished files of an upload. Finished files stay.
- **Restart what failed** runs only the failed or stopped files again, at most 5 attempts per file. Keep the page running until it is done: it starts the indexing itself.
- **Delete** refuses while any file is running or waits for a decision. It removes S3, vectors, Neo4j and table rows. It cannot be undone.

## Code
`scripts/console/pipeline.py` (Step Functions history to statuses), `server.py` (local API), `index.html` (page), tests in `tests/integration/test_console.py`.
To remove the console later, delete `scripts/console`, `scripts/console.ps1`, that test and this file.
