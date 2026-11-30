"""这个实例是哪个记忆域。

同一个智能体可能同时接入几个 LinkeeMem 实例，比如一个个人域、一个企业域。它们各管一份互不相通的记忆，
工具名却一样，握手说明也是同一段。模型分不清哪一套工具通向哪一份记忆，除非每个实例自己把域的身份
写进模型看得到的地方：握手说明、每个工具的描述、每个工具的返回。
"""
from __future__ import annotations

import os
from collections.abc import Iterable
from typing import Any

from linkeemem.auth import auth_configured

PERSONAL = "个人域"
ENTERPRISE = "企业域"
MAX_NAME = 64
# 默认放什么，和技能里“选择连接”那张表一致，只是把容易判错的几类点明。
DEFAULT_DESCRIPTIONS = {
    False: "个人生活，例如健康、家人、爱好、个人偏好，以及和工作无关的个人安排",
    True: "工作相关的内容，例如工作任务、日程和出差、会议、项目、客户、同事、团队决定和企业资料",
}


def enterprise() -> bool:
    """配了团队公钥的实例按企业域称呼自己，其余都按个人域。"""
    return auth_configured(os.environ)


def domain_name() -> str:
    configured = os.environ.get("LINKEE_DOMAIN_NAME", "").strip()
    if configured:
        return configured[:MAX_NAME]
    return ENTERPRISE if enterprise() else PERSONAL


def domain_description() -> str:
    configured = os.environ.get("LINKEE_DOMAIN_DESCRIPTION", "").strip()
    if configured:
        return configured[:200]
    # 模型光知道域的名字还不够选：得知道每个域里放什么，所以没配时也给一句。
    return DEFAULT_DESCRIPTIONS[enterprise()]


def server_name() -> str:
    """握手时报给客户端的名字。客户端一般用自己配置里的连接名给工具加前缀，这个名字只作兜底，让两个实例不至于同名。"""
    configured = "".join(char for char in os.environ.get("LINKEE_SERVER_NAME", "").strip() if char.isalnum() or char in "_-.")
    return configured[:MAX_NAME] or ("linkeemem-enterprise" if enterprise() else "linkeemem")


def instructions(base: str) -> str:
    """握手说明：先说本实例是哪个域、放什么、同时接入多个实例时怎么选，再接通用的使用约定。"""
    label = domain_name()
    head = (
        f"这个 LinkeeMem 实例是「{label}」的记忆服务，只读写这一份记忆。"
        f"「{label}」存放：{domain_description()}。"
        "同一个智能体可能同时接入多个 LinkeeMem 实例（例如一个个人域、一个企业域），"
        "它们各管一份互不相通的记忆，工具名相同，靠描述里的域标签区分。"
        "同时接入了多个实例时：属于「{label}」的内容用带「{label}」标签的工具，其他域的内容交给对应实例，不要写进这里；"
        "判断归属看内容，出差、会议、项目、客户这些即使以第一人称说出也是工作内容；"
        "写入前先确认内容属于「{label}」，拿不准时先问用户；回答用到记忆时，说明每一条来自哪个域。"
        "下面是通用的使用约定："
    )
    return head + base


def tag() -> str:
    return f"【{domain_name()}】"


def tagged_tools(definitions: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """给每个工具的描述加上域标签。不改传进来的定义，也不重复加。"""
    prefix = tag()
    tools = []
    for definition in definitions:
        shown = dict(definition)
        description = str(shown.get("description") or "")
        if not description.startswith(prefix):
            shown["description"] = prefix + description
        tools.append(shown)
    return tools


def tagged_result(value: Any) -> Any:
    """工具返回的最前面写上这条结果来自哪个域。只处理对象，别的类型原样返回。"""
    if isinstance(value, dict):
        return {"domain": domain_name(), **value}
    return value
