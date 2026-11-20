from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('accounts', '0001_initial')]
    operations = [migrations.AddField(model_name='profile', name='map_provider',
        field=models.CharField(max_length=8, default='amap', choices=[('amap', '高德地图'), ('baidu', '百度地图')], verbose_name='地图偏好'))]
