import io
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator


class IterStream(io.RawIOBase):
    """Wraps an iterator yielding bytes as a file object."""

    def __init__(self, iterator, on_close=None):
        super().__init__()
        self.iterator: Iterator[bytes] = filter(None, iterator)
        self._buf: bytes = b""
        self._pos: int = 0
        self._on_close = on_close

    @property
    def leftover(self) -> bytes | memoryview:
        if not self._pos:
            return self._buf
        return memoryview(self._buf)[self._pos :]

    @leftover.setter
    def leftover(self, value: bytes | memoryview) -> None:
        self._buf = value if isinstance(value, bytes) else bytes(value)
        self._pos = 0

    def readable(self):
        return True

    def close(self):
        try:
            if not self.closed and self._on_close is not None:
                self._on_close()
        finally:
            self._buf = b""
            self._pos = 0
            self.iterator = iter(())
            self._on_close = None
            super().close()

    def _next_chunk(self) -> bytes:
        chunk = next(self.iterator, b"")
        return chunk if isinstance(chunk, bytes) else bytes(chunk)

    def _take(self, size=-1):
        if size is None:
            size = -1
        if size == 0:
            return b""
        if self._pos >= len(self._buf):
            self._buf = self._next_chunk()
            self._pos = 0
            if not self._buf:
                return b""
        start = self._pos
        available = len(self._buf) - start
        if size < 0 or size >= available:
            buf = self._buf
            self._buf = b""
            self._pos = 0
            return buf if start == 0 else memoryview(buf)[start:]
        self._pos = start + size
        return memoryview(self._buf)[start : start + size]

    def read(self, size=-1):
        self._checkClosed()
        if size is None:
            size = -1
        return super().read(size)

    def readinto(self, b):
        self._checkClosed()
        with memoryview(b).cast("B") as dest:
            if dest.readonly:
                raise TypeError("readinto() requires a writable buffer")
            chunk = self._take(len(dest))
            dest[: len(chunk)] = chunk
            return len(chunk)

    readinto1 = readinto

    def read1(self, size=-1):
        self._checkClosed()
        return bytes(self._take(size))

    def readline(self, size=-1):
        self._checkClosed()
        if size is None:
            size = -1
        if size == 0:
            return b""
        limit = None if size < 0 else size

        buf = self._buf
        pos = self._pos
        if pos < len(buf):
            end = len(buf) if limit is None else min(len(buf), pos + limit)
            newline = buf.find(b"\n", pos, end)
            if newline != -1:
                stop = newline + 1
                self._pos = stop
                if stop == len(buf):
                    self._buf = b""
                    self._pos = 0
                return buf[pos:stop]
            if limit is not None and end - pos == limit:
                self._pos = end
                if end == len(buf):
                    self._buf = b""
                    self._pos = 0
                return buf[pos:end]
            chunks = [buf[pos:]]
            total = len(buf) - pos
            self._buf = b""
            self._pos = 0
        else:
            chunks = []
            total = 0
        del buf

        try:
            for raw in self.iterator:
                chunk = raw if isinstance(raw, bytes) else bytes(raw)
                del raw
                remaining = None if limit is None else limit - total
                search_end = (
                    len(chunk)
                    if remaining is None
                    else min(len(chunk), remaining)
                )
                newline = chunk.find(b"\n", 0, search_end)
                if newline != -1:
                    stop = newline + 1
                    chunks.append(chunk[:stop])
                    if stop < len(chunk):
                        self._buf = chunk
                        self._pos = stop
                    del chunk
                    break
                if remaining is not None and len(chunk) >= remaining:
                    chunks.append(chunk[:remaining])
                    if remaining < len(chunk):
                        self._buf = chunk
                        self._pos = remaining
                    del chunk
                    break
                chunks.append(chunk)
                total += len(chunk)
                del chunk
        except BaseException:
            # Preserve fetched bytes if a later chunk fails.
            if chunks:
                self._buf = b"".join(chunks)
                self._pos = 0
            del chunks
            raise

        if not chunks:
            return b""
        if len(chunks) == 1:
            return chunks[0]
        return b"".join(chunks)

    def peek(self, n=0):
        self._checkClosed()
        available = len(self._buf) - self._pos
        if n <= 0:
            if not available:
                self._buf = self._next_chunk()
                self._pos = 0
            return self._buf[self._pos :]
        if available < n:
            chunks = [self._buf[self._pos :]] if available else []
            self._buf = b""
            self._pos = 0
            try:
                for raw in self.iterator:
                    chunk = raw if isinstance(raw, bytes) else bytes(raw)
                    del raw
                    chunks.append(chunk)
                    available += len(chunk)
                    del chunk
                    if available >= n:
                        break
            finally:
                # Preserve fetched bytes even if a later request fails.
                self._buf = b"".join(chunks)
                self._pos = 0
                # Keep only the joined data in a retained traceback.
                del chunks
        return self._buf[self._pos : self._pos + n]
