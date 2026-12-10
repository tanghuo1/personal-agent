import asyncio, json, pathlib, sys
try:
    import websockets
except ImportError:
    print("NO_WEBSOCKETS"); sys.exit(2)

async def main():
    root = pathlib.Path("D:/私人agent/.e2e-profile/AppData/Roaming/personal-agent/daemon")
    token = (root/"token").read_text(encoding="utf-8").strip()
    port = (root/"port").read_text(encoding="utf-8").strip()
    uri = f"ws://127.0.0.1:{port}/ws"
    print("URI", uri)
    async with websockets.connect(uri) as ws:
        await ws.send(json.dumps({"type":"hello","token":token,"protocol":1,"client":"e2e-probe"}))
        for i in range(3):
            raw = await asyncio.wait_for(ws.recv(), timeout=10)
            msg = json.loads(raw)
            print("FRAME", i, msg.get("type"), json.dumps(msg, ensure_ascii=False)[:300])
            if i == 0: break
asyncio.run(main())
