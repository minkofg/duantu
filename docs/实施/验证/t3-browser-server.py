import os
import sys
from pathlib import Path
ROOT = Path(r'D:\ai\deepseek\毕业设计')
sys.path.insert(0, str(ROOT))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
from django.conf import settings
settings.DATABASES['default']['NAME'] = ROOT / os.environ['T2_REVIEW_DB']
import django
django.setup()
from django.core.management import call_command
from django.contrib.auth.models import User
call_command('migrate', interactive=False, verbosity=0)
call_command('import_synthetic_catalog', verbosity=0)
admin_user = User.objects.create_superuser('browser_admin', password=os.environ['T2_REVIEW_ADMIN_PASSWORD'])
print('T2 browser isolated database ready', flush=True)
call_command('runserver', '127.0.0.1:8732', use_reloader=False)
