"""Inspect paired-photo identifiers and declared Motion Photo resources, read-only."""

import io
import json
import os
import re
import struct
import xml.etree.ElementTree as ET
from pathlib import Path

CHECKS = {
    "heic_pair": "Apple MakerNote identifiers in JPEG and HEIC paired with MOV",
    "motion": "Android Motion Photo JPEG and declared MP4 resource",
}
MAX_METADATA = 8 * 1024 * 1024
MAX_VIDEO = 512 * 1024 * 1024
EXIF = b"Exif\0\0"
XMP = b"http://ns.adobe.com/xap/1.0/\0"
CAMERA = "http://ns.google.com/photos/1.0/camera/"
CONTAINER = "http://ns.google.com/photos/1.0/container/"
ITEM = CONTAINER + "item/"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def read(stream, size):
    require(0 <= size <= MAX_METADATA, "photo metadata exceeds size limit")
    data = stream.read(size)
    require(len(data) == size, "truncated photo data")
    return data


def number(stream, size):
    return int.from_bytes(read(stream, size), "big")


def boxes(stream, start, end):
    """Iterate one bounded level of ISO BMFF without reading media payloads."""
    count = 0
    while start < end:
        count += 1
        require(count <= 65536 and end - start >= 8, "invalid ISO BMFF box table")
        stream.seek(start)
        size, kind = struct.unpack(">I4s", read(stream, 8))
        if size == 1:
            size = number(stream, 8)
        elif size == 0:
            size = end - start
        require(stream.tell() <= start + size <= end, f"invalid {kind!r} box")
        yield kind, stream.tell(), start + size
        start += size


def jpeg_metadata(stream, prefix):
    stream.seek(2)
    while stream.tell() < MAX_METADATA:
        require(read(stream, 1) == b"\xff", "invalid JPEG segment")
        marker = number(stream, 1)
        while marker == 255 and stream.tell() < MAX_METADATA:
            marker = number(stream, 1)
        if marker in (0xDA, 0xD9):  # Start of Scan or End of Image
            return None
        if marker == 1 or 0xD0 <= marker <= 0xD7:
            continue
        payload = read(stream, number(stream, 2) - 2)
        if marker == 0xE1 and payload.startswith(prefix):
            return payload[len(prefix):]
    raise ValueError("oversized JPEG metadata")


def heif_item(meta, prefix):
    """Identify Exif or RDF/XML associated with the primary image, using item IDs."""
    source = io.BytesIO(meta)
    entries = {kind: meta[a:b] for kind, a, b in boxes(source, 4, len(meta))}
    if not all(k in entries for k in (b"iinf", b"iloc", b"pitm")):
        return None
    pitm = entries[b"pitm"]
    primary = int.from_bytes(pitm[4:6 if pitm[:1] == b"\0" else 8], "big")
    refs = entries.get(b"iref", b"")
    linked = {}
    ref_size = 2 if refs[:1] == b"\0" else 4
    for kind, a, b in boxes(io.BytesIO(refs), 4, len(refs)):
        if kind == b"cdsc":
            link = io.BytesIO(refs[a:b])
            item_id, count = number(link, ref_size), number(link, 2)
            linked[item_id] = {number(link, ref_size) for _ in range(count)}

    info = entries[b"iinf"]
    for kind, a, b in boxes(io.BytesIO(info), 6 if info[:1] == b"\0" else 8, len(info)):
        if kind != b"infe" or info[a:a + 1] not in (b"\x02", b"\x03"):
            continue
        pos = a + (6 if info[a] == 2 else 8)
        item_id = int.from_bytes(info[a + 4:pos], "big")
        if item_id in linked and primary not in linked[item_id]:
            continue
        item_type = info[pos + 2:pos + 6]
        if ((prefix == EXIF and item_type == b"Exif") or
                (prefix == XMP and item_type == b"mime" and b"application/rdf+xml" in info[pos + 6:b])):
            return item_id, entries[b"iloc"], entries.get(b"idat", b"")
    return None


def heif_metadata(stream, size, prefix):
    for kind, a, b in boxes(stream, 0, size):
        if kind == b"meta":
            found = heif_item(read(stream, b - a), prefix)
            if found:
                break
    else:
        return None

    target, table, local = found
    loc = io.BytesIO(table)
    version = number(loc, 4) >> 24
    require(version <= 2, "unsupported HEIF iloc version")
    fields = number(loc, 2)
    offset, length, base, index = (fields >> shift & 15 for shift in (12, 8, 4, 0))
    if version == 0:
        index = 0
    require(max(offset, length, base, index) <= 8, "invalid HEIF field width")
    width = 4 if version == 2 else 2
    items = number(loc, width)
    require(items <= 65536, "excessive HEIF item count")
    for _ in range(items):
        item_id = number(loc, width)
        method = number(loc, 2) & 15 if version else 0
        reference, origin, count = number(loc, 2), number(loc, base), number(loc, 2)
        if item_id != target:
            read(loc, (index + offset + length) * count)
            continue
        require(not reference and method in (0, 1) and 0 < count <= 256, "invalid HEIF extents")
        src, limit = (io.BytesIO(local), len(local)) if method else (stream, size)
        data = bytearray()
        for _ in range(count):
            read(loc, index)
            start, n = origin + number(loc, offset), number(loc, length)
            require(0 < n <= MAX_METADATA - len(data) and start + n <= limit, "invalid HEIF metadata range")
            src.seek(start)
            data.extend(read(src, n))
        if prefix == EXIF:
            # Offset to TIFF header is relative to the end of this four-byte field.
            start = 4 + int.from_bytes(data[:4], "big")
            require(start < len(data), "invalid HEIF Exif offset")
            return bytes(data[start:])
        return bytes(data)
    raise ValueError("HEIF metadata item has no location")


def metadata(stream, prefix):
    head = stream.read(12)
    if head.startswith(b"\xff\xd8"):
        return jpeg_metadata(stream, prefix)
    if head[4:8] == b"ftyp":
        return heif_metadata(stream, os.fstat(stream.fileno()).st_size, prefix)
    return None


def tiff_tag(blob, order, directory, tag):
    """Read one TIFF IFD field. All offsets are relative to the given blob."""
    require(order in (b"II", b"MM"), "invalid TIFF byte order")
    endian = "little" if order == b"II" else "big"
    count = int.from_bytes(blob[directory:directory + 2], endian)
    pos = directory + 2
    require(pos + count * 12 <= len(blob), "truncated TIFF directory")
    for i in range(pos, pos + count * 12, 12):
        if int.from_bytes(blob[i:i + 2], endian) != tag:
            continue
        field_type = int.from_bytes(blob[i + 2:i + 4], endian)
        n = int.from_bytes(blob[i + 4:i + 8], endian)
        value = int.from_bytes(blob[i + 8:i + 12], endian)
        if tag == 0x8769:
            require(field_type == 4 and n == 1, "invalid Exif directory pointer")
            return value
        require(field_type in (2, 7), "unexpected Exif field type")
        start = value if n > 4 else i + 8
        require(start + n <= len(blob), "truncated Exif value")
        return blob[start:start + n]
    return None


def identifier(path: Path) -> str | None:
    """Read the Apple content identifier, never a lookalike in ImageDescription."""
    with path.open("rb") as src:
        tiff = metadata(src, EXIF)
    if tiff is None:
        return None
    require(tiff[:4] in (b"MM\0*", b"II*\0") and len(tiff) >= 8, "invalid Exif TIFF header")
    order = tiff[:2]
    first = int.from_bytes(tiff[4:8], "little" if order == b"II" else "big")
    directory = tiff_tag(tiff, order, first, 0x8769)
    maker = tiff_tag(tiff, order, directory, 0x927C) if directory else None
    if not maker or not maker.startswith(b"Apple iOS\0"):
        return None
    # The Apple MakerNote is a separate IFD with its own byte order and offset base.
    value = tiff_tag(maker, maker[12:14], 14, 0x0011)
    if value is None:
        return None
    name = value.rstrip(b"\0").decode("ascii")
    require(0 < len(name) <= 128 and name.isprintable(), "invalid Apple content identifier")
    return name


def video_length(packet):
    """Prefer the current container directory over the legacy EOF-relative offset."""
    if b"MotionPhoto" not in packet and b"MicroVideo" not in packet:
        return None
    text = packet.rstrip(b"\0").decode("utf-8")
    require("<!DOCTYPE" not in text and "<!ENTITY" not in text, "unsupported XMP declarations")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as error:
        raise ValueError("invalid Motion Photo XMP") from error

    def camera(key):
        tag = f"{{{CAMERA}}}{key}"
        values = {node.get(tag) for node in root.iter() if tag in node.attrib}
        values.update((node.text or "").strip() for node in root.iter(tag))
        require(len(values) <= 1, "ambiguous Motion Photo XMP")
        return next(iter(values), None)

    enabled = camera("MotionPhoto")
    if enabled not in (None, "1"):
        return None
    items = [item for directory in root.iter(f"{{{CONTAINER}}}Directory")
             for item in directory.iter(f"{{{CONTAINER}}}Item")]
    motion_items = [item for item in items if item.get(f"{{{ITEM}}}Semantic") == "MotionPhoto"]
    if motion_items:
        item = motion_items[0]
        require(len(motion_items) == 1 and item is items[-1] and
                items[0].get(f"{{{ITEM}}}Semantic") == "Primary" and
                item.get(f"{{{ITEM}}}Mime") in ("video/mp4", "video/quicktime"),
                "invalid Motion Photo video item")
        value = item.get(f"{{{ITEM}}}Length")
    else:
        if not enabled and camera("MicroVideo") not in (None, "1"):
            return None
        value = camera("MicroVideoOffset")
        if value is None and not enabled and camera("MicroVideo") != "1":
            return None
    require(value and re.fullmatch(r"[0-9]{1,10}", value) and 0 < int(value) <= MAX_VIDEO,
            "invalid Motion Photo video length")
    return int(value)


def motion(path: Path, destination: Path) -> bool:
    """Copy one declared MP4/MOV to a new file. Never guess by scanning for ftyp."""
    with path.open("rb") as src:
        packet = metadata(src, XMP)
        length = video_length(packet) if packet is not None else None
        if length is None:
            return False
        meta_end = src.tell()
        end = os.fstat(src.fileno()).st_size
        start = end - length
        require(start > 0, "Motion Photo offset outside input")
        src.seek(0)
        if read(src, 2) == b"\xff\xd8":
            require(start > meta_end, "Motion Photo overlaps JPEG metadata")
        else:
            require(any(kind == b"mpvd" and a == start and b == end
                        for kind, a, b in boxes(src, 0, end)), "missing Motion Photo mpvd box")
        seen = set()
        for kind, a, b in boxes(src, start, end):
            require(seen or (kind == b"ftyp" and b - a >= 8), "missing video ftyp")
            if kind in (b"ftyp", b"moov", b"mdat"):
                seen.add(kind)
        require({b"moov", b"mdat"} <= seen, "missing video metadata or media")
        src.seek(start)
        with destination.open("xb") as dst:
            while length:
                block = read(src, min(length, 1024 * 1024))
                dst.write(block)
                length -= len(block)
        return True


def paired_heic(heic, tiff):
    """Extend the suite's single-image HEIC with an Exif item describing item 1."""
    def box(tag, body):
        return struct.pack(">I4s", 8 + len(body), tag) + body

    def unpack(data, start=0):
        return {kind: data[a:b] for kind, a, b in boxes(io.BytesIO(data), start, len(data))}

    top = unpack(heic)
    children = unpack(top[b"meta"], 4)
    ftyp = box(b"ftyp", top[b"ftyp"])
    image, exif = top[b"mdat"], bytes(4) + tiff
    info = children[b"iinf"]
    extra = box(b"infe", struct.pack(">IHH", 2 << 24, 2, 0) + b"Exif\0")
    iinf = box(b"iinf", bytes(4) + b"\0\x02" + info[6:] + extra)
    iref = box(b"iref", bytes(4) + box(b"cdsc", struct.pack(">HHH", 2, 1, 1)))

    def meta(offset):
        table = struct.pack(">HH", 0x4400, 2)
        table += struct.pack(">HHHII", 1, 0, 1, offset, len(image))
        table += struct.pack(">HHHII", 2, 0, 1, offset + len(image), len(exif))
        return box(b"meta", bytes(4) + box(b"hdlr", children[b"hdlr"]) +
                   box(b"pitm", children[b"pitm"]) + box(b"iloc", bytes(4) + table) +
                   iinf + iref + box(b"iprp", children[b"iprp"]))

    return ftyp + meta(len(ftyp) + len(meta(0)) + 8) + box(b"mdat", image + exif)


def motion_jpeg(jpeg, video):
    packet = XMP + f"""<x:xmpmeta xmlns:x="adobe:ns:meta/">
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
<rdf:Description xmlns:Camera="{CAMERA}" xmlns:Container="{CONTAINER}" xmlns:Item="{ITEM}"
 Camera:MotionPhoto="1" Camera:MotionPhotoVersion="1">
<Container:Directory><rdf:Seq>
<rdf:li rdf:parseType="Resource"><Container:Item Item:Semantic="Primary" Item:Mime="image/jpeg"/></rdf:li>
<rdf:li rdf:parseType="Resource"><Container:Item Item:Semantic="MotionPhoto" Item:Mime="video/mp4"
 Item:Length="{len(video)}"/></rdf:li>
</rdf:Seq></Container:Directory>
</rdf:Description></rdf:RDF></x:xmpmeta>""".encode("ascii")
    return jpeg[:2] + b"\xff\xe1" + struct.pack(">H", len(packet) + 2) + packet + jpeg[2:] + video


def media(suite):
    with suite.check("heic_pair"):
        jpeg = suite.work / "pair.jpg"
        heic = suite.work / "pair.heic"
        with jpeg.open("rb") as src:
            tiff = metadata(src, EXIF)
        heic.write_bytes(paired_heic((suite.work / "one.heic").read_bytes(), tiff))
        tags = suite.probe("pair.mov", "hevc", "aac")
        key = tags.get("com.apple.quicktime.content.identifier")
        require(key and identifier(jpeg) == key == identifier(heic), "Apple pair identifier mismatch")
        suite.probe("pair.heic", "hevc")
        info = json.loads(suite.run("ffprobe", "-show_frames", "-of", "json", "pair.heic"))
        require(info["frames"][0].get("tags", {}).get("ImageDescription") == key,
                "FFprobe failed to expose the linked HEIC Exif item")

    with suite.check("motion"):
        still, extracted = suite.work / "sampleMP.jpg", suite.work / "extracted.mp4"
        video = (suite.work / "source.mp4").read_bytes()
        still.write_bytes(motion_jpeg((suite.work / "still.jpg").read_bytes(), video))
        require(motion(still, extracted) and extracted.read_bytes() == video, "video extraction failed")
        suite.probe(still.name, "mjpeg")
        suite.probe(extracted.name, "h264", "aac")
