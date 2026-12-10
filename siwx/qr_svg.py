"""纯 Python 标准库 QR Code（ISO/IEC 18004）SVG 生成器（零三方依赖）。

用于在本地离线将微信 iLink 登录链接渲染为高清矢量二维码，
绝不把登录 URL 发送给任何外部第三方在线二维码服务。
支持 Byte Mode (UTF-8)、ECC Level M、Version 1 ~ 12（最大承载 287 字节）。
"""
from __future__ import annotations

# GF(256) 乘法与指数表（本原多项式 x^8 + x^4 + x^3 + x^2 + 1 = 0x11D）
_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]

# Version 1..12 ECC-M 表：(total_codewords, ec_per_block, g1_blocks, g1_data_cw, g2_blocks, g2_data_cw)
_ECC_M_TABLE: dict[int, tuple[int, int, int, int, int, int]] = {
    1:  (26,  10, 1, 16, 0, 0),
    2:  (44,  16, 1, 28, 0, 0),
    3:  (70,  26, 1, 44, 0, 0),
    4:  (100, 18, 2, 32, 0, 0),
    5:  (134, 24, 2, 43, 0, 0),
    6:  (172, 16, 4, 27, 0, 0),
    7:  (196, 18, 4, 31, 0, 0),
    8:  (242, 22, 2, 38, 2, 39),
    9:  (292, 22, 3, 36, 2, 37),
    10: (346, 26, 4, 43, 1, 44),
    11: (404, 30, 1, 50, 4, 51),
    12: (466, 22, 6, 36, 2, 37),
}

# Version 2..12 对齐图形中心坐标
_ALIGN_POS: dict[int, tuple[int, ...]] = {
    1: (),
    2: (6, 18),
    3: (6, 22),
    4: (6, 26),
    5: (6, 30),
    6: (6, 34),
    7: (6, 22, 38),
    8: (6, 24, 42),
    9: (6, 26, 46),
    10: (6, 28, 50),
    11: (6, 30, 54),
    12: (6, 32, 58),
}

# ECC-M (format bits 00) 对应 8 种掩码的 15 位 BCH 格式信息（已异或 0x5412）
_FORMAT_BITS_M = (
    0x5412, 0x5125, 0x5E7C, 0x5B4B, 0x45F9, 0x40CE, 0x4F97, 0x4AA0,
)

# Version 7..12 的 18 位版本信息
_VERSION_BITS = {
    7: 0x07C94,
    8: 0x085BC,
    9: 0x09A99,
    10: 0x0A4D3,
    11: 0x0BBF6,
    12: 0x0C762,
}


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _EXP[_LOG[a] + _LOG[b]]


def _rs_gen_poly(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        root = _EXP[i]
        nxt = [0] * (len(poly) + 1)
        for j, c in enumerate(poly):
            nxt[j] ^= c
            nxt[j + 1] ^= _gf_mul(c, root)
        poly = nxt
    return poly


def _rs_encode(data: list[int], ec_len: int) -> list[int]:
    gen = _rs_gen_poly(ec_len)
    rem = list(data) + [0] * ec_len
    for i in range(len(data)):
        coef = rem[i]
        if coef != 0:
            for j in range(1, len(gen)):
                rem[i + j] ^= _gf_mul(gen[j], coef)
    return rem[len(data):]


def _pick_version(byte_len: int) -> int:
    for ver in range(1, 13):
        _, _, g1b, g1d, g2b, g2d = _ECC_M_TABLE[ver]
        cap_cw = g1b * g1d + g2b * g2d
        # Byte mode: 4-bit mode + (8 or 16)-bit length + 8*byte_len
        hdr_bits = 4 + (8 if ver <= 9 else 16)
        if hdr_bits + byte_len * 8 <= cap_cw * 8:
            return ver
    raise ValueError(f"二维码内容过长（{byte_len} 字节），超出支持上限")


def _encode_codewords(payload: bytes, ver: int) -> list[int]:
    _, ec_len, g1b, g1d, g2b, g2d = _ECC_M_TABLE[ver]
    cap_cw = g1b * g1d + g2b * g2d

    bits: list[int] = []

    def _put(val: int, width: int) -> None:
        for s in range(width - 1, -1, -1):
            bits.append((val >> s) & 1)

    _put(0b0100, 4)  # Byte mode
    _put(len(payload), 8 if ver <= 9 else 16)
    for b in payload:
        _put(b, 8)

    # Terminator & byte alignment
    term = min(4, cap_cw * 8 - len(bits))
    _put(0, term)
    while len(bits) % 8 != 0:
        bits.append(0)

    data_cw = [
        int("".join(str(b) for b in bits[i:i + 8]), 2)
        for i in range(0, len(bits), 8)
    ]
    pad_bytes = (0xEC, 0x11)
    pidx = 0
    while len(data_cw) < cap_cw:
        data_cw.append(pad_bytes[pidx & 1])
        pidx += 1

    # 分块并计算 Reed-Solomon 纠错码字
    data_blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    pos = 0
    for _ in range(g1b):
        blk = data_cw[pos:pos + g1d]
        pos += g1d
        data_blocks.append(blk)
        ec_blocks.append(_rs_encode(blk, ec_len))
    for _ in range(g2b):
        blk = data_cw[pos:pos + g2d]
        pos += g2d
        data_blocks.append(blk)
        ec_blocks.append(_rs_encode(blk, ec_len))

    # 交织输出最终码字流
    out: list[int] = []
    max_d = max(len(b) for b in data_blocks)
    for i in range(max_d):
        for blk in data_blocks:
            if i < len(blk):
                out.append(blk[i])
    for i in range(ec_len):
        for blk in ec_blocks:
            out.append(blk[i])
    return out


def _build_matrix(text: str) -> list[list[int]]:
    if not text:
        raise ValueError("二维码内容不能为空")
    payload = text.encode("utf-8")
    ver = _pick_version(len(payload))
    size = ver * 4 + 17
    mat = [[-1] * size for _ in range(size)]
    func = [[False] * size for _ in range(size)]

    def _set(r: int, c: int, val: int, is_func: bool = True) -> None:
        if 0 <= r < size and 0 <= c < size:
            mat[r][c] = val
            if is_func:
                func[r][c] = True

    # 1. 三个定位寻像图形 + 白色分隔边
    for r0, c0 in ((0, 0), (0, size - 7), (size - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = r0 + dr, c0 + dc
                if not (0 <= r < size and 0 <= c < size):
                    continue
                if 0 <= dr <= 6 and 0 <= dc <= 6:
                    dark = (
                        dr in (0, 6)
                        or dc in (0, 6)
                        or (2 <= dr <= 4 and 2 <= dc <= 4)
                    )
                    _set(r, c, 1 if dark else 0)
                else:
                    _set(r, c, 0)

    # 2. 定时图形
    for i in range(8, size - 8):
        bit = 1 if (i % 2 == 0) else 0
        if not func[6][i]:
            _set(6, i, bit)
        if not func[i][6]:
            _set(i, 6, bit)

    # 3. 对齐图形
    apos = _ALIGN_POS[ver]
    for r0 in apos:
        for c0 in apos:
            if func[r0][c0]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    dark = max(abs(dr), abs(dc)) != 1
                    _set(r0 + dr, c0 + dc, 1 if dark else 0)

    # 4. 暗模块与格式信息占位
    _set(size - 8, 8, 1)
    for i in range(9):
        if i != 6:
            _set(8, i, 0)
            _set(i, 8, 0)
    for i in range(8):
        _set(8, size - 1 - i, 0)
        _set(size - 1 - i, 8, 0)

    # 5. Version >= 7 的版本信息
    if ver in _VERSION_BITS:
        vb = _VERSION_BITS[ver]
        for i in range(18):
            bit = (vb >> i) & 1
            r = i // 3
            c = size - 11 + (i % 3)
            _set(r, c, bit)
            _set(c, r, bit)

    # 6. 蛇形填充数据与纠错位
    codewords = _encode_codewords(payload, ver)
    bit_stream: list[int] = []
    for cw in codewords:
        for s in range(7, -1, -1):
            bit_stream.append((cw >> s) & 1)

    bidx = 0
    col = size - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not func[r][c]:
                    mat[r][c] = bit_stream[bidx] if bidx < len(bit_stream) else 0
                    bidx += 1
        upward = not upward
        col -= 2

    # 7. 评估 8 种掩码，选取惩罚分最低者
    mask_fns = (
        lambda r, c: (r + c) % 2 == 0,
        lambda r, c: r % 2 == 0,
        lambda r, c: c % 3 == 0,
        lambda r, c: (r + c) % 3 == 0,
        lambda r, c: (r // 2 + c // 3) % 2 == 0,
        lambda r, c: ((r * c) % 2) + ((r * c) % 3) == 0,
        lambda r, c: (((r * c) % 2) + ((r * c) % 3)) % 2 == 0,
        lambda r, c: (((r + c) % 2) + ((r * c) % 3)) % 2 == 0,
    )

    def _apply_format(m: list[list[int]], mask_id: int) -> None:
        fb = _FORMAT_BITS_M[mask_id]
        # 左上角
        coords1 = [
            (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
            (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
        ]
        # 右上 + 左下
        coords2 = [
            (size - 1, 8), (size - 2, 8), (size - 3, 8), (size - 4, 8),
            (size - 5, 8), (size - 6, 8), (size - 7, 8),
            (8, size - 8), (8, size - 7), (8, size - 6), (8, size - 5),
            (8, size - 4), (8, size - 3), (8, size - 2), (8, size - 1),
        ]
        for i in range(15):
            bit = (fb >> (14 - i)) & 1
            r1, c1 = coords1[i]
            r2, c2 = coords2[i]
            m[r1][c1] = bit
            m[r2][c2] = bit

    def _penalty(m: list[list[int]]) -> int:
        pen = 0
        # 行/列连续同色
        for r in range(size):
            run_c = m[r][0]
            run_l = 1
            for c in range(1, size):
                if m[r][c] == run_c:
                    run_l += 1
                else:
                    if run_l >= 5:
                        pen += 3 + (run_l - 5)
                    run_c = m[r][c]
                    run_l = 1
            if run_l >= 5:
                pen += 3 + (run_l - 5)
        for c in range(size):
            run_c = m[0][c]
            run_l = 1
            for r in range(1, size):
                if m[r][c] == run_c:
                    run_l += 1
                else:
                    if run_l >= 5:
                        pen += 3 + (run_l - 5)
                    run_c = m[r][c]
                    run_l = 1
            if run_l >= 5:
                pen += 3 + (run_l - 5)
        # 2x2 同色块
        for r in range(size - 1):
            for c in range(size - 1):
                v = m[r][c]
                if v == m[r][c + 1] == m[r + 1][c] == m[r + 1][c + 1]:
                    pen += 3
        # 暗模块占比平衡
        dark = sum(sum(row) for row in m)
        ratio = abs(dark * 100 // (size * size) - 50) // 5
        pen += ratio * 10
        return pen

    best_mat = None
    best_pen = 10**9
    for mid, mfn in enumerate(mask_fns):
        cand = [row[:] for row in mat]
        for r in range(size):
            for c in range(size):
                if not func[r][c] and mfn(r, c):
                    cand[r][c] ^= 1
        _apply_format(cand, mid)
        p = _penalty(cand)
        if p < best_pen:
            best_pen = p
            best_mat = cand

    assert best_mat is not None
    return best_mat


def render_qr_svg(text: str, pixel_size: int = 220, border: int = 4) -> str:
    """将任意 UTF-8 文本编码为可直接内联展示的 crisp SVG 二维码。"""
    mat = _build_matrix(text)
    n = len(mat)
    total = n + border * 2
    # 合并所有暗模块为单个 SVG <path>，体积极小、渲染最锐利
    cmds: list[str] = []
    for r, row in enumerate(mat):
        y = r + border
        c = 0
        while c < n:
            if row[c]:
                start = c
                while c < n and row[c]:
                    c += 1
                w = c - start
                cmds.append(f"M{start + border},{y}h{w}v1h-{w}z")
            else:
                c += 1
    path_d = "".join(cmds)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{pixel_size}" height="{pixel_size}" '
        f'viewBox="0 0 {total} {total}" shape-rendering="crispEdges" role="img" aria-label="微信扫码登录二维码">'
        f'<rect width="{total}" height="{total}" fill="#ffffff"/>'
        f'<path d="{path_d}" fill="#111814"/>'
        "</svg>"
    )
