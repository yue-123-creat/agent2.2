"""Reserved tool slots — schemas registered, execution not wired yet.

占位符策略：名字 + 描述 + JSON Schema 先入表，status="reserved"。
dispatch 返回 tool_reserved:*，且默认不出现在 LLM 投影里。
后续接线上时把 status 改 "ready" 并补 handler 即可，无需改注册表结构。
"""

from __future__ import annotations

from app.tools.registry import reserve

# --- 检索类 ---------------------------------------------------------------

reserve(
    name="search_travel_rag",
    description=(
        "旅行知识库向量检索（Qdrant travel collection）。"
        "按 query 召回景点/攻略片段；可选 city、spot_name、guide_chunk_ids 锚定。"
        "当前为预留槽位，Pipeline 尚未挂载到 LLM。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "检索问句"},
            "city": {"type": "string"},
            "spot_name": {"type": "string"},
            "guide_chunk_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": "可选锚定 chunk_id 列表",
            },
        },
        "required": ["query"],
    },
    tags=("retrieval", "rag", "travel"),
)

reserve(
    name="search_aviation_rag",
    description=(
        "机场知识库向量检索（Qdrant aviation collection）。"
        "按 query 召回航站服务片段；可选 airport_code、guide_chunk_ids。"
        "当前为预留槽位，Pipeline 尚未挂载到 LLM。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "检索问句"},
            "airport_code": {"type": "string", "description": "IATA 三字码"},
            "guide_chunk_ids": {
                "type": "array",
                "items": {"type": "string"},
            },
        },
        "required": ["query"],
    },
    tags=("retrieval", "rag", "aviation"),
)

reserve(
    name="search_attractions",
    description=(
        "景点结构化知识库检索（Postgres attractions）。"
        "按自然语言召回景点名片；非向量 RAG。"
        "当前为预留槽位，Pipeline 仍直调 knowledge.search_attractions。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "limit": {"type": "integer", "description": "默认 5"},
            "source": {"type": "string", "description": "如 enriched"},
        },
        "required": ["query"],
    },
    tags=("retrieval", "kb", "travel"),
)

# --- 外部类占位（后续接入） -------------------------------------------------

reserve(
    name="search_flights",
    description=(
        "航班动态查询（占位）。"
        "按航班号或航段查计划/状态；返回预计起降与延误状态。"
        "当前为预留槽位，尚未接入数据源。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "flight_no": {"type": "string", "description": "航班号，如 MU5100"},
            "airport_code": {"type": "string", "description": "出发或到达 IATA 码"},
            "date": {"type": "string", "description": "日期 YYYY-MM-DD"},
        },
        "required": ["flight_no"],
    },
    tags=("external", "aviation", "flight"),
)

reserve(
    name="get_real_time_flight_status",
    description=(
        "实时航班状态（占位）。"
        "返回航班当前状态：值机/登机/起飞/延误/取消。"
        "当前为预留槽位，尚未接入数据源。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "flight_no": {"type": "string"},
            "airport_code": {"type": "string"},
        },
        "required": ["flight_no"],
    },
    tags=("external", "aviation", "flight", "realtime"),
)

reserve(
    name="search_train_tickets",
    description=(
        "高铁/城际车次与余票（占位）。"
        "按出发地/目的地/日期查车次；跨城衔接用。"
        "当前为预留槽位，尚未接入数据源。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "from_place": {"type": "string", "description": "出发地城市"},
            "to_place": {"type": "string", "description": "目的地城市"},
            "date": {"type": "string", "description": "日期 YYYY-MM-DD"},
        },
        "required": ["from_place", "to_place"],
    },
    tags=("external", "travel", "transport"),
)

reserve(
    name="search_hotels",
    description=(
        "酒店/住宿检索（占位）。"
        "按区域、价位、入住日期查候选住宿；返回名称与大致位置（无坐标）。"
        "当前为预留槽位，尚未接入数据源。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "city": {"type": "string"},
            "area": {"type": "string", "description": "商圈/景区周边"},
            "price_level": {"type": "string", "description": "cheap|mid|high"},
            "checkin_date": {"type": "string"},
        },
        "required": ["city"],
    },
    tags=("external", "travel", "accommodation"),
)

reserve(
    name="get_ticket_price",
    description=(
        "票务/预约价格查询（占位）。"
        "按景点 id 查成人票价格、是否免费、预约要求。"
        "当前为预留槽位；票价以现场或知识库为准。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "spot_id": {"type": "string"},
            "spot_name": {"type": "string"},
        },
        "required": [],
    },
    tags=("external", "travel", "ticket"),
)

# --- 系统类 ---------------------------------------------------------------

reserve(
    name="list_user_preferences",
    description=(
        "读取用户长期偏好（占位）。"
        "返回用户画像：偏好主题、忌口、节奏、无障碍需求等；用于个性化回答。"
        "当前为预留槽位，STM/LTM 尚未暴露为工具。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "uid": {"type": "string", "description": "缺省用当前会话用户"},
        },
        "required": [],
    },
    tags=("system", "memory"),
)

reserve(
    name="record_user_feedback",
    description=(
        "记录用户对答案的反馈（占位）。"
        "用于下一轮修正答案偏好；需用户明确同意才调用。"
        "当前为预留槽位，尚未接入写入。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "feedback": {"type": "string", "description": "用户原话反馈"},
            "target": {"type": "string", "description": "针对哪一段答案"},
        },
        "required": ["feedback"],
    },
    tags=("system", "memory"),
)
