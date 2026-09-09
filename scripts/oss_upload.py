#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OSS 本地文件上传 workflow
=========================

使用阿里云官方 oss2 SDK，通过 STS 临时凭证把本地文件 PutObject 上传到 OSS。
其签名 / 上传语义与仓库现有 .github/workflows/oss-speed-test.yml 中的
"OSS V1 PutObject" 完全一致，只是改为在本地执行、直接上传本地真实文件
（GitHub Actions runner 无法访问本机文件，故此 workflow 以本地脚本形式实现）。

用法：
    python3 scripts/oss_upload.py --file <本地文件路径> \
        [--credentials scripts/.oss_credentials.json] [--key <自定义objectKey>]

安全：
    - 凭证从独立的 JSON 文件读取，该文件已被 .gitignore 排除，绝不入库；
    - 脚本日志只打印 bucket / endpoint / key，绝不打印 AK/SK/SecurityToken。
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone

try:
    import oss2
except ImportError:  # pragma: no cover
    print("::error:: 未安装 oss2 SDK，请先执行: pip3 install oss2", file=sys.stderr)
    sys.exit(2)


# 允许上传的扩展名 -> Content-Type 映射
CONTENT_TYPE_MAP = {
    ".mov": "video/quicktime",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".m4v": "video/x-m4v",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
    ".rmvb": "application/vnd.rn-realmedia-vbr",
    ".flv": "video/x-flv",
    ".f4v": "video/x-f4v",
    ".wmv": "video/x-ms-wmv",
    ".mpg": "video/mpeg",
    ".mpeg": "video/mpeg",
    ".3gp": "video/3gpp",
    ".3g2": "video/3gpp2",
}


def parse_expiration(exp_str):
    """解析形如 2026-09-09T02:24:03Z 的 UTC 过期时间。"""
    if not exp_str:
        return None
    try:
        return datetime.strptime(exp_str, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def human_size(num_bytes):
    n = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.2f}{unit}"
        n /= 1024


def load_credentials(path):
    if not os.path.isfile(path):
        print(f"::error:: 凭证文件不存在: {path}", file=sys.stderr)
        sys.exit(2)
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def main():
    parser = argparse.ArgumentParser(description="上传本地文件到阿里云 OSS（STS 临时凭证）")
    parser.add_argument("--file", required=True, help="待上传的本地文件路径")
    parser.add_argument(
        "--credentials",
        default=os.path.join(os.path.dirname(os.path.abspath(__file__)), ".oss_credentials.json"),
        help="STS 凭证 JSON 文件路径（默认 scripts/.oss_credentials.json）",
    )
    parser.add_argument("--key", default=None, help="可选：自定义 object key（默认 uploadPrefix + 文件名）")
    parser.add_argument("--content-type", default=None, help="可选：显式指定 Content-Type")
    args = parser.parse_args()

    # ---------- 1. 校验本地文件 ----------
    file_path = os.path.abspath(args.file)
    if not os.path.isfile(file_path):
        print(f"::error:: 待上传文件不存在: {file_path}", file=sys.stderr)
        sys.exit(2)
    file_size = os.path.getsize(file_path)

    # ---------- 2. 读取凭证 ----------
    creds = load_credentials(args.credentials)
    try:
        bucket_name = creds["bucket"]
        endpoint = creds["endpoint"]
        sts = creds["stsToken"]
        ak = sts["accessKeyId"]
        sk = sts["accessKeySecret"]
        token = sts["securityToken"]
    except KeyError as e:
        print(f"::error:: 凭证 JSON 缺少必要字段: {e}", file=sys.stderr)
        sys.exit(2)

    upload_prefix = creds.get("uploadPrefix", "")
    public_base = creds.get("url", "")
    allowed_exts = [e.lower() for e in creds.get("allowedExtensions", [])]
    expiration = sts.get("expiration")

    filename = os.path.basename(file_path)
    ext = os.path.splitext(filename)[1].lower().lstrip(".")

    # ---------- 3. 扩展名白名单校验 ----------
    if allowed_exts and ext not in allowed_exts:
        print(f"::error:: 扩展名 .{ext} 不在允许列表内: {allowed_exts}", file=sys.stderr)
        sys.exit(2)

    # ---------- 4. STS 时效自检 ----------
    exp_dt = parse_expiration(expiration)
    now_dt = datetime.now(timezone.utc)
    if exp_dt:
        remain = (exp_dt - now_dt).total_seconds()
        if remain <= 0:
            print(
                "::error:: STS 凭证已过期（expiration=%s，当前 UTC=%s）。请提供新的凭证。"
                % (expiration, now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")),
                file=sys.stderr,
            )
            sys.exit(3)
        print(f"[i] STS 剩余有效期约 {int(remain // 60)} 分 {int(remain % 60)} 秒（到期 {expiration}）")

    # ---------- 5. 计算 object key ----------
    if args.key:
        object_key = args.key.lstrip("/")
    else:
        prefix = upload_prefix if (upload_prefix == "" or upload_prefix.endswith("/")) else upload_prefix + "/"
        object_key = prefix + filename

    # ---------- 6. Content-Type ----------
    content_type = args.content_type or CONTENT_TYPE_MAP.get("." + ext, "application/octet-stream")

    print(f"[i] 目标 bucket : {bucket_name}")
    print(f"[i] endpoint    : {endpoint}")
    print(f"[i] object key  : {object_key}")
    print(f"[i] 本地文件    : {file_path} ({human_size(file_size)})")
    print(f"[i] Content-Type: {content_type}")

    # ---------- 7. 构造 oss2 客户端 ----------
    auth = oss2.StsAuth(ak, sk, token)
    bucket = oss2.Bucket(auth, endpoint, bucket_name)
    headers = {"Content-Type": content_type}

    # ---------- 8. 进度回调 ----------
    last_print = [0.0]

    def progress(consumed, total):
        now = time.time()
        if now - last_print[0] >= 1.0 or consumed == total:
            pct = (consumed * 100 // total) if total else 0
            print(f"    上传进度: {human_size(consumed)} / {human_size(total)} ({pct}%)", flush=True)
            last_print[0] = now

    # ---------- 9. 执行上传（单次 PutObject，与仓库现有 workflow 一致） ----------
    # 说明：上传类 STS 授权策略通常只放开 oss:PutObject，不含分片相关动作
    # （InitiateMultipartUpload / UploadPart / ListParts / CompleteMultipartUpload）。
    # 因此这里使用单次 PutObject（OSS 单次上传最大支持 5GB，94MB 文件完全适用），
    # 与 .github/workflows/oss-speed-test.yml 中的 PutObject 语义保持一致。
    print("[>] 开始上传 ...")
    t0 = time.time()
    try:
        with open(file_path, "rb") as f:
            bucket.put_object(object_key, f, headers=headers, progress_callback=progress)
    except oss2.exceptions.OssError as e:
        elapsed = time.time() - t0
        print(
            "::error:: 上传失败（耗时 %.1fs）: status=%s, code=%s, request_id=%s, message=%s"
            % (elapsed, e.status, e.code, e.request_id, e.message),
            file=sys.stderr,
        )
        if e.status == 403 or e.code in ("InvalidAccessKeyId", "SecurityTokenExpired", "InvalidToken"):
            print("::error:: 疑似 STS 凭证过期 / 失效，请提供新的凭证后重试。", file=sys.stderr)
        sys.exit(4)
    except Exception as e:  # noqa: BLE001
        print(f"::error:: 上传发生未预期异常: {e}", file=sys.stderr)
        sys.exit(4)
    elapsed = time.time() - t0
    speed = (file_size / elapsed / (1024 * 1024)) if elapsed > 0 else 0.0

    # ---------- 10. 远端校验（尽力而为） ----------
    # 注意：上传类 STS 凭证通常只授予 oss:PutObject，不含 oss:GetObject，
    # 因此 head_object 很可能返回 403，这属于预期，不代表上传失败。
    # PutObject 返回 2xx 即代表上传成功；如需读回校验可用公开 URL 另行验证。
    remote_size = None
    try:
        meta = bucket.head_object(object_key)
        remote_size = meta.content_length
    except oss2.exceptions.OssError as e:
        if e.status == 403:
            print("[i] head_object 返回 403（上传类 STS 无 GetObject 读权限，属预期）；"
                  "PutObject 已成功，可用公开 URL 验证。", file=sys.stderr)
        else:
            print(f"[!] head_object 校验失败（不影响上传结果）: {e}", file=sys.stderr)
    except Exception as e:  # noqa: BLE001
        print(f"[!] head_object 校验失败（不影响上传结果）: {e}", file=sys.stderr)

    # ---------- 11. 输出结果 ----------
    public_url = (public_base.rstrip("/") + "/" + filename) if public_base else ""
    print("")
    print("==================== 上传成功 ====================")
    print(f"耗时      : {elapsed:.1f}s")
    print(f"平均速度  : {speed:.2f} MB/s")
    print(f"object key: {object_key}")
    if remote_size is not None:
        flag = "一致" if remote_size == file_size else "不一致!"
        print(f"远端大小  : {human_size(remote_size)} (本地 {human_size(file_size)}) -> {flag}")
    if public_url:
        print(f"访问 URL  : {public_url}")
    print("==================================================")

    # ---------- 12. CI 友好：若运行于 GitHub Actions，写入 job summary ----------
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        try:
            with open(summary_path, "a", encoding="utf-8") as sf:
                sf.write("## OSS 上传结果（美国 runner）\n\n")
                sf.write("| 项目 | 值 |\n| --- | --- |\n")
                sf.write(f"| object key | `{object_key}` |\n")
                sf.write(f"| 文件大小 | {human_size(file_size)} |\n")
                sf.write(f"| 耗时 | {elapsed:.1f}s |\n")
                sf.write(f"| 平均速度 | {speed:.2f} MB/s |\n")
                if remote_size is not None:
                    sf.write(f"| 远端大小 | {human_size(remote_size)} |\n")
                if public_url:
                    sf.write(f"| 访问 URL | {public_url} |\n")
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    main()
