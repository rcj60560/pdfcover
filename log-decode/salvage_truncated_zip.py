"""抢救截断zip:无中央目录时逐个本地文件头直读。
流式zip(数据描述符flag)+ZipCrypto加密:按已知密码逐字节解密→raw deflate解压到流尾。
用法: python salvage_truncated_zip.py 20261116.zip _raw1116
成功解出的文件落到输出目录,再走 applog_restore.py <文件> <输出> 解DES。"""
import struct
import sys
import zlib
from pathlib import Path

from applog_restore import zip_password

KEY0, KEY1, KEY2 = 0x12345678, 0x23456789, 0x34567890
CRC_TABLE = []
for i in range(256):
    c = i
    for _ in range(8):
        c = (c >> 1) ^ (0xEDB88320 & -(c & 1))
    CRC_TABLE.append(c)


class ZipCrypto:
    def __init__(self, password: bytes):
        self.k0, self.k1, self.k2 = KEY0, KEY1, KEY2
        for b in password:
            self._update(b)

    def _update(self, b: int):
        self.k0 = CRC_TABLE[(self.k0 ^ b) & 0xFF] ^ (self.k0 >> 8)
        self.k1 = (self.k1 + (self.k0 & 0xFF)) & 0xFFFFFFFF
        self.k1 = (self.k1 * 134775813 + 1) & 0xFFFFFFFF
        self.k2 = CRC_TABLE[(self.k2 ^ (self.k1 >> 24)) & 0xFF] ^ (self.k2 >> 8)

    def decrypt_byte(self, b: int) -> int:
        k = self.k2 | 2
        d = b ^ (((k * (k ^ 1)) >> 8) & 0xFF)
        self._update(b)
        return d


def decrypt_stream(cipher: ZipCrypto, data: bytes) -> bytes:
    return bytes(cipher.decrypt_byte(b) for b in data)


def salvage(zip_path: str, out_dir: str):
    data = Path(zip_path).read_bytes()
    pwd = zip_password(zip_path).encode()
    out = Path(out_dir)
    pos, recovered = 0, []
    while data[pos:pos + 4] == b'PK\x03\x04':
        (_, _, flags, method, _, _, crc, csize, usize, nlen, elen) = struct.unpack('<IHHHHHIIIHH', data[pos:pos + 30])
        name = data[pos + 30:pos + 30 + nlen].decode('utf-8', 'replace')
        start = pos + 30 + nlen + elen
        if not name.endswith('/'):
            print(f'[{len(recovered) + 1}] {name} flag={flags:04x} method={method} 本地大小={csize}')
            chunk_end = min(len(data), start + csize) if csize else len(data)
            payload = data[start:chunk_end]
            try:
                if flags & 0x1:  # 加密:前12字节ZipCrypto头
                    plain = decrypt_stream(ZipCrypto(pwd), payload)
                    payload = plain[12:]
                if method == 8:
                    dec = zlib.decompressobj(-15)
                    raw = dec.decompress(payload)
                    if not dec.eof:
                        raise ValueError(f' deflate流未完结(只解出{len(raw)}字节,条目被截断)')
                elif method == 0:
                    raw = payload
                else:
                    raise ValueError(f' 不支持的压缩法{method}')
                if flags & 0x8:  # 数据描述符:校验crc
                    got = 0
                    for b in raw:
                        got = CRC_TABLE[(got ^ b) & 0xFF] ^ (got >> 8)
                    if crc and got != crc:
                        raise ValueError(f' CRC不符(算{got:08x}期望{crc:08x})')
                target = out / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(raw)
                recovered.append(name)
                print(f'    -> 完整恢复 {len(raw)} 字节')
                # 流式条目解压到流尾后,跳过数据描述符(12或16字节)找下一个头
                if flags & 0x8:
                    consumed = len(payload) - len(dec.unused_data) if method == 8 else len(raw)
                    nxt = data.find(b'PK', start + consumed)
                    pos = nxt if nxt != -1 else len(data)
                    continue
                pos = start + csize
                continue
            except Exception as e:
                print(f'    -> 失败:{e}(后续条目无法定位,停止)')
                break
        pos = start + (csize if csize else 0)
    print(f'\n共恢复 {len(recovered)} 个文件到 {out_dir}/')
    return recovered


if __name__ == '__main__':
    salvage(sys.argv[1], sys.argv[2])
