"""muhua-agent 的基础 Agent 入口。

上下文（消息历史）通过 LangGraph 的 SqliteSaver 持久化到 SQLite，
进程退出后可用同一个 thread_id 继续之前的对话。

用法（使用 miniconda 的 LangChain 环境）：
    D:\\MiniConda\\envs\\LangChain\\python.exe agent.py
    D:\\MiniConda\\envs\\LangChain\\python.exe agent.py "你好"
    D:\\MiniConda\\envs\\LangChain\\python.exe agent.py -t user-123 "你好"

需要先设置 LLM_API_KEY（以及可选的 LLM_MODEL / LLM_BASE_URL）。
"""

import argparse
from pathlib import Path

from langchain.agents import create_agent
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.checkpoint.memory import InMemorySaver

from config import AGENT_DB_PATH, AGENT_SYSTEM_PROMPT, AGENT_THREAD_ID, get_model
from tools import TOOLS


def build_agent(checkpointer=None):
    """创建一个带工具调用能力的基础 Agent。

    checkpointer 为 None 时上下文只保存在内存中；传入 SqliteSaver 时持久化到 SQLite。
    """
    return create_agent(
        model=get_model(),
        tools=TOOLS,
        system_prompt=AGENT_SYSTEM_PROMPT,
        checkpointer=checkpointer,
    )


def _text_of(message) -> str:
    """从消息中提取纯文本，兼容 content 为字符串或内容块列表的情况。"""
    content = message.content
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text", ""))
        return "\n".join(part for part in parts if part)
    return str(content)


def _thread_config(thread_id: str) -> dict:
    return {"configurable": {"thread_id": thread_id}}


def _configure_sqlite(checkpointer) -> None:
    """生产环境建议：WAL 提升并发读性能，busy_timeout 避免短暂锁冲突直接报错。"""
    checkpointer.conn.execute("PRAGMA journal_mode=WAL")
    checkpointer.conn.execute("PRAGMA busy_timeout=5000")
    checkpointer.conn.commit()


def ask(agent, user_input: str, thread_id: str) -> None:
    """向 Agent 提问；对话状态由 checkpointer 按 thread_id 保存。"""
    result = agent.invoke(
        {"messages": [HumanMessage(content=user_input)]},
        config=_thread_config(thread_id),
    )
    messages = result["messages"]

    # 找到本轮用户消息，只展示其后的新增消息（历史保存在 SQLite 中）。
    start = next(
        i for i in range(len(messages) - 1, -1, -1)
        if isinstance(messages[i], HumanMessage)
    )
    for message in messages[start + 1:]:
        tool_calls = getattr(message, "tool_calls", None)
        if tool_calls:
            for call in tool_calls:
                print(f"[调用工具] {call['name']} 参数: {call['args']}")
        elif message.type == "tool":
            print(f"[工具返回] {message.name}")

    print(f"\nassistant> {_text_of(messages[-1])}\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="muhua-agent 基础对话 Agent")
    parser.add_argument("message", nargs="*", help="单次提问内容；省略则进入交互式对话")
    parser.add_argument(
        "-t", "--thread", default=AGENT_THREAD_ID,
        help=f"会话 ID（默认 {AGENT_THREAD_ID}），相同 ID 共享上下文",
    )
    parser.add_argument(
        "--db", default=AGENT_DB_PATH,
        help=f"SQLite 数据库文件路径（默认 {AGENT_DB_PATH}）",
    )
    parser.add_argument(
        "--init-db", action="store_true",
        help="只初始化 SQLite 数据库（建表），不启动对话、不需要 API Key",
    )
    args = parser.parse_args()

    db_path = Path(args.db).expanduser()
    if db_path.parent != Path("."):
        db_path.parent.mkdir(parents=True, exist_ok=True)

    # SqliteSaver 需要在整个进程生命周期内持有数据库连接。
    with SqliteSaver.from_conn_string(str(db_path)) as checkpointer:
        checkpointer.setup()
        _configure_sqlite(checkpointer)

        if args.init_db:
            print(f"SQLite 数据库已初始化: {db_path.resolve()}")
            return

        agent = build_agent(checkpointer)

        if args.message:
            ask(agent, " ".join(args.message), args.thread)
            return

        print(f"muhua-agent 已启动（SQLite: {db_path}，会话: {args.thread}）。")
        print("输入问题开始对话，输入 exit / quit 退出。\n")
        while True:
            try:
                user_input = input("user> ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\n再见！")
                break

            if not user_input:
                continue
            if user_input.lower() in {"exit", "quit", ":q"}:
                print("再见！")
                break

            try:
                ask(agent, user_input, args.thread)
            except Exception as exc:  # 单次请求失败不退出对话
                print(f"\n[错误] {type(exc).__name__}: {exc}\n")


if __name__ == "__main__":
    main()
