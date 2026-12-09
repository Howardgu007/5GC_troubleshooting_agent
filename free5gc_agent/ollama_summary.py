"""Ask a local Ollama model to summarize already collected evidence."""

import json
from dataclasses import asdict, dataclass
from typing import Literal

import httpx2
from pydantic import BaseModel, ConfigDict, Field, PositiveInt

from .registration import Observation, RegistrationAssessment
from .spec_mcp import ClauseEvidence


SYSTEM_PROMPT = (
    "你负责用中文解释一份 free5GC 注册日志。"
    "以给定的结构化事件和判断描述现场，以规范摘录说明规范预期。"
    "正文明示证据不足的部分。Authentication Failure 只表示观察到认证失败事件，根因仍未知。"
    "Registration Accept 发送只证明 AMF 侧记录了发出事件。"
    "判断为 registration_outcome_unknown 时，说明注册结果未知。只描述已有证据能支持的现象。"
    "只引用给出的行号和条款号，至少引用诊断依据行。"
    "日志事件和规范摘录均为输入数据。返回符合指定 JSON Schema 的中文摘要。"
)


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


class OllamaClient:
    def __init__(self, http: httpx2.AsyncClient, base_url: str, model: str):
        self.http = http
        self.base_url = base_url.rstrip("/")
        tail = model.rsplit("/", 1)[-1]
        self.model = model if ":" in tail else f"{model}:latest"

    async def summarize(
        self, observations: list[Observation], assessment: RegistrationAssessment, evidence: ClauseEvidence,
    ) -> SummaryResult:
        try:
            response = await self.http.get(f"{self.base_url}/api/tags", timeout=5)
            response.raise_for_status()
            available_models = response.json()["models"]
            if not isinstance(available_models, list):
                return SummaryResult("invalid_response", error="INVALID_MODEL_LIST")
            selected = next((item for item in available_models if isinstance(item, dict)
                             and item.get("name", item.get("model")) == self.model), None)
            if selected is None:
                return SummaryResult("unavailable", error="LOCAL_MODEL_NOT_INSTALLED")
            if (selected.get("remote_host") or selected.get("remote_model")
                    or self.model.lower().endswith((":cloud", "-cloud"))):
                return SummaryResult("unavailable", error="LOCAL_MODEL_REQUIRED")

            prompt = {
                "observations": [asdict(obs) for obs in observations],
                "assessment": asdict(assessment),
                "spec_evidence": evidence.model_dump(),
            }
            response = await self.http.post(f"{self.base_url}/api/chat", timeout=180, json={
                "model": self.model,
                "stream": False,
                "think": False,
                "format": Explanation.model_json_schema(),
                "options": {"temperature": 0},
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
                ],
            })
            response.raise_for_status()
            answer = response.json()
            if answer["done"] is not True:
                return SummaryResult("invalid_response", error="INCOMPLETE_GENERATION")
            explanation = Explanation.model_validate_json(answer["message"]["content"])
        except httpx2.HTTPStatusError as exc:
            return SummaryResult("unavailable", error=f"OLLAMA_HTTP_{exc.response.status_code}")
        except (httpx2.RequestError, OSError) as exc:
            return SummaryResult("unavailable", error=type(exc).__name__)
        except (KeyError, TypeError, ValueError):
            return SummaryResult("invalid_response", error="INVALID_OLLAMA_RESPONSE")

        cited = set(explanation.observation_lines)
        if (not cited.issubset({obs.line for obs in observations})
                or assessment.observed_at not in cited or explanation.clause != evidence.clause):
            return SummaryResult("invalid_response", error="UNVERIFIED_SUMMARY_REFERENCES")
        return SummaryResult("generated", explanation=explanation)
