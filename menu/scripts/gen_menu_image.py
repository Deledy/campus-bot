"""把当天食谱生成 AI 海报（1~2 张），供 run_daily.py 每日推送时附带发送。

支持两种生图接口（config.yaml 的 image.style 切换）：
  dashscope —— 阿里云百炼多模态生图（qwen-image）：
      POST {endpoint}
      {"model": ..., "input": {"messages": [{"role": "user", "content": [{"text": prompt}]}]},
       "parameters": {"prompt_extend": true}}
  openai    —— OpenAI 兼容中转站：
      POST {base_url}/images/generations，返回 data[0].url 或 data[0].b64_json

配置在 common/config.yaml 的 image 段，Key 放 common/.env 的 IMAGE_API_KEY；
base_url / Key 留空时回退到 LLM_BASE_URL / LLM_API_KEY。

提示词 = 固定风格模板 STYLE_TEMPLATE + 当天配色 pick_palette() + 菜品外观参考 dish_notes()
+ 当天食谱文字 poster_text()：
  · 版式、字体、背景、菜品写实规范固定不变，保证每天出图风格统一
  · 今日配色按当天菜品关键词从 PALETTE_RULES 里选，只换点缀色/主色
  · 菜名 → 外观描述在 DISH_HINTS 词典里维护，帮助模型把菜画准
  · 生图成功后按 jpeg_quality 压成 JPG（0 = 不压缩）

图片按日期缓存在 menu/data/<bot>/images/<日期>.<扩展名>，同一天不重复花钱；
生图失败只记日志，不影响文字食谱照常发出。

本地手动生成（只存本地，不发群）：
    python menu/scripts/gen_menu_image.py 2026-12-18          # 没缓存就生成
    python menu/scripts/gen_menu_image.py 2026-12-18 --force  # 强制重新生成
    python menu/scripts/gen_menu_image.py --preview           # 只打印完整提示词，不调接口
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import os
import sys
from io import BytesIO
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "common" / "py"))
from common import MENU_DATA_DIR, load_config, load_env, log, today  # noqa: E402

WEEKDAY_CN = "一二三四五六日"
POSTER_MEALS = ["午餐", "晚餐"]
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")

# 天天都有、写出来没有信息量的项：从各餐次折叠到底部「每日标配」一行（与 send_qq.DEFAULT_ITEMS 一致）
DEFAULT_ITEMS = ("馒头", "花卷", "蒸鸡蛋")

# 返校晚餐最多往后找几天（与 run_daily.RESUME_LOOKAHEAD 保持一致）
RESUME_LOOKAHEAD = 8

# ── 固定风格模板 ──────────────────────────────────────────────
# 每次生图都原样带上这一段，只替换 {{title}} / {{date_line}} / {{palette}} /
# {{layout_hint}} / {{dish_notes}} / {{recipe}}。要调整整体风格只改这里。
STYLE_TEMPLATE = """一张竖版中文校园每日食谱海报，2:3 竖版长图（竖构图），奶油米白色纸张纹理背景；海报版式、标题和分区卡片是清爽的手绘风格，菜品图片是写实美食摄影风格；整体暖色柔光、干净整洁、留白充足。

【海报标题与日期（逐字呈现）】
标题：{{title}}
日期：{{date_line}}

【今日配色（严格使用）】
{{palette}}
整张海报只使用上述配色和奶油白底色，不要引入其他大面积颜色。

【固定版式（每次不变）】
1. 顶部：居中是手写感粗体大标题「{{title}}」，下面紧跟一行日期「{{date_line}}」；标题两侧用细线条和小餐具图案装饰。
2. 中间：按餐次自上而下分为若干分区，每个分区用暖色圆角卡片作小标题，只写【食谱文字】里该餐次的名称（该餐次自带日期的，把日期写在同一行、不要换行），分区之间用细线或留白隔开。
3. 每个分区的列数、行数和图片大小严格按下方【分区排布】执行：正餐（午餐/晚餐/周日晚餐）用大图，明日早餐用小图（图片更小、更紧凑）；分区多或菜品多时自动缩小字号与间距，保证全部分区完整放进画面，不裁切、不遗漏。
4. 每道菜都由「菜名文字 + 一幅写实美食图」组成，菜名清晰写在对应图片下方。严格一菜一图：食谱里列出的每道菜都要有自己单独的图片和菜名，不合并、不漏画、不重复；同一道菜在不同餐次出现时也要各自单独画一份；不得出现只有菜名没有图片的孤立文字。
5. 如果食谱文字最后有「每日标配：…」一行，用一行小字写在底部装饰上方，只写文字、不配图。
6. 底部留白处可点缀一两个简单的碗、勺子、叶子小图案，不写其他文字。

【分区排布（严格执行）】
{{layout_hint}}

【菜品写实规范（每次统一）】
每道菜都是写实美食摄影风格的独立小图，看起来真实、新鲜、令人有食欲：45° 俯拍，暖色侧逆光，柔和自然高光与轻微浅景深；盛放在白色或浅米色陶瓷盘、碗、小碟里，摆在统一的浅米色桌面或亚麻餐布上，带自然投影；酱汁油润有光泽、热菜冒着淡淡热气、食材纹理清晰（米饭粒粒分明、肉皮油亮、青菜翠绿）；每幅图的尺寸、视角、光线和摆盘风格保持一致；只画下方食谱里列出的菜，主食也要画成对应实物（米饭画一碗白米饭、馒头画松软的白馒头），不画食谱以外的任何菜品。

【菜品外观参考（只用于画面，严禁把描述文字写到海报上）】
{{dish_notes}}

【文字硬性要求】
海报上只允许出现【海报标题与日期】和下方【食谱文字】中的中文，必须逐字准确、清晰可读、笔画完整；不得错字、漏字、改字、多字；不要出现英文、乱码、水印、logo、二维码、人物。

【食谱文字（逐字呈现）】
{{recipe}}"""

# ── 菜名 → 外观描述词典（按顺序匹配关键词，命中第一条即止；越具体的排越前）──
# 新增菜名时在最前面补一条即可。描述只给模型看，不会印到海报上。
DISH_HINTS: tuple[tuple[tuple[str, ...], str], ...] = (
    # ── 面食 ──
    (("盖浇面",), "一盘面条浇上红亮浓稠的西红柿鸡蛋卤汁，番茄软烂、鸡蛋金黄蓬松"),
    (("大盘鸡拌面",), "一盘宽面条拌上红亮的大盘鸡块、土豆块和青椒，酱汁浓郁"),
    (("排骨拌面",), "一盘面条配酱香排骨块，淋红亮卤汁，撒葱花"),
    (("烩面",), "一大碗牛肉烩面，宽面片筋道，配牛肉块和香菜，汤白浓郁"),
    (("焖面",), "一盘肉丝焖面，面条金黄入味，配肉丝豆角"),
    (("刀削面",), "一盘鸡蛋炒刀削面，宽面片筋道，配金黄鸡蛋和青菜"),
    (("臊子面",), "一碗岐山臊子面，红亮酸辣汤底，面条细匀，撒葱花"),
    (("炸酱面",), "一碗肉沫炸酱面，面条洁白筋道，浇深褐色炸酱，配黄瓜丝"),
    (("炝锅面",), "一碗肉丝炝锅面，汤色清亮，面条细软，配肉丝青菜"),
    (("烩饼",), "一碗肉丝烩饼，饼条吸饱鲜汤，配肉丝青菜"),
    (("拌面",), "一盘拌好的面条，根根裹满酱汁，配菜码整齐"),
    (("水饺",), "一碗酸汤水饺，白胖饺子浸在红亮酸汤里，撒葱花"),
    (("饺子",), "一盘白胖饱满的水饺，面皮洁白，热气腾腾"),
    (("肉夹馍",), "一个肉夹馍，白吉馍外皮酥脆，夹着剁碎的酱香卤肉"),
    # ── 汤 / 粥 ──
    (("鸡蛋面汤",), "一碗清汤细面条，汤里飘着嫩黄蛋花和翠绿葱花，热气腾腾"),
    (("玉米面汤",), "一碗淡黄色玉米面汤，质地绵滑微稠，表面撒少许葱花"),
    (("胡辣汤",), "一碗浓稠深褐色胡辣汤，有木耳丝、面筋块、花生、牛肉丁，撒香菜葱花"),
    (("醪糟汤",), "一小碗甜润的醪糟蛋花汤，洁白蛋花轻盈漂浮，点缀几粒枸杞"),
    (("紫菜蛋花汤",), "一碗清亮汤，紫菜舒展、蛋花嫩黄，撒葱花，冒着热气"),
    (("菠菜蛋汤",), "一碗清汤，翠绿菠菜配嫩黄蛋花"),
    (("酸辣汤",), "一碗红亮微稠的酸辣汤，有豆腐丝、木耳丝、蛋花，撒香菜"),
    (("苜蓿汤",), "一碗清淡菜汤，翠绿苜蓿配嫩黄蛋花"),
    (("红豆粥",), "一碗浓稠红豆粥，汤色暗红，红豆绵软起沙，点缀几粒完整红豆"),
    (("八宝粥",), "一碗料足的八宝粥，红豆、花生、红枣、莲子等清晰可见，浓稠香甜"),
    (("黑米粥",), "一碗紫黑色黑米粥，米粒浓稠软糯，点缀几颗红枣"),
    (("绿豆粥",), "一碗淡绿色绿豆粥，绿豆开花沙糯"),
    (("小米南瓜粥",), "一碗金黄色小米南瓜粥，南瓜块绵软，色泽温暖"),
    (("银耳粥",), "一碗晶莹银耳粥，银耳如花，配枸杞红枣"),
    (("二米粥",), "一碗米白微黄的双米粥，米粒软烂浓稠"),
    (("绿豆大米粥",), "一碗米白带淡绿的绿豆大米粥，绿豆与大米煮得软糯"),
    (("大米粥",), "一碗洁白绵密的白米粥，米粒软烂，冒着热气"),
    (("玉米糁",), "一碗金黄细腻的玉米糁粥，微稠顺滑，冒着热气"),
    (("粥",), "一碗热腾腾的中式粥，浓稠软糯，表面泛着温润光泽"),
    # ── 主食 / 早餐 ──
    (("馒头",), "松软洁白的圆形白馒头，表面光滑饱满，放在白瓷碟里冒着淡淡热气"),
    (("花卷",), "奶白与淡黄色相间的葱油花卷，层次分明、松软饱满"),
    (("豆沙卷",), "松软的豆沙卷，螺旋状卷着深红豆沙，蒸笼冒着热气"),
    (("南瓜卷",), "金黄色南瓜花卷，层次分明、松软香甜"),
    (("蒸肉卷",), "白胖的蒸肉卷，花卷里卷着酱香肉馅，蒸笼冒着热气"),
    (("玉米发糕",), "一块松软金黄的玉米发糕，气孔细密，冒着热气"),
    (("发糕",), "一块松软的发糕，气孔细密，冒着热气"),
    (("蒸鸡蛋",), "一小碗嫩滑金黄的蒸蛋羹，表面光滑如镜，淋少许香油、撒葱花"),
    (("鸡蛋馍片",), "煎至金黄的馍片配嫩黄鸡蛋，外酥里软"),
    (("米饭",), "一碗粒粒分明、洁白饱满的白米饭，热气腾腾，装在白瓷碗里"),
    (("炒饭",), "一盘粒粒分明的炒饭，有鸡蛋碎、火腿丁、胡萝卜丁和青豆，色泽金黄"),
    (("红薯",), "一块掰开的烤红薯，橙红瓤、表皮微焦，冒着热气"),
    (("糯玉米",), "一段糯白饱满的煮糯玉米，颗粒晶莹软糯"),
    (("玉米",), "一段金黄饱满的煮玉米，颗粒整齐有光泽"),
    (("南瓜",), "几块蒸得软糯的金黄色南瓜块，表面微微起沙"),
    (("胡萝卜炒粉条",), "一盘胡萝卜丝炒粉条，橙红胡萝卜配透亮粉条，油亮入味"),
    (("胡萝卜",), "几块蒸熟的橙色胡萝卜段，色泽鲜亮、软糯清甜"),
    (("牛奶",), "一杯洁白牛奶，透明玻璃杯装，杯壁挂着奶香"),
    (("豆浆",), "一杯热豆浆，奶白微黄，冒着热气"),
    (("酱肉包",), "白胖包子皮薄馅足，掰开露出酱香肉馅，蒸笼冒着热气"),
    (("时令蔬包",), "白胖素包子，掰开露出翠绿时蔬馅，蒸笼冒着热气"),
    (("包子",), "白胖饱满的包子，蒸笼冒着热气"),
    # ── 荤菜 ──
    (("奥尔良鸡腿",), "一只烤鸡腿，表皮金红油亮、微微焦香，撒少许白芝麻，肉质饱满"),
    (("卤香鸡腿",), "一只卤得酱红油亮的鸡腿，皮色深红，肉质紧实"),
    (("炸鸡腿",), "一只金黄酥脆的炸鸡腿，外皮酥脆起鳞片"),
    (("鸡排",), "一块煎至金黄酥嫩的鸡排，切开露出嫩白鸡肉"),
    (("鸭腿",), "一只酱色油亮的卤鸭腿，表皮棕红紧实"),
    (("西红柿炒鸡蛋",), "一盘西红柿炒鸡蛋，番茄软烂出汁、鸡蛋金黄蓬松，油亮诱人"),
    (("西红柿",), "红黄相间的西红柿配鸡蛋，番茄软烂出汁，色泽红亮"),
    (("番茄",), "红亮番茄菜品，番茄软烂、汤汁浓郁"),
    (("茄汁",), "裹满红亮茄汁的菜品，色泽鲜红油润"),
    (("洋葱炒鸡蛋",), "一盘紫洋葱丝炒鸡蛋，洋葱柔紫、鸡蛋金黄，鲜香油亮"),
    (("西葫芦炒鸡蛋",), "一盘翠绿西葫芦片炒鸡蛋，色泽清新油亮"),
    (("生瓜炒鸡蛋",), "一盘淡绿生瓜片炒鸡蛋，清鲜油亮"),
    (("辣椒炒鸡蛋",), "一盘青红辣椒圈炒鸡蛋，金黄配鲜辣，油亮下饭"),
    (("热合鸡蛋",), "一盘蓬松软嫩的炒鸡蛋，撒葱花香油，色泽金黄"),
    (("木须肉片",), "一盘木须肉片，嫩肉片配木耳、黄瓜片和鸡蛋，油亮鲜香"),
    (("青椒炒肉丝",), "一盘青椒炒肉丝，翠绿青椒丝配嫩滑肉丝，油亮鲜香"),
    (("孜然小炒肉",), "一盘孜然小炒肉，肉片焦香配洋葱青椒，孜然香气扑鼻"),
    (("山西过油肉",), "一盘山西过油肉，金黄滑嫩肉片配木耳、青椒、胡萝卜片，酱汁油亮"),
    (("肉丝豆筋卷",), "一盘肉丝炒豆筋卷，豆筋卷切段吸满酱汁，配嫩肉丝青椒"),
    (("肉片炒豆耳",), "一盘肉片炒豆耳，豆耳柔韧吸汁，配嫩肉片青椒"),
    (("肉片炒面筋",), "一盘肉片炒面筋，面筋蓬松吸汁，配肉片青椒"),
    (("孜然面筋",), "一盘孜然面筋，面筋块焦香蓬松，撒孜然和辣椒面"),
    (("红烧肉",), "一盘红亮油润的红烧肉块，肥瘦相间，酱汁浓稠闪着光泽"),
    (("红烧排骨",), "一盘红亮油润的红烧排骨，排骨块裹着浓稠酱汁"),
    (("清炖排骨",), "一碗清亮鲜美的排骨汤，排骨软烂脱骨，碗中冒热气"),
    (("酱香蒸排骨",), "一盘酱香蒸排骨，排骨块酱色油亮、软糯脱骨"),
    (("排骨",), "酱香入味的排骨，色泽红亮油润"),
    (("辣子鸡",), "一盘辣子鸡丁，金黄鸡丁配干红辣椒段，香辣油亮"),
    (("鸡块",), "一盘酱色油亮的鸡块，块形整齐，配青椒或土豆"),
    (("鸡肉",), "一盘嫩滑鲜亮的鸡肉菜品，色泽金黄诱人"),
    (("水煮肉片",), "一大碗水煮肉片，红油汤底，嫩肉片配豆芽，撒干辣椒和葱花"),
    (("回锅肉",), "一盘川味回锅肉，肉片卷曲油亮，配青蒜青椒，色泽红亮"),
    (("鱼香肉丝",), "一盘鱼香肉丝，细嫩肉丝配木耳、胡萝卜、青椒丝，酱汁红亮"),
    (("京酱肉丝",), "一盘酱香肉丝，配葱丝、豆皮卷，酱色油亮"),
    (("香辣肉丸",), "一盘香辣肉丸，圆润肉丸裹红亮酱汁，撒葱花和白芝麻"),
    (("酥肉烩菜",), "一碗酥肉烩菜，金黄酥肉配白菜、粉条、豆腐，汤浓鲜香"),
    (("小酥肉",), "一盘金黄酥脆的小酥肉，外酥里嫩，冒着热气"),
    (("麻辣香锅",), "一大碗麻辣香锅，藕片、花菜、土豆片、肉片等红亮麻辣，撒香菜白芝麻"),
    (("麻汁涮菜",), "一碗麻汁涮菜，绿叶菜、豆皮等蘸满浓香麻汁，撒白芝麻"),
    (("蒜苔",), "一盘蒜苔炒肉丝，翠绿蒜苔段配嫩滑肉丝，油亮鲜香"),
    (("肉丝",), "一盘嫩滑肉丝配蔬菜丝，色泽鲜亮油润"),
    (("肉片",), "一盘嫩滑肉片配蔬菜，色泽鲜亮油润"),
    # ── 豆腐 / 鱼虾 ──
    (("麻婆豆腐",), "一盘麻婆豆腐，嫩白豆腐块裹着红亮辣酱，撒葱花"),
    (("麻辣豆腐",), "一盘红亮麻辣豆腐，豆腐块完整嫩滑，酱汁浓稠"),
    (("辣烧豆腐",), "一盘辣烧豆腐，豆腐块裹着红亮微辣酱汁，撒葱花"),
    (("家常豆腐",), "一盘家常豆腐，金黄豆腐片配青椒木耳，酱香入味"),
    (("白菜炖豆腐",), "一碗白菜炖豆腐，奶白豆腐块配白菜，汤鲜清淡，冒着热气"),
    (("豆腐包",), "金黄酥香的煎豆腐包，外皮微脆、内里嫩软"),
    (("青椒炒豆皮",), "一盘青椒炒豆皮，翠绿青椒片配柔韧豆皮，油亮鲜香"),
    (("豆腐",), "一盘色泽金黄、软嫩入味的豆腐菜品，形整不碎"),
    (("鱼香茄子",), "一盘鱼香茄子，软糯茄子条裹红亮鱼香汁，撒葱花"),
    (("糖醋鱼块",), "一盘糖醋鱼块，金黄鱼块裹红亮糖醋汁，撒白芝麻"),
    (("鱼块",), "一份红亮酱汁裹匀的鱼块，鱼肉洁白细嫩"),
    (("巴沙鱼",), "一份红亮入味的鱼块，鱼肉洁白细嫩无刺"),
    (("鱼",), "一份鲜亮的鱼肉菜品，鱼肉洁白嫩滑，酱汁油润"),
    (("虾",), "一份红亮鲜嫩的虾肉菜品，虾肉饱满"),
    # ── 蔬菜 ──
    (("海米冬瓜",), "一份清亮鲜美的海米冬瓜，冬瓜片透亮，点缀海米"),
    (("花菜",), "一盘干锅花菜，花菜金黄微焦，配少量五花肉和青椒"),
    (("土豆丝",), "一盘爽脆金黄的土豆丝，配青红椒丝，油亮清香"),
    (("土豆片",), "一盘香辣土豆片，金黄焦香，配青红椒"),
    (("糊辣莲菜",), "一盘糊辣莲菜，藕片洁白脆嫩，配干辣椒花椒，油亮微辣"),
    (("热炒素四宝",), "一盘热炒素四宝，木耳、胡萝卜、芹菜、豆芽等时蔬同炒，色泽鲜亮"),
    (("爆炒素四宝",), "一盘爆炒素四宝，木耳、胡萝卜、芹菜、豆芽等时蔬快炒，油亮爽脆"),
    (("素四宝",), "一盘素四宝，木耳、胡萝卜、芹菜、豆芽等时蔬同炒，色泽鲜亮"),
    (("小炒云丝",), "一盘小炒云丝，细软豆丝配青红椒丝，清爽油亮"),
    (("粉丝娃娃菜",), "一盘粉丝娃娃菜，嫩黄粉丝铺底配翠绿娃娃菜，蒜香清亮"),
    (("娃娃菜",), "一盘翠绿嫩黄的娃娃菜，叶片舒展鲜嫩"),
    (("小白菜",), "一盘清炒小白菜，菜叶翠绿油亮、菜帮洁白"),
    (("白菜",), "一盘醋溜白菜，白菜帮洁白透亮、叶子翠绿，油亮爽口"),
    (("青菜",), "一盘清脆油亮的青菜，菜叶翠绿、菜帮嫩白"),
    (("油麦菜",), "一盘清炒油麦菜，叶片翠绿油亮、鲜嫩爽脆"),
    (("生菜",), "一盘翠绿油亮的生菜，叶片舒展鲜嫩"),
    (("包菜",), "一盘手撕包菜，包菜片油亮微焦，点缀红辣椒"),
    (("芹菜炒花生",), "一盘芹菜炒花生，翠绿芹菜段拌花生米，清爽油亮"),
    (("芹菜",), "一盘芹菜炒腐竹，翠绿芹菜段配金黄腐竹，清爽油亮"),
    (("豆芽",), "一盘醋溜绿豆芽，豆芽洁白脆嫩、根根分明"),
    (("腐竹",), "一盘裹着红亮茄汁的腐竹段，柔韧入味"),
    (("茄子",), "一盘软糯油亮的茄子条，酱汁红亮，撒少许葱花"),
    (("萝卜烩菜",), "一碗萝卜烩菜，白萝卜块配粉条、豆腐等，汤润鲜香，冒着热气"),
    (("炒面",), "一盘炒面，面条金黄，配肉丝和青菜，油亮喷香"),
    (("面",), "一碗热气腾腾的面条，面条洁白筋道，浇头色泽鲜亮"),
)

# ── 今日配色规则：按当天菜品逐道投票，命中第一条即止；票数最多者当选 ──
PALETTE_RULES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "番茄红",
        "以番茄红与暖橙为主色、奶油白底、少量鼠尾草绿辅助，深棕文字",
        ("奥尔良", "西红柿", "番茄", "茄汁", "红烧", "糖醋", "香辣", "麻辣", "酸辣", "麻婆",
         "水煮肉", "水煮鱼", "干锅", "回锅肉", "鱼香", "京酱", "孜然", "咖喱", "过油肉", "辣子",
         "辣椒", "辣烧", "糊辣", "烤", "炸", "酥", "卤", "酱香"),
    ),
    (
        "蜜桃粉",
        "以蜜桃粉与杏色为主色、奶油白底、少量暖橙点缀，深棕文字",
        ("红豆", "豆沙", "紫薯", "水果", "苹果", "香蕉", "西瓜", "草莓", "汤圆", "蛋糕",
         "桃酥", "布丁", "酸奶", "橙子", "橘", "梨", "葡萄", "桃"),
    ),
    (
        "浅海蓝",
        "以浅海蓝小面积点缀、暖橙为辅、奶油白底，深棕文字",
        ("虾", "鱼", "蟹", "海鲜", "紫菜", "海带", "鱿鱼", "海米", "蛤", "贝"),
    ),
    (
        "麦色焦糖",
        "以麦色与焦糖色为主色、暖橙作点缀、奶油白底，深棕文字",
        ("拌面", "炒面", "汤面", "焖面", "烩面", "刀削面", "臊子面", "炸酱面", "炝锅面",
         "盖浇面", "面汤", "面条", "米线", "米粉", "馒头", "花卷", "包子", "肉包", "蔬包",
         "菜包", "豆沙包", "饺", "饼", "馍", "粥", "米饭", "炒饭", "发糕", "红薯", "玉米",
         "南瓜", "豆浆", "牛奶"),
    ),
    (
        "鼠尾草绿",
        "以鼠尾草绿为主色、奶油白底、暖橙小面积点缀，深棕文字",
        ("青菜", "白菜", "生菜", "油麦菜", "菠菜", "芹菜", "西兰花", "豆角", "黄瓜", "冬瓜",
         "苦瓜", "丝瓜", "蒜苔", "韭菜", "包菜", "花菜", "豆芽", "青椒", "莴笋", "小白菜",
         "娃娃菜", "菇", "苜蓿", "素四宝", "涮菜"),
    ),
    (
        "暖橙",
        "以暖橙与番茄红为主色、奶油白底，深棕文字",
        ("肉", "鸡", "鸭", "排骨", "骨", "蛋", "豆腐", "腐竹", "面筋", "土豆", "萝卜",
         "洋葱", "西葫芦", "生瓜", "莲菜", "胡辣汤", "云丝"),
    ),
)
DEFAULT_PALETTE_LABEL = "暖橙奶油"
DEFAULT_PALETTE_DESC = "以暖橙与奶油白为主色、少量鼠尾草绿点缀，深棕文字；底色奶油白"


def image_config() -> dict:
    load_env()
    return load_config().get("image") or {}


def _dishes(day: dict | None, meal: str) -> list[str]:
    if not day:
        return []
    return [d for d in ((day.get("meals") or {}).get(meal) or []) if d]


def _day_label(day: dict) -> tuple[int, int, str]:
    date = dt.date.fromisoformat(day["date"])
    weekday = day.get("weekday") or "周" + WEEKDAY_CN[date.weekday()]
    return date.month, date.day, weekday


def _fold_defaults(dishes: list[str]) -> tuple[list[str], list[str]]:
    """把馒头/花卷/蒸鸡蛋这类标配折叠出来；整餐全是标配时不折叠，避免这餐没内容。"""
    folded = [d for d in dishes if d in DEFAULT_ITEMS]
    items = [d for d in dishes if d not in DEFAULT_ITEMS]
    if not items:
        return dishes, []
    return items, folded


def _poster_sections(
    day: dict, next_day: dict | None = None, resume: dict | None = None
) -> tuple[list[tuple[str, list[str]]], list[str], list[str]]:
    """把当天内容拆成 (分区列表, 附加说明, 折叠的标配)。

    分区示例：[("午餐", [...]), ("晚餐", [...]), ("明日早餐 12月18日 周五", [...])]
    口径与 run_daily 每日推送一致：午餐、晚餐、次日早餐、返校晚餐。
    """
    sections: list[tuple[str, list[str]]] = []
    folded: list[str] = []
    notes: list[str] = []

    for name in POSTER_MEALS:
        dishes = _dishes(day, name)
        if dishes:
            items, hidden = _fold_defaults(dishes)
            folded += hidden
            sections.append((name, items))

    if not _dishes(day, "晚餐"):
        notes.append("今晚没有晚餐（下午离校）")

    if next_day and _dishes(next_day, "早餐"):
        nm, nd, nwd = _day_label(next_day)
        items, hidden = _fold_defaults(_dishes(next_day, "早餐"))
        folded += hidden
        sections.append((f"明日早餐 {nm}月{nd}日 {nwd}", items))

    if resume and _dishes(resume, "晚餐"):
        rm, rd, _ = _day_label(resume)
        rwd = "周" + WEEKDAY_CN[dt.date.fromisoformat(resume["date"]).weekday()]
        items, hidden = _fold_defaults(_dishes(resume, "晚餐"))
        folded += hidden
        sections.append((f"周日晚餐 {rm}月{rd}日 {rwd}", items))

    return sections, notes, list(dict.fromkeys(folded))


def _poster_dishes(
    day: dict, next_day: dict | None = None, resume: dict | None = None
) -> list[str]:
    """海报上需要画图的菜名（去重保序），口径与 poster_text 一致（不含折叠的标配）。"""
    sections, _notes, _folded = _poster_sections(day, next_day, resume)
    dishes: list[str] = []
    for _label, items in sections:
        dishes += items
    return list(dict.fromkeys(dishes))


def _palette_dishes(day: dict, resume: dict | None = None) -> list[str]:
    """配色只由正餐（午餐/晚餐/返校晚餐）决定，不受早餐里的主食影响。"""
    dishes: list[str] = []
    for meal in POSTER_MEALS:
        dishes += _fold_defaults(_dishes(day, meal))[0]
    if resume:
        dishes += _fold_defaults(_dishes(resume, "晚餐"))[0]
    return list(dict.fromkeys(dishes))


def dish_hint(dish: str) -> str | None:
    """按 DISH_HINTS 顺序找第一条命中的外观描述；没有返回 None。"""
    for keywords, desc in DISH_HINTS:
        if any(k in dish for k in keywords):
            return desc
    return None


def _hints_for_dishes(dishes: list[str]) -> str:
    notes = []
    for dish in dishes:
        hint = dish_hint(dish)
        if hint:
            notes.append(f"- {dish}：{hint}")
    return "\n".join(notes) if notes else "按菜名如实绘制，不额外添加任何文字。"


def dish_notes(
    day: dict, next_day: dict | None = None, resume: dict | None = None
) -> str:
    return _hints_for_dishes(_poster_dishes(day, next_day, resume))


def pick_palette(
    day: dict, next_day: dict | None = None, resume: dict | None = None
) -> tuple[str, str]:
    """按当天正餐菜品选出 (主题名, 配色描述)；没命中任何关键词就用默认暖橙奶油。"""
    counts: dict[str, int] = {}
    for dish in _palette_dishes(day, resume):
        for label, _desc, keywords in PALETTE_RULES:
            if any(k in dish for k in keywords):
                counts[label] = counts.get(label, 0) + 1
                break
    if not counts:
        return DEFAULT_PALETTE_LABEL, DEFAULT_PALETTE_DESC

    order = [label for label, _desc, _kw in PALETTE_RULES]
    best = max(counts, key=lambda label: (counts[label], -order.index(label)))
    desc = next(d for label, d, _kw in PALETTE_RULES if label == best)
    return best, desc


def _grid_hint(n: int) -> str:
    """按菜数给出明确的行列布局，避免 5 道菜排成 2+2+1 出现孤行。"""
    if n <= 1:
        return "1 列 1 行"
    if n == 2:
        return "2 列 1 行"
    if n == 3:
        return "3 列 1 行"
    if n == 4:
        return "2 列 × 2 行"
    if n == 5:
        return "第一行 3 个、第二行 2 个居中（两行）"
    if n == 6:
        return "3 列 × 2 行"
    if n == 7:
        return "第一行 4 个、第二行 3 个居中（两行）"
    return "每行 4 列排布，最后一行居中"


def _layout_hint(page: dict) -> str:
    lines = []
    for label, items in page["sections"]:
        compact = label.startswith("明日早餐")
        kind = "小图" if compact else "大图"
        lines.append(f"- {label}（{len(items)} 道，{kind}）：{_grid_hint(len(items))}")
    if page.get("folded"):
        lines.append("- 每日标配：底部一行小字，不配图")
    return "\n".join(lines)


def _split_threshold() -> int:
    raw = image_config().get("split_threshold", 10)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 10


def plan_pages(
    day: dict, next_day: dict | None = None, resume: dict | None = None
) -> list[dict]:
    """把当天海报拆成 1~2 页。

    菜品总数 > split_threshold（默认 10）且含明日早餐时拆成两张：
      第 1 张「今日食谱」= 午餐 + 晚餐（+ 返校晚餐）
      第 2 张「明日早餐」= 明日早餐 + 每日标配
    菜品数不超阈值时只出 1 张。
    """
    sections, notes, folded = _poster_sections(day, next_day, resume)
    month, dom, weekday = _day_label(day)
    title = "今日食谱"
    date_line = f"{month}月{dom}日 {weekday}"
    total = sum(len(items) for _label, items in sections)
    threshold = _split_threshold()

    if threshold > 0 and total > threshold and len(sections) >= 2:
        breakfast = [s for s in sections if s[0].startswith("明日早餐")]
        others = [s for s in sections if not s[0].startswith("明日早餐")]
        if breakfast and others:
            b_label, b_items = breakfast[0]
            b_date = b_label.replace("明日早餐", "", 1).strip()
            return [
                {
                    "key": "main",
                    "title": title,
                    "date_line": date_line,
                    "sections": others,
                    "notes": notes,
                    "folded": [],
                },
                {
                    "key": "breakfast",
                    "title": "明日早餐",
                    "date_line": b_date,
                    "sections": [("明日早餐", b_items)],
                    "notes": [],
                    "folded": folded,
                },
            ]
        # 没有明日早餐的拥挤日：按菜品数对半分
        half = total / 2
        part1: list[tuple[str, list[str]]] = []
        part2: list[tuple[str, list[str]]] = []
        count = 0
        for section in sections:
            if count < half:
                part1.append(section)
            else:
                part2.append(section)
            count += len(section[1])
        if part1 and part2:
            return [
                {
                    "key": "part1",
                    "title": title,
                    "date_line": date_line,
                    "sections": part1,
                    "notes": notes,
                    "folded": [],
                },
                {
                    "key": "part2",
                    "title": title,
                    "date_line": date_line,
                    "sections": part2,
                    "notes": [],
                    "folded": folded,
                },
            ]

    return [
        {
            "key": "",
            "title": title,
            "date_line": date_line,
            "sections": sections,
            "notes": notes,
            "folded": folded,
        }
    ]


def _page_recipe_text(page: dict) -> str:
    lines: list[str] = []
    for idx, (label, items) in enumerate(page["sections"]):
        if items:
            lines.append(f"{label}：{'、'.join(items)}")
        if idx == 0 and page.get("notes"):
            lines.extend(page["notes"])
    if page.get("folded"):
        lines.append(f"每日标配：{'、'.join(page['folded'])}")
    return "\n".join(lines)


def _page_dish_notes(page: dict) -> str:
    dishes: list[str] = []
    for _label, items in page["sections"]:
        dishes += items
    return _hints_for_dishes(list(dict.fromkeys(dishes)))


def build_page_prompt(page: dict, palette: str) -> str:
    return (
        STYLE_TEMPLATE.replace("{{title}}", page["title"])
        .replace("{{date_line}}", page["date_line"])
        .replace("{{palette}}", palette)
        .replace("{{layout_hint}}", _layout_hint(page))
        .replace("{{dish_notes}}", _page_dish_notes(page))
        .replace("{{recipe}}", _page_recipe_text(page))
    )


def poster_prompts(
    day: dict, next_day: dict | None = None, resume: dict | None = None
) -> list[str]:
    _label, palette = pick_palette(day, next_day, resume)
    return [build_page_prompt(page, palette) for page in plan_pages(day, next_day, resume)]


def poster_prompt(day: dict, next_day: dict | None = None, resume: dict | None = None) -> str:
    """第一张海报的提示词（调试/兼容用）；要看全部页请用 poster_prompts。"""
    return poster_prompts(day, next_day, resume)[0]


def poster_text(day: dict, next_day: dict | None = None, resume: dict | None = None) -> str:
    """当天海报要呈现的全部文字（多页时按页分段），供预览/日志用。"""
    pages = plan_pages(day, next_day, resume)
    chunks: list[str] = []
    for idx, page in enumerate(pages, 1):
        head = f"{page['title']} {page['date_line']}"
        if len(pages) > 1:
            head = f"第{idx}张 · {head}"
        body = _page_recipe_text(page)
        chunks.append(f"{head}\n{body}" if body else head)
    return "\n\n".join(chunks)


def images_dir(bot: str) -> Path:
    return MENU_DATA_DIR / bot / "images"


def _file_stem(date: dt.date, key: str = "") -> str:
    """单页：2026-12-17；拆页：2026-12-17-main / 2026-12-17-breakfast。"""
    return f"{date.isoformat()}-{key}" if key else date.isoformat()


def find_cached(bot: str, date: dt.date, key: str = "") -> Path | None:
    folder = images_dir(bot)
    stem = _file_stem(date, key)
    for ext in IMAGE_EXTS:
        path = folder / f"{stem}{ext}"
        if path.exists() and path.stat().st_size > 0:
            return path
    return None


def _resolve(cfg: dict) -> tuple[str, str, str, str]:
    """返回 (style, endpoint/base_url, api_key, model)。"""
    style = str(cfg.get("style") or "dashscope").strip().lower()
    api_key = (os.environ.get("IMAGE_API_KEY") or os.environ.get("LLM_API_KEY") or "").strip()
    model = str(cfg.get("model") or os.environ.get("IMAGE_MODEL") or "").strip()
    if style == "dashscope":
        target = str(cfg.get("endpoint") or cfg.get("base_url") or "").strip()
        target_name = "image.endpoint"
    else:
        target = str(cfg.get("base_url") or os.environ.get("LLM_BASE_URL") or "").strip()
        target_name = "image.base_url / LLM_BASE_URL"

    missing = [
        name
        for name, value in (
            (target_name, target),
            ("IMAGE_API_KEY / LLM_API_KEY", api_key),
            ("image.model / IMAGE_MODEL", model),
        )
        if not value
    ]
    if missing:
        raise RuntimeError("生图配置不全，缺：" + "、".join(missing))
    return style, target, api_key, model


def _decode_b64(raw: str) -> bytes:
    if raw.startswith("data:") and "," in raw:
        raw = raw.split(",", 1)[1]
    return base64.b64decode(raw)


def _ext_of(raw: bytes) -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if raw.startswith(b"\xff\xd8"):
        return ".jpg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return ".webp"
    return ".png"


def _to_jpg(raw: bytes, quality: int) -> bytes:
    """用 Pillow 压成 JPG；白底合成透明区域。Pillow 未安装会抛 ImportError。"""
    from PIL import Image

    with Image.open(BytesIO(raw)) as img:
        if img.mode in ("RGBA", "LA", "P"):
            rgba = img.convert("RGBA")
            canvas = Image.new("RGB", rgba.size, (255, 255, 255))
            canvas.paste(rgba, mask=rgba.split()[-1])
            rgb = canvas
        else:
            rgb = img.convert("RGB")
        out = BytesIO()
        rgb.save(out, format="JPEG", quality=quality, optimize=True)
        return out.getvalue()


def _download(url: str, timeout: int) -> bytes:
    resp = requests.get(url, timeout=timeout)
    resp.raise_for_status()
    if not resp.content:
        raise RuntimeError("从图片 URL 下载到的是空文件")
    return resp.content


def _dashscope_url(data: dict) -> str:
    """从百炼 multimodal-generation 返回里取出图片 URL。"""
    output = data.get("output") if isinstance(data, dict) else None
    if isinstance(output, dict):
        for choice in output.get("choices") or []:
            content = ((choice or {}).get("message") or {}).get("content")
            if isinstance(content, str) and content.startswith("http"):
                return content
            if isinstance(content, list):
                for item in content:
                    if isinstance(item, dict):
                        for key in ("image", "image_url", "url"):
                            value = item.get(key)
                            if isinstance(value, str) and value:
                                return value
        for result in output.get("results") or []:
            if isinstance(result, dict):
                value = result.get("url") or result.get("image")
                if isinstance(value, str) and value:
                    return value
    raise RuntimeError(f"百炼返回里找不到图片 URL：{str(data)[:300]}")


def _call_dashscope(endpoint: str, api_key: str, model: str, prompt: str, cfg: dict) -> bytes:
    params: dict = {"prompt_extend": bool(cfg.get("prompt_extend", True))}
    negative = str(cfg.get("negative_prompt") or "").strip()
    if negative:
        params["negative_prompt"] = negative
    size = str(cfg.get("size") or "").strip()
    if size:
        params["size"] = size

    payload = {
        "model": model,
        "input": {"messages": [{"role": "user", "content": [{"text": prompt}]}]},
        "parameters": params,
    }
    resp = requests.post(
        endpoint,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json=payload,
        timeout=int(cfg.get("timeout") or 180),
    )
    if resp.status_code != 200:
        raise RuntimeError(f"生图接口返回 {resp.status_code}: {resp.text[:300]}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise RuntimeError(f"生图接口返回不是 JSON：{resp.text[:200]}") from exc
    return _download(_dashscope_url(data), int(cfg.get("timeout") or 180))


def _call_openai(base_url: str, api_key: str, model: str, prompt: str, cfg: dict) -> bytes:
    base = base_url.rstrip("/")
    url = base if base.endswith("/images/generations") else base + "/images/generations"
    payload: dict = {"model": model, "prompt": prompt, "n": 1}
    size = str(cfg.get("size") or "").strip()
    if size:
        payload["size"] = size
    fmt = str(cfg.get("response_format") or "").strip()
    if fmt:
        payload["response_format"] = fmt

    resp = requests.post(
        url,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json=payload,
        timeout=int(cfg.get("timeout") or 180),
    )
    if resp.status_code != 200:
        raise RuntimeError(f"生图接口返回 {resp.status_code}: {resp.text[:300]}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise RuntimeError(f"生图接口返回不是 JSON：{resp.text[:200]}") from exc

    items = data.get("data") if isinstance(data, dict) else None
    if not items:
        raise RuntimeError(f"生图接口返回里没有图片数据：{str(data)[:200]}")
    item = items[0]
    if item.get("b64_json"):
        raw = _decode_b64(str(item["b64_json"]))
        if not raw:
            raise RuntimeError("生图接口返回的 b64_json 为空")
        return raw
    item_url = item.get("url") or item.get("image_url")
    if item_url:
        return _download(item_url, int(cfg.get("timeout") or 180))
    raise RuntimeError(f"返回项里既没有 b64_json 也没有 url：{str(item)[:200]}")


def _call_with_retry(style: str, target: str, api_key: str, model: str, prompt: str, cfg: dict) -> bytes:
    """生图调用失败（超时、限流、5xx 等）重试 1 次后再抛出。"""
    last_exc: Exception | None = None
    for attempt in (1, 2):
        try:
            if style == "dashscope":
                return _call_dashscope(target, api_key, model, prompt, cfg)
            return _call_openai(target, api_key, model, prompt, cfg)
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt == 1:
                log(f"生图第 1 次失败（{exc}）→ 重试 1 次")
    raise RuntimeError(f"生图连续 2 次失败：{last_exc}")


def _generate(
    day: dict,
    next_day: dict | None,
    resume: dict | None,
    bot: str,
    force: bool,
) -> list[Path]:
    cfg = image_config()
    if not cfg.get("enabled", False):
        log("生图未启用（config.yaml 的 image.enabled=false）→ 跳过配图")
        return []

    date = dt.date.fromisoformat(day["date"])
    pages = plan_pages(day, next_day, resume)
    paths: list[Path | None] = []
    missing: list[int] = []
    for idx, page in enumerate(pages):
        cached = None if force else find_cached(bot, date, page["key"])
        paths.append(cached)
        if cached is None:
            missing.append(idx)

    if not missing:
        log("配图已有缓存：" + "、".join(str(p) for p in paths if p) + " → 复用（要重生成加 --force）")
        return [p for p in paths if p is not None]

    style, target, api_key, model = _resolve(cfg)
    label, palette = pick_palette(day, next_day, resume)
    quality = int(cfg.get("jpeg_quality", 88) or 0)
    folder = images_dir(bot)
    folder.mkdir(parents=True, exist_ok=True)

    for idx in missing:
        page = pages[idx]
        prompt = build_page_prompt(page, palette)
        which = f"第 {idx + 1}/{len(pages)} 张（{page['title']}）"
        log(f"调用生图接口（style={style}，model={model}，今日配色={label}）生成 {date} 海报{which}…")
        raw = _call_with_retry(style, target, api_key, model, prompt, cfg)

        if quality > 0:
            try:
                jpg = _to_jpg(raw, min(max(quality, 50), 95))
                log(f"已压缩为 JPG：{len(raw) // 1024} KB → {len(jpg) // 1024} KB（quality={quality}）")
                raw, ext = jpg, ".jpg"
            except Exception as exc:  # noqa: BLE001
                log(f"JPG 压缩失败，保留原图：{exc}")
                ext = _ext_of(raw)
        else:
            ext = _ext_of(raw)

        stem = _file_stem(date, page["key"])
        for old in folder.glob(f"{stem}.*"):
            try:
                old.unlink()
            except OSError:
                pass
        path = folder / f"{stem}{ext}"
        path.write_bytes(raw)
        log(f"配图已保存：{path}（{len(raw) // 1024} KB）")
        paths[idx] = path

    # 清理同一天残留的旧页文件（比如数据改了，从拆两页变回单页）
    valid = {_file_stem(date, page["key"]) for page in pages}
    iso = date.isoformat()
    for leftover in folder.iterdir():
        if not leftover.is_file() or leftover.suffix.lower() not in IMAGE_EXTS:
            continue
        if (leftover.stem == iso or leftover.stem.startswith(iso + "-")) and leftover.stem not in valid:
            try:
                leftover.unlink()
            except OSError:
                pass

    return [p for p in paths if p is not None]


def generate_posters(
    day: dict,
    next_day: dict | None = None,
    resume: dict | None = None,
    bot: str = "menu",
    force: bool = False,
    strict: bool = False,
) -> list[Path]:
    """生成（或复用缓存的）当天全部海报，返回本地图片路径列表（按发送顺序）。

    strict=False 时任何失败只记日志并返回空列表，保证 run_daily 的文字推送不受影响；
    strict=True 时抛出异常，给手动脚本暴露错误原因。
    """
    try:
        return _generate(day, next_day, resume, bot, force)
    except Exception as exc:  # noqa: BLE001
        if strict:
            raise
        log(f"生成食谱配图失败（不影响文字推送）：{exc}")
        return []


def generate_poster(
    day: dict,
    next_day: dict | None = None,
    resume: dict | None = None,
    bot: str = "menu",
    force: bool = False,
    strict: bool = False,
) -> Path | None:
    """兼容旧调用：返回第一张海报路径；需要多张请用 generate_posters。"""
    paths = generate_posters(day, next_day, resume, bot=bot, force=force, strict=strict)
    return paths[0] if paths else None


def _fetch_day_context(target: dt.date) -> tuple[dict | None, dict | None, dict | None]:
    """从腾讯文档取当天 + 次日早餐 + 返校晚餐；只给手动脚本用。"""
    import doc_client

    day = doc_client.get_day(target)
    if not day:
        return None, None, None

    tomorrow = doc_client.get_day(target + dt.timedelta(days=1))
    next_breakfast = tomorrow if (tomorrow and _dishes(tomorrow, "早餐")) else None

    resume = None
    has_school = bool(
        tomorrow and (_dishes(tomorrow, "午餐") or _dishes(tomorrow, "晚餐"))
    )
    if not has_school:
        for offset in range(2, RESUME_LOOKAHEAD + 1):
            candidate = doc_client.get_day(target + dt.timedelta(days=offset))
            if candidate and _dishes(candidate, "晚餐"):
                resume = candidate
                break
    return day, next_breakfast, resume


def main() -> int:
    load_env()
    ap = argparse.ArgumentParser(description="手动生成某天的食谱海报（只存本地，不发群）")
    ap.add_argument("date", nargs="?", help="YYYY-MM-DD，默认今天")
    ap.add_argument("--bot", default="menu")
    ap.add_argument("--force", action="store_true", help="已有缓存也重新生成")
    ap.add_argument("--preview", action="store_true", help="只打印提示词，不调用生图接口")
    args = ap.parse_args()

    target = dt.date.fromisoformat(args.date) if args.date else today()
    log(f"目标日期：{target}（{'一二三四五六日'[target.weekday()]}）")

    try:
        day, next_breakfast, resume = _fetch_day_context(target)
    except Exception as exc:  # noqa: BLE001
        log(f"读腾讯文档失败：{exc}")
        return 1
    if not day:
        log(f"腾讯文档里没有 {target} 的数据")
        return 1

    if args.preview:
        prompts = poster_prompts(day, next_breakfast, resume)
        for idx, prompt in enumerate(prompts, 1):
            print("=" * 40)
            print(f"提示词 {idx}/{len(prompts)}")
            print("=" * 40)
            print(prompt)
        return 0

    paths = generate_posters(
        day, next_breakfast, resume, bot=args.bot, force=args.force, strict=True
    )
    log(f"完成：共 {len(paths)} 张 → " + "、".join(str(p) for p in paths))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
