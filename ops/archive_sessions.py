#!/usr/bin/env python3
"""Archive (not delete) scheduled-run transcripts older than --days. DRY RUN unless --apply.

Ian's choice 2026-10-16: nothing is thrown away. Run records older than the window are
moved into compressed tarballs under the Stock Finance folder, one tarball per archive run,
with an index line per record so a run can still be found and extracted.

Eligible records (nothing else is ever touched):
  cowork       ~/Library/Application Support/Claude/local-agent-mode-sessions/<acct>/<org>/<run>/
               - one directory per Cowork scheduled run (uploads/SKILL.md name: ai-trading*)
  claude-code  ~/.claude/projects/<cwd>/<session>.jsonl whose first message is a
               <scheduled-task name="ai-trading..."> (since 2026-10-14)

Archive: ~/Documents/Documents - Mac/Claude/Projects/Stock Finance/run-archive/
           runs-<YYYYMMDD-HHMMSS>.tar.gz     the records (paths relative to each store root)
           index.jsonl                       one line per archived record: source, task,
                                             original path, mtime, size, tarball
The reporting scripts (round_cost_report, retro_health, notify_history, held_round_spend) read
the live stores only, so keep --days at least as long as the longest window you report on.

Usage: archive_sessions.py [--days 30] [--apply]
Restore one record: tar -xzf <tarball> -C <store root> <relative path>  (see index.jsonl)
"""
import argparse, glob, json, os, re, shutil, tarfile, time

H = os.path.expanduser('~')
COWORK = glob.glob(H + '/Library/Application Support/Claude/local-agent-mode-sessions/*/*/')
CODE = glob.glob(H + '/.claude/projects/*/')
ARCHIVE = H + '/Documents/Documents - Mac/Claude/Projects/Stock Finance/run-archive'


def task_of_cowork(d):
    sk = os.path.join(d, 'uploads', 'SKILL.md')
    if not os.path.isfile(sk):
        return None
    for ln in open(sk, errors='ignore').readlines()[:6]:
        if ln.startswith('name:'):
            return ln.split(':', 1)[1].strip()
    return None


def task_of_jsonl(f):
    try:
        head = open(f, errors='ignore').read(600)
    except OSError:
        return None
    m = re.search(r'scheduled-task name=\\?"(ai-trading[a-z-]*)', head)
    return m.group(1) if m else None


def du(path):
    if os.path.isfile(path):
        return os.path.getsize(path)
    total = 0
    for root, _, files in os.walk(path):
        for n in files:
            try:
                total += os.path.getsize(os.path.join(root, n))
            except OSError:
                pass
    return total


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--days', type=int, default=30)
    ap.add_argument('--apply', action='store_true')
    a = ap.parse_args()
    cut = time.time() - a.days * 86400
    victims, kept = [], 0          # (source, store_root, path, task, mtime, size)
    for root in COWORK:
        for d in os.listdir(root):
            p = os.path.join(root, d)
            if not os.path.isdir(p):
                continue
            task = task_of_cowork(p)
            if not task or not task.startswith('ai-trading'):
                continue
            if os.path.getmtime(p) < cut:
                victims.append(('cowork', root, p, task, os.path.getmtime(p), du(p)))
            else:
                kept += 1
    for root in CODE:
        for f in glob.glob(root + '*.jsonl'):
            task = task_of_jsonl(f)
            if not task:
                continue
            if os.path.getmtime(f) < cut:
                victims.append(('claude-code', root, f, task, os.path.getmtime(f), os.path.getsize(f)))
            else:
                kept += 1
    total = sum(v[5] for v in victims)
    by = {}
    for src, _, _, _, _, sz in victims:
        by.setdefault(src, [0, 0]); by[src][0] += 1; by[src][1] += sz
    print('window %d days | %d run records older than that, %.2f GB on disk | %d newer kept live'
          % (a.days, len(victims), total / 1e9, kept))
    for src, (n, sz) in sorted(by.items()):
        print('  %-12s %5d records  %.2f GB' % (src, n, sz / 1e9))
    if not victims:
        return
    if not a.apply:
        print('DRY RUN - nothing moved (pass --apply)')
        return
    os.makedirs(ARCHIVE, exist_ok=True)
    stamp = time.strftime('%Y%m%d-%H%M%S')
    tar_path = os.path.join(ARCHIVE, 'runs-%s.tar.gz' % stamp)
    with tarfile.open(tar_path, 'w:gz') as tar, open(os.path.join(ARCHIVE, 'index.jsonl'), 'a') as idx:
        for src, root, p, task, mt, sz in victims:
            rel = os.path.relpath(p, root)
            tar.add(p, arcname=rel)
            idx.write(json.dumps({'source': src, 'task': task, 'store_root': root, 'path': rel,
                                  'mtime': time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(mt)),
                                  'bytes': sz, 'tarball': os.path.basename(tar_path)}) + chr(10))
    # verify the tarball opens and holds every record before removing anything
    with tarfile.open(tar_path, 'r:gz') as tar:
        names = set(tar.getnames())
    missing = [p for _, root, p, _, _, _ in victims
               if os.path.relpath(p, root) not in names and os.path.relpath(p, root).rstrip('/') not in names]
    if missing:
        print('ABORT: %d records are not in the tarball; nothing removed. First: %s' % (len(missing), missing[0]))
        return
    for src, root, p, _, _, _ in victims:
        if os.path.isdir(p):
            shutil.rmtree(p, ignore_errors=True)
        else:
            try:
                os.remove(p)
            except OSError:
                pass
    print('archived %d records (%.2f GB) -> %s (%.2f GB compressed); originals removed'
          % (len(victims), total / 1e9, tar_path, os.path.getsize(tar_path) / 1e9))


if __name__ == '__main__':
    main()
