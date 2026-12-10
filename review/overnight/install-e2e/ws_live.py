import asyncio, json, pathlib, os
import websockets

APPDATA = pathlib.Path(os.environ["APPDATA"]) / "personal-agent" / "daemon"

async def main():
    token = (APPDATA/"token").read_text(encoding="utf-8").strip()
    port = (APPDATA/"port").read_text(encoding="utf-8").strip()
    async with websockets.connect(f"ws://127.0.0.1:{port}/ws") as ws:
        await ws.send(json.dumps({"type":"hello","token":token,"protocol":1,"client":"live-check"}))
        print("WELCOME", json.loads(await ws.recv())["type"])
        sid = "live-check-1"
        await ws.send(json.dumps({"type":"subscribe","sessionId":sid,"lastSeq":0}))
        print("SNAP", json.loads(await ws.recv())["type"])
        await ws.send(json.dumps({
            "type":"prompt","requestId":"live-req-1","sessionId":sid,
            "text":"只回复两个字：收到","mode":"normal"}))
        text = ""
        status = None
        for _ in range(200):
            raw = await asyncio.wait_for(ws.recv(), timeout=60)
            m = json.loads(raw)
            t = m.get("type")
            if t == "receipt": print("RECEIPT", m.get("status"))
            elif t == "event":
                n = m.get("name")
                if n == "turn.start": print("TURN_START")
                elif n == "assistant.delta": text += m["data"].get("text","")
                elif n == "assistant.done": text = m["data"].get("text", text)
                elif n == "turn.end":
                    status = m["data"].get("status"); break
                elif n == "error": print("ERR", m["data"]); break
            elif t == "error": print("PROTO_ERR", m); break
        print("REPLY", repr(text[:200]))
        print("STATUS", status)
asyncio.run(main())
