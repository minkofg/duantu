from django.http import HttpResponse
from django.template.loader import get_template


def _page(status, title, message):
    # No request context processors: even a database outage must render safely.
    html = get_template("errors/page.html").render({"status": status, "error_title": title, "error_message": message})
    return HttpResponse(html, status=status)


def bad_request(request, exception):
    return _page(400, "请求无法处理", "请检查访问地址，或返回首页重试。")


def permission_denied(request, exception):
    return _page(403, "无权访问", "请使用有权限的账号登录后再试。")


def not_found(request, exception):
    return _page(404, "页面不存在", "页面可能已被删除，或链接地址不正确。")


def server_error(request):
    return _page(500, "暂时无法完成请求", "请稍后重试；如果仍然无法访问，请联系管理员。")
