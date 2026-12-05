"""严重度判定表（doc 33 的 3.3）：按「规则 + 检查项」把问题措辞映射到固定等级.

根因（复盘 P1）：64 个检查项里 56 个横跨 ≥3 个严重度，"签章缺失"667 条里待确认 310 /
critical 225 / major 119 / minor 13。严重度一直由各子代理的 LLM 自由判定——四份规则文档
里都没有 severity 口径（26 号事故的根因之一就是"定级无引导"），同一性质的问题在不同
任务被判成不同等级。

做法（26 号"负面断言必须封死例外口子"的同一原则）：

- 表里声明过的 symptom → 用表的等级，不允许模型自行升降（severity_source="table"）；
- 该检查项有表、但这条的措辞一个 symptom 都没对上 → needs_confirmation，等级不动
  （severity_source="table_unmatched"；2026-12-04 起不再降成 major——38 号复盘发现被降的 37 行里
  「报价超最高限价」「投标文件全文未见投标人公章」这类真废标项有 20 多行，降级把它们藏了起来）；
- 该规则没有表 → 维持现状（模型判定 + 继承检查项等级，severity_source="llm"/"inherited"）。

两个补充（2026-11-29 预发布任务 B，上线前抓到）：

- 关键词处在否定语境里不算命中（「逐条响应无遗漏」「未发现不符合项」里的"遗漏""不符合"），
  见 _is_negated；
- 「合规说明行」（标题以「…未发现不符合项」结尾、正文没有任何问题措辞）不是修改事项：按 minor
  列出、不标待确认（severity_source="compliant_statement"），见 is_compliant_statement。

三个补充（2026-12-04，38 号复盘）：

- 「说明没问题」的陈述行扩到全部规则，并多认一类「无问题陈述」标题（「其余重点项经比对均符合要求」
  「总扣分：0 分」），见 statement_kind；
- 行文里自带等级标签（「（轻微）」「（minor）」）的行不按表往上调，见 inline_severity；
- 表外行保留等级并标待确认（见上）。

等级口径（按后果定，与 26 号给 A011 定的口径一致）：

- critical：按招标文件的表述会直接导致否决 / 废标 / 无效，或属于典型废标情形
  （证照缺失 / 过期 / 伪造 / 主体不一致，关键位置未签章，否决条款未响应）；
- major：实质性不符合但通常扣分 / 澄清，或形式瑕疵；
- minor：轻微用字 / 格式差异，不影响有效性；
- needs_confirmation：现有代码里它是独立布尔字段 needs_confirmation（不是 severity 的取值）。
  "看不清 / 无法辨认"类问题统一为 major + 待确认——定 critical 过重、定 minor 过轻，
  也不沿用模型的原判（那正是口径不统一的来源）。

本模块只是数据 + 纯函数；接线见 atomize.apply_severity_table。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional

# 清单行的标题 = 检查说明首句的前 N 字（atomize 里 first_sentence(…, 40)）：认"被截断的标题"要用同一个补全函数
from backend.services.review_consolidation.common import continued_sentence

# 开关在 config：review_severity_table_enabled（REVIEW_SEVERITY_TABLE_ENABLED），默认 True——
# 2026-11-29 用户看过口径说明后决定开启（此前默认 False，等业务口径确认）。读取点：pipeline._severity_table_step。

CRITICAL, MAJOR, MINOR = "critical", "major", "minor"
KEEP = "keep"                 # 严重度不动（保持模型 / 检查项给的等级）


@dataclass(frozen=True)
class Symptom:
    """一类问题的定级：match 是一组正则（多数是字面量），任一命中即匹配.

    level = critical / major / minor（按表定级）或 keep（严重度不动，只用于"只能人工确认"的
    检查项与兜底行）；confirm = 要人工核对（落到行上的 needs_confirmation）；
    seal = 这一条是签字 / 盖章类问题，任务未勾选 E001 时整条不参与定级（见 match_symptom_detail）。
    """

    level: str
    match: tuple = ()          # 空 = 兜底行（前面的 symptom 都没命中时落到这里）
    confirm: bool = False
    seal: bool = False


def _s(level: str, *match: str, confirm: bool = False, seal: bool = False) -> Symptom:
    assert level in (CRITICAL, MAJOR, MINOR, KEEP), level
    return Symptom(level=level, match=match, confirm=confirm, seal=seal)


def _catch_all() -> Symptom:
    """兜底行：前面的 symptom 都没命中 → 表外，一律待确认（等级由调用方保留，不升不降）."""
    return _s(KEEP, confirm=True)


def _review_only(*match: str, max_severity: str = MAJOR) -> tuple[list[Symptom], str]:
    """一个"只能人工确认"的检查项：列出的措辞 → 待确认；没列出的 → 表外待确认.

    这类检查项（识别清单是否建全、汇总输出是否完整）的问题本身不是对投标文件的实质
    判定，模型给的 critical 不可信——整个检查项的严重度封顶在 max_severity。
    """
    return [_s(KEEP, *match, confirm=True), _catch_all()], max_severity


# ---------------------------------------------------------------------------
# 判定表：规则编码 → 检查项名 → ([Symptom…], 该检查项的严重度上限)
# 先匹配先得，顺序即优先级。检查项名取自 docs/rules-all 下各规则文档的「检查项名称」，
# 匹配时两边都做归一化。
# ---------------------------------------------------------------------------

_NO_CAP = CRITICAL


def _a004_symptoms() -> list[Symptom]:
    """A004 投标函检查的判定表（「投标函检查」「投标函附录逐项核对」两个检查项共用一份）.

    口径（用户反馈 2026-12-05：投标函附录「履约担保金额」写作「8」、招标文件为「8%」，子代理以
    「数值一致」放过；名称多个句点与报价空白同为 critical）——按后果定：
    - critical：投标函整体缺失；报价未填写 / 空白 / 占位 / 填 0 / 超最高限价；项目名称、编号、招标人、
      投标人名称未填或指向了别的项目 / 单位；工期、质保期、有效期、保证金、担保等实质承诺不满足
      招标文件要求；落款未签字 / 未盖章（与 E001 表同词，未勾选 E001 时不参与）；
    - major：数值缺单位；名称的漏字 / 多字 / 用字差异（主体仍可识别）；同一数值投标文件内多处不一致；
      时限「满足招标文件要求」式未量化；落款日期晚于截止时间（待确认）；已填有效信息后仍残留模板
      占位文字；地址、邮编、电话等联系信息不一致或缺项；擅自增删固定格式文字（未改变实质承诺）。
    先匹配先得，顺序按「后果重的先认、形式类的泛词后认」：
    1. 投标函整份没有、落款未签章、关键字段还是模板占位 / 没填 → critical；
    2. 缺单位、名称用字、序号编排 → major；
    3. 联系信息（地址、邮编、电话）的问题 → major——排在「未填写」前面，否则「电子邮件未填写」成 critical；
    4. 其余关键字段未填 / 实质承诺不满足 → critical；同一数值投标文件内不一致 → major；
    5. 已填有效信息后仍残留模板文字 → major（「模板占位」这些泛词排在最后：落款栏「仅保留模板占位
       文字，未填写姓名」是没填，不是残留）。
    正则型的 symptom 主体词与结论词之间不跨句读（逗号、分号都断开）：「有效期检查未发现不符合项」
    里的"有效期…不符"说的是没问题。
    """
    key = "项目名称|项目编号|招标编号|招标人名称|投标人名称|投标人全称|供应商名称|报价|金额"
    # 这些正则会进全表关键词并集，别的规则的合规说明行也拿它查问题措辞：主体词与结论词之间每一步都不能
    # 跨过句读、跨过否定词（「资格项有效期检查未发现不符合项」里的"有效期…不符"说的是没问题——
    # 2026-12-05 回放抓到 5 行合规说明行因此不再成立），结论词后面也不能再跨过逗号去接别的分句。
    neg = r"(?!未发现|未见|不存在|没有|并无|均无|未|不|无|非|没)"
    g = rf"(?:{neg}[^。；;，,！？!？\n])"                       # 不跨句读、不跨否定词
    gc = rf"(?:{neg}[^。；;！？!？\n])"                        # 同上，允许跨过逗号（「工期为180天，投标函填写为200天，与招标文件要求不一致」）
    gq = rf"(?:{neg}[^。；;，,！？!？\n“”「」\"（）()\d])"     # 再不跨引号 / 括号 / 数字
    gk = rf"(?:{neg}|(?!已填|填妥|填写完整|填写了)[^。；;，,！？!？\n])"   # 关键字段 → 没填：中间不能是"已填…仍保留"
    g1 = rf"(?:(?!未|不|无|非|没)[^。；;，,！？!？\n])"          # 签章句里：后面不能紧跟另一个否定词
    _tail = r"(?!缺失|缺少|空白|丢失|存疑|未|不|无|非)"           # 签章名词后面不能再接别的词头
    unfilled = "未填写|未填|空白|空缺|未载明|未体现|缺失|占位"
    seal_obj = "公章|印章|签章|单位章|电子章"
    signer = "法定代表人|委托代理人|授权代表|被授权人|签署人"
    return [
        # 投标函整份没有：后面所有填写项都无从查起
        _s(CRITICAL, "整份缺失", "整体缺失", "投标函缺失", "响应函缺失", "报价函缺失", "未提供投标函",
           "未编制", "不存在投标函", "无投标函章节"),
        # 落款未签字 / 未盖章：典型废标情形；任务未勾选 E001 时整条不参与（seal=True）
        _s(CRITICAL, "未加盖", "未签章", "未签字", "未盖公章", "未盖单位公章", "未加盖公章",
           "未加盖单位公章", "未检出公章", "未检出印章", "未见公章", "未见单位公章", "未见印章",
           "签章缺失", "签署缺失", "签署要素缺失", "未实际加盖", "无公章", "无任何公章", "未有效签署",
           rf"未盖(?:章)(?=[，。；、）)\s]|$)",                      # 「未盖章」后面必须断开：不认「均未盖章处缺单位」
           # 东西后面紧跟着「缺失 / 无法确认」的，是另一个词的开头（「未见任何签章缺失」说的是没有缺失）
           rf"未(?:实际)?加?盖{g1}{{1,8}}(?:{seal_obj}){_tail}",
           rf"未见{g1}{{1,6}}(?:{seal_obj}){_tail}",
           rf"未检出{g1}{{1,8}}(?:公章|印章){_tail}",
           seal=True),
        # 关键字段（招标人 / 项目 / 编号 / 投标人 / 报价）没填，或还是模板占位 = 未填写（规则第 4 条）
        _s(CRITICAL,
           rf"(?:{key}){gk}{{0,16}}(?:{unfilled})",
           rf"(?:{unfilled}){gk}{{0,16}}(?:{key})",
           rf"(?:占位|未替换|原样保留|保留模板)[^。；;\n]{{0,12}}(?:{key})"),
        # 形式类：数值缺单位、名称用字、书写规范、序号编排、补遗书编号
        _s(MAJOR, r"(?:缺|漏写?|未写明?|未注明?|少了)[^。；;\n]{0,4}(?:单位|百分号|%)",
           "缺单位", "未注明单位", "漏写单位", "未写单位", "缺少百分号", "单位缺失", "单位错误",
           "书写不规范", "书写不完整", "写法不规范", "表述不规范", "多字", "漏字", "错字", "错别字",
           "多出", "末尾多", "二字", "简写", "用字差异", "括号用字", "半角括号", "全角括号", "漏项",
           "补遗", r"序号(?:栏|处|列)?\s*(?:重复|缺|不连续|未连续|被改为|错乱|缺失|编排|空白|未填)"),
        # 联系信息：不影响投标函的识别与有效性
        _s(MAJOR, "邮编", "邮政编码", "地址", "电子邮件", "传真", "联系电话", "联系信息", "联系方式",
           "联系人", "异常字符", "提交状态"),
        # 时限类只写「满足招标文件要求」、没有写出天数（「未明示投标有效期不少于 90 天」说的也是没量化）
        _s(MAJOR, rf"有效期{g}{{0,20}}(?:未量化|未明示|未明确|或明示|仅表述|仅写)",
           r"(?:未明示|未量化|未写明|未具体写明|仅表述)[^。；;\n]{0,12}有效期"),
        # 签署人是谁没写清、印章看不清：多按澄清处理，要人工核对
        _s(MAJOR, rf"(?:{signer})[^。；;\n]{{0,16}}(?:无法确认|无法核实|未能确认|未区分|待确认|待核实|未注明)",
           "印章无法确认", "签章无法核实", "签章无法确认", "盖章状态无法确认", "盖章无法确认",
           "无法确认已盖章", "无法确认已加盖", "未能确认已加盖", "未能确认已盖章", "签章存疑", confirm=True),
        # 落款日期晚于投标截止时间：多按澄清处理，是否影响有效性要人工判断
        _s(MAJOR, rf"(?:日期|时间|落款){gc}{{0,24}}晚于{gc}{{0,24}}(?:截止|递交)", confirm=True),
        # 签署人身份与授权委托书对不上：由谁代表投标人签署不明
        _s(CRITICAL, rf"(?:{signer})[^。；;\n]{{0,16}}(?:不一致|不符|不匹配|并非|不是)"),
        # 关键字段指向了别的项目 / 单位，或标段、包号填错
        _s(CRITICAL, rf"(?:{key}|标段|包号|包件号)[^。；;\n]{{0,16}}(?:误填|写错|填写为其他|主体身份信息错误)"),
        _s(CRITICAL, "误填", r"(?:超|高于|超过)[^。；;\n]{0,8}(?:最高限价|限价|控制价|拦标价)", "超拦标价"),
        # 实质承诺不满足招标文件要求（工期、质保期、有效期、保证金、担保）；
        # 「与招标文件要求不一致」是和招标文件比，「与投标函附录不一致」是投标文件内部的事（下面按 major）
        _s(CRITICAL, r"(?:工期|质保期|保修期|服务期限|有效期|保证金|担保|质量要求|质量标准)"
                     + gq + r"{0,24}(?:不足|短于|少于|低于|多于|高于|超出|超过|不满足|不响应|未响应|不符"
                             r"|相悖|冲突|未作出?响应|未承诺)",
                   r"(?:工期|质保期|保修期|服务期限|有效期|保证金|担保|质量要求|质量标准)"
                     + gc + r"{0,24}(?:招标|采购|磋商|谈判|询价|比选|遴选|响应)文件"
                             + g + r"{0,8}(?:不一致|不符|不同|相悖|冲突|偏差)"),
        # 关键信息缺失
        _s(CRITICAL, "未填写", "未填", "漏填", "空白", "空缺", "未载明", "未体现", "未响应", "未提交",
           "未提供", "未承诺", "不满足", "缺失", "无法核验", "无法核对", "无法核查", "填写为0"),
        # 其余：同一数值投标文件内不一致
        _s(MAJOR, "不一致", "不符"),
        # 已填有效信息后仍残留模板提示文字；擅自增删固定格式文字（未改变实质承诺）
        _s(MAJOR, "模板占位", "占位文字", "模板提示", "未清除", "未删除", "擅自", "不规范"),
        _catch_all(),
    ]


SEVERITY_TABLES: dict[str, dict[str, tuple[list[Symptom], str]]] = {
    # ------------------------------------------------------------------
    # A004 投标函检查：投标函（含附录）里的报价、名称、期限、担保等填写项。
    # 2026-12-05 加表（用户反馈：附录履约担保金额写「8」、招标文件为「8%」被判「一致」；
    # 名称多个句点与报价空白同为 critical）。两个检查项共用一份口径，见 _a004_symptoms
    # ------------------------------------------------------------------
    "A004": {
        "投标函检查": (_a004_symptoms(), _NO_CAP),
        "投标函附录逐项核对": (_a004_symptoms(), _NO_CAP),
    },
    # ------------------------------------------------------------------
    # A009 明确否决条款检查：本规则项项都对应否决条款，未响应 / 不满足即废标
    # ------------------------------------------------------------------
    "A009": {
        # 检查清单没建全 = 后面所有响应检查都不可信；这是对检查过程的评价，不是对投标文件的判定
        "招标文件否决条款识别与分类": _review_only("未完整识别", "遗漏重要否决", "未准确分类", "未形成清晰"),
        "集中列出否决条款的响应检查": (
            [_s(CRITICAL,
                "未提供", "未响应", "未按要求签署", "未按要求盖章", "未加盖", "未签章", "未签字",
                "仅响应", "遗漏", "响应表述模糊", "空白", "缺失"),
              _s(MAJOR, "无法确认", "待确认", "待核实", "未能确认", "无法核实", "不清晰", confirm=True),
              _catch_all()],
            _NO_CAP,
        ),
        "分散否决条款的响应检查": (
            [  # 证照主体 / 真伪问题：典型废标情形
                _s(CRITICAL,
                   "弄虚作假", "伪造", "冒用", "不一致", "不符", "未提供", "未响应", "已过期", "失效",
                   "不符合", "缺少", "缺失"),
                # 看不清 = 要人工核对原件才能定性
                _s(MAJOR, "模糊", "无法识别", "无法辨认", "不清晰", "无法确认", "待确认", "待核实", "未能确认",
                  confirm=True),
                _catch_all(),
            ],
            _NO_CAP,
        ),
        # 汇总行是对前面检查项的复述，不独立定级
        "否决条款检查结果汇总输出": _review_only("未完整", "未清晰", "缺少", "未给出", "不完整"),
    },
    # ------------------------------------------------------------------
    # B001 资格项检查：资格条件不满足 = 废标
    # ------------------------------------------------------------------
    "B001": {
        "资格项要求提取与确认": _review_only("未完整提取", "遗漏关键", "未明确"),
        "仅需图片型证明材料检查": (
            [_s(CRITICAL,
                "未提供", "无任何图片", "缺失", "空白占位", "不一致", "已过期", "失效", "不符合资格",
                "晚于", "早于", "伪造", "弄虚作假", "冒用"),
              _s(MAJOR, "模糊", "破损", "遮挡", "无法识别", "无法辨认", "无法确认", "待确认", "待核实",
                "未能确认", "未识别", confirm=True),
              _catch_all()],
            _NO_CAP,
        ),
        "图片+文字型证明材料检查": (
            [_s(CRITICAL,
                "未提供", "缺失", "未填写", "空缺", "遗漏", "不一致", "已过期", "失效", "不符合",
                "伪造", "弄虚作假", "冒用"),
              _s(MAJOR, "模糊", "破损", "遮挡", "无法识别", "无法辨认", "无法确认", "待确认", "待核实",
                "未能确认", "未识别", confirm=True),
              _catch_all()],
            _NO_CAP,
        ),
        "仅需文字型信息检查": (
            [_s(CRITICAL, "未填写", "空缺", "遗漏", "不一致", "不符合", "前后不一致", "弄虚作假"),
              _s(MAJOR, "无法确认", "待确认", "待核实", "未能确认", confirm=True),
              _catch_all()],
            _NO_CAP,
        ),
        "资格项有效期检查": (
            [_s(CRITICAL, "已失效", "过期", "失效", "早于", "晚于", "无法覆盖", "未完全覆盖", "不满足"),
              _s(MAJOR, "无法确认", "待确认", "待核实", "未能确认", "无法识别", confirm=True),
              _catch_all()],
            _NO_CAP,
        ),
        # 截图能不能支撑"满足"的结论（2026-12-05 用户反馈 P0-4）：没给、对不上、时间窗口外 = 坐实不符合；
        # 看不清 / 看不到查询时间 = 待核对（「看不到」单独出现时多半是"截图上没有显示"，要人工看原件）
        "截图证明力核对": (
            [_s(CRITICAL,
                "未提供", "缺失", "空白占位", "不一致", "早于", "晚于", "已过期", "失效", "不符合",
                "伪造", "弄虚作假", "冒用", "网站首页", "查询入口"),
              _s(MAJOR, "模糊", "不清晰", "破损", "遮挡", "无法识别", "无法辨认", "无法确认", "无法判断", "看不到",
                "待确认", "待核实", "未能确认", "未识别", confirm=True),
              _catch_all()],
            _NO_CAP,
        ),
        # 财务表逐年、逐项核对：缺年份 / 空缺 / 表内勾稽或与审计报告对不上 = 坐实不符合
        "财务表逐年核对": (
            [_s(CRITICAL,
                "缺失", "遗漏", "未填写", "空缺", "空白占位", "不一致", "不符", "不符合", "前后不一致", "弄虚作假",
                r"缺(?:少|失)?\s*(?:20\d{2}\s*[—\-–至到]\s*)?20\d{2}\s*年(?:度)?"),
              _s(MAJOR, "无法确认", "无法判断", "待确认", "待核实", "未能确认", confirm=True),
              _catch_all()],
            _NO_CAP,
        ),
    },
    # ------------------------------------------------------------------
    # C001 重点项（加星项）检查：重点项分"废标项"与"扣分项"，按结论里的判定词分
    # ------------------------------------------------------------------
    "C001": {
        "招标文件重点项识别与确认": _review_only("未完整识别", "遗漏", "未明确", "未准确记录"),
        "重点项响应情况检查": (
            [  # 明确写了废标 / 否决的 → critical；写了扣分的 → major
                _s(CRITICAL, "废标", "否决", "无效", "不予受理"),
                _s(MAJOR, r"扣\d", r"扣[一二三四五六七八九十0-9.]+分", "扣分", "失分"),
                # 既没说废标也没说扣分：判定标准没落到这一条上 → 表外，待确认
                _catch_all(),
            ],
            _NO_CAP,
        ),
        "重点项检查结果汇总输出": _review_only("未完整", "未明确", "未准确", "不完整"),
    },
    # ------------------------------------------------------------------
    # E001 签字盖章检查：公章 / 签字缺失是典型废标情形；模糊 / 类型争议要人工确认
    # ------------------------------------------------------------------
    "E001": {
        "投标人公章检查": (
            [_s(MAJOR, "模糊", "无法辨认", "无法识别", "不清晰", "无法确认", "待确认", "待核实", "未能确认",
                confirm=True),
              _s(CRITICAL,
                 "未加盖", "未盖", "无公章", "无任何公章", "未提供", "空白", "缺失", "不一致", "伪造", "冒用",
                 "合同章", "财务章", "业务章", "部门章"),
              _catch_all()],
            _NO_CAP,
        ),
        "法定代表人或委托代理人签字检查": (
            [_s(MAJOR, "模糊", "无法辨认", "无法识别", "不清晰", "无法确认", "待确认", "待核实", "未能确认",
                confirm=True),
              _s(CRITICAL,
                 "空白", "未提供", "未签字", "无签字", "无手写签字", "打印", "不一致", "缺失", "伪造"),
              _catch_all()],
            _NO_CAP,
        ),
        "签字盖章完整性检查": (
            [_s(MAJOR, "模糊", "无法辨认", "无法识别", "不清晰", "无法确认", "待确认", "待核实", "未能确认",
                confirm=True),
              _s(CRITICAL,
                 "仅加盖", "仅有签字", "仅盖", "仅签", "只提供", "未加盖", "未签字", "遗漏", "部分遗漏",
                 "缺失", "不完整", "空白"),
              _catch_all()],
            _NO_CAP,
        ),
    },
}


# ---------------------------------------------------------------------------
# 匹配
# ---------------------------------------------------------------------------

def _norm(name: Any) -> str:
    """检查项名比对用的归一化：去掉全部非字母数字汉字（与 common.norm_name 同口径）."""
    return re.sub(r"[\W_]+", "", str(name or ""), flags=re.UNICODE)


def _rule_key(rule_code: Any) -> str:
    return str(rule_code or "").split(" ", 1)[0]


def _table_item_name(rule: str, check_item: Any) -> Optional[str]:
    """检查项名 → 判定表里的键名（完全相等优先；子代理改写标题首尾时按互为子串认）."""
    key = _norm(check_item)
    if not key:
        return None
    exact = [item for item in SEVERITY_TABLES[rule] if _norm(item) == key]
    if exact:
        return exact[0]
    loose = [
        item for item in SEVERITY_TABLES[rule]
        if min(len(_norm(item)), len(key)) >= 6 and (_norm(item) in key or key in _norm(item))
    ]
    return loose[0] if loose else None


_RANK = {MINOR: 1, MAJOR: 2, CRITICAL: 3}


# ---------------------------------------------------------------------------
# 否定语境（2026-11-29 预发布任务 B）：关键词命中即算，会把「没有这个问题」的句子判成有问题——
# 「…均已提供且逐条响应无遗漏」「…未发现不符合项」被判成 critical（"遗漏""不符合"命中）。
# 关键词紧前面（不看隔着标点的更早文字）是否定词时，这次命中不算。
# ---------------------------------------------------------------------------
# 多字否定词：对任何关键词都算否定，包括「未提供 / 不符合」这类本身以否定词开头的
# （「未发现不符合项」「没有未盖章的页面」）。
_NEGATOR_EXPLICIT = (
    r"未发现|不存在|未出现|未见|并非|并不能|无法认定|不得|没有|并无|均无|都没有|都无|全无|并不|均未|并未"
    # 「不列为不符合项」「不构成废标情形」「不属于扣分项」：都在说"不是这个问题"
    r"|不列为|不构成|不属于|不作为|不作|不得视为|不得作为"
    # 「不单独计为不符合项」「不计为不符合项」：行文自己在说这句不是问题陈述
    # （2026-12-04 生产 a4bb46a3：A009「已满足项补充说明，不单独计为不符合项」被"不符"命中升成 critical）
    r"|不单独计为|不计为|不认定为"
)
# 单字的「未 / 无 / 不」只对本身不是否定式的关键词算否定（「未失效」「无空白」「不构成废标」）：
# 它们紧挨着「不符合 / 未响应」时是「并不符合」这种别的词，或者「无不…」这种双重否定（下面单独认）。
_NEGATOR_ANY = _NEGATOR_EXPLICIT + r"|未|无|不"
# 否定词与关键词之间允许的衬字：「无任何遗漏」「未发现存在缺失」「没有出现空白」「不构成废标」「不列为不符合项」。
# 只认这些词——中间隔了别的成分（「未盖章处缺失」「未逐条响应存在遗漏」「无日期的承诺函遗漏了」）
# 否定词说的就不是这个关键词，仍按命中。
_FILLER = (
    r"任何|一处|一项|存在|出现|发现|发生|构成|导致|属于|触及|达到|造成|认定为|视为|所谓|明显|实质"
    r"|作为|列为|算作|作|算|有|的|了"
)
_EXPLICIT_NEGATION_RE = re.compile(r"(?:%s)(?:%s){0,3}$" % (_NEGATOR_EXPLICIT, _FILLER))
_ANY_NEGATION_RE = re.compile(r"(?:%s)(?:%s){0,3}$" % (_NEGATOR_ANY, _FILLER))
# 双重否定：「无不符合要求」「无未响应情形」「没有未盖章的页面」= 没有这个问题
_DOUBLE_NEGATION_RE = re.compile(r"(?:无|没有|并无|均无|都没有|都无|全无)(?:%s){0,3}$" % _FILLER)
_NEGATION_PREFIX = ("未", "不", "无", "非")
# 被否定的关键词后面用这些连着的关键词，说的是同一件事：「未发现缺失或空白占位」「无遗漏和不完整」
_CONNECTOR_RE = re.compile(r"^[或和及与、,，/／\s]{1,4}$")


def _is_negated(blob: str, start: int, keyword: str) -> bool:
    """``blob[start:]`` 处的这次 ``keyword`` 命中是否处在否定语境里（只看紧前面的文字）."""
    ctx = blob[max(0, start - 12):start]
    if not ctx:
        return False
    if keyword.startswith(_NEGATION_PREFIX):
        if keyword.startswith(("不", "未")) and _DOUBLE_NEGATION_RE.search(ctx):
            return True                           # 「无不符合要求」「无未响应情形」= 没有这个问题
        return bool(_EXPLICIT_NEGATION_RE.search(ctx))
    return bool(_ANY_NEGATION_RE.search(ctx))


def _negation_mask(blob: str) -> dict:
    """全部关键词在 ``blob`` 里的每次命中 → 是否处在否定语境里.

    除了紧前面的否定词，还认「并列承接」：前一个命中已被否定、两者之间只有连接词
    （「未发现缺失或空白占位」里的"空白占位"），后一个说的也是同一件事。
    """
    mask: dict = {}
    prev_neg_end = None
    for m in _ALL_KEYWORDS_RE.finditer(blob):
        start, end = m.span()
        if prev_neg_end is not None and _CONNECTOR_RE.match(blob[prev_neg_end:start]):
            negated = True
        else:
            negated = _is_negated(blob, start, m.group(0))
        mask[start] = negated
        prev_neg_end = end if negated else None
    return mask


# 合规说明行：标题以「…未发现不符合项」这类纯合规表述结尾。原子化会把检查项说明里的
# 「已全部响应，未发现不符合项」也拆成一行（顶层问题行必须被覆盖），它不是修改事项——
# 既不该按表定级，也不该标「待确认」让用户去核对一个没问题的点。
# 三个条件都要满足（见 statement_kind）：标题是纯合规表述（或无问题陈述）；标题和问题描述里没有任何一张表认得的
# 问题措辞（引用里对上不算——引用的常是招标文件的要求原文，如「未提供承诺函的作否决处理」）；
# 问题和引用里没有转折 / 建议 / 待办类标志（「…均已满足，但第 3 页未盖章」仍按问题处理）。
_COMPLIANT_TITLE = re.compile(
    r"(?:未发现(?:任何)?(?:不符合项?|不符合情形|问题|异常|异常情形|违规|违规情形)"
    r"|无不符合项?|没有不符合项?|不存在不符合项?)$"
)
# 无问题陈述行（2026-12-04，38 号复盘实句）：标题本身就是在说这一项没问题——
# 「其余重点项经比对均符合要求」「无★▲*类重点项未响应」「本类重点项总扣分：0 分（无扣分项）」
# 「扣分情况汇总：★条款及否决条款未设扣分分值」。这些行以前被当成 critical（子代理给检查项
# 定了 critical，行继承下来），表外降级后才落到 major。
#   1. 「其余…均符合」；肯定词后面紧跟名词（「其余材料响应情况」「符合性检查」）的不是在说没问题
#   2. 否定词后面的缺失 / 偏离 / 遗漏等直接跟着材料名（「未见偏离表」「未见缺失证明」）说的是缺失，不是没问题
#   3. 总扣分 / 失分为 0
#   4. 招标文件（或某条款）没有设置分值 / 得分项 / 扣分项——否定词在分句开头（「…，未设置任何★项
#      扣分分值」）或前面有主体词（「★条款及否决条款未设扣分分值」）都认
#   5. 标题以肯定式满足声明收尾（「技术规范书已满足项补充说明」）或含「不单独计为不符合项」类自指短语
#      （2026-12-04 生产 a4bb46a3：这样的行被"不符"按表升成 critical，见「已满足项」与「不单独计为」两处）
_NON_ISSUE_TITLE = re.compile(
    r"(?P<rest>^(?:其余|其它|其他|剩余)[^，。；,;]{0,200}?(?:均|皆|全部|都)?"
    r"(?:符合|满足|响应|一致|无误|正常|齐全)(?!性|情况|说明|如下|见|表|页|内容|证明|材料|清单))"
    r"|(?P<negated>^(?:无|没有|不存在|未发现|未见)[^，。；,;]{0,16}"
    r"(?:未响应|未回复|不符合|不符|问题|异常|偏离|偏差|遗漏|扣分项|缺项)(?!表|函|证书|证明|材料|文件|报告|章|单|书|页))"
    r"|(?P<zero>[^，。；,;\d]{0,12}(?:总)?(?:扣分|扣分合计|失分)[^，。；\d]{0,8}(?:为|是|合计)?\s*[：:=]*\s*0\s*(?:分|项))"
    r"|(?P<noscore_clause>(?:^|[，,；;：:])(?:因此|故|所以)?(?:(?:招标文件|条款|项|重点项|评分项|评审因素)[^，。；,;]{0,24})?"
    r"(?:未设|不设|未设置|无)[^，。；,;]{0,10}(?:分值|得分项|扣分项))"
    r"|(?P<noscore_subject>(?:招标文件|条款|项|重点项|评分项|评审因素)[^，。；,;]{0,24}"
    r"(?:未设|不设|未设置|无)[^，。；,;]{0,10}(?:分值|得分项|扣分项))"
    # 「…等评分点未加★标识，不属本次重点项（加星项）扣分范畴」：某个分句在说"不在本次检查 / 评分的范围内"
    # （分句开头，或标题被截断时问题原文里那一句的后半句）。只认范围是检查 / 评分本身的——
    # 「不属于形式瑕疵范畴」是在说严重程度，不是范围
    r"|(?P<outofscope>(?:^|[，,；;：:])[（(]?(?:不属|不属于|不在|不计入|不纳入|不涉及)[）)]?[：:]?\s*"
    r"(?:(?:本次|本类|本项|该项|此项)[^，。；,;]{0,10}|(?:重点项|评分|得分|扣分|评审|核查|检查|评分标准)[^，。；,;]{0,10})"
    r"(?:范畴|范围))"
    # 「技术规范书已满足项补充说明」（2026-12-04 生产 a4bb46a3）：标题以肯定式满足声明收尾——
    # 主语 + 「已满足（项）」+ 至多一小段补充。尾部出现转折 / 问题词（「…已满足但未盖章」）由后面的
    # 问题措辞与转折检查兜住；「不单独计为不符合项」这类自指短语在标题任何位置出现都算在说"这不是问题"。
    r"|(?P<stated>^[^，。；,;]{0,24}已满足项?[^，。；,;]{0,12}$)"
    r"|(?P<meta>不单独计为不符合项?|不计为不符合项?|不构成不符合项?|不作为不符合项?|不判定为)"
    # 肯定性结论（2026-12-05，给 A004 加表时回放抓到）：原子化把说明里逐项核对的结论也拆成了行——
    # 「项目地点、工程概况、监测服务内容与招标文件一致」「报价人名称与营业执照…完全一致」「…算术相符，
    # 全篇仅此一处报价，前后统一」。子代理给整个检查项定了 critical，行继承下来，「与招标文件一致」在清单里
    # 成了严重问题。标题这一句是在肯定地说某几项一致 / 相符：句里不能有否定词（「不完全一致」不是肯定），
    # 后面至多跟一小段补语；有没有问题措辞、转折建议仍由 statement_kind 的另外两个条件把关。
    # 「一致性核对结论」里的"一致"是名词（一致性），不算。
    r"|(?P<asserted>^[^。；;！？!?]{2,80}?(?:逐字|完全|整体|全部|均)?(?:一致|相符|相同|无误)(?![性度化率])(?:[^。；;！？!?]{0,16})$)"
)
# 肯定性结论里不许出现的词：否定（「不完全一致」「一致，未加盖公章」）与转折 / 待办
_ASSERTION_BLOCK_RE = re.compile(r"不|非|未|没|无法|难以")
# 肯定性结论句尾的"没查到问题"：逗号 + 未发现 / 未见 / 无 / 没有 + 至多 12 个字 + 记录 / 情形 / 情况 / 行为
# （只认句尾；「未发现加盖公章」「未提供查询记录」这类不是在说没问题）
_POSITIVE_TAIL_RE = re.compile(
    r"[，,][ \t]*(?:未发现|未见|无|没有|不存在)[^，。；,;]{0,12}(?:记录|情形|情况|行为)[ \t]*[。．!]?$"
)
# 无问题陈述的主语：句子第一个分句说的就是没问题的那一批 / 那一项。命中的分句不在句首时，句子必须以这些词
# 开头，而且命中之前的部分里没有问题措辞 / 转折建议——「投标函未按要求填写落款，总扣分 0 分」不是无问题陈述
_NO_ISSUE_OPENER = re.compile(
    r"^(?:其余|其它|其他|剩余|无|没有|不存在|未发现|未见|(?:本类|本章|本项|该类)?(?:总)?扣分|扣分情况|失分"
    r"|招标文件|条款|第[一二三四五六七八九十百\d]+章|不属|不属于|不在|不计入|不纳入|不涉及)"
)
# 汇总行自己没扣分、但点了废标 / 否决风险的条数（「总扣分：0 分；废标风险项：1 项」）：
# 不是无问题陈述——按原样留在清单里，免得它引用的那一项在别处被滤掉之后没人看得见
_RISK_COUNT_RE = re.compile(r"(?:废标|否决|无效投标|拒绝)[^，。；\n]{0,6}风险[^，。；\n]{0,8}[1-9１-９]")
# 无问题陈述里本来就会说到"扣分""分值"：认这类行时先把它们摘掉再找问题措辞
_SCORING_WORDS_RE = re.compile(r"扣[一二三四五六七八九十0-9.]*分|失分|得分项|分值")
_TITLE_TAIL_PUNCT = re.compile(r"[。．.!！；;，,\s]+$")
_TITLE_TRUNCATED_MARK = ("…", "...")
# 「须 / 需要」不认「无须 / 无需 / 不需要」；「仍」只在后面跟着「未 / 无法 / 存在…」时才算
# （「总扣分仍为 0 分」不是待办）。
_ISSUE_MARKERS = re.compile(
    r"但|然而|不过|却未|却仍|却没有|却将|除[^，。；,;]{1,12}外"
    r"|建议|(?<!不)需要|(?<!无)须|应当|应该|应予|需[补核完整改注说明确进]"
    r"|无法|未能|尚未|仍(?:未|无法|不能|存在|缺|有|不见)|待[补确核完改提明]"
)


def has_issue_phrase(text_value: Any) -> bool:
    """文本里有没有任何一张判定表认得的「问题措辞」（不在否定语境里）."""
    blob = re.sub(r"[\*`_]+", "", str(text_value or ""))
    return any(not negated for negated in _negation_mask(blob).values())


def _no_issue_hit(sentence: str) -> Optional[re.Match]:
    """这句话是不是无问题陈述（_NON_ISSUE_TITLE）；不是返回 None.

    命中在句首的（「其余…均符合」「无★类重点项未响应」）直接算；命中在后半句的
    （「…等评分点未加★标识，不属…范畴」「…，未设置任何★项扣分分值」）要求句子以无问题陈述的主语开头，
    且命中之前没有问题措辞 / 转折建议。
    """
    # 肯定性结论后面跟一个"没查到问题"的尾巴（「查询对象与投标人名称一致，未发现失信记录」
    # 「…相符，无违法违规行为」，2026-12-05 给 B001 加截图核对时补）：尾巴说的也是没问题，只是里面的
    # "未 / 无"会让肯定性结论整句被否定词否掉。先把尾巴摘掉再认；尾巴自己带着问题措辞的
    # （「，未提供查询记录」）不摘——那一句是问题。
    tail = _POSITIVE_TAIL_RE.search(sentence)
    if tail and not has_issue_phrase(tail.group(0)):
        sentence = sentence[:tail.start()]
    hit = _NON_ISSUE_TITLE.search(sentence)
    if hit is None:
        return None
    if hit.group("asserted") and (
        _ASSERTION_BLOCK_RE.search(hit.group("asserted")) or _ISSUE_MARKERS.search(hit.group("asserted"))
    ):
        return None
    if hit.start() > 0 and not _NO_ISSUE_OPENER.match(sentence):
        return None
    lead = sentence[:hit.start()]
    # 这类句子里本来就有"扣分 / 分值"（「扣分情况汇总：…」）：和后面查问题措辞一样先摘掉
    lead = _SCORING_WORDS_RE.sub("", lead)
    if lead and (has_issue_phrase(lead) or _ISSUE_MARKERS.search(lead)):
        return None
    return hit


def statement_kind(title: Any, problem: Any, source_quote: Any) -> Optional[str]:
    """这一行是否只是「说明某处没问题」，而不是一个需要修改的问题.

    返回 "compliant"（标题以纯合规表述结尾）/"non_issue"（无问题陈述）/ None。
    三个条件都要满足，缺一个就按普通行走判定表：
    1. 标题是纯合规表述（「…未发现不符合项」）或无问题陈述（见 _NON_ISSUE_TITLE）；标题落库时被截断，
       就看问题原文里以它开头的那一句的完整形式（「其余信息（…）在身份证、毕业证…之间均一致，未发现问题」）；
    2. 标题和问题描述里没有任何一张表认得的问题措辞——按**全部判定表的关键词并集**查，不只查本检查项的表
       （「承诺函未按要求盖章」只在 A009 的表里，出现在 B001 的行里同样是问题，不能因为本表没有这个词就当合规；
       纯话题名词不算，见 _TOPIC_NOUNS；无问题陈述里的"扣分 / 分值"也不算）；
    3. 问题和引用里没有转折 / 建议 / 待办类标志（「…均已满足，但第 3 页未盖章」仍按问题处理）。
    引用里对上判定表不算（第 2 条不看引用）：引用的常是招标文件的要求原文，如「未提供承诺函的作否决处理」。
    """
    t = _TITLE_TAIL_PUNCT.sub("", str(title or ""))
    problem_text = str(problem or "")
    hit = hit_in = None
    if _COMPLIANT_TITLE.search(t):
        kind = "compliant"
    else:
        candidates = [(t, "title")]
        if t.endswith(_TITLE_TRUNCATED_MARK):
            # 标题 = 那一条说明的前 40 字：决定性的半句（「…之间均一致，未发现问题」）在后半句里。
            # 只认问题原文里以它开头的那一句——不拿别的句子来给这一行开脱
            continued = continued_sentence(t, problem_text)
            if continued:
                candidates.append((continued, "continuation"))
        for candidate, where in candidates:
            hit = _no_issue_hit(candidate)
            if hit:
                hit_in = where
                break
        if hit is None:
            return None
        kind = "non_issue"
    t_for_check, p_for_check = t, problem_text
    if hit is not None and hit.group("negated"):
        # 「无★▲*类重点项未响应」：标题自己这句就是在说"没有未响应的"，它里面的"未响应"不算问题措辞
        phrase = hit.group(0)
        if hit_in == "title":
            t_for_check = t[:hit.start()] + t[hit.end():]
        else:
            # 承接句里命中的：标题的可见部分里没有这句完整的话（有就先在标题上命中了），只从问题原文里摘掉
            p_for_check = problem_text.replace(phrase, "\n", 1)
    blob = f"{t_for_check}\n{p_for_check}"
    if kind == "non_issue":
        blob = _SCORING_WORDS_RE.sub("", blob)
    if has_issue_phrase(blob):
        return None
    if _ISSUE_MARKERS.search(f"{problem_text}\n{source_quote or ''}"):
        return None
    if _RISK_COUNT_RE.search(f"{t}\n{problem_text}"):
        return None
    return kind


def is_compliant_statement(title: Any, problem: Any, source_quote: Any) -> bool:
    """这一行是否只是「说明某处没问题」（合规说明行或无问题陈述），见 statement_kind."""
    return statement_kind(title, problem, source_quote) is not None


@dataclass(frozen=True)
class SeverityTable:
    """一个检查项编译好的判定表."""

    rule: str
    check_item: str                                          # 判定表里的键名（规则文档里的检查项名）
    symptoms: tuple                                          # ((Symptom, 正则)…)，顺序即优先级
    max_severity: str = CRITICAL                             # 该检查项的严重度上限（"只能人工确认"的检查项为 major）

    def cap(self, severity: Any) -> str:
        """超过上限的降到上限（keep / 未知等级原样返回）."""
        s = str(severity or "")
        if s in _RANK and _RANK[s] > _RANK[self.max_severity]:
            return self.max_severity
        return s


def _compile(rule: str, check_item: str, table: tuple) -> SeverityTable:
    symptoms, max_severity = table
    assert symptoms[-1].match == (), f"{rule}/{check_item}：判定表必须以兜底行结尾"
    return SeverityTable(
        rule=rule, check_item=check_item, max_severity=max_severity,
        symptoms=tuple((s, re.compile("|".join(s.match)) if s.match else None) for s in symptoms),
    )


_COMPILED: dict[str, dict[str, SeverityTable]] = {
    rule: {item: _compile(rule, item, table) for item, table in items.items()}
    for rule, items in SEVERITY_TABLES.items()
}

# 全部判定表的关键词并集（长的在前）：只用来认合规说明行，见 has_issue_phrase。
# 剔除纯话题名词——合规说明里本来就会说到它们（A009 的标题必带「否决条款」，E001 的合规说明会说
# 「加盖公章及财务章」）；它们在自己那张表里照常参与匹配，只是不拿来否决「合规说明」。
# 正则型的 symptom 也在并集里：它们主体词与结论词之间不许跨句读、不许跨否定词（A004 加表时回放抓到
# 「资格项有效期检查未发现不符合项」被"有效期…不符"当成问题措辞，别的规则 5 条合规说明行因此不再成立），
# 约束见 _a004_symptoms 里的 g / gc / gq。
_TOPIC_NOUNS = {
    "否决", "废标", "合同章", "财务章", "业务章", "部门章",
    # A004 的联系信息类词：合规说明里本来就会说到它们（「邮编与营业执照一致」）
    "邮编", "邮政编码", "地址", "电子邮件", "传真", "联系电话", "联系信息", "联系方式", "联系人", "提交状态",
    "补遗",
    # B001 截图核对的话题名词：合规说明里会说「截图为完整结果页、不是网站首页」，本身不是问题措辞
    "网站首页", "查询入口",
}

_ALL_KEYWORDS_RE = re.compile("|".join(sorted(
    {kw for items in _COMPILED.values() for t in items.values() for s, _ in t.symptoms for kw in s.match}
    - _TOPIC_NOUNS,
    key=len, reverse=True,
)))


def table_for(rule_code: Any, check_item: Any) -> Optional[SeverityTable]:
    """该规则 + 检查项的判定表；规则没有表、或表里没有这个检查项 → None（维持现状）."""
    rule = _rule_key(rule_code)
    if rule not in SEVERITY_TABLES:
        return None
    name = _table_item_name(rule, check_item)
    return _COMPILED[rule][name] if name else None


_SEAL_CRITICAL_TERMS = frozenset({
    "未按要求签署",
    "未按要求盖章",
    "未加盖",
    "未盖章",
    "未签章",
    "未签字",
})


def match_symptom(
    table: SeverityTable,
    text_value: Any,
    *,
    ignore_seal_terms: bool = False,
) -> Symptom:
    """文本按顺序匹配判定表的第一条 symptom（只要 Symptom 时用）."""
    return match_symptom_detail(table, text_value, ignore_seal_terms=ignore_seal_terms)[0]


def match_symptom_detail(
    table: SeverityTable,
    text_value: Any,
    *,
    ignore_seal_terms: bool = False,
) -> tuple[Symptom, Optional[str]]:
    """文本按顺序匹配判定表的第一条 symptom，并返回命中的关键词（落到兜底行时为 None）.

    匹配文本 = 清单行的标题 + 问题 + 引用（调用方拼好传入），去掉 markdown 强调标记。
    处在否定语境里的命中不算（见 _is_negated）：一条 symptom 的全部命中都被否定，就当它没命中。
    ignore_seal_terms=True（任务未勾选 E001）时，跳过签字/盖章类触发词。
    表里最后一个 symptom 是兜底行（没有 match），所以总有返回。

    关键词记到清单行上（severity_table_keyword）：表把等级改了时能直接看出是哪个词改的，
    调表时按它统计（38 号复盘里「一般」「轻微」被"不一致"升成 critical 的那类）。
    """
    blob = re.sub(r"[\*`_]+", "", str(text_value or ""))
    mask = _negation_mask(blob)
    for s, pattern in table.symptoms:
        if pattern is None:
            return s, None
        if ignore_seal_terms and s.seal:
            continue
        for m in pattern.finditer(blob):
            if ignore_seal_terms and m.group(0) in _SEAL_CRITICAL_TERMS:
                continue
            negated = mask.get(m.start())
            if negated is None:
                negated = _is_negated(blob, m.start(), m.group(0))
            if not negated:
                return s, m.group(0)
    return table.symptoms[-1][0], None               # 理论上到不了：兜底行总在最后


def resolve_severity(
    rule_code: Any,
    check_item: Any,
    text_value: Any,
    *,
    title: Any = None,
    problem: Any = None,
    source_quote: Any = None,
    ignore_seal_terms: bool = False,
) -> dict:
    """按判定表给一条清单行定级；没有表也没有合规/无问题陈述返回 {source: None}（维持现状）.

    text_value 是判定用的全文（标题 + 问题 + 引用）；title / problem / source_quote 单独传，
    用来认「合规说明行 / 无问题陈述行」——不传就不认（一律按 text_value 匹配）。
    这类陈述行对没有判定表的规则同样认（38 号复盘：守卫只盖了四条有表的规则）。

    source：
    - "table"               对上了表里某条有措辞的 symptom（不在否定语境里）：level 是表定的等级或是 "keep"（不动），
                             confirm 表示要人工核对；keyword 是命中的词；
    - "compliant_statement"  合规说明行 / 无问题陈述行（见 statement_kind）：按 minor 列出、不标待确认；
    - "table_unmatched"      该检查项有表、措辞一条都没对上 → 待确认，等级不动（keyword 为 None）。
    max_severity 是该检查项的严重度上限，几种来源都适用。
    """
    table = table_for(rule_code, check_item)
    if statement_kind(title, problem, source_quote) is not None:
        matched = keyword = None
        if table is not None:
            matched, keyword = match_symptom_detail(table, text_value, ignore_seal_terms=ignore_seal_terms)
        return {
            "matched": matched,
            "keyword": keyword,
            "level": MINOR,
            "confirm": False,
            "source": "compliant_statement",
            "max_severity": MAJOR,
        }
    if table is None:
        return {"matched": None, "keyword": None, "level": None, "source": None}
    s, keyword = match_symptom_detail(table, text_value, ignore_seal_terms=ignore_seal_terms)
    return {
        "matched": s,
        "keyword": keyword,
        "level": s.level,
        "confirm": s.confirm,
        "source": "table" if s.match else "table_unmatched",
        "max_severity": table.max_severity,
    }


def severity_kinds(rule_code: Any, check_item: Any) -> list[str]:
    """该检查项判定表里声明了哪几种实质严重度（critical / major / minor）——验收用.

    needs_confirmation 是独立布尔字段、不是严重度取值，不计入；keep（不动）也不计。
    """
    table = table_for(rule_code, check_item)
    if table is None:
        return []
    return sorted(
        {s.level for s, _ in table.symptoms if s.match and s.level in _RANK} | {table.max_severity},
        key=_RANK.get,
    )
