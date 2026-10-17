#!/usr/bin/env python3
# 2026-10-16 (Ian: retire the disabled Cowork fund tasks). Removes the five ai-trading* entries
# from the Cowork scheduled-task store - all disabled since the 10/15 move to Claude Code - after
# exporting them to memory-archive. Quits Claude, edits the store, relaunches. Same mechanics as
# offset_rocket_cron.py. Nothing in the Claude Code store is touched.
import json, os, glob, shutil, subprocess, time, sys
H = os.path.expanduser('~')
STORE = glob.glob(H + '/Library/Application Support/Claude/local-agent-mode-sessions/*/42265698-*/scheduled-tasks.json')[0]
ARCH = H + '/Documents/Documents - Mac/Claude/Projects/Stock Finance/memory-archive'
LOG = H + '/dev/stock-agent/ops/retire_cowork_fund_tasks.log'
NAMES = {'ai-trading', 'ai-trading-steady', 'ai-trading-cruise', 'ai-trading-bold', 'ai-trading-rocket'}
def log(m): open(LOG, 'a').write(time.strftime('%F %T ') + m + chr(10))
def running(): return subprocess.run(['pgrep', '-x', 'Claude'], capture_output=True).returncode == 0
cut = time.time() - 90
for p in glob.glob(H + '/.claude/projects/*/*.jsonl'):
    if os.path.getmtime(p) > cut and 'ai-trading' in open(p, errors='ignore').read(400):
        log('ABORT: a round transcript is active'); sys.exit(1)
d = json.load(open(STORE))
gone = [t for t in d['scheduledTasks'] if t.get('id') in NAMES or t.get('name') in NAMES]
if not gone: log('nothing to retire'); sys.exit(0)
if any(t.get('enabled') for t in gone): log('ABORT: an ai-trading Cowork task is still enabled'); sys.exit(1)
log('quitting Claude; retiring %d Cowork tasks: %s' % (len(gone), ', '.join(t.get('id') or t.get('name') for t in gone)))
subprocess.run(['osascript', '-e', 'tell application "Claude" to quit'])
for _ in range(60):
    if not running(): break
    time.sleep(1)
if running(): log('ABORT: Claude did not quit'); subprocess.run(['open', '-a', 'Claude']); sys.exit(1)
time.sleep(2)
stamp = time.strftime('%Y%m%d-%H%M%S')
shutil.copy2(STORE, STORE + '.bak-retire-funds-' + stamp)
d = json.load(open(STORE))
gone = [t for t in d['scheduledTasks'] if t.get('id') in NAMES or t.get('name') in NAMES]
json.dump(gone, open(os.path.join(ARCH, 'cowork-fund-tasks-retired-%s.json' % stamp), 'w'), indent=2)
d['scheduledTasks'] = [t for t in d['scheduledTasks'] if t not in gone]
tmp = STORE + '.tmp'; json.dump(d, open(tmp, 'w'), indent=2); os.replace(tmp, STORE)
subprocess.run(['open', '-a', 'Claude'])
log('removed %d; %d tasks remain; backup .bak-retire-funds-%s; export in memory-archive; relaunched Claude' % (len(gone), len(d['scheduledTasks']), stamp))
