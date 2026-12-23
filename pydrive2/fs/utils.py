import io
from operator import index
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator


class IterStream(io.RawIOBase):
    """Wraps an iterator yielding bytes as a file object."""

    def __init__(self, iterator, on_close=None):
        super().__init__()
        self.iterator: Iterator[bytes] = filter(None, iterator)
        self._chunk: io.BytesIO | None = None
        self._on_close = on_close

    @property
    def leftover(self) -> bytes | memoryview:
        if self._chunk is None:
            return b""
        data = self._chunk.getvalue()
        pos = self._chunk.tell()
        return memoryview(data)[pos:] if pos else data

    @leftover.setter
    def leftover(self, value: bytes | memoryview) -> None:
        self._chunk = io.BytesIO(value) if value else None

    def readable(self):
        return True

    def close(self):
        if self.closed:
            return
        on_close, self._on_close = self._on_close, None
        try:
            if on_close is not None:
                on_close()
        finally:
            self._chunk = None
            self.iterator = iter(())
            super().close()

    def _take(self, read, arg):
        # Buffer only one response chunk. A bounded read can return short.
        if self._chunk is None:
            self._chunk = io.BytesIO(next(self.iterator, b""))
        result = read(self._chunk, arg)
        if self._chunk.tell() == len(self._chunk.getvalue()):
            self._chunk = None
        return result

    def read(self, size=-1):
        self._checkClosed()
        return super().read(-1 if size is None else size)

    def readinto(self, b):
        self._checkClosed()
        with memoryview(b).cast("B") as dest:
            if dest.readonly:
                raise TypeError("readinto() requires a writable buffer")
            return self._take(io.BytesIO.readinto, dest) if dest else 0

    readinto1 = readinto

    def read1(self, n=-1):
        self._checkClosed()
        n = -1 if n is None else index(n)
        return self._take(io.BytesIO.read, n) if n else b""

    def readline(self, size=-1):
        self._checkClosed()
        size = -1 if size is None else index(size)
        parts = []
        try:
            while size:
                part = self._take(io.BytesIO.readline, size)
                if not part:
                    break
                parts.append(part)
                if part.endswith(b"\n"):
                    break
                if size > 0:
                    size -= len(part)
        except BaseException:
            # Keep a partial line readable if fetching the next chunk failed.
            if parts:
                self.leftover = b"".join(parts)
                del parts
            raise
        return b"".join(parts)

    def peek(self, n=-1):
        """Peek at up to n bytes, or just the current chunk by default."""
        self._checkClosed()
        n = index(n)
        if not n:
            return b""
        if n < 0:
            if self._chunk is None:
                self.leftover = next(self.iterator, b"")
            return bytes(self.leftover)
        available = len(self.leftover)
        if available < n:
            chunks = [self.leftover] if available else []
            try:
                for chunk in self.iterator:
                    chunks.append(bytes(chunk))
                    available += len(chunk)
                    del chunk
                    if available >= n:
                        break
            finally:
                # Preserve fetched bytes even if a later request fails.
                self.leftover = b"".join(chunks)
                # Keep only the joined data in a retained traceback.
                del chunks
        return bytes(self.leftover[:n])
