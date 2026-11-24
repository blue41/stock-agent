#!/usr/bin/env python3
"""Send one slot's spooled fund notifications as a single LINE push.

Usage:  python3 ops/notify_flush.py <pre|post> [--date YYYY-MM-DD]
                                    [--lang zh] [--spool-dir DIR]
                                    [--dry-run OUT_FILE]

notify.py spools a brief into the day's "pre" slot and a wrap or retro into
"post" (see its module docstring). This reads one slot, combines the funds in
fleet order - ai, steady, cruise, bold, rocket, and wrap before retro within a
fund - and sends the lot in ONE push. Five bots x three kinds was 12-15 LINE
messages a day against a 200/month quota; this is one push per slot.

Idempotent by design, and deliberately asymmetric about it: the sent-marker is
claimed with O_CREAT|O_EXCL *before* the POST, so a marker that exists means
"never send this slot again" even when the send outcome was unknown. Given the
quota pressure, one possibly-dropped digest beats a duplicate - the same
content is in the journal, on the dashboard and in the English email either
way. The HTTP outcome is written into the marker for forensics.

An empty slot sends nothing but still claims the marker, so a bot that reports
after the deadline is pushed on its own by notify.py rather than stranded in a
spool nobody will read again.

--dry-run writes the combined text and the bubble split to OUT_FILE: no marker,
no push, nothing leaves the machine.

After the LINE push, the same run resends through gog any English email a
Claude session could not deliver (notify.resend_spooled_emails: the copies
notify.py spools under <date>/email/, resent when their id has a recorded
`fail`, or no outcome at all and the copy is older than 15 minutes). Added
2026-11-15 after three pre-market briefs were lost to a Gmail connector outage
on Nov 13. This pass does not look at the slot marker, so it runs on an
ALREADY SENT or EMPTY slot too, and it sweeps every day still in the spool, so
an email that fails after the post flush goes out at 09:35 the next morning.

Exit code 0 when the slot was sent, already sent, or empty and every email
resend succeeded; 1 when the push itself failed (the fault is in the marker, in
ops/notify_results.jsonl, and in the usual alert email) or an email resend
failed. To deliberately re-send a slot after fixing a transport fault, delete
its .sent.<lang> marker - the spool files are still there.

Needs a line-bot that accepts "messages" on /send (lib/bubbles.js): a combined
post slot is three bubbles, and an older bot rejects anything but a single
"message" string.
"""
import argparse
import json
import os
import sys
from datetime import datetime, timedelta

OPS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, OPS_DIR)
import notify  # noqa: E402  (ops/ is a script directory, not a package)

SLOT_TITLE = {"pre": "盤前簡報", "post": "收盤總結"}
KIND_TITLE = {"brief": "盤前", "wrap": "收盤", "retro": "覆盤"}
SPOOL_KEEP_DAYS = 14


def spooled_items(slot, date, root, lang):
    """Every spooled block for the slot, in fleet order (FUND_LABEL), and wrap
    before retro within a fund. Returns a list of (fund_key, kind, text)."""
    d = notify.slot_dir(slot, date, root)
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return []
    fund_order = list(notify.FUND_LABEL)
    items = []
    for name in names:
        if not name.endswith(".%s.txt" % lang):
            continue
        parts = name[: -len(".%s.txt" % lang)].split(".")
        if len(parts) != 2:
            continue
        fund_key, kind = parts
        if fund_key not in notify.FUND_LABEL:
            continue
        try:
            with open(os.path.join(d, name), encoding="utf-8") as f:
                text = f.read().strip()
        except OSError:
            continue
        if not text:
            continue
        items.append((fund_key, kind, text))
    items.sort(key=lambda it: (fund_order.index(it[0]), notify.KIND_ORDER.get(it[1], 9), it[1]))
    return items


def compose(slot, date, items):
    """One message for the whole slot: a dated header, then a short header per
    fund block so a reader can tell the five funds apart at a glance."""
    funds = []
    for fund_key, _kind, _text in items:
        if fund_key not in funds:
            funds.append(fund_key)
    lines = ["%s %s · %d 檔基金" % (SLOT_TITLE.get(slot, slot), date, len(funds))]
    for fund_key, kind, text in items:
        lines.append("")
        lines.append("── %s · %s ──" % (notify.FUND_LABEL.get(fund_key, fund_key),
                                        KIND_TITLE.get(kind, kind)))
        lines.append(text)
    return "\n".join(lines)


def claim_marker(path):
    """Claim the slot. Returns the open fd, or None if someone already has it."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        return os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        return None


def write_marker(fd, record):
    try:
        os.write(fd, (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8"))
    except Exception:
        pass            # the claim is what matters; the forensics are a bonus
    finally:
        try:
            os.close(fd)
        except Exception:
            pass


def prune_old_days(root, keep_days=SPOOL_KEEP_DAYS):
    """Drop spool day-directories older than keep_days. Only ever touches
    entries directly under root whose name is exactly a YYYY-MM-DD date."""
    import re
    import shutil
    cutoff = (datetime.now() - timedelta(days=keep_days)).strftime("%Y-%m-%d")
    try:
        names = os.listdir(root)
    except OSError:
        return 0
    dropped = 0
    for name in names:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", name) or name >= cutoff:
            continue
        path = os.path.join(root, name)
        if not os.path.isdir(path):
            continue
        try:
            shutil.rmtree(path)
            dropped += 1
        except OSError:
            pass
    return dropped


def flush(slot, date=None, lang="zh", root=None, dry_run=None):
    """Returns (exit_code, lines_to_print)."""
    root = root or notify.spool_root()
    date = date or notify.market_date()
    out = []
    items = spooled_items(slot, date, root, lang)
    marker = notify.sent_marker(slot, date, root, lang)

    if dry_run:
        text = compose(slot, date, items) if items else ""
        bubbles = notify.split_bubbles(text) if text else []
        report = ["DRY RUN - nothing was sent and no marker was written",
                  "slot: %s   date: %s   lang: %s" % (slot, date, lang),
                  "spool: %s" % notify.slot_dir(slot, date, root),
                  "items: %d (%s)" % (len(items),
                                      ", ".join("%s/%s" % (f, k) for f, k, _ in items) or "none"),
                  "combined: %d chars" % len(text),
                  "bubbles: %d (%s)" % (len(bubbles),
                                        ", ".join(str(len(b)) for b in bubbles) or "none"),
                  ""]
        for i, b in enumerate(bubbles, 1):
            report += ["=== bubble %d/%d (%d chars) ===" % (i, len(bubbles), len(b)), b, ""]
        with open(dry_run, "w", encoding="utf-8") as f:
            f.write("\n".join(report))
        out += report[:6] + ["written to: %s" % dry_run]
        return 0, out

    if not items:
        # Nothing spooled. Claim the slot anyway so a late report is pushed on
        # its own instead of sitting in a spool that is never read again.
        fd = claim_marker(marker)
        if fd is None:
            out.append("ALREADY SENT (%s %s) - nothing to do" % (date, slot))
        else:
            write_marker(fd, {"ts": datetime.now().isoformat(timespec="seconds"),
                              "slot": slot, "date": date, "lang": lang,
                              "outcome": "empty", "funds": [], "bubbles": 0})
            out.append("EMPTY (%s %s) - nothing spooled, nothing sent" % (date, slot))
        return 0, out

    fd = claim_marker(marker)
    if fd is None:
        out.append("ALREADY SENT (%s %s) - marker %s exists, not sending again"
                   % (date, slot, os.path.basename(marker)))
        return 0, out

    text = compose(slot, date, items)
    bubbles = notify.split_bubbles(text)
    funds = sorted({f for f, _, _ in items}, key=lambda f: list(notify.FUND_LABEL).index(f))
    out.append("%s %s: %d items from %d funds, %d chars -> %d bubble(s) [%s]"
               % (slot, date, len(items), len(funds), len(text), len(bubbles),
                  ", ".join(str(len(b)) for b in bubbles)))

    ok, info, fault = notify.send_to_line(bubbles, allow_resync=True)
    out.append("webhook-%s: %s" % (lang, info))
    if not ok:
        out.append("      " + notify.maybe_send_alert(fault, info, "fleet %s digest" % slot))

    write_marker(fd, {"ts": datetime.now().isoformat(timespec="seconds"),
                      "slot": slot, "date": date, "lang": lang,
                      "outcome": "sent" if ok else "failed", "fault": fault,
                      "info": info.splitlines()[0] if info else "",
                      "funds": funds, "items": ["%s/%s" % (f, k) for f, k, _ in items],
                      "chars": len(text), "bubbles": [len(b) for b in bubbles]})

    # One delivery record per push, in the same place notify.py writes its own.
    notify._record("_fleet", "fleet %s digest" % slot, "send",
                   {"kind": slot, "subject_en": "fleet %s digest %s (%s)"
                    % (slot, date, ", ".join(funds))}, list(out))
    prune_old_days(root)
    return (0 if ok else 1), out


def main():
    ap = argparse.ArgumentParser(description="Send one slot's spooled fund notifications "
                                             "as a single LINE push.")
    ap.add_argument("slot", choices=list(notify.SLOTS))
    ap.add_argument("--date", help="spool date, YYYY-MM-DD in US Eastern (default: today ET)")
    ap.add_argument("--lang", default="zh")
    ap.add_argument("--spool-dir", help="override the spool root (also NOTIFY_SPOOL_DIR)")
    ap.add_argument("--dry-run", metavar="OUT_FILE",
                    help="write the combined text and bubble split here; send nothing")
    a = ap.parse_args()

    code, lines = flush(a.slot, a.date, a.lang, a.spool_dir, a.dry_run)
    print("NOTIFY FLUSH %s:" % a.slot)
    for line in lines:
        print("  " + line)
    # Email fallback: whatever a session recorded as a failed send_message (or
    # never recorded at all) goes out through gog now. Independent of the slot
    # marker and of the date: it sweeps every copy still in the spool.
    if not a.dry_run:
        emails_ok, email_lines = notify.resend_spooled_emails(root=a.spool_dir)
        if email_lines:
            print("EMAIL RESEND (gog fallback):")
            for line in email_lines:
                print("  " + line)
        if not emails_ok:
            code = code or 1
    # A transport alert is now COMPOSED, not sent (notify.py no longer touches
    # Mail). This runs under launchd with no session reading stdout, so the block
    # lands in notify_flush.launchd.log as the record of what was not emailed.
    for line in notify.pending_email_block():
        print(line)
    sys.exit(code)


if __name__ == "__main__":
    main()
