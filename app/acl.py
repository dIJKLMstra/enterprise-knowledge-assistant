"""文档 ACL：标签的解析、规范化与可见性判定。

三个设计约束，都是为了让「漏配权限」只会导致看不见、而不是看太多：

1. **fail-closed**：`acl_tags` 为空数组表示无人可见。没有默认放行。
2. **身份默认最小**：调用方不声明身份时，只拥有 `public` 一个标签。
3. **ACL 不进向量签名**：权限变更不改变向量，不该触发重嵌（见 ingest 的 `acl` 状态）。

frontmatter 刻意只支持平铺的 `key: value`，不引入 YAML 依赖：
文档里要写的就是一行组名，上完整的 YAML 解析器只会多一个依赖和一堆边界情况。
"""

from __future__ import annotations

PUBLIC_TAG = "public"

# 所有人默认持有的标签。只有显式声明才可能拿到更多。
DEFAULT_PRINCIPAL_TAGS: tuple[str, ...] = (PUBLIC_TAG,)

# 入库时没有 frontmatter 且未给 --acl 的默认值。
DEFAULT_DOCUMENT_TAGS: tuple[str, ...] = (PUBLIC_TAG,)

_FRONTMATTER_DELIM = "---"


def normalize_tags(raw: str | list[str] | tuple[str, ...] | None) -> tuple[str, ...]:
    """规范化标签：小写、去空白、丢空值、去重保持首次出现顺序。

    `None` 与空串都返回空元组 —— 空元组在检索时等于「谁都看不见」，
    这正是我们想要的下限行为，所以不做「空就当成 public」的兜底。
    """
    if raw is None:
        return ()
    if isinstance(raw, str):
        parts: list[str] = raw.replace("，", ",").split(",")
    else:
        parts = list(raw)

    seen: set[str] = set()
    result: list[str] = []
    for part in parts:
        tag = str(part).strip().lower()
        if not tag or tag in seen:
            continue
        seen.add(tag)
        result.append(tag)
    return tuple(result)


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """把文件头部的 `---` 块解析成 (meta, body)。

    不是 frontmatter（文件不以 --- 开头、或没有闭合）时返回 ({}, 原文)。
    body 已经剥离了 frontmatter —— 它不能进入 chunk，否则会污染向量与引用上下文。
    """
    if not text.startswith(_FRONTMATTER_DELIM):
        return {}, text

    lines = text.splitlines()
    if not lines or lines[0].strip() != _FRONTMATTER_DELIM:
        return {}, text

    for index in range(1, len(lines)):
        if lines[index].strip() == _FRONTMATTER_DELIM:
            meta: dict[str, str] = {}
            for line in lines[1:index]:
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                key, sep, value = stripped.partition(":")
                if not sep:
                    continue
                meta[key.strip().lower()] = value.strip()
            body = "\n".join(lines[index + 1 :])
            return meta, body.lstrip("\n")

    # 有开头没闭合：当作普通正文，不要静默吞掉文件后半部分
    return {}, text


def resolve_document_tags(
    meta: dict[str, str],
    *,
    default_tags: tuple[str, ...] = DEFAULT_DOCUMENT_TAGS,
) -> tuple[str, ...]:
    """决定一份文档的 acl_tags。

    优先级：frontmatter 的 `acl:` > 命令行默认值 > public。

    frontmatter 里写了 `acl:` 但值为空，会得到空元组（无人可见），
    而不是退回默认值 —— 显式写空应当被尊重，那是「暂时封存」的表达。
    """
    if "acl" in meta:
        return normalize_tags(meta["acl"])
    return normalize_tags(default_tags)


def parse_principal(raw: str | None) -> tuple[str, ...]:
    """解析查询方的身份标签。

    未指定时只给 public：调用方没声明身份，就不该白拿别人的权限。
    指定了但为空（例如 `--groups ""`）同样得到空元组，
    结果是连 public 文档都看不到 —— 与其猜测意图，不如让空输入空着。
    """
    if raw is None:
        return DEFAULT_PRINCIPAL_TAGS
    return normalize_tags(raw)


def is_visible(document_tags: tuple[str, ...] | list[str], principal_tags: tuple[str, ...]) -> bool:
    """数组重叠判定，与 SQL 里的 `acl_tags && %s::text[]` 保持一致。

    这是给测试与本地逻辑用的；真实过滤发生在 SQL 里，
    因为过滤必须在 LIMIT 之前，否则 top-k 语义会被破坏。
    """
    if not document_tags or not principal_tags:
        return False
    return bool(set(document_tags) & set(principal_tags))
