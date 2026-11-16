"""T5全量业务回归：临时SQLite，屏蔽真实配置。"""
import os,sys,tempfile
from pathlib import Path
ROOT=Path(r'D:\ai\deepseek\毕业设计');sys.path.insert(0,str(ROOT))
os.environ['DJANGO_SETTINGS_MODULE']='config.settings'
os.environ['DEEPSEEK_API_KEY']=''
os.environ['DEEPSEEK_CONFIG_PATH']=str(ROOT/'review-NO-REAL-KEY.json')
os.environ['AMAP_CONFIG_PATH']=str(ROOT/'review-NO-REAL-AMAP.json')
os.environ.pop('DEEPSEEK_PRICE_JSON',None)
import django;django.setup()
from django.conf import settings
from django.test.runner import DiscoverRunner
settings.DATABASES['default']['TEST']['NAME']=Path(tempfile.gettempdir())/('review_t5_final_'+str(os.getpid())+'.sqlite3')
raise SystemExit(bool(DiscoverRunner(verbosity=1,interactive=False).run_tests(sys.argv[1:] or ['accounts','catalog','planning','execution','sharing','maps'])))
