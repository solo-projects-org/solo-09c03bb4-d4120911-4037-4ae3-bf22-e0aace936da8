"""Pydantic 请求/响应模型。"""
from typing import Any, Dict, List, Literal, Optional

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator

Direction = Literal["SEND", "RECV"]


class DocIn(BaseModel):
    handover_no: str = Field(..., min_length=1, description="交接号")
    direction: Direction = Field(..., description="收发方向：SEND=发 / RECV=收")
    piece_count: int = Field(..., gt=0, description="件数（正整数）")


class BatchSubmitRequest(BaseModel):
    batch_no: str = Field(..., min_length=1, description="暂存批号")
    shift_no: str = Field(..., min_length=1, description="班次号")
    documents: List[DocIn] = Field(..., min_length=1, description="整批交接单（每批整批入仓）")


class CheckRequest(BaseModel):
    root_batch_no: str = Field(..., min_length=1, description="起始暂存批号，按对侧关系向外求最小批次组")


class ConfirmRequest(BaseModel):
    check_no: str = Field(..., min_length=1, description="核对单号（已核对的批次版本）")
    idempotency_key: str = Field(..., min_length=1, description="幂等键：重传同一请求返回原入仓结果")


# ----------------------------------------------------------- 撤回

class WithdrawMappingIn(BaseModel):
    """单个来源批 -> 恢复目标批的映射。

    兼容常见别名字段名：source_batch/source/from_batch_no、
    target_batch/to_batch_no/new_batch_no、shift/shift_no 等。
    """

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    source_batch_no: str = Field(
        ..., min_length=1,
        validation_alias=AliasChoices(
            "source_batch_no", "source_batch", "source", "from_batch_no",
            "from_batch", "origin_batch_no", "batch_no",
        ),
        description="入仓时的来源批号（entry_docs.source_batch）",
    )
    target_batch_no: str = Field(
        ..., min_length=1,
        validation_alias=AliasChoices(
            "target_batch_no", "target_batch", "target", "to_batch_no",
            "to_batch", "new_batch_no", "destination_batch_no", "dest_batch_no",
        ),
        description="恢复后暂存批的目标批号（可沿用空闲的原批号）",
    )
    shift_no: str = Field(
        ..., min_length=1,
        validation_alias=AliasChoices(
            "shift_no", "shift", "target_shift_no", "new_shift_no", "target_shift",
        ),
        description="恢复批所属班次",
    )


def _split_inline_spec(spec: str) -> Dict[str, str]:
    """支持 {"B1": "NEW-B1:S3"} 这类简写：目标批号[:|]班次。"""
    for sep in (":", "|"):
        if sep in spec:
            target, shift = spec.split(sep, 1)
            return {"target_batch_no": target.strip(), "shift_no": shift.strip()}
    return {"target_batch_no": spec.strip(), "shift_no": ""}


class WithdrawRequest(BaseModel):
    """按入仓号撤回整组。

    路径形式：POST /entries/{entry_ref}/withdraw，entry_ref 可为入仓号 ENT-...
    或数字 entry_id；也可 POST /entries/withdraw 在 body 中给 entry_ref/entry_no/entry_id。

    mappings 支持对象数组（标准形式），也支持 {来源批: {目标批, 班次}} 的字典形式。
    """

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    entry_ref: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("entry_ref", "entry_no", "entry_id", "entry", "入仓号"),
    )
    mappings: List[WithdrawMappingIn] = Field(
        default_factory=list,
        validation_alias=AliasChoices(
            "mappings", "mapping", "items", "source_batches",
            "batch_mappings", "withdraw_mappings", "withdraw_map",
        ),
        description="每个来源批一条目标批号+班次映射；须与入仓来源批一一对应",
    )

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data

        normalized: Dict[str, Any] = dict(data)

        # 入口标识统一成字符串（entry_id 可能是数字）
        ref = data.get("entry_ref") or data.get("entry_no") or data.get("entry_id") or data.get("entry")
        if ref is not None:
            normalized["entry_ref"] = str(ref)

        raw_items = None
        for key in (
            "mappings", "mapping", "items", "source_batches",
            "batch_mappings", "withdraw_mappings", "withdraw_map",
            "batch_mapping", "source_batch_mapping",
        ):
            if key in data:
                raw_items = data[key]
                break

        items: List[Any] = []
        if isinstance(raw_items, list):
            items = list(raw_items)
        elif isinstance(raw_items, dict):
            for source, spec in raw_items.items():
                if isinstance(spec, dict):
                    items.append({"source_batch_no": str(source), **spec})
                elif isinstance(spec, str):
                    inline = _split_inline_spec(spec)
                    items.append({"source_batch_no": str(source), **inline})

        normalized["mappings"] = items
        return normalized
