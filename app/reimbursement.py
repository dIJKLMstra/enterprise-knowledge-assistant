"""ToolRunner tools for the supported domestic reimbursement policy."""

from __future__ import annotations

import hashlib
from types import MappingProxyType
from typing import Annotated, Literal

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

from .tools import ACL_FILTER_LAYER, InvalidToolArgs, PermissionDenied, ToolRunner

POLICY_PATH = "data/samples/expense-policy.md"
# The reviewed text behind the rate table. A new policy must be reviewed before use.
POLICY_HASH = "2f198d6dc1034d6054baf9ac76fe33f89b2e181b826297ab500d7273694397cd"
HOTEL_CAP = {"first_tier": 60_000, "new_first_tier": 45_000, "other": 35_000}
Money = Annotated[int, Field(strict=True, ge=0, le=10_000_000)]
Amounts = Annotated[list[Money], Field(max_length=31)]


class TripDetails(BaseModel):
    model_config = ConfigDict(extra="forbid")

    destination: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)] | None = None
    city_tier: Literal["first_tier", "new_first_tier", "other"] | None = None
    days: Annotated[int, Field(strict=True, ge=1, le=31)] | None = None
    same_day_minutes: Annotated[int, Field(strict=True, ge=1, le=1440)] | None = None
    hotel_nightly_cents: Amounts | None = None
    local_daily_cents: Amounts | None = None
    meals_provided: Annotated[bool, Field(strict=True)] | None = None

    @model_validator(mode="after")
    def validate_trip(self) -> TripDetails:
        if self.days is None:
            return self
        if self.days > 1 and self.same_day_minutes is not None:
            raise ValueError("多日行程无需填写当天往返时长")
        if self.hotel_nightly_cents is not None and len(self.hotel_nightly_cents) > self.days - 1:
            raise ValueError("住宿晚数不能超过出差天数减一")
        if self.local_daily_cents is not None and len(self.local_daily_cents) != self.days:
            raise ValueError("请按天填写市内交通金额，无费用填 0")
        return self

    def missing(self) -> list[str]:
        fields = ["destination", "city_tier", "days", "hotel_nightly_cents",
                  "local_daily_cents", "meals_provided"]
        if self.days == 1:
            fields.append("same_day_minutes")
        return [field for field in fields if getattr(self, field) is None]


QUESTIONS = {
    "destination": "本次中国大陆境内出差的目的地是哪里？",
    "city_tier": "目的地是一线、新一线还是其他城市？",
    "days": "行程跨几个自然日？",
    "same_day_minutes": "当天往返的出差时长是多少分钟？",
    "hotel_nightly_cents": "每晚住宿花了多少分？无住宿请填空列表。",
    "local_daily_cents": "每天的市内交通花了多少分？无费用的当天填 0。",
    "meals_provided": "主办方是否统一安排了全程用餐？",
}


def calculate_budget(details: TripDetails) -> dict:
    if details.missing():
        raise ValueError("计算预算所需的行程信息不完整")
    hotel_cap = HOTEL_CAP[details.city_tier]
    meal_rate = 12_000 if details.city_tier == "first_tier" else 9_000
    if details.meals_provided or (details.days == 1 and details.same_day_minutes < 360):
        meal_rate = 0
    lodging = [min(amount, hotel_cap) for amount in details.hotel_nightly_cents]
    local = [min(amount, 15_000) for amount in details.local_daily_cents]
    meals = details.days * meal_rate
    return {
        "currency": "CNY",
        "lodging_by_night_cents": lodging,
        "lodging_cap_per_night_cents": hotel_cap,
        "local_by_day_cents": local,
        "local_cap_per_day_cents": 15_000,
        "meal_rate_per_day_cents": meal_rate,
        "meal_total_cents": meals,
        "total_cents": sum(lodging) + sum(local) + meals,
        "lodging_excess_cents": sum(details.hotel_nightly_cents) - sum(lodging),
        "local_excess_cents": sum(details.local_daily_cents) - sum(local),
    }


def visible_policy(conn, tags, *, lock: bool = False) -> tuple | None:
    sql = """
        SELECT id, content_hash FROM documents
        WHERE source_path = %s AND acl_tags && %s::text[]
    """
    if lock:
        sql += " FOR SHARE"
    return conn.execute(sql, (POLICY_PATH, list(tags))).fetchone()


def submit_simulated(conn, task_id, draft) -> dict:
    conn.execute(
        """INSERT INTO reimbursement_submissions (task_id, draft)
           VALUES (%s, %s) ON CONFLICT (task_id) DO NOTHING""",
        (task_id, Jsonb(draft)),
    )
    saved, created_at = conn.execute(
        "SELECT draft, created_at FROM reimbursement_submissions WHERE task_id = %s",
        (task_id,),
    ).fetchone()
    if saved != draft:
        raise RuntimeError("幂等键已绑定另一份草稿")
    return {"submission_id": str(task_id), "simulated": True, "submitted_at": created_at.isoformat()}


class ReimbursementTools(ToolRunner):
    specs = MappingProxyType({
        "apply_details": MappingProxyType({
            "required": frozenset({"details"}), "optional": frozenset(),
        }),
        **{
            name: MappingProxyType({"required": frozenset(), "optional": frozenset()})
            for name in ("read_policy", "ask_details", "calculate_budget", "draft_reimbursement", "submit")
        },
    })

    def __init__(self, ctx, task_id, state, *, max_calls):
        super().__init__(ctx, max_calls=max_calls)
        self.task_id = task_id
        self.state = state

    def _dispatch(self, tool, args, record):
        if tool == "read_policy":
            with self.ctx.conn.cursor(row_factory=dict_row) as cur:
                rows = cur.execute(
                    """SELECT d.id AS document_id, d.content_hash, c.id AS chunk_id,
                              c.chunk_index, c.content
                       FROM documents d JOIN chunks c ON c.document_id = d.id
                       WHERE d.source_path = %s AND d.content_hash = %s
                         AND d.acl_tags && %s::text[]
                       ORDER BY c.chunk_index""",
                    (POLICY_PATH, POLICY_HASH, list(self.ctx.principal_tags)),
                ).fetchall()
            if not rows:
                record("denied", "当前没有可用的授权政策版本")
                raise PermissionDenied("当前没有可用的授权政策版本")
            value = {
                "source": POLICY_PATH, "document_id": rows[0]["document_id"],
                "content_hash": POLICY_HASH, "acl_filter": ACL_FILTER_LAYER,
                "chunks": [
                    {"chunk_id": row["chunk_id"], "chunk_index": row["chunk_index"],
                     "sha256": hashlib.sha256(row["content"].encode()).hexdigest()}
                    for row in rows
                ],
            }
            return value, {}, {"source": POLICY_PATH, "chunk_count": len(rows)}

        details = TripDetails.model_validate(self.state["details"])
        if tool == "apply_details":
            try:
                patch = TripDetails.model_validate(args["details"]).model_dump(exclude_none=True)
                if not patch or not patch.keys() <= set(details.missing()):
                    raise ValueError("只能填补缺失的字段")
                merged = TripDetails.model_validate(self.state["details"] | patch)
            except (ValidationError, ValueError) as exc:
                record("invalid_args", "候选行程信息不完整或格式不正确")
                raise InvalidToolArgs("候选行程信息不完整或格式不正确") from exc
            return merged.model_dump(exclude_none=True), {"details": patch}, {"fields": list(patch)}
        if tool == "ask_details":
            questions = {field: QUESTIONS[field] for field in details.missing()}
            return questions, {}, {"missing": list(questions)}
        if tool == "calculate_budget":
            value = calculate_budget(details)
            return value, {}, {"policy_sections": ["二", "三", "六", "十一"]}
        if tool == "draft_reimbursement":
            draft = {
                "trip": details.model_dump(exclude_none=True),
                "budget": self.state["budget"],
                "review_notes": [
                    "按中国大陆单目的地常规差旅估算住宿、餐补和市内交通。",
                    "请核对行前审批、提交时限、票据及单笔超过 5000 元的双签要求。",
                    "长途交通、杂费、特批、部分天数统一供餐等情况需另行核对。",
                ],
            }
            return draft, {}, {"policy_sections": ["一", "四", "九"]}
        if tool == "submit" and self.state.get("approved_revision") is not None:
            value = submit_simulated(self.ctx.conn, self.task_id, self.state["draft"])
            return value, {}, value

        record("denied", "提交需要人工确认")
        raise PermissionDenied("提交需要人工确认")
