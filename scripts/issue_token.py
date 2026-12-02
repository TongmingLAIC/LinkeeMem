"""签发云端鉴权用的 RS256 令牌，或生成一对密钥。"""
from __future__ import annotations

import argparse
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cryptography.hazmat.primitives import serialization

from linkeemem.auth import generate_keypair, sign_rs256


def main() -> None:
    parser = argparse.ArgumentParser(description="签发 LinkeeMem JWT，或生成 RSA 密钥")
    parser.add_argument("--generate", help="把 private.pem 和 public.pem 写到这个目录")
    parser.add_argument("--private-key", help="PKCS8 PEM 私钥")
    parser.add_argument("--workspace", help="团队，对应 profile")
    parser.add_argument("--person", help="人员")
    parser.add_argument("--role", default="member", choices=["member", "admin", "team_bot", "ingestor"])
    parser.add_argument("--client", default="", help="接入端名字，默认与人员相同")
    parser.add_argument("--device-id", default="", help="绑定的设备 ID（可选）")
    parser.add_argument("--device-type", default="", help="设备类型：phone/watch/pc/tablet/speaker/car/server")
    parser.add_argument("--device-name", default="", help="设备可读名称（可选）")
    parser.add_argument("--device-platform", default="", help="设备平台，如 hyperos/ios/android/windows（可选）")
    parser.add_argument("--device-layer", default="member", choices=["member", "team"], help="设备可见层：member 或 team")
    parser.add_argument("--ttl", type=int, default=3600)
    parser.add_argument("--scope", action="append", help="可重复。不传则按角色使用默认工具范围")
    args = parser.parse_args()
    if args.generate:
        directory = Path(args.generate)
        directory.mkdir(parents=True, exist_ok=True)
        _private, private_pem, public_pem = generate_keypair()
        private_path = directory / "private.pem"
        public_path = directory / "public.pem"
        private_path.write_text(private_pem, encoding="ascii")
        public_path.write_text(public_pem, encoding="ascii")
        print(public_path)
        return
    if not args.private_key or not args.workspace or not args.person:
        parser.error("签发令牌需要 --private-key、--workspace 和 --person")
    if args.ttl < 60:
        parser.error("--ttl 至少 60 秒")
    private_key = serialization.load_pem_private_key(Path(args.private_key).read_bytes(), password=None)
    now = int(time.time())
    claims = {
        "sub": args.person,
        "ws": args.workspace,
        "role": args.role,
        "client": args.client or args.person,
        "jti": uuid.uuid4().hex,
        "iat": now,
        "exp": now + args.ttl,
    }
    if args.scope:
        claims["scopes"] = args.scope
    if any((args.device_id, args.device_type, args.device_name, args.device_platform)):
        from linkeemem.device import normalize_device_type

        device_claim: dict[str, str] = {"layer": args.device_layer}
        if args.device_id:
            device_claim["id"] = args.device_id.strip()[:80]
        if args.device_type:
            device_claim["type"] = normalize_device_type(args.device_type)
        if args.device_name:
            device_claim["name"] = args.device_name.strip()[:80]
        if args.device_platform:
            device_claim["platform"] = args.device_platform.strip()[:40]
        claims["device"] = device_claim
    print(sign_rs256(private_key, claims))


if __name__ == "__main__":
    main()
