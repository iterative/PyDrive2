import io
import logging
import tempfile
from contextlib import suppress
from functools import wraps
from operator import index
from typing import TYPE_CHECKING

from fsspec.compression import compr

logger = logging.getLogger(__name__)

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


class _SpoolWriter(io.BufferedIOBase):
    """Let a codec close its output without closing the spool we upload."""

    def __init__(self, buffer, limit):
        self.buffer = buffer
        self._memory_limit: int | None = limit
        self.failed = False

    def writable(self):
        return self.buffer.writable()

    def write(self, data):
        self._checkClosed()
        try:
            # Roll before copying data into BytesIO. Skip the check on disk.
            if self._memory_limit is not None:
                size = (
                    len(data)
                    if type(data) is bytes
                    else memoryview(data).nbytes
                )
                if self.buffer.tell() + size > self._memory_limit:
                    self.buffer.rollover()
                    self._memory_limit = None
            return self.buffer.write(data)
        except BaseException:
            # Even a codec's seek() or tell() can write to the spool.
            self.failed = True
            raise

    def flush(self):
        if not self.buffer.closed:
            self.buffer.flush()


def _discard_after_error(writer):
    # Even an interrupt during cleanup must preserve the original error.
    with suppress(BaseException):
        writer.discard()


def _discard_on_write_error(method):
    """A later close must never upload the prefix of a failed write."""

    @wraps(method)
    def guarded(self, data):
        try:
            return method(self, data)
        except BaseException:
            _discard_after_error(self)
            raise

    return guarded


class GDriveBufferedWriter(io.BufferedIOBase):
    """Stage a seekable body and upload it only on a successful close."""

    def __init__(self, fs, path, compression=None):
        self.fs = fs
        self.path = path
        self._closed = False
        # The writer owns the spool until either close or discard.
        self.buffer = tempfile.SpooledTemporaryFile(  # noqa: SIM115
            max_size=fs.blocksize
        )
        self._sink = _SpoolWriter(self.buffer, fs.blocksize)
        try:
            self._stream = compr[compression](self._sink, mode="w")
        except BaseException:
            with suppress(BaseException):
                self.buffer.close()
            raise

    @property
    def closed(self):
        return self._closed or self.buffer.closed

    def writable(self):
        return self._stream.writable()

    def tell(self):
        return self._stream.tell()

    def seekable(self):
        return self._stream.seekable()

    def seek(self, offset, whence=io.SEEK_SET):
        return self._stream.seek(offset, whence)

    @_discard_on_write_error
    def write(self, data):
        return self._stream.write(data)

    writelines = _discard_on_write_error(io.BufferedIOBase.writelines)

    def flush(self):
        self._checkClosed()
        try:
            self._stream.flush()
        except BaseException:
            _discard_after_error(self)
            raise

    def _finish(self, *, upload):
        if self.closed:
            return
        # The codec may already be closed after a failed write. We still
        # own the spool, and close() must never start a second upload.
        self._closed = True
        with self.buffer:
            self._stream.close()
            if upload and not self._sink.failed:
                self.buffer.seek(0)
                self.fs.upload_fobj(self.buffer, self.path)

    def close(self):
        self._finish(upload=True)

    def discard(self):
        with suppress(Exception):
            self._finish(upload=False)

    def _discard_unclosed(self):
        if not self.closed:
            _discard_after_error(self)
            logger.warning("Discarded unclosed Drive writer for %s", self.path)

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is None:
            self.close()
        elif exc_type is GeneratorExit:
            self._discard_unclosed()
        else:
            _discard_after_error(self)

    def __del__(self):
        if hasattr(self, "_stream"):
            self._discard_unclosed()


class GDriveTextWriter(io.TextIOWrapper):
    """The default text wrapper closes its buffer even on an exception."""

    write = _discard_on_write_error(io.TextIOWrapper.write)
    writelines = _discard_on_write_error(io.TextIOWrapper.writelines)

    def flush(self):
        # TextIOWrapper.close() closes the buffer even when flush fails.
        try:
            super().flush()
        except BaseException:
            _discard_after_error(self)
            raise

    def discard(self):
        if isinstance(self.buffer, GDriveBufferedWriter):
            self.buffer.discard()

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is None:
            self.close()
        elif isinstance(self.buffer, GDriveBufferedWriter):
            self.buffer.__exit__(exc_type, exc_val, exc_tb)

    def __del__(self):
        # A failed TextIOWrapper constructor can leave buffer inaccessible.
        with suppress(ValueError):
            if isinstance(self.buffer, GDriveBufferedWriter):
                self.buffer._discard_unclosed()
