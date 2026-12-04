"""Pydantic data models for crawling, testing, AI triage, scoring, and reporting."""

from __future__ import annotations

from typing import Literal
from pydantic import BaseModel, Field, model_validator

CheckStatus = Literal["pass", "fail", "skipped"]
Severity = Literal["Critical", "High", "Medium", "Low"]
Category = Literal["Functional", "Visual", "Responsive", "Accessibility", "Content"]


class RunOptions(BaseModel):
    url: str
    max_pages: int = Field(default=8, ge=1, le=25)
    max_depth: int = Field(default=2, ge=0, le=4)
    allow_form_submission: bool | None = None
    ai_enabled: bool = True
    slow_mo_ms: int = Field(default=0, ge=0, le=2000)


class LinkItem(BaseModel):
    href: str
    resolved_url: str = ""
    text: str = ""
    selector: str = ""
    is_same_origin: bool = True


class ButtonItem(BaseModel):
    text: str = ""
    button_type: str = "button"
    selector: str = ""
    disabled: bool = False
    is_submit: bool = False


class FormFieldItem(BaseModel):
    name: str = ""
    field_type: str = "text"
    tag: str = "input"
    required: bool = False
    selector: str = ""
    label: str = ""


class FormItem(BaseModel):
    selector: str = ""
    action: str = ""
    method: str = "get"
    fields: list[FormFieldItem] = Field(default_factory=list)
    submit_selector: str = ""


class ImageItem(BaseModel):
    src: str = ""
    resolved_src: str = ""
    alt: str | None = None
    has_alt_attr: bool = False
    selector: str = ""
    complete: bool = False
    natural_width: int = 0
    natural_height: int = 0


class HeadingItem(BaseModel):
    level: int
    text: str = ""
    selector: str = ""


class ConsoleErrorItem(BaseModel):
    type: str = "error"
    text: str = ""
    location: str = ""


class NetworkErrorItem(BaseModel):
    url: str = ""
    method: str = "GET"
    resource_type: str = ""
    status: int | None = None
    failure_text: str = ""


class PageInventory(BaseModel):
    url: str
    final_url: str = ""
    status_code: int | None = None
    title: str = ""
    depth: int = 0
    links: list[LinkItem] = Field(default_factory=list)
    buttons: list[ButtonItem] = Field(default_factory=list)
    forms: list[FormItem] = Field(default_factory=list)
    images: list[ImageItem] = Field(default_factory=list)
    headings: list[HeadingItem] = Field(default_factory=list)
    console_errors: list[ConsoleErrorItem] = Field(default_factory=list)
    network_errors: list[NetworkErrorItem] = Field(default_factory=list)
    screenshots: dict[str, str] = Field(default_factory=dict)
    load_error: str | None = None


class CheckResult(BaseModel):
    check_id: str
    check_type: str
    status: CheckStatus
    page_url: str
    screen_size: str = "1440x900"
    selector: str = ""
    region: str = ""
    title: str
    observed_value: str = ""
    expected_value: str = ""
    rule_severity: Severity = "Medium"
    rule_category: Category = "Functional"
    rule_explanation: str = ""
    rule_impact: str = ""
    rule_fix: str = ""
    evidence_screenshot: str = ""
    dedupe_key: str = ""


class IssueItem(BaseModel):
    issue_id: str
    source: Literal["code_check", "ai_visual"] = "code_check"
    badge: str | None = None
    title: str
    category: Category
    severity: Severity
    severity_reason: str
    explanation: str
    user_impact: str
    suggested_fix: str
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    page_url: str
    affected_pages: list[str] = Field(default_factory=list)
    screen_size: str = "1440x900"
    affected_screen_sizes: list[str] = Field(default_factory=list)
    selector: str = ""
    region: str = ""
    observed_value: str = ""
    screenshot_path: str = ""
    occurrences: int = 1
    ai_triaged: bool = False


class AITriageEntry(BaseModel):
    group_key: str = Field(description="Exact group_key provided in the input batch.")
    title: str = Field(description="Clear, concise engineering issue title.")
    category: Category
    severity: Severity
    severity_reason: str = Field(description="Why this severity level fits the impact.")
    explanation: str = Field(description="Root cause and technical explanation.")
    user_impact: str = Field(description="How this affects end users or conversions.")
    suggested_fix: str = Field(description="Concrete, actionable fix for developers.")
    confidence: float = Field(ge=0.0, le=1.0)


class AITriageBatchResponse(BaseModel):
    items: list[AITriageEntry] = Field(default_factory=list)


class AIVisualDefect(BaseModel):
    screen_size: str
    region: str = Field(description="Visible section/region, e.g., Hero section, Header navigation, Card grid.")
    title: str
    category: Category
    severity: Severity
    severity_reason: str
    observation: str = Field(description="Only defects directly visible in the screenshot.")
    user_impact: str
    suggested_fix: str
    confidence: float = Field(ge=0.0, le=1.0)


class AIVisualReviewResponse(BaseModel):
    defects: list[AIVisualDefect] = Field(default_factory=list)


class CheckTotals(BaseModel):
    total: int = 0
    passed: int = 0
    failed: int = 0
    skipped: int = 0

    @model_validator(mode="after")
    def verify_sum(self) -> "CheckTotals":
        if self.passed + self.failed + self.skipped != self.total:
            raise ValueError("passed + failed + skipped must equal total")
        return self


class HealthScore(BaseModel):
    score: float = Field(ge=0.0, le=100.0)
    grade: str
    formula: str
    breakdown: dict[str, float | int | str] = Field(default_factory=dict)


class RunProgress(BaseModel):
    run_id: str
    status: Literal["queued", "running", "completed", "failed"] = "queued"
    stage: str = "Initializing"
    current_page: str = ""
    pages_discovered: int = 0
    pages_crawled: int = 0
    checks_completed: int = 0
    latest_screenshot: str = ""
    message: str = ""


class RunReport(BaseModel):
    run_id: str
    target_url: str
    started_at: str
    completed_at: str = ""
    status: Literal["running", "completed", "failed"] = "running"
    options: RunOptions
    ai_status: Literal["enabled", "unavailable", "disabled"] = "enabled"
    ai_notice: str = ""
    health_score: HealthScore
    totals: CheckTotals
    severity_counts: dict[Severity, int] = Field(
        default_factory=lambda: {"Critical": 0, "High": 0, "Medium": 0, "Low": 0}
    )
    pages: list[PageInventory] = Field(default_factory=list)
    checks: list[CheckResult] = Field(default_factory=list)
    issues: list[IssueItem] = Field(default_factory=list)
    error_message: str | None = None
    method_and_limitations: list[str] = Field(default_factory=list)
