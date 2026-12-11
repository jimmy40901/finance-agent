import asyncio
import base64
import hashlib
import hmac
import json
import os
import sqlite3

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from graph import hive_builder
from init_db import DB_PATH, init_db

load_dotenv()
init_db()
app = FastAPI()

# 掛載 SQLite 持久化記憶，以 LINE user_id 作為 thread_id 保存對話與 interrupt 狀態
checkpoint_conn = sqlite3.connect(DB_PATH, check_same_thread=False)
memory = SqliteSaver(checkpoint_conn)
line_graph = hive_builder.compile(checkpointer=memory)

DUMMY_REPLY_TOKENS = {
    "00000000000000000000000000000000",
    "ffffffffffffffffffffffffffffffff",
}


def _to_text(content) -> str:
    """將 Gemini 回傳的 list 區塊或字串安全轉為非空純字串，避免 LINE API 400 錯誤"""
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict):
                if part.get("type") == "text" or (
                    "text" in part and part.get("type") != "thinking"
                ):
                    parts.append(str(part.get("text", "")))
            elif isinstance(part, str):
                parts.append(part)
        text = "".join(parts).strip()
    else:
        text = str(content or "").strip()
    return text or "不好意思，請再說一次您的需求。"


def verify_signature(body: bytes, signature: str, channel_secret: str) -> bool:
    digest = hmac.new(channel_secret.encode("utf-8"), body, hashlib.sha256).digest()
    expected = base64.b64encode(digest)
    return hmac.compare_digest(expected, signature.encode("utf-8"))


def reply_text(reply_token: str, text: str) -> None:
    token = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "")
    if not token:
        print("缺少 LINE_CHANNEL_ACCESS_TOKEN")
        return
    clean_text = _to_text(text).replace("**", "")[:1000]
    try:
        r = httpx.post(
            "https://api.line.me/v2/bot/message/reply",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "replyToken": reply_token,
                "messages": [{"type": "text", "text": clean_text}],
            },
            timeout=10,
        )
        if r.status_code != 200:
            print("LINE 回覆失敗，狀態碼：", r.status_code, r.text)
    except Exception as e:
        print("LINE 回覆失敗：", type(e).__name__, e)


def answer(user_id: str, text: str) -> str:
    try:
        text = text[:500].strip()
        uid = user_id or "default_line_user"
        config = {"configurable": {"thread_id": uid}}

        # 檢查該 LINE 用戶是否正處於 interrupt() 追問狀態
        state_snapshot = line_graph.get_state(config)
        is_interrupted = bool(
            state_snapshot.tasks and state_snapshot.tasks[0].interrupts
        )

        if is_interrupted:
            result = line_graph.invoke(Command(resume=text), config=config)
        else:
            result = line_graph.invoke(
                {
                    "messages": [HumanMessage(content=text)],
                    "user_id": uid,
                },
                config=config,
            )

        # 若執行後再次觸發 interrupt() 追問
        new_snapshot = line_graph.get_state(config)
        if new_snapshot.tasks and new_snapshot.tasks[0].interrupts:
            return _to_text(new_snapshot.tasks[0].interrupts[0].value)

        return _to_text(result["messages"][-1].content)

    except Exception as e:
        print("記帳助理處理失敗：", type(e).__name__, e)
        return "抱歉，系統暫時無法回覆，請稍後再試。"


@app.post("/callback")
async def callback(request: Request):
    body = await request.body()
    signature = request.headers.get("x-line-signature", "")
    secret = os.getenv("LINE_CHANNEL_SECRET", "")
    if not secret or not verify_signature(body, signature, secret):
        return JSONResponse({"error": "invalid signature"}, status_code=400)

    events = json.loads(body).get("events", [])
    for event in events:
        message = event.get("message", {})
        reply_token = event.get("replyToken", "")
        if (
            event.get("type") == "message"
            and message.get("type") == "text"
            and reply_token
            and reply_token not in DUMMY_REPLY_TOKENS
        ):
            user_id = event.get("source", {}).get("userId", "")
            reply = await asyncio.to_thread(answer, user_id, message.get("text", ""))
            reply_text(reply_token, reply)
    return {"events": len(events)}