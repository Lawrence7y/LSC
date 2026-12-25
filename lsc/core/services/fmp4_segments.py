from __future__ import annotations

from dataclasses import dataclass

_FTYP_MARKER = b"ftyp"
_MOOV_MARKER = b"moov"
_MOOF_MARKER = b"moof"
_MDAT_MARKER = b"mdat"
_HEADER_SIZE = 8
_LARGE_HEADER_SIZE = 16

# Result status codes for strict box stepping.
_OK = "ok"
_WAIT = "wait"
_INVALID = "invalid"


@dataclass(frozen=True)
class Fmp4Segment:
    kind: str
    data: bytes


def _parse_box_header(buf: bytes | bytearray, offset: int) -> tuple[str, bytes, int]:
    """Parse one ISO BMFF box header at ``offset``.

    Returns ``(status, box_type, total_size)`` where status is one of
    ``ok`` / ``wait`` (need more bytes) / ``invalid`` (not a valid box header).
    Supports 64-bit ``largesize`` (size == 1) and rejects size 0 (box extends
    to EOF, unusable for streaming segmentation).
    """
    length = len(buf)
    if offset < 0 or offset + _HEADER_SIZE > length:
        return _WAIT, b"", 0
    size = int.from_bytes(buf[offset:offset + 4], "big")
    box_type = bytes(buf[offset + 4:offset + 8])
    if size == 1:
        if offset + _LARGE_HEADER_SIZE > length:
            return _WAIT, box_type, 0
        size = int.from_bytes(buf[offset + 8:offset + 16], "big")
        if size < _LARGE_HEADER_SIZE:
            return _INVALID, box_type, 0
        return _OK, box_type, size
    if size < _HEADER_SIZE:
        return _INVALID, box_type, 0
    return _OK, box_type, size


class Fmp4SegmentParser:
    def __init__(self, max_buffer_bytes: int = 1024 * 1024):
        self._buf = bytearray()
        self._max_buffer_bytes = max_buffer_bytes
        self._seen_init = False
        self.last_init_segment: bytes | None = None

    def feed(self, chunk: bytes) -> list[Fmp4Segment]:
        if chunk:
            self._buf.extend(chunk)

        segments: list[Fmp4Segment] = []
        while len(self._buf) > 8:
            segment = self._extract_next_segment()
            if segment is None:
                self._trim_oversized_buffer()
                break
            segments.append(segment)
        return segments

    def _extract_next_segment(self) -> Fmp4Segment | None:
        if not self._seen_init:
            init_data = self._extract_box_pair(_FTYP_MARKER, _MOOV_MARKER)
            if init_data is None:
                return None
            self._seen_init = True
            self.last_init_segment = init_data
            return Fmp4Segment(kind="init", data=init_data)

        media_data = self._extract_box_pair(_MOOF_MARKER, _MDAT_MARKER)
        if media_data is None:
            return None
        return Fmp4Segment(kind="media", data=media_data)

    def _try_extract_pair(
        self,
        buf: bytearray,
        start: int,
        first_marker: bytes,
        second_marker: bytes,
    ) -> tuple[str, bytes]:
        """Attempt strict box-size stepping from ``start``.

        Never searches inside a box payload: the first box's declared size is
        trusted (validated structurally) and stepping continues from the exact
        end of each box.  A fake ``mdat`` header embedded inside a ``moof``
        payload therefore cannot truncate the media segment.
        """
        status, box_type, size = _parse_box_header(buf, start)
        if status == _WAIT:
            return _WAIT, b""
        if status != _OK or box_type != first_marker:
            return _INVALID, b""
        if size > self._max_buffer_bytes * 4:
            return _INVALID, b""
        offset = start
        first_box = True
        while True:
            status, box_type, size = _parse_box_header(buf, offset)
            if status == _WAIT:
                return _WAIT, b""
            if status != _OK:
                return _INVALID, b""
            if size > self._max_buffer_bytes * 4:
                return _INVALID, b""
            box_end = offset + size
            if first_box and box_type != first_marker:
                return _INVALID, b""
            first_box = False
            if box_type == second_marker:
                if box_end > len(buf):
                    return _WAIT, b""
                data = bytes(buf[start:box_end])
                del buf[:box_end]
                return _OK, data
            # Intermediate box (or the first box): it must be complete before
            # we can trust the next header offset.
            if box_end > len(buf):
                return _WAIT, b""
            offset = box_end

    def _extract_box_pair(self, first_marker: bytes, second_marker: bytes) -> bytes | None:
        search_pos = 0
        while True:
            marker_idx = self._buf.find(first_marker, search_pos)
            if marker_idx < 0:
                return None
            if marker_idx < 4:
                search_pos = marker_idx + 1
                continue
            start = marker_idx - 4
            status, data = self._try_extract_pair(
                self._buf, start, first_marker, second_marker
            )
            if status == _OK:
                return data
            if status == _WAIT:
                return None
            # Corrupted leading bytes / bogus candidate: resync to the next
            # occurrence and require a structurally valid box header there.
            search_pos = marker_idx + 1

    def _trim_oversized_buffer(self) -> None:
        if len(self._buf) <= self._max_buffer_bytes * 2:
            return
        markers = (_FTYP_MARKER, _MOOF_MARKER)
        positions = [self._buf.find(marker, 4) for marker in markers]
        positions = [pos - 4 for pos in positions if pos >= 4]
        if positions:
            del self._buf[: min(positions)]


__all__ = ["Fmp4Segment", "Fmp4SegmentParser"]
