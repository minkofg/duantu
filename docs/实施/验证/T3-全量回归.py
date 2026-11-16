"""编排全量回归，明确使用独立文件库，不与Harness自测/演示库共用。"""
import os,sys
from pathlib import Path
ROOT=Path(r'D:\ai\deepseek\毕业设计')
sys.path.insert(0,str(ROOT))
os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings')
import django
django.setup()
from django.conf import settings
from django.test.runner import DiscoverRunner
settings.DATABASES['default']['TEST']['NAME']=ROOT/'review_t3_all_final.sqlite3'
raise SystemExit(bool(DiscoverRunner(verbosity=1,interactive=False).run_tests(['accounts','planning','execution'])))
