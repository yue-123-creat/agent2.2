from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


RouteName = Literal["travel", "aviation", "chat", "mixed"]


class Entity(BaseModel):
    type: str
    code: str | None = None
    name: str


class Constraint(BaseModel):
    kind: Literal["time", "location", "policy"]
    key: str
    value: str


class Source(BaseModel):
    chunk_id: str | None = None
    source_url: str | None = None
    effective_at: str | None = None


class SubgraphResult(BaseModel):
    answer: str = ""
    entities: list[Entity] = Field(default_factory=list)
    constraints: list[Constraint] = Field(default_factory=list)
    sources: list[Source] = Field(default_factory=list)
    confidence: float = 0.5
    domain_flags: list[str] = Field(default_factory=list)
    # 旅游支线等：结构化图片，前端/小程序直接渲染，勿当链接正文
    images: list[dict[str, Any]] = Field(default_factory=list)
    # 航班列表的**结构化数据**（航班检索命中时才有）。
    # 正文里是卡片形态（窄屏可读），前端若要渲染成真表格/可点列表，
    # 直接用这个字段，别去解析正文。
    flight_table: dict[str, Any] | None = None
    # 写回 STM slots（如 photos_shown）；编排 finalize 合并
    slots_patch: dict[str, Any] = Field(default_factory=dict)
    # ⑤ 输出契约：正文所做的**承诺档位**。
    #   None = 不做档位承诺（追问缺槽位、取数失败、边界话术、未入库安抚）
    #          → ⑤ 收口器不得追加任何标注
    #   T1_static_official / T2_realtime / T3_derived / T4_mixed
    #          = 做了该档位的承诺 → 收口器按档位校验并补出处标注
    #
    # 注意：与 domain_flags 里的 `commit_tier:` tag **不是一回事**。
    # 那个 tag 记录的是**任务单**的档位（观测用，追问场景也会带 T3 tag）；
    # 本字段记录的是**正文**的承诺档位（契约用）。
    # 两者混用会让收口器给「还没做推演」的追问正文误加「计算依据」。
    commit_tier: str | None = None


class MemoryItem(BaseModel):
    type: str
    key: str
    value: str
    confidence: float = 0.0


class ChatRequest(BaseModel):
    session_id: str | None = None
    # mock：可与 Authorization Bearer 二选一；trusted：身份以网关头为准，此字段可省略
    user_token: str | None = None
    message: str


class UsageOut(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    est_tokens: int = 0
    actual_tokens: int = 0


class ChatResponse(BaseModel):
    session_id: str
    answer: str
    route: str | None = None
    usage: UsageOut
    validation_pass: bool = True
    llm_calls: int = 0
    abnormal_tags: list[str] = Field(default_factory=list)
    request_id: str
    reserve_id: str | None = None
    images: list[dict[str, Any]] = Field(default_factory=list)
    # 航班列表的**结构化数据**（航班检索命中时才有）。
    # 正文是卡片形态（窄屏可读）；前端要渲染真表格/可点列表就用这个字段，
    # 别去解析正文。
    flight_table: dict[str, Any] | None = None
    # 方向（attribute/recommend/itinerary）与锚点（airport/spot/city/none）：
    # 供客户端与观测区分「为什么这句归这条支线」。
    direction: str | None = None
    anchor: dict[str, Any] | None = None


class SessionCreateRequest(BaseModel):
    # mock：可与 Authorization Bearer 二选一；trusted：身份以网关头为准，此字段可省略
    user_token: str | None = None


class TravelQueryRequest(BaseModel):
    """旅游支线直连接口：不走完整 chat 编排，便于对比旧/新知识库。"""

    query: str = Field(..., min_length=1, description="景点/城市相关问题")
    limit: int = Field(default=6, ge=1, le=20)


class TravelQueryResponse(BaseModel):
    knowledge_source: Literal["legacy", "enriched"]
    answer: str
    hits: list[dict[str, Any]] = Field(default_factory=list)
    images: list[dict[str, str]] = Field(
        default_factory=list,
        description="命中景点已有照片（cover/gallery URL），便于前端直接展示",
    )
    confidence: float = 0.0
    domain_flags: list[str] = Field(default_factory=list)


class AirportServiceQueryRequest(BaseModel):
    """机场服务直连接口：按 airport_code + category 查表；可选 query 用于向量锚定排序。"""

    airport_code: str = Field(..., min_length=3, max_length=4, description="IATA，如 LJG")
    category: str = Field(
        ...,
        min_length=1,
        description="transport|navigation|checkin|facility|lounge|emergency|policy",
    )
    query: str = Field(
        default="",
        description="用户原问或关键词；details 不足时用于 guide_chunk_ids 锚定检索",
    )


class AirportServiceQueryResponse(BaseModel):
    ok: bool
    airport_code: str | None = None
    category: str | None = None
    service_count: int = 0
    markdown: str = ""
    guide_chunk_ids: list[str] = Field(default_factory=list)
    rag_mode: str | None = None
    rag_hit_count: int = 0
    error: str | None = None


class ApiError(BaseModel):
    code: str
    message: str
    detail: dict[str, Any] = Field(default_factory=dict)


class VariflightCallRequest(BaseModel):
    """飞常准 MCP 工具直调（研发用）：按注册表工具名 + 参数调用。

    tool 取本地注册表名（variflight_*）；也接受远端 MCP 名（camelCase）自动映射。
    """

    tool: str = Field(..., min_length=1, description="variflight_* 本地名或远端 camelCase 名")
    args: dict[str, Any] = Field(default_factory=dict, description="工具入参（按远端 inputSchema）")


class VariflightCallResponse(BaseModel):
    ok: bool
    tool: str
    remote_tool: str | None = None
    error: str | None = None
    text: str | None = None
    data: Any | None = None
    cached: bool = False
    degraded: bool = False
    latency_ms: float = 0.0


class VariflightProbeRequest(BaseModel):
    """字段边界批量探测：一次跑一组用例，返回每个用例的 ok/error/载荷。"""

    cases: list[VariflightCallRequest] = Field(default_factory=list, max_length=40)
    include_reserved: bool = Field(default=False, description="是否包含预留槽位（应报 tool_reserved）")
