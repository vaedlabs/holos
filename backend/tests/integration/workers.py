"""A worker in another process, for tests of a death by signal (R24)."""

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
