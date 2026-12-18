"""Provider 层异常类（F9 拆分后独立成模块，避免模块重载产生不同的类对象）。

``agent.provider`` 与 ``agent.provider_usage`` 都从这里导入异常类；
``importlib.reload(agent.provider)`` 不会重建这些类，异常类身份保持稳定。
"""

from __future__ import annotations


class ProviderError(Exception):
    """Provider 层异常基类，上层可捕获并转成可读中文提示。"""


class GatewayUnavailableError(ProviderError):
    """网关未启动、连接失败或请求超时。"""


class GatewayResponseError(ProviderError):
    """网关响应异常：状态码、JSON 解析或字段结构不符。"""


class ProviderConfigError(ProviderError):
    """模型配置缺失或会话模型输入非法。"""
