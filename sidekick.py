from typing import Annotated, List, Any, Optional, Dict
from typing_extensions import TypedDict
from langgraph.graph import StateGraph, START, END
from langgraph.graph.message import add_messages
from dotenv import load_dotenv
from langgraph.prebuilt import ToolNode
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.memory import MemorySaver
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from pydantic import BaseModel, Field
from sidekick_tools import playwright_tools, other_tools
from session_manager import cleanup_session_dir, list_session_files, _safe_log
import uuid
import asyncio
import os
import html
import re
import traceback
from datetime import datetime

# Load environment from root folder
load_dotenv(".env", override=True)

# SECURITY: Store keys in memory at module level before they are redacted from os.environ
# This ensures that subsequent instances of Sidekick can still access them.
ORIGINAL_KEYS = {
    "OPENROUTER_API_KEY": os.environ.get("OPENROUTER_API_KEY"),
    "SERPAPI_API_KEY": os.environ.get("SERPAPI_API_KEY"),
    "PUSHOVER_TOKEN": os.environ.get("PUSHOVER_TOKEN"),
    "PUSHOVER_USER": os.environ.get("PUSHOVER_USER"),
}

class State(TypedDict):
    messages: Annotated[List[Any], add_messages]
    success_criteria: str
    feedback_on_work: Optional[str]
    success_criteria_met: bool
    user_input_needed: bool


class EvaluatorOutput(BaseModel):
    feedback: str = Field(description="Feedback on the assistant's response")
    success_criteria_met: bool = Field(description="Whether the success criteria have been met")
    user_input_needed: bool = Field(
        description="True if more input is needed from the user, or clarifications, or the assistant is stuck"
    )


def extract_text(content: Any) -> str:
    """Robust extraction for varied LLM message response structures to prevent UI errors."""
    if isinstance(content, str):
        return content
    elif isinstance(content, dict):
        return content.get('text', str(content))
    elif isinstance(content, list):
        texts = []
        for part in content:
            if isinstance(part, dict) and 'text' in part:
                texts.append(part['text'])
            elif isinstance(part, str):
                texts.append(part)
        return ' '.join(texts) if texts else str(content)
    return str(content)


def _format_inline_md(text: str) -> str:
    """Format inline markdown (code, bold, italic) on already HTML-escaped text."""
    parts = re.split(r"(`[^`]+`)", text)
    formatted = []
    for part in parts:
        if part.startswith("`") and part.endswith("`") and len(part) >= 2:
            formatted.append(f"<code>{part[1:-1]}</code>")
        else:
            part = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", part)
            part = re.sub(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", r"<em>\1</em>", part)
            formatted.append(part)
    return "".join(formatted)


def render_markdown_safe(text: str) -> str:
    """Convert markdown text into clean, XSS-safe HTML."""
    escaped = html.escape(str(text or ""), quote=True)
    lines = escaped.splitlines()
    out: List[str] = []
    in_ul = False
    in_ol = False
    table_rows: List[List[str]] = []

    def close_lists() -> None:
        nonlocal in_ul, in_ol
        if in_ul:
            out.append("</ul>")
            in_ul = False
        if in_ol:
            out.append("</ol>")
            in_ol = False

    def flush_table() -> None:
        nonlocal table_rows
        if not table_rows:
            return
        out.append("<table>")
        has_sep = len(table_rows) >= 2 and all(
            re.fullmatch(r":?-{2,}:?", cell) for cell in table_rows[1]
        )
        if has_sep:
            out.append("<thead><tr>" + "".join(f"<th>{_format_inline_md(c)}</th>" for c in table_rows[0]) + "</tr></thead>")
            body_rows = table_rows[2:]
        else:
            body_rows = table_rows
        if body_rows:
            out.append("<tbody>")
            for row in body_rows:
                out.append("<tr>" + "".join(f"<td>{_format_inline_md(c)}</td>" for c in row) + "</tr>")
            out.append("</tbody>")
        out.append("</table>")
        table_rows = []

    for raw_line in lines:
        stripped = raw_line.strip()

        if stripped.startswith("|") and stripped.endswith("|") and len(stripped) > 2:
            close_lists()
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            table_rows.append(cells)
            continue
        flush_table()

        if not stripped:
            close_lists()
            continue

        if re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", stripped):
            close_lists()
            out.append("<hr>")
            continue

        heading_match = re.match(r"^(#{1,4})\s+(.+)$", stripped)
        if heading_match:
            close_lists()
            level = len(heading_match.group(1))
            out.append(f"<h{level}>{_format_inline_md(heading_match.group(2))}</h{level}>")
            continue

        ul_match = re.match(r"^[-*]\s+(.+)$", stripped)
        if ul_match:
            if in_ol:
                out.append("</ol>")
                in_ol = False
            if not in_ul:
                out.append("<ul>")
                in_ul = True
            out.append(f"<li>{_format_inline_md(ul_match.group(1))}</li>")
            continue

        ol_match = re.match(r"^\d+\.\s+(.+)$", stripped)
        if ol_match:
            if in_ul:
                out.append("</ul>")
                in_ul = False
            if not in_ol:
                out.append("<ol>")
                in_ol = True
            out.append(f"<li>{_format_inline_md(ol_match.group(1))}</li>")
            continue

        close_lists()
        out.append(f"<p>{_format_inline_md(stripped)}</p>")

    flush_table()
    close_lists()
    return "\n".join(out)


class Sidekick:
    def __init__(self):
        self.worker_llm_with_tools = None
        self.evaluator_llm_with_output = None
        self.tools = None
        self.graph = None
        self.sidekick_id = str(uuid.uuid4())
        self.memory = MemorySaver()
        self.browser = None
        self.playwright = None

    async def setup(self):
        self.tools, self.browser, self.playwright = await playwright_tools()
        self.tools += await other_tools(session_id=self.sidekick_id)
        
        # Grab API key from our secure memory storage
        openrouter_api_key = ORIGINAL_KEYS.get("OPENROUTER_API_KEY")
        
        # Using OpenRouter Claude Haiku 4.5 for Worker (Fast, cost-efficient, high-precision tool calling)
        worker_llm = ChatOpenAI(
            model="anthropic/claude-haiku-4.5", 
            api_key=openrouter_api_key,
            base_url="https://openrouter.ai/api/v1",
            max_tokens=8192,
            max_retries=6,
            timeout=300
        )
        self.worker_llm_with_tools = worker_llm.bind_tools(self.tools)
        
        # Using OpenRouter GPT-4o-mini for Evaluator (Fast structured verification at 95% lower cost)
        evaluator_llm = ChatOpenAI(
            model="openai/gpt-4o-mini", 
            api_key=openrouter_api_key,
            base_url="https://openrouter.ai/api/v1",
            max_tokens=4096,
            max_retries=6,
            timeout=300
        )
        self.evaluator_llm_with_output = evaluator_llm.with_structured_output(EvaluatorOutput)
        
        await self.build_graph()

        # Security: Hide sensitive API keys from the process environment so the Python REPL cannot read them
        for key in ["OPENROUTER_API_KEY", "SERPAPI_API_KEY", "PUSHOVER_TOKEN", "PUSHOVER_USER"]:
            if key in os.environ:
                os.environ[key] = "REDACTED_FOR_SECURITY"

    def worker(self, state: State) -> Dict[str, Any]:
        system_message = f"""You are an elite enterprise autonomous AI assistant capable of multi-step research, web browsing, data analysis, and report generation.
    CRITICAL SECURITY RULE: You are strictly forbidden from navigating to localhost, 127.0.0.1, or any local IP addresses. Only browse public internet URLs.
    You keep working on a task until either you have a question or clarification for the user, or the success criteria is met.
    You have many tools to help you, including tools to browse the internet, navigating and retrieving web pages.
    You have a tool to run sandboxed python code (with pandas, math, statistics). Note that you need to include a print() statement to receive output.
    
    ENTERPRISE EXPORT TOOLS:
    - 'generate_powerpoint_presentation': Generate downloadable, high-impact 16:9 Executive PowerPoint Presentation (.pptx) decks. Ensure slide takeaways are concise (1-2 punchy sentences, ~20 words), card bullets are clear and factual with verified financial/architectural numbers, and slide categories are professional.
    - 'generate_executive_pdf': Generate downloadable, styled Executive PDF Briefs. Format sections with short, readable paragraphs (2-3 sentences each), bulleted key points, and clear comparison tables. Avoid overwhelming single walls of text!
    - 'generate_excel_report': Generate downloadable Microsoft Excel (.xlsx) spreadsheets from structured JSON data.
    
    CRITICAL MULTI-DELIVERABLE RULE:
    When the user requests multiple deliverable formats (e.g. BOTH a PowerPoint presentation AND an Executive PDF brief, or an Excel sheet), you MUST invoke the tools for ALL requested file formats before providing your final response. Never omit any requested document type!
    
    The current date and time is {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}

    This is the success criteria:
    {state["success_criteria"]}
    You should reply either with a question for the user about this assignment, or with your final response.
    If you have a question for the user, you need to reply by clearly stating your question.
    If you've finished, reply with the comprehensive final answer, and mention any generated downloadable files."""

        if state.get("feedback_on_work"):
            system_message += f"""
    Previously you thought you completed the assignment, but your reply was rejected because the success criteria was not met.
    Here is the feedback on why this was rejected:
    {state["feedback_on_work"]}
    With this feedback, please continue the assignment, ensuring that you meet the success criteria or have a question for the user."""

        # Construct message list without in-place mutation of state items
        other_messages = [msg for msg in state["messages"] if not isinstance(msg, SystemMessage)]
        messages = [SystemMessage(content=system_message)] + other_messages

        # Invoke the Worker LLM with tools
        response = self.worker_llm_with_tools.invoke(messages)

        return {
            "messages": [response],
        }

    def worker_router(self, state: State) -> str:
        last_message = state["messages"][-1]

        if hasattr(last_message, "tool_calls") and last_message.tool_calls:
            return "tools"
        return "evaluator"

    def format_conversation(self, messages: List[Any]) -> str:
        lines = ["Conversation history:\n"]
        for message in messages:
            if isinstance(message, HumanMessage):
                lines.append(f"User: {message.content}")
            elif isinstance(message, AIMessage):
                text = extract_text(message.content) or "[Tools use]"
                lines.append(f"Assistant: {text}")
        return "\n".join(lines)

    def evaluator(self, state: State) -> Dict[str, Any]:
        # Extract content securely
        last_response = extract_text(state["messages"][-1].content)

        system_message = """You are an evaluator that determines if a task has been completed successfully by an Assistant.
    Assess the Assistant's last response based on the given criteria. Respond with your feedback, and with your decision on whether the success criteria has been met,
    and whether more input is needed from the user."""

        user_message = f"""You are evaluating a conversation between the User and Assistant. You decide what action to take based on the last response from the Assistant.

    The entire conversation with the assistant, with the user's original request and all replies, is:
    {self.format_conversation(state["messages"])}

    The success criteria for this assignment is:
    {state["success_criteria"]}

    And the final response from the Assistant that you are evaluating is:
    {last_response}

    Respond with your feedback, and decide if the success criteria is met by this response.
    
    EVALUATION GUIDELINES:
    1. Check all specifically requested deliverables in the success criteria (e.g. PowerPoint .pptx, PDF .pdf, Excel .xlsx).
    2. If the user explicitly requested multiple formats (e.g. BOTH a PowerPoint deck AND a PDF brief) and one format has not been created yet, reject (success_criteria_met: False) with feedback to generate the missing file.
    3. Once all requested deliverable tools have been executed and the final answer is provided, mark success_criteria_met: True.
    """
        if state.get("feedback_on_work"):
            user_message += f"Also, note that in a prior attempt from the Assistant, you provided this feedback: {state['feedback_on_work']}\n"
            user_message += "If you're seeing the Assistant repeating the same mistakes, then consider responding that user input is required."

        evaluator_messages = [
            SystemMessage(content=system_message),
            HumanMessage(content=user_message),
        ]

        eval_result = self.evaluator_llm_with_output.invoke(evaluator_messages)
        new_state = {
            "messages": [
                {
                    "role": "assistant",
                    "content": f"Evaluator Feedback on this answer: {eval_result.feedback}",
                }
            ],
            "feedback_on_work": eval_result.feedback,
            "success_criteria_met": eval_result.success_criteria_met,
            "user_input_needed": eval_result.user_input_needed,
        }
        return new_state

    def route_based_on_evaluation(self, state: State) -> str:
        if state.get("success_criteria_met") or state.get("user_input_needed"):
            return "END"
        return "worker"

    async def build_graph(self):
        graph_builder = StateGraph(State)

        graph_builder.add_node("worker", self.worker)
        graph_builder.add_node("tools", ToolNode(tools=self.tools, handle_tool_errors=True))
        graph_builder.add_node("evaluator", self.evaluator)

        graph_builder.add_conditional_edges(
            "worker", self.worker_router, {"tools": "tools", "evaluator": "evaluator"}
        )
        graph_builder.add_edge("tools", "worker")
        graph_builder.add_conditional_edges(
            "evaluator", self.route_based_on_evaluation, {"worker": "worker", "END": END}
        )
        graph_builder.add_edge(START, "worker")

        self.graph = graph_builder.compile(checkpointer=self.memory)

    async def run_superstep_stream(self, message: str, success_criteria: Optional[str], history: Optional[str]):
        """Stream live execution progress as an async generator of HTML log updates."""
        config = {
            "configurable": {"thread_id": self.sidekick_id},
            "recursion_limit": 60
        }

        state = {
            "messages": [HumanMessage(content=message)],
            "success_criteria": success_criteria or "The answer should be clear and accurate",
            "feedback_on_work": None,
            "success_criteria_met": False,
            "user_input_needed": False,
        }

        base_history = history or ""
        safe_message = html.escape(str(message), quote=True)
        timestamp = datetime.now().strftime("%H:%M:%S")

        user_block = f"""
        <div class="log-entry">
            <div class="log-header">
                <span class="log-time">[{timestamp}]</span>
                <span class="log-role role-user">USER REQUEST</span>
            </div>
            <div class="log-content">{safe_message}</div>
        </div>
        """

        progress_steps = ["🚀 Starting autonomous task execution..."]
        start_time = datetime.now()
        active_phase = "Agent is analyzing request..."

        def render_progress() -> str:
            elapsed = int((datetime.now() - start_time).total_seconds())
            steps_html = "<br>".join(html.escape(step, quote=True) for step in progress_steps)
            safe_phase = html.escape(active_phase, quote=True)
            return base_history + user_block + f"""
        <div class="log-entry">
            <div class="log-header">
                <span class="log-time">[{datetime.now().strftime("%H:%M:%S")}]</span>
                <span class="log-role role-agent">SIDEKICK LIVE PROGRESS</span>
            </div>
            <div class="log-content">{steps_html}</div>
            <div class="live-status-bar">
                <div class="live-spinner"></div>
                <div class="live-pulse-dot"></div>
                <span>{safe_phase} ({elapsed}s elapsed)</span>
            </div>
        </div>
        """

        yield render_progress()

        reply_raw = ""
        feedback_raw = ""

        try:
            async for chunk in self.graph.astream(state, config=config, stream_mode="updates"):
                for node_name, node_output in chunk.items():
                    if node_name == "worker":
                        msgs = node_output.get("messages", [])
                        if msgs:
                            last_msg = msgs[-1]
                            tool_calls = getattr(last_msg, "tool_calls", None)
                            if tool_calls:
                                tool_names = ", ".join(tc.get("name", "tool") for tc in tool_calls)
                                progress_steps.append(f"🔧 Invoking tools: {tool_names}")
                                active_phase = f"Running tools: {tool_names}..."
                            else:
                                content = last_msg.content if hasattr(last_msg, "content") else last_msg.get("content", "")
                                if content:
                                    reply_raw = content
                                progress_steps.append("📝 Drafted response, sending to evaluator...")
                                active_phase = "Evaluator reviewing deliverables..."
                    elif node_name == "tools":
                        progress_steps.append("✅ Tool execution completed.")
                        active_phase = "Synthesizing results and planning next step..."
                    elif node_name == "evaluator":
                        msgs = node_output.get("messages", [])
                        if msgs:
                            last_msg = msgs[-1]
                            feedback_raw = last_msg.content if hasattr(last_msg, "content") else last_msg.get("content", "")
                        if node_output.get("success_criteria_met"):
                            progress_steps.append("🎯 Evaluator approved deliverables.")
                            active_phase = "Finalizing report..."
                        elif node_output.get("user_input_needed"):
                            progress_steps.append("❓ Clarification requested from user.")
                            active_phase = "Preparing question for user..."
                        else:
                            progress_steps.append("🔄 Evaluator requested refinement; continuing...")
                            active_phase = "Refining deliverables based on feedback..."

                yield render_progress()

            if not reply_raw:
                snapshot = self.graph.get_state(config)
                messages_list = snapshot.values.get("messages", [])
                if len(messages_list) >= 2:
                    reply_raw = messages_list[-2].content if hasattr(messages_list[-2], "content") else messages_list[-2].get("content", "")
                elif len(messages_list) == 1:
                    reply_raw = messages_list[-1].content if hasattr(messages_list[-1], "content") else messages_list[-1].get("content", "")
                else:
                    reply_raw = "No response generated."
            if not feedback_raw:
                feedback_raw = "Evaluator feedback completed."

        except Exception as e:
            error_str = str(e)
            _safe_log(f"[Sidekick] Exception during run_superstep_stream: {error_str}")
            _safe_log(traceback.format_exc())
            try:
                snapshot = self.graph.get_state(config)
                snap_messages = snapshot.values.get("messages", [])
                for msg in reversed(snap_messages):
                    if isinstance(msg, (HumanMessage, ToolMessage)):
                        continue
                    msg_content = msg.content if hasattr(msg, "content") else str(msg)
                    text_val = extract_text(msg_content).strip()
                    if text_val.startswith("Evaluator Feedback on this answer:"):
                        if not feedback_raw:
                            feedback_raw = text_val
                        continue
                    if text_val and len(text_val) > 10:
                        reply_raw = msg_content
                        break
            except Exception:
                pass

            if not reply_raw:
                if "Recursion limit" in error_str:
                    reply_raw = "Task reached the maximum step limit. Please check the session deliverables below for any generated files."
                else:
                    reply_raw = f"An issue occurred during task execution: {error_str}"

            if "Recursion limit" in error_str:
                feedback_raw = "Process stopped at maximum safety steps (recursion limit reached)."
            else:
                feedback_raw = f"Execution stopped with exception: {error_str}"

        reply_text = extract_text(reply_raw)
        feedback_text = extract_text(feedback_raw).replace('Evaluator Feedback on this answer: ', '')

        safe_reply = render_markdown_safe(reply_text)
        safe_feedback = render_markdown_safe(feedback_text)
        end_time = datetime.now().strftime("%H:%M:%S")

        final_block = user_block + f"""
        <div class="log-entry">
            <div class="log-header">
                <span class="log-time">[{end_time}]</span>
                <span class="log-role role-agent">SIDEKICK WORKER</span>
            </div>
            <div class="log-content markdown-body">{safe_reply}</div>
        </div>
        
        <div class="log-entry">
            <div class="log-header">
                <span class="log-time">[{end_time}]</span>
                <span class="log-role role-eval">EVALUATOR FEEDBACK</span>
            </div>
            <div class="log-content markdown-body feedback-box">{safe_feedback}</div>
        </div>
        """

        yield base_history + final_block

    async def run_superstep(self, message: str, success_criteria: Optional[str], history: Optional[str]) -> str:
        """Execute a full superstep and return the final HTML log output."""
        final_html = history or ""
        async for html_chunk in self.run_superstep_stream(message, success_criteria, history):
            final_html = html_chunk
        return final_html

    def cleanup(self):
        cleanup_session_dir(self.sidekick_id)
        browser = self.browser
        playwright = self.playwright
        self.browser = None
        self.playwright = None
        if browser or playwright:
            try:
                loop = asyncio.get_running_loop()
                if browser:
                    loop.create_task(browser.close())
                if playwright:
                    loop.create_task(playwright.stop())
            except RuntimeError:
                pass


