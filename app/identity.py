"""服务端身份解析：把请求里的凭据换成 `principal_tags`。

**这是一次方向性的改变**。CLI 的 `--groups` 是调用方自报身份 —— 在本机跑自己的脚本时
可以接受，但做成 HTTP 服务后，自报身份等于没有权限：任何人带上 `--groups public,finance`
就能看到财务制度。

所以这一层只有一条规则：

    身份**只能**从凭据推导，绝不从请求体的任何字段读。

这条规则不是靠"代码里记得别读"来保证的，靠三件事把它变成机制：

1. 凭据从 `Authorization: Bearer <token>` 取，`resolve()` 的签名里没有任何业务参数，
   调用方拿不到"顺便传个 groups"的位置。
2. 请求体模型用了 `extra="forbid"`（见 `app/service.py`），请求里多一个 `groups`
   字段会在 Pydantic 层直接 422，连进入业务逻辑的机会都没有。
3. 测试 `test_groups_in_body_is_rejected` 断言这一点。

与 `app/tools.py` 的 `ToolContext.principal_tags` 是同一条不变量的两端：
工具层保证「模型塞参数提不了权」，这一层保证「调用方塞字段也提不了权」。

## 演示级的取舍（必须知道）

凭据是环境变量里的静态 token，明文比对：
`EKA_PRINCIPALS="tok-demo=public,hr;tok-finance=finance"`。

这**不是**生产做法：

- token 明文存在环境变量里，`docker inspect` 能看到；
- 没有过期、没有轮换、没有审计日志；
- 没有签名，比对失败不区分「token 错」和「token 过期」。

生产环境应换成 OIDC / SSO 签发的 JWT（验证签名与 `exp`），或接公司内部身份网关。
`resolve()` 是唯一需要替换的函数，其余代码不用动 —— 这是把它单独放在一个模块里的原因。
"""

from __future__ import annotations

import hashlib
import hmac
import os
from dataclasses import dataclass

from .acl import normalize_tags

PRINCIPALS_ENV = "EKA_PRINCIPALS"


class IdentityError(RuntimeError):
    """凭据缺失或无效。调用方应据此返回 401。"""


@dataclass(frozen=True)
class Principal:
    """一次请求的固定身份。任务归属使用凭据指纹，名称用于日志。"""

    name: str
    tags: tuple[str, ...]
    credential_id: str = ""
    can_debug: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "tags", normalize_tags(self.tags))


def parse_principals_env(raw: str | None, *, debug_tokens: str = "") -> dict[str, Principal]:
    """解析 `token=tag1,tag2;token2=tag3`。

    故意不支持「token 里含 `=` 或 `;`」：演示配置写错时应该立刻报错，
    而不是让一个畸形 token 静默变成某个身份。
    """
    if not raw:
        return {}
    debuggers = {item.strip() for item in debug_tokens.split(";") if item.strip()}
    table: dict[str, Principal] = {}
    for entry in raw.split(";"):
        entry = entry.strip()
        if not entry:
            continue
        if "=" not in entry:
            raise IdentityError(
                f"{PRINCIPALS_ENV} 条目 {entry!r} 缺少 '='，格式应为 token=tag1,tag2"
            )
        token, _, tags = entry.partition("=")
        token = token.strip()
        if not token:
            raise IdentityError(f"{PRINCIPALS_ENV} 条目 {entry!r} 的 token 为空")
        if not token.isascii():
            raise IdentityError("凭据必须使用 ASCII 字符")
        if token in table:
            raise IdentityError(f"{PRINCIPALS_ENV} 里 token {token!r} 重复定义")
        table[token] = Principal(
            name=f"token:{token[:4]}…",
            tags=normalize_tags(tags),
            credential_id=hashlib.sha256(token.encode()).hexdigest(),
            can_debug=token in debuggers,
        )
    return table


def load_table() -> dict[str, Principal]:
    """从环境变量读凭据表。空表意味着服务拒绝对外提供问答（fail-closed）。"""
    return parse_principals_env(os.getenv(PRINCIPALS_ENV), debug_tokens=os.getenv("EKA_DEBUG_TOKENS", ""))


def resolve(authorization: str | None, table: dict[str, Principal] | None = None) -> Principal:
    """从 `Authorization` 头解析身份。任何不合规都抛 `IdentityError`。

    用 `hmac.compare_digest` 逐条比对而不是字典查找：字典查找在 Python 里对
    `str` 是哈希查找，理论上存在时序差异。演示级这点差异无所谓，但既然换了
    一行代码就能消掉，没有理由留个「理论上」。
    """
    table = load_table() if table is None else table

    if not authorization:
        raise IdentityError("缺少 Authorization 头")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise IdentityError("Authorization 头必须是 'Bearer <token>' 形式")

    candidate = token.strip()
    if not candidate.isascii():
        raise IdentityError("凭据无效")
    for known, principal in table.items():
        if hmac.compare_digest(known, candidate):
            return principal
    raise IdentityError("凭据无效")
