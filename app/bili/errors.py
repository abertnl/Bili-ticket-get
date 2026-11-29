"""会员购下单错误码映射与归类。"""

from __future__ import annotations

from enum import Enum

# 常见错误码 -> 人类可读描述
ERROR_MESSAGES: dict[int, str] = {
    0: "成功",
    3: "下单过于频繁，请稍后再试",
    -101: "账号未登录",
    -111: "csrf 校验失败，请重新登录",
    -400: "请求错误",
    -403: "访问权限不足",
    -404: "无此项目",
    -352: "风控校验失败，需要人机验证",
    412: "请求被风控拦截（412），降低频率后会自动重试",
    100001: "系统繁忙，请重试",
    100003: "重复购买，可能已有订单",
    100009: "库存不足 / 已售罄",
    100016: "项目状态不可售",
    100017: "票种不可售",
    100034: "票价错误，需刷新价格后重试",
    100039: "活动太火爆了，请稍后再试",
    100041: "对未发售的项目下单",
    100044: "需要完成人机验证",
    100048: "已经下单，请勿重复下单",
    100050: "登录态失效，请重新登录",
    100051: "订单准备已过期，需要重新预下单",
    100079: "重复订单或已有订单",
    219: "下单失败，请重试",
    221: "下单请求过多，请稍后再试",
    900001: "前方拥堵，请重试",
    900002: "当前请求较多，请稍后再试",
    209001: "本项目需要联系人信息或暂不支持当前购买方式",
    429: "请求过于频繁（429），降低频率后会自动重试",
    80110765: "暂未开放购买（开售时刻边界）",
}

# 开售点前后服务端仍判定“未开售”的错误码：开抢冲刺内短间隔重试。
NOT_OPEN_CODES = frozenset({100041, 80110765})


class ResultKind(str, Enum):
    """下单结果归类，供状态机决定下一步动作。"""

    SUCCESS = "success"      # 抢中
    RISK = "risk"            # 触发风控，需要走验证码
    RETRY = "retry"          # 可重试（繁忙/库存波动）
    RATE_LIMIT = "rate_limit"  # 请求过频/风控拦截，需要更保守退避
    SOLD_OUT = "sold_out"    # 售罄（仍可继续轮询回流）
    FATAL = "fatal"          # 致命错误，应停止（登录失效/重复下单等）


# 应判定为致命、需要停止抢票的错误码。100048 可能代表已有待支付订单，由状态机单独处理。
_FATAL_CODES = {-101, -111, 100016, 100017, 100050, 209001}
# 售罄类
_SOLD_OUT_CODES = {100009}
# 风控
_RISK_CODES = {-352, 100044}
# 限流/风控拦截类
_RATE_LIMIT_CODES = {3, 221, 412, 429, 900002}


def describe(code: int) -> str:
    """返回错误码的可读描述。"""

    return ERROR_MESSAGES.get(code, f"未知错误码 {code}")


def classify(code: int) -> ResultKind:
    """把错误码归类为状态机可处理的类别。"""

    if code == 0:
        return ResultKind.SUCCESS
    if code in _RISK_CODES:
        return ResultKind.RISK
    if code in _RATE_LIMIT_CODES:
        return ResultKind.RATE_LIMIT
    if code in _FATAL_CODES:
        return ResultKind.FATAL
    if code in _SOLD_OUT_CODES:
        return ResultKind.SOLD_OUT
    # 其余（繁忙、9000xx 等）默认重试
    return ResultKind.RETRY


def classify_response(code: int, v_voucher: str = "") -> ResultKind:
    """412/429 若同时下发 gaia 凭据，说明可以通过人机验证解除，按风控处理。"""

    kind = classify(code)
    if kind is ResultKind.RATE_LIMIT and v_voucher:
        return ResultKind.RISK
    return kind
