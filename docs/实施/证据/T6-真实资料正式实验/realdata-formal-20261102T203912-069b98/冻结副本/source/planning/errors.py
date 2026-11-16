"""领域异常：统一映射为结构化拒绝，不向调用方泄漏其他用户内容。"""

from __future__ import annotations


class DomainError(Exception):
    code = "DOMAIN_ERROR"
    http_status = 400

    def __init__(self, message: str, **detail: object) -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail

    def as_dict(self) -> dict:
        payload = {"code": self.code, "message": self.message}
        if self.detail:
            payload["detail"] = {key: str(value) for key, value in self.detail.items()}
        return payload


class InvalidInput(DomainError):
    code = "INVALID_INPUT"
    http_status = 400


class StaleRevision(DomainError):
    """表单携带的预期 revision 已落后：拒绝写入，不覆盖新内容。"""

    code = "STALE_REVISION"
    http_status = 409


class StateNotAllowed(DomainError):
    code = "STATE_NOT_ALLOWED"
    http_status = 409


class CatalogUpdated(DomainError):
    """公共资料在本预览之后发生变化：必须重新核算，不能沿用旧结论。"""

    code = "CATALOG_UPDATED"
    http_status = 409


class IdempotencyConflict(DomainError):
    """同一请求标识换了载荷：拒绝，不返回原结果。"""

    code = "IDEMPOTENCY_CONFLICT"
    http_status = 409


class PreviewInvalid(DomainError):
    code = "PREVIEW_INVALID"
    http_status = 409


class StorageBusy(DomainError):
    """SQLite 写入锁冲突：本次写入未生效，返回结构化忙碌而不是未捕获 500。

    不做盲目重试，避免用重试覆盖别处已经写入的新事实。
    """

    code = "STORAGE_BUSY"
    http_status = 409


class NotFoundOrForbidden(DomainError):
    """对象不存在或不属于当前用户：统一按 404 返回，不泄漏他人内容。"""

    code = "NOT_FOUND"
    http_status = 404


def domain_error(code: str, message: str, http_status: int, **detail: object) -> DomainError:
    """构造一个带指定码与状态码的领域异常。

    用于「重现已结束请求的原结果」：原请求当初是 400 的输入错误，重投时必须还是同样的
    400 与同样的原因，而不是换一个状态码把原结论说成别的东西。
    """

    exc = DomainError(message, **detail)
    exc.code = str(code or "DOMAIN_ERROR")
    exc.http_status = int(http_status or 400)
    return exc
