"""Allow only the configured workstation to reach loopback Grafana."""

import asyncio

from settings import load_site


async def pipe(reader, writer):
    while data := await asyncio.wait_for(reader.read(65536), 180):
        writer.write(data)
        await writer.drain()


async def accept(reader, writer, workstation):
    peer = writer.get_extra_info("peername")
    tasks = []
    upstream = None
    try:
        if not peer or peer[0] != workstation:
            return
        response, upstream = await asyncio.wait_for(
            asyncio.open_connection("127.0.0.1", 13001), 5
        )
        tasks = [
            asyncio.create_task(pipe(reader, upstream)),
            asyncio.create_task(pipe(response, writer)),
        ]
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    except (OSError, asyncio.TimeoutError):
        pass
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        writer.close()
        if upstream:
            upstream.close()


async def main():
    site = load_site()
    server = await asyncio.start_server(
        lambda r, w: accept(r, w, site["workstation"]), site["cloud"], 3001
    )
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
