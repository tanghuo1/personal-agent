import asyncio, json, pathlib
import websockets

async def main():
    root = pathlib.Path("D:/私人agent/.e2e-profile/AppData/Roaming/personal-agent/daemon")
    token = (root/"token").read_text(encoding="utf-8").strip()
    port = (root/"port").read_text(encoding="utf-8").strip()
    async with websockets.connect(f"ws://127.0.0.1:{port}/ws") as ws:
        await ws.send(json.dumps({"type":"hello","token":token,"protocol":1,"client":"e2e-probe"}))
        print("WELCOME", json.loads(await ws.recv())["type"])
        await ws.send(json.dumps({"type":"subscribe","sessionId":"e2e-session","lastSeq":0}))
        for i in range(3):
            raw = await asyncio.wait_for(ws.recv(), timeout=10)
            m = json.loads(raw)
            print("FRAME", i, m.get("type"), json.dumps(m, ensure_ascii=False)[:260])
            if m.get("type") == "snapshot":
                break
        print("SUBSCRIBE_OK")
asyncio.run(main())
