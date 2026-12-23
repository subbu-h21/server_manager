"""A QR code for a short text (up to 78 bytes: a web address), as an SVG picture."""

# version -> (data bytes, error correction bytes): level L, which is a single block in these
SIZES = {1: (19, 7), 2: (34, 10), 3: (55, 15), 4: (80, 20)}

EXP, LOG = [1] * 512, [0] * 256
for i in range(1, 512):
    EXP[i] = EXP[i - 1] << 1 ^ (0x11D if EXP[i - 1] & 0x80 else 0)
for i in range(255):
    LOG[EXP[i]] = i


def _correction(data: list[int], count: int) -> list[int]:
    generator = [1]
    for i in range(count):
        generator = [(generator[k] if k < len(generator) else 0)
                     ^ (EXP[LOG[generator[k - 1]] + i] if k and generator[k - 1] else 0)
                     for k in range(len(generator) + 1)]
    rest = data + [0] * count
    for i in range(len(data)):
        if rest[i]:
            for k in range(1, count + 1):
                if generator[k]:
                    rest[i + k] ^= EXP[LOG[rest[i]] + LOG[generator[k]]]
    return rest[len(data):]


MASKS = (lambda y, x: (y + x) % 2, lambda y, x: y % 2, lambda y, x: x % 3, lambda y, x: (y + x) % 3,
         lambda y, x: (y // 2 + x // 3) % 2, lambda y, x: y * x % 2 + y * x % 3,
         lambda y, x: (y * x % 2 + y * x % 3) % 2, lambda y, x: ((y + x) % 2 + y * x % 3) % 2)


def _hard_to_read(cells: list[list[bool]]) -> int:
    """The standard's score for what confuses a scanner: long runs, solid blocks, look-alikes of the corner squares, and
    much more dark than light."""
    size, score = len(cells), 0
    for lines in (cells, list(zip(*cells))):
        for line in lines:
            text = "".join("1" if cell else "0" for cell in line)
            score += sum(len(run) - 2 for run in text.replace("01", "0 1").replace("10", "1 0").split() if len(run) >= 5)
            score += 40 * sum(text.startswith(("10111010000", "00001011101"), i) for i in range(size - 10))
    score += 3 * sum(cells[y][x] == cells[y][x + 1] == cells[y + 1][x] == cells[y + 1][x + 1]
                     for y in range(size - 1) for x in range(size - 1))
    return score + 10 * int(abs(sum(map(sum, cells)) * 20 / size ** 2 - 10))


def matrix(text: str) -> list[list[bool]]:
    raw = text.encode()
    version = next((v for v, (room, _) in SIZES.items() if len(raw) + 2 <= room), None)
    if version is None:
        raise ValueError("too long for this QR code")
    room, correction = SIZES[version]
    bits = f"0100{len(raw):08b}" + "".join(f"{b:08b}" for b in raw) + "0000"
    data = [int(bits[i:i + 8].ljust(8, "0"), 2) for i in range(0, len(bits), 8)]
    data += [0xEC if i % 2 == 0 else 0x11 for i in range(room - len(data))]
    stream = "".join(f"{b:08b}" for b in data + _correction(data, correction)).ljust(8 * (room + correction) + 7, "0")

    return min((_drawn(version, stream, mask) for mask in range(8)), key=_hard_to_read)


def _drawn(version: int, stream: str, mask: int) -> list[list[bool]]:
    size = 17 + 4 * version
    cells: list[list[bool | None]] = [[None] * size for _ in range(size)]
    for top, left in ((0, 0), (0, size - 7), (size - 7, 0)):  # the three corner squares, with a white edge
        for y in range(-1, 8):
            for x in range(-1, 8):
                if 0 <= top + y < size and 0 <= left + x < size:
                    ring = max(abs(y - 3), abs(x - 3))
                    cells[top + y][left + x] = ring in (0, 1, 3)
    if version > 1:  # the small square
        for y in range(-2, 3):
            for x in range(-2, 3):
                cells[size - 7 + y][size - 7 + x] = max(abs(y), abs(x)) != 1
    for i in range(8, size - 8):
        cells[6][i] = cells[i][6] = i % 2 == 0
    # Which error correction level (L) and mask it has, twice
    kind = 0b01 << 3 | mask
    code = kind << 10
    for shift in range(4, -1, -1):
        if code >> (shift + 10) & 1:
            code ^= 0x537 << shift
    code = (kind << 10 | code) ^ 0x5412
    first = [(8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8), (7, 8), (5, 8), (4, 8), (3, 8), (2, 8),
             (1, 8), (0, 8)]
    second = [(size - 1 - i, 8) for i in range(7)] + [(8, size - 8 + i) for i in range(8)]
    for i in range(15):
        for y, x in (first[i], second[i]):
            cells[y][x] = bool(code >> (14 - i) & 1)
    cells[size - 8][8] = True

    fixed = [[cell is not None for cell in row] for row in cells]
    at, up = 0, True
    for right in [*range(size - 1, 6, -2), 5, 3, 1]:  # two columns at a time, up and down in turn
        for y in (range(size - 1, -1, -1) if up else range(size)):
            for x in (right, right - 1):
                if not fixed[y][x]:
                    cells[y][x] = (stream[at] == "1") != (MASKS[mask](y, x) == 0)
                    at += 1
        up = not up
    return cells


def svg(text: str) -> str:
    cells = matrix(text)
    side = len(cells) + 8  # with the white edge that scanners need
    dark = "".join(f"M{x + 4} {y + 4}h1v1h-1z" for y, row in enumerate(cells) for x, cell in enumerate(row) if cell)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {side} {side}" shape-rendering="crispEdges">'
            f'<path fill="#fff" d="M0 0h{side}v{side}H0z"/><path d="{dark}"/></svg>')
