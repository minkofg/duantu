"""最终编排回归：独立SQLite，并屏蔽真实系统配置。"""
import os,sys
from pathlib import Path
ROOT=Path(r'D:\ai\deepseek\毕业设计');sys.path.insert(0,str(ROOT))
os.environ['DJANGO_SETTINGS_MODULE']='config.settings'
os.environ['DEEPSEEK_API_KEY']=''
os.environ['DEEPSEEK_CONFIG_PATH']=str(ROOT/'review-NO-REAL-KEY.json')
os.environ.pop('DEEPSEEK_PRICE_JSON',None)
import django;django.setup()
from django.conf import settings
from django.test.runner import DiscoverRunner
settings.DATABASES['default']['TEST']['NAME']=ROOT/'review_t4_all_final.sqlite3'
raise SystemExit(bool(DiscoverRunner(verbosity=1,interactive=False).run_tests(sys.argv[1:] or ['accounts','planning','execution'])))
