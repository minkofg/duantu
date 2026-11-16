"""独立运行实验CLI，拒绝网络、真实secrets和主库访问，不替代业务实现。"""
import argparse
import json
import os
from pathlib import Path
import runpy
import sys
from datetime import datetime, timezone

ROOT = Path(r'D:\ai\deepseek\毕业设计')
CANONICAL = Path(r'D:\ai\gpt-code\毕业设计')
parser = argparse.ArgumentParser()
target = parser.add_mutually_exclusive_group(required=True)
target.add_argument('--module')
target.add_argument('--script')
parser.add_argument('--report', required=True)
parser.add_argument('cli_args', nargs=argparse.REMAINDER)
args = parser.parse_args()
report_path = Path(args.report).resolve()
if not report_path.is_relative_to(CANONICAL):
    parser.error('Report must stay in canonical workspace')
if args.script:
    script_path = (ROOT / args.script).resolve()
    if not script_path.is_relative_to(ROOT):
        parser.error('Script must stay in implementation workspace')

os.environ['DEEPSEEK_API_KEY'] = ''
os.environ['DEEPSEEK_CONFIG_PATH'] = str(ROOT / 'review-NO-REAL-KEY.json')
os.environ['AMAP_CONFIG_PATH'] = str(ROOT / 'review-NO-REAL-AMAP.json')
os.environ.pop('DEEPSEEK_PRICE_JSON', None)
sys.path.insert(0, str(ROOT))
events = []
secret_root = os.path.normcase(str((ROOT / 'secrets').resolve()))
main_db = os.path.normcase(str((ROOT / 'db.sqlite3').resolve()))

def deny(kind):
    events.append(kind)
    raise RuntimeError('Independent QA disallows ' + kind)

def audit(event, arguments):
    if event in {'socket.connect', 'socket.connect_ex', 'socket.getaddrinfo', 'socket.sendto'}:
        deny('network:' + event)
    if event in {'open', 'sqlite3.connect'} and arguments:
        raw = arguments[0]
        if isinstance(raw, (str, bytes, os.PathLike)):
            text = os.fsdecode(raw)
            if text.startswith('file:'):
                from urllib.parse import unquote, urlsplit
                text = unquote(urlsplit(text).path).lstrip('/')
            path = os.path.normcase(str(Path(text).resolve()))
            if path == secret_root or path.startswith(secret_root + os.sep):
                deny('real-secrets-access')
            if path == main_db:
                deny('main-database-access')

sys.addaudithook(audit)
cli_args = args.cli_args[1:] if args.cli_args[:1] == ['--'] else args.cli_args
sys.argv = [args.module or str(script_path)] + cli_args
exit_code = 0
failure = None
started = datetime.now(timezone.utc).isoformat()
try:
    if args.module:
        runpy.run_module(args.module, run_name='__main__', alter_sys=True)
    else:
        runpy.run_path(str(script_path), run_name='__main__')
except SystemExit as exc:
    exit_code = exc.code if isinstance(exc.code, int) else int(bool(exc.code))
except BaseException as exc:
    exit_code = 1
    failure = type(exc).__name__ + ': ' + str(exc)
finally:
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report = {
        'started_utc': started,
        'finished_utc': datetime.now(timezone.utc).isoformat(),
        'entry': args.module or args.script,
        'exit_code': exit_code,
        'denied_attempts': events,
        'failure': failure,
        'guard_scope': 'Python audit hooks: sockets, real secrets directory, primary db; not an OS sandbox',
    }
    try:
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf8')
    except OSError as exc:
        report['report_write_error'] = type(exc).__name__
        print(json.dumps({'qa_guard_report_fallback': report}, ensure_ascii=False))
    print(json.dumps({'qa_guard_exit_code': exit_code, 'denied_attempts': len(events)}, ensure_ascii=False))
raise SystemExit(exit_code)
