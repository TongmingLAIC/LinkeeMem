"""生成 LinKeeMem 客户介绍 PPT。讲稿写在备注里。"""
from __future__ import annotations

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.oxml.ns import qn
from pptx.util import Emu, Inches, Pt

OUT = r"d:\通明湖研究院\项目\灵玑OS\智能体记忆引擎\记忆引擎\项目整合\LinKeeMem\docs\LinKeeMem客户介绍.pptx"

NAVY = RGBColor(0x14, 0x2B, 0x3D)
INK = RGBColor(0x1C, 0x2B, 0x36)
PAPER = RGBColor(0xF6, 0xF3, 0xEC)
WHITE = RGBColor(0xFF, 0xFF, 0xFF)
TEAL = RGBColor(0x0E, 0x7C, 0x66)
GOLD = RGBColor(0xA6, 0x7C, 0x32)
MUTED = RGBColor(0x5E, 0x6C, 0x74)
LINE = RGBColor(0xE2, 0xDB, 0xCE)
CARD = RGBColor(0xFF, 0xFF, 0xFF)

W, H = Inches(13.333), Inches(7.5)


def font(run, name, size, color, bold=False):
    run.font.name = name
    run.font.size = Pt(size)
    run.font.bold = bold
    run.font.color.rgb = color
    rpr = run._r.get_or_add_rPr()
    for tag in ("a:latin", "a:ea", "a:cs"):
        node = rpr.find(qn(tag))
        if node is None:
            node = rpr.makeelement(qn(tag), {})
            rpr.append(node)
        node.set("typeface", name)


def box(slide, text, x, y, w, h, size, color, bold=False, align=PP_ALIGN.LEFT, anchor=MSO_ANCHOR.TOP, name="微软雅黑"):
    shape = slide.shapes.add_textbox(x, y, w, h)
    frame = shape.text_frame
    frame.word_wrap = True
    frame.auto_size = None
    frame.margin_left = Emu(0)
    frame.margin_right = Emu(0)
    frame.margin_top = Emu(0)
    frame.margin_bottom = Emu(0)
    try:
        frame._txBody.bodyPr.set("anchor", {MSO_ANCHOR.TOP: "t", MSO_ANCHOR.MIDDLE: "ctr", MSO_ANCHOR.BOTTOM: "b"}[anchor])
    except Exception:
        pass
    paragraph = frame.paragraphs[0]
    paragraph.alignment = align
    run = paragraph.add_run()
    run.text = text
    font(run, name, size, color, bold)
    return shape


def rect(slide, x, y, w, h, fill):
    shape = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, x, y, w, h)
    shape.fill.solid()
    shape.fill.fore_color.rgb = fill
    shape.line.fill.background()
    return shape


def notes(slide, text):
    slide.notes_slide.notes_text_frame.text = text


def content_slide(prs, kicker, title):
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    rect(slide, 0, 0, W, H, PAPER)
    rect(slide, 0, 0, Inches(0.12), H, TEAL)
    box(slide, kicker, Inches(0.62), Inches(0.32), Inches(8), Inches(0.32), 13, TEAL, True)
    box(slide, title, Inches(0.62), Inches(0.64), Inches(12), Inches(0.62), 30, NAVY, True)
    box(slide, "LinKeeMem  ·  客户介绍", Inches(0.62), Inches(7.05), Inches(8), Inches(0.28), 11, MUTED)
    return slide


def build():
    prs = Presentation()
    prs.slide_width = W
    prs.slide_height = H
    prs.core_properties.title = "LinKeeMem 客户介绍"
    prs.core_properties.subject = "约 8 分钟"
    blank = prs.slide_layouts[6]

    cover = prs.slides.add_slide(blank)
    rect(cover, 0, 0, W, H, NAVY)
    rect(cover, 0, 0, Inches(0.18), H, TEAL)
    box(cover, "通明湖研究院", Inches(0.75), Inches(1.35), Inches(8), Inches(0.36), 16, GOLD, True)
    box(cover, "LinKeeMem", Inches(0.72), Inches(1.9), Inches(11), Inches(1.05), 60, WHITE, True)
    box(cover, "让多个智能体共用一份记忆", Inches(0.75), Inches(3.15), Inches(11), Inches(0.55), 28, RGBColor(0xD7, 0xE4, 0xDC))
    box(cover, "事实、做法、文档、表格和关系，记在同一个地方。\n换一个智能体，不用把背景再讲一遍。", Inches(0.75), Inches(4.05), Inches(10), Inches(0.9), 18, RGBColor(0xC5, 0xD0, 0xD6))
    box(cover, "客户介绍  ·  约 8 分钟", Inches(0.75), Inches(6.55), Inches(6), Inches(0.32), 14, GOLD)
    notes(cover, "各位好。今天用大约八分钟介绍 LinKeeMem。它解决的是一件具体的事：几个智能体一起干活时，记住的东西应该是同一份。用户说过的偏好、做过的决定、踩过的坑，不该换一个智能体就消失。接下来我会讲它记住什么、智能体怎么用、经验怎么沉淀，以及团队要不要分开管。")

    problem = content_slide(prs, "01  /  现在的问题", "每个智能体都在重新认识用户")
    points = [
        ("背景讲不完", "偏好、称呼、发布规则散落在不同对话里。换一个智能体，用户要把同一件事再说一遍。"),
        ("过程留不下来", "多步骤任务里真正跑通的命令和失败原因，停在那一次会话里。下次还是从头试。"),
        ("团队对不齐", "张三记住的发布窗口，李四的智能体看不到。结论各写各的，后面很难收成一份团队做法。"),
    ]
    for index, (head, body) in enumerate(points):
        y = Inches(1.7 + index * 1.65)
        rect(problem, Inches(0.62), y, Inches(12.05), Inches(1.45), WHITE)
        rect(problem, Inches(0.62), y, Inches(0.1), Inches(1.45), TEAL if index < 2 else GOLD)
        box(problem, head, Inches(1.0), y + Inches(0.22), Inches(11.2), Inches(0.4), 20, NAVY, True)
        box(problem, body, Inches(1.0), y + Inches(0.7), Inches(11.2), Inches(0.55), 16, INK)
    notes(problem, "先说客户已经遇到的情况，不用先讲技术。第一个，智能体之间不共享背景，用户要重复交代。第二个，一次任务里已经走通的步骤没有留下来，下次还是探索。第三个，团队里每个人的结论对不齐，后面没法形成共同做法。LinKeeMem 就是对着这三件事做的。")

    what = content_slide(prs, "02  /  产品是什么", "智能体旁边的一份共享记忆")
    rect(what, Inches(0.62), Inches(1.7), Inches(7.5), Inches(4.85), WHITE)
    box(what, "智能体负责做事", Inches(0.95), Inches(1.98), Inches(6.8), Inches(0.4), 20, TEAL, True)
    box(what, "回答、调用工具、完成任务，仍由现在的智能体完成。LinKeeMem 不替换它，也不替它做决定。", Inches(0.95), Inches(2.5), Inches(6.8), Inches(0.9), 16, INK)
    box(what, "记忆服务负责记住", Inches(0.95), Inches(3.55), Inches(6.8), Inches(0.4), 20, TEAL, True)
    box(what, "接入的智能体读写同一份数据。名字只用来标记来源，不把记忆拆成每人一份。", Inches(0.95), Inches(4.08), Inches(6.8), Inches(0.9), 16, INK)
    box(what, "任务做完，把可复用的过程收成经验。", Inches(0.95), Inches(5.15), Inches(6.8), Inches(0.85), 16, INK)
    rect(what, Inches(8.4), Inches(1.7), Inches(4.28), Inches(4.85), NAVY)
    box(what, "一句话", Inches(8.7), Inches(2.05), Inches(3.7), Inches(0.35), 14, GOLD, True)
    box(what, "换智能体，\n不用换记忆。", Inches(8.7), Inches(2.6), Inches(3.7), Inches(1.5), 28, WHITE, True)
    box(what, "本机直接接入，或放到一台长期运行的服务上，给多个智能体远程使用。", Inches(8.7), Inches(4.5), Inches(3.7), Inches(1.4), 15, RGBColor(0xD7, 0xE4, 0xDC))
    notes(what, "LinKeeMem 不是又一个聊天机器人。它站在现有智能体旁边。智能体继续负责回答和执行。记忆服务负责把值得长期保留的内容收进同一份库。WorkBuddy、OpenClaw、Codex，或者其他能接 MCP 的智能体，接的是同一个服务。本机可以一对一接入；放到服务器上之后，多个智能体远程共用这一份。")

    kinds = content_slide(prs, "03  /  记住什么", "一份记忆，五种内容")
    cards = [
        ("记忆条目", "事实、偏好、决定、流程。用户说清的结论直接记下。"),
        ("经验", "一段多步骤任务收成的做法。形式像技能稿，评测通过前还不能直接当技能用。"),
        ("文档", "说明、日志、长文本。按内容检索，不整篇塞进每一次回答。"),
        ("表格", "批量的结构化记录。可以按表查询，也可以用自然语言问。"),
        ("图谱", "人、应用、文件、设备之间的关系。先找到实体，再看它连着谁。"),
    ]
    for index, (head, body) in enumerate(cards):
        if index < 3:
            x = Inches(0.62 + index * 4.15)
            card_w = Inches(3.95)
        else:
            x = Inches(0.62 + (index - 3) * 6.22)
            card_w = Inches(6.02)
        y = Inches(1.7 if index < 3 else 4.15)
        rect(kinds, x, y, card_w, Inches(2.25), WHITE)
        rect(kinds, x, y, Inches(0.1), Inches(2.25), TEAL)
        box(kinds, head, x + Inches(0.32), y + Inches(0.28), card_w - Inches(0.55), Inches(0.42), 20, NAVY, True)
        box(kinds, body, x + Inches(0.32), y + Inches(0.88), card_w - Inches(0.55), Inches(1.1), 15, INK)
    notes(kinds, "客户不需要记工具名。记住五类就够。第一类是短的结论，比如发布前必须先跑迁移。第二类是经验，把一次多步骤任务收成一份做法，但生成出来先是待评测，不直接变成可执行技能。第三类是文档，第四类是表格，第五类是关系图谱。它们放在同一套服务里，检索时按内容分别去找，不会把所有材料一股脑塞进回答。")

    flow = content_slide(prs, "04  /  一次任务里", "智能体按约定使用记忆")
    steps = [
        ("1", "先检索", "回答依赖旧偏好、旧决定或上次的做法时，先查记忆。文档、表格、图谱按问题另查。"),
        ("2", "再写入", "用户说出可长期保留的事实、偏好或决定，写进记忆。相同内容不会重复记。决定改了，就替换旧的那条。"),
        ("3", "任务结束后沉淀", "一段有步骤、有坑的任务结束，把过程交给记忆服务。配了模型，服务会在空闲后自己收成经验。"),
    ]
    for index, (num, head, body) in enumerate(steps):
        x = Inches(0.62 + index * 4.15)
        rect(flow, x, Inches(1.85), Inches(3.95), Inches(4.55), WHITE)
        box(flow, num, x + Inches(0.28), Inches(2.1), Inches(3.4), Inches(0.7), 32, TEAL, True)
        box(flow, head, x + Inches(0.28), Inches(2.9), Inches(3.4), Inches(0.5), 22, NAVY, True)
        box(flow, body, x + Inches(0.28), Inches(3.55), Inches(3.4), Inches(2.3), 15, INK)
    notes(flow, "使用方式要讲清楚，避免客户以为什么都不用做就会自动出现在回答里。智能体加载我们的调用约定之后，回答前会先检索，出现长期事实就写入，多步骤任务结束后再沉淀。人不用在对话里说“去查记忆”。真正固定、每轮都带上记忆，要由智能体运行时在回答前调用。当前产品里，这一步是智能体按约定自己判断。写入时，完全相同的内容会去重；新决定推翻旧决定时，用替换，旧记录不再被召回，但还能按编号查到。内容矛盾时，以较新的为准。")

    exp = content_slide(prs, "05  /  经验", "先沉淀，评测通过才给团队用")
    left = [
        ("生成的是经验，不是正式技能", "正文采用技能稿的形式，方便以后安装。评测在记忆引擎之外，通过之前不能当可执行技能。"),
        ("会参考已经记住的内容", "写经验时，这次对话和相关的旧记忆一起作为输入。修订旧经验时，仍然有效的步骤会保留。"),
        ("配了模型就不用人守着", "对话凑满轮次或字数，并且空闲一会儿之后，服务自己生成。默认大约 3 轮或 1.6 万字，空闲 60 秒。时机可以改。"),
    ]
    for index, (head, body) in enumerate(left):
        y = Inches(1.65 + index * 1.7)
        box(exp, head, Inches(0.62), y, Inches(12), Inches(0.4), 18, NAVY, True)
        box(exp, body, Inches(0.62), y + Inches(0.45), Inches(12.1), Inches(0.9), 15, INK)
    notes(exp, "经验是这次介绍里最需要对齐预期的部分。我们故意不把模型刚写出来的做法直接装成技能，因为还没经过业务验证。它先作为一条待评测经验留在记忆里。评测机制放在记忆引擎外面，由业务或质量流程决定通过与否。通过之后，管理平台把它放进团队记忆，其他人召回团队内容时才能看到。写这条经验时，不只看这一次对话。相关的旧记忆，以及正在修订的那条旧经验，会一起作为输入，避免把已经验证过的步骤覆盖掉。如果服务配置了模型，并且进程一直开着，这段生成在后台空闲时自己完成，不需要人守在对话旁边。")

    team = content_slide(prs, "06  /  接入方式", "正常 MCP，企业再加团队管理")
    rect(team, Inches(0.62), Inches(1.7), Inches(5.9), Inches(4.85), WHITE)
    rect(team, Inches(6.8), Inches(1.7), Inches(5.9), Inches(4.85), NAVY)
    box(team, "正常：一把令牌", Inches(0.95), Inches(2.0), Inches(5.3), Inches(0.45), 22, TEAL, True)
    box(team, "不启用团队公钥时，就是一套正常的 MCP 记忆服务。本地或云端都用这一把令牌，接入方读写同一份库。本机直接启动不经过管理平台。", Inches(0.95), Inches(2.7), Inches(5.2), Inches(2.4), 16, INK)
    box(team, "正常 MCP 接入", Inches(0.95), Inches(5.55), Inches(5.2), Inches(0.45), 15, GOLD, True)
    box(team, "企业增强：团队管理", Inches(7.12), Inches(2.0), Inches(5.3), Inches(0.45), 22, GOLD, True)
    box(team, "需要按人、按团队隔离时，再配公钥并启用管理平台。云端只认平台签发的令牌。个人记忆和团队记忆分开。经验通过后才进入团队记忆。", Inches(7.12), Inches(2.7), Inches(5.2), Inches(2.4), 16, RGBColor(0xE4, 0xEC, 0xE8))
    box(team, "按人、按团队隔离", Inches(7.12), Inches(5.55), Inches(5.2), Inches(0.45), 15, RGBColor(0xD7, 0xE4, 0xDC), True)
    notes(team, "不配团队公钥，就是正常的 MCP：一把令牌，同一份记忆，本机和云端都这样用。团队管理是企业增强，不是把正常接入升级成正式版。客户需要按人、按团队隔离时，再配公钥并打开管理平台，由平台登记团队、成员和接入端并签发令牌。这时个人记录和团队记录分开，跨人查看需要授权。经验在通过之前停在个人层，通过之后才放到团队层。本机 stdio 不走这套令牌。")

    next_step = content_slide(prs, "07  /  建议", "用一类反复出现的任务做试点")
    actions = [
        ("选任务", "选一类经常重复、步骤清楚、踩过坑的工作。例如环境发布、账号开通、故障排查。"),
        ("接一个智能体", "先接客户已经在用的智能体，放入调用约定。同一类任务连续做几次，看召回和经验是否真有用。"),
        ("隔离是企业增强", "正常接入用一把令牌。要按人、按团队隔离时，再开管理平台。经验的通过标准由业务侧定。"),
    ]
    for index, (head, body) in enumerate(actions):
        y = Inches(1.7 + index * 1.65)
        rect(next_step, Inches(0.62), y, Inches(1.15), Inches(1.45), TEAL if index < 2 else GOLD)
        box(next_step, f"0{index + 1}", Inches(0.62), y + Inches(0.42), Inches(1.15), Inches(0.55), 22, WHITE, True, PP_ALIGN.CENTER)
        rect(next_step, Inches(1.77), y, Inches(10.9), Inches(1.45), WHITE)
        box(next_step, head, Inches(2.1), y + Inches(0.18), Inches(10.3), Inches(0.4), 20, NAVY, True)
        box(next_step, body, Inches(2.1), y + Inches(0.68), Inches(10.3), Inches(0.58), 16, INK)
    notes(next_step, "收尾给一个可以下周就做的试用任务，不要展开实施清单。请客户选一类反复出现的任务，接他们现在用的一个智能体，连续做几次。我们看两件事：旧结论能不能被召回，任务结束后收出的经验是否值得评测。接入方式就是正常 MCP，一把令牌。团队管理是企业增强，需要按人、按团队隔离时再开。如果客户问自动带入上下文，就说明：当前是智能体按约定自己调用；若要求每一轮都强制带上，需要在智能体运行时回答前固定查询，这一步不在记忆服务里。谢谢，我可以把试用任务和接入方式留到会后对齐。")

    prs.save(OUT)


if __name__ == "__main__":
    build()
