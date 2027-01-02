# Approvals and email

[Back to the handbook index](README.md)

When a step fails, a file is refused, or the text was read badly, the file can wait for a person instead of stopping. You get an email with **Approve** and **Decline**.
You can also get a report after every ingestion. Each part has its own switch, and all switches are off until you turn them on.

## Switch it on
1. Deploy once (this changes AWS, not Render). No ingestion should be running:
```powershell
cd E:\dev\docindex
$s = Read-Host "SERVICE_AUTH_SECRET" -AsSecureString
$env:SERVICE_AUTH_SECRET = [System.Net.NetworkCredential]::new("", $s).Password
.\scripts\deploy-orchestration.ps1 -UrlsFile render-urls.json
Remove-Item Env:\SERVICE_AUTH_SECRET
```
2. Start `.\scripts\console.ps1`, open **Approvals**, enter the email addresses and save.
3. A new address gets a confirmation email from Amazon Web Services. Click its link once.
4. Press **Send a test email**. Look in Spam too: mail sent from a Gmail address through Amazon is often sorted there. Mark it as not spam.
5. Tick the switches and save.

## The settings
| Setting | Meaning | Start value |
|---|---|---|
| Ask me when a step fails or a file is refused | Approve runs the step again, decline stops the file | off |
| Ask me when the text was read badly | Approve accepts the text as it is, decline stops the file before it becomes searchable | off |
| Email a report after every ingestion | Result of each document: type, pages, confidence, passages, graph, problems, decisions | off |
| Send emails to | 1 to 10 addresses | empty |
| Lowest reading confidence | Any scanned page below this asks you | 80 % |
| Fewest characters in a file | Less counts as unreadable | 50 |
| Hours to wait for an answer | Then the file is stopped, as if declined (at most 72) | 24 |

"Read badly" means at least one of: a scanned page below the confidence, almost no text in the file, more than half of the pages empty, or many broken characters.

## How it works
```
step fails ------> AskFailure / AskRefusal --+
text read badly -> QualityCheck -------------+--> free the file lock --> email, wait for the answer
                                                     approve --> take the lock --> back to that step
                                                     decline or no answer --> file is marked as failed
```
- The other files keep running while one waits. The files of the same ZIP become searchable after its last question is answered.
- The same step asks at most 3 times. Optional steps (labels, entities, graph) never ask; the report names them.
- Approving does not repair a broken or unreadable file. The email says when a better copy is needed.
- The first answer counts, from an email or from the console. The record keeps who answered and when.

## Safety of the links
- The links point to a small public AWS address (`cleandocs-review`). It knows nothing without the secret in the link, and that secret is stored only as a hash.
- Opening a link only shows the question (mail scanners open links). The answer counts after you press the button on that page.
- A link works once, for one question, until the time is over. Whoever has the email can answer, so do not forward it.
- Emails contain file names, document types and numbers about the reading, never the text of a document.

## Cost
A few emails, Lambda calls and API calls cost well under a cent. A file that waits a whole day adds about 900 workflow steps, roughly 2 US cents.

## Code
`workers/review/handler.py` (Lambda), `workers/review/mail.py` (emails and link page), `shared/cleandocs_shared/review.py` (settings, rules, answers),
`workflows/asl.py` (`human_review`), `infrastructure/cleandocs-orchestration.yaml`, tests in `tests/integration/test_review.py`.
