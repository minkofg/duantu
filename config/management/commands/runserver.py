from django.conf import settings
from django.contrib.staticfiles.management.commands.runserver import Command as StaticRunserverCommand
from django.core.management import CommandError
from config.local_server import port_is_serving, server_lease
from config.static_handler import LocalStaticFilesHandler


class Command(StaticRunserverCommand):
    def get_handler(self, *args, **options):
        use_static = options.get("use_static_handler", True)
        handler = super().get_handler(*args, **{**options, "use_static_handler": False})
        return LocalStaticFilesHandler(handler) if use_static else handler

    def inner_run(self, *args, **options):
        # Only the serving process holds the lease, not an autoreloader supervisor.
        with server_lease(settings.BASE_DIR, self.port):
            if port_is_serving(self.addr, self.port):
                raise CommandError(f"端口 {self.port} 已有服务。未启动重复实例，请检查现有服务后再启动。")
            return super().inner_run(*args, **options)
