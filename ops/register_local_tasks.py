#!/usr/bin/env python3
# Registers the four ai-trading funds as PAUSED local Claude Code scheduled tasks.
# The Claude app loads its task store once and writes it back from memory, so this
# quits Claude, edits the store, and relaunches it. --restore puts the backup back.
import json, os, shutil, subprocess, sys, time, glob
STORE = glob.glob(os.path.expanduser('~/Library/Application Support/Claude/claude-code-sessions/*/*/scheduled-tasks.json'))[0]
BAK = STORE + '.bak-before-ai-trading'
LOG = os.path.expanduser('~/dev/stock-agent/ops/register_local_tasks.log')
TASKS = [('ai-trading','AI Fund round','claude-opus-5-5'),
         ('ai-trading-bold','Bold AI Fund round','claude-opus-5-5'),
         ('ai-trading-cruise','Cruise AI Fund round','claude-sonnet-5-5'),
         ('ai-trading-rocket','Rocket AI Fund round','claude-fable-5-1')]
def log(m):
    open(LOG,'a').write(time.strftime('%F %T ')+m+'\n')
def running():
    return subprocess.run(['pgrep','-x','Claude'],capture_output=True).returncode == 0
time.sleep(4)
subprocess.run(['osascript','-e','tell application "Claude" to quit'])
for _ in range(60):
    if not running(): break
    time.sleep(1)
if running():
    log('ABORT: Claude did not quit within 60s - store untouched'); sys.exit(1)
time.sleep(2)
if '--restore' in sys.argv:
    shutil.copy2(BAK, STORE); log('restored backup')
else:
    if not os.path.exists(BAK): shutil.copy2(STORE, BAK)
    d = json.load(open(STORE)); have = {t['id'] for t in d['scheduledTasks']}
    now = int(time.time()*1000)
    for tid, name, model in TASKS:
        if tid in have: log('skip existing '+tid); continue
        d['scheduledTasks'].append({'id':tid,'displayName':name,'cronExpression':'*/20 9-16 * * 1-5',
            'enabled':False,'filePath':os.path.expanduser('~/.claude/scheduled-tasks/%s/SKILL.md'%tid),
            'createdAt':now,'cwd':os.path.expanduser('~/dev/stock-agent'),'useWorktree':False,
            'permissionMode':'auto','model':model,'approvedPermissions':[]})
        log('added '+tid+' '+model)
    tmp = STORE+'.tmp'; json.dump(d, open(tmp,'w'), indent=2); os.replace(tmp, STORE)
subprocess.run(['open','-a','Claude'])
log('relaunched Claude')
