from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True
    dependencies = []
    operations = [migrations.CreateModel(name='MapServiceHealth', fields=[
        ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
        ('provider', models.CharField(max_length=8, unique=True, choices=[('amap', '高德地图'), ('baidu', '百度地图')])),
        ('state', models.CharField(max_length=8, choices=[('online', '在线'), ('failed', '检测异常')])),
        ('config_stamp', models.CharField(max_length=600)),
        ('checked_at', models.DateTimeField(auto_now=True)),
    ], options={'verbose_name': '地图连接检测', 'verbose_name_plural': '地图连接检测'})]
