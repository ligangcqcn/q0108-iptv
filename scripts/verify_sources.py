#!/usr/bin/env python3
"""直播源运维体检（三重门禁）· L2 工具

何时读：定期运维、用户反馈"某台看不了/放录像/4K死机"、准备重建 final.m3u 前。
用法：
  python scripts/verify_sources.py                    # 体检 sources/final.m3u，出报告
  python scripts/verify_sources.py --m3u xxx.m3u      # 体检指定文件
  python scripts/verify_sources.py --json out.json    # 结果 JSON 落盘（默认 .trae/workspace/）
  python scripts/verify_sources.py --workers 12       # 并发数（默认 12）

三重门禁（任一不过即判坏，不写入白名单）：
  1. 连通/码率：首分片 ≥1200kbps，IPv4，无 ENDLIST，无切片循环占位
  2. 视频轨：ffprobe -select_streams v:0 必须有 width×height（挡 /audio/ 纯音频假活）
  3. 录像/实时：双采样 ≥20s，EXT-X-MEDIA-SEQUENCE / 首TS URL / 首TS MD5 / PROGRAM-DATE-TIME 全同=录像

退出码：0 全部通过；2 存在坏源；1 启动失败（m3u 缺失/无频道/ffprobe 不可用）
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

# 项目规范：源验证一律 IPv4
_orig = socket.getaddrinfo
socket.getaddrinfo = lambda *a, **k: [r for r in _orig(*a, **k) if r[0] == socket.AF_INET]

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MIN_KBPS = 1200
BUDGET = 6.0
CAP = 512 * 1024
UA = {"User-Agent": "okhttp/3.15.3"}
# 已知限速源（并发会被封，产生假阴性）→ 必须串行前置延迟
BFGD_HOST = "120.76.248.139"


def locate_ffprobe():
    """计划任务/云端环境 PATH 可能缺 ffprobe：先 which，再查常见安装目录。

    返回可执行路径；找不到返回 None（由调用方决定失败方式）。
    """
    p = shutil.which("ffprobe")
    if p:
        return p
    here = os.path.dirname(os.path.abspath(sys.executable))
    pats = [
        r"C:\Program Files\ffmpeg\bin\ffprobe.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages"),
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\ffmpeg\bin\ffprobe.exe"),
        os.path.join(os.path.dirname(here), "bin", "ffprobe.exe"),
        os.path.join(here, "Library", "bin", "ffprobe.exe"),  # conda win
        "/usr/bin/ffprobe",
        "/usr/local/bin/ffprobe",
    ]
    for pat in pats[:-2]:
        if os.path.isfile(pat):
            return pat
    for pat in pats[-2:]:
        if os.path.isfile(pat):
            return pat
    # WinGet 包目录是嵌套结构，最后按目录搜
    wg = pats[1]
    if os.path.isdir(wg):
        for root, _, files in os.walk(wg):
            if "ffprobe.exe" in files:
                return os.path.join(root, "ffprobe.exe")
    return None


FFPROBE = locate_ffprobe()


def first_seg(playlist, base):
    for line in playlist.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            return urllib.parse.urljoin(base, line)
    return None


def resolve_media_segment(url, depth=0):
    """解析出媒体 playlist 与其首个分片。支持多级（master → media → .ts），最多 3 层。
    返回 (状态, 分片URL, 媒体playlistURL)：状态 'ok'/'ENDLIST'/'无分片'/'非m3u8'"""
    if depth > 3:
        return "层级过深", None, None
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=BUDGET) as r:
            body = r.read(20000).decode("utf-8", "ignore")
            final = r.url
    except Exception as e:
        return type(e).__name__, None, None
    if "#EXTM3U" not in body:
        return "非m3u8", url, None
    if "#EXT-X-ENDLIST" in body and "#EXTINF" not in body:
        return "ENDLIST", None, final
    seg = first_seg(body, final)
    if not seg:
        return "无分片(空列表)", None, final
    if "#EXTINF" in body:
        return "ok", seg, final          # 媒体 playlist
    return resolve_media_segment(seg, depth + 1)   # master playlist，继续下钻


def pull(url, budget=BUDGET, cap=CAP):
    t0, total = time.time(), 0
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=budget) as r:
        while total < cap:
            chunk = r.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if time.time() - t0 > budget:
                break
    return total, max(time.time() - t0, 0.001)


def measure(url):
    """门禁①：返回 (kbps, note)，支持多级 playlist"""
    try:
        status, seg, _ = resolve_media_segment(url)
        if status != "ok":
            return 0, status
        total, cost = pull(seg)
        if total < 5000:
            return 0, "数据太少"
        return total * 8 / cost / 1000, "ok"
    except Exception as e:
        return 0, type(e).__name__


def probe_video(url):
    """门禁②：返回 (状态, "WxH"|"", note)

    状态：True=确认有视频轨；False=确认无视频轨；None=无法确认（宽高为0/超时/探测异常）。
    宽高必须为正整数才算确认——ffprobe 对部分编码会给 0x0，那种情况不能算通过。
    """
    try:
        out = subprocess.run(
            [FFPROBE, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "json",
             "-user_agent", "okhttp/3.15.3",
             "-analyzeduration", "5000000", "-probesize", "2000000", url],
            capture_output=True, text=True, timeout=25)
        st = json.loads(out.stdout or "{}").get("streams") or []
        if st:
            w, h = st[0].get("width") or 0, st[0].get("height") or 0
            if w > 0 and h > 0:
                return True, f"{w}x{h}", ""
            return None, "", "宽高为0(编码或头信息异常)"
        return False, "", "无视频流"
    except subprocess.TimeoutExpired:
        return None, "", "ffprobe超时"
    except Exception as e:
        return None, "", type(e).__name__


def loop_check(url, gap=20):
    """门禁③：返回 (is_loop, note)；None 表示无法判定。支持多级 playlist（下钻到媒体层取 seq）"""
    try:
        snaps = []
        for i in range(2):
            status, seg, media_url = resolve_media_segment(url)
            if status != "ok" or not media_url:
                return None, f"无法定位媒体层({status})"
            req = urllib.request.Request(media_url, headers=UA)
            with urllib.request.urlopen(req, timeout=10) as r:
                body = r.read(30000).decode("utf-8", "ignore")
            seq = re.search(r"EXT-X-MEDIA-SEQUENCE:(\d+)", body)
            dt = re.search(r"EXT-X-PROGRAM-DATE-TIME:(\S+)", body)
            md5 = ""
            if seg:
                try:
                    req2 = urllib.request.Request(seg, headers=UA)
                    with urllib.request.urlopen(req2, timeout=8) as r2:
                        md5 = hashlib.md5(r2.read(262144)).hexdigest()
                except Exception:
                    md5 = "err"
            snaps.append((seq.group(1) if seq else "", seg, md5, dt.group(1) if dt else ""))
            if i == 0:
                time.sleep(gap)
        if snaps[0] == snaps[1]:
            return True, f"录像(seq={snaps[0][0]}四项全同)"
        moved = [n for n, k in (("seq", 0), ("ts_url", 1), ("ts_md5", 2), ("dt", 3)) if snaps[0][k] != snaps[1][k]]
        return False, "实时(" + ",".join(moved) + "变动)"
    except Exception as e:
        return None, type(e).__name__


def check(item):
    name, url = item
    # 限速源串行延迟
    if BFGD_HOST in url:
        time.sleep(1.0)
    kbps, note = measure(url)
    if kbps < MIN_KBPS:
        time.sleep(0.8)
        k2, note2 = measure(url)
        if k2 > kbps:
            kbps, note = k2, note2
    row = {"name": name, "url": url, "kbps": round(kbps), "res": "", "note": note}
    if kbps < MIN_KBPS:
        row["verdict"] = "dead"
        return row
    has_v, res, vnote = probe_video(url)
    if has_v is not True:
        # 302 跳转/多级 playlist 源（如 miguvideo）原始 URL 偶发探不到视频轨，用首分片补测一次
        status, seg, _ = resolve_media_segment(url)
        if seg:
            hv2, res2, vn2 = probe_video(seg)
            if hv2 is True:
                has_v, res, vnote = True, res2, ""
            else:
                vnote = f"{vnote}/{vn2}".strip("/")
    if has_v is False:
        row["verdict"] = "audio-only"
        row["note"] = vnote
        return row
    if has_v is None:
        row["verdict"] = "video-unknown"
        row["note"] = vnote
    else:
        row["res"] = res
    is_loop, lnote = loop_check(url)
    row["loop"] = lnote
    if is_loop:
        row["verdict"] = "loop"
    elif is_loop is None:
        row["verdict"] = row.get("verdict", "loop-unknown")
    elif row.get("verdict") == "video-unknown":
        pass    # 视频轨未确认，不能因「实时」就判通过
    else:
        row["verdict"] = "video-ok"
    return row


def parse_m3u(path):
    lines = open(path, encoding="utf-8", errors="ignore").read().splitlines()
    jobs = []
    for i, l in enumerate(lines):
        if l.startswith("http") and i > 0 and lines[i - 1].startswith("#EXTINF"):
            jobs.append((lines[i - 1].split(",", 1)[-1], l.strip()))
    return jobs


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--m3u", default=os.path.join(ROOT, "sources", "final.m3u"))
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--json", default=os.path.join(ROOT, ".trae", "workspace", "verify_result.json"))
    args = ap.parse_args()

    if FFPROBE is None:
        raise SystemExit("[错误] ffprobe 不可用（PATH 与常见安装目录均未找到），体检无法进行")
    if not os.path.exists(args.m3u):
        raise SystemExit(f"[错误] 找不到 {args.m3u}")
    jobs = parse_m3u(args.m3u)
    if not jobs:
        raise SystemExit("[错误] 未解析到频道")
    print(f"ffprobe: {FFPROBE}", flush=True)
    print(f"体检 {len(jobs)} 台，{args.workers} 线程，三重门禁…", flush=True)

    rows = []
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        for i, r in enumerate(ex.map(check, jobs), 1):
            rows.append(r)
            print(f"[{i:3d}/{len(jobs)}] {r['verdict']:13s} {r['name'][:16]:18s} "
                  f"{r['kbps']:6d}kbps {r['res']:9s} {r.get('loop','')}", flush=True)

    out_dir = os.path.dirname(os.path.abspath(args.json))
    os.makedirs(out_dir, exist_ok=True)
    alive = [r for r in rows if r["verdict"] == "video-ok"]
    bad = [r for r in rows if r["verdict"] != "video-ok"]
    payload = {"_meta": {"ran_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                          "total": len(rows), "ok": len(alive), "bad": len(bad)},
               "rows": rows}
    with open(args.json, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)

    # 日报与 json 同目录（云端 repo 没有 .trae/workspace）
    report = os.path.join(out_dir, "alive.report.md")
    with open(report, "w", encoding="utf-8") as f:
        f.write(f"# 直播源体检日报 {payload['_meta']['ran_at']}\n\n")
        f.write(f"- 总数 {len(rows)}｜三重通过 {len(alive)}｜坏源 {len(bad)}\n\n")
        if bad:
            f.write("## 坏源清单（需换源）\n\n")
            for r in bad:
                f.write(f"- [{r['verdict']}] {r['name']}（{r['kbps']}kbps {r['res']} {r.get('loop','')} {r['note']}）\n")
        else:
            f.write("全部通过。\n")

    print(f"\n===== 总 {len(rows)}  三重通过 {len(alive)}  坏源 {len(bad)} =====")
    print(f"结果: {args.json}")
    print(f"日报: {report}")
    return 0 if not bad else 2


if __name__ == "__main__":
    sys.exit(main())
