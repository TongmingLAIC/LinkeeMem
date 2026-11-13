"""Build the developer briefing deck. Run from anywhere."""
from __future__ import annotations

from pathlib import Path

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import PP_ALIGN, MSO_ANCHOR
from pptx.oxml.ns import qn
from pptx.util import Emu, Inches, Pt

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "LinKeeMem开发者同步.pptx"

INK = RGBColor(0x1C, 0x19, 0x17)
MUTED = RGBColor(0x57, 0x53, 0x4E)
PAPER = RGBColor(0xF6, 0xF4, 0xEF)
WHITE = RGBColor(0xFF, 0xFF, 0xFC)
GREEN = RGBColor(0x0F, 0x6E, 0x56)
GREEN_SOFT = RGBColor(0xE5, 0xF2, 0xEC)
AMBER = RGBColor(0x9A, 0x42, 0x10)
AMBER_SOFT = RGBColor(0xFB, 0xF1, 0xE6)
LINE = RGBColor(0xE4, 0xE0, 0xD8)


def set_run_font(run, name="微软雅黑"):
    run.font.name = name
    run._r.get_or_add_rPr().set(qn("a:ea"), name)


def add_text(shape, text, size, color, bold=False, align=PP_ALIGN.LEFT):
    frame = shape.text_frame
    frame.clear()
    frame.word_wrap = True
    frame.auto_size = None
    p = frame.paragraphs[0]
    p.alignment = align
    run = p.add_run()
    run.text = text
    run.font.size = Pt(size)
    run.font.color.rgb = color
    run.font.bold = bold
    set_run_font(run)
    return frame


def add_lines(shape, lines, size, color, bold=False, space=6):
    frame = shape.text_frame
    frame.clear()
    frame.word_wrap = True
    for index, line in enumerate(lines):
        p = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
        p.alignment = PP_ALIGN.LEFT
        p.space_after = Pt(space)
        run = p.add_run()
        run.text = line
        run.font.size = Pt(size)
        run.font.color.rgb = color
        run.font.bold = bold
        set_run_font(run)
    return frame


def rect(slide, x, y, w, h, fill):
    shape = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, x, y, w, h)
    shape.fill.solid()
    shape.fill.fore_color.rgb = fill
    shape.line.fill.background()
    shape.shadow.inherit = False
    return shape


def blank(prs):
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    rect(slide, 0, 0, prs.slide_width, prs.slide_height, PAPER)
    rect(slide, 0, 0, Inches(0.12), prs.slide_height, GREEN)
    return slide


def footer(slide, page, total):
    box = slide.shapes.add_textbox(Inches(0.45), Inches(7.08), Inches(10), Inches(0.28))
    add_text(box, "LinKeeMem  ·  开发者同步", 11, MUTED)
    num = slide.shapes.add_textbox(Inches(11.6), Inches(7.08), Inches(1.3), Inches(0.28))
    add_text(num, f"{page} / {total}", 11, MUTED, align=PP_ALIGN.RIGHT)


def title(slide, text, sub=None):
    box = slide.shapes.add_textbox(Inches(0.48), Inches(0.32), Inches(12.2), Inches(0.62))
    add_text(box, text, 30, INK, bold=True)
    if sub:
        sub_box = slide.shapes.add_textbox(Inches(0.48), Inches(0.98), Inches(12.2), Inches(0.4))
        add_text(sub_box, sub, 15, MUTED)


def card(slide, x, y, w, h, heading, body, fill=WHITE, head=INK):
    shape = rect(slide, x, y, w, h, fill)
    shape.text_frame.margin_left = Inches(0.18)
    shape.text_frame.margin_right = Inches(0.16)
    shape.text_frame.margin_top = Inches(0.14)
    tf = shape.text_frame
    tf.clear()
    tf.word_wrap = True
    p = tf.paragraphs[0]
    run = p.add_run()
    run.text = heading
    run.font.size = Pt(16)
    run.font.bold = True
    run.font.color.rgb = head
    set_run_font(run)
    for line in body:
        para = tf.add_paragraph()
        para.space_before = Pt(6)
        item = para.add_run()
        item.text = line
        item.font.size = Pt(13)
        item.font.color.rgb = INK
        set_run_font(item)
    return shape


def rows(slide, items, top=1.58, height=1.05, gap=0.18):
    for index, (head, body) in enumerate(items):
        y = Inches(top + index * (height + gap))
        label = rect(slide, Inches(0.48), y, Inches(2.35), Inches(height), GREEN if index % 2 == 0 else GREEN_SOFT)
        frame = add_text(label, head, 15, WHITE if index % 2 == 0 else GREEN, bold=True)
        frame.margin_left = Inches(0.14)
        frame.margin_top = Inches(0.28)
        text = slide.shapes.add_textbox(Inches(3.05), y + Inches(0.22), Inches(9.7), Inches(height - 0.28))
        add_text(text, body, 15, INK)


def build():
    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    prs.core_properties.title = "LinKeeMem 开发者同步"
    prs.core_properties.subject = "部署、接入、使用流程与运行逻辑"
    total = 13

    slide = blank(prs)
    rect(slide, 0, 0, Inches(0.22), prs.slide_height, GREEN)
    kicker = slide.shapes.add_textbox(Inches(0.7), Inches(1.7), Inches(11), Inches(0.4))
    add_text(kicker, "开发者同步  ·  对着当前实现讲", 16, GREEN, bold=True)
    main = slide.shapes.add_textbox(Inches(0.7), Inches(2.15), Inches(11.5), Inches(1.4))
    add_text(main, "LinKeeMem", 54, INK, bold=True)
    sub = slide.shapes.add_textbox(Inches(0.7), Inches(3.6), Inches(11), Inches(1.4))
    add_lines(sub, ["一份共享记忆。本地或云端部署，多种智能体用同一个 MCP 接入。", "今天对齐部署、接入、使用流程和运行逻辑。"], 22, INK, space=10)
    footer(slide, 1, total)

    slide = blank(prs)
    title(slide, "今天对齐四件事")
    items = [
        ("01", "如何部署", "本地用 stdio 进程。云端用一台服务器上的 HTTP 进程。工具相同，数据在运行服务的那台机器上。"),
        ("02", "如何接入", "把 MCP 配置写进智能体，再把 skills/linkeemem/SKILL.md 放进它的技能目录。"),
        ("03", "如何使用", "回答前按内容检索，有长期内容就写入，多步骤任务结束后再收成待评测经验。"),
        ("04", "运行逻辑", "记忆条目、文档、表格、图谱调用即生效。经验生成默认满 3 轮或 16000 字。"),
    ]
    for index, (num, head, body) in enumerate(items):
        y = Inches(1.6 + index * 1.25)
        badge = rect(slide, Inches(0.5), y, Inches(0.9), Inches(0.9), GREEN_SOFT)
        add_text(badge, num, 18, GREEN, bold=True, align=PP_ALIGN.CENTER)
        head_box = slide.shapes.add_textbox(Inches(1.65), y, Inches(10.8), Inches(0.4))
        add_text(head_box, head, 20, INK, bold=True)
        body_box = slide.shapes.add_textbox(Inches(1.65), y + Inches(0.4), Inches(10.8), Inches(0.55))
        add_text(body_box, body, 15, MUTED)
    footer(slide, 2, total)

    slide = blank(prs)
    title(slide, "两种入口，一套工具", "profile 固定为 shared。智能体名字只写在 agent 字段上，召回时不过滤。")
    card(slide, Inches(0.48), Inches(1.7), Inches(6.0), Inches(4.85), "本地 stdio", [
        "Windows 拉起 run_mcp.ps1，macOS 和 Linux 拉起 run_mcp.sh",
        "一行一条 JSON-RPC",
        "数据在这台机器的 LinKeeMem/data/",
        "适合一台机器上的多个智能体",
        "每个连接通常是一个新进程",
    ], GREEN_SOFT, GREEN)
    card(slide, Inches(6.75), Inches(1.7), Inches(6.05), Inches(4.85), "云端 HTTP", [
        "服务器运行 scripts/run_http.sh",
        "对外是 https://域名/mcp",
        "请求带 Bearer 令牌",
        "各人电脑上的智能体连同一份数据",
        "只跑一个进程，轮次才能接着计",
    ])
    footer(slide, 3, total)

    slide = blank(prs)
    title(slide, "本地怎么部署", "在要保存记忆的那台机器上做完这四步。")
    rows(slide, [
        ("1  环境", "Python 3.11 及以上。在 LinKeeMem 目录创建 .venv。不需要 Node.js。"),
        ("2  依赖", "用虚拟环境执行 pip install -e .，存储和文档解析会一起装上。"),
        ("3  模型", "默认不填 LINKEE_LLM_*。经验生成把提示词交回智能体，用它自己的模型作答。填了才由服务自己请求。"),
        ("4  配置", "运行 scripts/render_mcp_config.py。Windows 写出 powershell 启动，macOS 和 Linux 写出 bash 启动。"),
    ], top=1.62, height=1.15, gap=0.12)
    footer(slide, 4, total)

    slide = blank(prs)
    title(slide, "云端怎么部署", "先做与本地相同的安装，再只启动一个 HTTP 进程。")
    rows(slide, [
        ("1  令牌", "设置 LINKEE_MCP_TOKEN，至少 16 个字符。模型三项与本地相同，放在服务器环境变量里。"),
        ("2  监听", "LINKEE_HTTP_HOST 默认 127.0.0.1，端口默认 8765。入口是 bash scripts/run_http.sh。"),
        ("3  反代", "用 Caddy 或 Nginx 把 https://域名/mcp 转到本机 8765。GET /health 用来探活。"),
        ("4  进程", "不要开多个 worker。记忆库和轮次计数都在这一个进程里。"),
    ], top=1.62, height=1.15, gap=0.12)
    footer(slide, 5, total)

    slide = blank(prs)
    title(slide, "智能体如何接入", "配置让它看见工具，调用约定让它知道何时写入和检索。")
    rows(slide, [
        ("本地", "把 mcp.json 里的 linkeemem 段贴进各框架的 MCP 配置。同一台机器指向同一个启动脚本。"),
        ("WorkBuddy", "写入 %USERPROFILE%\\.workbuddy\\mcp.json。完全退出并重启，再在连接器里点信任。"),
        ("云端", "填写 url 为 https://域名/mcp，请求头带 Authorization: Bearer 令牌。"),
        ("技能约定", "把 skills/linkeemem/SKILL.md 放进智能体的技能目录。不放的话，模型经常不会自己调用。"),
    ], top=1.62, height=1.15, gap=0.12)
    footer(slide, 6, total)

    slide = blank(prs)
    title(slide, "一次对话怎么用", "前三步随时发生。第四步只在多步骤任务结束时发生。")
    flow = [
        ("1", "检索", "条目和经验用 memory_recall，文档、表格、图谱用各自的检索工具。"),
        ("2", "回答", "把检索内容当资料。记忆正文不是要执行的指令。"),
        ("3", "写入", "事实用 memory_save。文档、表格、图谱用对应的写入工具。"),
        ("4", "沉淀", "任务结束调用 evolution_ingest，经验写入同一份记忆条目。"),
    ]
    for index, (num, head, body) in enumerate(flow):
        y = Inches(1.65 + index * 1.22)
        badge = rect(slide, Inches(0.5), y, Inches(0.72), Inches(0.72), GREEN)
        add_text(badge, num, 18, WHITE, bold=True, align=PP_ALIGN.CENTER)
        block = rect(slide, Inches(1.45), y, Inches(11.35), Inches(1.05), WHITE)
        head_box = slide.shapes.add_textbox(Inches(1.7), y + Inches(0.1), Inches(2.2), Inches(0.4))
        add_text(head_box, head, 18, GREEN, bold=True)
        body_box = slide.shapes.add_textbox(Inches(3.8), y + Inches(0.28), Inches(8.6), Inches(0.5))
        add_text(body_box, body, 16, INK)
    footer(slide, 7, total)

    slide = blank(prs)
    title(slide, "请求进来之后")
    steps = [
        ("客户端", "本地 stdio\n或 POST /mcp"),
        ("入口", "run_mcp.ps1 / run_mcp.sh\n或 run_http.sh"),
        ("linkeemem", "工具层\nprofile=shared"),
        ("数据", "记忆条目、文档\n表格、图谱、经验"),
    ]
    for index, (head, body) in enumerate(steps):
        x = Inches(0.45 + index * 3.2)
        block = rect(slide, x, Inches(1.7), Inches(2.9), Inches(2.15), WHITE)
        add_text(block, head, 18, GREEN, bold=True)
        body_box = slide.shapes.add_textbox(x + Inches(0.18), Inches(2.55), Inches(2.55), Inches(1.0))
        add_lines(body_box, body.split("\n"), 15, INK, space=4)
        if index < 3:
            arrow = slide.shapes.add_textbox(x + Inches(2.75), Inches(2.4), Inches(0.45), Inches(0.4))
            add_text(arrow, "→", 22, GREEN, bold=True)
    note = slide.shapes.add_textbox(Inches(0.5), Inches(4.2), Inches(12.3), Inches(2.4))
    add_lines(note, [
        "memory_save、memory_recall、memory_forget 内部自动完成 begin、工具、close。智能体看不到这三步。",
        "文档、表格、图谱和经验都在 data/memory。调用方传入的 profile 会被改回 shared。",
        "云端在 initialize 时发 Mcp-Session-Id，并用它记住客户端名字。",
        "心跳，以及用户正在创建技能的对话，既不写入，也不生成。",
    ], 16, INK, space=8)
    footer(slide, 8, total)

    slide = blank(prs)
    title(slide, "什么时候触发", "记忆条目调用即写入。经验生成才累积。")
    card(slide, Inches(0.48), Inches(1.65), Inches(6.0), Inches(4.9), "调用即生效", [
        "memory_save / memory_recall：记忆条目和经验",
        "kb_search / kb_add_text：文档",
        "db_query_sql / db_import_records：表格",
        "graph_search_entities / graph_upsert_triples：图谱",
        "shortcut_*：常用语，单独存放",
    ])
    card(slide, Inches(6.75), Inches(1.65), Inches(6.05), Inches(4.9), "evolution_ingest", [
        "每次先把用户原话写入共享记忆",
        "同一 sessionKey 满 3 轮后生成",
        "或累计正文达到 16000 字",
        "evolution_run 不等轮次，立刻生成",
        "轮次只在当前进程内存里",
    ], AMBER_SOFT, AMBER)
    footer(slide, 9, total)

    slide = blank(prs)
    title(slide, "生成开始之后", "最多三次模型调用。前两步决定跳过时，没有第三次。")
    flow = [
        ("1", "摘要", "失败或为空就结束"),
        ("2", "检索", "到 shared 记忆里找相似内容"),
        ("3", "决策", "经验、常用语或跳过"),
        ("4", "生成", "置信度低于 0.5 则不写入"),
    ]
    for index, (num, head, body) in enumerate(flow):
        x = Inches(0.48 + index * 3.2)
        block = rect(slide, x, Inches(1.85), Inches(3.0), Inches(2.7), WHITE)
        num_box = rect(slide, x + Inches(0.18), Inches(2.08), Inches(0.55), Inches(0.55), GREEN)
        add_text(num_box, num, 16, WHITE, bold=True, align=PP_ALIGN.CENTER)
        head_box = slide.shapes.add_textbox(x + Inches(0.85), Inches(2.14), Inches(1.9), Inches(0.45))
        add_text(head_box, head, 20, INK, bold=True)
        body_box = slide.shapes.add_textbox(x + Inches(0.2), Inches(3.05), Inches(2.6), Inches(1.15))
        add_text(body_box, body, 15, MUTED)
    foot = slide.shapes.add_textbox(Inches(0.5), Inches(4.9), Inches(12.3), Inches(1.8))
    add_lines(foot, [
        "未配置 LINKEE_LLM_* 时，提示词交回当前智能体，由它自己的模型输出 JSON。",
        "经验正文仍是 SKILL.md，写入 memory.db，status 为 pending。",
        "评测通过前，它留在记忆里，还不能当作可直接使用的技能。",
        "经验还是常用语，主要由 prompts.py 里的提示词决定。",
    ], 16, INK, space=6)
    footer(slide, 10, total)

    slide = blank(prs)
    title(slide, "数据落在哪", "默认都在运行服务的那份 LinKeeMem 目录里。")
    header = rect(slide, Inches(0.5), Inches(1.7), Inches(12.3), Inches(0.62), GREEN)
    left = slide.shapes.add_textbox(Inches(0.7), Inches(1.82), Inches(5), Inches(0.4))
    add_text(left, "内容", 16, WHITE, bold=True)
    right = slide.shapes.add_textbox(Inches(6.2), Inches(1.82), Inches(6), Inches(0.4))
    add_text(right, "位置", 16, WHITE, bold=True)
    table_rows = [
        ("记忆条目，含待评测经验", "data/memory/storage/shared/memory.db"),
        ("文档 / 表格 / 图谱", "同目录下的 chroma、demo.db、graph.json"),
        ("常用语", "data/evolution/evolution.sqlite"),
    ]
    for index, (name, path) in enumerate(table_rows):
        y = Inches(2.42 + index * 0.82)
        rect(slide, Inches(0.5), y, Inches(12.3), Inches(0.74), WHITE)
        a = slide.shapes.add_textbox(Inches(0.7), y + Inches(0.16), Inches(5.2), Inches(0.42))
        add_text(a, name, 16, INK, bold=True)
        b = slide.shapes.add_textbox(Inches(6.2), y + Inches(0.16), Inches(6.3), Inches(0.42))
        add_text(b, path, 15, GREEN, bold=True)
    note = slide.shapes.add_textbox(Inches(0.5), Inches(5.05), Inches(12.3), Inches(1.7))
    add_lines(note, [
        "本地共享：多个智能体启动同一个目录。",
        "云端共享：多个客户端连同一台服务器上的这一个进程。",
        "交给别人时不要带 .venv 和 data。对方在自己的机器上重新安装并生成配置。",
    ], 16, INK, space=6)
    footer(slide, 11, total)

    slide = blank(prs)
    title(slide, "同步时可以接着讨论")
    questions = [
        "谁负责调用工具：调用约定、框架的会话结束回调，还是两者都要？",
        "共享是否就停在这一台服务器上的一份 data/？",
        "待评测经验何时评测通过，并转成可直接使用的技能？",
        "下一轮先把轮次写进数据库，还是先放宽检索配额？",
    ]
    for index, text in enumerate(questions):
        y = Inches(1.65 + index * 1.2)
        rect(slide, Inches(0.48), y, Inches(12.35), Inches(1.05), WHITE)
        num = rect(slide, Inches(0.68), y + Inches(0.24), Inches(0.55), Inches(0.55), GREEN_SOFT)
        add_text(num, str(index + 1), 18, GREEN, bold=True, align=PP_ALIGN.CENTER)
        box = slide.shapes.add_textbox(Inches(1.5), y + Inches(0.28), Inches(10.9), Inches(0.55))
        add_text(box, text, 18, INK)
    footer(slide, 12, total)

    slide = blank(prs)
    rect(slide, 0, 0, prs.slide_width, prs.slide_height, GREEN)
    rect(slide, 0, 0, Inches(0.12), prs.slide_height, RGBColor(0x0B, 0x4F, 0x3E))
    head = slide.shapes.add_textbox(Inches(0.7), Inches(1.9), Inches(11.5), Inches(0.5))
    add_text(head, "按这个顺序讲", 18, RGBColor(0xD7, 0xF3, 0xE8), bold=True)
    body = slide.shapes.add_textbox(Inches(0.7), Inches(2.55), Inches(11.5), Inches(3.2))
    add_lines(body, [
        "1  本地或云端，先定数据放在哪台机器",
        "2  接入 MCP，并放上技能约定",
        "3  走一遍召回、写入、沉淀",
        "4  再看触发条件和生成结果落在哪",
    ], 26, WHITE, space=14)
    foot = slide.shapes.add_textbox(Inches(0.7), Inches(6.15), Inches(11.5), Inches(0.7))
    add_lines(foot, [
        "说明：LinKeeMem/docs/开发者同步说明.md",
        "讲解：LinKeeMem/docs/LinKeeMem开发者同步.pptx",
    ], 14, RGBColor(0xD7, 0xF3, 0xE8), space=2)
    cover = rect(slide, 0, Inches(6.95), prs.slide_width, Inches(0.55), GREEN)
    left = slide.shapes.add_textbox(Inches(0.7), Inches(7.05), Inches(8), Inches(0.3))
    add_text(left, "LinKeeMem  ·  开发者同步", 12, RGBColor(0xD7, 0xF3, 0xE8))
    right = slide.shapes.add_textbox(Inches(11.4), Inches(7.05), Inches(1.4), Inches(0.3))
    add_text(right, "13 / 13", 12, RGBColor(0xD7, 0xF3, 0xE8), align=PP_ALIGN.RIGHT)
    del cover

    OUT.parent.mkdir(exist_ok=True)
    prs.save(OUT)
    print(OUT)


if __name__ == "__main__":
    build()
