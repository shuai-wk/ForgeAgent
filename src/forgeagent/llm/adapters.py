import os
from dataclasses import dataclass
from typing import Literal

import httpx
from pydantic import BaseModel, Field, ValidationError

from .contracts import Capabilities, ChatRequest, GatewayError, Profile, Reply, Usage


@dataclass(frozen=True)
class Replay:
    text: str
    provider = "replay"
    external = False
    capabilities = Capabilities()

    def check_ready(self) -> None:
        if not self.text:
            raise GatewayError("EMPTY_REPLAY")

    async def generate(self, request: ChatRequest, profile: Profile) -> Reply:
        return Reply(
            text=self.text,
            usage=Usage(
                input_tokens=len(request.prompt.encode()), output_tokens=len(self.text.encode())
            ),
        )


class _Message(BaseModel):
    role: Literal["assistant"]
    content: str = Field(min_length=1)


class _Choice(BaseModel):
    finish_reason: Literal["stop"]
    message: _Message


class _Tokens(BaseModel):
    prompt_tokens: int = Field(gt=0)
    completion_tokens: int = Field(ge=0)


class _Completion(BaseModel):
    choices: list[_Choice] = Field(min_length=1, max_length=1)
    usage: _Tokens


@dataclass(frozen=True)
class OpenAICompatible:
    """Single explicit origin, JSON mode. Do not forward credentials on redirects."""

    origin: str
    transport: httpx.AsyncBaseTransport | None = None
    external = True
    capabilities = Capabilities()

    def __post_init__(self) -> None:
        url = httpx.URL(self.origin)
        if (
            url.scheme != "https"
            or not url.host
            or url.userinfo
            or url.path != "/"
            or url.query
            or url.fragment
            or self.origin != str(url).rstrip("/")
        ):
            raise ValueError("expected canonical HTTPS origin without path")

    @property
    def provider(self) -> str:
        return self.origin

    def check_ready(self) -> None:
        if not os.getenv("FORGEAGENT_MODEL_KEY", "").strip():
            raise GatewayError("MISSING_KEY")

    async def generate(self, request: ChatRequest, profile: Profile) -> Reply:
        key = os.getenv("FORGEAGENT_MODEL_KEY")
        if not key or not key.strip():
            raise GatewayError("MISSING_KEY")
        deepseek = self.origin == "https://api.deepseek.com"
        endpoint = "/chat/completions" if deepseek else "/v1/chat/completions"
        options: dict[str, object] = (
            {"max_tokens": profile.max_output, "thinking": {"type": "disabled"}}
            if deepseek
            else {"max_completion_tokens": profile.max_output}
        )
        async with httpx.AsyncClient(
            transport=self.transport,
            timeout=profile.timeout_s,
            trust_env=False,
            follow_redirects=False,
        ) as client:
            response = await client.post(
                self.origin + endpoint,
                headers={"Authorization": f"Bearer {key}"},
                json={
                    "model": profile.model,
                    "temperature": profile.temperature,
                    "messages": [
                        {"role": "system", "content": "Return exactly one JSON object."},
                        {"role": "user", "content": request.prompt},
                    ],
                    "response_format": {"type": "json_object"},
                    **options,
                },
            )
        if response.status_code in (429, 500, 502, 503, 504):
            raise GatewayError("TRANSIENT")
        if not response.is_success:
            raise GatewayError("PROVIDER_REJECTED")
        try:
            data = _Completion.model_validate_json(response.content, strict=True)
        except ValidationError:
            raise GatewayError("INVALID_RESPONSE") from None
        return Reply(
            text=data.choices[0].message.content,
            usage=Usage(
                input_tokens=data.usage.prompt_tokens, output_tokens=data.usage.completion_tokens
            ),
        )
