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

# frontmatter 块的合理上限。超过它意味着这可能不是元数据，而是正文被误判。
_MAX_FRONTMATTER_LINES = 20


class FrontmatterError(ValueError):
    """frontmatter 歧义或未闭合。**不靠猜**：宁可让文件入库失败，也不静默解析。"""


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

    不是 frontmatter（文件不以 --- 开头）时返回 ({}, 原文)。
    body 已剥离 frontmatter —— 它不能进入 chunk，否则会污染向量与引用上下文。

    **以 `---` 开头就一定要能解释清楚**，否则抛 `FrontmatterError`：

    - 没有闭合的 `---`：作者可能写了 `acl: hr` 但漏了收尾，
      退回“当普通正文”会让他以为封存的文档变成 public
    - 块内有既不是空行、不是 `#` 注释、也不是 `key: value` 的行：
      说明这不是元数据，而是正文（典型：开头用 `---` 当水平线）
    - 块超过 20 行：同上
    - 首行（忽略前导空行）以 3 个以上 `-` 开头但不是恰好 3 个：`----` 是笔误还是
      分隔线？不猜。

    这四种都是「靠猜才能继续」的情况。猜错的方向是公开，所以选择不猜。

    容忍的前导噪声：BOM、前导空行、行内前导空白。这三种都不携带语义，
    跳过它们不会让任何文档“变成”公开或私有。
    """
    # BOM：ingest 用 utf-8-sig 已剥过，但直接调用本函数的地方不一定。
    if text.startswith("\ufeff"):
        text = text[1:]

    lines = text.splitlines()
    if not lines:
        return {}, text

    # 跳过前导空行与行首空白：它们不携带语义。
    # 这里不能只看 lines[0] —— 首行是空行时，`---\nacl: hr\n---` 会被当成
    # 无 frontmatter → 默认 public，而 acl: 那一行会跟着进 chunk。
    start = 0
    while start < len(lines) and not lines[start].strip():
        start += 1
    if start >= len(lines):
        return {}, text

    # BOM 可能出现在前导空行之后（例如编辑器在首行留了空行），
    # 所以不能只在 text[0] 剥一次。
    first = lines[start].lstrip("\ufeff").strip()
    if not first.startswith("-"):
        return {}, text  # 确实没有 frontmatter
    if first != _FRONTMATTER_DELIM:
        # `----` 是多打了，`--` 是少打了一个 —— 两者都是同一个判断：
        # 「看起来想写 frontmatter，但不是恰好三个连字符」。不猜。
        raise FrontmatterError(
            f"文档以 {first!r} 开头，不是恰好三个连字符。"
            "如果这是 frontmatter，请改成 `---`；如果这是 Markdown 分隔线，"
            "请删掉它或改用其他写法。"
        )

    for index in range(start + 1, len(lines)):
        if lines[index].strip() != _FRONTMATTER_DELIM:
            continue

        block = lines[start + 1 : index]
        if len(block) > _MAX_FRONTMATTER_LINES:
            raise FrontmatterError(
                f"frontmatter 块有 {len(block)} 行，超过 {_MAX_FRONTMATTER_LINES} 行上限，"
                "很可能不是元数据而是正文。"
            )

        meta: dict[str, str] = {}
        for number, line in enumerate(block, start=start + 2):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            key, sep, value = stripped.partition(":")
            if not sep:
                raise FrontmatterError(
                    f"frontmatter 第 {number} 行不是 key: value：{stripped!r}。"
                    "如果这一行是正文（例如开头用 --- 当水平线），请删掉开头的 ---；"
                    "如果是元数据，请补上冒号。"
                )
            meta[key.strip().lower()] = value.strip()
        body = "\n".join(lines[index + 1 :])
        return meta, body.lstrip("\n")

    # 有开头没闭合：作者写了 acl: 却没关上，退回“当正文”会让它静默变成公开。
    raise FrontmatterError(
        "以 --- 开头但没有闭合的 ---。若这些是元数据（例如 acl: hr），"
        "请补一行 --- 结尾；若 --- 只是水平线，请删掉它。"
    )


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
