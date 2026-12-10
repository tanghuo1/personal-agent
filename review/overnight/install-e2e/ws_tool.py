import asyncio, json, pathlib, os
import websockets

APPDATA = pathlib.Path(os.environ["APPDATA"]) / "personal-agent" / "daemon"

async def main():
    token = (APPDATA/"token").read_text(encoding="utf-8").strip()
    port = (APPDATA/"port").read_text(encoding="utf-8").strip()
    async with websockets.connect(f"ws://127.0.0.1:{port}/ws") as ws:
        await ws.send(json.dumps({"type":"hello","token":token,"protocol":1,"client":"tool-check"}))
        await ws.recv()
        sid = "tool-check-1"
        await ws.send(json.dumps({"type":"subscribe","sessionId":sid,"lastSeq":0}))
        await ws.recv()
        await ws.send(json.dumps({
            "type":"prompt","requestId":"tool-req-1","sessionId":sid,
            "text":"用 list_dir 列出当前工作目录顶层，只报文件数，不要别的。",
            "mode":"normal"}))
        text=""; status=None; tools=[]
        for _ in range(400):
            raw = await asyncio.wait_for(ws.recv(), timeout=90)
            m = json.loads(raw)
            t=m.get("type")
            if t=="receipt": print("RECEIPT", m.get("status"))
            elif t=="approval":
                print("APPROVAL", m.get("payload",{}).get("tool"))
                await ws.send(json.dumps({"type":"approval.respond","id":m.get("payload",{}).get("id"),"decision":"allow"}))
                print("APPROVED")
            elif t=="event":
                n=m.get("name")
                if n=="tool.start": tools.append(m["data"].get("name")); print("TOOL_START", m["data"].get("name"))
                elif n=="tool.end": print("TOOL_END", m["data"].get("name"), "ok=", m["data"].get("ok"))
                elif n=="assistant.delta": text+=m["data"].get("text","")
                elif n=="assistant.done": text=m["data"].get("text",text)
                elif n=="turn.end": status=m["data"].get("status"); break
                elif n=="error": print("EVENT_ERR", m["data"]); break
            elif t=="error": print("PROTO_ERR", m); break
        print("TOOLS", tools)
        print("REPLY", repr(text[:300]))
        print("STATUS", status)
asyncio.run(main())
