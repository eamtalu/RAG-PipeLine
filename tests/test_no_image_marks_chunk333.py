"""Chunk 333: an answer never carries markdown image marks such as "![](chart)".

The model sometimes writes "![](chart)" where it means the chart drawn beside the answer. Nothing
renders markdown images (the Teams screen draws bold and links only; the PDF and Excel take the
text as words), so the mark showed as literal text on the screen and in the downloaded PDF. The
runtime now takes every image mark off the answer before it leaves, whatever drew it.
"""
import pytest
from langchain_core.messages import AIMessage

from app.agent.presentation.blocks import strip_image_marks
from tests.test_agent_guards_pipeline_chunk164 import _custom_runtime, _run
from tests.test_analytics_agent_chunk124 import (  # noqa: F401 - autouse fixture
    _scripted,
    clean,
)


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Two short.\n\n![](chart)\n\nLeft out.", "Two short.\n\nLeft out."),
        ("Two short. ![chart](chart) See below.", "Two short. See below."),
        ("Two short.\n![Units short](https://example.invalid/c.png)", "Two short."),
        ("A [link](https://example.invalid) stays.", "A [link](https://example.invalid) stays."),
        ("Nothing to take off.", "Nothing to take off."),
    ],
)
def test_image_marks_are_taken_off_and_links_stay(text, expected):
    assert strip_image_marks(text) == expected


async def test_an_answer_with_a_chart_mark_leaves_the_runtime_without_it(tmp_path):
    model = _scripted(AIMessage(content="Two products were short.\n\n![](chart)\n\nMost were milk."))
    runtime = _custom_runtime(tmp_path, model=model, guards=["manipulation"])
    result = await _run(runtime, "which products were short today")
    assert result.answer == "Two products were short.\n\nMost were milk."
