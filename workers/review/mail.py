"""The two emails: 'your decision is needed' and the ingestion report. Pure functions returning (subject, html, text).

Table layout and inline styles, because mail programs ignore most CSS. Every value from a document is escaped. Document text is never put in an email.
"""
from __future__ import annotations

from html import escape
from typing import Any

INK, MUTED, LINE, NAVY = "#11212a", "#5b6f7b", "#dfe6ea", "#0e2730"
GOOD, WARN, BAD, BLUE = "#237a45", "#a85f0a", "#bf2440", "#1f6fb2"
COLOR = {"COMPLETED": GOOD, "DUPLICATE": MUTED, "PARTIAL": WARN, "FAILED": BAD, "REJECTED": BAD, "PROCESSING": BLUE, "APPROVED": GOOD, "DECLINED": BAD, "EXPIRED": WARN}
WORD = {"COMPLETED": "Completed", "DUPLICATE": "Duplicate", "PARTIAL": "Partly completed", "FAILED": "Failed", "REJECTED": "Rejected", "PROCESSING": "Not finished",
        "TIMED_OUT": "Timed out", "APPROVED": "Approved", "DECLINED": "Declined", "EXPIRED": "No answer in time"}
FONT = "font-family:'Segoe UI',Helvetica,Arial,sans-serif"


def e(v: Any) -> str:
    return escape(str(v), quote=True)


def one_line(v: Any, n: int = 90) -> str:
    """Safe for a subject line."""
    s = " ".join("".join(c if c.isprintable() else " " for c in str(v)).split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _rows(pairs: list[tuple[str, Any]]) -> str:
    return "".join(f'<tr><td style="padding:8px 16px 8px 0;border-bottom:1px solid {LINE};color:{MUTED};width:38%;vertical-align:top">{e(k)}</td>'
                   f'<td style="padding:8px 0;border-bottom:1px solid {LINE};vertical-align:top;word-break:break-word">{e(v)}</td></tr>' for k, v in pairs if v not in (None, "", []))


def _table(pairs: list[tuple[str, Any]]) -> str:
    return f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;font-size:14px;margin:0 0 24px">{_rows(pairs)}</table>'


def _h(text: str) -> str:
    return f'<h2 style="font-size:16px;font-weight:600;margin:0 0 8px;color:{INK}">{e(text)}</h2>'


def _page(title: str, color: str, body: str, why: str) -> str:
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>{e(title)}</title></head>'
            f'<body style="margin:0;padding:0;background:#f3f6f8"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f3f6f8"><tr><td align="center" style="padding:24px 12px">'
            f'<table role="presentation" width="640" cellpadding="0" cellspacing="0" style="width:100%;max-width:640px;background:#ffffff;{FONT};color:{INK};font-size:15px;line-height:1.5">'
            f'<tr><td style="background:{NAVY};color:#ffffff;padding:14px 28px;font-size:15px;font-weight:600">CleanDocs</td></tr>'
            f'<tr><td style="border-top:4px solid {color};padding:28px 28px 12px"><h1 style="font-size:22px;line-height:1.3;font-weight:600;margin:0 0 14px">{e(title)}</h1>{body}</td></tr>'
            f'<tr><td style="padding:16px 28px 24px;border-top:1px solid {LINE};color:{MUTED};font-size:12.5px">{e(why)}</td></tr></table></td></tr></table></body></html>')


def _plain(pairs: list[tuple[str, Any]]) -> str:
    return "\n".join(f"{k}: {v}" for k, v in pairs if v not in (None, "", []))


def _button(url: str, label: str, color: str, solid: bool) -> str:
    look = f"background:{color};color:#ffffff;border:1px solid {color}" if solid else f"background:#ffffff;color:{color};border:1px solid {color}"
    return f'<a href="{e(url)}" style="display:inline-block;padding:11px 22px;margin:0 10px 10px 0;{look};text-decoration:none;font-weight:600;font-size:15px;border-radius:4px">{e(label)}</a>'


def decision(r: dict[str, Any], facts: list[tuple[str, Any]], approve_url: str, decline_url: str, until: str) -> tuple[str, str, str]:
    quality = r["kind"] == "quality"
    name = one_line(r["filename"])
    title = "Please check how this document was read" if quality else "A document stopped and needs your decision"
    intro = (f"{name} was read, but the quality is low. Processing is on hold, and nothing from it can be searched yet." if quality
             else f"{name} stopped at the step “{r['stage_name']}”. Processing is on hold until you decide.")
    yes, no = ("Approve and continue", "Decline and stop") if quality else ("Approve and try again", "Decline and stop")
    effects = [(yes, "The document continues with the text as it was read." if quality else "The failed step runs again, and the document continues if it succeeds."),
               (no, "The document is marked as failed and does not become searchable. The original file stays stored."),
               ("No answer", f"After {until} the document is stopped, as if you had declined.")]
    reasons = "".join(f'<li style="margin:0 0 6px">{e(w)}</li>' for w in r["reasons"])
    advice = f'<p style="margin:0 0 20px">{e(r["advice"])}</p>' if r.get("advice") else ""
    body = (f'<p style="margin:0 0 20px">{e(intro)}</p>{_h("Why you are asked")}<ul style="margin:0 0 14px;padding-left:20px">{reasons}</ul>{advice}'
            f'<div style="margin:0 0 22px">{_button(approve_url, yes, GOOD, True)}{_button(decline_url, no, BAD, False)}</div>'
            f'{_h("What happens next")}{_table(effects)}{_h("Document details")}{_table(facts)}')
    why = "You receive this because your address is on the CleanDocs notification list. The links belong to you and work once: do not forward this email. Each link opens a page where you confirm."
    text = (f"{title}\n\n{intro}\n\nWhy you are asked\n" + "\n".join(f"- {w}" for w in r["reasons"]) + (f"\n\n{r['advice']}" if r.get("advice") else "")
            + f"\n\n{yes}:\n{approve_url}\n\n{no}:\n{decline_url}\n\nWhat happens next\n{_plain(effects)}\n\nDocument details\n{_plain(facts)}\n\n{why}\n")
    return f"[CleanDocs] Decision needed: {name}", _page(title, WARN, body, why), text


def report(run: dict[str, Any], summary: list[tuple[str, Any]], files: list[dict[str, Any]]) -> tuple[str, str, str]:
    """files: [{name, status, facts: [(k, v)], problem, warnings: [..], decisions: [(word, text)]}]"""
    word, name = WORD.get(run["status"], run["status"].capitalize()), one_line(run["name"])
    good = sum(f["status"] in ("COMPLETED", "DUPLICATE") for f in files)
    title = {"COMPLETED": "Your documents are ready", "PARTIAL": "Some documents need your attention"}.get(run["status"], "The ingestion did not complete")
    intro = f"{name}: {good} of {len(files)} document(s) completed." if files else f"{name} could not be processed."
    blocks, lines = "", []
    for f in files[:50]:
        c = COLOR.get(f["status"], MUTED)
        extra = ""
        if f.get("problem"):
            extra += f'<p style="margin:0 0 8px;color:{BAD}">{e(f["problem"])}</p>'
        extra += "".join(f'<p style="margin:0 0 8px;color:{WARN}">{e(w)}</p>' for w in f["warnings"])
        extra += "".join(f'<p style="margin:0 0 8px">{e(d)}</p>' for d in f["decisions"])
        blocks += (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="font-size:15px;margin:0 0 6px"><tr><td style="font-weight:600;word-break:break-word">{e(f["name"])}</td>'
                   f'<td align="right" style="color:{c};font-weight:600;white-space:nowrap;vertical-align:top;padding-left:12px">{e(WORD.get(f["status"], f["status"]))}</td></tr></table>{extra}{_table(f["facts"])}')
        lines.append(f"{f['name']}: {WORD.get(f['status'], f['status'])}\n" + "\n".join([*([f["problem"]] if f.get("problem") else []), *f["warnings"], *f["decisions"]] + [_plain(f["facts"])]))
    if len(files) > 50:
        blocks += f'<p style="margin:0 0 20px">{len(files) - 50} more document(s) are listed in the operations console.</p>'
        lines.append(f"{len(files) - 50} more document(s) are listed in the operations console.")
    body = f'<p style="margin:0 0 20px">{e(intro)}</p>{_h("Summary")}{_table(summary)}' + (_h("Documents") + blocks if files else "")
    why = "You receive this because your address is on the CleanDocs notification list. Reports can be switched off in the operations console, under Approvals."
    text = f"{title}\n\n{intro}\n\nSummary\n{_plain(summary)}\n\nDocuments\n\n" + "\n\n".join(lines) + f"\n\n{why}\n"
    return f"[CleanDocs] {word}: {name}" + (f" ({good} of {len(files)})" if files else ""), _page(title, COLOR.get(run["status"], BAD), body, why), text


def web(title: str, body: str, color: str = BLUE) -> str:
    """The small confirmation page behind the links."""
    return _page(title, color, body, "CleanDocs operations")


def confirm_page(r: dict[str, Any], approve: bool, doc: str, rid: str, secret: str) -> str:
    verb = ("Approve and continue" if r["kind"] == "quality" else "Approve and try again") if approve else "Decline and stop"
    color = GOOD if approve else BAD
    reasons = "".join(f"<li>{e(w)}</li>" for w in r["reasons"])
    hidden = "".join(f'<input type="hidden" name="{k}" value="{e(v)}">' for k, v in (("d", doc), ("r", rid), ("k", secret), ("a", "approve" if approve else "decline")))
    return web(f"{verb}?", f'<p style="margin:0 0 12px"><b>{e(r["filename"])}</b></p><ul style="padding-left:20px">{reasons}</ul><p>{e(r.get("advice") or "")}</p>'
               f'<form method="post" action="review">{hidden}<button style="{FONT};padding:11px 22px;background:{color};color:#fff;border:0;border-radius:4px;font-weight:600;font-size:15px;cursor:pointer">{verb}</button></form>'
               '<p style="color:#5b6f7b;font-size:13.5px">Nothing happens until you press the button. Close this page to leave the document on hold.</p>', color)
