"""OneBot 11 HTTP 请求及各动作的回包约定。"""

from __future__ import annotations

from typing import Any

import httpx


class ProtocolSideError(httpx.TransportError):
    """协议端不可用，归入监控的连接故障。"""


class OneBotActionError(RuntimeError):
    """HTTP 请求成功，但 OneBot 没有确认消息发送成功。"""

    def __init__(self, action: str, retcode: Any, wording: Any) -> None:
        super().__init__(f"{action} 失败（retcode={retcode}）：{wording or '无说明'}")
        self.action = action
        self.retcode = retcode
        self.wording = wording


def request_headers(token: Any, *, json_body: bool = False) -> dict[str, str]:
    headers = {"Content-Type": "application/json"} if json_body else {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _action_url(base: str, action: str) -> str:
    return f"{base.rstrip('/')}/{action.lstrip('/')}"


def _post(
    client: httpx.Client,
    base: str,
    token: Any,
    action: str,
    payload: dict[str, Any],
    *,
    timeout: float | None = None,
    json_body_header: bool = True,
) -> httpx.Response:
    url = _action_url(base, action)
    headers = request_headers(token, json_body=json_body_header)
    if timeout is None:
        return client.post(url, headers=headers, json=payload)
    return client.post(url, headers=headers, json=payload, timeout=timeout)


def probe_login(client: httpx.Client, base: str, token: Any) -> dict[str, Any]:
    """确认协议端已登录 QQ，失败时抛出 ProtocolSideError。"""
    try:
        response = _post(client, base, token, "get_login_info", {}, timeout=10.0)
    except httpx.TransportError as exc:
        raise ProtocolSideError(f"无法连接 QQ 协议端：{exc}") from exc
    if response.status_code != 200:
        raise ProtocolSideError(
            f"协议端 /get_login_info 返回 HTTP {response.status_code}（Token 不匹配或服务未就绪）"
        )
    try:
        body = response.json()
    except ValueError as exc:
        raise ProtocolSideError("QQ 协议端登录状态返回了无效 JSON") from exc
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict) or not data.get("user_id"):
        raise ProtocolSideError("协议端未登录任何 QQ 账号（请在协议端 WebUI 扫码登录）")
    return data


def get_group_member_info(
    client: httpx.Client, base: str, token: Any, group_id: int, user_id: int
) -> dict[str, Any]:
    response = _post(
        client, base, token, "get_group_member_info",
        {"group_id": int(group_id), "user_id": int(user_id)}, timeout=10.0,
    )
    response.raise_for_status()
    body = response.json() or {}
    data = (body.get("data") or {}) if isinstance(body, dict) else {}
    if not isinstance(data, dict):
        raise ValueError("群成员回包的数据不是对象")
    return data


def get_message_history(
    client: httpx.Client, base: str, token: Any, action: str, payload: dict[str, Any]
) -> list[dict[str, Any]]:
    response = _post(client, base, token, action, payload, timeout=10.0)
    if response.status_code != 200:
        return []
    body = response.json()
    if body.get("status") != "ok":
        return []
    return (body.get("data") or {}).get("messages") or []


def _message_request(
    target_type: str, target_id: Any, message: Any
) -> tuple[str, dict[str, Any]]:
    if target_type == "group":
        return "send_group_msg", {"group_id": target_id, "message": message}
    return "send_private_msg", {"user_id": target_id, "message": message}


def send_message(
    client: httpx.Client,
    base: str,
    token: Any,
    target_type: str,
    target_id: int | str,
    message: str | list[dict[str, Any]],
    *,
    timeout: float = 15.0,
) -> str | None:
    """等待协议端确认消息发送成功，并返回可用的 message_id。"""
    action, payload = _message_request(target_type, target_id, message)
    response = _post(client, base, token, action, payload, timeout=timeout)
    response.raise_for_status()
    try:
        body = response.json()
    except Exception as exc:  # noqa: BLE001 - 解析失败也需走投递重试
        raise OneBotActionError(
            action, "non-json", f"{type(exc).__name__}: {response.text[:200]}"
        ) from exc
    if not isinstance(body, dict):
        raise OneBotActionError(action, "non-dict", f"返回结构异常：{str(body)[:120]}")
    status = str(body.get("status") or "").lower()
    retcode = body.get("retcode")
    if status != "ok" or str(retcode) != "0":
        if status != "failed" and (retcode is None or str(retcode) == "0"):
            raise OneBotActionError(action, "invalid-envelope", "回包没有确认发送结果")
        raise OneBotActionError(
            action, retcode, body.get("wording") or body.get("message") or body.get("msg")
        )
    data = body.get("data")
    message_id = data.get("message_id") if isinstance(data, dict) else None
    return str(message_id) if message_id is not None else None


def check_action(
    client: httpx.Client,
    base: str,
    token: Any,
    action: str,
    payload: dict[str, Any] | None = None,
) -> tuple[Any, str | None]:
    """部署体检的只读调用，允许不带参数的动作回退到 GET。"""
    last_error = "无法调用"
    methods = ("post",) if payload is not None else ("post", "get")
    for method in methods:
        try:
            if method == "post":
                response = _post(
                    client, base, token, action, payload or {}, timeout=8.0, json_body_header=False
                )
            else:
                response = client.get(
                    _action_url(base, action), headers=request_headers(token), timeout=8.0
                )
        except Exception as exc:  # noqa: BLE001 - 网络层异常转成体检明细
            return None, f"{type(exc).__name__}: {exc}"

        if response.status_code in (401, 403):
            body_hint = response.text[:120].replace("\n", " ")
            return None, f"HTTP {response.status_code}（Token 不匹配）：{body_hint}"
        if response.status_code >= 400:
            last_error = f"HTTP {response.status_code}"
            continue
        try:
            body = response.json()
        except Exception:  # noqa: BLE001 - 可能是协议端的 WebUI 等非 JSON 回包
            last_error = "返回内容不是 JSON（地址指错了？）"
            continue
        if not isinstance(body, dict):
            last_error = "返回结构异常"
            continue
        retcode = body.get("retcode")
        if retcode not in (None, 0) or body.get("status") == "failed":
            message = body.get("message") or body.get("wording") or ""
            return None, f"retcode={retcode} {message}".strip()
        return body.get("data"), None

    return None, last_error
