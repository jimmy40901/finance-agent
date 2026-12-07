from dotenv import load_dotenv

load_dotenv()  # 優先載入 .env 裡的 GEMINI_API_KEY 與 LANGSMITH_* 設定

from langchain_core.messages import HumanMessage
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from graph import hive_builder

# 1. 使用課程標準 MemorySaver 編譯主圖
app = hive_builder.compile(checkpointer=MemorySaver())

# 2. 自動匯出架構圖為本機 PNG 圖片（xray=True 展開子圖內部節點）
try:
    png_data = app.get_graph(xray=True).draw_mermaid_png()
    with open("graph.png", "wb") as f:
        f.write(png_data)
    print("已產生最新架構圖：D:\\agent-v2\\graph.png")
except Exception as e:
    print("架構圖匯出略過：", e)

USER_ID = "local-test-1"
config = {"configurable": {"thread_id": USER_ID}}
print("\n=== 隨手記帳與預算助理本機測試（輸入 exit 離開） ===")

while True:
    user_input = input("\n你：").strip()
    if not user_input or user_input.lower() == "exit":
        break

    # 檢查目前是否處於 interrupt() 暫停追問狀態
    snapshot = app.get_state(config)
    is_interrupted = bool(snapshot.tasks and snapshot.tasks[0].interrupts)

    if is_interrupted:
        payload = Command(resume=user_input)
    else:
        payload = {"messages": [HumanMessage(content=user_input)], "user_id": USER_ID}

    # 即時印出主圖與子圖經過的每一個節點
    for namespace, chunk in app.stream(
        payload, config=config, stream_mode="updates", subgraphs=True
    ):
        prefix = f"{namespace[0].split(':')[0]} -> " if namespace else ""
        for node_name in chunk:
            print(f"  [執行節點] {prefix}{node_name}")

    # 檢查執行後是否觸發新的 interrupt() 追問，或是正常結束
    new_snapshot = app.get_state(config)
    if new_snapshot.tasks and new_snapshot.tasks[0].interrupts:
        question = new_snapshot.tasks[0].interrupts[0].value
        print(f"助理（追問）：{question}")
    else:
        raw_content = new_snapshot.values["messages"][-1].content
        if isinstance(raw_content, list):
            reply = "".join(
                part.get("text", "") if isinstance(part, dict) else str(part)
                for part in raw_content
            )
        else:
            reply = str(raw_content)
        print(f"助理：{reply}")