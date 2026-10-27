from django.db import models


class MapServiceHealth(models.Model):
    provider = models.CharField(max_length=8, unique=True, choices=[('amap', '高德地图'), ('baidu', '百度地图')])
    state = models.CharField(max_length=8, choices=[('online', '在线'), ('failed', '检测异常')])
    config_stamp = models.CharField(max_length=600)
    checked_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = verbose_name_plural = '地图连接检测'
