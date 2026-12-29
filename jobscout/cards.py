"""Pieces shared by the two personal pages (plain report and scored page): live status, past
applications, screening questions, and the "Copy tracker row" button."""

import html
import json

from .tracker import exact_company

e = html.escape
STATUS = {"closed": ("closed", "Closed"), "maybe_closed": ("maybe", "May be closed"),
          "unknown": ("unknown", "Couldn't check if still open")}

CSS = """
.live{display:inline-block;font-size:12px;border-radius:4px;padding:0 6px;border:1px solid currentColor}
.live.closed{color:#b03a3a}.live.maybe{color:#a86a00}.live.unknown{color:#7a7d85}
.past{font-size:13px;margin:6px 0;padding:6px 10px;border-left:3px solid #a86a00}
.past ul,.questions ul{margin:2px 0;padding-left:18px}
.questions{font-size:13px;margin:6px 0}.questions summary{cursor:pointer}
@media (prefers-color-scheme:dark){.live.closed{color:#e88}.live.maybe{color:#e0a54a}.live.unknown{color:#a0a4ab}}
"""

JS = """
function fallbackCopy(text) {
  const ta = document.createElement('textarea');
  ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
  document.body.appendChild(ta); ta.select();
  let ok = false; try { ok = document.execCommand('copy'); } catch (e) {}
  ta.remove(); return ok;
}
function localDay(d = new Date()) {
  const two = n => String(n).padStart(2, '0');
  return d.getFullYear() + '-' + two(d.getMonth() + 1) + '-' + two(d.getDate());
}
function trackerText(btn) {
  return JSON.parse(btn.dataset.row).map(v => v === '{today}' ? localDay() : v).join('\\t');
}
function copyButton(selector, getText) {
  document.querySelectorAll(selector).forEach(btn => {
    const label = btn.textContent;
    btn.addEventListener('click', async () => {
      const text = getText(btn);
      let ok = false;
      try { await navigator.clipboard.writeText(text); ok = true; } catch (e) { ok = fallbackCopy(text); }
      btn.textContent = ok ? 'Copied ✓' : 'Copy failed';
      btn.classList.toggle('done', ok);
      setTimeout(() => { btn.textContent = label; btn.classList.remove('done'); }, 1800);
    });
  });
}
copyButton('button.track', trackerText);
"""


def status_html(job):
    kind, label = STATUS.get(job.get("live_status"), (None, None))
    return f'<span class="live {kind}">{label}</span>' if kind else ""


def past_html(job, tracker):
    apps = tracker.past(job["company"])
    if not apps:
        return ""
    items = []
    for a in apps:
        when = f"{a['day']:%b} {a['day'].day}, {a['day'].year}" if a["day"] else a["date"] or "no date"
        # "Acme" in the tracker may not be "Acme Robotics", so loose matches say so.
        named = "" if exact_company(a["company"], job["company"]) else f"{e(a['company'])} (similar name): "
        items.append(f"<li>{named}{e(a['role'] or 'role not recorded')} · {e(when)} · "
                     f"<strong>{e(a['status'] or 'no result yet')}</strong></li>")
    sure = sum(exact_company(a["company"], job["company"]) for a in apps)
    head = ("You may have applied here" if not sure else "You applied here once" if sure == 1
            else f"You applied here {sure} times")
    return f'<div class="past">{head}:<ul>{"".join(items)}</ul></div>'


def questions_html(job):
    qs = job.get("questions") or []
    if not qs:
        return ""
    items = "".join(f"<li>{e(q['label'])}" + (f" <em>({e(q['answer'])})</em>" if q["answer"] else "") + "</li>" for q in qs)
    return f'<details class="questions"><summary>Required screening questions ({len(qs)})</summary><ul>{items}</ul></details>'


def track_button(job, tracker):
    return f'<button type="button" class="track" data-row="{e(json.dumps(tracker.row(job), ensure_ascii=False))}">Copy tracker row</button>'
