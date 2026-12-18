#!/usr/bin/env python3
"""直播源运维体检（三重门禁+截图验证）· L2 工具

何时读：定期运维、用户反馈"某台看不了/放录像/4K死机"、准备重建 final.m3u 前、内容一致性核对。
用法：
  python scripts/verify_sources.py                              # 体检 sources/final.m3u，出报告
  python scripts/verify_sources.py --m3u xxx.m3u                # 体检指定文件
  python scripts/verify_sources.py --json out.json              # 结果 JSON 落盘（默认 .trae/workspace/）
  python scripts/verify_sources.py --workers 12                 # 并发数（默认 12）
  python scripts/verify_sources.py --screenshot                 # 启用截图验证（需 ffmpeg + ADB）
  python scripts/verify_sources.py --screenshot-dir DIR         # 截图保存目录（默认 screenshots/live_YYYYMMDD）
  python scripts/verify_sources.py --box-ip 192.168.1.102       # 盒子 IP（用于 ADB 截图对比）

三重门禁（任一不过即判坏，不写入白名单）：
  1. 连通/码率：首分片 ≥1200kbps，IPv4，无 ENDLIST，无切片循环占位
  2. 视频轨：ffprobe -select_streams v:0 必须有 width×height（挡 /audio/ 纯音频假活）
  3. 录像/实时：双采样 ≥20s，EXT-X-MEDIA-SEQUENCE / 首TS URL / 首TS MD5 / PROGRAM-DATE-TIME 全同=录像

四重门禁（--screenshot 启用）：
  4. 内容一致性：ffmpeg 录制 5s → 关键帧截图 → 可选 ADB 盒子端截图 → 感知哈希比对/人工复核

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
from datetime import datetime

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

# 截图相关
SCREENSHOT_DURATION = 5  # 录制秒数
SCREENSHOT_DIR_DEFAULT = os.path.join(ROOT, "screenshots", f"live_{datetime.now().strftime('%Y%m%d')}")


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


def capture_screenshot_ffmpeg(url, out_path, duration=SCREENSHOT_DURATION):
    """用 ffmpeg 录制流并提取关键帧截图"""
    try:
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        cmd = [
            "ffmpeg", "-v", "error", "-y",
            "-user_agent", "okhttp/3.15.3",
            "-analyzeduration", "5000000", "-probesize", "2000000",
            "-i", url,
            "-t", str(duration),
            "-vf", "select='eq(pict_type,I)',scale=640:360",
            "-frames:v", "1",
            "-q:v", "2",
            out_path
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=duration + 15)
        if result.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 1000:
            return True, ""
        return False, result.stderr[:200]
    except subprocess.TimeoutExpired:
        return False, "ffmpeg 截图超时"
    except Exception as e:
        return False, str(e)[:200]


def capture_screenshot_adb(box_ip, out_path):
    """用 ADB 从盒子截图（需盒子在线、已授权）"""
    try:
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        adb_path = os.path.join(ROOT, "tools", "adb", "adb.exe")
        if not os.path.exists(adb_path):
            adb_path = shutil.which("adb") or ""
        if not adb_path:
            return False, "ADB 不存在（tools/adb 与 PATH 均无）"
        # 盒子端截图到 /sdcard/screen.png 然后 pull
        subprocess.run([adb_path, "-s", f"{box_ip}:5555", "shell", "screencap", "-p", "/sdcard/screen.png"],
                       capture_output=True, timeout=10)
        result = subprocess.run([adb_path, "-s", f"{box_ip}:5555", "pull", "/sdcard/screen.png", out_path],
                                capture_output=True, text=True, timeout=10)
        if result.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 1000:
            return True, ""
        return False, result.stderr[:200]
    except Exception as e:
        return False, str(e)[:200]


def phash_similarity(img1_path, img2_path):
    """计算两图感知哈希相似度（0-1，越大越像），需 PIL"""
    try:
        from PIL import Image
        import numpy as np
        def phash(img):
            img = img.resize((32, 32), Image.Resampling.LANCZOS).convert('L')
            arr = np.array(img, dtype=np.float32)
            dct = np.fft.dct(np.fft.dct(arr, axis=0), axis=1)
            low = dct[:8, :8]
            median = np.median(low)
            return (low > median).astype(int).flatten()
        h1 = phash(Image.open(img1_path))
        h2 = phash(Image.open(img2_path))
        return 1.0 - np.sum(h1 != h2) / 64.0
    except Exception:
        return None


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
    # 截图验证参数
    ap.add_argument("--screenshot", action="store_true",
                    help="启用截图验证（只给报告加 screenshot 字段，不改三重门禁判定；需 ffmpeg）")
    ap.add_argument("--screenshot-dir", default=SCREENSHOT_DIR_DEFAULT, help="截图保存目录（默认 screenshots/live_YYYYMMDD）")
    ap.add_argument("--box-ip", help="盒子 IP（ADB 抓盒端当前画面做对比；不会自动切台，需人工切台）")
    args = ap.parse_args()

    if FFPROBE is None:
        raise SystemExit("[错误] ffprobe 不可用（PATH 与常见安装目录均未找到），体检无法进行")
    if not os.path.exists(args.m3u):
        raise SystemExit(f"[错误] 找不到 {args.m3u}")
    jobs = parse_m3u(args.m3u)
    if not jobs:
        raise SystemExit("[错误] 未解析到频道")
    print(f"ffprobe: {FFPROBE}", flush=True)
    gate = "四重" if args.screenshot else "三重"
    print(f"体检 {len(jobs)} 台，{args.workers} 线程，{gate}门禁…", flush=True)

    rows = []
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        for i, r in enumerate(ex.map(check, jobs), 1):
            rows.append(r)
            print(f"[{i:3d}/{len(jobs)}] {r['verdict']:13s} {r['name'][:16]:18s} "
                  f"{r['kbps']:6d}kbps {r['res']:9s} {r.get('loop','')}", flush=True)

    # 四重门禁：截图验证（仅对 video-ok 的源）
    if args.screenshot:
        print("\n=== 四重门禁：截图验证 ===", flush=True)
        screenshot_dir = args.screenshot_dir
        os.makedirs(screenshot_dir, exist_ok=True)
        for r in rows:
            if r["verdict"] != "video-ok":
                r["screenshot"] = {"status": "skipped", "reason": "非 video-ok"}
                continue
            name_safe = re.sub(r'[\\/:*?"<>|]', "_", r["name"])
            ts = datetime.now().strftime("%H%M%S")
            ffmpeg_path = os.path.join(screenshot_dir, f"{name_safe}_{ts}_ffmpeg.jpg")
            ok1, err1 = capture_screenshot_ffmpeg(r["url"], ffmpeg_path)
            r["screenshot"] = {
                "ffmpeg": {"path": ffmpeg_path if ok1 else None, "ok": ok1, "error": err1},
                "adbd": None
            }
            if ok1:
                print(f"  [截图] {r['name']} ffmpeg OK -> {ffmpeg_path}", flush=True)
            else:
                print(f"  [截图] {r['name']} ffmpeg 失败: {err1}", flush=True)

            # ADB 盒子端截图对比
            if args.box_ip:
                adb_path = os.path.join(screenshot_dir, f"{name_safe}_{ts}_adbd.jpg")
                ok2, err2 = capture_screenshot_adb(args.box_ip, adb_path)
                r["screenshot"]["adbd"] = {"path": adb_path if ok2 else None, "ok": ok2, "error": err2}
                if ok2:
                    sim = phash_similarity(ffmpeg_path, adb_path)
                    r["screenshot"]["similarity"] = sim
                    if sim is not None:
                        print(f"  [截图] {r['name']} ADB OK -> {adb_path} 相似度={sim:.2f}", flush=True)
                    else:
                        print(f"  [截图] {r['name']} ADB OK -> {adb_path} (相似度不可算：缺 PIL/numpy)", flush=True)
                else:
                    print(f"  [截图] {r['name']} ADB 失败: {err2}", flush=True)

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
