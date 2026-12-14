"""Role factory instantiating the 6 least-privilege SDLC agents."""

from typing import Dict

from agents.base_agent import SpecializedAgent
from pipeline.prompts import STAGE_SYSTEM_PROMPTS


def create_sdlc_agents() -> Dict[str, SpecializedAgent]:
    """Instantiate the 6 specialized SDLC agents with least-privilege tool permissions."""

    analyst = SpecializedAgent(
        role="Product Analyst",
        allowed_tools=["write_file", "todo_write"],
        max_steps=6,
        system_prompt=STAGE_SYSTEM_PROMPTS["analyst"],
    )

    architect = SpecializedAgent(
        role="System Architect",
        allowed_tools=["read_file", "write_file"],
        max_steps=8,
        system_prompt=STAGE_SYSTEM_PROMPTS["architect"],
    )

    developer = SpecializedAgent(
        role="Senior Developer",
        allowed_tools=["read_file", "write_file", "edit_file", "list_files"],
        max_steps=20,
        system_prompt=STAGE_SYSTEM_PROMPTS["developer"],
    )

    qa_debugger = SpecializedAgent(
        role="QA & Debugger",
        allowed_tools=["list_files", "read_file", "write_file", "edit_file", "grep_search"],
        max_steps=10,
        system_prompt=STAGE_SYSTEM_PROMPTS["qa_debugger"],
    )

    writer = SpecializedAgent(
        role="Technical Writer",
        allowed_tools=["list_files", "read_file", "write_file"],
        max_steps=10,
        system_prompt=STAGE_SYSTEM_PROMPTS["writer"],
    )

    reviewer = SpecializedAgent(
        role="Code Reviewer",
        allowed_tools=["list_files", "read_file", "grep_search", "write_file"],
        max_steps=14,
        system_prompt=STAGE_SYSTEM_PROMPTS["reviewer"],
    )

    return {
        "analyst": analyst,
        "architect": architect,
        "developer": developer,
        "qa_debugger": qa_debugger,
        "writer": writer,
        "reviewer": reviewer,
    }
