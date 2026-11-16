"""升级既有演示库前用SQLite备份API备份，核对账号和行程数量。"""
import sys,os,json,sqlite3
from pathlib import Path
from datetime import datetime
ROOT=Path(r'D:\ai\deepseek\毕业设计')
sys.path.insert(0,str(ROOT))
stamp=datetime.now().strftime('%Y%m%d-%H%M%S')
database=ROOT/'db.sqlite3'
folder=ROOT/'backups';folder.mkdir(exist_ok=True)
backup=folder/f'T3-before-migrate-{stamp}.sqlite3'
if not database.exists():raise SystemExit('既有演示库缺失，停止自动创建替代库')
with sqlite3.connect(str(database)) as src,sqlite3.connect(str(backup)) as dest:
    src.backup(dest)
os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings')
import django
django.setup()
from django.core.management import call_command
from django.contrib.auth.models import User
from planning.models import Trip
before={'users':User.objects.count(),'trips':Trip.objects.count()}
call_command('migrate',interactive=False,verbosity=1)
after={'users':User.objects.count(),'trips':Trip.objects.count()}
if before!=after:raise SystemExit('迁移前后账号或行程数量不一致，需复核')
print(json.dumps({'backup':str(backup),'before':before,'after':after},ensure_ascii=False))
