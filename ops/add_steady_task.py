#!/usr/bin/env python3
# Adds ai-trading-steady as a PAUSED Claude Code task (sonnet-5-5). Waits for a quiet
# moment between rounds, quits Claude, edits the store (backup kept), relaunches.
import json, os, shutil, subprocess, sys, time, glob, datetime
H = os.path.expanduser('~')
CODE = glob.glob(H + '/Library/Application Support/Claude/claude-code-sessions/*/42265698-*/scheduled-tasks.json')[0]
SESS = glob.glob(H + '/Library/Application Support/Claude/local-agent-mode-sessions/*/42265698-*')[0]
LOG = H + '/dev/stock-agent/ops/switch_to_claude_code.log'
def log(m): open(LOG, 'a').write(time.strftime('%F %T ') + '[steady] ' + m + chr(10))
def running(): return subprocess.run(['pgrep', '-x', 'Claude'], capture_output=True).returncode == 0
def busy():
    if datetime.datetime.now().minute % 20 < 6: return True
    cut = time.time() - 90
    for p in glob.glob(SESS + '/*/.claude/projects/*/*.jsonl') + glob.glob(H + '/.claude/projects/*/*.jsonl'):
        try:
            if os.path.getmtime(p) > cut: return True
        except OSError: pass
    return False
deadline = time.time() + 30 * 60
while busy():
    if time.time() > deadline: log('ABORT: no quiet moment - nothing changed'); sys.exit(1)
    time.sleep(15)
log('quiet - quitting Claude')
subprocess.run(['osascript', '-e', 'tell application "Claude" to quit'])
for _ in range(60):
    if not running(): break
    time.sleep(1)
if running(): log('ABORT: Claude did not quit - nothing changed'); sys.exit(1)
time.sleep(2)
shutil.copy2(CODE, CODE + '.bak-steady-' + time.strftime('%Y%m%d-%H%M%S'))
d = json.load(open(CODE))
if any(t['id'] == 'ai-trading-steady' for t in d['scheduledTasks']):
    log('already present - unchanged')
else:
    d['scheduledTasks'].append({'id': 'ai-trading-steady', 'displayName': 'Steady AI Fund round',
        'cronExpression': '*/20 9-16 * * 1-5', 'enabled': False,
        'filePath': H + '/.claude/scheduled-tasks/ai-trading-steady/SKILL.md',
        'createdAt': int(time.time() * 1000), 'cwd': H + '/dev/stock-agent', 'useWorktree': False,
        'permissionMode': 'auto', 'model': 'claude-sonnet-5-5', 'approvedPermissions': []})
    tmp = CODE + '.tmp'; json.dump(d, open(tmp, 'w'), indent=2); os.replace(tmp, CODE)
    log('added ai-trading-steady paused, claude-sonnet-5-5')
subprocess.run(['open', '-a', 'Claude'])
log('relaunched Claude')
