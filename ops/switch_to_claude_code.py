#!/usr/bin/env python3
# Moves the four ai-trading funds from Cowork scheduled tasks to Claude Code local tasks
# (or back with --revert). Both stores are loaded once by the Claude app and written back
# from memory, so this waits for a quiet moment (no round mid-run), quits Claude, edits
# both stores (backups kept), and relaunches it.
import json, os, shutil, subprocess, sys, time, glob, datetime
H = os.path.expanduser('~')
COWORK = glob.glob(H + '/Library/Application Support/Claude/local-agent-mode-sessions/*/42265698-*/scheduled-tasks.json')[0]
CODE = glob.glob(H + '/Library/Application Support/Claude/claude-code-sessions/*/42265698-*/scheduled-tasks.json')[0]
SESS = os.path.dirname(COWORK)
IDS = ['ai-trading', 'ai-trading-bold', 'ai-trading-cruise', 'ai-trading-rocket']
LOG = H + '/dev/stock-agent/ops/switch_to_claude_code.log'
REVERT = '--revert' in sys.argv
def log(m): open(LOG, 'a').write(time.strftime('%F %T ') + m + chr(10))
def running(): return subprocess.run(['pgrep', '-x', 'Claude'], capture_output=True).returncode == 0
def busy():
    if datetime.datetime.now().minute % 20 < 6: return 'inside a round-start window'
    cut = time.time() - 90
    for p in glob.glob(SESS + '/*/.claude/projects/*/*.jsonl') + glob.glob(H + '/.claude/projects/*/*.jsonl'):
        try:
            if os.path.getmtime(p) > cut: return 'transcript active: ' + p[-60:]
        except OSError: pass
    return None
deadline = time.time() + 30 * 60
while True:
    why = busy()
    if not why: break
    if time.time() > deadline: log('ABORT: never found a quiet moment - nothing changed'); sys.exit(1)
    time.sleep(15)
log('quiet - quitting Claude')
subprocess.run(['osascript', '-e', 'tell application "Claude" to quit'])
for _ in range(60):
    if not running(): break
    time.sleep(1)
if running(): log('ABORT: Claude did not quit within 60s - nothing changed'); sys.exit(1)
time.sleep(2)
stamp = time.strftime('%Y%m%d-%H%M%S')
for f in (COWORK, CODE): shutil.copy2(f, f + '.bak-switch-' + stamp)
now = datetime.datetime.now(datetime.timezone.utc)
slot = now.replace(minute=now.minute - now.minute % 20, second=0, microsecond=0)
c = json.load(open(COWORK))
for t in c['scheduledTasks']:
    if t['id'] in IDS:
        t['enabled'] = REVERT; log('cowork %s enabled=%s' % (t['id'], REVERT))
k = json.load(open(CODE))
for t in k['scheduledTasks']:
    if t['id'] in IDS:
        t['enabled'] = not REVERT
        if not REVERT: t['lastScheduledFor'] = slot.strftime('%Y-%m-%dT%H:%M:%S.000Z')
        log('claude-code %s enabled=%s' % (t['id'], not REVERT))
for f, d in ((COWORK, c), (CODE, k)):
    tmp = f + '.tmp'; json.dump(d, open(tmp, 'w'), indent=2); os.replace(tmp, f)
subprocess.run(['open', '-a', 'Claude'])
log('relaunched Claude (backups *.bak-switch-%s)' % stamp)
