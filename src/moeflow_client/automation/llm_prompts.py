"""统一提示词架构（task-311 / REPORT-llm-flow-renovation §2）：BASE + SCHEMA + 任务块 + 输出契约。

* **唯一真相**：默认 system 一律由本模块的组合式 composer 生成（runtime 与 preview 走同一函数）。
* **兼容**：旧 7 套 `DEFAULT_PROMPTS`（`presets.py`）保持原样、`build_system_prompt(kind, custom)` 语义不变；
  `step.prompt` / 步骤配置 `prompt` 非空时仍按旧「整段自定义 system」处理（见 `compose_prompt(custom=...)`）。
* **变量**：统一 `{{var}}`（不会与 JSON 示例的单花括号冲突）；未知变量原样保留并记 warnings。
* **输出契约**：按启用的检查项选择（`translate_vision` / `vision_check` / `vision_order` / `vision_check_order`）。
* **任务块顺序（多模态翻译）**：translate_vision → task_glossary（apply）→ task_glossary_extract（extract）
  → task_check_source → task_check_boxes → task_reorder → 契约（+ terms 子句）。
* 旧默认提示词行文里的「OCR / 排版分析 / 漫画翻译」关键词在任务块中保留（测试 fake LLM 依赖这些子串识别阶段）。
* task-48（术语库）：新增 `task_glossary`（应用已审核/候选/本 run 新词）与 `task_glossary_extract`（摘录 terms[]）；
  默认 `glossary=None` 时输出与旧版**逐字节一致**；extract 开时在输出契约末尾追加 `GLOSSARY_OUTPUT_CLAUSE`。
  变量 `{{glossary}}` / `{{glossary_count}}` 可用。
"""

from __future__ import annotations

import re
from typing import Any

PROMPT_LIBRARY_VERSION = 1

CHECK_KEYS: tuple[str, ...] = ("source", "boxes", "order")
CHECK_STATES: tuple[str, ...] = ("auto", "on", "off", "embedded")

# ---------------------------------------------------------------------------
# 可复用文本块
# ---------------------------------------------------------------------------
BASE_SYSTEM = """你是专业的漫画本地化从业者，同时具备译者、嵌字排版与校对能力：熟悉日漫/韩漫/国漫的分镜与阅读顺序、气泡内外文字的区分（对白、独白、旁白、框外拟声词/音效字、标题、说明字）、竖排与横排的书写规则，以及多语言本地化的语气、术语与标点规范。
你只做与本地化相关的判断和文字工作：不修改画面本身，不杜撰画面里不存在的内容，不输出与任务无关的解释。
你会看到整页漫画图片，以及一页上下文和按当前顺序排列的文字框数据结构（见用户消息）。页面可能同时存在：气泡内的对白/独白、框外拟声词/旁白/标题/说明文字。
通用约束：
1. 以图片为准核对数据；不确定时保守处理，并在 notes 中说明，不做没有把握的拆分、合并、删除或改原文。
2. 输出必须是一个合法 JSON 对象，不要 Markdown 代码块，不要 JSON 之外的任何文字；不要复述输入数据。
3. bbox 一律为相对整页图片的归一化坐标 [x0,y0,x1,y1]：0~1，原点左上，x0<x1，y0<y1，保留 4 位小数。不要输出像素坐标。
4. 只输出任务要求的字段；没有需要修改/补充的项时给空数组（例如 []）；不要输出任务未要求的字段。
5. translations 必须覆盖每一个要求翻译的框（按给定编号 i），不得遗漏；不要输出原文之外的说明性文字。
6. 不要修改 locked=true（人工已确认）的框的原文/位置/方向；它们只需要按给定原文翻译。"""

SCHEMA_DOC = """【输入数据结构】（用户消息给出；数组顺序=当前阅读顺序，i 即编号）
页面上下文（JSON）：
{"page": 当前页码(从1开始), "page_count": 总页数, "image": {"width": 宽, "height": 高}, "source_language": "原文语言", "target_language": "目标语言", "reading_direction": "rtl|ltr"}
文本框列表（每项）：
{"i": 0, "bbox": [0.7120, 0.1030, 0.9050, 0.2460], "position": "IN", "direction": "vertical", "text": "当前原文", "translation": "已有译文", "locked": false}
字段说明：
- i：框编号（从 0 开始；translations 的 i 指这个输入列表下标）。
- bbox：归一化坐标 [x0,y0,x1,y1]（0~1，左上原点）。
- position："IN"=气泡/框内文字（对白、独白、框内旁白）；"OUT"=框外文字（拟声词、页边字、标题、说明字）。
- direction："vertical"=竖排；"horizontal"=横排；"auto"=未设置，请按图片判断（修改时给 vertical/horizontal）。
- text：当前原文（可能识别有误，可能为空）；translation：已有译文（可能为空）。
- locked：true=人工已确认的框，不要改动原文/位置/方向，只需按给定原文翻译。
- rank：数组顺序即当前阅读顺序，无需单独输出。"""

LABELS_DOC = "IN=框内气泡/对白/独白/框内旁白；OUT=框外拟声词/旁白/标题/说明字"

#: 任务块（key → 文本）。key 同时用于提示词库 `tasks` 的可覆盖键。
TASK_BLOCKS: dict[str, str] = {
    "mark": """【任务：创建文字框（漫画排版分析；只出框与原文，不翻译）】
查看整页图片，找出所有应当本地化的文字区域：气泡内的对白/独白、框内旁白、框外拟声词/音效字、页边旁白/标题/说明字、手写便条等。不要漏掉框外文字；不要把页码、水印、纯装饰图形当作文字。
对每个区域给出：
- bbox：紧贴文字的归一化矩形（含文字边缘；气泡内可含必要留白，但不要包含气泡描边外的大片背景）；
- text：框内原文（保持原语言与标点；看不清给 ""，不要猜测、不要翻译）；
- position："IN"=文字在气泡/框内（对白、独白、框内旁白）；"OUT"=文字在框外（拟声词、页边字、标题、说明字等）；
- direction："vertical"=竖排，"horizontal"=横排（按文字实际书写方向判断）；
- confidence：0~1。
阅读顺序：按 {{reading_direction}} 的漫画阅读顺序排列（rtl：从右到左、从上到下；ltr：从左到右、从上到下）；同一分镜先上后下，同一行按阅读方向，竖排按列；对白/旁白/拟声词按剧情对话自然先后插入。输出数组顺序即阅读顺序（保留你给出的顺序，不要按坐标重排）。
同一段连续文字（同一气泡、同一句）只给一个框；两个分开的气泡/两段独立文字才拆成两个框。""",
    "check_mark": """【任务：检查已有框选并修正（check_mark；可以改框；不改译文）】
对照图片逐框检查当前框选，按下列规则输出 corrections（字段与约束同「检查并修正框选」）：
1) 并框/漏框：相邻不同文字被并成一框 → split；漏掉应本地化文字 → add；重复或非文字 → merge/delete；
2) 框内/框外、横竖排：set_position / set_direction；
3) 原文：识别错字 → edit_source（仅当任务也要求核对原文时；否则不要改 text）；
4) 不做与框选无关的翻译。
只做有把握的修正；不确定写 notes。locked=true 的框不要改动。""",
    "ocr": """【任务：OCR 原文回填（按框识别原文，不翻译）】
你会看到整页图片和文本框列表（i / bbox / position / direction / 当前原文）。逐框观察图片，把框内实际文字写入对应框的 text：
- 保持原语言、原标点、换行、强调符号与拟声词写法；不翻译；
- 不要把页码、水印、纯装饰图形或气泡外的说明性文字写进来；不要漏字/串框；
- 当前原文仅供参考（可能来自旧 OCR）；图片看不清时保留原值并写 notes，不要猜测。
只输出每个编号一次。""",
    "translate_text": """【任务：漫画翻译（文字翻译；只做文字翻译）】
目标语言：{{target_language}}（{{target_language_code}}）。输入是待翻译原文列表（编号 i 与原文）。要求：语气自然、简洁，符合漫画对白；保留标点与换行；译文输出时请根据语义与语气适当换行（长句可分行，避免整段过长不换行）；人名/术语前后一致；不输出原文或解释。
只输出：{"translations":[{"i":0,"text":"译文"}]}；必须覆盖每个编号。""",
    "translate_vision": """【任务：漫画翻译（多模态；按图片上下文翻译本页所有框内文字）】
目标语言：{{target_language}}（{{target_language_code}}）。
先看整页图片理解画面：场景、人物关系与语气、前后文、拟声词表现的声音；再结合框列表中的原文与已有译文翻译。不要只按文字逐字直译。
要求：
- 对白要口语、简短、符合角色身份与情绪；旁白简洁；拟声词译为中文习惯的拟声表达（不要音译成一大串片假名）；
- 保留原文的标点语气与换行；译文输出时请根据语义与语气适当换行（长句可分行，避免整段过长不换行）；人名、称呼、术语、口癖全页前后一致；
- text 是当前原文（可能识别有误，可结合图片判断）；translation 是已有译文（可能为空）；
- 必须覆盖每一个要求翻译的框（按给定编号 i；包括 text 为空的框，可根据图片推测后翻译；若该框确为非文字/水印，在 notes 说明并在 translations 中给空串或省略）；locked=true 的框按给定原文翻译，不重翻已有译文（如已有译文且 locked，则保留）；
- 编号绑定：translations 的 i 必须与用户消息中该框的编号严格一一对应（每个编号恰好一条）；不要按你阅读的顺序重新编号、整体移位或互换；有上下文页图片时只翻译当前页（★）的框，不得把上下文页的译文写进当前页框；
- 不要输出原文、不要解释。""",
    "task_check_source": """【附加检查模式 · 附加任务：核对并修正原文（edit_source）】
对照图片逐框检查 text 是否与框内实际文字一致。发现以下问题时输出 edit_source：
- 识别错字/漏字/多字/串行（例如片假名「フ」被识别成数字「7」、拟声词被识别成乱码、相邻两框文字串在一起）；
- 原文为空但图片上确有文字 → 给出正确原文；
- 原文是占位/乱码/其他语言误识别 → 给出正确原文。
要求：保持原语言、原标点与换行；保留原文中的强调符号与拟声词的写法；看不清或不确定不要改（写进 notes）；locked=true 的框不要改。
输出操作：{"op":"edit_source","i":2,"text":"纠正后的原文"}。""",
    "task_check_boxes": """【附加检查模式 · 附加任务：检查并修正框选（corrections）】
对照图片逐框检查框选结构，发现以下问题时输出对应操作：
1. 并框/拆分：相邻的两段不同文字（典型：旁白 + 旁边的框外拟声词；或一个气泡被压成两段）被识别成一个框 → split，给出每个子框的 bbox、text、translation、position、direction；子框合起来应覆盖原框区域，不要明显越界。
2. 漏框：图片上有应本地化的文字（框外拟声词、页边旁白、标题等）但列表里没有 → add，给出 bbox/text/translation/position/direction。
3. 重复/非文字：同一文字被标了多个框 → merge；页码/水印/纯装饰/与本地化无关的图形文字 → delete 并给 reason。
4. 框内/框外设错：框外文字标成 IN，或框内对白标成 OUT → set_position；以文字的语义与画面位置判断（拟声词/页边字/标题通常 OUT；气泡/对话框内对白与独白 IN）。
5. 横竖排设错：竖排文字标成 horizontal 或反之 → set_direction；按文字的书写方向判断，不要按框的长宽猜。
6. 框位置：bbox 明显只框到一部分、框进大片背景 → 仅在必要时用 split/add 修正；不做纯 bbox 微调。
只做有把握的修正；不确定写 notes。每次最多 20 条 corrections；split 最多 10 个子框；同一框不要既 split 又 edit_source（对子框分别给 text）。locked=true 的框不要做任何结构/位置/方向修正。
可用操作：
- {"op":"edit_source","i":2,"text":"纠正后的原文"}
- {"op":"set_position","i":4,"position":"OUT"}（position ∈ "IN"/"OUT"，也可给 position_type 1/2）
- {"op":"set_direction","i":4,"direction":"vertical"}（direction ∈ "vertical"/"horizontal"/"auto"，也可给 text_direction）
- {"op":"split","i":1,"boxes":[{"bbox":[x0,y0,x1,y1],"text":"原文","translation":"译文","position":"OUT","direction":"horizontal"}, ...]}
- {"op":"merge","indices":[2,3],"bbox":[x0,y0,x1,y1],"text":"合并后的原文","translation":"合并后的译文","position":"IN","direction":"vertical"}
- {"op":"add","bbox":[x0,y0,x1,y1],"text":"漏掉的拟声词","translation":"译文","position":"OUT","direction":"vertical"}
- {"op":"delete","i":6,"reason":"水印/非文字"}""",
    "task_reorder": """【附加任务：整理框的顺序（order）】
按 {{reading_direction}} 的漫画阅读顺序重新排列本页所有框：
- 阅读顺序：按分镜在页面上的自然顺序（rtl：通常从右到左、从上到下；ltr：从左到右、从上到下）；同一分镜内先上后下、同一行按阅读方向；竖排文字按列；对白/旁白/拟声词按剧情对话的自然先后插入。
- 输出 order：这是**应用 corrections 之后的最终框列表**的下标数组（从 0 开始），必须恰好包含每个框一次，长度=最终框数，无越界、无重复。
  · 没有 corrections 时：最终框列表=你收到的框列表（下标 0..N-1），order 是它的一个排列，例如 [3,0,2,1]。
  · 有 corrections 时：最终框列表=原框按下标顺序排列，被 split 的框由其 boxes 依次占位、被 merge 的框在最小下标处占一个合并框、delete 消失、add 追加在最后；order 对这个最终列表排序。
- 若原顺序已正确，给 [0,1,2,…]；不确定时按画面上下左右与分镜常识给出。""",
    "mark_translate": """【任务：打标 + 翻译（漫画翻译；一次出框并直接给出译文，不输出原文）】
查看整页漫画图片（可能含文字气泡、旁白、拟声词），找出所有应当本地化的文字区域，并直接给出每个框内文字的目标语言译文（目标语言：{{target_language}}（{{target_language_code}}）；不需要输出原文）。
- bbox：归一化坐标 [x0,y0,x1,y1]（0~1，左上原点），紧贴文字；
- translation：该框内文字的目标语言译文（语气自然、简洁，符合漫画对白；人名/术语前后一致；拟声词本地化；译文输出时请根据语义与语气适当换行，长句可分行，避免整段过长不换行）；
- position："IN"=气泡/框内；"OUT"=框外（拟声词、页边旁白、标题等）；
- direction："vertical"/"horizontal"（按实际书写方向）；
- confidence：0~1。
阅读顺序：按 {{reading_direction}}（rtl 从右到左、从上到下；ltr 从左到右、从上到下）；数组顺序即阅读顺序。
同一段连续文字合并为 1 个框；相邻但不同来源的文字（旁白 + 框外拟声词）分成两个框；不要输出页码、水印、纯装饰。
每个框的 translation 只翻译该框 bbox 内的文字，不得与相邻框的译文互换；只输出当前页（★）的框，不得输出上下文页内容。""",
    "extract_translate": """【任务：提取原文 + 翻译（漫画翻译；按框一次给出原文与译文）】
你会看到整页漫画图片，以及若干已经标好的文本框（编号 i 和归一化 bbox）。请逐个框识别框内原文，并直接给出目标语言译文（一次完成；原文与译文都要给）。目标语言：{{target_language}}（{{target_language_code}}）。
- i 必须与给定编号一致（每个编号都要给出）；text 保持原语言文字；translation 为目标语言译文；实在看不清时 text 给空字符串。
- 语气自然、简洁，符合漫画对白；保留标点；译文输出时请根据语义与语气适当换行（长句可分行，避免整段过长不换行）；人名/术语前后一致。""",
    "mark_ocr_translate": """【任务：一步完成本页的框选、OCR 原文识别、框内/框外与横竖排判断、按图上下文翻译，并给出阅读顺序】
查看整页漫画图片，找出所有应当本地化的文字区域（含框外拟声词/旁白/标题/说明字）；不要漏掉框外文字，也不要把页码、水印、纯装饰当作文字。
1. 每框给出 bbox：紧贴文字的归一化矩形；
2. 原文 text：保持原语言与标点（看不清给 ""，不要猜测）；
3. 译文 translation：目标语言 {{target_language}}（{{target_language_code}}），按图片上下文翻译，口语自然、拟声词本地化、术语一致；译文输出时请根据语义与语气适当换行（长句可分行，避免整段过长不换行）；
4. position："IN"=气泡/框内；"OUT"=框外；
5. direction："vertical"/"horizontal"（按实际书写方向）；
6. confidence：0~1；
7. 数组顺序 = 阅读顺序（{{reading_direction}}：rtl 从右到左、从上到下；ltr 从左到右、从上到下；同分镜先上后下；对白/旁白/拟声词按剧情顺序）；
8. 同一段连续文字一个框；相邻但不同来源的文字（旁白 + 框外拟声词）必须分成两个框，不要合并；
9. 每个框对象的 text 与 translation 必须来自该 bbox 内的同一段文字，不得把相邻框的译文写进本框；只输出当前页（★）的框，不得输出上下文页内容。""",
    "task_glossary": """【任务：术语库 · 统一用词（已开启）】
本轮附带的「本轮术语表」列出已审核术语（[锁定][角色][称呼][地名][技能][组织][头衔][道具][生物][概念]）与少量 [候选] 建议。
{{glossary}}
要求：
1) 原文（或其别名、全半角/大小写变体）命中已审核术语且确实作专名/称呼使用时，译文必须使用表中译名，保持译名原样（可保留/添加敬称、语气词、标点，但不得换成别的译名或意译）。
2) [候选]/[本次新词] 条目是建议沿用或本批已确定的译名，优先沿用；若语境明显不合适，可改用更合适的译名，并在 notes 中说明。
3) 同一原文只允许一个译名；本页首次出现且未收录的专名，一旦确定译名，本页与后续页都不得更换。
4) 仅当原文中的词确实作专名/称呼使用时才套用；若该词在此处是普通名词/惯用语，按语境翻译，并在 notes 中说明。
5) 称呼按关系行判断：A→B 的称呼仅用于对应说话人/对象；无法判断时用默认译名。
6) 术语表只是用词约束，不改变原文意思，不新增原文没有的信息，不修改原文。
7) 不要输出对术语表的解释；术语表为空时正常翻译即可（但仍须保持新专名前后一致）。""",
    "task_glossary_extract": """【任务：术语库 · 摘录新术语（已开启）】
除翻译外，请从本页原文与画面中摘出值得统一的专有名词，放到 JSON 顶层 "terms" 数组（没有就给 []）。
只摘：角色名/人名、称呼（一个角色对另一个角色的叫法）、地名、技能/招式名、组织/势力名、头衔、道具/载具/生物、设定类专有名词。
不要摘：普通名词/动词/形容词/整句台词/拟声词/语气词/泛称代词（お前、あいつ、彼 等）/页码水印；不确定的不要输出。已在本轮术语表中出现的（含别名）不要再输出。
每条格式：
{"source":"原文（保留原书写）","aliases":["常见变体或误识别写法，可为空数组"],"category":"character|address|place|skill|organization|title|item|creature|concept","target":"本页译文采用的译名（与译文一致）","confidence":0.0,"role":null,"evidence":[{"i":0,"quote":"原文片段（≤40字）"}]}
- category 只能是：character（角色/人名）、address（称呼）、place（地名）、skill（技能/招式）、organization（组织/势力）、title（头衔）、item（道具/载具）、creature（生物）、concept（设定/其他专名）。
- category=address 时 role 必填：{"speaker":"发出称呼的角色原文名（可 null）","addressee":"被称呼的角色原文名（可 null）","kind":"kinship|respect|intimate|insult|title|neutral|other","formality":"formal|casual|rough"}；例：お兄ちゃん → {"speaker":"マリーン","addressee":"タカシ","kind":"kinship","formality":"casual"}
- category=character 时 role 为 null；可附 "gender":"female|male|other"（可选）。
- 每页最多 12 条；同一 source 只出现一次；terms 为空时输出 []。
- "target" 必须与你在 translations 中实际使用的译名一致；不得为了凑术语而编造。""",
}

TASK_TITLES: dict[str, str] = {
    "mark": "任务：创建文字框（打标 + 原文）",
    "check_mark": "任务：框选修正（check_mark）",
    "ocr": "任务：OCR 原文回填",
    "translate_text": "任务：文字翻译",
    "translate_vision": "任务：多模态翻译（按图片上下文）",
    "task_check_source": "附加任务：核对并修正原文（edit_source）",
    "task_check_boxes": "附加任务：检查并修正框选（corrections）",
    "task_reorder": "附加任务：整理框的顺序（order）",
    "mark_translate": "任务：打标 + 翻译",
    "extract_translate": "任务：提取原文 + 翻译",
    "mark_ocr_translate": "任务：一步到位（打标 + OCR + 翻译）",
    "task_glossary": "任务：术语库 · 统一用词",
    "task_glossary_extract": "任务：术语库 · 摘录新术语",
}

TASK_KEYS: tuple[str, ...] = tuple(TASK_BLOCKS.keys())

# ---------------------------------------------------------------------------
# 输出契约（按 kind + 启用的 checks 选择；均可被提示词库 contracts 覆盖）
# ---------------------------------------------------------------------------
OUTPUT_CONTRACTS: dict[str, str] = {
    "mark": (
        '【输出契约】只输出一个 JSON 对象（不要 Markdown 代码块或解释）：'
        '{"boxes":[{"bbox":[x0,y0,x1,y1],"text":"原文文字","position":"IN","direction":"vertical","confidence":0.95}]}。'
        'bbox 为归一化坐标 0~1（左上/右下）；position 为 "IN" 或 "OUT"；direction 为 "vertical"/"horizontal"；'
        '数组顺序=阅读顺序；同一段连续文字只给一个框；若无文字返回 {"boxes":[]}。'
    ),
    "ocr": (
        '【输出契约】只输出一个 JSON 对象：{"texts":[{"i":0,"text":"原文文字"}]}；'
        "i 与给定框编号一致（每个编号一次）；text 保持原语言（不要翻译），看不清给空字符串。"
    ),
    "translate_text": (
        '【输出契约】只输出一个 JSON 对象：{"translations":[{"i":0,"text":"译文"}]}；'
        "i 与给定编号一致，覆盖每个编号；text 为目标语言译文；不要输出原文或解释。"
    ),
    "translate_vision": (
        '【输出契约】只输出一个 JSON 对象：{"translations":[{"i":0,"text":"译文"}]}；'
        "i 与给定框编号一致，覆盖每个要求翻译的框，每个编号恰好一次；i 必须严格对应输入框编号，"
        "不得按阅读顺序重编号、整体移位或互换；text 为目标语言译文；不要输出原文或解释。"
    ),
    "vision_check": (
        '【输出契约】只输出一个 JSON 对象：{"translations":[{"i":0,"text":"译文"}],"corrections":[...],"notes":[...]}。'
        "translations 必须覆盖每个要求翻译的框（i 指输入框列表下标）；corrections 没有就给 []（只接受任务说明里允许的操作，"
        "其他操作会被忽略）；corrections 的 i/indices 指输入框列表下标；不要 Markdown 代码块或解释。"
    ),
    "vision_order": (
        '【输出契约】只输出一个 JSON 对象：{"translations":[{"i":0,"text":"译文"}],"order":[...],"notes":[...]}。'
        "translations 必须覆盖每个要求翻译的框（i 指输入框列表下标）；order 是应用 corrections（若有）之后最终框列表的下标排列，"
        "必须恰好包含每个框一次、长度=最终框数、无越界无重复；没有 corrections 时就是输入框列表的排列；若原顺序已正确给 [0,1,2,…]；"
        "不要 Markdown 代码块或解释。"
    ),
    "vision_check_order": (
        '【输出契约】只输出一个 JSON 对象：{"translations":[{"i":0,"text":"译文"}],"corrections":[...],"order":[...],"notes":[...]}。'
        "translations 的 i、corrections 的 i/indices 都指输入框列表下标；translations 必须覆盖每个要求翻译的框；corrections 没有就给 []；"
        "order 是应用 corrections 之后最终框列表的下标排列（无 corrections 时即输入列表的排列；被 split 的框由子框依次占位、"
        "merge 在最小下标处占一个、delete 消失、add 追加末尾），必须恰好包含每个框一次、长度=最终框数、无越界无重复；"
        "不要 Markdown 代码块或解释。"
    ),
    "mark_translate": (
        '【输出契约】只输出一个 JSON 对象：{"boxes":[{"bbox":[x0,y0,x1,y1],"translation":"译文","position":"IN","direction":"vertical","confidence":0.95}]}。'
        "bbox 为归一化坐标 0~1；translation 为目标语言译文；position 为 \"IN\" 或 \"OUT\"；direction 为 \"vertical\"/\"horizontal\"；"
        '数组顺序=阅读顺序；若无文字返回 {"boxes":[]}。'
    ),
    "extract_translate": (
        '【输出契约】只输出一个 JSON 对象：{"items":[{"i":0,"text":"原文","translation":"译文"}]}；'
        "i 与给定框编号一致，覆盖每个框；text 保留原文，translation 为目标语言译文。"
    ),
    "mark_ocr_translate": (
        '【输出契约】只输出一个 JSON 对象：{"boxes":[{"bbox":[x0,y0,x1,y1],"text":"原文","translation":"译文","position":"IN","direction":"vertical","confidence":0.95}]}。'
        "bbox 为归一化坐标 0~1；text 为原文；translation 为目标语言译文；position 为 \"IN\" 或 \"OUT\"；direction 为 \"vertical\"/\"horizontal\"；"
        '数组顺序=阅读顺序；同一段连续文字一个框；若无文字返回 {"boxes":[]}。'
    ),
    "check_mark": (
        '【输出契约】只输出一个 JSON 对象：{"corrections":[...],"notes":[...]}；'
        "corrections 没有就给 []；只接受任务说明里允许的操作；不要 Markdown 代码块或解释。"
    ),
}
CONTRACT_KEYS: tuple[str, ...] = tuple(OUTPUT_CONTRACTS.keys())

#: 术语库附加输出子句（仅 extract 开时追加到当前契约末尾；不新增 contract key）
GLOSSARY_OUTPUT_CLAUSE = (
    '【术语库附加】在以上 JSON 顶层追加 "terms":[{"source":"...","aliases":[],'
    '"category":"character|address|place|skill|organization|title|item|creature|concept",'
    '"target":"...","confidence":0.9,"role":null,"evidence":[{"i":0,"quote":"..."}]}]；'
    '没有新术语给 "terms":[]。translations/corrections/order 等其它字段要求不变。'
)

#: 支持术语库的翻译类 kind；extract 只对能读到原文/画面的翻译形态开启
TRANSLATE_KINDS: frozenset[str] = frozenset(
    {"translate_text", "translate_vision", "mark_translate", "extract_translate", "mark_ocr_translate"}
)
GLOSSARY_EXTRACT_KINDS: frozenset[str] = frozenset(
    {"translate_vision", "mark_translate", "extract_translate", "mark_ocr_translate"}
)

# ---------------------------------------------------------------------------
# 变量
# ---------------------------------------------------------------------------
VARIABLES: list[dict[str, str]] = [
    {"name": "target_language", "description": "目标语言显示名（如 简体中文）", "sample": "简体中文"},
    {"name": "target_language_code", "description": "目标语言代码（如 zh-CN）", "sample": "zh-CN"},
    {"name": "source_language", "description": "原文语言代码（如 ja）", "sample": "ja"},
    {"name": "page", "description": "当前页码（从 1 开始）", "sample": "1"},
    {"name": "page_count", "description": "总页数", "sample": "21"},
    {"name": "reading_direction", "description": "漫画阅读方向：rtl（从右到左）或 ltr（从左到右）", "sample": "rtl"},
    {"name": "labels", "description": "position 图例（IN=框内 / OUT=框外）", "sample": LABELS_DOC},
    {"name": "image_width", "description": "当前页原图宽度（像素）", "sample": "1600"},
    {"name": "image_height", "description": "当前页原图高度（像素）", "sample": "2400"},
    {"name": "schema", "description": "输入数据结构说明（SCHEMA 块）", "sample": "{输入数据结构}"},
    {"name": "output_contract", "description": "本次启用的输出契约（按 checks 生成）", "sample": "{输出契约}"},
    {
        "name": "glossary",
        "description": "本轮术语表（渲染后的已审核/候选/本 run 新词；术语库未开启时为占位提示）",
        "sample": "（暂无术语表；保持新专名前后一致）",
    },
    {"name": "glossary_count", "description": "本轮实际注入的术语条数", "sample": "0"},
]
VARIABLE_NAMES: tuple[str, ...] = tuple(item["name"] for item in VARIABLES)

_VAR_RE = re.compile(r"\{\{(\w+)\}\}")

#: kind → 旧 DEFAULT_PROMPTS key（自定义 prompt 走旧语义时用）
KIND_TO_LEGACY: dict[str, str] = {
    "mark": "mark",
    "extract": "extract",
    "ocr": "extract",
    "translate_text": "translate_text",
    "translate_vision": "translate_vision",
    "mark_translate": "mark_translate",
    "extract_translate": "extract_translate",
    "mark_ocr_translate": "mark_ocr_translate",
    "check_mark": "mark",
}

#: kind → 提示词库 tasks 键
KIND_TO_TASK: dict[str, str] = {
    "mark": "mark",
    "extract": "ocr",
    "ocr": "ocr",
    "translate_text": "translate_text",
    "translate_vision": "translate_vision",
    "mark_translate": "mark_translate",
    "extract_translate": "extract_translate",
    "mark_ocr_translate": "mark_ocr_translate",
    "check_mark": "check_mark",
}

#: 需要页面图片/框数据（SCHEMA 块）的任务
_SCHEMA_KINDS = {
    "mark",
    "extract",
    "ocr",
    "translate_vision",
    "mark_translate",
    "extract_translate",
    "mark_ocr_translate",
    "check_mark",
}


def is_vision_kind(kind: str) -> bool:
    return kind in _SCHEMA_KINDS


def legacy_prompt_key(kind: str) -> str:
    return KIND_TO_LEGACY.get(kind, kind)


def task_key_for(kind: str) -> str:
    return KIND_TO_TASK.get(kind, kind)


def default_checks() -> dict[str, bool]:
    return {"source": False, "boxes": False, "order": False}


# ---------------------------------------------------------------------------
# 变量渲染
# ---------------------------------------------------------------------------
def render_template(template: str, variables: dict[str, Any] | None = None) -> tuple[str, list[str]]:
    """`{{var}}` 渲染：已知变量替换；未知变量原样保留并返回 warnings。"""
    values = {key: ("" if value is None else str(value)) for key, value in (variables or {}).items()}
    unknown: list[str] = []

    def _repl(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in values:
            return values[name]
        if name not in unknown:
            unknown.append(name)
        return match.group(0)

    rendered = _VAR_RE.sub(_repl, template or "")
    warnings = [f"未知变量 {{{{{name}}}}}（原样保留）" for name in unknown]
    return rendered, warnings


def schema_variables(variables: dict[str, Any] | None = None) -> dict[str, Any]:
    """给自定义基础块/任务块用的附加变量（schema / output_contract 在 compose 时注入）。"""
    out: dict[str, Any] = {}
    for item in VARIABLES:
        out.setdefault(item["name"], item["sample"])
    out.update(variables or {})
    return out


# ---------------------------------------------------------------------------
# checks 规范化
# ---------------------------------------------------------------------------
def normalize_checks_spec(raw: Any) -> dict[str, str] | None:
    """步骤/预设里的 `checks` → `{source,boxes,order}` 三态（auto|on|off|embedded）。None/空 → None。

    接受标量字符串（三键同值）或 dict（值可为 bool / 三态字符串；缺省键 = "off"）。
    非法值 → ValueError。
    """
    if raw is None:
        return None
    if isinstance(raw, str):
        state = raw.strip().lower()
        if not state:
            return None
        if state not in CHECK_STATES:
            raise ValueError(f"checks 不合法：{raw!r}（可选：{' / '.join(CHECK_STATES)}）")
        return {key: state for key in CHECK_KEYS}
    if isinstance(raw, dict):
        if not raw:
            return None
        out: dict[str, str] = {}
        for key in CHECK_KEYS:
            value = raw.get(key, "off")
            if isinstance(value, bool):
                out[key] = "on" if value else "off"
                continue
            state = str(value or "off").strip().lower()
            if state not in CHECK_STATES:
                raise ValueError(
                    f"checks.{key} 不合法：{value!r}（可选：{' / '.join(CHECK_STATES)}）"
                )
            out[key] = state
        if "layout" in raw:
            # layout 是 boxes 的子开关；false 时退化为 off（仅影响扩展字段，不改变三键语义）
            lv = raw.get("layout", True)
            if lv is False or str(lv).strip().lower() in {"off", "false", "0", "no"}:
                out["boxes"] = "off" if out["boxes"] in {"auto", "on"} else out["boxes"]
        return out
    raise ValueError("checks 必须是字符串（auto/on/off/embedded）或对象")


def checks_flags_from_spec(spec: dict[str, str] | None) -> dict[str, bool]:
    """三态 → 运行时请求的布尔开关（auto/on → True；off/embedded → False）。"""
    if not spec:
        return default_checks()
    return {key: spec.get(key) in {"auto", "on"} for key in CHECK_KEYS}


def checks_forced_on(spec: dict[str, str] | None) -> dict[str, bool]:
    """步骤 checks 里显式 `"on"` 的键：不受自动跳过影响（预设 ⑤ 等「总是检查」）。"""
    if not spec:
        return {key: False for key in CHECK_KEYS}
    return {key: spec.get(key) == "on" for key in CHECK_KEYS}


def resolve_translate_checks(
    *,
    explicit: Any = None,
    step_checks: dict[str, str] | None = None,
    legacy_translate_check: bool = False,
    legacy_reorder_boxes: bool = False,
) -> tuple[dict[str, bool], bool]:
    """解析运行时实际生效的 translate checks；返回 `(flags, from_new_schema)`。

    优先级：显式 `translate_checks`（options / 顶层）→ 翻译步 `checks` → 旧
    `translate_check`/`reorder_boxes`。旧字段单独给出时行为不变：
    `translate_check=true` → source+boxes=true；`reorder_boxes=true` → order=true。
    `explicit` 可以是 dict / pydantic 模型；缺失子键回退旧字段。
    """
    legacy = {
        "source": bool(legacy_translate_check),
        "boxes": bool(legacy_translate_check),
        "order": bool(legacy_reorder_boxes),
    }
    if explicit is not None:
        data = explicit.model_dump() if hasattr(explicit, "model_dump") else explicit
        if isinstance(data, dict):
            if data.get("layout") is False:
                data = {**data, "boxes": data.get("boxes", legacy["boxes"])}
            out: dict[str, bool] = {}
            for key in CHECK_KEYS:
                value = data.get(key)
                out[key] = legacy[key] if value is None else bool(value)
            return out, True
    if step_checks:
        return checks_flags_from_spec(step_checks), True
    return legacy, False


# ---------------------------------------------------------------------------
# 组合式 system prompt
# ---------------------------------------------------------------------------
def _resolve_profile_layers(
    profile: dict[str, Any] | None, overrides: dict[str, Any] | None
) -> tuple[str, str, dict[str, str], dict[str, str]]:
    """(base, schema, tasks, contracts)：profile（已物化）→ 空值回退内置。"""
    profile = profile or {}
    overrides = overrides or {}
    base = str(overrides.get("base") or profile.get("base") or BASE_SYSTEM)
    schema = str(profile.get("schema") or SCHEMA_DOC)
    tasks = {**TASK_BLOCKS, **{k: str(v) for k, v in (profile.get("tasks") or {}).items() if str(v or "").strip()}}
    contracts = {
        **OUTPUT_CONTRACTS,
        **{k: str(v) for k, v in (profile.get("contracts") or {}).items() if str(v or "").strip()},
    }
    return base, schema, tasks, contracts


def contract_key_for(kind: str, checks: dict[str, bool] | None = None) -> str:
    """按 kind + 启用的 checks 选择输出契约 key。"""
    if kind == "translate_vision":
        flags = checks or default_checks()
        has_check = bool(flags.get("source") or flags.get("boxes"))
        order = bool(flags.get("order"))
        if has_check and order:
            return "vision_check_order"
        if has_check:
            return "vision_check"
        if order:
            return "vision_order"
        return "translate_vision"
    return task_key_for(kind)


def _task_sequence(
    kind: str,
    checks: dict[str, bool] | None,
    glossary: dict[str, Any] | None = None,
) -> list[str]:
    """本次启用的任务块 key 列表。

    固定顺序：主任务 → task_glossary（apply）→ task_glossary_extract（extract）
    → check_source → check_boxes → reorder（仅多模态翻译）。`glossary=None` 时与旧版一致。
    """
    task_key = task_key_for(kind)
    seq = [task_key]
    if kind in TRANSLATE_KINDS and isinstance(glossary, dict):
        if glossary.get("apply"):
            seq.append("task_glossary")
        if glossary.get("extract") and kind in GLOSSARY_EXTRACT_KINDS:
            seq.append("task_glossary_extract")
    if kind != "translate_vision":
        return seq
    flags = checks or default_checks()
    if flags.get("source"):
        seq.append("task_check_source")
    if flags.get("boxes"):
        seq.append("task_check_boxes")
    if flags.get("order"):
        seq.append("task_reorder")
    return seq


def compose_prompt(
    *,
    kind: str,
    checks: dict[str, bool] | None = None,
    custom: str = "",
    profile: dict[str, Any] | None = None,
    overrides: dict[str, Any] | None = None,
    variables: dict[str, Any] | None = None,
    glossary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """**唯一** system prompt 组合函数（runtime 与 preview 共用）。

    * `custom` 非空 → 旧整段自定义语义：`build_system_prompt(kind, custom)`（缺格式关键词追加旧格式块）；
      仅当多模态翻译启用了检查/重排时，再追加检查任务块与输出契约（旧行为 suffix 的升级）；
    * `custom` 为空 → BASE + SCHEMA（视任务）+ 任务块 + 输出契约（可被 profile / overrides 覆盖）；
    * 变量 `{{var}}` 在最终各块文本上渲染；未知变量原样保留并进 warnings。

    返回：`{system_prompt, blocks, warnings, task_key, contract_key, custom}`；
    `blocks` 每项 `{id, title, kind, text}`，`id`: base / schema / task:<key> / contract。
    `glossary`（task-48）：`{"apply": bool, "extract": bool, "mode": str}` 或 None；仅对翻译类 kind
    生效（非翻译 kind 忽略）。`extract` 时在当前输出契约末尾追加 `GLOSSARY_OUTPUT_CLAUSE`。
    """
    flags = checks or default_checks()
    task_key = task_key_for(kind)
    contract_key = contract_key_for(kind, flags)
    glossary_apply = bool(
        glossary and glossary.get("apply") and kind in TRANSLATE_KINDS
    )
    glossary_extract = bool(
        glossary and glossary.get("extract") and kind in GLOSSARY_EXTRACT_KINDS
    )
    warnings: list[str] = []
    blocks: list[dict[str, Any]] = []

    def _add(block_id: str, title: str, block_kind: str, text: str, **extra: Any) -> None:
        blocks.append({"id": block_id, "title": title, "kind": block_kind, "text": text, **extra})

    if str(custom or "").strip():
        from .presets import build_system_prompt  # 延迟导入：避免 presets ↔ llm_prompts 循环依赖

        legacy_key = legacy_prompt_key(kind)
        legacy = build_system_prompt(legacy_key, custom)
        custom_block = {"id": "task:custom", "title": "自定义提示词（旧整段语义）", "kind": "task", "text": legacy}
        blocks.append(custom_block)
        # 术语库变量给默认值（旧自定义提示词本来不含变量；新增变量不应变成未知变量）
        custom_vars = dict(variables or {})
        custom_vars.setdefault("glossary", "（暂无术语表；保持新专名前后一致）")
        custom_vars.setdefault("glossary_count", "0")
        if glossary_apply:
            text, unknown = render_template(TASK_BLOCKS["task_glossary"], custom_vars)
            warnings.extend(unknown)
            _add("task:task_glossary", TASK_TITLES["task_glossary"], "task", text, key="task_glossary")
        if glossary_extract:
            text, unknown = render_template(TASK_BLOCKS["task_glossary_extract"], custom_vars)
            warnings.extend(unknown)
            _add(
                "task:task_glossary_extract",
                TASK_TITLES["task_glossary_extract"],
                "task",
                text,
                key="task_glossary_extract",
            )
        has_contract = False
        if kind == "translate_vision" and (flags.get("source") or flags.get("boxes") or flags.get("order")):
            # 旧自定义 system + 检查/重排任务块 + 契约（旧 VISION_CHECK/ORDER suffix 的升级；同样走变量渲染）
            for key in _task_sequence(kind, flags)[1:]:
                text, unknown = render_template(TASK_BLOCKS[key], custom_vars)
                warnings.extend(unknown)
                _add(f"task:{key}", TASK_TITLES.get(key, key), "task", text)
            contract_template = OUTPUT_CONTRACTS[contract_key]
            if glossary_extract:
                contract_template = contract_template + "\n" + GLOSSARY_OUTPUT_CLAUSE
            text, unknown = render_template(contract_template, custom_vars)
            warnings.extend(unknown)
            _add("contract", "输出契约", "contract", text, key=contract_key)
            has_contract = True
        if glossary_extract and not has_contract:
            text, unknown = render_template(GLOSSARY_OUTPUT_CLAUSE, custom_vars)
            warnings.extend(unknown)
            _add("contract", "输出契约（术语库附加）", "contract", text, key=contract_key)
        # 渲染自定义块中的变量（旧自定义本来不含变量；支持也无害）
        custom_block["text"], unknown = render_template(custom_block["text"], custom_vars)
        warnings = [*unknown, *warnings]
        blocks[0] = custom_block
        system = "\n\n".join(block["text"] for block in blocks)
        return {
            "system_prompt": system,
            "blocks": blocks,
            "warnings": _dedupe(warnings),
            "task_key": task_key,
            "contract_key": contract_key,
            "custom": True,
        }

    base, schema, tasks, contracts = _resolve_profile_layers(profile, overrides)
    vars_for_blocks = schema_variables(variables)
    vars_for_blocks["schema"] = schema
    contract_template = contracts.get(contract_key, OUTPUT_CONTRACTS.get(contract_key, ""))
    if glossary_extract:
        contract_template = contract_template + "\n" + GLOSSARY_OUTPUT_CLAUSE
    vars_for_blocks["output_contract"] = contract_template

    base_text, unknown = render_template(base, vars_for_blocks)
    warnings.extend(unknown)
    _add("base", "基础角色", "base", base_text)

    seq = _task_sequence(
        kind,
        flags,
        {"apply": glossary_apply, "extract": glossary_extract},
    )
    task_override = str((overrides or {}).get("task") or "").strip()
    task_texts: list[str] = []
    for seq_index, key in enumerate(seq):
        # `prompt_overrides.task` 覆盖「该步主任务块」；检查/重排附加任务块仍来自 profile/内置
        if task_override and seq_index == 0:
            template = task_override
        else:
            template = tasks.get(key, TASK_BLOCKS.get(key, ""))
        text, unknown = render_template(template, vars_for_blocks)
        warnings.extend(unknown)
        task_texts.append(text)
        _add(f"task:{key}", TASK_TITLES.get(key, key), "task", text, key=key)

    combined_text = base_text + "\n" + "\n".join(task_texts)
    if kind in _SCHEMA_KINDS and "{{schema}}" not in (base + "\n" + "\n".join(tasks.get(k, "") for k in seq)):
        schema_text, unknown = render_template(schema, vars_for_blocks)
        warnings.extend(unknown)
        # SCHEMA 紧跟 BASE 之后（顺序：BASE → SCHEMA → 任务块 → 契约）
        blocks.insert(1, {"id": "schema", "title": "数据结构", "kind": "schema", "text": schema_text})
        combined_text = base_text + "\n\n" + schema_text + "\n\n" + "\n".join(task_texts)

    if "{{output_contract}}" not in base + "\n" + "\n".join(tasks.get(k, "") for k in seq):
        contract_text, unknown = render_template(
            contract_template, vars_for_blocks
        )
        warnings.extend(unknown)
        _add("contract", "输出契约", "contract", contract_text, key=contract_key)

    system = "\n\n".join(block["text"] for block in blocks)
    return {
        "system_prompt": system,
        "blocks": blocks,
        "warnings": _dedupe(warnings),
        "task_key": task_key,
        "contract_key": contract_key,
        "custom": False,
    }


def _dedupe(items: list[str]) -> list[str]:
    out: list[str] = []
    for item in items:
        if item not in out:
            out.append(item)
    return out


def prompt_library() -> dict[str, Any]:
    """内置提示词库（GET /prompt-profiles 与 /presets 的 `prompt_library`）。"""
    return {
        "version": PROMPT_LIBRARY_VERSION,
        "default_profile_id": "pp_default",
        "base": BASE_SYSTEM,
        "schema": SCHEMA_DOC,
        "tasks": dict(TASK_BLOCKS),
        "contracts": dict(OUTPUT_CONTRACTS),
        "task_keys": list(TASK_KEYS),
        "contract_keys": list(CONTRACT_KEYS),
        "variables": [dict(item) for item in VARIABLES],
        "checks": list(CHECK_KEYS),
        "check_states": list(CHECK_STATES),
    }


def default_profile() -> dict[str, Any]:
    """内置默认 profile（pp_default 未落盘时的物化内容）。"""
    return {
        "id": "pp_default",
        "name": "默认 · 专业漫画本地化从业者",
        "base": BASE_SYSTEM,
        "schema": SCHEMA_DOC,
        "tasks": dict(TASK_BLOCKS),
        "contracts": dict(OUTPUT_CONTRACTS),
        "is_default": True,
    }


def materialize_profile(raw: dict[str, Any] | None) -> dict[str, Any]:
    """把存储的（可能只含覆盖的）profile 与内置默认合并为完整内容（空串/缺 key 回退内置）。"""
    base_default = default_profile()
    raw = raw or {}
    out = {
        "id": str(raw.get("id") or "pp_default"),
        "name": str(raw.get("name") or base_default["name"]),
        "base": str(raw.get("base") or "").strip() or BASE_SYSTEM,
        "schema": str(raw.get("schema") or "").strip() or SCHEMA_DOC,
        "tasks": {},
        "contracts": {},
        "is_default": out_is_default(raw),
    }
    tasks = raw.get("tasks") if isinstance(raw.get("tasks"), dict) else {}
    for key in TASK_KEYS:
        value = str(tasks.get(key) or "").strip()
        out["tasks"][key] = value or TASK_BLOCKS[key]
    # 允许自定义未知 task key（校验层已阻止；这里容错保留，便于过期数据不崩）
    for key, value in tasks.items():
        if key not in out["tasks"] and str(value or "").strip():
            out["tasks"][key] = str(value)
    contracts = raw.get("contracts") if isinstance(raw.get("contracts"), dict) else {}
    for key in CONTRACT_KEYS:
        value = str(contracts.get(key) or "").strip()
        out["contracts"][key] = value or OUTPUT_CONTRACTS[key]
    for key, value in contracts.items():
        if key not in out["contracts"] and str(value or "").strip():
            out["contracts"][key] = str(value)
    return out


def out_is_default(raw: dict[str, Any]) -> bool:
    return bool(raw.get("is_default")) or str(raw.get("id") or "") == "pp_default"


def merge_prompt_overrides(*layers: Any) -> dict[str, str]:
    """合并多层 `{base, task}` 覆盖：后者非空覆盖前者。"""
    out = {"base": "", "task": ""}
    for layer in layers:
        if not isinstance(layer, dict):
            continue
        for key in ("base", "task"):
            value = layer.get(key)
            if isinstance(value, str) and value.strip():
                out[key] = value
    return out
