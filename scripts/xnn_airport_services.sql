-- 西宁曹家堡国际机场（XNN）airport_services 入库脚本
-- 来源：西宁机场airport_services.xlsx
-- details：Excel 原文包装为 {"text": "..."}；空/— 则为 {}
-- location：保留 TEXT；空/— 则为 NULL
-- 分类：transport/navigation/checkin/facility/lounge/emergency
-- rag_links.guide_chunk_ids 先空；切块入库后按大类回填
-- 本文件仅含 XNN；更新时只改本文件并 DELETE/INSERT XNN，勿动其他机场

DELETE FROM airport_services WHERE airport_code = 'XNN';

INSERT INTO airport_services (
    airport_code, service_category, service_name, details, location, rag_links
) VALUES
    ('XNN', 'transport', '机场巴士', '{"text": "1号线（城东区）八一路维宸大酒店，07:30—18:30，60分钟一班；2号线（市中心）中心广场北（城市规划展览馆），05:30/08:00—19:00，60分钟一班；3号线（海湖新区）城际酒店、富力万达文华酒店，08:00—18:30，90分钟一班。票价23元/人，运行约40—50分钟。咨询0971-96345，班次可关注“青海机场有限公司”公众号；另有平安、乐都、民和方向线路，以现场公示为准"}'::jsonb, '市区3个乘车点；机场侧售票机位于行李提取7号转盘对面', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'transport', '出租汽车', '{"text": "进场停车费5元/次；至西宁市区约30公里，按计价器收费；专区内候客、按序发车；上车确认打表并索要发票，拒载绕路可投诉"}'::jsonb, 'GTC东停车楼4层B区（出租车专区）', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'transport', '网约乘车', '{"text": "进场停车费5元/次；按平台定位选择机场及上客区；高峰期按平台排队，赶时间建议直接乘出租车或机场巴士"}'::jsonb, 'GTC东停车楼2层F区（网约车专区）', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'transport', '停车场地', '{"text": "15分钟内免费（当日同一车辆超过3次的，从第4次起计时收费）；地下小型车首小时8元、超1小时加收3元/小时，22:00—次日6:00按8元/小时，24小时上限60元；露天中型车首小时10元、加收4元/小时、上限100元；大型车首小时10元、加收5元/小时、上限120元。2025年8月7日起执行，监督电话0971-8188241。去西宁方向停西楼二层E区、三层C区，去海东方向停东楼二层F区、三层D区"}'::jsonb, 'GTC东、西两座停车楼，共2319个车位', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'transport', '高铁动车', '{"text": "距T3航站楼直线约1.5公里，车程约5—15分钟；至西宁站约17—20分钟，票价约20元；班次约15—30分钟一班；12306购票检索“海东西”。站与航站楼之间是否设免费摆渡以现场指引为准，可拨0971-96345确认"}'::jsonb, '兰新高铁海东西站', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'transport', '公交站点', '{"text": "机场未设城市公交停靠站；2023年机场至平安区公交专线因无法设置公交停靠站及专用停放场地未开通；海东公交集团每日增派5辆巡游出租车往返机场至平安，短途出行可选择"}'::jsonb, NULL, '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'transport', '机场摆渡', '{"text": "远机位旅客在指廊末端按广播集中乘摆渡车登机；近机位301—331号经廊桥登机；航站楼与GTC步行约300余米、设连廊通道；机场至市区之间无免费摆渡车"}'::jsonb, '远机位350—359号登机口；T3与GTC之间', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'transport', '自驾与租车', '{"text": "市区至机场约30公里，经高速公路直达；租车柜台：一嗨、携程租车中心、神州租车（原T2点位随航站楼关闭可能调整，以现场为准）；旺季车位紧张，记下停车区域编号"}'::jsonb, 'GTC停车楼；各租车柜台', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'navigation', '国内出发路线', '{"text": "值机、行李托运后经安检进入候机区；T3分东、中、西三条指廊；301—331号为近机位廊桥登机口，350—359号为远机位摆渡登机口，328—331号为双头廊桥可停靠宽体机"}'::jsonb, 'T3航站楼二层出发大厅', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'navigation', '国际及地区出发路线', '{"text": "10个国际值机柜台；值机托运后依次通过检验检疫、海关、边防检查、安检进入国际候机区；建议提前120—150分钟到达；T1与T3不在同一建筑，转场预留2小时以上"}'::jsonb, 'T1航站楼一层南侧国际出发大厅', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'navigation', '国内到达路线', '{"text": "按航班屏在1—4号行李转盘取行李；7号转盘对面设机场大巴自助售票机；取行李后按GTC引导标识前往巴士、出租、网约、旅游巴士及私家车乘车点"}'::jsonb, 'T3航站楼一层到达大厅', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'navigation', '国际及地区到达路线', '{"text": "先经检验检疫、边检入境，再取行李、通过海关查验后离开；国际转国内需出站转场至T3重新办理值机与安检"}'::jsonb, 'T1航站楼一层北侧国际到达大厅', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'navigation', '问询柜台', '{"text": "24小时客服0971-96345；受理航班动态、乘机流程、设施位置、特殊旅客预约、失物登记与投诉转办；电子渠道可关注“青海机场有限公司”微信公众号"}'::jsonb, 'T3出发大厅问询台', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'navigation', '中转服务', '{"text": "机场未设专门中转服务柜台；中转旅客按到达、再重新值机安检的流程办理；T1转T3为楼外转场，预留2小时以上"}'::jsonb, NULL, '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'navigation', '航站楼楼层布局', '{"text": "T3：二层值机、安检、候机、两舱休息室；一层到达、行李提取、行李查询、睡眠舱。T1：国际及港澳台航班专用。T2于2025年8月7日起关闭改造，原VIP、CIP贵宾厅停止使用"}'::jsonb, 'T3二层出发、一层到达；T1南侧出发、北侧到达；T2已停用', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'checkin', '值机柜台分布', '{"text": "64个人工值机柜台、16个自助值机柜台、43台自助值机设备；A02—A03为头等舱/商务舱/金银卡/军人/消防救援人员/警察；BCD岛为经济舱；晚到柜台B11、C1；T1设10个国际值机柜台"}'::jsonb, 'T3二层出发大厅4座值机岛；T1国际值机区', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'checkin', '值机截止时间', '{"text": "航班计划起飞前40分钟停止办理乘机手续；计划起飞前15分钟关闭登机口；自助值机在起飞前50分钟停止"}'::jsonb, '各值机柜台', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'checkin', '自助值机限制', '{"text": "前往西藏的旅客、60岁以上老人、12岁以下儿童须到人工柜台办理；自助值机后无需打印登机牌，可凭身份证件“一证通关”"}'::jsonb, '出发厅东、西两侧自助设备', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'checkin', '安检流程与通道', '{"text": "三门闸机集中验证，成人持身份证、护照或港澳台通行证可自助“一证通关”，约15秒；老弱病残孕、军人、消防救援人员设优先通道；行李系统设9个跟踪节点，托运到装机、下机到提取全流程跟踪"}'::jsonb, 'T3安检区34条单门双机通道；T1联检区', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'checkin', '随身与托运行李限制', '{"text": "免费托运额度按承运航司规定，逾重行李按航司标准收费；出发厅打包柜台提供防碎膜、手提把手、不同尺寸纸箱；限带物品来不及托运可咨询寄存"}'::jsonb, NULL, '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'checkin', '国际通关', '{"text": "出境：检验检疫→海关申报→边检验照证件与登机牌→安检；入境：检验检疫→边检入境→行李提取→海关查验；交验护照、签证或地区通行证"}'::jsonb, 'T1联检区', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'checkin', '线上值机渠道', '{"text": "可提前选座；有托运行李仍需到柜台办理；线上已选座旅客到机场后直接前往人工或自助柜台"}'::jsonb, '航司官网、App、微信', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'facility', '母婴室', '{"text": "设哺乳间，配消毒柜、恒温壶（45℃冲奶）、隔尿垫、一次性床垫及尿不湿；每个区域另设较大儿童活动室"}'::jsonb, 'T3航站楼各区域，共33个', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'facility', '卫生间与饮水', '{"text": "旅客卫生间40间，标识融入“湟源皮影”元素；饮水机65台分布各区域"}'::jsonb, 'T3航站楼', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'facility', '行李手推车', '{"text": "各类手推车2400余台，免费取用、回收及时"}'::jsonb, '出发区域与到达区域', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'facility', '睡眠舱', '{"text": "为过夜及早到旅客提供短时休息，具体收费以现场公示为准"}'::jsonb, 'T3到达厅313—314号门西侧', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'facility', '行李寄存', '{"text": "可短时寄存，受理方式与收费以现场为准"}'::jsonb, 'T3航站楼', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'facility', '行李打包', '{"text": "防碎膜、手提把手、不同尺寸纸箱，按件计费"}'::jsonb, '出发厅行李打包柜台', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'facility', '外币兑换', '{"text": "外籍旅客到达后可兑换外币"}'::jsonb, '境外来宾支付服务中心', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'facility', '车辆租赁', '{"text": "多点位租车；原T2到达厅点位随航站楼关闭可能调整，以现场标识为准"}'::jsonb, '一嗨、携程租车中心、神州租车柜台', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'facility', '无障碍设施', '{"text": "无障碍车位、爱心座椅、优先通道；轮椅可拨0971-96345预约借用"}'::jsonb, 'T3各区域；东停车楼一层H区', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'facility', '自助售花机', '{"text": "24小时自助售花，满足接机需求"}'::jsonb, '航站楼内', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'lounge', '国内两舱休息室', '{"text": "头等舱、公务舱旅客使用"}'::jsonb, 'T3航站楼二层出发大厅', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'lounge', '贵宾区', '{"text": "贵宾服务业务整体搬迁至T3；原T2航站楼VIP、CIP贵宾厅已停止使用；准入以航司与发卡行规则为准"}'::jsonb, 'T3航站楼贵宾区', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'lounge', '航站楼商铺', '{"text": "T3入驻商家55家，涵盖餐饮、美妆、书籍、零售、特产；到达大厅设餐饮娱乐区与休息区；品牌、点位与营业时间以现场公示为准"}'::jsonb, 'T3候机区及到达区；T1基础零售', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'lounge', '餐饮', '{"text": "提供本地及连锁餐饮、咖啡、简餐；价格以各门店公示为准"}'::jsonb, 'T3候机区、到达大厅餐饮娱乐区', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'lounge', '免税店（跨境体验店）', '{"text": "线上小程序＋线下体验店模式，2021年9月28日落地运营；原体验店设于T2，T2关闭后线下点位是否迁入T3待确认；该店为跨境免关税商品，与传统口岸出境免税店性质不同；T1是否设口岸免税店公开资料未见公示"}'::jsonb, '航美汇青海机场跨境免关税体验店', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'lounge', '机场综合体', '{"text": "GTC建筑面积16.9万平方米，与T3相距300余米，承担交通换乘与部分配套商业功能"}'::jsonb, 'GTC综合交通中心', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'lounge', '机场酒店', '{"text": "机场无自营酒店与楼内过夜住宿设施；星程等酒店距航站楼约180米、可步行；平安城区及海东西站周边酒店多提供免费接送机；睡眠舱为短时休息，非酒店"}'::jsonb, '航站楼周边商业酒店；到达厅睡眠舱', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'emergency', '失物招领', '{"text": "电话0971-8188594；工作时间为航班开始至航班结束；本人认领携有效证件，委托代领需委托书及双方证件；客舱遗留物品先联系承运航空公司"}'::jsonb, 'T3出发大厅西侧D值机岛后方', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'emergency', '特殊旅客（爱心通道）', '{"text": "轮椅、无陪儿童、老人等可拨0971-96345咨询预约；候机区设爱心座椅与优先通道；按航司申请受理，身体条件受限旅客出行前应先咨询医生"}'::jsonb, 'T3值机区／问询台', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'emergency', '无人陪伴儿童', '{"text": "购票时向航司提出申请并经同意，机场地服在值机、安检、登机环节引导交接"}'::jsonb, '所属航空公司柜台、问询台', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'emergency', '不正常行李查询', '{"text": "行李破损、丢失、晚到就地登记；可拨0971-96345协助；行李经9个节点全流程跟踪，便于定位"}'::jsonb, 'T3到达厅行李查询柜台；T1行李查询部门', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'emergency', '航班延误保障', '{"text": "延误、取消时按承运人安排办理退改签及餐饮、交通保障；航班动态关注“青海机场有限公司”公众号及热线通知"}'::jsonb, '候机楼各服务点', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'emergency', '投诉与建议', '{"text": "24小时客服0971-96345；服务质量监督0971-8188099；停车收费监督0971-8188241；民航局消费者事务中心12326"}'::jsonb, '客服热线、监督电话', '{"guide_chunk_ids": []}'::jsonb),
    ('XNN', 'emergency', '报警与应急', '{"text": "突发事件联系就近工作人员或问询台引导；T3投运初期设志愿者引导；大面积延误或备降按机场应急预案统一保障"}'::jsonb, '航站楼现场', '{"guide_chunk_ids": []}'::jsonb);

-- 合计 46 条
--   transport: 8
--   navigation: 7
--   checkin: 7
--   facility: 10
--   lounge: 7
--   emergency: 7

-- 筛选示例：
-- SELECT service_name, location, details FROM airport_services WHERE airport_code='XNN' AND service_category='transport';
-- SELECT service_name, details->>'text' AS text FROM airport_services WHERE airport_code='XNN' AND service_name='母婴室';
