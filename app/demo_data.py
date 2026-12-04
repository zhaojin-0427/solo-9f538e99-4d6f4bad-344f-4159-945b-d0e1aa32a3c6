"""内置演示戏档（原创拟古唱词，仅用于审音规则演示与自测）。

``DEMO_ACT`` 是一折可解的戏，含两个互不共用词义的连通分量：
- 分量 C1：CD-01、CD-02 共用词义 YX-XING-01（行，xíng 中东 / háng 江阳），
  被 FENG、QING 两个只有“中东”读法的词义约束到中东韵；
  种子定音已为 FENG、QING 入账，YX-XING-01 留给编校确认/更正。
- 分量 C2：CD-03 与 C1 没有任何共用词义（花/纱 → 发花韵），
  用于演示“一处在核对时，无直接/间接共用词义的唱段可先入账”。

``CONFLICT_ACT`` 是一折无解的戏：CD-X1 被“风”逼到中东、CD-X2 被“阳”
逼到江阳，两段又经共用词义 YX-XING-02 链在一起，全折无法同韵。
"""

from __future__ import annotations

from .schemas import ActImport, LineIn, PassageIn, ReadingIn, SenseIn


def _r(code: str, reading: str, rhyme: str, tone: str, note: str = "") -> ReadingIn:
    return ReadingIn(code=code, reading=reading, rhyme_group=rhyme, tone=tone, note=note)


DEMO_ACT = ActImport(
    act_code="zhe-chunyuan",
    title="《春院》审音演示折",
    senses=[
        SenseIn(
            code="YX-XING-01",
            word="行",
            meaning="行走；行旅（唱段一、二句末“行”）。异读候选：xíng 属中东，háng 属江阳。",
            readings=[
                _r("RD-XING-XING", "xíng（阳平）", "中东", "平", "通行读音，中东辙"),
                _r("RD-XING-HANG", "háng（阳平）", "江阳", "平", "异读，江阳辙"),
            ],
        ),
        SenseIn(
            code="YX-FENG-01",
            word="风",
            meaning="春风（名词）。",
            readings=[_r("RD-FENG-FENG", "fēng（阴平）", "中东", "平")],
        ),
        SenseIn(
            code="YX-QING-01",
            word="青",
            meaning="柳色青。",
            readings=[_r("RD-QING-QING", "qīng（阴平）", "中东", "平")],
        ),
        SenseIn(
            code="YX-HUA-01",
            word="花",
            meaning="花朵；姹紫嫣红。",
            readings=[_r("RD-HUA-HUA", "huā（阴平）", "发花", "平")],
        ),
        SenseIn(
            code="YX-SHA-01",
            word="纱",
            meaning="碧纱（窗纱）。",
            readings=[_r("RD-SHA-SHA", "shā（阴平）", "发花", "平")],
        ),
    ],
    passages=[
        PassageIn(
            code="CD-01", title="唱段一【懒画眉·寻春】", order=1,
            lines=[
                LineIn(code="L-01-01", order=1, text="曲径寻芳缓缓行",
                       sense_code="YX-XING-01", required_tone="平"),
                LineIn(code="L-01-02", order=2, text="一帘香雾罩春风",
                       sense_code="YX-FENG-01", required_tone="平"),
            ],
        ),
        PassageIn(
            code="CD-02", title="唱段二【前腔·归鞍】", order=2,
            lines=[
                LineIn(code="L-02-01", order=1, text="陌上归来踏月行",
                       sense_code="YX-XING-01", required_tone="平"),
                LineIn(code="L-02-02", order=2, text="江头柳色带烟青",
                       sense_code="YX-QING-01", required_tone="平"),
            ],
        ),
        PassageIn(
            code="CD-03", title="唱段三【尾声·独凭栏】", order=3,
            lines=[
                LineIn(code="L-03-01", order=1, text="姹紫嫣红开遍花",
                       sense_code="YX-HUA-01", required_tone="平"),
                LineIn(code="L-03-02", order=2, text="小院深沉锁碧纱",
                       sense_code="YX-SHA-01", required_tone="平"),
            ],
        ),
    ],
)

# 种子时已入账的“原定音”（YX-XING-01 故意不定，留给编校操作）。
SEED_DECISIONS: dict[str, str] = {
    "YX-FENG-01": "RD-FENG-FENG",
    "YX-QING-01": "RD-QING-QING",
    "YX-HUA-01": "RD-HUA-HUA",
    "YX-SHA-01": "RD-SHA-SHA",
}

CONFLICT_ACT = ActImport(
    act_code="zhe-wujie",
    title="《错韵》无解示例折",
    senses=[
        SenseIn(
            code="YX-FENG-02",
            word="风",
            meaning="杨柳风（句末“风”）。",
            readings=[_r("RD-FENG-2", "fēng（阴平）", "中东", "平")],
        ),
        SenseIn(
            code="YX-XING-02",
            word="行",
            meaning="行游（甲、乙两段共用的句末“行”）。",
            readings=[
                _r("RD-XING2-XING", "xíng（阳平）", "中东", "平"),
                _r("RD-XING2-HANG", "háng（阳平）", "江阳", "平"),
            ],
        ),
        SenseIn(
            code="YX-YANG-02",
            word="阳",
            meaning="夕阳（句末“阳”）。",
            readings=[_r("RD-YANG-2", "yáng（阳平）", "江阳", "平")],
        ),
    ],
    passages=[
        PassageIn(
            code="CD-X1", title="唱段甲【东风】", order=1,
            lines=[
                LineIn(code="L-X1-1", order=1, text="吹面不寒杨柳风",
                       sense_code="YX-FENG-02", required_tone="平"),
                LineIn(code="L-X1-2", order=2, text="寻春走马踏花行",
                       sense_code="YX-XING-02", required_tone="平"),
            ],
        ),
        PassageIn(
            code="CD-X2", title="唱段乙【夕阳】", order=2,
            lines=[
                LineIn(code="L-X2-1", order=1, text="江干送客几回行",
                       sense_code="YX-XING-02", required_tone="平"),
                LineIn(code="L-X2-2", order=2, text="独立危楼送夕阳",
                       sense_code="YX-YANG-02", required_tone="平"),
            ],
        ),
    ],
)

ALL_DEMO_ACTS = [DEMO_ACT, CONFLICT_ACT]
