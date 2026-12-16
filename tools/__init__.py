# tools/__init__.py
# Central registry. Import ALL_TOOLS and DESTRUCTIVE_TOOLS from here into the graph.

from tools.system_tools import open_application, set_volume, kill_process, focus_window, manage_window_layout, set_process_priority
from tools.browser_tools import navigate_to, get_page_text, web_search
from tools.obsidian_tools import read_note, write_note, append_note, search_vault, follow_links
from tools.vision_tools import analyze_screen
from tools.file_tools import FILE_TOOLS
from tools.browser_control import BROWSER_CONTROL_TOOLS
from tools.window_tools import WINDOW_INSPECTION_TOOLS, WINDOW_EDITING_TOOLS
from tools.media_tools import MEDIA_TOOLS
from tools.whatsapp_tools import WHATSAPP_TOOLS
from tools.gmail_tools import GMAIL_TOOLS

# The flat list bound to the action model via .bind_tools()
ALL_TOOLS = [
    *FILE_TOOLS,
    *BROWSER_CONTROL_TOOLS,
    *WINDOW_INSPECTION_TOOLS,
    *WINDOW_EDITING_TOOLS,
    *MEDIA_TOOLS,
    *WHATSAPP_TOOLS,
    *GMAIL_TOOLS,
    # System tools
    open_application,
    set_volume,
    kill_process,
    focus_window,
    manage_window_layout,
    set_process_priority,
    # Research browsing stays separate from interactive browser workspaces.
    navigate_to,
    get_page_text,
    web_search,
    # Obsidian KAG tools
    read_note,
    write_note,
    append_note,
    search_vault,
    follow_links,
    # Vision tools (V2.2 Phase 3)
    analyze_screen,
]

# Tool names that require explicit user confirmation to execute.
# os_agent.safe_os_tool_call enforces this — the LLM cannot bypass it:
#   - blocked outright for automated input sources (internal_schedule, background_task)
#   - confirmation=True is only honored when the user's own goal text
#     contains an explicit confirmation (word-boundary regex match)
#   - REALTIME process priority is permanently disabled regardless
DESTRUCTIVE_TOOLS = {
    "kill_process",
    "set_process_priority",
}
