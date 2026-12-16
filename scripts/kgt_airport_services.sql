-- 甘孜康定机场（KGT）airport_services 入库脚本
-- 来源：康定机场airport_services.xlsx
-- details：Excel 原文包装为 {"text": "..."}；空/— 则为 {}
-- location：保留 TEXT；空/— 则为 NULL
-- 分类：transport/navigation/checkin/facility/lounge/emergency
-- rag_links.guide_chunk_ids 先空；切块入库后按大类回填
-- 本文件仅含 KGT；更新时只改本文件并 DELETE/INSERT KGT，勿动其他机场

DELETE FROM airport_services WHERE airport_code = 'KGT';

INSERT INTO airport_services (
    airport_code, service_category, service_name, details, location, rag_links
) VALUES
    ('KGT', 'transport', '机场巴士', '{"text": "每早约6:30发车；票价20-35元/人；车程约45分钟至1小时；机场公司电话0836-2871111；返程按当日航班到达时刻发车"}'::jsonb, '康定县城机场公司门口（去程）', '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'transport', '出租汽车/包车', '{"text": "至康定城区约100元、车程约1小时；前往塔公、木格措等方向可包车；多为议价或包车形式，上车前确认价格；夜间及冬季风雪天气建议提前预约并保留司机联系方式"}'::jsonb, '航站楼出口外', '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'transport', '网约乘车', '{"text": "机场未公布网约车专用上客点与官方指引；山区网络信号与运力有限，即时叫车不便，建议提前联系出租车或包车"}'::jsonb, NULL, '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'transport', '停车场地', '{"text": "公开资料未公布收费标准、车位数量与免费时长，以现场公示牌为准；接送旅客建议即停即走；冬季积雪结冰时停车场与进出道路通行条件变差"}'::jsonb, '航站楼外地面停车场', '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'transport', '高铁动车', '{"text": "康定市暂无高铁站与铁路客运站，机场无铁路接驳；铁路出行需先到成都等枢纽，再转公路或航班进入康定"}'::jsonb, NULL, '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'transport', '公交站点', '{"text": "机场周边无城市公交线路与公交站点，常规公交不覆盖机场；往返需依靠机场巴士、出租车、包车或自驾"}'::jsonb, NULL, '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'transport', '机场摆渡', '{"text": "单层小型航站楼，登机口与安检区步行可达；远机位航班由机场按保障流程组织摆渡车；机场与康定城区之间无免费摆渡车"}'::jsonb, '远机位；航站楼内', '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'transport', '自驾路线', '{"text": "成都方向：G5京昆高速转318国道，约330公里、车程约6小时；西昌方向：G5转211省道，约350公里；康定城区约38—40公里、车程45—60分钟；折多山降雪期间可能限行或管制，出发前查询实时路况"}'::jsonb, '经318国道转机场专用道', '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'navigation', '国内出发路线', '{"text": "出发大厅办理值机、行李托运，通过安检后步行至登机口；航站楼规模小，楼内移动时间短；建议国内航班提前90分钟到达，高高原机场不建议压点办理"}'::jsonb, '航站楼一层出发大厅', '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'navigation', '国际出发路线', '{"text": "暂未开通定期国际及地区客运航线，无国际出发值机区、海关、边检、检验检疫通道；国际出行需先经成都等枢纽机场中转出境"}'::jsonb, NULL, '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'navigation', '国内到达路线', '{"text": "到达厅设唯一行李转盘，取行李后由出口前往机场巴士、出租车或自驾乘车点；出发与到达同楼，转乘步行约10分钟"}'::jsonb, '航站楼一层到达厅', '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'navigation', '国际到达路线', '{"text": "无国际及地区航班到达业务，未设国际到达厅、入境联检通道与专用行李转盘；国际旅客经成都等口岸入境后，再以国内航班抵达康定"}'::jsonb, NULL, '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'navigation', '问询柜台', '{"text": "机场总机0836-2827811；受理航班查询、乘机流程引导、设施位置、特殊旅客预约、遗失物品登记与投诉转办，执行首问负责制"}'::jsonb, '候机楼出发大厅问询柜台', '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'navigation', '航站楼楼层布局', '{"text": "出发大厅：1号两舱/金银卡柜台、2—4号经济舱柜台、售票柜台；隔离区：2号登机口旁头等舱休息室、3号登机口旁国内贵宾室；到达厅：唯一行李转盘、行李查询柜台"}'::jsonb, '单层航站楼', '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'checkin', '值机柜台分布', '{"text": "1号：头等舱、公务舱及白金卡、金银卡会员；2—4号：经济舱；售票柜台位于出发大厅内"}'::jsonb, '一层出发大厅', '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'checkin', '值机截止时间', '{"text": "航班起飞前30分钟停止办理乘机手续；建议提前90分钟到达，临近截载可能无法办理"}'::jsonb, '各值机柜台', '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'checkin', '值机方式', '{"text": "支持自助、网上、手机、短信、微信值机；柜台可补打登机牌、行李补托运、自助行李托运、航班候补、延误航班自助改期；行李打包为有偿服务"}'::jsonb, '出发大厅柜台；航司官网、App、微信', '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'checkin', '安检流程与通道', '{"text": "老、弱、病、残、孕、抱婴旅客、无人陪伴儿童、军人及消防救援人员可优先安检；充电宝须随身携带、不得托运，液态物品与刀具按民航限制执行"}'::jsonb, '航站楼安检区', '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'checkin', '随身与托运行李限制', '{"text": "免费托运额度以承运航司规定为准；高高原机场可能因载量限制调整行李重量，逾重行李按航司标准收费；可在柜台办理托运行李声明价值"}'::jsonb, NULL, '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'checkin', '国际通关', '{"text": "机场未设海关、检验检疫、边防检查等口岸联检设施，无国际通关业务"}'::jsonb, NULL, '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'facility', '母婴室', '{"text": "公开资料未见母婴室明确点位与配置说明；携带婴幼儿出行建议提前致电0836-2827811确认可用位置"}'::jsonb, NULL, '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'facility', '休息与候机设施', '{"text": "设贵宾休息区、按摩设备、淋浴设施、小憩睡眠区、吸烟区、无线上网与行李寄存"}'::jsonb, '隔离区候机区', '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'facility', '行李手推车', '{"text": "免费取用"}'::jsonb, '出发厅、到达厅', '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'facility', '医疗协助', '{"text": "机场海拔约4280米，身体不适应就近向工作人员求助，机场可协助联系医疗资源；高原反应明显时不要自行硬撑"}'::jsonb, '候机楼现场', '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'facility', '行李打包', '{"text": "有偿服务，按件计费"}'::jsonb, '出发大厅', '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'facility', '饮水与充电', '{"text": "饮水与充电装置点位以现场标识为准；公开资料未公布具体数量"}'::jsonb, '候机区', '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'lounge', '头等舱休息室', '{"text": "头等舱、公务舱旅客使用，提供热餐、饮料点心与休息区"}'::jsonb, '隔离区内2号登机口旁', '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'lounge', '国内贵宾室', '{"text": "提供休息、饮料点心、无线上网；隔离区另设重要旅客私密隔间与白金卡、金银卡会员休息区"}'::jsonb, '隔离区内3号登机口旁', '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'lounge', '航站楼商铺', '{"text": "出发大厅设售票柜台（客票销售、行程单打印、改签、积分兑换、升舱）；候机区以贵宾室餐饮与基础零售为主；公开资料未见完整商铺名录，以现场为准"}'::jsonb, '出发大厅；候机区', '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'lounge', '餐饮', '{"text": "提供热餐、饮料点心；楼内餐饮选择有限，早班与深夜航班时段部分店铺可能未营业"}'::jsonb, '候机区贵宾室与休息区', '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'lounge', '免税店', '{"text": "机场为国内支线机场，未设口岸免税店，航站楼内无免税商品销售区域；免税购物应在成都等国际口岸机场出境免税店或入境免税店完成"}'::jsonb, NULL, '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'lounge', '机场综合体', '{"text": "未建设独立机场综合体，商业沿航站楼动线布置"}'::jsonb, NULL, '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'lounge', '机场酒店', '{"text": "航站楼内无自营酒店与过夜睡眠舱；住宿需前往康定城区（距机场约38—40公里，车程45—60分钟），周边乡镇无成规模住宿；早班机建议提前一晚住城区并确认次日班车；抵达厅可咨询住宿信息"}'::jsonb, '康定城区；机场周边', '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'emergency', '失物招领', '{"text": "电话0836-2827811；本人认领携有效证件，委托代领需委托书及双方证件；客舱内遗留物品先联系承运航空公司"}'::jsonb, '候机楼问询柜台', '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'emergency', '特殊旅客（爱心通道）', '{"text": "电话0836-2827811；无陪儿童、老人提供陪同安检、候机、登机地面全流程服务；轮椅、引导、优先安检与优先登机；无陪儿童、盲人、聋哑、担架、轮椅等须购票时向航司申请并经同意"}'::jsonb, '值机柜台/问询台', '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'emergency', '不正常行李查询', '{"text": "行李破损、丢失或晚到就地登记，由机场与承运航司按运输合同处理"}'::jsonb, '到达厅行李查询柜台', '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'emergency', '航班延误保障', '{"text": "延误、取消时按承运人安排办理退改签；冬季约12月至次年2月因大雪冰冻可能停航或大幅减班，出行前48小时及当日出发前查询航班动态，拨0836-2827811确认"}'::jsonb, '候机楼服务柜台', '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'emergency', '投诉与建议', '{"text": "投诉电话：0836-2830261，投诉邮箱：kdhab@126.com"}'::jsonb, '客服热线、意见邮箱', '{"guide_chunk_ids": []}'::jsonb),
    ('KGT', 'emergency', '报警与应急', '{"text": "突发事件联系就近工作人员或问询台引导；遇备降、大面积延误按机场应急预案统一保障"}'::jsonb, '航站楼现场', '{"guide_chunk_ids": []}'::jsonb);

-- 合计 39 条
--   transport: 8
--   navigation: 6
--   checkin: 6
--   facility: 6
--   lounge: 7
--   emergency: 6

-- 筛选示例：
-- SELECT service_name, location, details FROM airport_services WHERE airport_code='KGT' AND service_category='transport';
-- SELECT service_name, details->>'text' AS text FROM airport_services WHERE airport_code='KGT' AND service_name='母婴室';
