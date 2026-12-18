import asyncio
from dotenv import load_dotenv

load_dotenv()

from langchain_core.messages import HumanMessage
from langgraph.checkpoint.memory import MemorySaver
from graph import create_hive_graph


async def main():
    # 1. 非同步建立主圖（自動載入發票存摺 MCP 工具）
    app = await create_hive_graph(checkpointer=MemorySaver())

    # 2. 匯出架構圖為 PNG（xray=True 展開子圖內部節點）
    try:
        png_data = app.get_graph(xray=True).draw_mermaid_png()
        with open("graph.png", "wb") as f:
            f.write(png_data)
        print("已產生架構圖：graph.png（可直接雙擊開啟查看）")
    except Exception as e:
        print("架構圖匯出略過：", type(e).__name__, e)
        print("可改複製下方 Mermaid 語法到 https://mermaid.live 轉存圖片：\n")
        print(app.get_graph(xray=True).draw_mermaid())

    config = {"configurable": {"thread_id": "local-test-1"}}
    print("\n=== 記帳助理本機測試啟動（輸入 exit 離開） ===")

    while True:
        user_input = input("\n你：").strip()
        if not user_input or user_input.lower() == "exit":
            break

        payload = {
            "messages": [HumanMessage(content=user_input)],
            "user_id": "local-test-1",
        }

        async for namespace, chunk in app.astream(
            payload, config=config, stream_mode="updates", subgraphs=True
        ):
            prefix = f"{namespace[0].split(':')[0]} -> " if namespace else ""
            for node_name in chunk:
                print(f"  [執行節點] {prefix}{node_name}")

        snapshot = await app.aget_state(config)
        raw_content = snapshot.values["messages"][-1].content
        if isinstance(raw_content, list):
            reply = "".join(
                part.get("text", "") if isinstance(part, dict) else str(part)
                for part in raw_content
            )
        else:
            reply = str(raw_content)
        print(f"助理：{reply.replace('**', '')}")


if __name__ == "__main__":
    asyncio.run(main())