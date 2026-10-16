#!/usr/bin/env python3
# Move the Rocket Claude Code task to :10/:30/:50 so it stops queueing behind the other three
# (recordedSkips global_limit on every round). Quits Claude, edits the store, relaunches.
import json, os, glob, shutil, subprocess, time, datetime, sys
H = os.path.expanduser('~')
CODE = glob.glob(H + '/Library/Application Support/Claude/claude-code-sessions/*/42265698-*/scheduled-tasks.json')[0]
LOG = H + '/dev/stock-agent/ops/offset_rocket_cron.log'
NEW = '10-50/20 9-16 * * 1-5'
def log(m): open(LOG, 'a').write(time.strftime('%F %T ') + m + chr(10))
def running(): return subprocess.run(['pgrep', '-x', 'Claude'], capture_output=True).returncode == 0
cut = time.time() - 90
for p in glob.glob(H + '/.claude/projects/*/*.jsonl'):
    if os.path.getmtime(p) > cut and 'ai-trading' in open(p, errors='ignore').read(400):
        log('ABORT: a round transcript is active'); sys.exit(1)
d = json.load(open(CODE))
t = [x for x in d['scheduledTasks'] if x['id'] == 'ai-trading-rocket'][0]
if t['cronExpression'] == NEW: log('already set'); sys.exit(0)
log('quitting Claude; rocket cron %s -> %s' % (t['cronExpression'], NEW))
subprocess.run(['osascript', '-e', 'tell application "Claude" to quit'])
for _ in range(60):
    if not running(): break
    time.sleep(1)
if running(): log('ABORT: Claude did not quit'); sys.exit(1)
time.sleep(2)
stamp = time.strftime('%Y%m%d-%H%M%S')
shutil.copy2(CODE, CODE + '.bak-rocket-offset-' + stamp)
d = json.load(open(CODE))
for x in d['scheduledTasks']:
    if x['id'] == 'ai-trading-rocket': x['cronExpression'] = NEW
tmp = CODE + '.tmp'; json.dump(d, open(tmp, 'w'), indent=2); os.replace(tmp, CODE)
subprocess.run(['open', '-a', 'Claude'])
log('relaunched Claude (backup .bak-rocket-offset-%s)' % stamp)
