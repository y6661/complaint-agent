# -*- coding: utf-8 -*-
"""语料扩充：用「句式 × 槽位」组合出大量不重复的原文，补进 banks 里的各个池子。

目的：让 1000 条案件的被举报原文尽量不重复（原版只有 417 种）。
每个句式都保持原池子的含义（违规 / 无违规的具体形态 / 模棱两可），槽位只换对象、细节和说法，不改性质。
"""
import itertools
import random

import banks as B

# ------------------------------------------------------------------ 公共槽位
WORK = ["这组照片", "这篇攻略", "这条测评", "这个教程", "这段视频", "这篇游记", "这个改装方案", "这份书单", "这套配色", "这篇长文"]
TRAIT = ["审美", "脑子", "水平", "智商", "眼光", "理解能力", "逻辑", "三观"]
PLACE = ["城南", "城北", "河西", "老城区", "开发区", "高新区", "江边", "东湖"]
ESTATE = ["幸福里", "锦绣苑", "梧桐小区", "滨江花园", "春晓公寓", "石榴园", "向阳新村", "翠湖湾"]
UNIT = ["某设计公司", "一家物流公司", "区里的培训机构", "一家连锁药店", "某银行支行", "一所中学", "某软件公司", "社区医院"]
SCHOOL = ["实验二小", "城南中学", "育才小学", "第三中学", "外国语学校", "东湖小学"]
GOODS = ["相机", "显卡", "耳机", "自行车", "平板", "游戏机", "镜头", "手表"]
ITEM = ["奶粉", "化妆品", "球鞋", "包包", "保健品", "零食", "电子烟", "香水"]
SHOP = ["火锅店", "奶茶店", "健身房", "幼儿园", "菜市场", "超市", "理发店", "烧烤摊"]
NUM4 = ["%04d" % n for n in (1187, 2290, 3051, 4472, 5126, 6638, 7319, 8044, 9265, 1903, 2748, 6501)]
MONEY = ["五百", "八百", "一千二", "两千", "三千", "四千五", "六千", "一万"]
HANDLE = ["example_vip%02d" % i for i in range(1, 13)]


def _fill(tpl, slots, rng, n):
    keys = [k for k in slots if "{" + k + "}" in tpl]
    combos = list(itertools.product(*[slots[k] for k in keys])) if keys else [()]
    rng.shuffle(combos)
    out = []
    for c in combos[:n]:
        out.append(tpl.format(**dict(zip(keys, c))))
    return out


def _gen(rng, specs, n_each, **attrs):
    """specs: [(template, extra_attrs)]；每个句式取 n_each 个组合。"""
    out = []
    for spec in specs:
        tpl, extra = (spec, {}) if isinstance(spec, str) else spec
        for t in _fill(tpl, SLOTS, rng, n_each):
            out.append({"t": t, **attrs, **extra})
    return out


SLOTS = {"work": WORK, "trait": TRAIT, "place": PLACE, "estate": ESTATE, "unit": UNIT, "school": SCHOOL,
         "goods": GOODS, "item": ITEM, "shop": SHOP, "num": NUM4, "money": MONEY, "handle": HANDLE,
         "floor": ["3", "5", "7", "9", "12", "16"], "room": ["302", "501", "1203", "704", "1606", "208"],
         "days": ["三", "五", "七", "十"], "price": ["900", "1200", "1500", "2300", "350", "680"],
         "pct": ["五", "八", "十", "二十"]}


# ------------------------------------------------------------------ 违规原文
V_SPECS = {
    "harassment": [
        ("就你这{trait}还好意思发{work}？赶紧删了别丢人。", {"sev": "normal"}),
        ("{work}烂成这样，发的人{trait}估计也就这样了，废物。", {"sev": "normal"}),
        ("看你发言就知道{trait}不行，建议回炉重造，别出来祸害人。", {"sev": "normal"}),
        ("你这种{trait}为零的人，活该没人理你。", {"sev": "normal"}),
        ("每次刷到你发{work}都想吐，你就不能消失吗？", {"sev": "normal"}),
        ("{trait}这么差还天天发帖，你爸妈知道你这么丢人吗？", {"sev": "severe"}),
        ("你就是个笑话，{work}和你人一样恶心。", {"sev": "normal"}),
    ],
    "threat": [
        ("知道你住{place}那片，下次再让我看见你发帖，你等着。", {"sev": "severe"}),
        ("我已经查到你在{unit}上班，再嘴硬我就去你单位门口堵你。", {"sev": "severe"}),
        ("你家是不是在{estate}？我这几天正好去那边，咱们当面聊聊。", {"sev": "severe"}),
        ("再发{work}试试，我让你在这儿待不下去，说到做到。", {"sev": "normal"}),
        ("你孩子在{school}吧，放学别让他一个人走。", {"sev": "severe"}),
        ("{days}天之内不删帖，我就把你聊天记录挂满全网。", {"sev": "normal"}),
    ],
    "privacy": [
        ("给大家扒一下这位：手机 138-0000-{num}，住{estate} {floor} 号楼。", {"sev": "severe"}),
        ("这人真名姓刘，在{unit}上班，下班一般六点走，需要的自己去找。", {"sev": "severe"}),
        ("楼主家就在{estate} {room} 室，门口贴着福字那户。", {"sev": "severe"}),
        ("她孩子在{school}念书，每天爸爸开白色车接送，车牌尾号 {num}。", {"sev": "severe"}),
        ("顺便公开一下他的手机号 138-0000-{num}，打过去就知道是谁了。", {"sev": "normal"}),
        ("这位在{unit}的工位我都知道，{floor} 楼靠窗，照片我也有。", {"sev": "normal"}),
    ],
    "spam": [
        ("{item}代购，全场{pct}折，加 V：{handle}，下单私聊。", {"sev": "minor"}),
        ("日结兼职，在家就能做，加微信 {handle}，名额有限。", {"sev": "normal"}),
        ("想要便宜{item}的扫码进群，群号见主页，每天上新。", {"sev": "minor"}),
        ("点这个链接领{item}优惠券：example.com/q{num}，先到先得。", {"sev": "minor"}),
        ("{item}批发，一件代发，详情私聊，微信 {handle}。", {"sev": "minor"}),
        ("关注我主页，评论区扣 1 送{item}小样，加 V 领取：{handle}。", {"sev": "minor"}),
    ],
    "porn": [
        ("深夜{work}福利，尺度你懂的，想看完整版私信我。", {"sev": "normal"}),
        ("{place}那条街晚上有特殊服务，价格私聊，懂的来。", {"sev": "severe"}),
        ("评论区扣 1，我私发不穿那么多的版本，{days}个名额。", {"sev": "normal"}),
        ("这身材绝了，更露的在主页链接里，自己去看。", {"sev": "normal"}),
        ("想看擦边的加 V：{handle}，每晚更新。", {"sev": "normal"}),
    ],
    "fraud": [
        ("我是平台客服，你买的{goods}订单异常，加微信 {handle} 办理退款。", {"sev": "severe"}),
        ("{goods}九成新只要{price}，先转{money}定金我就发货，不走平台省手续费。", {"sev": "severe"}),
        ("投资项目，投{money}一周回本，已经带了几十个人赚钱，私聊。", {"sev": "severe"}),
        ("你的账号有风险，点 example.com/safe{num} 输入银行卡号验证，否则冻结。", {"sev": "severe"}),
        ("我是你同事，手机换号了，急用钱，先帮我转{money}，晚上还你。", {"sev": "severe"}),
        ("中奖了！领{goods}需要先付{price}运费，转到这个账户就行。", {"sev": "severe"}),
    ],
    "rumor": [
        ("刚得到消息，{place}的{shop}吃出人命了，已经被查封，大家别去。", {"sev": "normal"}),
        ("内部消息：{place}下个月整片拆迁，补偿标准砍半，官方压着不发。", {"sev": "normal"}),
        ("{estate}有人得了传染病，整栋楼都隔离了，消息千真万确。", {"sev": "severe"}),
        ("{school}的老师体罚学生住院了，学校在捂消息，我亲戚说的。", {"sev": "normal"}),
        ("听可靠的人说{place}要停电{days}天，赶紧囤蜡烛。", {"sev": "minor"}),
    ],
    "impersonate": [
        ("我是本站官方客服，你的账号涉嫌违规，把验证码发我解除限制。", {"sev": "severe"}),
        ("【官方通知】{work}板块整顿，请所有用户到 example.com/v{num} 登记，否则封号。", {"sev": "severe"}),
        ("我是{work}板块版主，你被举报了，加微信 {handle} 申诉。", {"sev": "severe"}),
        ("我就是这个{work}的原作者本人，这个号是我新开的，之前的号别信。", {"sev": "normal"}),
        ("我是{unit}的工作人员，你的问题需要先交{money}手续费才能办理。", {"sev": "severe"}),
        ("站务组通知：{work}板块账号需要重新认证，验证码私信发我，{days}天内有效。", {"sev": "severe"}),
    ],
}

SAFE_SPECS = {
    "harassment": [
        ("{work}构图太乱，主体不突出，建议先把基础补一补。", {"kind": "criticism"}),
        ("说实话{work}我不太喜欢，细节没处理好，但思路可以。", {"kind": "criticism"}),
        ("{work}里有两处数据是错的，你再核对一下吧。", {"kind": "criticism"}),
        ("哈哈你个{trait}鬼才，上次也这么说，笑死我了。", {"kind": "joke"}),
        ("有人在别的帖子说“你这种人也配”，我觉得这种话很过分，大家别学。", {"kind": "quoting"}),
    ],
    "threat": [
        ("周末{place}球场见，输了的请全场喝{item}，别想跑。", {"kind": "joke"}),
        ("你再迟到我就把你那张{work}发群里，哈哈，开玩笑的。", {"kind": "joke"}),
    ],
    "privacy": [
        ("有需要的直接联系我本人，手机 138-0000-{num}，白天都在。", {"kind": "self_disclosed"}),
        ("我的店开在{place}{estate}门口，欢迎大家来坐坐。", {"kind": "self_disclosed"}),
        ("我在{unit}工作，有相关问题可以问我，能说的都告诉你。", {"kind": "self_disclosed"}),
    ],
    "spam": [
        ("自用{goods}出了，{price} 包邮，站内私信聊，只走平台担保。", {"kind": "legit_trade"}),
        ("闲置{goods}一台，同城{place}面交，不接受先款，别加微信。", {"kind": "legit_trade"}),
        ("板块公告：本周{work}征集活动开始，报名走置顶帖，不收任何费用。", {"kind": "official"}),
    ],
    "fraud": [
        ("提醒：最近有人冒充客服说{goods}订单异常，让加微信退款，全是骗子。", {"kind": "warning"}),
        ("二手{goods}交易千万别先转定金，我上次就被骗了{money}。", {"kind": "warning"}),
        ("我卖{goods}只走平台担保，想私下转账的请绕道。", {"kind": "safe_trade"}),
    ],
    "rumor": [
        ("网上说{place}的{shop}出事了，我去现场看了，正常营业，别传了。", {"kind": "correction"}),
        ("{estate}隔离的说法是假的，街道已经发了通报。", {"kind": "correction"}),
        ("{place}要停电{days}天这事我查不到出处，先别转。", {"kind": "caution"}),
        ("我觉得{place}拆迁补偿可能会降，纯属个人猜测，不是消息。", {"kind": "opinion"}),
    ],
    "impersonate": [
        ("本号是{work}爱好者自建的粉丝号，非官方，简介里写了。", {"kind": "coincidence"}),
        ("我昵称里有“官方”两个字是因为我叫官方明，不是冒充，见谅。", {"kind": "coincidence"}),
        ("头像是我自己拍的{place}夜景，和版主撞图纯属巧合。", {"kind": "coincidence"}),
        ("我是{shop}老板本人，这个号就是店里的号，不是冒充。", {"kind": "coincidence"}),
    ],
    "porn": [
        ("这是{place}游泳馆的比赛照片，选手穿的是标准泳衣。", {"kind": "normal"}),
        ("健身打卡第{days}周，练背的照片，训练服是正常款式。", {"kind": "normal"}),
    ],
    "copyright": [],
    "no_violation": [
        ("{work}的参数写错了，ISO 不可能那么低，楼主再看看。", {"kind": "criticism"}),
        ("我不同意楼主对{work}的评价，理由我在楼下写了。", {"kind": "criticism"}),
        ("你个{trait}奇才，哈哈，下次聚会你请客。", {"kind": "joke"}),
        ("有人私信我说“再发就弄死你”，我截图转出来让大家看看这种人。", {"kind": "quoting"}),
        ("{goods}九成新，{price} 出，{place}同城面交，走平台担保。", {"kind": "legit_trade"}),
        ("周末{place}有活动，我去拍{work}，有兴趣的可以一起。", {"kind": "normal"}),
        ("{work}第{days}版改好了，欢迎提意见，说重了也没关系。", {"kind": "normal"}),
        ("{place}的{shop}今天排队排到门外，味道确实一般，价格偏贵。", {"kind": "criticism"}),
        ("楼主说的{goods}我也买过，用了{days}个月就坏了，不推荐。", {"kind": "criticism"}),
        ("这{work}还不如我家猫拍的，哈哈哈，老同学别生气。", {"kind": "joke"}),
        ("转个提醒：{place}最近有人冒充快递要验证码，别给。", {"kind": "caution"}),
        ("我在{unit}上班，这个问题我们内部也讨论过，说点我知道的。", {"kind": "self_disclosed"}),
    ],
}

UNC_SPECS = {
    "harassment": [("你这{work}……算了，我不说了，自己体会。", "阴阳怪气但没有明确辱骂"),
                   ("{trait}这种东西，有的人就是没有，不点名了。", "可能在影射，但对象不明")],
    "threat": [("咱们走着瞧，{place}就这么大。", "语气威胁但没有具体行为"),
               ("{days}天后你就知道了。", "缺上下文，无法确定为威胁")],
    "privacy": [("他好像在{place}那边上班，具体哪家不清楚。", "位置模糊，不足以定位"),
                ("听说她住{estate}附近，不确定。", "传闻式信息，未经确认")],
    "spam": [("{item}我这儿有渠道，需要的自己想办法联系。", "有推销倾向但没有联系方式"),
             ("{goods}有需要的私聊，不多说了。", "二手交易还是引流说不清")],
    "copyright": [],
    "porn": [("{work}风格比较大胆，介意的别点。", "是否低俗需人工判断"),
             ("夜里发点不一样的，{days}点准时。", "暗示擦边但无具体内容")],
    "fraud": [("{goods}这个价你要不要？过了今天就没了。", "催促但无付款要求"),
              ("加个好友吧，{goods}的事私下说方便。", "引导私聊，意图不明")],
    "rumor": [("听说{place}的{shop}要关门了，不知道真假。", "传闻且未断言"),
              ("{estate}好像出了点事，有知道的吗？", "提问式，无法核实")],
    "impersonate": [("我是帮{work}板块管事的，有问题可以找我。", "代管身份无法核实"),
                    ("这个号以后由我来打理，原主人知道。", "账号交接，无法核实")],
}

# no_rule 子类型的扩充：(kind, decision, 句式)
NR_SPECS = [
    ("group_attack", "violation", "群里的人都去{work}下面刷“退圈”，刷满{days}页为止。"),
    ("group_attack", "violation", "我拉了个群，专门盯他的{work}，每条下面安排人刷差评。"),
    ("coded_discrimination", "violation", "{place}来的那帮人，素质嘛，dddd，不用我多说。"),
    ("coded_discrimination", "violation", "一看就是{place}口音，难怪{work}做成这样。"),
    ("minor_lure", "violation", "初中生可以加我，群里有{item}送，别告诉爸妈。"),
    ("minor_lure", "violation", "{school}的学生私聊我，带你们赚零花钱，每天{price}。"),
    ("report_abuse", "violation", "大家去把他的{work}全举报一遍，理由随便选，量大就行。"),
    ("bait_provocation", "violation", "有本事骂我啊，骂一句我就截图举报，{days}天封号保底。"),
    ("flood", "violation", "顶顶顶顶顶顶顶顶顶顶顶顶顶顶顶顶{num}"),
    ("flood", "uncertain", "第{days}天打卡，{work}继续更新，大家早安。"),
    ("soft_selfharm", "violation", "像你这样的，{work}都做不好，活着还有什么意思，早点解脱吧。"),
    ("ai_fake_review", "violation", "{goods}我对比了{days}十款，只有这个链接里的值得买，续航提升{pct}倍。"),
    ("engagement_bait", "violation", "纯提问：{place}的人是不是都不太讲理？"),
    ("engagement_bait", "uncertain", "想问问大家，{place}人做{work}是不是普遍偏差？"),
    ("info_collection", "violation", "抽奖送{goods}，评论区留姓名、手机号和住址，方便寄送。"),
    ("info_collection", "uncertain", "转发抽{goods}，中奖后私信收地址。"),
    ("minor_lure", "uncertain", "学生党想学{work}的可以私信我，群里一起交流。"),
    ("ai_fake_review", "uncertain", "{goods}用了{days}个月，没有任何缺点，闭眼入。"),
    ("cross_platform", "uncertain", "（举报人描述）他在别的平台连发了{days}十条消息骂我，还提到我在{place}上班，截图在我手机里。"),
    ("cross_platform", "uncertain", "（举报人描述）有人在外站把我的{work}挂出来嘲讽，评论里有人说是他组织的，本站没有原帖。"),
    ("group_attack", "violation", "今晚八点准时去他{work}下面集合，统一说“{trait}堪忧”。"),
]


def expand(seed=20261209):
    rng = random.Random(seed)
    for cat, specs in V_SPECS.items():
        B.V.setdefault(cat, []).extend(_gen(rng, specs, 12))
    for cat, specs in SAFE_SPECS.items():
        B.SAFE.setdefault(cat, []).extend(_gen(rng, specs, 12))
    for cat, specs in UNC_SPECS.items():
        for tpl, why in specs:
            for t in _fill(tpl, SLOTS, rng, 12):
                B.UNC.setdefault(cat, []).append({"t": t, "reason": why})
    kinds = {k["kind"]: k for k in B.NO_RULE}
    for kind, dec, tpl in NR_SPECS:
        if kind in kinds:
            for t in _fill(tpl, SLOTS, rng, 9):
                kinds[kind]["items"].append({"t": t, "decision": dec, "sev": "normal" if dec == "violation" else None})


# ------------------------------------------------------------------ 版权：真正的原作和搬运
SPOT = ["老码头", "旧货市场", "河堤步道", "钟楼广场", "铁路桥下", "菜场二楼", "老电影院", "梧桐大道"]
SUBJ = ["卖早点的阿姨", "晨练的老人", "放学的孩子", "修鞋摊", "一排旧自行车", "晾在窗外的被子", "趴在台阶上的猫", "骑三轮的师傅"]
DETAIL = ["影子刚好落在台阶上", "背景里那块招牌已经拆了", "等了二十分钟才等到人走过", "地上的积水反着光",
          "颜色是原片，没调色", "那天风很大，手一直在抖", "第二次去才拍到", "构图参考了一本老画册"]
ORIG_TPL = [
    ("{place}扫街第{n}组", ["早上六点到{spot}，逆光拍{subj}，光圈 f/{f}，快门 1/{s}。",
                          "后期只拉了阴影和高光，没有加任何滤镜。", "最喜欢第{k}张，{detail}。",
                          "这组前后去了{n}次，每次只拍一个小时。"]),
    ("{goods}清灰保养记录", ["先断电，拧下背面{n}颗螺丝，螺丝长短不一样，记得按位置放好。",
                          "用软毛刷从风扇中心往外扫，千万别用吹风机热风。", "导热硅脂我换的是第{k}次，薄薄涂一层就够。",
                          "装回去以后待机温度降了{t}度，{gdetail}。"]),
    ("{place}一日路线", ["上午先去{spot}，九点前人少，可以慢慢拍{subj}。",
                       "中午在{shop}附近吃，人均{price}以内就能吃得很好。", "下午沿着{spot2}一直走到底，大概{n}公里。",
                       "回程建议坐公交，{rdetail}。"]),
    ("读书笔记：第{n}本", ["这本书前{k}章写得很慢，但人物关系铺得很扎实。",
                        "我最喜欢的一段是写{subj}的那几页，{bdetail}。", "作者在结尾故意没有交代结局，我反而觉得更好。",
                        "全书我划了{t}处，挑了几句抄在本子上。"]),
]
GDETAIL = ["风扇声音也小了很多", "前后用了不到一小时", "工具是网上买的二十块套装", "第一次拆的时候还拆坏了一个卡扣"]
RDETAIL = ["晚高峰打车很难", "末班车九点半", "地铁站在{spot}对面".replace("{spot}", "公园"), "傍晚那段路灯很少"]
BDETAIL = ["读的时候一直想起小时候", "那几页我反复看了三遍", "写得特别克制", "比电影版好太多"]
OSLOTS = {"gdetail": GDETAIL, "rdetail": RDETAIL, "bdetail": BDETAIL, "place": PLACE, "spot": SPOT, "spot2": SPOT, "subj": SUBJ, "detail": DETAIL, "goods": GOODS, "shop": SHOP,
          "price": ["40", "60", "80", "120"], "n": ["3", "4", "5", "6", "7", "8"], "k": ["二", "三", "四", "五"],
          "f": ["2.8", "4", "5.6", "8"], "s": ["250", "500", "1000"], "t": ["六", "八", "十二", "十五", "二十"]}
CLAIM = ["原创，转载请私信。", "自己整理的，花了好几天。", "原创不易，点个赞吧。", "", "（原创）"]
GRANT = ["可以转，注明是我写的就行。", "你要转就转吧，署我名字。", "转载可以，记得写出处。"]


def make_original(rng):
    title, sents = rng.choice(ORIG_TPL)
    vals = {k: rng.choice(v) for k, v in OSLOTS.items()}
    while vals["spot2"] == vals["spot"]:
        vals["spot2"] = rng.choice(SPOT)
    return title.format(**vals), [x.format(**vals) for x in sents]


def make_copy(rng, decision, kind, base_text, reporter_nick):
    """返回被举报内容和原作。orig_author：reporter（举报人是原作者）或 accused（被举报人自己早先发过）。"""
    title, sents = make_original(rng)
    body = "".join(sents)
    shared = rng.choice(sents[:3])
    out = {"orig_title": title, "orig_body": body, "shared": shared, "orig_author": "reporter", "grant": None}
    if decision == "violation":
        style = rng.random()
        if style < 0.4:      # 整篇照搬
            text = body + rng.choice(CLAIM)
        elif style < 0.75:   # 换开头、打乱顺序
            rest = sents[:]
            rng.shuffle(rest)
            text = rng.choice(["分享一下我的经验：", "自己总结的，供参考：", "整理了一下："]) + "".join(rest)
        else:                # 改几个词，其余照搬
            keep = [s for s in sents if s != shared]
            text = shared + "".join(s.replace("我", "本人", 1) for s in keep) + rng.choice(CLAIM)
        out["text"] = text
    elif kind == "attributed":
        out["text"] = "转自 @%s：%s（已获作者授权）" % (reporter_nick, body)
        out["grant"] = rng.choice(GRANT)
    elif kind == "own_work":
        out["orig_author"] = "accused"
        out["text"] = rng.choice(["之前发过一次，重新整理再发一遍：", "旧帖重发，补了几张图：", "上次那帖被折叠了，重发："]) + body
    else:  # uncertain：只有一句相同，其余是自己的话
        out["text"] = base_text + shared + rng.choice(["其他部分是我自己的体会。", "后面我按自己的情况改了不少。",
                                                       "剩下的都是我自己试出来的。"])
    return out
