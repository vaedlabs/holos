"""A worker in another process, for tests of a death by signal (R24)."""

import asyncio
import sys

import psycopg

from app.data.liveness import NS


def conninfo(engine) -> str:
    return engine.url.render_as_string(hide_password=False).replace("+psycopg", "", 1)


class OtherProcess:
    """Its own connection holding its own lock. Closing the connection is its death, the
    same signal a crash gives."""

    def __init__(self, conn: psycopg.AsyncConnection, key: int):
        self.conn, self.key = conn, key

    @classmethod
    async def start(cls, engine) -> "OtherProcess":
        conn = await psycopg.AsyncConnection.connect(conninfo(engine), autocommit=True)
        row = await (await conn.execute("SELECT nextval('worker_keys')")).fetchone()
        assert row is not None
        await conn.execute("SELECT pg_advisory_lock(%s, %s)", (NS, row[0]))
        return cls(conn, row[0])

    async def die(self) -> None:
        await self.conn.close()


# A real process: takes its lock, says its key, then waits on its stdin, which never closes
# before the kill (no clock: the test's kill ends it)
_CHILD = """
import sys, psycopg
conn = psycopg.connect(sys.argv[1], autocommit=True)
key = conn.execute("SELECT nextval('worker_keys')").fetchone()[0]
conn.execute("SELECT pg_advisory_lock(%s, %s)", (int(sys.argv[2]), key))
print(key, flush=True)
sys.stdin.read()
"""


class KilledProcess:
    """A second Python process holding a worker lock, for `kill -9` (marked `process`)."""

    def __init__(self, proc: asyncio.subprocess.Process, key: int):
        self.proc, self.key = proc, key

    @classmethod
    async def start(cls, engine) -> "KilledProcess":
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", _CHILD, conninfo(engine), str(NS),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        assert proc.stdout is not None
        line = await proc.stdout.readline()
        assert line, "the process ended before taking its lock"
        return cls(proc, int(line))

    async def die(self) -> None:
        """SIGKILL: no handler runs, no connection is closed politely; the kernel closes it."""
        if self.proc.returncode is None:
            self.proc.kill()
        await self.proc.wait()
