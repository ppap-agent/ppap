"""Read embedded BIFF8 and OOXML pictures and their original one-based cell anchors."""

import struct


def xls_pictures(path: str, sheet: str) -> list[tuple[tuple[int, int, int, int], bytes | None]]:
    """(one-based anchor (top, left, bottom, right), picture bytes) of each picture on one sheet of a BIFF8 workbook."""
    import olefile

    with olefile.OleFileIO(path) as document:
        stream = document.openstream("Workbook" if document.exists("Workbook") else "Book").read()
    names, group, drawing, current, previous, position = {}, bytearray(), bytearray(), None, None, 0
    while position + 4 <= len(stream):
        kind, size = struct.unpack_from("<HH", stream, position)
        data = stream[position + 4 : position + 4 + size]
        if kind == 0x0085:
            length, wide = data[6], data[7]
            names[struct.unpack_from("<I", data)[0]] = data[8 : 8 + length * (2 if wide else 1)].decode("utf-16-le" if wide else "latin-1")
        elif kind == 0x00EB or kind == 0x003C and previous == 0x00EB:
            group.extend(data)
        elif kind == 0x0809:
            current = names.get(position)
        elif kind == 0x000A:
            current = None
        elif current == sheet and (kind == 0x00EC or kind == 0x003C and previous == 0x00EC):
            drawing.extend(data)
        if kind != 0x003C:
            previous = kind
        position += 4 + size

    def art(blob: bytes, start: int, end: int):
        while start + 8 <= end:
            header, kind, size = struct.unpack_from("<HHI", blob, start)
            yield header >> 4, kind, start + 8, min(start + 8 + size, end), header & 0xF == 0xF
            start += 8 + size

    store: list[bytes | None] = []

    def blips(start: int, end: int) -> None:
        for _instance, kind, begin, finish, container in art(bytes(group), start, end):
            if container:
                blips(begin, finish)
            elif kind == 0xF007 and finish - begin >= 36:
                name = group[begin + 33]
                embedded = next(iter(art(bytes(group), begin + 36 + name, finish)), None)
                if embedded is None or embedded[1] not in (0xF01D, 0xF01E):
                    store.append(None)
                else:
                    instance, _kind, data, stop, _ = embedded
                    store.append(bytes(group[data + 16 * (1 + (instance & 1)) + 1 : stop]))

    blips(0, len(group))
    blob = bytes(drawing)
    found: list[tuple[tuple[int, int, int, int], bytes | None]] = []

    def walk(start: int, end: int) -> None:
        for _instance, kind, begin, finish, container in art(blob, start, end):
            if kind == 0xF004:
                anchor, picture = None, None
                for count, part, data, stop, inner in art(blob, begin, finish):
                    if inner:
                        walk(data, stop)
                    elif part == 0xF010 and stop - data >= 18:
                        _flag, left, _dx, top, _dy, right, _dx2, bottom, _dy2 = struct.unpack_from("<9H", blob, data)
                        anchor = (top + 1, left + 1, bottom + 1, right + 1)
                    elif part == 0xF00B:
                        for index in range(count):
                            code, value = struct.unpack_from("<HI", blob, data + 6 * index)
                            if code & 0x3FFF == 0x0104:
                                picture = value
                if anchor is not None and picture:
                    found.append((anchor, store[picture - 1] if picture <= len(store) else None))
            elif container:
                walk(begin, finish)

    walk(0, len(blob))
    return found


def xlsx_pictures(path: str, sheet: str) -> list[tuple[tuple[int, int, int, int], bytes | None]]:
    from openpyxl import load_workbook

    from documents.excel.visual import sheet_rich_cells

    workbook = load_workbook(path)
    try:
        found = _worksheet_pictures(workbook[sheet])
    finally:
        workbook.close()
    for cell in sheet_rich_cells(path, sheet):
        if cell.area is None:
            raise ValueError("Unlocated in-cell image")
        # openpyxl exposes no pixels for rich values. File order does not identify their media.
        found.append((cell.area, None))
    return found


def _worksheet_pictures(sheet):
    found = []
    for image in getattr(sheet, "_images", []):
        start = image.anchor._from
        end = getattr(image.anchor, "to", None) or start
        try:
            data = image._data()
        except Exception:
            data = None
        found.append(((start.row + 1, start.col + 1, end.row + 1, end.col + 1), data))
    return found
