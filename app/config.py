from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # utf-8-sig：兼容 Windows 编辑器写入的 BOM。若用纯 utf-8，BOM 会被并入
    # 第一个键名（\ufeffDASHSCOPE_API_KEY），导致 API KEY 静默读不到、上线后 LLM 全线 401。
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8-sig", extra="ignore")

    app_host: str = "0.0.0.0"
    app_port: int = 8089
    log_level: str = "INFO"
    # 应用时区（统一时钟的基准，见 app/clock.py）。
    # ⚠️ 所有面向用户的「今天」与配额日界都按此时区算 —— 改这里等于改全站日界。
    app_timezone: str = "Asia/Shanghai"

    dashscope_api_key: str = ""
    qwen_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    # 主答默认（travel/aviation/chat 收尾）
    qwen_chat_model: str = "qwen-plus"
    # 路由 / 槽位 Ingest / STM 摘要：flash（勿再用 turbo）
    qwen_ingest_model: str = "qwen-flash"
    # 核心推理节点（与主答同档；可单独覆盖）
    qwen_reason_model: str = "qwen-plus"
    # 困难样本二次处理 / 答前自检兜底
    qwen_hard_model: str = "qwen-max"
    # 出口 token 上限（严格）
    qwen_ingest_max_tokens: int = 512
    qwen_chat_max_tokens: int = 1000
    qwen_travel_reply_max_tokens: int = 640
    qwen_travel_guide_max_tokens: int = 1100
    qwen_aviation_max_tokens: int = 560
    qwen_summary_max_tokens: int = 256
    # 推理加强开关（Ingest 固定 flash，不再因 retry 升档）
    reason_upgrade_ingest_retry: bool = False
    # 难例主答升 qwen-max；答前自检走 hard 模型
    reason_upgrade_travel_hard: bool = True
    reason_upgrade_aviation_hard: bool = True
    reason_answer_verify: bool = True
    # Mixed：一次 merge compose（默认关：耗时长；开则走 plan/check/merge）
    mixed_merge_enabled: bool = False
    mixed_check_score_threshold: int = 8
    # 检索后 LLM 重排：DashScope rerank 失败时的兜底
    rag_llm_rerank_enabled: bool = True
    rag_llm_rerank_max_candidates: int = 20

    # 旅游并行检索 + should 计分（见 docs/travel-retrieval-filter.md）
    travel_retr_parallel_enabled: bool = True
    # 世界知识候选层：KB 不足 / 海外目的地时，千问提名 + 高德验证
    travel_world_discovery_enabled: bool = True
    travel_retr_total_timeout_ms: int = 800
    travel_retr_sql_timeout_ms: int = 300
    travel_retr_rag_timeout_ms: int = 600
    travel_should_miss_factor_1: float = 0.85
    travel_should_miss_factor_2: float = 0.70
    travel_should_miss_factor_3: float = 0.60
    travel_should_hit_bonus_per_tag: float = 0.10
    travel_should_hit_bonus_cap: float = 0.30

    redis_url: str = "redis://localhost:6379/0"
    # 仅本地兜底默认值；生产必须由 .env / 环境变量提供（compose 会强制校验 POSTGRES_PASSWORD）
    database_url: str = "postgresql://qa:qa123@localhost:5432/travel_qa"

    quota_daily_tokens: int = 200_000
    quota_monthly_tokens: int = 2_000_000
    quota_session_turns: int = 50
    quota_reserve_ttl_sec: int = 60
    quota_est_default: int = 1200

    route_confidence_threshold: float = 0.55
    # mock | trusted（wechat 待落地）。正式版禁止 mock，见 contracts/v0.1/auth.md
    auth_mode: str = "mock"
    # AUTH_MODE=trusted 时网关注入的可信 uid 头；Nginx 须剥离客户端伪造的同名头
    trusted_uid_header: str = "X-Trusted-Uid"
    admin_token: str = "dev-admin"

    # STM：滑动窗口 + 溢出摘要（轮 = user+assistant 一对；注入 LLM 默认最近 6 轮）
    stm_window_turns: int = 6
    stm_summary_max_chars: int = 1000
    stm_persist_max_turns: int = 16
    # agent2.2：难例可多 1 次（自检 / 重试升档），默认 4
    llm_budget_per_turn: int = 4
    # 单条支线（攻略/航班/闲聊）的墙钟上限；超时只降级该支线，不拖垮整轮（0 = 不限制）
    branch_timeout_sec: float = 120.0
    # travel 生成软截止：首 token 前最多等这么久；开始输出后按空闲超时判断（0 = 关闭）
    travel_soft_deadline_sec: float = 30.0
    # 流式输出中连续这么久没有新 token 才判定卡死并取消（持续出字则不掐）
    travel_stream_idle_sec: float = 10.0
    # 草稿润色是长文本二次生成：给它单独的短截止，超时就回退草稿（0 = 不限制）
    travel_polish_deadline_sec: float = 12.0
    # 千问 HTTP 超时：必须高于上面的软截止，否则底层先超时、看门狗没机会触发
    qwen_http_timeout_sec: float = 35.0
    # 已有行程草稿时：直接用草稿作答案，不再让模型整份重写（省一次 10~20s 长生成）
    travel_skip_rewrite_with_draft: bool = True
    # 跳过重写后做一次轻量润色；润色结果过不了完整性校验就回退草稿
    travel_polish_draft: bool = True
    travel_polish_max_tokens: int = 800
    # 润色走流式 + 进度看门狗：首 token 前最多等这么久，出字后按空闲超时；
    # 非流式调用没有进展信号，只能干等满 travel_polish_deadline_sec（实测每轮白等 12s）。
    travel_polish_first_token_sec: float = 3.0
    travel_polish_idle_sec: float = 4.0
    # 润色总墙钟上限（含持续出字的情况）：长文二次生成不该无限拖
    travel_polish_total_sec: float = 15.0

    data_dir: str = "data"
    # 旅游支线默认知识源：legacy=文件旧库；enriched=Postgres attraction_kb（正式路径）
    travel_knowledge_source: str = "legacy"

    # 高德 Web 服务（路径 / 距离 / POI）
    amap_api_key: str = ""
    amap_base_url: str = "https://restapi.amap.com"
    amap_distance_path: str = "/v3/distance"
    amap_direction_driving_path: str = "/v3/direction/driving"
    amap_direction_walking_path: str = "/v3/direction/walking"
    amap_direction_transit_path: str = "/v5/direction/transit/integrated"
    amap_direction_bicycling_path: str = "/v4/direction/bicycling"
    amap_place_text_path: str = "/v3/place/text"
    amap_place_around_path: str = "/v3/place/around"
    amap_inputtips_path: str = "/v3/assistant/inputtips"

    # 和风天气 QWeather（自定义 API Host + API KEY；日报路径 /weather/v1/daily/{lat}/{lon}）
    qweather_api_key: str = ""
    qweather_base_url: str = ""
    qweather_daily_path: str = "/weather/v1/daily"
    qweather_timeout_sec: float = 4.0
    qweather_cache_ttl_sec: int = 1800
    qweather_max_cities: int = 4

    # 飞常准 Variflight（aviation MCP）：X-API-Key 鉴权
    variflight_api_key: str = ""
    variflight_mcp_url: str = "https://ai.variflight.com/servers/aviation/mcp"
    # 飞常准 MCP **全局日限额**（所有会话共用，按调用次数）。
    # 飞常准按次计费，账户余额有限（用完返回 HTTP 403 Insufficient balance）。
    # ⚠️ 不限制单轮次数 —— 一轮里查 9 班航班是用户明确要求的。
    # 超出 → 工具直接返回额度用尽，**不调远端**（省下这次费用）。
    variflight_daily_max_calls: int = 200

    # --- 航班舒适度（flightHappinessIndex）调用限量 ---
    #
    # 背景：飞常准的 `flightHappinessIndex` 按**航班号 + 日期**查，一次一班。
    # 「明天上海飞成都下午的航班」这种问句可能返回 9 班 → 9 次计费调用。
    #
    # 限量口径（Redis 计数器，**按天**，不按轮）：
    #   - 每个会话每天最多查 `flight_comfort_max_per_day` 班
    #   - ⚠️ **不限制单轮次数** —— 一轮里可能返回 9 班，用户既然问了
    #     舒适度就该都查；卡在单轮上会出现「9 班里只查 3 班」这种
    #     半吊子结果（表格里一列「—」比整列没有更让人困惑）。
    #   - 超出日额度 → 列表里不给舒适度列（其余字段照常给）
    #
    # 为什么按天：飞常准按**调用次数计费**，一天的总账才有意义。
    # 「一轮」是内部概念，用户不会理解为什么换个问法就查不到了。
    flight_comfort_enabled: bool = True
    flight_comfort_max_per_day: int = 60
    # 每班舒适度结果的缓存时长（同一班当天重复问不重复计费）
    flight_comfort_cache_ttl_sec: int = 21600
    # 只在用户**明确提到舒适度相关词**时才查（避免无谓计费）。
    # ⚠️ 默认 false —— 舒适度是核心对比维度，用户看航班列表时一并给。
    # 改成 true 可退回「只在明说时查」。
    flight_comfort_only_when_asked: bool = False

    # P2 Qdrant（travel_rag / aviation_rag 分 Collection）
    qdrant_url: str = "http://127.0.0.1:6333"
    qdrant_api_key: str = ""
    qdrant_travel_collection: str = "travel_rag"
    qdrant_aviation_collection: str = "aviation_rag"
    qdrant_vector_size: int = 1024
    # 向量模型（≠ QWEN_CHAT_MODEL）；换模型/维度后需重建 Collection 并全量重灌
    qwen_embed_model: str = "text-embedding-v3"
    rag_top_k_anchored: int = 3
    rag_top_k_degraded: int = 5
    # 切块（改后需重跑 ingest / upsert）
    rag_chunk_size: int = 512
    rag_chunk_overlap: int = 64
    # 检索：候选池约 20 → rerank → 最终 top-k（agent2.2 默认开启）
    rag_bm25_top_k: int = 20
    rag_vector_top_k: int = 20
    rag_rrf_k: int = 60
    rag_rerank_top_n: int = 20
    rag_rerank_keep: int = 5
    rag_rerank_enabled: bool = True
    # 候选不足时跳过精排（锚点很少时可跳过）。
    # 结构化锚定后候选池天然收窄（该机场该分类的块数），多数场景 < 8 条；
    # 阈值调高可省掉一半以上的 rerank 网络往返（rerank 单次 270-670ms）。
    rag_rerank_min_candidates: int = 8
    # rerank 结果缓存（相同 query + 相同候选集 → 跳过网络往返）
    rag_rerank_cache_ttl_sec: int = 600
    # embedding 缓存（DashScope embed 单次 400-700ms，是检索链路最大固定开销）
    rag_embed_cache_enabled: bool = True
    rag_embed_cache_ttl_sec: int = 1800
    # DashScope text-rerank；失败回退 LLM
    rag_rerank_model: str = "qwen3-rerank"
    dashscope_rerank_url: str = (
        "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
    )
    qwen_temperature: float = 0.15


@lru_cache
def get_settings() -> Settings:
    return Settings()
