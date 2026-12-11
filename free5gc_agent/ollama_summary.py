"""Ask a local Ollama model to summarize already collected evidence."""

import json
from dataclasses import asdict, dataclass
from typing import Literal

import httpx2
from pydantic import BaseModel, ConfigDict, Field, PositiveInt

from .registration import Observation, RegistrationAssessment, RegistrationOutcome
from .spec_mcp import ClauseEvidence


SYSTEM_PROMPT = (
    "根据给定的 AMF 注册证据选择引用。"
    "outcome 必须使用 assessment.outcome。"
    "observation_lines 必须包含 required_observation_lines 的每一行，"
    "其他引用只能选自 observations 的行号。"
    "clause 必须使用 spec_evidence.clause。只返回指定 JSON Schema 字段。"
)
OUTCOME_TEXT = {
    "authentication_failure_observed": "AMF 日志第 {line} 行记录鉴权失败事件。",
    "registration_complete_observed": "AMF 日志第 {line} 行记录注册完成事件。",
    "registration_accept_sent": "AMF 日志第 {line} 行记录发送注册接受消息，仍需确认注册结果。",
    "registration_outcome_unknown": "AMF 日志第 {line} 行标记注册请求，当前片段的注册结果未知。",
}
NAS_CAUSE_TEXT = {
    "mac_failure": "MAC 校验失败",
    "non_5g_authentication_unacceptable": "不接受非 5G 鉴权",
    "ngksi_already_in_use": "NgKSI 已在使用",
    "synchronization_failure": "同步失败",
}


class SummarySelection(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    outcome: RegistrationOutcome
    observation_lines: list[PositiveInt] = Field(min_length=1)
    clause: Literal["4.2.2.2.2"]


class Explanation(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)
    summary_zh: str = Field(min_length=1, max_length=500)
    observation_lines: list[PositiveInt] = Field(min_length=1)
    clause: Literal["4.2.2.2.2"]


@dataclass(frozen=True)
class SummaryResult:
    status: Literal["generated", "unavailable", "invalid_response"]
    explanation: Explanation | None = None
    error: str | None = None


class SummaryError(ValueError):
    def __init__(self, status: Literal["unavailable", "invalid_response"], code: str):
        super().__init__(code)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class SummaryContext:
    observations: list[Observation]
    assessment: RegistrationAssessment
    specification: dict

    def required_lines(self) -> set[int]:
        required = {self.assessment.observed_at}
        if cause := self.assessment.nas_5gmm_cause:
            required.update((cause.failure_line, cause.line))
        return required

    def request(self, model: str, **options: int) -> dict:
        prompt = {
            "observations": [asdict(item) for item in self.observations],
            "assessment": self.assessment.to_payload(),
            "spec_evidence": self.specification,
            "required_observation_lines": sorted(self.required_lines()),
        }
        return {
            "model": model,
            "stream": False,
            "think": False,
            "format": SummarySelection.model_json_schema(),
            "options": {"temperature": 0, **options},
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
            ],
        }

    def select(self, answer: dict) -> SummarySelection:
        if answer["done"] is not True:
            raise SummaryError("invalid_response", "INCOMPLETE_GENERATION")
        selection = SummarySelection.model_validate_json(answer["message"]["content"])
        if selection.outcome != self.assessment.outcome:
            raise SummaryError("invalid_response", "UNVERIFIED_SUMMARY_OUTCOME")
        allowed = {item.line for item in self.observations}
        if cause := self.assessment.nas_5gmm_cause:
            allowed.add(cause.line)
        if not self.required_lines() <= set(selection.observation_lines) <= allowed or (
            selection.clause != self.specification["clause"]
        ):
            raise SummaryError("invalid_response", "UNVERIFIED_SUMMARY_REFERENCES")
        return selection

    def render(self, selection: SummarySelection) -> Explanation:
        summary = OUTCOME_TEXT[self.assessment.outcome].format(line=self.assessment.observed_at)
        if cause := self.assessment.nas_5gmm_cause:
            summary += f"第 {cause.line} 行记录 NAS 5GMM 原因为{NAS_CAUSE_TEXT[cause.cause]}。"
        if self.assessment.outcome == "authentication_failure_observed":
            summary += "当前证据不足以确定根因。"
        evidence = self.specification
        summary += f"规范参考 TS {evidence['spec_id']} V{evidence['version']} §{evidence['clause']}。"
        return Explanation(summary_zh=summary, observation_lines=sorted(set(selection.observation_lines)),
                           clause=selection.clause)


class OllamaClient:
    def __init__(self, http: httpx2.AsyncClient, base_url: str, model: str):
        self.http = http
        self.base_url = base_url.rstrip("/")
        tail = model.rsplit("/", 1)[-1]
        self.model = model if ":" in tail else f"{model}:latest"

    async def summarize(
        self, observations: list[Observation], assessment: RegistrationAssessment, evidence: ClauseEvidence,
    ) -> SummaryResult:
        context = SummaryContext(observations, assessment, evidence.model_dump())
        try:
            await self.local_model()
            answer = await self.chat(context.request(self.model), timeout=180)
            selection = context.select(answer)
        except SummaryError as exc:
            return SummaryResult(exc.status, error=exc.code)
        except httpx2.HTTPStatusError as exc:
            return SummaryResult("unavailable", error=f"OLLAMA_HTTP_{exc.response.status_code}")
        except (httpx2.RequestError, OSError) as exc:
            return SummaryResult("unavailable", error=type(exc).__name__)
        except (KeyError, TypeError, ValueError):
            return SummaryResult("invalid_response", error="INVALID_OLLAMA_RESPONSE")

        return SummaryResult("generated", explanation=context.render(selection))

    async def local_model(self) -> dict:
        response = await self.http.get(f"{self.base_url}/api/tags", timeout=5)
        response.raise_for_status()
        available = response.json()["models"]
        if not isinstance(available, list):
            raise SummaryError("invalid_response", "INVALID_MODEL_LIST")
        selected = next((item for item in available if isinstance(item, dict)
                         and item.get("name", item.get("model")) == self.model), None)
        if selected is None:
            raise SummaryError("unavailable", "LOCAL_MODEL_NOT_INSTALLED")
        if (selected.get("remote_host") or selected.get("remote_model")
                or self.model.lower().endswith((":cloud", "-cloud"))):
            raise SummaryError("unavailable", "LOCAL_MODEL_REQUIRED")
        return selected

    async def chat(self, payload: dict, *, timeout: float) -> dict:
        response = await self.http.post(f"{self.base_url}/api/chat", timeout=timeout, json=payload)
        response.raise_for_status()
        answer = response.json()
        if not isinstance(answer, dict):
            raise SummaryError("invalid_response", "INVALID_OLLAMA_RESPONSE")
        return answer
