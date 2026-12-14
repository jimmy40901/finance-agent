import asyncio
import base64
import hashlib
import hmac
import json
import os

import aiosqlite
import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from graph import create_hive_graph
from init_db import DB_PATH

load_dotenv()
app = FastAPI()

_line_graph = None
_graph_lock = asyncio.Lock()

DUMMY_REPLY_TOKENS = {
    "00000000000000000000000000000000",
    "ffffffffffffffffffffffffffffffff",
}


async def get_line_graph():
    """延遲初始化並快取掛載了 AsyncSqliteSaver 與遠端發票 MCP 的主圖"""
    global _line_graph
    if _line_graph is not None:
        return _line_graph
    async with _graph_lock:
        if _line_graph is None:
            conn = await aiosqlite.connect(DB_PATH)
            memory = AsyncSqliteSaver(conn)
            _line_graph = await create_hive_graph(checkpointer=memory)
    return _line_graph


def _to_text(content) -> str:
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


async def reply_text(reply_token: str, text: str) -> None:
    token = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "")
    if not token:
        print("缺少 LINE_CHANNEL_ACCESS_TOKEN")
        return
    clean_text = _to_text(text).replace("**", "")[:1000]
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(
                "https://api.line.me/v2/bot/message/reply",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "replyToken": reply_token,
                    "messages": [{"type": "text", "text": clean_text}],
                },
            )
            if r.status_code != 200:
                print("LINE 回覆失敗，狀態碼：", r.status_code, r.text)
    except Exception as e:
        print("LINE 回覆失敗：", type(e).__name__, e)


async def answer(user_id: str, text: str) -> str:
    try:
        text = text[:500].strip()
        config = {"configurable": {"thread_id": user_id}}
        graph = await get_line_graph()

        result = await graph.ainvoke(
            {
                "messages": [HumanMessage(content=text)],
                "user_id": user_id,
            },
            config=config,
        )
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
            reply = await answer(user_id, message.get("text", ""))
            await reply_text(reply_token, reply)
    return {"events": len(events)}