"""Tests for AI analyzer fallback, tall screenshot splitting, and structured triage."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from PIL import Image

from app.ai_analyzer import analyze_with_ai, split_tall_screenshot
from app.models import (
    AITriageBatchResponse,
    AITriageEntry,
    AIVisualDefect,
    AIVisualReviewResponse,
    IssueItem,
    PageInventory,
)


def _sample_issue() -> IssueItem:
    return IssueItem(
        issue_id="ISS-001",
        title="Broken link (HTTP 404): /pricing-legacy",
        category="Functional",
        severity="High",
        severity_reason="Rule-based classification.",
        explanation="Returned HTTP 404.",
        user_impact="Users hit a dead page.",
        suggested_fix="Fix link target.",
        page_url="http://127.0.0.1:8001/services",
        affected_pages=["http://127.0.0.1:8001/services"],
        screen_size="1440x900",
        affected_screen_sizes=["1440x900"],
        selector="a[href='/pricing-legacy']",
        observed_value="HTTP 404",
    )


def test_split_tall_screenshot(tmp_path: Path):
    tall_img = tmp_path / "tall.png"
    Image.new("RGB", (375, 3200), color=(240, 240, 240)).save(tall_img)
    slices = split_tall_screenshot(tall_img, max_slice_height=1600, overlap=120)
    assert len(slices) == 3

    short_img = tmp_path / "short.png"
    Image.new("RGB", (1440, 900), color=(255, 255, 255)).save(short_img)
    assert len(split_tall_screenshot(short_img)) == 1


@pytest.mark.asyncio
async def test_ai_fallback_when_disabled_or_missing_key(tmp_path: Path, monkeypatch):
    iss = _sample_issue()
    updated, status, notice = await analyze_with_ai([iss], [], tmp_path, ai_enabled=False)
    assert status == "disabled"
    assert "disabled" in notice.lower()
    assert not updated[0].ai_triaged

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with patch("app.ai_analyzer.get_gemini_api_key", return_value=None):
        updated2, status2, notice2 = await analyze_with_ai([_sample_issue()], [], tmp_path, ai_enabled=True)
    assert status2 == "unavailable"
    assert "AI unavailable" in notice2
    assert "Rule-based" in updated2[0].severity_reason


@pytest.mark.asyncio
async def test_ai_triage_and_visual_dedupe(tmp_path: Path):
    ss_dir = tmp_path / "screenshots"
    ss_dir.mkdir(parents=True)
    ss_file = ss_dir / "home_1440x900.png"
    Image.new("RGB", (1440, 900), color=(250, 250, 250)).save(ss_file)

    iss = _sample_issue()
    page = PageInventory(url="http://127.0.0.1:8001/services", screenshots={"1440x900": "screenshots/home_1440x900.png"})

    triage_resp = AITriageBatchResponse(
        items=[
            AITriageEntry(
                group_key="ISS-001",
                title="Broken Pricing Page Link",
                category="Functional",
                severity="High",
                severity_reason="Navigation to rate card returns 404.",
                explanation="The /pricing-legacy route is missing.",
                user_impact="Prospective clients cannot check pricing.",
                suggested_fix="Point link to /contact or /services#pricing.",
                confidence=0.95,
            )
        ]
    )
    visual_resp = AIVisualReviewResponse(
        defects=[
            AIVisualDefect(
                screen_size="1440x900",
                region="Header",
                title="Low contrast secondary button",
                category="Visual",
                severity="Low",
                severity_reason="Minor visual polish.",
                observation="Secondary button text blends slightly with background.",
                user_impact="Slightly harder to read.",
                suggested_fix="Darken button border and text.",
                confidence=0.82,
            ),
            AIVisualDefect(
                screen_size="1440x900",
                region="Footer",
                title="Uncertain ghost spacing",
                category="Visual",
                severity="Low",
                severity_reason="Low confidence.",
                observation="Might have minor spacing.",
                user_impact="Negligible.",
                suggested_fix="None.",
                confidence=0.40,
            ),
        ]
    )

    with patch("app.ai_analyzer.get_gemini_api_key", return_value="dummy-test-key"), patch(
        "app.ai_analyzer._call_gemini_structured",
        new=AsyncMock(side_effect=[(triage_resp, "gemini-4-hydrogen"), (visual_resp, "gemini-4-hydrogen")]),
    ):
        result, status, _ = await analyze_with_ai([iss], [page], tmp_path, ai_enabled=True)

    assert status == "enabled"
    assert len(result) == 2  # Low confidence 0.40 filtered out!
    assert result[0].title == "Broken Pricing Page Link"
    assert result[0].ai_triaged is True
    assert result[1].source == "ai_visual"
    assert result[1].badge == "AI-detected, needs review"
