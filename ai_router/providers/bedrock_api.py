"""Any Amazon Bedrock model through the Converse API (boto3). Needs AWS credentials (saved in Configuration > AI models, or the usual AWS settings)."""

from __future__ import annotations

import asyncio
import os
from typing import Any, Mapping

from ..config import ModelSpec
from .base import Completion, Provider, ProviderError, Turns, with_json_instruction

UNAVAILABLE = {"ThrottlingException", "ServiceUnavailableException", "ModelNotReadyException",
               "InternalServerException", "ModelTimeoutException", "ServiceQuotaExceededException"}


def build_request(spec: ModelSpec, turns: Turns, system: str | None, max_tokens: int | None,
                  json_mode: bool, json_schema: Mapping[str, Any] | None) -> dict[str, Any]:
    request: dict[str, Any] = {
        "modelId": spec.model,
        "messages": [{"role": role, "content": [{"text": text}]} for role, text in turns],
        "inferenceConfig": {"maxTokens": max_tokens or spec.max_tokens},
    }
    # Converse has no JSON mode that works across model families, so the schema goes in the instructions.
    system = with_json_instruction(system, json_mode, json_schema)
    if system:
        request["system"] = [{"text": system}]
    if spec.extra:
        request["additionalModelRequestFields"] = dict(spec.extra)
    return request


def parse_response(response: Mapping[str, Any], spec: ModelSpec) -> Completion:
    content = response.get("output", {}).get("message", {}).get("content", [])
    stop = response.get("stopReason")
    usage = response.get("usage", {})
    finish = {"end_turn": "complete", "stop_sequence": "complete", "max_tokens": "max_tokens",
              "content_filtered": "refused", "guardrail_intervened": "refused"}.get(stop, "other")
    return Completion(
        text="" if finish == "refused" else "".join(block.get("text", "") for block in content),
        model=spec.model,
        finish=finish,
        input_tokens=usage.get("inputTokens", 0),
        output_tokens=usage.get("outputTokens", 0),
        detail=stop if finish in ("refused", "other") else None,
    )


class BedrockProvider(Provider):
    name = "bedrock"
    label = "Amazon Bedrock"
    sdk_module = "boto3"
    package = "boto3"

    def __init__(self, settings=None):
        super().__init__(settings)
        self._client = None

    @property
    def region(self) -> str | None:
        return self.options.get("region") or os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")

    def _session(self):
        import boto3
        if self.secret and self.options.get("access_key_id"):     # an access key saved in Configuration > AI models
            return boto3.Session(aws_access_key_id=self.options["access_key_id"], aws_secret_access_key=self.secret,
                                 region_name=self.region)
        return boto3.Session(profile_name=self.options.get("profile"), region_name=self.region)

    def credentials_status(self) -> tuple[bool, str]:
        if not self.region:
            return False, "no AWS region (set region under [providers.bedrock] or AWS_REGION)"
        try:
            credentials = self._session().get_credentials()
        except Exception as exc:  # e.g. the named profile does not exist
            return False, f"AWS credentials could not be loaded: {exc}"
        if credentials is None and not os.environ.get("AWS_BEARER_TOKEN_BEDROCK"):
            return False, "no AWS credentials found (an IAM role, a profile, or AWS_BEARER_TOKEN_BEDROCK)"
        return True, ""

    async def complete(self, spec, turns, *, system=None, max_tokens=None, json_mode=False, json_schema=None) -> Completion:
        from botocore.config import Config
        from botocore.exceptions import BotoCoreError, ClientError

        if self._client is None:
            config = Config(read_timeout=900, connect_timeout=10, retries={"max_attempts": 3, "mode": "standard"})
            self._client = self._session().client("bedrock-runtime", config=config)
        request = build_request(spec, turns, system, max_tokens, json_mode, json_schema)
        try:
            response = await asyncio.to_thread(self._client.converse, **request)
        except ClientError as exc:
            error = exc.response.get("Error", {})
            code, message = error.get("Code", "Error"), error.get("Message", str(exc))
            if code in UNAVAILABLE:
                raise ProviderError(f"{self.label} is busy or unavailable for {spec.model} ({code})") from exc
            if code == "AccessDeniedException":
                raise ProviderError(f"no access to {spec.model} on {self.label} (enable model access and check "
                                    f"IAM permissions): {message}") from exc
            raise ProviderError(f"{self.label} rejected the request to {spec.model} ({code}): {message}") from exc
        except BotoCoreError as exc:  # credentials, network, endpoint problems
            raise ProviderError(f"could not call {self.label}: {exc}") from exc
        return parse_response(response, spec)
