import base64
import hashlib
import json
import re
import sys
import time
import zipfile
from functools import lru_cache
from pathlib import Path

from Crypto.Cipher import DES
from Crypto.Util.Padding import unpad

@lru_cache(maxsize=1)
def _decoder_config():
    path = Path(__file__).with_name("secrets.local.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        key = bytes.fromhex(data["key_hex"])
        iv = bytes.fromhex(data["iv_hex"])
        zip_prefix = data["zip_prefix"]
        if len(key) != DES.block_size or len(iv) != DES.block_size or not isinstance(zip_prefix, str):
            raise ValueError("Invalid decoder configuration")
    except (OSError, KeyError, TypeError, ValueError):
        raise RuntimeError(f"Provide key_hex, iv_hex and zip_prefix in {path}") from None
    return key, iv, zip_prefix


def zip_password(zip_name):
    """zip密码 = md5('hxzq888'+日期)前8位;日期取zip文件名前8位数字,取不到用今天"""
    m = re.match(r'(\d{8})', Path(zip_name).stem)
    date = m.group(1) if m else time.strftime('%Y%m%d')
    return hashlib.md5((_decoder_config()[2] + date).encode()).hexdigest()[:8]


def decrypt_line(base64_ciphertext: str) -> str:
    key, iv, _ = _decoder_config()
    try:
        cipher_data = base64.b64decode(base64_ciphertext)
        cipher = DES.new(key, DES.MODE_CBC, iv)
        decrypted_data = unpad(cipher.decrypt(cipher_data), DES.block_size)
        return decrypted_data.decode('utf-8')
    except Exception:
        # 解密失败返回原生字符串
        return base64_ciphertext


def read_lines(input_path: str):
    """输入是zip则自动解压(密码按文件名日期算);是日志文件则直接读"""
    if input_path.lower().endswith('.zip'):
        lines = []
        with zipfile.ZipFile(input_path) as z:
            pwd = zip_password(input_path).encode()
            for name in z.namelist():
                if name.endswith('/'):
                    continue
                lines += z.read(name, pwd=pwd).decode('utf-8').splitlines()
        return lines
    return Path(input_path).read_text(encoding='utf-8').splitlines()


def restore_log_file(input_path: str, output_path: str):
    lines = read_lines(input_path)
    with open(output_path, 'w', encoding='utf-8') as f_out:
        for line in lines:
            line = line.strip()
            if not line:
                continue
            f_out.write(decrypt_line(line) + '\n')


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print("Usage: python applog_restore.py <input(zip或日志文件)> <output_log_file>")
        sys.exit(1)
    restore_log_file(sys.argv[1], sys.argv[2])
    print(f"日志还原完成，输出文件: {sys.argv[2]}")
