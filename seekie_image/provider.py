"""和 OpenAI 兼容接口打交道的部分：拼地址、发请求、从各种形状的响应里把图片取出来。

中转站（new-api / one-api 一类）的行为不完全一致，这里兼容的差异有：
- 图片以 b64_json 返回，或以 url 返回；
- 绘图模型挂在 /images/* 上，或挂在 /chat/completions 上；
- 普通 JSON 响应，或 SSE 流式响应（在额外参数里加 "stream": true 时）。
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
import os
import re
import threading
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import httpx

ENDPOINT_SUFFIXES = ("/images/generations", "/images/edits", "/chat/completions", "/interactions", "/models")
_NO_PROXY_SEP = re.compile(r"[,\s]+")
MIME_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/svg+xml": ".svg",
}
GEMINI_API_REVISION = "2026-05-20"
GEMINI_GENERATE_RE = re.compile(
    r"/models/[^/?#]+:(?:generateContent|streamGenerateContent)$", re.I,
)
GEMINI_ASPECT_RATIOS = {
    (1, 1): "1:1", (3, 2): "3:2", (2, 3): "2:3", (3, 4): "3:4", (4, 3): "4:3",
    (1, 4): "1:4", (4, 1): "4:1", (4, 5): "4:5", (5, 4): "5:4", (1, 8): "1:8",
    (8, 1): "8:1", (9, 16): "9:16", (16, 9): "16:9", (21, 9): "21:9",
}
GATEWAY_TIMEOUT_HINT = (
    "中转站在图片生成完之前就断开了。可以降低质量或复杂度；"
    "如果中转站支持流式，在服务商的「额外参数」里加上 "
    '{"stream": true, "partial_images": 2} 能让连接保持活跃。'
)


class ProviderError(Exception):
    """可以直接展示给用户看的错误。status 是接口返回的 HTTP 状态码（没有就是 None）。"""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class Cancelled(Exception):
    pass


def clean_no_proxy() -> None:
    """把 NO_PROXY 里带方括号的 IPv6 项改成 httpx 认得的写法。

    httpx 0.28 解析 no_proxy 模式时会直接拒绝 ``[::1]``（InvalidURL），
    而带方括号恰好是 NO_PROXY 里写 IPv6 的常见写法。这里只动方括号：
    ``[::1]`` -> ``::1``，``[2001:db8::1]:8080`` -> ``2001:db8::1``。
    程序发请求时靠的就是这个环境变量，所以在模块加载时顺手做一次。
    """
    for name in ("NO_PROXY", "no_proxy"):
        value = os.environ.get(name)
        if not value or "[" not in value:
            continue
        items = []
        for item in _NO_PROXY_SEP.split(value):
            item = item.strip()
            if not item:
                continue
            if item.startswith("["):
                host = item[1:].split("]", 1)[0]
                if host:
                    items.append(host)
            else:
                items.append(item)
        os.environ[name] = ",".join(items)


clean_no_proxy()


def normalize_base_url(url: str, api_mode: str | None = None) -> str:
    """把用户填的地址整理成 API 根地址。

    https://host                      -> https://host/v1
    https://host/v1/                  -> https://host/v1
    https://host/v1/images/generations-> https://host/v1
    https://host/api/v3               -> 原样（已带版本号）
    https://host/custom#              -> https://host/custom（以 # 结尾表示不要自动补版本）
    Google Gemini 模式只填域名时补 /v1beta，而不是 /v1。
    """
    url = (url or "").strip()
    if not url:
        raise ProviderError("还没有填接口地址")
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    if url.endswith("#"):
        return url[:-1].rstrip("/")
    url = url.rstrip("/")
    for suffix in ENDPOINT_SUFFIXES:
        if url.endswith(suffix):
            url = url[: -len(suffix)]
            break
    if not re.search(r"/v\d+[a-z0-9]*(/|$)", urlsplit(url).path):
        url += "/v1beta" if api_mode == "gemini" else "/v1"
    return url


def sniff_mime(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    head = data[:512].lstrip().lower()
    if head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in head):
        return "image/svg+xml"
    return None


def _decode_b64(text: str) -> bytes:
    if text.startswith("data:"):
        text = text.split(",", 1)[-1]
    text = re.sub(r"\s+", "", text)
    try:
        return base64.b64decode(text + "=" * (-len(text) % 4))
    except ValueError as exc:
        raise ProviderError("接口返回的图片数据不是合法的 base64") from exc


def _error_text(status: int, body: bytes) -> str:
    message = ""
    try:
        payload = json.loads(body)
    except ValueError:
        message = body.decode("utf-8", "replace").strip()
        if message.lstrip().lower().startswith(("<!doctype", "<html")):
            message = ""  # 网关的 HTML 错误页没有阅读价值
    else:
        error = payload.get("error", payload) if isinstance(payload, dict) else payload
        if isinstance(error, dict):
            message = str(error.get("message") or error.get("msg") or error.get("code") or "")
        else:
            message = str(error)
    message = message[:500]
    if status < 400:  # 有的中转站用 200 状态码返回错误体
        return message or "接口返回了一个没有说明的错误"
    if status in (504, 524) or (status == 502 and not message):
        return f"网关超时（HTTP {status}）。{GATEWAY_TIMEOUT_HINT}"
    if status == 401:
        return f"API Key 无效或已过期（HTTP 401）{'：' + message if message else ''}"
    if status == 404 and not message:
        return "接口地址不存在（HTTP 404）。检查接口地址，或在设置里换一种接口类型。"
    return f"HTTP {status}：{message}" if message else f"接口返回了 HTTP {status}"


def _raise_transport(exc: Exception, timeout: float) -> None:
    if isinstance(exc, httpx.TimeoutException):
        raise ProviderError(f"等了 {int(timeout)} 秒没有等到结果。可以在服务商设置里调大超时时间。") from exc
    if isinstance(exc, httpx.ConnectError):
        raise ProviderError(f"连不上接口：{exc}".rstrip("：")) from exc
    if isinstance(exc, httpx.RemoteProtocolError):
        raise ProviderError(f"连接被对方中断。{GATEWAY_TIMEOUT_HINT}") from exc
    raise ProviderError(f"网络错误：{exc}") from exc


def is_gemini_generate_url(url: str) -> bool:
    """接口地址是不是完整的 Gemini generateContent 地址（常见于中转站）。

    例如 https://api.openlux.ai/v1beta/models/gemini-nano-banana-3:generateContent
    """
    path = unquote(urlsplit(url or "").path)
    return bool(GEMINI_GENERATE_RE.search(path))


def gemini_uses_generate(url: str) -> bool:
    """非 Google 官方地址一律按中转站处理，走 GenerateContent。

    Google 官方根地址仍走 Interactions；如果官方地址本身就是完整的
    :generateContent 地址，也尊重用户填的地址。
    """
    return is_gemini_generate_url(url) or not is_google_host(url)


def gemini_generate_url(url: str, model: str) -> str:
    """根据根地址或完整地址得到 GenerateContent 请求地址。

    https://api.openlux.ai/ + gemini-nano-banana-2.1
      -> https://api.openlux.ai/v1beta/models/gemini-nano-banana-2.1:generateContent
    已经带 :generateContent 的完整地址原样返回。
    """
    base = normalize_base_url(url, "gemini")
    if is_gemini_generate_url(base):
        return base
    model = re.sub(r"^models/", "", str(model or "").strip())
    if not model:
        raise ProviderError("还没有填模型名")
    return f"{base.rstrip('/')}/models/{quote(model, safe='')}:generateContent"


def is_google_host(url: str) -> bool:
    host = (urlsplit(url or "").hostname or "").lower()
    return host == "googleapis.com" or host.endswith(".googleapis.com") or host.endswith(".google.com")


def _headers(provider: dict) -> dict:
    headers = {"Accept": "application/json, text/event-stream"}
    key = provider.get("api_key")
    if key and provider.get("api_mode") == "gemini":
        headers["x-goog-api-key"] = key
        if not is_google_host(provider.get("base_url", "")):
            # 中转站一般认 Authorization: Bearer；官方 Google 只认 x-goog-api-key
            headers["Authorization"] = f"Bearer {key}"
    elif key:
        headers["Authorization"] = f"Bearer {key}"
    return headers


def list_models(provider: dict) -> list[str]:
    """GET /models，用来在设置里测试连通性并挑模型。

    Google Gemini 的模型列表在 {"models": [{"name": "models/..."}]} 里，
    其它服务商沿用 OpenAI 的 {"data": [{"id": ...}]}。
    """
    mode = provider.get("api_mode")
    base = normalize_base_url(provider.get("base_url", ""), mode)
    if mode == "gemini" and is_gemini_generate_url(base):
        # 完整地址里已经带了模型和 :generateContent，拉模型列表要退回到 /models
        base = base.split("/models/", 1)[0]
    url = base + "/models"
    params = {"pageSize": 1000} if mode == "gemini" else None
    try:
        response = httpx.get(
            url, headers=_headers(provider), params=params, timeout=20, follow_redirects=True,
        )
    except httpx.HTTPError as exc:
        _raise_transport(exc, 20)
    if response.status_code >= 400:
        raise ProviderError(_error_text(response.status_code, response.content))
    try:
        payload = response.json()
        if mode == "gemini":
            items = payload.get("models") or payload.get("data") or []
            names = {
                str(item["name"]).removeprefix("models/")
                for item in items
                if isinstance(item, dict) and item.get("name")
            }
            return sorted(names)
        items = payload.get("data", [])
        return sorted({str(item["id"]) for item in items if item.get("id")})
    except (ValueError, AttributeError, TypeError, KeyError) as exc:
        raise ProviderError("接口通了，但返回的不是模型列表") from exc


class Job:
    """一次生成请求。在调用 run() 的线程里起一个事件循环，cancel() 可以从别的线程调用。

    用 asyncio 而不是同步客户端，是因为等待响应头的那一两分钟里，同步的 socket 读取
    没有可靠的办法从另一个线程打断；取消任务则能立刻断开连接。
    """

    def __init__(self, provider: dict):
        self.provider = provider
        self.timeout = float(provider.get("timeout") or 300)
        self.base = normalize_base_url(provider.get("base_url", ""), provider.get("api_mode"))
        self._cancelled = threading.Event()
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self._on_partial = None

    def cancel(self) -> None:
        self._cancelled.set()
        with self._lock:
            loop, task = self._loop, self._task
        if loop and task:
            try:
                loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass  # 事件循环已经结束，说明请求刚好跑完

    @property
    def cancelled(self) -> bool:
        return self._cancelled.is_set()

    def run(self, *, model: str, prompt: str, size: str, quality: str, complexity: str,
            refs: list[Path], n: int = 1, image_format: dict | None = None,
            frame_count: int = 0, frame_duration_ms: int = 0, on_partial=None) -> list[tuple[bytes, str]]:
        """返回 [(图片字节, mime), ...]。失败抛 ProviderError，被取消抛 Cancelled。

        on_partial(slot, data, mime)：流式生成时每收到一张中间预览图就调用一次，
        slot 是它属于第几张图（从 0 开始）。在事件循环所在的线程里调用，不要在里面做慢的事。
        """
        self._on_partial = on_partial
        try:
            images = asyncio.run(self._main(
                model, prompt, size, quality, complexity, refs, max(1, int(n)),
                image_format, frame_count, frame_duration_ms,
            ))
        except asyncio.CancelledError:
            raise Cancelled() from None
        except httpx.HTTPError as exc:
            _raise_transport(exc, self.timeout)
        if self.cancelled:
            raise Cancelled()
        return images

    async def _main(self, model, prompt, size, quality, complexity, refs, n,
                    image_format=None, frame_count=0, frame_duration_ms=0) -> list[tuple[bytes, str]]:
        with self._lock:
            self._loop = asyncio.get_running_loop()
            self._task = asyncio.current_task()
        if self.cancelled:  # 在事件循环建好之前就被取消了
            raise asyncio.CancelledError()
        async with httpx.AsyncClient(
            headers=_headers(self.provider),
            timeout=httpx.Timeout(self.timeout, connect=20),
            follow_redirects=True,
        ) as client:
            mode = self.provider.get("api_mode")
            if mode == "chat":
                sources = await self._chat_sources(client, model, prompt, refs, n)
            elif mode == "gemini":
                sources = await self._gemini_sources(
                    client, model, prompt, size, complexity, refs, n, image_format,
                )
            else:
                payload = await self._post_images(
                    client, model, prompt, size, quality, complexity, refs, n,
                    image_format, frame_count, frame_duration_ms,
                )
                sources = _sources_from_images(payload)
        return [await self._load(source) for source in sources]

    async def _chat_sources(self, client, model, prompt, refs, n) -> list[str]:
        """对话接口没有「一次几张」的参数，要几张就同时发几次请求。"""
        async def once() -> list[str]:
            return _sources_from_chat(await self._post_chat(client, model, prompt, refs))

        if n == 1:
            return await once()
        results = await asyncio.gather(*(once() for _ in range(n)), return_exceptions=True)
        sources = [source for result in results if isinstance(result, list) for source in result]
        failures = [result for result in results if isinstance(result, BaseException)]
        if not sources:
            raise failures[0]
        # 有几次成功就先把成功的交出去，已经花了钱的图不该因为别的请求失败而丢掉
        return sources

    # ---- 请求 ----

    async def _gemini_sources(
        self, client, model, prompt, size, complexity, refs, n, image_format=None,
    ) -> list[str]:
        """Google 原生接口一次只出一张（或一组图层）；要几张就同时发几次。

        官方地址走 Interactions API；如果用户填的是中转站的完整
        .../models/xxx:generateContent 地址，则自动改用 GenerateContent 协议。
        """
        async def once() -> list[str]:
            if gemini_uses_generate(self.base):
                payload = await self._post_gemini_generate(
                    client, gemini_generate_url(self.base, model),
                    prompt, size, complexity, refs, image_format,
                )
            else:
                payload = await self._post_gemini(
                    client, model, prompt, size, complexity, refs, image_format,
                )
            return _sources_from_gemini(payload)

        if n == 1:
            return await once()
        results = await asyncio.gather(*(once() for _ in range(n)), return_exceptions=True)
        sources = [source for result in results if isinstance(result, list) for source in result]
        failures = [result for result in results if isinstance(result, BaseException)]
        if not sources:
            raise failures[0]
        return sources

    async def _post_gemini(
        self, client, model, prompt, size, complexity, refs, image_format=None,
    ) -> dict:
        """POST /v1beta/interactions：Nano Banana 3 等 Gemini 原生图片接口。"""
        parts: list[dict] = [{"type": "text", "text": prompt}]
        for path in refs:
            data = path.read_bytes()
            mime = sniff_mime(data) or "image/png"
            parts.append({
                "type": "image",
                "mime_type": mime,
                "data": base64.b64encode(data).decode(),
            })

        body: dict = {
            "model": re.sub(r"^models/", "", model),
            "input": parts,
        }
        mode = str((image_format or {}).get("mode") or "png")
        response_format: dict = {"type": "image"}
        if mode != "svg":
            response_format["mime_type"] = "image/png"
        if mode == "transparent":
            response_format["background"] = "transparent"
        elif mode == "png":
            response_format["background"] = "opaque"
        # layers 不设置 background；按官方文档让底层背景保持不透明
        aspect_ratio = _gemini_aspect_ratio(size)
        image_size = _gemini_image_size(size)
        if aspect_ratio:
            response_format["aspect_ratio"] = aspect_ratio
        if image_size:
            response_format["image_size"] = image_size
        body["response_format"] = response_format

        generation_config: dict = {}
        if mode == "svg":
            generation_config["image_config"] = {"task": "svg_layering"}
            body["response_modalities"] = ["text", "image"]
        if complexity and complexity != "default":
            generation_config["thinking_level"] = complexity
        if generation_config:
            body["generation_config"] = generation_config
        body.update(self.provider.get("extra") or {})

        return await self._send(
            client,
            self.base + "/interactions",
            json=body,
            headers={"Api-Revision": GEMINI_API_REVISION},
        )

    async def _post_gemini_generate(
        self, client, url, prompt, size, complexity, refs, image_format=None,
    ) -> dict:
        """POST .../models/{model}:generateContent，给只暴露这个地址的中转站用。"""
        parts: list[dict] = [{"text": prompt}]
        for path in refs:
            data = path.read_bytes()
            mime = sniff_mime(data) or "image/png"
            parts.append({
                "inlineData": {
                    "mimeType": mime,
                    "data": base64.b64encode(data).decode(),
                },
            })

        mode = str((image_format or {}).get("mode") or "png")
        image_config: dict = {}
        aspect_ratio = _gemini_aspect_ratio(size)
        image_size = _gemini_image_size(size)
        if aspect_ratio:
            image_config["aspectRatio"] = aspect_ratio
        if image_size:
            image_config["imageSize"] = image_size
        if mode == "transparent":
            image_config["background"] = "TRANSPARENT"
            image_config["imageOutputOptions"] = {"mimeType": "image/png"}
        elif mode == "png":
            image_config["background"] = "OPAQUE"
            image_config["imageOutputOptions"] = {"mimeType": "image/png"}
        elif mode == "layers":
            # 图层分解不要强制透明背景，否则底层背景也会变透明
            image_config["imageOutputOptions"] = {"mimeType": "image/png"}
        elif mode == "svg":
            image_config["task"] = "SVG_LAYERING"

        generation_config: dict = {"responseModalities": ["TEXT", "IMAGE"]}
        if image_config:
            generation_config["imageConfig"] = image_config
        if complexity and complexity != "default":
            generation_config["thinkingConfig"] = {"thinkingLevel": complexity}

        body: dict = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": generation_config,
        }
        body.update(self.provider.get("extra") or {})
        return await self._send(client, url, json=body)

    async def _post_images(self, client, model, prompt, size, quality, complexity, refs, n,
                           image_format=None, frame_count=0, frame_duration_ms=0) -> dict:
        body: dict = {"model": model, "prompt": prompt, "n": n}
        if size and size != "auto":
            body["size"] = size
        if quality and quality != "auto":
            body["quality"] = quality
        if complexity and complexity != "default":
            body["complexity"] = complexity
        if image_format:
            body["output_format"] = image_format["output"]
            # 透明格式明确要透明背景；普通格式明确要实心背景，免得模型自己发挥
            body["background"] = "transparent" if image_format.get("transparent") else "opaque"
            if image_format.get("frames"):
                body["frame_count"] = max(1, int(frame_count or 1))
                body["frame_duration_ms"] = max(1, int(frame_duration_ms or 1))
        streaming = bool(self.provider.get("stream"))
        if streaming:
            body.update({"stream": True, "partial_images": 2})
        body.update(self.provider.get("extra") or {})

        try:
            return await self._submit_images(client, body, refs)
        except ProviderError as exc:
            # 不认识流式参数的中转站会直接拒绝请求（这时还没出图、不计费），去掉这两个参数再试一次
            rejected = exc.status in (400, 422) and re.search(r"stream|partial_images", str(exc), re.I)
            if not (streaming and rejected):
                raise
            body.pop("stream", None)
            body.pop("partial_images", None)
            return await self._submit_images(client, body, refs)

    async def _submit_images(self, client, body: dict, refs) -> dict:
        if not refs:
            return await self._send(client, self.base + "/images/generations", json=body)

        # 带参考图走 /images/edits，multipart 表单里的值只能是字符串
        fields = {
            key: value if isinstance(value, str) else json.dumps(value)
            for key, value in body.items()
        }
        field_name = "image" if len(refs) == 1 else "image[]"
        files = []
        for path in refs:
            data = path.read_bytes()
            files.append((field_name, (path.name, data, sniff_mime(data) or "image/png")))
        return await self._send(client, self.base + "/images/edits", data=fields, files=files)

    async def _post_chat(self, client, model, prompt, refs) -> dict:
        content: list | str = prompt
        if refs:
            content = [{"type": "text", "text": prompt}]
            for path in refs:
                data = path.read_bytes()
                mime = sniff_mime(data) or "image/png"
                uri = f"data:{mime};base64,{base64.b64encode(data).decode()}"
                content.append({"type": "image_url", "image_url": {"url": uri}})
        body = {"model": model, "messages": [{"role": "user", "content": content}], "stream": False}
        body.update(self.provider.get("extra") or {})
        return await self._send(client, self.base + "/chat/completions", json=body)

    async def _send(self, client: httpx.AsyncClient, url: str, **kwargs) -> dict:
        async with client.stream("POST", url, **kwargs) as response:
            if response.status_code >= 400:
                raise ProviderError(_error_text(response.status_code, await response.aread()), response.status_code)
            if "text/event-stream" in response.headers.get("content-type", ""):
                return await self._read_sse(response)
            raw = await response.aread()
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise ProviderError("接口返回的不是 JSON。检查接口地址是否正确。") from exc
        if isinstance(payload, dict) and payload.get("error"):
            raise ProviderError(_error_text(200, raw))
        return payload

    async def _read_sse(self, response: httpx.Response) -> dict:
        """把流式事件收拢成和非流式一样的形状。

        images 接口：取不是 partial 的、带 b64_json 的事件。
        chat 接口：把各个 delta.content 拼起来。
        """
        final_images: list[dict] = []
        text_parts: list[str] = []
        extra_images: list = []
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data or data == "[DONE]":
                continue
            try:
                event = json.loads(data)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get("error"):
                raise ProviderError(_error_text(200, data.encode()))
            if "partial" in str(event.get("type", "")):
                self._take_partial(event)
                continue
            if event.get("b64_json") or event.get("url"):
                final_images.append(event)
            for item in event.get("data") or []:
                if isinstance(item, dict) and (item.get("b64_json") or item.get("url")):
                    final_images.append(item)
            for choice in event.get("choices") or []:
                delta = choice.get("delta") or choice.get("message") or {}
                if isinstance(delta.get("content"), str):
                    text_parts.append(delta["content"])
                extra_images.extend(delta.get("images") or [])
        if final_images:
            return {"data": final_images}
        if text_parts or extra_images:
            message = {"content": "".join(text_parts), "images": extra_images}
            return {"choices": [{"message": message}]}
        raise ProviderError("流式响应结束了，但里面没有最终图片。")

    def _take_partial(self, event: dict) -> None:
        """中间预览图。Images API 用 b64_json，Responses 风格的事件用 partial_image_b64。"""
        if not self._on_partial:
            return
        encoded = event.get("b64_json") or event.get("partial_image_b64")
        if not isinstance(encoded, str) or not encoded:
            return
        # 一次请求多张图时，文档没写中间图怎么区分属于哪一张；有 output_index 就用，没有就都算第一张
        slot = event.get("output_index")
        slot = slot if isinstance(slot, int) and 0 <= slot < 16 else 0
        try:
            data = _decode_b64(encoded)
            mime = sniff_mime(data)
            if mime:
                self._on_partial(slot, data, mime)
        except Exception:  # 预览图坏了不影响最终结果
            pass

    async def _load(self, source: str) -> tuple[bytes, str]:
        if source.startswith(("http://", "https://")):
            # 图片链接通常指向 CDN，所以另起一个不带 API Key 的客户端去下载
            try:
                async with httpx.AsyncClient(timeout=120, follow_redirects=True) as downloader:
                    response = await downloader.get(source)
            except httpx.HTTPError as exc:
                raise ProviderError(f"图片生成了，但下载失败：{exc}") from exc
            if response.status_code >= 400:
                raise ProviderError(f"图片生成了，但下载失败（HTTP {response.status_code}）")
            data = response.content
        else:
            data = _decode_b64(source)
        mime = sniff_mime(data)
        if not mime:
            raise ProviderError("接口返回的数据不是可识别的图片格式")
        return data, mime


# ---- 从响应里找图片 ----

def _gemini_aspect_ratio(size: str) -> str | None:
    match = re.fullmatch(r"(\d{2,5})x(\d{2,5})", size or "")
    if not match:
        return None
    width, height = int(match.group(1)), int(match.group(2))
    divisor = math.gcd(width, height)
    return GEMINI_ASPECT_RATIOS.get((width // divisor, height // divisor))


def _gemini_image_size(size: str) -> str | None:
    match = re.fullmatch(r"(\d{2,5})x(\d{2,5})", size or "")
    if not match:
        return None
    longest = max(int(match.group(1)), int(match.group(2)))
    if longest <= 1536:
        return "1K"
    if longest <= 3072:
        return "2K"
    if longest <= 6144:
        return "4K"
    return "8K"


def _sources_from_gemini(payload: dict) -> list[str]:
    """从 Interactions API 的 steps[].content[] 里找图片；也兼容 GenerateContent 的 parts。"""
    sources: list[str] = []
    texts: list[str] = []

    def take(item) -> None:
        if not isinstance(item, dict):
            return
        if isinstance(item.get("text"), str):
            texts.append(item["text"])
        for key in ("inlineData", "inline_data"):
            inline = item.get(key)
            if isinstance(inline, dict):
                data = inline.get("data")
                if isinstance(data, str) and data:
                    sources.append(data)
        data = item.get("data")
        if isinstance(data, str) and data and (
            item.get("type") == "image" or item.get("mime_type") or item.get("mimeType")
            or not item.get("text")
        ):
            sources.append(data)
        image = item.get("image")
        if isinstance(image, dict):
            take(image)
        parts = item.get("parts")
        if isinstance(parts, list):
            for part in parts:
                take(part)

    steps = payload.get("steps") if isinstance(payload, dict) else None
    for step in steps or []:
        if not isinstance(step, dict):
            continue
        content = step.get("content")
        if isinstance(content, list):
            for item in content:
                take(item)
        elif isinstance(content, dict):
            take(content)
    output_image = payload.get("output_image") if isinstance(payload, dict) else None
    if isinstance(output_image, str):
        sources.append(output_image)
    else:
        take(output_image)
    for candidate in (payload.get("candidates") if isinstance(payload, dict) else None) or []:
        if isinstance(candidate, dict):
            take(candidate.get("content"))
    if not sources:
        excerpt = " ".join(texts).strip().replace("\n", " ")[:200]
        raise ProviderError(
            "Google 接口返回成功，但里面没有图片"
            + ("，它的回复是：" + excerpt if excerpt else "。")
        )
    return list(dict.fromkeys(sources))


def _sources_from_images(payload: dict) -> list[str]:
    items = payload.get("data") if isinstance(payload, dict) else None
    sources = []
    for item in items or []:
        if isinstance(item, dict):
            source = item.get("b64_json") or item.get("url")
            if source:
                sources.append(source)
    if not sources:
        raise ProviderError("接口返回成功，但里面没有图片。可能需要在设置里换成 Chat Completions 接口类型。")
    return sources


_DATA_URI = re.compile(r"data:image/[a-z0-9.+-]+;base64,[A-Za-z0-9+/=\s]+", re.I)
_MD_IMAGE = re.compile(r"!\[[^\]]*\]\((https?://[^)\s]+)")
_BARE_IMAGE = re.compile(r"https?://[^\s)\"'<>]+\.(?:png|jpe?g|webp|gif)(?:\?[^\s)\"'<>]*)?", re.I)


def _sources_from_chat(payload: dict) -> list[str]:
    try:
        message = payload["choices"][0]["message"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ProviderError("对话接口返回的结构无法识别") from exc

    sources: list[str] = []
    text = ""

    def take_part(part) -> None:
        if not isinstance(part, dict):
            return
        image_url = part.get("image_url")
        url = image_url.get("url") if isinstance(image_url, dict) else image_url
        if url:
            sources.append(url)

    for part in message.get("images") or []:
        take_part(part)
    content = message.get("content")
    if isinstance(content, list):
        for part in content:
            take_part(part)
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                text += part["text"]
    elif isinstance(content, str):
        text = content

    if not sources:
        sources = [match.group(0) for match in _DATA_URI.finditer(text)]
    if not sources:
        sources = _MD_IMAGE.findall(text)
    if not sources:
        sources = [match.group(0) for match in _BARE_IMAGE.finditer(text)]
    if not sources:
        excerpt = text.strip().replace("\n", " ")[:200]
        raise ProviderError(f"模型没有返回图片{'，它的回复是：' + excerpt if excerpt else '。'}")
    return sources
