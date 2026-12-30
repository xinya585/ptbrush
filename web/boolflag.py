"""接口开关参数归一。

HTTP 请求体是弱类型的：前端正常发的是布尔，但脚本、手改、旧版客户端会发
"false" / "0" / "no" / "off"。直接用 bool(value) 判定时这些字符串都是 True，
「关」会变成「开」，「预演」会变成「真写」。所有来自请求体的开关都过这里。

语义与 api_sites._truthy 一致：true/1/yes/on 为真，false/0/no/off/否/空串为假，
None 取 default。
"""

_TRUE_WORDS = ("1", "true", "yes", "on", "是")
_FALSE_WORDS = ("", "0", "false", "no", "off", "否")


def truthy(value, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    if text in _FALSE_WORDS:
        return False
    if text in _TRUE_WORDS:
        return True
    return default
