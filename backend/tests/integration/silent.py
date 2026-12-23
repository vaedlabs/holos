"""Postgres gone silent: a proxy that keeps every connection open and stops forwarding."""

import asyncio
import threading

from sqlalchemy.engine import make_url

from app.data.engine import psycopg_url

from .conftest import TEST_URL

_URL = make_url(psycopg_url(TEST_URL)) if TEST_URL else None


class SilentProxy:
    """On a thread and a loop of its own, so a blocked test loop isn't a frozen database."""

    def __init__(self):
        self.frozen = False
        self.dropped: set[int] = set()  # these connections' traffic only, in order of opening
        self.opened = 0
        self._ready = threading.Event()
        self._thread = threading.Thread(target=lambda: asyncio.run(self._serve()), daemon=True)
        self._thread.start()
        assert self._ready.wait(5)

    @property
    def url(self) -> str:
        return _URL.set(host="127.0.0.1", port=self.port).render_as_string(False)

    def close(self) -> None:
        self._loop.call_soon_threadsafe(self._stop.set)
        self._thread.join(5)

    async def _serve(self) -> None:
        self._loop, self._stop = asyncio.get_running_loop(), asyncio.Event()
        server = await asyncio.start_server(self._open, "127.0.0.1", 0)
        self.port = server.sockets[0].getsockname()[1]
        self._ready.set()
        await self._stop.wait()
        server.close()

    async def _open(self, reader, writer) -> None:
        self.opened += 1
        number = self.opened
        far = None
        try:
            far_reader, far = await asyncio.open_connection(_URL.host or "localhost",
                                                            _URL.port or 5432)
            await asyncio.gather(self._pipe(reader, far, number),
                                 self._pipe(far_reader, writer, number))
        except (OSError, asyncio.CancelledError):
            pass
        finally:
            for end in (writer, far):
                if end is not None:
                    end.close()

    async def _pipe(self, reader, writer, number) -> None:
        try:
            while data := await reader.read(65536):
                while self.frozen or number in self.dropped:
                    await asyncio.sleep(0.01)  # clock: test_slow_peer
                writer.write(data)
                await writer.drain()
        finally:
            writer.close()
