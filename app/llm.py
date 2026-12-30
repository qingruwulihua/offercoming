from __future__ import annotations

import base64
import json
import subprocess
import tempfile
import threading
import time
from contextlib import nullcontext
from typing import Any, Dict, Iterator, List, Optional, Tuple

import requests

from .call_log import CALL_LOG
from .cli_paths import cli_environment, resolve_cli
from .codex_models import CODEX_EFFORTS, valid_model_id
from .config import DEFAULT_CONFIG, is_loopback_url


class LLMError(RuntimeError):
    pass


def detect_cli_subscriptions() -> Dict[str, bool]:
    """检测本机是否安装了可直接复用订阅的 CLI（claude / codex）或本地 Ollama。"""
    return {
        "claude_cli": resolve_cli("claude") is not None,
        "codex_cli": resolve_cli("codex") is not None,
        "ollama": resolve_cli("ollama") is not None,
    }


class OpenAICompatibleClient:
    """Minimal OpenAI-compatible client for chat, vision and speech-to-text."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        timeout: Tuple[float, float] = (15.0, 300.0),
        thinking_effort: str = "off",
        provider: str = "openai_compatible",
    ) -> None:
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key or ""
        self.model = model or ""
        self.timeout = timeout
        self.thinking_effort = (thinking_effort or "off").strip().lower()
        self.provider = provider or "openai_compatible"
        self.vision_test = False
        if self.provider == "ollama":
            if not is_loopback_url(self.base_url):
                raise LLMError("本地 Ollama 仅支持回环地址")
            self.api_key = ""
        self._local = threading.local()

    def _session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            if self.provider == "ollama":
                session.trust_env = False
            self._local.session = session
        return session

    def _url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _check(self, response: requests.Response) -> None:
        if response.status_code >= 300:
            raise LLMError(f"模型接口请求失败（HTTP {response.status_code}），请检查地址、模型与授权")

    def stream_chat(
        self,
        messages: List[Dict[str, Any]],
        temperature: float = 0.4,
        max_tokens: Optional[int] = None,
        log_kind: str = "interview",
    ) -> Iterator[str]:
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "stream": True,
        }
        if max_tokens:
            payload["max_tokens"] = max_tokens
        if self.thinking_effort in ("low", "medium", "high"):
            payload["reasoning_effort"] = self.thinking_effort

        t0 = time.monotonic()
        first_token_ms = 0
        collected: List[str] = []
        prompt_tokens = 0
        completion_tokens = 0
        error_msg = ""

        try:
            while True:
                with self._session().post(
                    self._url("/chat/completions"),
                    headers=self._headers(),
                    json=payload,
                    stream=True,
                    timeout=self.timeout,
                    allow_redirects=False,
                ) as response:
                    if response.status_code == 400 and "reasoning_effort" in payload:
                        payload = {k: v for k, v in payload.items() if k != "reasoning_effort"}
                        continue
                    self._check(response)
                    finished = False
                    for raw in response.iter_lines(decode_unicode=False):
                        line = (raw.decode("utf-8") if isinstance(raw, bytes) else raw).strip()
                        if not line or line.startswith((":", "event:", "id:", "retry:")):
                            continue
                        line = line.removeprefix("data:").strip()
                        if not line:
                            continue
                        if line == "[DONE]":
                            finished = True
                            break
                        try:
                            item = json.loads(line)
                        except ValueError as exc:
                            raise LLMError("模型返回了无法解析的流数据") from exc
                        if not isinstance(item, dict) or item.get("error"):
                            raise LLMError("模型在生成过程中返回错误")
                        usage = item.get("usage")
                        if isinstance(usage, dict):
                            prompt_tokens = int(usage.get("prompt_tokens") or prompt_tokens)
                            completion_tokens = int(usage.get("completion_tokens") or completion_tokens)
                        if not item.get("choices"):
                            continue
                        choice = item["choices"][0]
                        if choice.get("finish_reason") in ("length", "content_filter"):
                            raise LLMError("模型输出被截断或过滤，请调整提示或模型设置")
                        if choice.get("finish_reason") or choice.get("message"):
                            finished = True
                        part = choice.get("delta") or choice.get("message") or {}
                        content = part.get("content")
                        if isinstance(content, list):
                            content = "".join(
                                str(x.get("text") or "") for x in content if isinstance(x, dict)
                            )
                        if content:
                            if not first_token_ms:
                                first_token_ms = max(1, int((time.monotonic() - t0) * 1000))
                            collected.append(content)
                            yield content
                    if not finished or not "".join(collected).strip():
                        raise LLMError("模型未返回完整回答，请检查服务后重试")
                    break
        except GeneratorExit:
            error_msg = "已取消"
            raise
        except Exception as exc:
            error_msg = str(exc)
            raise
        finally:
            if log_kind != "warmup":
                CALL_LOG.record(
                    kind=log_kind,
                    provider=self.provider,
                    model=self.model,
                    thinking=self.thinking_effort,
                    messages=messages,
                    response_text="".join(collected),
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    first_token_ms=first_token_ms,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    error=error_msg,
                )

    def transcribe(
        self,
        wav_bytes: bytes,
        language: str = "zh",
        prompt: Optional[str] = None,
    ) -> str:
        data: Dict[str, str] = {"model": self.model}
        if language:
            data["language"] = language
        if prompt:
            data["prompt"] = prompt

        def post(payload: Dict[str, str]) -> requests.Response:
            return self._session().post(
                self._url("/audio/transcriptions"),
                headers={"Authorization": f"Bearer {self.api_key}"},
                files={"file": ("chunk.wav", wav_bytes, "audio/wav")},
                data=payload,
                allow_redirects=False,
                timeout=(15.0, 120.0),
            )

        response = post(data)
        if response.status_code == 400 and "language" in data:
            fallback = dict(data)
            fallback.pop("language", None)
            response = post(fallback)
        self._check(response)
        try:
            body = response.json()
        except json.JSONDecodeError as exc:
            raise LLMError("语音服务返回了无效数据") from exc
        if not isinstance(body, dict) or not isinstance(body.get("text"), str):
            raise LLMError("语音服务未返回转写字段")
        return (body.get("text") or "").strip()

    def stream_vision(
        self,
        image_bytes: Any,
        system_prompt: str,
        user_text: str,
        temperature: float = 0.2,
    ) -> Iterator[str]:
        if isinstance(image_bytes, (bytes, bytearray)):
            images: List[bytes] = [bytes(image_bytes)]
        else:
            images = [bytes(item) for item in image_bytes]

        content: List[Dict[str, Any]] = [{"type": "text", "text": user_text}]
        for image in images:
            image_b64 = base64.b64encode(image).decode("ascii")
            mime = "image/jpeg" if image[:3] == b"\xff\xd8\xff" else "image/png"
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime};base64,{image_b64}"},
                }
            )

        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": content},
        ]
        yield from self.stream_chat(messages, temperature=temperature, log_kind="exam")

    def test_connection(self) -> str:
        if not self.base_url.lower().startswith(("http://", "https://")):
            raise LLMError("Base URL 格式不正确，应以 http:// 或 https:// 开头")
        if self.provider != "ollama" and not self.api_key.strip():
            raise LLMError("API Key 不能为空")
        if not self.model.strip():
            raise LLMError("模型名称不能为空")

        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 32,
            "stream": False,
        }
        if self.vision_test:
            from io import BytesIO
            from PIL import Image

            sample = BytesIO()
            Image.new("RGB", (64, 64), "red").save(sample, format="PNG")
            data = base64.b64encode(sample.getvalue()).decode("ascii")
            payload["messages"][0]["content"] = [
                {"type": "text", "text": "只回复这张图片的主要颜色"},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}},
            ]
        t0 = time.monotonic()
        try:
            response = self._session().post(
                self._url("/chat/completions"),
                headers=self._headers(),
                json=payload,
                timeout=(10.0, 25.0),
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise LLMError(f"网络请求失败：{exc}") from exc
        self._check(response)
        try:
            body = response.json()
        except json.JSONDecodeError as exc:
            raise LLMError("模型测试返回了无效数据") from exc
        if not isinstance(body, dict) or body.get("error") or not body.get("choices"):
            raise LLMError("模型测试没有获得有效回答")
        reply = str((body["choices"][0].get("message") or {}).get("content") or "").strip()
        if not reply:
            raise LLMError("模型测试没有获得有效回答")
        if self.vision_test and not ("红" in reply or "red" in reply.lower()):
            raise LLMError("连接可用，但模型未识别测试图片，请检查视觉能力")
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        return f"连接成功（{elapsed_ms} ms，模型：{self.model}）"


def _cli_error(provider: str, code: int, stderr: str) -> str:
    # CLI 的 stderr 可能含提示词、路径和凭据，界面和日志只接收固定文案。
    detail = stderr.casefold().rsplit("error:", 1)[-1]
    if code == 127 and "node" in detail:
        return "已找到订阅 CLI，但无法启动 Node.js。请检查 Node.js 安装路径。"
    if provider == "codex_cli":
        if any(k in detail for k in ("unexpected argument", "unknown feature", "unrecognized option")):
            return "本机 Codex CLI 版本不支持当前参数，请更新后重试。"
        if "effort" in detail and any(k in detail for k in ("unsupported", "not supported", "invalid value")):
            return "当前 Codex 模型或 CLI 不支持所选思考深度，请改用 CLI 默认或选择其他档位。"
        if any(
            k in detail
            for k in (
                "usage limit",
                "usage_limit",
                "quota",
                "rate limit",
                "rate_limit",
                "status 429",
                "http 429",
                "429 too many",
            )
        ):
            return "Codex 额度已用尽或请求过于频繁，请检查订阅额度后再试。"
        if any(
            k in detail
            for k in (
                "unauthorized",
                "http 401",
                "status 401",
                "not logged in",
                "codex login",
                "invalid_token",
                "authentication failed",
                "token expired",
                "refresh_token",
            )
        ):
            return (
                "Codex 登录无效，请在终端运行 codex login status 检查账号，必要时用 codex login 重新登录。"
            )
        if any(k in detail for k in ("model_not_found", "unsupported_model", "invalid_model")) or (
            "model" in detail
            and any(
                k in detail
                for k in (
                    "not supported",
                    "does not exist",
                    "no access",
                    "not available",
                    "not found for",
                    "not allowed",
                )
            )
        ):
            return "所选 Codex 模型不可用，请刷新列表并选择有权限的模型，或改用默认模型。"
        if any(
            k in detail
            for k in (
                "network",
                "connection refused",
                "connection reset",
                "timed out",
                "stream disconnected",
                "dns error",
                "error sending request",
            )
        ):
            return "Codex 网络连接失败，请检查网络和代理设置后重试。"
    return f"已找到订阅 CLI，但运行失败（退出码 {code}），请检查登录状态与模型。"


class SubscriptionCLIClient:
    """免 API Key 复用本机已登录的 Claude / ChatGPT (Codex) 订阅 CLI（Beta）。"""

    def __init__(
        self,
        provider: str,
        model: str = "",
        thinking_effort: str = "off",
        timeout: float = 90.0,
    ) -> None:
        self.provider = provider  # claude_cli / codex_cli
        self.model = (model or "").strip()
        self.thinking_effort = str(thinking_effort or "").strip().lower() or "off"
        if provider == "codex_cli" and self.thinking_effort not in ("off", *CODEX_EFFORTS):
            # 未知配置不能作为命令参数，也不能原样写入调用日志。
            self.thinking_effort = "invalid"
        self.timeout = timeout

    def _build_prompt(self, messages: List[Dict[str, Any]]) -> str:
        parts: List[str] = []
        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content", "")
            if isinstance(content, str) and content.strip():
                parts.append(f"[{role}]\n{content.strip()}")
        return "\n\n".join(parts)

    def _command(self, prompt: str) -> List[str]:
        if self.provider == "claude_cli":
            exe = resolve_cli("claude")
            if not exe:
                raise LLMError("未找到本机 claude 可执行文件，请检查 Claude Code 的安装路径与执行权限。")
            cmd = [exe, "-p", "--tools", ""]
            if self.model:
                cmd.extend(["--model", self.model])
            return cmd
        if self.provider == "codex_cli":
            exe = resolve_cli("codex")
            if not exe:
                raise LLMError(
                    "未找到本机 codex 可执行文件，请检查安装路径和执行权限。可在终端用 command -v codex 查看路径。"
                )
            if self.model and not valid_model_id(self.model):
                raise LLMError("请填写有效的 Codex 模型 ID，或从下拉列表中选择模型。")
            cmd = [exe, "exec", "--sandbox", "read-only", "--skip-git-repo-check", "--ephemeral"]
            # 保留本机登录和模型配置。仅本次问答关闭不需要的工具和记忆。
            for feature in (
                "shell_tool",
                "view_image",
                "apps",
                "plugins",
                "hooks",
                "browser_use",
                "computer_use",
                "image_generation",
                "memories",
                "goals",
                "multi_agent",
            ):
                cmd.extend(["-c", f"features.{feature}=false"])
            cmd.extend(["-c", 'web_search="disabled"'])
            if self.model:
                cmd.extend(["--model", self.model])
            if self.thinking_effort != "off":
                if self.thinking_effort not in CODEX_EFFORTS:
                    raise LLMError("请从列表中选择有效的 Codex 思考深度，或使用 CLI 默认。")
                cmd.extend(["--effort", self.thinking_effort])
            return [*cmd, "-"]
        raise LLMError(f"不支持的订阅 CLI：{self.provider}")

    def stream_chat(
        self,
        messages: List[Dict[str, Any]],
        temperature: float = 0.4,
        max_tokens: Optional[int] = None,
        log_kind: str = "interview",
    ) -> Iterator[str]:
        if log_kind == "warmup":
            return
        prompt = self._build_prompt(messages)
        t0 = time.monotonic()
        collected: List[str] = []
        error_msg = ""
        first_ms = 0
        try:
            command = self._command(prompt)
            # 不让工作目录中的项目说明影响面试答复。
            workdir = (
                tempfile.TemporaryDirectory(prefix="offercoming-")
                if self.provider == "codex_cli"
                else nullcontext()
            )
            with workdir as cwd:
                proc = subprocess.Popen(
                    command,
                    env=cli_environment(command[0]),
                    cwd=cwd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                try:
                    output, stderr = proc.communicate(input=prompt, timeout=self.timeout)
                except subprocess.TimeoutExpired as exc:
                    proc.kill()
                    proc.communicate()
                    raise LLMError("订阅 CLI 响应超时，请检查网络或改用其他模型。") from exc
            if proc.returncode != 0:
                raise LLMError(_cli_error(self.provider, proc.returncode, stderr or ""))
            if not output.strip():
                raise LLMError("订阅 CLI 没有返回回答")
            # 两个输出管道同步排空，不把错误输出和工具状态当作业务回答。
            first_ms = max(1, int((time.monotonic() - t0) * 1000))
            collected.append(output)
            yield output
        except OSError as exc:
            error_msg = "已找到订阅 CLI，但无法启动。请检查可执行文件、运行环境和权限。"
            raise LLMError(error_msg) from exc
        except Exception as exc:
            error_msg = str(exc)
            raise
        finally:
            CALL_LOG.record(
                kind=log_kind,
                provider=self.provider,
                model=self.model or self.provider,
                thinking=self.thinking_effort,
                messages=messages,
                response_text="".join(collected),
                latency_ms=int((time.monotonic() - t0) * 1000),
                first_token_ms=first_ms,
                error=error_msg,
            )

    def test_connection(self) -> str:
        t0 = time.monotonic()
        chunks = list(
            self.stream_chat(
                [{"role": "user", "content": "只回复 OK"}],
                log_kind="test",
            )
        )
        out = "".join(chunks).strip()
        if not out:
            raise LLMError("订阅 CLI 没有返回回答")
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        model = self.model or "CLI 默认模型"
        effort = ""
        if self.provider == "codex_cli":
            selected = "CLI 默认" if self.thinking_effort == "off" else self.thinking_effort
            effort = f"，所选思考深度：{selected}"
        return f"订阅 CLI 连接成功（模型：{model}{effort}，{elapsed_ms} ms，输出：{out[:40]}）"


def create_text_client(api_cfg: Dict[str, Any]):
    """按配置创建文本模型客户端（支持 OpenAI 兼容 / 本地 Ollama / Claude CLI / Codex CLI）。"""
    provider = str(api_cfg.get("provider") or "openai_compatible").strip().lower()
    thinking = str(api_cfg.get("thinking_effort") or "off")
    model = str(api_cfg.get("model") or "").strip()
    if provider != "openai_compatible" and model == DEFAULT_CONFIG["text_api"]["model"]:
        model = ""
    if provider in ("claude_cli", "codex_cli"):
        return SubscriptionCLIClient(provider=provider, model=model, thinking_effort=thinking)
    if provider == "ollama":
        base_url = str(api_cfg.get("base_url") or "http://localhost:11434/v1").strip()
        if not is_loopback_url(base_url):
            base_url = "http://localhost:11434/v1"
        return OpenAICompatibleClient(
            base_url=base_url,
            api_key="",
            model=model or "llama3.2",
            thinking_effort=thinking,
            provider="ollama",
        )
    api_key = str(api_cfg.get("api_key") or "").strip()
    if provider != "openai_compatible" or not api_key:
        return None
    return OpenAICompatibleClient(
        base_url=str(api_cfg.get("base_url") or ""),
        api_key=api_key,
        model=model,
        thinking_effort=thinking,
        provider="openai_compatible",
    )
